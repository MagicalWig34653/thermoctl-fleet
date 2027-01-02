"""Maintenance access, Python against Rust, each on its own copy of one database:
grant form, revocation, MCP tokens, every MCP method and tool, the two device
routes, the stream event and the signer service.

Needs the fleet server, the signer and the test driver:

    cargo build -p fleet-server --bins --examples
    FLEET_RUST_SERVER_BIN=$PWD/rust/target/debug/fleet-server \
        python -m pytest rust/crates/server/tests/parity
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient
from fleet.app import app
from fleet.maintenance import MaintenanceStore, get_grant_signer
from fleet.maintenance_signer import HttpGrantSigner
from fleet.permissions import Permission
from fleet.storage import create_storage, get_storage
from fleet.ui_auth import generate_totp_secret, hash_password
from protocol.maintenance import MaintenanceTool, ToolClass
from sqlalchemy import text
from tests.conftest import ensure_admin_role, set_apartment_token, store_encrypted_totp_secret

import harness

A, B, RETIRED = "house7-a03", "house9-b01", "house7-a09"
SIGNER_TOKEN = secrets.token_urlsafe(24)
USERS = ("techniker", "kollege", "leser", "gesperrt", "vorbei")
PASSWORD = secrets.token_urlsafe(16)


def binary(name: str) -> str:
    server = Path(harness.rust_binary())
    path = server.parent / name
    if not path.exists():
        pytest.fail(f"{path} is missing: cargo build -p fleet-server --bins --examples")
    return str(path)


def wait_for(url: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            if process.poll() is not None or time.monotonic() > deadline:
                raise
            time.sleep(0.05)


class Processes:
    def __init__(self) -> None:
        self.running: list[subprocess.Popen[bytes]] = []

    def start(self, command: list[str], url: str, env: dict[str, str], log: Path) -> None:
        with log.open("ab") as handle:
            process = subprocess.Popen(
                command, cwd=harness.REPOSITORY, env=env, stdout=handle, stderr=handle
            )
        self.running.append(process)
        wait_for(url, process)

    def stop(self) -> None:
        for process in self.running:
            process.terminate()
        for process in self.running:
            process.wait(timeout=20)


@pytest.fixture
def processes() -> Iterator[Processes]:
    running = Processes()
    yield running
    running.stop()


def environment(**values: str) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    return {**base, **values}


def start_signer(
    processes: Processes,
    kind: str,
    directory: Path,
    key: Path,
    *,
    shells: int = 100,
    fixes: int = 100,
) -> tuple[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    port = harness.free_port()
    audit = directory / "audit.jsonl"
    command = (
        [binary("fleet-maintenance-signer")]
        if kind == "rust"
        else [sys.executable, "-m", "fleet.maintenance_signer"]
    )
    command += [
        "serve", "--key", str(key), "--audit-log", str(audit), "--port", str(port),
        "--max-shell-grants-per-hour", str(shells), "--max-fix-grants-per-hour", str(fixes),
    ]
    url = f"http://127.0.0.1:{port}"
    processes.start(
        command,
        f"{url}/v1/public-key",
        environment(FLEET_MAINTENANCE_SIGNER_TOKEN=SIGNER_TOKEN),
        directory / "signer.log",
    )
    return url, audit


def keygen(kind: str, path: Path) -> str:
    command = (
        [binary("fleet-maintenance-signer")]
        if kind == "rust"
        else [sys.executable, "-m", "fleet.maintenance_signer"]
    )
    return subprocess.run(
        [*command, "keygen", "--out", str(path)],
        cwd=harness.REPOSITORY, check=True, capture_output=True, text=True,
    ).stdout.strip()


# -- one database, two copies ----------------------------------------------------


class Seed:
    def __init__(self, directory: Path) -> None:
        self.path = directory / "seed.db"
        url = harness.new_database(self.path)
        storage = create_storage(url)
        self.users: dict[str, int] = {}
        self.totp: dict[str, str] = {}
        now = datetime.now(UTC)
        admin = ensure_admin_role(storage)
        reader = storage.create_ui_role("Lesen", [Permission.VIEW])
        for name in USERS:
            record = storage.create_ui_user(
                username=name, password_hash=hash_password(PASSWORD), totp_secret="",
                created_at=now, role_id=reader.id if name == "leser" else admin,
            )
            self.users[name] = record.id
            self.totp[name] = generate_totp_secret()
            store_encrypted_totp_secret(storage, record.id, self.totp[name])
        self.tokens = {
            A: f"agent_{A}_{'a' * 43}",
            B: f"agent_{B}_{'b' * 43}",
        }
        for apartment in (A, B, RETIRED):
            property_ = storage.create_property(f"House {apartment}", "Sample Street 7")
            storage.create_apartment(
                apartment, property_id=property_.id, label=apartment, floor=None,
                orientation=None, state="retired" if apartment == RETIRED else "occupied",
                heating_circuits=1, pilot_mode=False,
            )
        for apartment, token in self.tokens.items():
            set_apartment_token(storage, apartment, token)
        store = MaintenanceStore(storage)
        self.mcp = {name: store.create_token(self.users[name], now)[0] for name in USERS}
        self.mcp["expired"] = store.create_token(
            self.users["techniker"], now - timedelta(days=31)
        )[0]
        self.mcp["revoked"], info = store.create_token(self.users["techniker"], now)
        assert store.revoke_token(info.id, self.users["techniker"], now)
        with storage.engine.begin() as connection:
            for name, until in (
                ("gesperrt", datetime(9999, 1, 1)),
                ("vorbei", datetime(2020, 1, 1)),
            ):
                connection.execute(
                    text("UPDATE ui_users SET locked_until = :until WHERE id = :id"),
                    {"until": until, "id": self.users[name]},
                )
        storage.engine.dispose()


def hidden(page: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert match is not None, name
    return match.group(1)


class PythonSide:
    """The real Python application, in process."""

    kind = "python"

    def __init__(self, seed: Seed, url: str, signer_url: str | None) -> None:
        self.seed = seed
        self.url = url
        self.storage = create_storage(url)
        self.signer_url = signer_url
        app.dependency_overrides[get_storage] = lambda: self.storage
        app.dependency_overrides[get_grant_signer] = self._signer
        self.http = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
        self.sessions: dict[str, tuple[TestClient, str]] = {}
        self.step = 0

    def _signer(self) -> HttpGrantSigner | None:
        if self.signer_url is None:
            return None
        return HttpGrantSigner(httpx.Client(base_url=self.signer_url), SIGNER_TOKEN)

    def session(self, user: str) -> tuple[TestClient, str]:
        if user not in self.sessions:
            client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
            page = client.get("/ui/login")
            response = client.post(
                "/ui/login",
                data={
                    "username": user, "password": PASSWORD,
                    "totp_code": pyotp.TOTP(self.seed.totp[user]).at(datetime.now(UTC)),
                    "pre_csrf": hidden(page.text, "pre_csrf"),
                },
                follow_redirects=False,
            )
            assert response.status_code == 303, response.text
            page = client.get("/ui/maintenance" if user != "leser" else "/ui/")
            token = re.search(r'name="csrf_token" value="([^"]*)"', page.text)
            self.sessions[user] = (client, token.group(1) if token else "")
        return self.sessions[user]

    def _forget_used_code(self, user: str) -> None:
        with self.storage.engine.begin() as connection:
            connection.execute(
                text("UPDATE ui_users SET last_totp_step = NULL WHERE id = :id"),
                {"id": self.seed.users[user]},
            )

    def grant(self, user: str, confirmed: bool = True, **form: str) -> dict[str, Any]:
        client, csrf = self.session(user)
        # Each grant takes a code of its own; the tests are faster than 30 s.
        self._forget_used_code(user)
        code = pyotp.TOTP(self.seed.totp[user]).at(datetime.now(UTC)) if confirmed else "x"
        response = client.post(
            "/ui/maintenance/grants",
            data={**form, "totp_code": code, "csrf_token": csrf},
            follow_redirects=False,
        )
        if response.status_code == 303:
            grant_id = re.search(r"erteilt=([0-9a-f]{32})", response.headers["location"])
            assert grant_id is not None
            return {"status": 303, "grant_id": grant_id.group(1)}
        page = response.text
        message = re.search(r"<b>Keine Freigabe erteilt\.</b> (.*?)</div>", page, re.S)
        field = None
        for name, element in (
            ("apartment_id", "grant-apartment"), ("reason", "grant-reason"),
            ("hours", "grant-hours"), ("totp_code", "grant-totp"),
        ):
            if re.search(rf'id="{element}"[^>]*aria-invalid="true"', page):
                field = name
        return {
            "status": response.status_code,
            "message": html.unescape(message.group(1)) if message else None,
            "field": field,
        }

    def revoke(self, user: str, grant_id: str) -> int:
        client, csrf = self.session(user)
        return client.post(
            f"/ui/maintenance/grants/{grant_id}/revoke",
            data={"csrf_token": csrf}, follow_redirects=False,
        ).status_code

    def create_token(self, user: str) -> str:
        client, csrf = self.session(user)
        self.step += 1
        # Each code is used once: the next step each time.
        at = datetime.now(UTC) + timedelta(seconds=30 * self.step)
        response = client.post(
            "/ui/maintenance/tokens",
            data={"totp_code": pyotp.TOTP(self.seed.totp[user]).at(at), "csrf_token": csrf},
        )
        match = re.search(r'data-mcp-token="(fmcp_[^"]+)"', response.text)
        assert match is not None, response.text
        return match.group(1)

    def revoke_token(self, user: str, token_id: int) -> int:
        client, csrf = self.session(user)
        return client.post(
            f"/ui/maintenance/tokens/{token_id}/revoke",
            data={"csrf_token": csrf}, follow_redirects=False,
        ).status_code

    def close(self) -> None:
        app.dependency_overrides.pop(get_storage, None)
        app.dependency_overrides.pop(get_grant_signer, None)
        self.storage.engine.dispose()


class RustSide:
    """The crate behind the test driver (`examples/maintenance_driver.rs`)."""

    kind = "rust"

    def __init__(
        self, seed: Seed, url: str, signer_url: str | None, processes: Processes, directory: Path,
        wait: str | None = None,
    ) -> None:
        wait = wait or WAIT
        self.seed = seed
        self.url = url
        port = harness.free_port()
        self.base = f"http://127.0.0.1:{port}"
        values = {
            "FLEET_DATABASE_URL": url,
            "FLEET_BACKUP_STORAGE_DIR": str(directory / "backups"),
            "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR": str(directory / "bundles"),
            "FLEET_MAINTENANCE_MCP_WAIT_S": wait,
            "FLEET_MAINTENANCE_MCP_SHELL_WAIT_S": wait,
        }
        if signer_url is not None:
            values["FLEET_MAINTENANCE_SIGNER_URL"] = signer_url
            values["FLEET_MAINTENANCE_SIGNER_TOKEN"] = SIGNER_TOKEN
        directory.mkdir(parents=True, exist_ok=True)
        processes.start(
            [binary("examples/maintenance_driver"), str(port)],
            f"{self.base}/healthz", environment(**values), directory / "driver.log",
        )
        self.http = httpx.Client(base_url=self.base, timeout=30)

    def _do(self, action: str, user: str, **values: Any) -> dict[str, Any]:
        response = self.http.post(
            f"/driver/{action}", json={"user_id": self.seed.users[user], **values}
        )
        response.raise_for_status()
        return response.json()

    def grant(self, user: str, confirmed: bool = True, **form: str) -> dict[str, Any]:
        values = {"apartment_id": "", "reason": "", "hours": "", "kind": "maintenance", **form}
        return self._do("grant", user, second_factor=confirmed, **values)

    def revoke(self, user: str, grant_id: str) -> int:
        return self._do("revoke", user, grant_id=grant_id)["status"]

    def create_token(self, user: str) -> str:
        return self._do("token", user, second_factor=True)["token"]

    def revoke_token(self, user: str, token_id: int) -> int:
        return self._do("token-revoke", user, token_id=token_id)["status"]

    def close(self) -> None:
        self.http.close()


WAIT = "2"
Side = PythonSide | RustSide


@pytest.fixture
def seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Seed:
    # The Python UI encrypts second factors; a throwaway key per run.
    monkeypatch.setenv("FLEET_TOTP_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())
    return Seed(tmp_path)


@pytest.fixture
def key(tmp_path: Path) -> Path:
    path = tmp_path / "signer.pem"
    keygen("rust", path)
    return path


MakeSides = Callable[..., tuple[PythonSide, RustSide]]


@pytest.fixture
def make_sides(
    tmp_path: Path, seed: Seed, key: Path, processes: Processes,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[MakeSides]:
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_WAIT_S", WAIT)
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_SHELL_WAIT_S", WAIT)
    made: list[Side] = []

    def make(
        python_signer: str = "python", rust_signer: str = "rust", *,
        shells: int = 100, fixes: int = 100, signer: str = "up",
    ) -> tuple[PythonSide, RustSide]:
        urls: list[str | None] = []
        for name, kind in (("a", python_signer), ("b", rust_signer)):
            if signer == "up":
                urls.append(
                    start_signer(
                        processes, kind, tmp_path / name, key, shells=shells, fixes=fixes
                    )[0]
                )
            else:
                urls.append(None if signer == "missing" else "http://127.0.0.1:1")
        python_url = harness.clone(seed.path, tmp_path / "python.db")
        rust_url = harness.clone(seed.path, tmp_path / "rust.db")
        python = PythonSide(seed, python_url, urls[0])
        rust = RustSide(seed, rust_url, urls[1], processes, tmp_path / "rust")
        made.extend((python, rust))
        return python, rust

    yield make
    for side in made:
        side.close()


_SIGNATURE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{86}(?![A-Za-z0-9_-])")
_DATETIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)?")


def _ahead(match: re.Match[str]) -> str:
    """Expiry times lie ahead of now, further than `harness.normalize` looks."""

    found = match.group(0)
    if found.startswith("0000"):
        return found
    moment = datetime.fromisoformat(found.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return re.sub(r"\d", "0", found) if moment > datetime.now(UTC) else found


def mask(value: Any) -> Any:
    """Signatures differ because the signed ids and times do."""

    if isinstance(value, dict):
        return {k: mask(v) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    if isinstance(value, str):
        return _DATETIME.sub(_ahead, _SIGNATURE.sub("<signature>", value))
    return value


def normalize(value: Any) -> Any:
    """For values not yet normalised; `harness.dump` already is."""

    return mask(harness.normalize(value))


def lifetimes(url: str) -> dict[str, list[int]]:
    """Durations, which the normalised timestamps no longer show."""

    handle = harness.engine(url)
    found: dict[str, list[int]] = {}
    try:
        with handle.connect() as connection:
            for table in ("maintenance_grants", "maintenance_requests", "maintenance_mcp_tokens"):
                rows = connection.execute(text(f"SELECT created_at, expires_at FROM {table}"))
                seconds = []
                for created, expires in rows:
                    if isinstance(created, str):
                        created = datetime.fromisoformat(created)
                        expires = datetime.fromisoformat(expires)
                    seconds.append(round((expires - created).total_seconds()))
                found[table] = sorted(seconds)
    finally:
        handle.dispose()
    return found


def rows(url: str) -> dict[str, Any]:
    tables = harness.dump(url)
    wanted = (
        "maintenance_grants", "maintenance_requests", "maintenance_audit",
        "maintenance_mcp_tokens",
    )
    found = {name: mask(tables[name]) for name in wanted}
    # Random primary keys give a random order.
    for name in ("maintenance_grants", "maintenance_requests"):
        found[name] = sorted(found[name], key=lambda row: json.dumps(row, sort_keys=True))
    return found


def compare(python: PythonSide, rust: RustSide) -> dict[str, Any]:
    expected, found = rows(python.url), rows(rust.url)
    for table, wanted in expected.items():
        assert found[table] == wanted, table
    assert lifetimes(rust.url) == lifetimes(python.url)
    return expected


# -- the grant form ---------------------------------------------------------------


def forms() -> list[dict[str, str]]:
    base = {"apartment_id": A, "reason": "Zigbee-Netz instabil", "kind": "maintenance"}
    cases = [
        {**base, "hours": hours}
        for hours in (
            "", "  ", "8", "24", "24.0000001", "24.1", "0", "-1", "-0", "1e-12", "1e-9", "0,5",
            "1_0", "1__0", " 8 ", "+.5", "2.", "1e1", "nan", "inf", "-inf", "Infinity", "acht",
            "1,5,0", "0x10", "1e300", "-1e300", "3e10",
        )
    ]
    for kind, borders in (("shell", ("", "1", "1.000001", "0.25")), ("probe", ("", "1", "1.01"))):
        cases += [{**base, "kind": kind, "hours": hours} for hours in borders]
    cases += [
        {**base, "kind": "fix", "hours": "1"},
        {**base, "reason": "", "hours": "1"},
        {**base, "reason": "  \t\u00a0 ", "hours": "1"},
        {**base, "reason": "", "hours": "99"},
        {**base, "reason": "  Grund mit Rändern  ", "hours": "1"},
        {**base, "reason": "ü" * 600, "hours": "1"},
        {**base, "reason": "Zeile\u001c<b>\"'&", "hours": "1"},
        {**base, "apartment_id": "nirgends", "hours": "1"},
        {**base, "apartment_id": RETIRED, "hours": "1"},
        {**base, "apartment_id": "x" * 200, "hours": "1"},
        {**base, "apartment_id": "nirgends", "hours": "99"},
    ]
    return cases


def outcome(answer: dict[str, Any]) -> dict[str, Any]:
    if answer["status"] == 303:
        return {"status": 303}
    if answer["status"] == 500:
        return {"status": 500}
    return {k: answer.get(k) for k in ("status", "message", "field")}


def test_grant_form(make_sides: MakeSides) -> None:
    python, rust = make_sides()
    for form in forms():
        expected = outcome(python.grant("techniker", **form))
        assert outcome(rust.grant("techniker", **form)) == expected, form
    stale = {"apartment_id": A, "reason": "r", "hours": "1", "kind": "maintenance"}
    expected = outcome(python.grant("techniker", confirmed=False, **stale))
    assert (expected["status"], expected["field"]) == (400, "totp_code")
    assert outcome(rust.grant("techniker", confirmed=False, **stale)) == expected
    assert rust.grant("leser", apartment_id=A, reason="r", hours="1")["status"] == 403
    client, _ = python.session("leser")
    assert client.get("/ui/maintenance").status_code == 403
    tables = compare(python, rust)
    assert len(tables["maintenance_grants"]) == len(tables["maintenance_audit"]) > 15


@pytest.mark.parametrize("signer", ["missing", "unreachable"])
def test_grant_without_a_signer(make_sides: MakeSides, signer: str) -> None:
    python, rust = make_sides(signer=signer)
    for hours in ("1", "nonsense", "99"):
        form = {"apartment_id": A, "reason": "r", "hours": hours, "kind": "maintenance"}
        assert outcome(rust.grant("techniker", **form)) == outcome(
            python.grant("techniker", **form)
        ), hours
    assert compare(python, rust)["maintenance_grants"] == []


@pytest.mark.parametrize(
    ("python_signer", "rust_signer"), [("python", "rust"), ("rust", "python")]
)
def test_signer_budget_through_the_form(
    make_sides: MakeSides, python_signer: str, rust_signer: str
) -> None:
    python, rust = make_sides(python_signer, rust_signer, shells=1, fixes=2)
    statuses = []
    for kind in ("shell", "shell", "probe", "probe", "probe", "maintenance"):
        form = {"apartment_id": A, "reason": "r", "hours": "1", "kind": kind}
        expected = outcome(python.grant("techniker", **form))
        assert outcome(rust.grant("techniker", **form)) == expected, kind
        statuses.append(expected["status"])
    assert statuses == [303, 429, 303, 303, 429, 303]
    compare(python, rust)


def test_revocation_and_tokens(make_sides: MakeSides) -> None:
    python, rust = make_sides()
    ids = {}
    for side in (python, rust):
        ids[side.kind] = side.grant(
            "techniker", apartment_id=A, reason="r", hours="1", kind="maintenance"
        )["grant_id"]
    for user, grant, status in (
        ("leser", None, 403),
        ("kollege", None, 303),  # a colleague may end it
        ("techniker", None, 404),  # already ended
        ("techniker", "0" * 32, 404),
    ):
        for side in (python, rust):
            assert side.revoke(user, grant or ids[side.kind]) == status, (side.kind, user)
    created = {side.kind: side.create_token("techniker") for side in (python, rust)}
    assert all(t.startswith("fmcp_") and len(t) == 48 for t in created.values())
    for side in (python, rust):
        with harness.engine(side.url).connect() as connection:
            newest = connection.execute(text("SELECT MAX(id) FROM maintenance_mcp_tokens")).scalar()
        assert side.revoke_token("kollege", newest) == 404
        assert side.revoke_token("leser", newest) == 403
        assert side.revoke_token("techniker", newest) == 303
        assert side.revoke_token("techniker", newest) == 404
    compare(python, rust)


# -- MCP ---------------------------------------------------------------------------


INVENTORY = {
    "list_inventory", "create_property", "create_apartment", "update_property",
    "update_apartment", "remove_property", "remove_apartment", "restore_status",
}


def post(side: Side, body: bytes, authorization: str | bytes | None) -> dict[str, Any]:
    headers: dict[str, str | bytes] = {}
    if authorization is not None:
        headers["Authorization"] = authorization
    response = side.http.post("/mcp/maintenance", content=body, headers=headers)
    content: Any = None
    if response.content:
        content = response.json() if response.status_code != 500 else "error"
    return {
        "status": response.status_code,
        "challenge": response.headers.get("www-authenticate"),
        "body": content,
    }


def rpc(method: str, params: Any = None, **extra: Any) -> bytes:
    message = {"jsonrpc": "2.0", "id": 7, "method": method, **extra}
    if params is not None:
        message["params"] = params
    return json.dumps(message).encode()


def both(
    python: PythonSide, rust: RustSide, body: bytes, authorization: str | bytes | None
) -> dict[str, Any]:
    expected = post(python, body, authorization)
    found = post(rust, body, authorization)
    listed = (expected["body"] or {}).get("result") if expected["status"] == 200 else None
    if listed and "tools" in listed:
        listed["tools"] = [t for t in listed["tools"] if t["name"] not in INVENTORY]
    assert normalize(found) == normalize(expected), (body, authorization)
    return expected


def test_mcp_login(make_sides: MakeSides, seed: Seed) -> None:
    python, rust = make_sides()
    token = seed.mcp["techniker"]
    headers: list[str | bytes | None] = [
        None, "", "Bearer", token, f"Basic {token}", f"bearer  {token}",
        f"Bearer {token}x", "Bearer fmcp_unknown", f"Bearer {seed.tokens[A]}",
        b"Bearer \xfc",
    ]
    headers += [f"Bearer {seed.mcp[name]}" for name in (*USERS, "expired", "revoked")]
    # Non-ASCII bytes around a valid token cannot pass the TestClient unchanged.
    statuses = [both(python, rust, rpc("ping"), header)["status"] for header in headers]
    assert set(statuses) == {200, 401, 403}
    compare(python, rust)


def test_mcp_methods(make_sides: MakeSides, seed: Seed) -> None:
    python, rust = make_sides()
    auth = f"Bearer {seed.mcp['techniker']}"
    bodies = [
        b"", b"{", b"[]", b"null", b"3", b'{"id":1,"method":"ping"}',
        b'{"jsonrpc":"1.0","id":1,"method":"ping"}', b'{"jsonrpc":"2.0","method":"ping"}',
        b'{"jsonrpc":"2.0","id":null,"method":"ping"}',
        b'\xef\xbb\xbf{"jsonrpc":"2.0","id":1,"method":"ping"}',
        rpc("ping"), rpc("ping", []), rpc("ping", 0), rpc("ping", ""), rpc("ping", "x"),
        rpc("ping", [1]), rpc("ping", True),
        rpc("initialize"), rpc("initialize", {"protocolVersion": "2025-03-26"}),
        rpc("initialize", {"protocolVersion": "1999-01-01"}),
        rpc("initialize", {"protocolVersion": {"a": 1}}),
        rpc("tools/list"), rpc("resources/list"), rpc("tools/call"),
        rpc("tools/call", {"name": 3}), rpc("tools/call", {"name": "services", "arguments": [1]}),
    ]
    for body in bodies:
        both(python, rust, body, auth)
    compare(python, rust)


def bad_calls() -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = [
        ("list_gateways", {}), ("list_gateways", None), ("list_gateways", {"gateway": 1}),
        ("reboot", {}), ("set'point", {}), ('a"b\n\u00fc\u200b', {}), ("", {}),
    ]
    for tool in MaintenanceTool:
        calls.append((tool.value, {}))
        calls.append((tool.value, {"gateway": B, "command": "id", "output": 1, "reason": "r"}))
    calls += [("services", {"gateway": g}) for g in (None, "", 7, ["x"], "x" * 128, "x" * 129)]
    calls += [
        ("logs", {"gateway": B, "lines": v})
        for v in (None, 0, 1, 200, 201, -1, 5.0, "5", True, False, 2**70)
    ]
    calls += [
        ("shell", {"gateway": B, "command": v})
        for v in (
            None, "", 7, ["id"], "x", "x" * 2000, "x" * 2001, "a\tb", "a\nb", "a\rb", "a\0b",
            "a\x1bb", "a\x7fb", "a\x9bb", "a\u200eb", "a\u202ab", "a\u2066b", "ä ö", "a\u2028b",
        )
    ]
    calls += [
        ("control_probe", {"gateway": B, "output": o, "reason": r})
        for o, r in (
            (0, "r"), (-1, "r"), (True, "r"), (1.0, "r"), ("1", "r"), (2**31 - 1, "r"),
            (2**31, "r"), (1, ""), (1, "  "), (1, 7), (1, None), (1, "a\nb"), (1, "x" * 200),
            (1, "x" * 201), (1, "  kalt  "),
        )
    ]
    return calls


def test_mcp_refusals(make_sides: MakeSides, seed: Seed) -> None:
    """Without a grant for the gateway: every argument check and `no_grant`."""

    python, rust = make_sides()
    auth = f"Bearer {seed.mcp['techniker']}"
    for name, arguments in bad_calls():
        both(python, rust, rpc("tools/call", {"name": name, "arguments": arguments}), auth)
    tables = compare(python, rust)
    assert tables["maintenance_requests"] == []
    assert len(tables["maintenance_audit"]) > 20


class Gateway:
    """Answers the next request of one gateway on one side with a scripted reply."""

    def __init__(self, side: Side, token: str, reply: dict[str, Any], seen: set[str]) -> None:
        self.request: dict[str, Any] | None = None
        self.status = 0
        self._thread = threading.Thread(
            target=self._run, args=(side, token, reply, seen), daemon=True
        )
        self._thread.start()

    def _run(self, side: Side, token: str, reply: dict[str, Any], seen: set[str]) -> None:
        headers = {"Authorization": f"Bearer {token}"}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            for item in side.http.get("/v1/maintenance/requests", headers=headers).json():
                if item["tool"] is None or item["request_id"] in seen:
                    continue
                seen.add(item["request_id"])
                self.request = item
                self.status = side.http.post(
                    "/v1/maintenance/results",
                    json={"request_id": item["request_id"], **reply}, headers=headers,
                ).status_code
                return
            time.sleep(0.05)

    def done(self) -> tuple[Any, int]:
        self._thread.join(timeout=15)
        assert self.request is not None
        request = dict(self.request)
        del request["grant"]
        return request, self.status


def output(kind: str, **values: Any) -> dict[str, Any]:
    return {"ok": True, "output": {"kind": kind, **values}}


def shell(exit_code: int | None, timed_out: bool, value: str) -> dict[str, Any]:
    return output(
        "shell", exit_code=exit_code, timed_out=timed_out, truncated=False, duration_ms=12,
        output=value,
    )


REPLIES: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
    ("maintenance", "services", {}, output(
        "services",
        services=[
            {"name": "thermoctl", "present": True, "status": "running", "health": "none",
             "restart_count": 0, "image_digest": "sha256:" + "a" * 64},
            {"name": "agent", "present": False},
        ],
    )),
    ("maintenance", "system_status", {}, output(
        "system_status", agent_version="0.4.2", clock_utc="2026-12-03T10:00:00.5+01:00",
        clock_plausible=True, rtc_present=False, uptime_s=12, load_1m=2, memory_total_bytes=1,
        soc_temperature_c=51.234,
    )),
    ("maintenance", "network", {}, output(
        "network", interfaces=[{"kind": "wifi", "up": True}], default_route=None, dns_servers=2
    )),
    ("maintenance", "zigbee", {}, output(
        "zigbee", snapshot_taken_at=None, coordinator_present=True, routers=1, end_devices=0,
        weak_links=0, nodes=[{"number": 0, "role": "coordinator"}],
    )),
    ("maintenance", "logs", {"lines": 3}, output(
        "logs", source="thermoctl", lines=['Zeile "eins" \u00fc\u001f\u2028', ""], dropped_lines=2
    )),
    ("maintenance", "logs", {"lines": True}, {"ok": False, "rejection": "tool_failed"}),
    ("maintenance", "connectivity_check", {}, output(
        "connectivity_check", checks=[{"name": "fleet_dns", "ok": True, "duration_ms": 4}]
    )),
    ("maintenance", "self_test", {}, output(
        "self_test", checks=[{"name": "docker_socket", "ok": False, "error": "refused"}]
    )),
    ("maintenance", "services", {}, {"ok": True}),
    ("maintenance", "services", {}, {"ok": False, "rejection": "bad_signature"}),
    ("probe", "control_probe_status", {}, output(
        "control_probe_status", outputs=[17, 23], active_output=None, active_until=None,
        last_switch="executed",
    )),
    ("probe", "control_probe", {"output": 17, "reason": " Bad bleibt kalt "}, output(
        "control_probe", accepted=True, rejection=None, ends_at="2026-12-03T12:05:00Z"
    )),
    ("probe", "control_probe", {"output": 17, "reason": "kalt"}, output(
        "control_probe", accepted=False, rejection="unbekannter_ausgang", ends_at=None
    )),
    ("shell", "shell", {"command": "uptime"}, shell(0, False, 'up 3 days "ü"\n\tx\u001b')),
    ("shell", "shell", {"command": "false"}, shell(1, False, "")),
    ("shell", "shell", {"command": "sleep 99"}, shell(None, True, "partial")),
    ("shell", "shell", {"command": "id"}, {"ok": False, "rejection": "class_not_granted"}),
    ("shell", "services", {}, {}),  # a shell grant opens nothing else
    ("maintenance", "shell", {"command": "id"}, {}),  # and no other grant the shell
]


@pytest.mark.parametrize("kind", ["maintenance", "probe", "shell"])
def test_mcp_tools_with_an_answering_gateway(
    make_sides: MakeSides, seed: Seed, kind: str
) -> None:
    python, rust = make_sides()
    auth = f"Bearer {seed.mcp['techniker']}"
    for side in (python, rust):
        answer = side.grant("techniker", apartment_id=A, reason="Störung", hours="1", kind=kind)
        assert answer["status"] == 303
    seen: dict[str, set[str]] = {"python": set(), "rust": set()}
    both(python, rust, rpc("tools/call", {"name": "list_gateways"}), auth)
    for grant_kind, tool, arguments, reply in REPLIES:
        if grant_kind != kind:
            continue
        body = rpc("tools/call", {"name": tool, "arguments": {"gateway": A, **arguments}})
        if not reply:
            both(python, rust, body, auth)
            continue
        found = {}
        for side in (python, rust):
            gateway = Gateway(side, seed.tokens[A], {**reply, "tool": tool}, seen[side.kind])
            found[side.kind] = [post(side, body, auth), list(gateway.done())]
        assert normalize(found["rust"]) == normalize(found["python"]), (tool, arguments)
        assert found["rust"][0]["body"]["result"]["content"][0]["text"] == (
            found["python"][0]["body"]["result"]["content"][0]["text"]
        )
    compare(python, rust)


def test_mcp_timeouts(make_sides: MakeSides, seed: Seed) -> None:
    python, rust = make_sides()
    auth = f"Bearer {seed.mcp['techniker']}"
    for kind in ("probe", "shell"):
        for side in (python, rust):
            side.grant("techniker", apartment_id=A, reason="r", hours="1", kind=kind)
    for tool, arguments in (
        ("services", {}), ("shell", {"command": "id"}),
        ("control_probe", {"output": 1, "reason": "r"}),
    ):
        both(python, rust, rpc("tools/call", {
            "name": tool, "arguments": {"gateway": A, **arguments}
        }), auth)
    tables = compare(python, rust)
    # Shell and probe were withdrawn, the other call stays queued.
    withdrawn = [r for r in tables["maintenance_requests"] if r["result_at"] is not None]
    assert len(withdrawn) == 2
    assert len(tables["maintenance_requests"]) == 3


# -- the device routes and the stream, on the real fleet-server binary -------------


@pytest.fixture
def devices(tmp_path: Path, seed: Seed, processes: Processes, key: Path) -> Iterator[
    tuple[harness.Server, harness.Server, dict[str, str]]
]:
    signer_url, _ = start_signer(processes, "rust", tmp_path / "s", key)
    storage = create_storage(harness.database_url(seed.path))
    store = MaintenanceStore(storage)
    signer = HttpGrantSigner(httpx.Client(base_url=signer_url), SIGNER_TOKEN)
    now = datetime.now(UTC)
    ids: dict[str, str] = {}
    for apartment in (A, B):
        store.create_grant(
            signer, apartment_id=apartment, user_id=seed.users["techniker"],
            username="techniker", reason="r", hours=1, now=now,
        )
        grant = store.active_grant(apartment, seed.users["techniker"], now, ToolClass.SEE)
        assert grant is not None
        for name, at in (("open", now), ("late", now - timedelta(minutes=3)), ("next", now)):
            request = store.enqueue_call(
                grant, MaintenanceTool.LOGS, 5, "techniker", at + timedelta(microseconds=len(ids))
            )
            ids[f"{name}-{apartment}"] = request.request_id
    storage.engine.dispose()
    servers = []
    for kind in ("python", "rust"):
        url = harness.clone(seed.path, tmp_path / f"device-{kind}.db")
        keys = {"FLEET_TOTP_KEY": os.environ["FLEET_TOTP_KEY"]}
        server = harness.Server(kind, url, tmp_path / f"device-{kind}", keys)
        server.start()
        servers.append(server)
    yield servers[0], servers[1], ids
    for server in servers:
        server.stop()


def test_device_routes(
    devices: tuple[harness.Server, harness.Server, dict[str, str]], seed: Seed
) -> None:
    python, rust, ids = devices
    own, other = ids[f"open-{A}"], ids[f"open-{B}"]
    a, b = f"Bearer {seed.tokens[A]}", f"Bearer {seed.tokens[B]}"
    wrong = f"Bearer agent_{A}_{'z' * 43}"
    mcp = f"Bearer {seed.mcp['techniker']}"

    def ok(request_id: str, **extra: Any) -> bytes:
        return json.dumps({"request_id": request_id, "ok": True, **extra}).encode()

    cases: list[tuple[str, str, str | None, bytes | None]] = []
    for who in (None, "Basic x", wrong, mcp, a, b):
        cases.append(("GET", "/v1/maintenance/requests", who, None))
    for who in (None, wrong, mcp):
        cases.append(("POST", "/v1/maintenance/results", who, ok(own)))
    results = "/v1/maintenance/results"
    cases += [
        ("POST", results, a, ok(other)),
        ("POST", results, b, ok(own)),
        ("POST", results, a, ok("0" * 32)),
        ("POST", results, a, b"{"),
        ("POST", results, a, b""),
        ("POST", results, a, b"[]"),
        ("POST", results, a, ok("short")),
        ("POST", results, a, ok(own, extra=1)),
        ("POST", results, a, ok(own, rejection="expired")),
        ("POST", results, a, json.dumps({"request_id": own, "ok": False}).encode()),
        ("POST", results, a, ok(own, output={"kind": "nonsense"})),
        ("POST", results, a, ok(own, tool="reboot")),
        ("POST", results, a, ok(own, output={
            "kind": "logs", "source": "thermoctl", "lines": ["x" * 501], "dropped_lines": 0})),
        ("POST", results, a, ok(own, tool="logs", output={
            "kind": "logs", "source": "thermoctl", "lines": ["eine", "zwei ü"],
            "dropped_lines": 1})),
        # Answered already: accepted and dropped.
        ("POST", results, a, json.dumps(
            {"request_id": own, "ok": False, "rejection": "revoked"}).encode()),
        # Expired is not delivered, but its answer is kept.
        ("POST", results, a, ok(ids[f"late-{A}"])),
        ("POST", results, b, ok(other, tool="shell", output={
            "kind": "shell", "exit_code": 0, "timed_out": False, "truncated": False,
            "duration_ms": 1, "output": "never-stored"})),
        ("GET", "/v1/maintenance/requests", a, None),
        ("GET", "/v1/maintenance/requests", b, None),
        ("PUT", results, a, ok(own)),
        ("GET", results, a, None),
    ]
    statuses = set()
    for method, path, who, body in cases:
        answers = []
        for server in (python, rust):
            headers = {"Content-Type": "application/json"}
            if who is not None:
                headers["Authorization"] = who
            response = httpx.request(method, server.base + path, headers=headers, content=body)
            content: Any = response.content
            if response.status_code == 422:
                content = None  # pydantic's wording is not reproduced
            answers.append((
                response.status_code, response.headers.get("content-type"),
                response.headers.get("www-authenticate"), content,
            ))
        assert answers[1] == answers[0], (method, path, who, body)
        statuses.add(answers[0][0])
    assert statuses >= {200, 204, 401, 403, 404, 405, 422}
    tables = harness.dump(python.url)
    assert mask(harness.dump(rust.url)) == mask(tables)
    assert "never-stored" not in json.dumps(tables, default=str)


def test_stream_events(
    devices: tuple[harness.Server, harness.Server, dict[str, str]], seed: Seed
) -> None:
    python, rust, ids = devices

    def events(server: harness.Server, token: str) -> list[str]:
        headers = {"Authorization": f"Bearer {token}"}
        data = b""
        deadline = time.monotonic() + 3.5
        with httpx.stream(
            "GET", f"{server.base}/v1/commands", headers=headers, timeout=5
        ) as response:
            try:
                for chunk in response.iter_raw():
                    data += chunk
                    if time.monotonic() > deadline:
                        break
            except httpx.ReadTimeout:
                pass
        found = [e for e in data.decode().split("\r\n\r\n") if e and not e.startswith(":")]
        return [re.sub(r"id: [0-9a-f]+\.", "id: <epoch>.", e) for e in found]

    for apartment in (A, B):
        expected = events(python, seed.tokens[apartment])
        assert events(rust, seed.tokens[apartment]) == expected
        sent = [json.loads(e.split("data: ")[1].split("\r\n")[0]) for e in expected]
        assert [s["request_id"] for s in sent] == [
            ids[f"open-{apartment}"], ids[f"next-{apartment}"]
        ]
    assert mask(harness.dump(rust.url)) == mask(harness.dump(python.url))


# -- the signer service itself ----------------------------------------------------


def grant_body(classes: list[str], start: float = 0, seconds: float = 3600, **extra: Any) -> bytes:
    begin = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=start)
    value = {
        "grant_id": "0123456789abcdef0123456789abcdef", "apartment_id": A, "classes": classes,
        "person": "Jürgen", "reason": "r\u001f\u2028\"", "not_before": begin.isoformat(),
        "expires_at": (begin + timedelta(seconds=seconds)).isoformat(), **extra,
    }
    return json.dumps(value).encode()


@pytest.mark.parametrize("key_from", ["python", "rust"])
def test_signer_service(tmp_path: Path, processes: Processes, key_from: str) -> None:
    key = tmp_path / "key.pem"
    public = keygen(key_from, key)
    assert key.stat().st_mode & 0o777 == 0o600
    signers = [
        start_signer(processes, kind, tmp_path / kind, key, shells=2, fixes=1)
        for kind in ("python", "rust")
    ]
    bearer = f"Bearer {SIGNER_TOKEN}"
    offset = (datetime.now(UTC) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.25+02:00")
    end = (datetime.now(UTC) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+02:00")
    cases: list[tuple[str | None, bytes]] = [
        (bearer, grant_body(["see", "check"])),
        (SIGNER_TOKEN, grant_body(["see"])),
        (None, grant_body(["see"])),
        (f"bearer {SIGNER_TOKEN}", grant_body(["see"])),
        (f"Bearer {SIGNER_TOKEN}x", grant_body(["see"])),
        (None, b"{"),
        (None, grant_body(["root"])),
        (bearer, grant_body([])),
        (bearer, grant_body(["see", "see"])),
        (bearer, grant_body(["see"], seconds=86400)),
        (bearer, grant_body(["see"], seconds=86401)),
        (bearer, grant_body(["see"], seconds=0)),
        (bearer, grant_body(["see"], start=-290)),
        (bearer, grant_body(["see"], start=-310)),
        (bearer, grant_body(["see"], start=310)),
        # Starts within the tolerance and has already ended: signed by both.
        (bearer, grant_body(["see"], start=-240, seconds=60)),
        (bearer, grant_body(["see"], extra=1)),
        (bearer, grant_body(["see"], grant_id="x")),
        (bearer, grant_body(["see"], not_before=offset, expires_at=end)),
        (bearer, grant_body(["shell", "see"], seconds=60)),
        (bearer, grant_body(["shell"], seconds=3601)),
        (bearer, grant_body(["shell"])),
        (bearer, grant_body(["shell"])),
        (bearer, grant_body(["shell"])),
        (bearer, grant_body(["see", "fix"], seconds=3601)),
        (bearer, grant_body(["see", "fix"])),
        (bearer, grant_body(["see", "fix"])),
    ]
    statuses = []
    for authorization, body in cases:
        answers = []
        for url, _ in signers:
            headers = {"Content-Type": "application/json"}
            if authorization is not None:
                headers["Authorization"] = authorization
            response = httpx.post(f"{url}/v1/sign", headers=headers, content=body)
            answers.append((
                response.status_code,
                None if response.status_code == 422 else response.content,
            ))
        assert answers[1] == answers[0], (authorization, body)
        statuses.append(answers[0][0])
    assert set(statuses) == {200, 401, 422, 429}
    public_keys = [httpx.get(f"{url}/v1/public-key").content for url, _ in signers]
    assert public_keys[0] == public_keys[1]
    assert json.loads(public_keys[0]) == {"public_key": public}

    def lines(path: Path) -> list[str]:
        return [
            re.sub(r'("signed_at": ")[^"]+', r"\1", line) for line in path.read_text().splitlines()
        ]

    assert lines(signers[0][1]) == lines(signers[1][1])
    assert len(lines(signers[0][1])) == statuses.count(200)

    # A log that cannot be read refuses budgeted grants on both.
    for broken in (
        "nonsense\n", '{"classes": ["shell"]}\n', '[]\n',
        '{"signed_at": "2026-01-01T00:00:00", "classes": ["shell"]}\n',
        '{"signed_at": "2999-01-01T00:00:00+00:00", "classes": ["shell"]}\n' * 2,
    ):
        answers = []
        for url, audit in signers:
            audit.write_text(broken)
            response = httpx.post(
                f"{url}/v1/sign",
                headers={"Authorization": bearer, "Content-Type": "application/json"},
                content=grant_body(["shell"], seconds=60),
            )
            answers.append((response.status_code, response.content))
        assert answers[1] == answers[0], broken
        assert answers[0][0] in (429, 503)


def test_signer_refuses_to_start(tmp_path: Path) -> None:
    key = tmp_path / "key.pem"
    keygen("rust", key)
    results = []
    for command in ([sys.executable, "-m", "fleet.maintenance_signer"],
                    [binary("fleet-maintenance-signer")]):
        for token in ("", "x" * 23):
            run = subprocess.run(
                [*command, "serve", "--key", str(key), "--audit-log", str(tmp_path / "a"),
                 "--port", "1"],
                cwd=harness.REPOSITORY, capture_output=True, timeout=30,
                env=environment(FLEET_MAINTENANCE_SIGNER_TOKEN=token),
            )
            results.append((run.returncode, run.stderr.strip()))
        again = subprocess.run(
            [*command, "keygen", "--out", str(key)], cwd=harness.REPOSITORY,
            capture_output=True, timeout=30, env=environment(),
        )
        assert again.returncode != 0
    assert results[:2] == results[2:]
    assert results[0][0] == 2

