"""Every request body has a size cap, not only those under `/v1/`; the file
uploads and the heartbeat batch may be larger than the default (card 4E96B34E).
The caps of the `/v1/` routes themselves are covered in `test_hardening.py`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from fleet.app import app
from fleet.backup_storage import BackupBlobStorage, get_backup_storage
from fleet.bundle_storage import DiagnosticBundleBlobStorage, get_bundle_storage
from fleet.maintenance_signer import create_signer_app
from fleet.storage import Storage, create_storage, get_storage, upgrade
from tests.conftest import set_apartment_token
from tests.test_external_backups_e2e import _paired_instance
from tests.test_fleet import APARTMENT, HEARTBEAT_EXAMPLE
from tests.test_fleet_diagnostic_bundle import _create_bundle_command, _real_age_bytes

MIB = 1024 * 1024
TOKEN = f"agent_{APARTMENT}_body-limit-test-token"
FORM = "application/x-www-form-urlencoded"
BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/body_limit.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(storage: Storage, tmp_path: Path) -> Iterator[TestClient]:
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_backup_storage] = lambda: BackupBlobStorage(tmp_path / "b")
    app.dependency_overrides[get_bundle_storage] = lambda: DiagnosticBundleBlobStorage(
        tmp_path / "d"
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


OUTSIDE_THE_AGENT_API = [
    "/ui/login",
    "/ui/login/webauthn/begin",
    "/ui/login/passkey",
    "/ui/invite/some-token",
    "/mcp/maintenance",
    "/healthz",
]


@pytest.mark.parametrize("path", OUTSIDE_THE_AGENT_API)
def test_body_over_the_default_cap_is_413(client: TestClient, path: str) -> None:
    content_type = FORM if path.startswith("/ui/") else "application/json"
    response = client.post(path, content=b"a" * (MIB + 1), headers={"Content-Type": content_type})
    assert response.status_code == 413
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/ui/login", "/mcp/maintenance"])
def test_body_without_content_length_is_capped_too(client: TestClient, path: str) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(17):
            yield b"a" * (64 * 1024)

    assert client.post(path, content=chunks()).status_code == 413


@pytest.mark.parametrize("chunked", [False, True])
def test_the_signer_app_has_the_same_cap(tmp_path: Path, chunked: bool) -> None:
    signer = TestClient(
        create_signer_app(
            Ed25519PrivateKey.generate(), secrets.token_urlsafe(24), tmp_path / "audit.jsonl"
        )
    )

    def chunks() -> Iterator[bytes]:
        for _ in range(17):
            yield b"a" * (64 * 1024)

    response = signer.post(
        "/v1/sign",
        content=chunks() if chunked else b"a" * (MIB + 1),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "GET"])
def test_reading_stops_at_the_cap(method: str) -> None:
    """Whatever the method: at most one chunk past the cap is read."""

    chunk = b"a" * (64 * 1024)
    read = 0
    statuses: list[int] = []

    async def receive() -> dict[str, object]:
        nonlocal read
        read += len(chunk)
        assert read <= 2 * MIB, "the body is still being read"
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(int(message["status"]))  # type: ignore[call-overload]

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": "/v1/registration",
        "raw_path": b"/v1/registration",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("192.0.2.1", 1234),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))
    assert statuses == [413]
    assert read <= MIB + len(chunk)


@pytest.mark.parametrize(
    ("path", "back"),
    [("/ui/login", "/ui/"), ("/ui/inventory/properties", "/ui/inventory")],
)
def test_a_browser_gets_a_german_page_for_an_oversized_form(
    client: TestClient, path: str, back: str
) -> None:
    response = client.post(
        path,
        content=b"a" * (MIB + 1),
        headers={"Content-Type": FORM, "Accept": BROWSER_ACCEPT},
    )
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("text/html")
    assert "Die Eingabe ist zu groß." in response.text
    assert f'href="{back}"' in response.text
    assert "detail" not in response.text
    assert response.headers["content-security-policy"].startswith("default-src 'self'")


@pytest.mark.parametrize(
    ("path", "accept"),
    [("/ui/login/passkey", "*/*"), ("/v1/registration", BROWSER_ACCEPT)],
)
def test_scripts_and_the_agent_api_keep_the_json_answer(
    client: TestClient, path: str, accept: str
) -> None:
    response = client.post(path, content=b"a" * (MIB + 1), headers={"Accept": accept})
    assert response.status_code == 413
    assert response.json() == {"detail": f"Request body exceeds {MIB} bytes."}


def test_body_at_the_cap_reaches_the_endpoint(client: TestClient) -> None:
    response = client.post("/ui/login", content=b"a" * MIB, headers={"Content-Type": FORM})
    assert response.status_code != 413


def test_heartbeat_batch_keeps_its_higher_cap(client: TestClient, storage: Storage) -> None:
    set_apartment_token(storage, APARTMENT, TOKEN)
    response = client.post(
        "/v1/heartbeats",
        content="[" + json.dumps(HEARTBEAT_EXAMPLE) + " " * (2 * MIB) + "]",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    assert response.status_code == 204


@pytest.mark.parametrize("target", ["backup", "bundle", "external"])
def test_uploads_above_the_default_cap_still_work(
    client: TestClient, storage: Storage, target: str
) -> None:
    body = _real_age_bytes(b"a" * (3 * MIB))
    params = {"content_hash": hashlib.sha256(body).hexdigest()}
    token = TOKEN
    set_apartment_token(storage, APARTMENT, token)
    if target == "backup":
        path = "/v1/backups"
        params["kind"] = "operational_data"
    elif target == "bundle":
        path = f"/v1/commands/{_create_bundle_command(storage)}/bundle"
    else:
        path = "/v1/external/backups"
        _, token = _paired_instance(storage, "4")
    response = client.post(
        path, params=params, content=body, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 201, response.text
