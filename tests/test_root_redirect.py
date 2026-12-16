"""The bare address leads to the UI (card AEB5B1E5): `GET /` used to be a 404.

End to end: the real app over real TLS, a real client.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from fleet.app import app
from fleet.storage import create_storage, get_storage, upgrade
from tests.tls_support import run_tls_fleet_app


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx.Client]:
    url = f"sqlite:///{tmp_path}/fleet-test.db"
    monkeypatch.setenv("FLEET_DATABASE_URL", url)
    monkeypatch.setenv("FLEET_BACKUP_STORAGE_DIR", str(tmp_path / "backups"))
    monkeypatch.setenv("FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR", str(tmp_path / "bundles"))
    upgrade(url)
    storage = create_storage(url)
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        with run_tls_fleet_app(app, tmp_path) as (base_url, ca_file, _):
            context = ssl.create_default_context(cafile=ca_file)
            with httpx.Client(base_url=base_url, verify=context, timeout=10.0) as client:
                yield client
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_the_bare_address_leads_to_the_ui(client: httpx.Client) -> None:
    first = client.get("/")
    assert first.status_code == 307
    # Relative, so a TLS proxy in front cannot turn it into http://.
    assert first.headers["location"] == "/ui/"

    page = client.get("/", follow_redirects=True, headers={"accept": "text/html"})
    assert page.status_code == 200
    assert page.url.path == "/ui/login"
    assert 'name="password"' in page.text


def test_api_clients_see_no_change(client: httpx.Client) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/v1/commands").status_code == 401
    unknown = client.get("/v1/gibt-es-nicht")
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "Not Found"})
    # Not part of the API schema.
    assert "/" not in app.openapi()["paths"]
