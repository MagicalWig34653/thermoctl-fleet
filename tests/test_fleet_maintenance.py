"""thermoctl-fleet-mcp on the fleet side: grant, personal MCP token, the MCP
endpoint, the separate signer, delivery to the agent -- and one real end-to-end
run (TLS fleet server, the agent's own SSE client and executor, an MCP client).

Runs against a real, migrated SQLite database and the real login flow, like the
other `tests/test_ui_*.py` modules. Passwords, TOTP secrets and keys are generated
at runtime.
"""

from __future__ import annotations

import json
import re
import secrets
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import text

from agent.commands_channel import MaintenanceReceived, receive_commands
from agent.maintenance import MaintenanceExecutor, report_maintenance_result
from agent.transport import build_client
from fleet import inventory_mcp
from fleet.maintenance import GrantError, MaintenanceStore, get_grant_signer, take_shell_output
from fleet.maintenance_signer import (
    DEFAULT_MAX_FIX_GRANTS_PER_HOUR,
    DEFAULT_MAX_SHELL_GRANTS_PER_HOUR,
    HttpGrantSigner,
    create_signer_app,
)
from fleet.storage import AdminOutcome, Storage, create_storage, get_storage, upgrade
from fleet.ui_account import reserve_confirmation
from fleet.ui_auth import generate_totp_secret, hash_password
from protocol.maintenance import (
    MCP_SERVER_NAME,
    SHELL_COMMAND_TIMEOUT_S,
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    RejectionReason,
    ShellOutput,
    ToolClass,
)
from tests.conftest import ensure_admin_role, set_apartment_token, store_encrypted_totp_secret
from tests.maintenance_fixtures import SEEDED, RecordingProbe, seeded_sources
from tests.tls_support import run_tls_fleet_app

USERNAME = "techniker"
APARTMENT = "house7-a03"
OTHER_APARTMENT = "house9-b01"
MCP = "/mcp/maintenance"


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/maintenance-test.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def password() -> str:
    return secrets.token_urlsafe(16)


@pytest.fixture
def totp_secret() -> str:
    return generate_totp_secret()


@pytest.fixture
def signer_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def signer_token() -> str:
    return secrets.token_urlsafe(24)


@pytest.fixture
def signer_app(tmp_path: Path, signer_key: Ed25519PrivateKey, signer_token: str) -> Any:
    return create_signer_app(signer_key, signer_token, tmp_path / "signer-audit.jsonl")


@pytest.fixture
def user_id(storage: Storage, password: str, totp_secret: str) -> int:
    record = storage.create_ui_user(
        username=USERNAME,
        password_hash=hash_password(password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    return record.id


@pytest.fixture
def client(
    storage: Storage, signer_app: Any, signer_token: str, totp_secret: str
) -> Iterator[TestClient]:
    from fleet.app import app

    signer_client = TestClient(signer_app, base_url="http://signer")
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_grant_signer] = lambda: HttpGrantSigner(
        signer_client, signer_token
    )
    try:
        test_client = TestClient(app, base_url="https://testserver")
        _FACTORS[test_client] = (storage, totp_secret)
        yield test_client
    finally:
        _FACTORS.clear()
        app.dependency_overrides.pop(get_storage, None)
        app.dependency_overrides.pop(get_grant_signer, None)


# What `_fresh_code` needs, per test client.
_FACTORS: dict[TestClient, tuple[Storage, str]] = {}


def _fresh_code(client: TestClient) -> str:
    """A code the server accepts now: the replay guard is reset, so one test can
    confirm several times within one 30 s step."""

    storage, secret = _FACTORS[client]
    with storage.session() as session:
        session.execute(text("UPDATE ui_users SET last_totp_step = NULL"))
    return pyotp.TOTP(secret).at(datetime.now(UTC))


def _hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"field {name!r} missing"
    return match.group(1)


def _login(client: TestClient, password: str, totp_secret: str) -> None:
    page = client.get("/ui/login")
    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "totp_code": pyotp.TOTP(totp_secret).at(datetime.now(UTC)),
            "pre_csrf": _hidden(page.text, "pre_csrf"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def _make_apartment(storage: Storage, apartment_id: str) -> None:
    property_ = storage.create_property(f"House {apartment_id}", "Sample Street 7")
    storage.create_apartment(
        apartment_id,
        property_id=property_.id,
        label=apartment_id,
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )


def _device_token(storage: Storage, apartment_id: str) -> str:
    token = f"agent_{apartment_id}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, apartment_id, token)
    return token


def _csrf(client: TestClient) -> str:
    page = client.get("/ui/maintenance")
    assert page.status_code == 200
    return _hidden(page.text, "csrf_token")


def _grant(
    client: TestClient, apartment_id: str = APARTMENT, hours: str = "8", kind: str | None = None
) -> httpx.Response:
    data = {
        "apartment_id": apartment_id,
        "reason": "Zigbee-Netz instabil",
        "hours": hours,
        "csrf_token": _csrf(client),
        "totp_code": _fresh_code(client),
    }
    if kind is not None:
        data["kind"] = kind
    return client.post("/ui/maintenance/grants", data=data, follow_redirects=False)


def _mcp_token(client: TestClient, totp_secret: str) -> str:
    response = client.post(
        "/ui/maintenance/tokens",
        data={
            # Next TOTP step: the login already used the current one (replay guard).
            "totp_code": pyotp.TOTP(totp_secret).at(datetime.now(UTC) + timedelta(seconds=30)),
            "csrf_token": _csrf(client),
        },
    )
    assert response.status_code == 200, response.text
    match = re.search(r'data-mcp-token="(fmcp_[^"]+)"', response.text)
    assert match is not None
    return match.group(1)


def _rpc(
    client: TestClient | httpx.Client,
    token: str | None,
    method: str,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return client.post(
        MCP,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=headers,
    )


def _tool(
    client: TestClient | httpx.Client, token: str, name: str, **arguments: Any
) -> dict[str, Any]:
    response = _rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "result" in body, body
    return body["result"]  # type: ignore[no-any-return]


@pytest.fixture
def ready(
    client: TestClient, storage: Storage, user_id: int, password: str, totp_secret: str
) -> str:
    """Logged in, two apartments, an active grant for APARTMENT, an MCP token."""

    _make_apartment(storage, APARTMENT)
    _make_apartment(storage, OTHER_APARTMENT)
    _login(client, password, totp_secret)
    assert _grant(client).status_code == 303
    return _mcp_token(client, totp_secret)


class _FakeAgent:
    """Answers maintenance requests over the agent's poll endpoint, with the real
    executor and seeded sources -- for the TestClient-only tests. The real SSE
    path runs in `test_end_to_end_over_tls_and_sse` below."""

    def __init__(self, client: TestClient, token: str, executor: MaintenanceExecutor) -> None:
        self._client = client
        self._token = token
        self._executor = executor
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _FakeAgent:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        headers = {"Authorization": f"Bearer {self._token}"}
        while not self._stop.is_set():
            response = self._client.get("/v1/maintenance/requests", headers=headers)
            for raw in response.json():
                result = self._executor.handle(MaintenanceRequest.model_validate(raw))
                self._client.post(
                    "/v1/maintenance/results",
                    content=result.model_dump_json(),
                    headers={**headers, "Content-Type": "application/json"},
                ).raise_for_status()
            self._stop.wait(0.05)


def _executor(
    tmp_path: Path, key: Ed25519PrivateKey, apartment: str = APARTMENT, **overrides: object
) -> MaintenanceExecutor:
    return MaintenanceExecutor(
        apartment_id=apartment,
        public_key=key.public_key(),
        state_path=tmp_path / f"{apartment}-maintenance-state.json",
        local_log_path=tmp_path / f"{apartment}-local.log",
        sources=seeded_sources(tmp_path / apartment, **overrides),
    )


@pytest.fixture(autouse=True)
def _short_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_WAIT_S", "10")


# -- MCP protocol basics ---------------------------------------------------------


def test_initialize_and_tools_list_name_the_closed_tool_list(
    client: TestClient, ready: str
) -> None:
    init = _rpc(client, ready, "initialize", {"protocolVersion": "2025-06-18"}).json()
    assert init["result"]["serverInfo"]["name"] == MCP_SERVER_NAME
    assert "Anweisung" in init["result"]["instructions"]

    tools = _rpc(client, ready, "tools/list").json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    gateway_tools = {tool.value for tool in MaintenanceTool} | {"list_gateways"}
    assert names == gateway_tools | inventory_mcp.TOOL_NAMES
    for tool in tools:
        if tool["name"] in gateway_tools - {"list_gateways"}:
            assert "gateway" in tool["inputSchema"]["required"]

    notification = client.post(
        MCP,
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {ready}"},
    )
    assert notification.status_code == 202
    assert _rpc(client, ready, "ping").json()["result"] == {}
    assert _rpc(client, ready, "resources/list").json()["error"]["code"] == -32601


def test_malformed_rpc_is_answered_with_an_error(client: TestClient, ready: str) -> None:
    response = client.post(MCP, content=b"{not json", headers={"Authorization": f"Bearer {ready}"})
    assert response.json()["error"]["code"] == -32700
    response = client.post(MCP, json=[1, 2], headers={"Authorization": f"Bearer {ready}"})
    assert response.json()["error"]["code"] == -32600
    unknown = _tool(client, ready, "set_setpoint", gateway=APARTMENT)
    assert unknown["isError"] is True


def test_list_gateways_shows_only_own_active_grants(client: TestClient, ready: str) -> None:
    result = _tool(client, ready, "list_gateways")
    gateways = result["structuredContent"]["gateways"]
    assert [g["gateway"] for g in gateways] == [APARTMENT]
    assert gateways[0]["reason"] == "Zigbee-Netz instabil"


# -- every tool through fleet, seeded data stays out ---------------------------


_OWN_GRANT = (MaintenanceTool.SHELL, MaintenanceTool.CONTROL_PROBE)


def test_every_tool_through_mcp_keeps_seeded_data_out(
    client: TestClient,
    storage: Storage,
    ready: str,
    tmp_path: Path,
    signer_key: Ed25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_WAIT_S", "120")  # a busy runner is slow
    device = _device_token(storage, APARTMENT)
    with _FakeAgent(client, device, _executor(tmp_path, signer_key)):
        for tool in MaintenanceTool:
            if tool in _OWN_GRANT:  # own grant, own tests below
                continue
            arguments: dict[str, Any] = {"gateway": APARTMENT}
            if tool == MaintenanceTool.LOGS:
                arguments["lines"] = 50
            result = _tool(client, ready, tool.value, **arguments)
            assert result["isError"] is False, result
            # The clock may show the digits of a seeded value ("10:00:23.71...").
            text = re.sub(
                r"\d{4}-\d\d-\d\dT[\d:.]+", "<time>", json.dumps(result, ensure_ascii=False)
            )
            for seeded in SEEDED:
                assert seeded not in text, f"{seeded!r} leaked through {tool}"

    audit = MaintenanceStore(storage).list_audit(APARTMENT)
    assert {entry.tool for entry in audit} >= {
        tool.value for tool in MaintenanceTool if tool not in _OWN_GRANT
    }
    assert all(entry.person == USERNAME for entry in audit)


def test_gateway_that_does_not_answer_times_out(
    client: TestClient, ready: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_WAIT_S", "0.3")
    result = _tool(client, ready, "services", gateway=APARTMENT)
    assert result["isError"] is True
    assert "nicht geantwortet" in result["content"][0]["text"]


def test_agent_rejection_is_passed_on(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path
) -> None:
    device = _device_token(storage, APARTMENT)
    wrong_key = Ed25519PrivateKey.generate()  # the agent trusts a different signer
    with _FakeAgent(client, device, _executor(tmp_path, wrong_key)):
        result = _tool(client, ready, "services", gateway=APARTMENT)
    assert result["isError"] is True
    assert result["structuredContent"]["rejection"] == RejectionReason.BAD_SIGNATURE


# -- grant rules -------------------------------------------------------------------


def test_foreign_gateway_without_grant_gets_no_request(
    client: TestClient, storage: Storage, ready: str
) -> None:
    result = _tool(client, ready, "services", gateway=OTHER_APARTMENT)
    assert result["isError"] is True
    assert "Freigabe" in result["content"][0]["text"]
    assert MaintenanceStore(storage).pending_requests(OTHER_APARTMENT, datetime.now(UTC)) == []
    unknown = _tool(client, ready, "services", gateway="does-not-exist")
    assert unknown["isError"] is True


def test_revoke_stops_fleet_and_tells_the_agent(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    store = MaintenanceStore(storage)
    grant = store.list_active_grants(datetime.now(UTC))[0]
    response = client.post(
        f"/ui/maintenance/grants/{grant.grant_id}/revoke",
        data={"csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303

    result = _tool(client, ready, "services", gateway=APARTMENT)
    assert result["isError"] is True
    assert store.list_active_grants(datetime.now(UTC)) == []

    pending = store.pending_requests(APARTMENT, datetime.now(UTC))
    assert [p.revoke_grant_id for p in pending] == [grant.grant_id]
    executor = _executor(tmp_path, signer_key)
    assert executor.handle(pending[0]).ok is True
    # A compromised fleet replaying the old signed grant is refused by the agent.
    replay = MaintenanceRequest(
        request_id=secrets.token_hex(16),
        expires_at=datetime.now(UTC) + timedelta(minutes=2),
        tool=MaintenanceTool.SERVICES,
        grant=grant.signed,
    )
    assert executor.handle(replay).rejection == RejectionReason.REVOKED


def test_grant_duration_is_capped_and_needs_a_reason(client: TestClient, ready: str) -> None:
    assert _grant(client, hours="25").status_code == 400
    assert _grant(client, hours="0").status_code == 400
    response = client.post(
        "/ui/maintenance/grants",
        data={"apartment_id": APARTMENT, "reason": " ", "hours": "8", "csrf_token": _csrf(client)},
    )
    assert response.status_code == 400
    assert _grant(client, apartment_id="does-not-exist").status_code == 400


def test_grant_needs_csrf(client: TestClient, ready: str) -> None:
    response = client.post(
        "/ui/maintenance/grants",
        data={"apartment_id": APARTMENT, "reason": "x", "hours": "8", "csrf_token": "wrong"},
    )
    assert response.status_code == 403


def test_without_signer_no_grant_is_issued(
    client: TestClient, storage: Storage, ready: str
) -> None:
    from fleet.app import app

    app.dependency_overrides[get_grant_signer] = lambda: None
    response = _grant(client, apartment_id=OTHER_APARTMENT)
    assert response.status_code == 503
    assert "Signierdienst" in response.text
    grants = MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
    assert [g.apartment_id for g in grants] == [APARTMENT]


def test_signer_refuses_more_than_24_hours_and_wrong_token(
    signer_app: Any, signer_token: str, tmp_path: Path
) -> None:
    signer = TestClient(signer_app, base_url="http://signer")
    now = datetime.now(UTC)
    body = {
        "grant_id": secrets.token_hex(16),
        "apartment_id": APARTMENT,
        "classes": ["see"],
        "person": USERNAME,
        "reason": "x",
        "not_before": now.isoformat(),
        "expires_at": (now + timedelta(hours=25)).isoformat(),
    }
    headers = {"Authorization": f"Bearer {signer_token}"}
    assert signer.post("/v1/sign", json=body, headers=headers).status_code == 422
    body["expires_at"] = (now + timedelta(hours=8)).isoformat()
    assert (
        signer.post("/v1/sign", json=body, headers={"Authorization": "Bearer nope"}).status_code
        == 401
    )
    old = dict(body, not_before=(now - timedelta(hours=2)).isoformat())
    assert signer.post("/v1/sign", json=old, headers=headers).status_code == 422
    ok = signer.post("/v1/sign", json=body, headers=headers)
    assert ok.status_code == 200
    audit = (tmp_path / "signer-audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit) == 1 and json.loads(audit[0])["grant_id"] == body["grant_id"]


def test_fleet_web_service_never_holds_a_private_signing_key() -> None:
    root = Path(__file__).resolve().parent.parent / "fleet"
    offenders = [
        path.name
        for path in root.glob("*.py")
        if "Ed25519PrivateKey" in path.read_text(encoding="utf-8")
        and path.name != "maintenance_signer.py"
    ]
    assert offenders == []


# -- token separation ---------------------------------------------------------------


def test_token_separation(client: TestClient, storage: Storage, ready: str) -> None:
    device = _device_token(storage, APARTMENT)

    # The device token does not open the MCP endpoint ...
    assert _rpc(client, device, "tools/list").status_code == 401
    # ... no token, a made-up fmcp_ token and a thermoctl-mcp-looking token neither.
    assert _rpc(client, None, "tools/list").status_code == 401
    assert _rpc(client, "fmcp_" + secrets.token_urlsafe(32), "tools/list").status_code == 401
    assert _rpc(client, "tctl_" + secrets.token_urlsafe(32), "tools/list").status_code == 401
    # The UI session cookie alone is not an MCP login.
    response = client.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401
    assert "Bearer" in response.headers["WWW-Authenticate"]

    # The MCP token does not open the device endpoints ...
    headers = {"Authorization": f"Bearer {ready}"}
    assert client.get("/v1/commands", params={"wait": 0}, headers=headers).status_code in {401, 403}
    assert client.get("/v1/maintenance/requests", headers=headers).status_code in {401, 403}
    # ... nor the UI.
    fresh = TestClient(client.app, base_url="https://testserver")
    assert fresh.get("/ui/maintenance", headers=headers, follow_redirects=False).status_code == 303


def test_mcp_token_dies_with_revocation_expiry_and_lock(
    client: TestClient, storage: Storage, ready: str, user_id: int
) -> None:
    store = MaintenanceStore(storage)
    tokens = store.list_tokens(user_id)
    assert len(tokens) == 1
    response = client.post(
        f"/ui/maintenance/tokens/{tokens[0].id}/revoke",
        data={"csrf_token": _csrf(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert _rpc(client, ready, "tools/list").status_code == 401

    raw, _ = store.create_token(user_id, datetime.now(UTC) - timedelta(days=40), days=30)
    assert _rpc(client, raw, "tools/list").status_code == 401


def test_mcp_token_needs_a_fresh_second_factor(
    client: TestClient, ready: str, totp_secret: str
) -> None:
    response = client.post(
        "/ui/maintenance/tokens",
        data={"totp_code": "000000", "csrf_token": _csrf(client)},
    )
    assert response.status_code == 400
    assert "data-mcp-token" not in response.text


def test_mcp_user_needs_the_maintenance_permission(
    client: TestClient, storage: Storage, ready: str, user_id: int
) -> None:
    from fleet.permissions import Permission

    role = storage.create_ui_role("Nur Ansicht", frozenset({Permission.VIEW}))
    # A second administrator, otherwise demoting the only one is refused.
    admin = ensure_admin_role(storage)
    storage.create_ui_user("zweiter", "h", "", datetime.now(UTC), role_id=admin)
    assert storage.change_ui_user_role(user_id, role.id, datetime.now(UTC)) is AdminOutcome.OK
    assert _rpc(client, ready, "tools/list").status_code == 403
    assert client.get("/ui/maintenance").status_code == 403


# -- delivery to the agent ----------------------------------------------------------


def test_device_endpoints_are_scoped_to_the_own_apartment(
    client: TestClient, storage: Storage, ready: str
) -> None:
    store = MaintenanceStore(storage)
    grant = store.list_active_grants(datetime.now(UTC))[0]
    request = store.enqueue_call(grant, MaintenanceTool.SERVICES, None, USERNAME, datetime.now(UTC))
    other = _device_token(storage, OTHER_APARTMENT)
    headers = {"Authorization": f"Bearer {other}", "Content-Type": "application/json"}
    assert client.get("/v1/maintenance/requests", headers=headers).json() == []
    forged = MaintenanceResult(
        request_id=request.request_id, ok=False, rejection=RejectionReason.TOOL_FAILED
    )
    response = client.post(
        "/v1/maintenance/results", content=forged.model_dump_json(), headers=headers
    )
    assert response.status_code == 404


def test_end_to_end_over_tls_and_sse(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    """The real agent path: SSE `event: maintenance` on `GET /v1/commands`, the
    agent's own stream client, executor and result upload, over TLS."""

    from fleet.app import app

    device = _device_token(storage, APARTMENT)
    executor = _executor(tmp_path, signer_key)
    stop = threading.Event()
    errors: list[BaseException] = []

    with run_tls_fleet_app(app, tmp_path / "tls") as (base_url, ca_file):

        def agent() -> None:
            try:
                with build_client(base_url, ca_file=ca_file, timeout=20.0) as http:
                    http.headers["Authorization"] = f"Bearer {device}"
                    stream = receive_commands(http, tmp_path / "last-event-id")
                    for item in stream:
                        if isinstance(item, MaintenanceReceived):
                            report_maintenance_result(http, executor.handle(item.request))
                        if stop.is_set():
                            stream.close()
                            return
            except BaseException as error:  # pragma: no cover - surfaced below
                errors.append(error)

        thread = threading.Thread(target=agent, daemon=True)
        thread.start()
        result = _tool(client, ready, "zigbee", gateway=APARTMENT)
        stop.set()
        # One more event so the agent loop wakes up and sees `stop`.
        _tool(client, ready, "services", gateway=APARTMENT)
        thread.join(timeout=15)

    assert errors == []
    assert result["isError"] is False, result
    assert result["structuredContent"]["output"]["coordinator_present"] is True
    text = json.dumps(result, ensure_ascii=False)
    for seeded in SEEDED:
        assert seeded not in text


def test_maintenance_permission_has_a_label_and_the_users_page_renders(
    client: TestClient, ready: str
) -> None:
    from fleet.permissions import Permission
    from fleet.ui_users import PERMISSION_LABELS

    assert set(PERMISSION_LABELS) == set(Permission)
    page = client.get("/ui/users")
    assert page.status_code == 200
    assert "Wartungszugang" in page.text


# -- review fixes: TOTP brute force, odd durations, busy cap, lock ------------------


def test_wrong_token_code_counts_against_the_lockout_and_a_lock_refuses(
    client: TestClient, storage: Storage, ready: str, user_id: int, totp_secret: str
) -> None:
    before = storage.get_ui_user_by_id(user_id)
    assert before is not None
    response = client.post(
        "/ui/maintenance/tokens", data={"totp_code": "000000", "csrf_token": _csrf(client)}
    )
    assert response.status_code == 400
    after = storage.get_ui_user_by_id(user_id)
    assert after is not None and after.failed_attempts == before.failed_attempts + 1

    # Locked (threshold 1 locks at once): even a correct code mints no token.
    storage.record_ui_login_failure(user_id, datetime.now(UTC), 1, 3600, 3600)
    code = pyotp.TOTP(totp_secret).at(datetime.now(UTC) + timedelta(seconds=60))
    response = client.post(
        "/ui/maintenance/tokens", data={"totp_code": code, "csrf_token": _csrf(client)}
    )
    assert response.status_code in (400, 303)
    assert "data-mcp-token" not in response.text


@pytest.mark.parametrize("hours", ["nan", "inf", "-inf", "abc"])
def test_grant_duration_must_be_a_finite_number(
    client: TestClient, storage: Storage, ready: str, hours: str
) -> None:
    assert _grant(client, apartment_id=OTHER_APARTMENT, hours=hours).status_code == 400
    grants = MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
    assert [g.apartment_id for g in grants] == [APARTMENT]


def test_too_many_waiting_calls_are_refused_as_busy(
    client: TestClient, ready: str, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fleet.maintenance_mcp as mcp

    monkeypatch.setitem(mcp._waiting, user_id, mcp._MAX_PARALLEL_CALLS)
    result = _tool(client, ready, "services", gateway=APARTMENT)
    assert result["isError"] is True
    assert "Zu viele gleichzeitige Aufrufe" in result["content"][0]["text"]
    assert mcp._waiting[user_id] == mcp._MAX_PARALLEL_CALLS  # nothing leaked


def test_temporarily_locked_user_cannot_use_the_mcp(
    client: TestClient, storage: Storage, ready: str, user_id: int
) -> None:
    assert _rpc(client, ready, "tools/list").status_code == 200
    storage.record_ui_login_failure(user_id, datetime.now(UTC), 1, 3600, 3600)
    assert _rpc(client, ready, "tools/list").status_code == 401


# -- the restricted shell (owner decision 2026-12-03, question 9; card 068303EB) ----


def _shell_ready(client: TestClient) -> None:
    assert _grant(client, hours="1", kind="shell").status_code == 303


def test_shell_grant_is_its_own_and_lasts_at_most_one_hour(
    client: TestClient, storage: Storage, ready: str
) -> None:
    too_long = _grant(client, hours="2", kind="shell")
    assert too_long.status_code == 400
    assert "1 Stunde" in too_long.text
    _shell_ready(client)
    grants = MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
    assert sorted(tuple(g.classes) for g in grants) == [
        (ToolClass.SEE, ToolClass.CHECK),
        (ToolClass.SHELL,),
    ]
    shell = next(g for g in grants if g.classes == (ToolClass.SHELL,))
    assert shell.expires_at - datetime.now(UTC) <= timedelta(hours=1)
    page = client.get("/ui/maintenance").text
    assert "Befehle ausführen" in page


def test_shell_through_mcp_needs_the_shell_grant(client: TestClient, ready: str) -> None:
    result = _tool(client, ready, "shell", gateway=APARTMENT, command="id")
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "no_grant"
    missing = _tool(client, ready, "shell", gateway=APARTMENT)
    assert missing["isError"] is True
    assert missing["structuredContent"]["error"] == "bad_arguments"


def test_shell_output_reaches_the_caller_but_fleet_keeps_only_command_and_exit_code(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    _shell_ready(client)
    marker = "ausgabe-" + secrets.token_hex(8)

    def runner(command: str, timeout_s: int) -> ShellOutput:
        return ShellOutput(
            exit_code=2, timed_out=False, truncated=False, duration_ms=5, output=marker
        )

    device = _device_token(storage, APARTMENT)
    with _FakeAgent(client, device, _executor(tmp_path, signer_key, shell_runner=runner)):
        result = _tool(client, ready, "shell", gateway=APARTMENT, command="cat /etc/os-release")

    assert result["isError"] is False, result
    assert result["structuredContent"]["output"]["output"] == marker
    assert result["structuredContent"]["output"]["exit_code"] == 2

    # Not stored anywhere in fleet: neither the request queue nor the audit.
    with storage.session() as session:
        rows = session.execute(text("SELECT result_json FROM maintenance_requests")).all()
        audit_rows = session.execute(text("SELECT * FROM maintenance_audit")).all()
    assert rows and all(marker not in (row[0] or "") for row in rows)
    assert all(marker not in repr(row) for row in audit_rows)
    shell_audit = [e for e in MaintenanceStore(storage).list_audit(APARTMENT) if e.tool == "shell"]
    assert [(e.command, e.exit_code, e.status) for e in shell_audit] == [
        ("cat /etc/os-release", 2, "ok")
    ]
    page = client.get("/ui/maintenance").text
    assert "cat /etc/os-release" in page and marker not in page
    # On a phone the table becomes cards without a header row: the exit code
    # carries its label (CSS, from data-label) and says what it means.
    assert '<td data-label="Rückgabe">2 · Befehl meldet Fehler</td>' in page


def test_shell_rejection_is_audited_with_the_command(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path
) -> None:
    _shell_ready(client)
    device = _device_token(storage, APARTMENT)
    wrong_key = Ed25519PrivateKey.generate()
    with _FakeAgent(client, device, _executor(tmp_path, wrong_key)):
        result = _tool(client, ready, "shell", gateway=APARTMENT, command="uptime")
    assert result["structuredContent"]["rejection"] == RejectionReason.BAD_SIGNATURE
    shell_audit = [e for e in MaintenanceStore(storage).list_audit(APARTMENT) if e.tool == "shell"]
    assert [(e.command, e.exit_code) for e in shell_audit] == [("uptime", None)]


def test_shell_answer_that_comes_too_late_is_not_kept(
    client: TestClient, storage: Storage, ready: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller gave up before the gateway answered: the late answer is
    accepted from the device, but its output is dropped, never stored."""

    _shell_ready(client)
    monkeypatch.setenv("FLEET_MAINTENANCE_MCP_SHELL_WAIT_S", "0.2")
    result = _tool(client, ready, "shell", gateway=APARTMENT, command="uptime")
    assert result["structuredContent"]["error"] == "timeout"
    store = MaintenanceStore(storage)
    pending = store.pending_requests(APARTMENT, datetime.now(UTC))
    assert pending == []  # given up: not delivered any more
    marker = "spaet-" + secrets.token_hex(8)
    with storage.session() as session:
        request_id = session.execute(
            text("SELECT request_id FROM maintenance_requests")
        ).scalar_one()
    late = MaintenanceResult(
        request_id=request_id,
        ok=True,
        tool=MaintenanceTool.SHELL,
        output=ShellOutput(
            exit_code=0, timed_out=False, truncated=False, duration_ms=1, output=marker
        ),
    )
    assert store.store_result(APARTMENT, late, datetime.now(UTC)) is True
    with storage.session() as session:
        stored = session.execute(text("SELECT result_json FROM maintenance_requests")).all()
    assert all(marker not in (row[0] or "") for row in stored)


def test_the_shell_answer_does_not_lose_the_race_against_the_mcp_wait() -> None:
    """A command at its limit still answers before fleet stops waiting: limit,
    the runner's stop margin and the agent's grace all fit into the wait."""

    from agent.maintenance import _SHELL_GRACE_S, SHELL_STOP_MARGIN_S
    from fleet.maintenance_mcp import DEFAULT_SHELL_WAIT_S

    worst_case = SHELL_COMMAND_TIMEOUT_S + SHELL_STOP_MARGIN_S + _SHELL_GRACE_S
    assert DEFAULT_SHELL_WAIT_S >= worst_case + 10  # plus delivery over the stream


def _signer_body(classes: list[str], minutes: int = 60) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "grant_id": secrets.token_hex(16),
        "apartment_id": APARTMENT,
        "classes": classes,
        "person": USERNAME,
        "reason": "x",
        "not_before": now.isoformat(),
        "expires_at": (now + timedelta(minutes=minutes)).isoformat(),
    }


def test_the_signer_keeps_a_fleet_wide_budget_for_shell_grants(
    signer_key: Ed25519PrivateKey, signer_token: str, tmp_path: Path
) -> None:
    """A taken-over web service holds the signer token: it may still open the
    shell on a few gateways per hour, not on all of them at once."""

    audit_log = tmp_path / "signer-audit.jsonl"
    old = datetime.now(UTC) - timedelta(hours=1, minutes=1)
    audit_log.write_text(
        json.dumps({"signed_at": old.isoformat(), "classes": ["shell"]}) + "\n",
        encoding="utf-8",
    )  # older than an hour: does not count
    signer = TestClient(
        create_signer_app(signer_key, signer_token, audit_log, max_shell_grants_per_hour=2),
        base_url="http://signer",
    )
    headers = {"Authorization": f"Bearer {signer_token}"}
    for _ in range(2):
        assert (
            signer.post("/v1/sign", json=_signer_body(["shell"]), headers=headers).status_code
            == 200
        )
    refused = signer.post("/v1/sign", json=_signer_body(["shell"]), headers=headers)
    assert refused.status_code == 429
    # Maintenance grants are not part of the shell budget.
    maintenance = _signer_body(["see", "check"], minutes=480)
    assert signer.post("/v1/sign", json=maintenance, headers=headers).status_code == 200
    lines = audit_log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4  # the refused one was not signed, so not logged

    # An unreadable log: no shell grant at all (fail closed).
    audit_log.write_text("kein json\n", encoding="utf-8")
    assert signer.post("/v1/sign", json=_signer_body(["shell"]), headers=headers).status_code == 503


def test_the_ui_says_when_the_signer_refuses_a_shell_grant(
    client: TestClient, ready: str, signer_key: Ed25519PrivateKey, signer_token: str, tmp_path: Path
) -> None:
    for _ in range(DEFAULT_MAX_SHELL_GRANTS_PER_HOUR):
        assert _grant(client, hours="1", kind="shell").status_code == 303
    refused = _grant(client, hours="1", kind="shell")
    assert refused.status_code == 429
    assert "Signierdienst hat abgelehnt" in refused.text


def test_tools_list_describes_the_shell_honestly(client: TestClient, ready: str) -> None:
    tools = _rpc(client, ready, "tools/list").json()["result"]["tools"]
    shell = next(tool for tool in tools if tool["name"] == "shell")
    assert shell["inputSchema"]["required"] == ["gateway", "command"]
    assert "ohne Root" in shell["description"]
    assert "15 s" in shell["description"]


def test_signer_refuses_a_shell_grant_over_one_hour_or_mixed(
    signer_app: Any, signer_token: str, tmp_path: Path
) -> None:
    signer = TestClient(signer_app, base_url="http://signer")
    now = datetime.now(UTC)
    body = {
        "grant_id": secrets.token_hex(16),
        "apartment_id": APARTMENT,
        "classes": ["shell"],
        "person": USERNAME,
        "reason": "x",
        "not_before": now.isoformat(),
        "expires_at": (now + timedelta(minutes=61)).isoformat(),
    }
    headers = {"Authorization": f"Bearer {signer_token}"}
    assert signer.post("/v1/sign", json=body, headers=headers).status_code == 422
    mixed = dict(body, classes=["see", "shell"], expires_at=(now + timedelta(hours=1)).isoformat())
    assert signer.post("/v1/sign", json=mixed, headers=headers).status_code == 422
    ok = dict(body, expires_at=(now + timedelta(hours=1)).isoformat())
    assert signer.post("/v1/sign", json=ok, headers=headers).status_code == 200
    audit = (tmp_path / "signer-audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["classes"] for line in audit] == [["shell"]]


# -- acceptance of card 068303EB: the grant form and the audit, as people read them --


def _form_section(page: str) -> str:
    """The "Basisstation freigeben" panel: where a refusal has to be corrected."""

    start = page.index('id="grant-heading"')
    return page[start : page.index('id="tokens-heading"', start)]


def _input_value(section: str, name: str) -> str | None:
    match = re.search(rf'<input[^>]*name="{name}"[^>]*>', section)
    assert match is not None, name
    value = re.search(r'value="([^"]*)"', match.group(0))
    return value.group(1) if value else None


@pytest.mark.parametrize(("kind", "hours"), [("shell", 1), ("maintenance", 8)])
def test_the_form_defaults_issue_a_grant_for_either_kind(
    client: TestClient, storage: Storage, ready: str, kind: str, hours: int
) -> None:
    """Only gateway, kind and reason chosen: the prefilled duration must fit the
    kind -- a shell grant with the defaults was refused ("höchstens 1 Stunde")."""

    section = _form_section(client.get("/ui/maintenance").text)
    data = {
        "apartment_id": OTHER_APARTMENT,
        "kind": kind,
        "reason": "Abnahme",
        "hours": _input_value(section, "hours") or "",
        "csrf_token": _csrf(client),
        "totp_code": _fresh_code(client),
    }
    response = client.post("/ui/maintenance/grants", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    grant = next(
        g
        for g in MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
        if g.apartment_id == OTHER_APARTMENT
    )
    assert (ToolClass.SHELL in grant.classes) == (kind == "shell")
    remaining = grant.expires_at - datetime.now(UTC)
    assert timedelta(hours=hours) - timedelta(minutes=1) < remaining <= timedelta(hours=hours)
    # Back on the page at the list that now shows (and marks) the new grant.
    assert response.headers["location"] == (
        f"/ui/maintenance?erteilt={grant.grant_id}#grants-heading"
    )


def test_fractions_of_an_hour_are_accepted_and_the_field_says_so(
    client: TestClient, storage: Storage, ready: str
) -> None:
    section = _form_section(client.get("/ui/maintenance").text)
    hours_input = re.search(r'<input[^>]*name="hours"[^>]*>', section)
    assert hours_input is not None
    assert "pattern=" not in hours_input.group(0)
    assert 'inputmode="decimal"' in hours_input.group(0)
    half = _grant(client, apartment_id=OTHER_APARTMENT, hours="0,5", kind="shell")
    assert half.status_code == 303


def test_a_refused_grant_keeps_the_form_and_says_why_at_the_field(
    client: TestClient, storage: Storage, ready: str
) -> None:
    data = {
        "apartment_id": OTHER_APARTMENT,
        "kind": "shell",
        "reason": "Dienst hängt seit gestern",
        "hours": "2",
        "csrf_token": _csrf(client),
    }
    refused = client.post("/ui/maintenance/grants", data=data, follow_redirects=False)
    assert refused.status_code == 400
    section = _form_section(refused.text)
    # Nothing silently changed or emptied.
    assert re.search(rf'<option value="{OTHER_APARTMENT}" selected>', section)
    assert not re.search(rf'<option value="{APARTMENT}" selected>', section)
    assert re.search(r'value="shell" checked', section)
    assert not re.search(r'value="maintenance" checked', section)
    assert _input_value(section, "reason") == "Dienst hängt seit gestern"
    assert _input_value(section, "hours") == "2"
    # The refusal sits in the form, tied to the field to correct ...
    assert "höchstens 1 Stunde" in section
    hours_input = re.search(r'<input[^>]*name="hours"[^>]*>', section)
    assert hours_input is not None
    assert 'aria-invalid="true"' in hours_input.group(0)
    assert 'aria-describedby="grant-error' in hours_input.group(0)
    # ... and the browser lands there, on a phone too, instead of at the top.
    assert 'action="/ui/maintenance/grants#grant-heading"' in section
    head = refused.text[: refused.text.index('id="grant-heading"')]
    assert "Die Freigabe „Befehle ausführen“ dauert" not in head
    grants = MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
    assert [g.apartment_id for g in grants] == [APARTMENT]


def test_a_missing_reason_marks_the_reason_field(client: TestClient, ready: str) -> None:
    data = {
        "apartment_id": OTHER_APARTMENT,
        "kind": "maintenance",
        "reason": " ",
        "hours": "3",
        "csrf_token": _csrf(client),
    }
    section = _form_section(client.post("/ui/maintenance/grants", data=data).text)
    reason = re.search(r'<input[^>]*name="reason"[^>]*>', section)
    assert reason is not None and 'aria-invalid="true"' in reason.group(0)
    assert _input_value(section, "hours") == "3"
    assert re.search(r'value="maintenance" checked', section)


def test_signer_refusals_are_shown_at_the_form(
    client: TestClient, storage: Storage, ready: str
) -> None:
    from fleet.app import app

    for _ in range(DEFAULT_MAX_SHELL_GRANTS_PER_HOUR):
        assert _grant(client, hours="1", kind="shell").status_code == 303
    refused = _grant(client, apartment_id=OTHER_APARTMENT, hours="1", kind="shell")
    assert refused.status_code == 429
    section = _form_section(refused.text)
    assert "Signierdienst hat abgelehnt" in section
    assert re.search(rf'<option value="{OTHER_APARTMENT}" selected>', section)

    app.dependency_overrides[get_grant_signer] = lambda: None
    missing = _grant(client, apartment_id=OTHER_APARTMENT, hours="1", kind="shell")
    assert missing.status_code == 503
    notice = re.search(r'id="grant-error"[^>]*>(.*?)</div></div>', _form_section(missing.text))
    assert notice is not None and "nicht eingerichtet" in notice.group(1)
    assert _form_section(missing.text).count("nicht eingerichtet") == 1  # not twice


def _audit_rows(page: str) -> list[dict[str, str]]:
    """Every audit row as {data-label: visible text} -- what a phone shows."""

    start = page.index('id="audit-heading"')
    rows = []
    for row in re.findall(r"<tr>(.*?)</tr>", page[start:], flags=re.S)[1:]:
        cells = re.findall(r'<td([^>]*)>(.*?)</td>', row, flags=re.S)
        entry = {}
        for attrs, content in cells:
            label = re.search(r'data-label="([^"]+)"', attrs)
            assert label is not None, f"cell without label: {attrs} {content}"
            entry[label.group(1)] = re.sub(r"<[^>]+>", "", content).strip()
        rows.append(entry)
    return rows


def test_the_audit_reads_without_knowing_the_internal_values(
    client: TestClient, storage: Storage, ready: str
) -> None:
    store = MaintenanceStore(storage)
    now = datetime.now(UTC)
    store.audit(USERNAME, APARTMENT, None, "shell", "no_grant", now, command="uptime")
    store.audit(USERNAME, APARTMENT, "g", "shell", "timeout", now, command="df -h")
    store.audit(USERNAME, APARTMENT, "g", "shell", "ok", now, command="true", exit_code=0)
    store.audit(USERNAME, APARTMENT, "g", "shell", "ok", now, command="ls /x", exit_code=2)
    store.audit(
        USERNAME, APARTMENT, "g", "shell", "command_timeout", now, command="sleep 99", exit_code=124
    )
    store.audit(USERNAME, APARTMENT, "g", "services", "ok", now)
    store.audit(USERNAME, APARTMENT, "g", "logs", "bad_signature", now)
    store.audit(USERNAME, APARTMENT, "g", "grant", "revoked", now)
    store.audit(USERNAME, APARTMENT, "g", "kuenftig", "neuer_wert", now)
    page = client.get("/ui/maintenance").text
    rows = _audit_rows(page)
    seen = {(r["Werkzeug"], r["Befehl"], r["Ergebnis"], r["Rückgabe"]) for r in rows}
    assert {
        ("Befehle ausführen", "uptime", "Abgewiesen: keine Freigabe", ""),
        ("Befehle ausführen", "df -h", "Keine Antwort von der Basisstation", ""),
        ("Befehle ausführen", "true", "Ausgeführt", "0 · ohne Fehler"),
        ("Befehle ausführen", "ls /x", "Ausgeführt", "2 · Befehl meldet Fehler"),
        ("Befehle ausführen", "sleep 99", "Abgebrochen: Zeitlimit erreicht", "124 · abgebrochen"),  # noqa: E501
        ("Dienste", "", "Ausgeführt", ""),
        ("Systemprotokoll", "", "Von der Basisstation abgelehnt: Signatur ungültig", ""),
        ("Freigabe", "", "Freigabe widerrufen", ""),
        ("Freigabe", "", "Freigabe erteilt", ""),
        # A value from a newer release: shown as it is rather than hidden.
        ("kuenftig", "", "neuer_wert", ""),
    } <= seen
    audit = page[page.index('id="audit-heading"') :]
    for raw in ("no_grant", "timeout<", ">shell<", ">grant<", ">services<", ">created<", ">ok<"):
        assert raw not in audit, raw


def test_maintenance_tables_label_every_value_on_a_phone(client: TestClient, ready: str) -> None:
    page = client.get("/ui/maintenance").text
    tables = re.findall(r'<div class="([^"]*table-wrap[^"]*)"><table>(.*?)</table>', page, re.S)
    assert len(tables) == 3
    for classes, body in tables:
        assert "labeled-cards" in classes.split(), classes
        for cell in re.findall(r"<td([^>]*)>", body.split("<tbody>", 1)[1]):
            assert "data-label=" in cell, cell
    css = (Path(__file__).resolve().parent.parent / "fleet/static/ui/fleet-ui.css").read_text()
    assert ".labeled-cards tbody td::before{content:attr(data-label)" in css


def test_a_shell_command_stopped_at_its_limit_is_not_ok_in_the_audit(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    _shell_ready(client)

    def runner(command: str, timeout_s: int) -> ShellOutput:
        return ShellOutput(
            exit_code=124, timed_out=True, truncated=False, duration_ms=15000, output=""
        )

    device = _device_token(storage, APARTMENT)
    with _FakeAgent(client, device, _executor(tmp_path, signer_key, shell_runner=runner)):
        result = _tool(client, ready, "shell", gateway=APARTMENT, command="sleep 99")
    assert result["structuredContent"]["output"]["timed_out"] is True
    shell_audit = [e for e in MaintenanceStore(storage).list_audit(APARTMENT) if e.tool == "shell"]
    assert [(e.status, e.exit_code) for e in shell_audit] == [("command_timeout", 124)]


@pytest.mark.parametrize(
    ("apartment_id", "hours", "field"),
    [("does-not-exist", "1", "apartment_id"), (APARTMENT, "eine", "hours")],
)
def test_the_refusal_marks_the_field_it_is_about(
    client: TestClient, ready: str, apartment_id: str, hours: str, field: str
) -> None:
    data = {
        "apartment_id": apartment_id,
        "kind": "maintenance",
        "reason": "x",
        "hours": hours,
        "csrf_token": _csrf(client),
    }
    section = _form_section(client.post("/ui/maintenance/grants", data=data).text)
    marked = re.findall(r'<(?:input|select)[^>]*aria-invalid="true"[^>]*>', section)
    assert len(marked) == 1 and f'name="{field}"' in marked[0], marked


def test_a_refused_unknown_gateway_is_not_replaced_by_another_one(
    client: TestClient, ready: str
) -> None:
    """Retired between loading and sending: the browser must not silently pick
    the first gateway of the list for the next attempt."""

    data = {
        "apartment_id": "stillgelegt-01",
        "kind": "shell",
        "reason": "x",
        "hours": "1",
        "csrf_token": _csrf(client),
    }
    section = _form_section(client.post("/ui/maintenance/grants", data=data).text)
    assert '<option value="" selected disabled>' in section
    assert not re.search(r'<option value="[^"]+" selected>', section)


def test_values_sent_back_into_the_form_are_escaped(client: TestClient, ready: str) -> None:
    data = {
        "apartment_id": OTHER_APARTMENT,
        "kind": "shell",
        "reason": '"><script>alert(1)</script>',
        "hours": '9"><blink>',
        "csrf_token": _csrf(client),
    }
    section = _form_section(client.post("/ui/maintenance/grants", data=data).text)
    assert "<script>alert(1)" not in section and "<blink>" not in section
    assert "&#34;&gt;&lt;script&gt;" in section or "&quot;&gt;&lt;script&gt;" in section


def test_without_signer_the_form_says_so_before_anything_else(
    client: TestClient, ready: str
) -> None:
    from fleet.app import app

    app.dependency_overrides[get_grant_signer] = lambda: None
    response = _grant(client, apartment_id=OTHER_APARTMENT, hours="eine", kind="shell")
    assert response.status_code == 503
    assert "nicht eingerichtet" in _form_section(response.text)


# -- control probe (card E5305D78, owner decision 10) -------------------------------


def _probe_ready(client: TestClient) -> None:
    assert _grant(client, hours="1", kind="probe").status_code == 303


def test_tools_list_describes_the_control_probe(client: TestClient, ready: str) -> None:
    tools = _rpc(client, ready, "tools/list").json()["result"]["tools"]
    probe = next(tool for tool in tools if tool["name"] == "control_probe")
    assert probe["inputSchema"]["required"] == ["gateway", "output", "reason"]
    assert "5 Minuten" in probe["description"]
    assert "Stellproben-Freigabe" in probe["description"]
    status = next(tool for tool in tools if tool["name"] == "control_probe_status")
    assert status["inputSchema"]["required"] == ["gateway"]


def test_a_maintenance_grant_does_not_open_the_control_probe(
    client: TestClient, storage: Storage, ready: str
) -> None:
    result = _tool(
        client, ready, "control_probe", gateway=APARTMENT, output=17, reason="Bad bleibt kalt"
    )
    assert result["structuredContent"]["error"] == "no_grant"
    store = MaintenanceStore(storage)
    assert store.pending_requests(APARTMENT, datetime.now(UTC)) == []
    entry = store.list_audit(APARTMENT)[0]
    assert (entry.tool, entry.status) == ("control_probe", "no_grant")
    assert entry.command == "Ausgang 17: Bad bleibt kalt"


def test_the_probe_grant_is_its_own_kind_and_lasts_at_most_one_hour(
    client: TestClient, storage: Storage, ready: str
) -> None:
    refused = _grant(client, hours="2", kind="probe")
    assert refused.status_code == 400
    assert "Stellproben-Freigabe dauert höchstens 1 Stunde" in refused.text
    # Empty duration: the kind's own default, one hour.
    assert _grant(client, hours="", kind="probe").status_code == 303
    probe = [
        g
        for g in MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
        if ToolClass.FIX in g.classes
    ]
    assert len(probe) == 1
    assert probe[0].classes == (ToolClass.SEE, ToolClass.CHECK, ToolClass.FIX)
    assert probe[0].expires_at - datetime.now(UTC) <= timedelta(hours=1)
    page = client.get("/ui/maintenance").text
    assert "Ansehen, Prüfen und Stellprobe" in page
    assert 'name="kind" value="probe"' in page
    # The intro names the probe, not "no control" outright.
    assert "eine Stellprobe machen: ein Ausgang ist höchstens 5 Minuten an" in page
    assert "Keine Regelung." not in page


def test_control_probe_through_mcp_reaches_thermoctl_once_and_is_audited(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    _probe_ready(client)
    device = _device_token(storage, APARTMENT)
    probe = RecordingProbe()
    with _FakeAgent(client, device, _executor(tmp_path, signer_key, thermoctl_probe=probe)):
        result = _tool(
            client, ready, "control_probe", gateway=APARTMENT, output=17, reason="Bad bleibt kalt"
        )
        status = _tool(client, ready, "control_probe_status", gateway=APARTMENT)
    assert result["isError"] is False, result
    output = result["structuredContent"]["output"]
    assert output == {
        "kind": "control_probe",
        "accepted": True,
        "rejection": None,
        "ends_at": "2026-12-03T12:05:00Z",
    }
    grant = next(
        g
        for g in MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
        if ToolClass.FIX in g.classes
    )
    assert probe.calls == [(17, USERNAME, grant.grant_id)]
    assert status["structuredContent"]["output"]["outputs"] == [17, 23]
    entry = next(
        e for e in MaintenanceStore(storage).list_audit(APARTMENT) if e.tool == "control_probe"
    )
    assert (entry.status, entry.grant_id) == ("ok", grant.grant_id)
    assert entry.command == "Ausgang 17: Bad bleibt kalt"


def test_a_refused_probe_is_audited_with_thermoctls_code(
    client: TestClient, storage: Storage, ready: str, tmp_path: Path, signer_key: Ed25519PrivateKey
) -> None:
    _probe_ready(client)
    device = _device_token(storage, APARTMENT)
    probe = RecordingProbe(rejection="trockenlauf")
    with _FakeAgent(client, device, _executor(tmp_path, signer_key, thermoctl_probe=probe)):
        result = _tool(
            client, ready, "control_probe", gateway=APARTMENT, output=17, reason="Bad bleibt kalt"
        )
    assert result["isError"] is False
    assert result["structuredContent"]["output"]["rejection"] == "trockenlauf"
    assert "abgelehnt" in result["content"][0]["text"]
    entry = next(
        e for e in MaintenanceStore(storage).list_audit(APARTMENT) if e.tool == "control_probe"
    )
    assert entry.status == "probe_trockenlauf"


@pytest.mark.parametrize(
    "arguments",
    [
        {"reason": "Bad bleibt kalt"},
        {"output": 0, "reason": "Bad bleibt kalt"},
        {"output": True, "reason": "Bad bleibt kalt"},
        {"output": "17", "reason": "Bad bleibt kalt"},
        {"output": 17},
        {"output": 17, "reason": ""},
        {"output": 17, "reason": "Zeile eins\nZeile zwei"},
        {"output": 17, "reason": "x" * 201},
    ],
)
def test_control_probe_arguments_are_checked_before_anything_is_sent(
    client: TestClient, storage: Storage, ready: str, arguments: dict[str, Any]
) -> None:
    _probe_ready(client)
    result = _tool(client, ready, "control_probe", gateway=APARTMENT, **arguments)
    assert result["structuredContent"]["error"] == "bad_arguments"
    assert MaintenanceStore(storage).pending_requests(APARTMENT, datetime.now(UTC)) == []


def test_the_signer_limits_probe_grants_to_one_hour_and_a_budget(
    signer_key: Ed25519PrivateKey, signer_token: str, tmp_path: Path
) -> None:
    """A taken-over web service could ask for probe grants on every gateway; the
    signer lets it switch a few outputs per hour, each one in its own log."""

    audit_log = tmp_path / "signer-audit.jsonl"
    signer = TestClient(
        create_signer_app(signer_key, signer_token, audit_log, max_fix_grants_per_hour=2),
        base_url="http://signer",
    )
    headers = {"Authorization": f"Bearer {signer_token}"}
    fix = ["see", "check", "fix"]
    assert signer.post("/v1/sign", json=_signer_body(fix, 61), headers=headers).status_code == 422
    for _ in range(2):
        assert signer.post("/v1/sign", json=_signer_body(fix), headers=headers).status_code == 200
    assert signer.post("/v1/sign", json=_signer_body(fix), headers=headers).status_code == 429
    # The shell keeps its own budget.
    assert signer.post("/v1/sign", json=_signer_body(["shell"]), headers=headers).status_code == 200
    assert DEFAULT_MAX_FIX_GRANTS_PER_HOUR == 4


def test_the_ui_says_when_the_signer_refuses_a_probe_grant(
    client: TestClient, ready: str
) -> None:
    for _ in range(DEFAULT_MAX_FIX_GRANTS_PER_HOUR):
        assert _grant(client, hours="1", kind="probe").status_code == 303
    refused = _grant(client, hours="1", kind="probe")
    assert refused.status_code == 429
    assert "Stellproben-Freigaben" in refused.text


# -- acceptance round 2 (card 068303EB): say that it worked, and what is still open --


def test_after_granting_the_page_says_so_and_marks_the_new_row(
    client: TestClient, ready: str
) -> None:
    response = _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="shell")
    page = client.get(response.headers["location"]).text
    grants = page[page.index('id="grants-heading"') : page.index('id="grant-heading"')]
    notice = re.search(
        r'<div class="notice success"[^>]*role="status"[^>]*>(.*?)</div></div>', grants, re.S
    )
    assert notice is not None, grants
    assert "Freigabe erteilt" in notice.group(1)
    assert OTHER_APARTMENT in notice.group(1) and "Befehle ausführen" in notice.group(1)
    assert "gültig bis" in notice.group(1)
    assert "schon" not in notice.group(1)  # nothing else was active
    rows = re.findall(r'<tr id="grant-[^"]+"[^>]*>', grants)
    marked = [row for row in rows if 'class="is-new"' in row]
    assert len(rows) == 2 and len(marked) == 1  # the fixture's grant stays unmarked
    new_id = response.headers["location"].split("erteilt=")[1].split("#")[0]
    assert f'id="grant-{new_id}"' in marked[0]
    # The plain page (reload, other visitors) shows neither.
    plain = client.get("/ui/maintenance").text
    assert "notice success" not in plain and "is-new" not in plain


def test_granting_the_same_again_points_at_the_one_already_active(
    client: TestClient, ready: str
) -> None:
    _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="shell")
    _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="maintenance")
    again = _grant(client, apartment_id=OTHER_APARTMENT, hours="0,5", kind="shell")
    page = client.get(again.headers["location"]).text
    notice = re.search(r'<div class="notice success"[^>]*>(.*?)</div></div>', page, re.S)
    assert notice is not None
    text = notice.group(1)
    # Exactly the other shell grant is meant, not the "Ansehen" one.
    assert "Von Ihnen ist für diese Basisstation schon eine weitere gleiche Freigabe aktiv" in text
    assert "Widerrufen" in text


def _colleague_shell_grant(storage: Storage, signer_app: Any, signer_token: str) -> str:
    """A shell grant someone else issued for OTHER_APARTMENT."""

    signer = HttpGrantSigner(TestClient(signer_app, base_url="http://signer"), signer_token)
    # S604: `shell` is the grant kind here, not a subprocess shell.
    grant = MaintenanceStore(storage).create_grant(  # noqa: S604
        signer,
        apartment_id=OTHER_APARTMENT,
        user_id=4711,
        username="kollegin",
        reason="Eigene Suche",
        hours=1,
        now=datetime.now(UTC),
        shell=True,
    )
    return grant.grant_id


def test_an_unknown_or_someone_elses_grant_is_not_announced_as_mine(
    client: TestClient, storage: Storage, signer_app: Any, signer_token: str, ready: str
) -> None:
    assert "notice success" not in client.get("/ui/maintenance?erteilt=unbekannt").text
    foreign = _colleague_shell_grant(storage, signer_app, signer_token)
    page = client.get(f"/ui/maintenance?erteilt={foreign}").text
    assert "notice success" not in page and "is-new" not in page


def test_a_colleagues_equal_grant_is_not_called_superfluous(
    client: TestClient, storage: Storage, signer_app: Any, signer_token: str, ready: str
) -> None:
    _colleague_shell_grant(storage, signer_app, signer_token)
    mine = _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="shell")
    page = client.get(mine.headers["location"]).text
    assert "Freigabe erteilt" in page and "weitere gleiche" not in page


def test_two_equal_grants_still_active_read_as_plural(client: TestClient, ready: str) -> None:
    for _ in range(3):
        last = _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="shell")
    page = client.get(last.headers["location"]).text
    assert "Von Ihnen sind für diese Basisstation schon 2 weitere gleiche Freigaben aktiv" in page


def test_a_probe_grant_is_announced_as_such_and_not_as_equal_to_a_viewing_one(
    client: TestClient, ready: str
) -> None:
    _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="maintenance")
    probe = _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="probe")
    page = client.get(probe.headers["location"]).text
    notice = re.search(r'<div class="notice success"[^>]*>(.*?)</div></div>', page, re.S)
    assert notice is not None
    assert "Ansehen, Prüfen und Stellprobe" in notice.group(1)
    assert "weitere gleiche" not in notice.group(1)


def test_without_signer_the_page_says_who_sets_it_up(client: TestClient, ready: str) -> None:
    from fleet.app import app

    app.dependency_overrides[get_grant_signer] = lambda: None
    for page in (
        client.get("/ui/maintenance").text,
        _grant(client, apartment_id=OTHER_APARTMENT, hours="", kind="shell").text,
    ):
        section = _form_section(page)
        assert "Wer den Fleet-Server betreibt" in section
        assert "Signierdienst einrichten" in section
        assert "FLEET_" not in section and "TOKEN" not in section
    handbook = (Path(__file__).resolve().parents[1] / "docs/BETRIEB.md").read_text()
    chapter = handbook.split("## Signierdienst einrichten")[1]
    assert "FLEET_MAINTENANCE_SIGNER_URL" in chapter
    assert "FLEET_MAINTENANCE_SIGNER_TOKEN" in chapter


# -- a grant needs a fresh second factor, and access ends with the account -------


def _grant_with_code(client: TestClient, code: str) -> httpx.Response:
    data = {
        "apartment_id": OTHER_APARTMENT,
        "reason": "Abnahme",
        "csrf_token": _csrf(client),
        "totp_code": code,
    }
    return client.post("/ui/maintenance/grants", data=data, follow_redirects=False)


def _other_grants(storage: Storage) -> list[str]:
    return [
        g.grant_id
        for g in MaintenanceStore(storage).list_active_grants(datetime.now(UTC))
        if g.apartment_id == OTHER_APARTMENT
    ]


def test_a_grant_needs_a_fresh_code(client: TestClient, storage: Storage, ready: str) -> None:
    code = _fresh_code(client)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for bad in ("", wrong):
        response = _grant_with_code(client, bad)
        assert response.status_code == 400
        field = re.search(r'<input[^>]*id="grant-totp"[^>]*>', response.text)
        assert field is not None and 'aria-invalid="true"' in field.group(0)
    assert _other_grants(storage) == []
    assert _grant_with_code(client, code).status_code == 303
    # The same code a second time is refused.
    assert _grant_with_code(client, code).status_code == 400
    assert len(_other_grants(storage)) == 1


def test_wrong_codes_for_a_grant_lock_the_account(
    client: TestClient, storage: Storage, ready: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "2")
    for _ in range(2):
        assert _grant_with_code(client, "x").status_code == 400
    assert _grant_with_code(client, _fresh_code(client)).status_code == 400
    assert _other_grants(storage) == []


def test_a_mistake_in_the_form_does_not_use_up_the_code(
    client: TestClient, storage: Storage, ready: str
) -> None:
    code = _fresh_code(client)
    data = {
        "apartment_id": OTHER_APARTMENT,
        "reason": " ",
        "csrf_token": _csrf(client),
        "totp_code": code,
    }
    assert client.post("/ui/maintenance/grants", data=data).status_code == 400
    assert _grant_with_code(client, code).status_code == 303


def _new_account(storage: Storage, name: str) -> int:
    return storage.create_ui_user(
        username=name,
        password_hash="x",
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    ).id


def _access_of(
    storage: Storage, signer_key: Ed25519PrivateKey, user_id: int
) -> tuple[str, str]:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    raw, _ = store.create_token(user_id, now)
    grant = store.create_grant(
        _LocalSigner(signer_key),
        apartment_id=OTHER_APARTMENT,
        user_id=user_id,
        username="gone",
        reason="x",
        hours=1,
        now=now,
    )
    return raw, grant.grant_id


class _LocalSigner:
    def __init__(self, key: Ed25519PrivateKey) -> None:
        self._key = key

    def sign(self, grant: Any) -> Any:
        from tests.maintenance_fixtures import signed

        return signed(self._key, grant)


def test_maintenance_access_ends_with_the_account(
    storage: Storage, ready: str, signer_key: Ed25519PrivateKey
) -> None:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    gone = _new_account(storage, "gone")
    raw, grant_id = _access_of(storage, signer_key, gone)
    assert storage.remove_ui_user(gone, now) is AdminOutcome.OK
    assert store.user_for_token(raw, now) is None
    assert _other_grants(storage) == []
    # The base station is told as well.
    pending = store.pending_requests(OTHER_APARTMENT, now)
    assert [request.revoke_grant_id for request in pending] == [grant_id]


def test_a_new_account_never_inherits_maintenance_access(
    storage: Storage, ready: str, signer_key: Ed25519PrivateKey
) -> None:
    """Rows an earlier version left behind, under an id that is given out again."""

    now = datetime.now(UTC)
    gone = _new_account(storage, "gone")
    raw, _grant_id = _access_of(storage, signer_key, gone)
    # Every database hands the account after the probe the id that follows it; only some
    # give the id of a deleted account out again, so the rows are moved to that one.
    probe = _new_account(storage, "probe")
    with storage.session() as session:
        session.execute(text("DELETE FROM ui_users WHERE id = :id"), {"id": gone})
        for table in ("maintenance_mcp_tokens", "maintenance_grants"):
            session.execute(
                text(f"UPDATE {table} SET user_id = :id WHERE user_id = :gone"),  # noqa: S608
                {"id": probe + 1, "gone": gone},
            )
    new = _new_account(storage, "new")
    assert new == probe + 1
    store = MaintenanceStore(storage)
    assert store.user_for_token(raw, now) is None
    assert store.list_active_grants(now, new) == []


def test_a_call_queued_before_the_revocation_is_not_handed_out(
    storage: Storage, ready: str
) -> None:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    (grant,) = store.list_active_grants(now)
    call = store.enqueue_call(grant, MaintenanceTool.SERVICES, None, USERNAME, now)
    assert [r.request_id for r in store.pending_requests(APARTMENT, now)] == [call.request_id]
    assert store.revoke_grant(grant.grant_id, USERNAME, now)
    assert [r.revoke_grant_id for r in store.pending_requests(APARTMENT, now)] == [grant.grant_id]


def test_an_open_stream_ends_when_the_token_is_no_longer_valid(
    storage: Storage, ready: str
) -> None:
    import asyncio

    from fleet.app import _stream_command_events
    from fleet.storage import hash_token

    token = _device_token(storage, APARTMENT)
    store = MaintenanceStore(storage)
    (grant,) = store.list_active_grants(datetime.now(UTC))
    store.enqueue_call(grant, MaintenanceTool.SERVICES, None, USERNAME, datetime.now(UTC))
    polls = 0

    async def is_disconnected() -> bool:
        nonlocal polls
        polls += 1
        if polls == 2:
            _device_token(storage, APARTMENT)  # rotated while the stream is open
            store.enqueue_call(
                grant, MaintenanceTool.NETWORK, None, USERNAME, datetime.now(UTC)
            )
        return polls > 5

    async def run() -> list[dict[str, object]]:
        return [
            event
            async for event in _stream_command_events(
                storage, APARTMENT, 0, 0.001, 5000, is_disconnected, "e", hash_token(token)
            )
        ]

    assert len(asyncio.run(run())) == 1
    assert polls == 2


def test_a_revocation_the_device_could_not_store_is_sent_again(
    storage: Storage, ready: str
) -> None:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    (grant,) = store.list_active_grants(now)
    assert store.revoke_grant(grant.grant_id, USERNAME, now)
    (request,) = store.pending_requests(APARTMENT, now)

    def answer(ok: bool) -> None:
        result = MaintenanceResult(
            request_id=request.request_id,
            ok=ok,
            rejection=None if ok else RejectionReason.NOT_CONFIGURED,
        )
        assert store.store_result(APARTMENT, result, now)

    answer(False)
    assert [r.request_id for r in store.pending_requests(APARTMENT, now)] == [request.request_id]
    answer(True)
    assert store.pending_requests(APARTMENT, now) == []


def test_grants_and_tokens_share_the_confirmation_budget(
    client: TestClient, storage: Storage, ready: str, user_id: int
) -> None:
    now = datetime.now(UTC)
    while reserve_confirmation(storage, user_id, now):
        pass
    assert _grant(client).status_code == 400
    response = client.post(
        "/ui/maintenance/tokens",
        data={"totp_code": _fresh_code(client), "csrf_token": _csrf(client)},
    )
    assert response.status_code == 400
    assert "data-mcp-token" not in response.text


def _retire(storage: Storage, apartment: str, label: str | None = None) -> None:
    record = storage.get_apartment(apartment)
    assert record is not None
    assert storage.update_apartment(
        apartment,
        label=label or record.label or apartment,
        floor=record.floor,
        orientation=record.orientation,
        heating_circuits=record.heating_circuits,
        state="retired",
        pilot_mode=record.pilot_mode,
        ui_username="landlord",
        reason="Verkauft",
    )


def test_maintenance_access_ends_when_the_apartment_is_retired(
    storage: Storage, ready: str, signer_key: Ed25519PrivateKey, user_id: int
) -> None:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    (grant,) = store.list_active_grants(now)
    _access_of(storage, signer_key, user_id)  # another apartment's grant stays
    store.enqueue_call(grant, MaintenanceTool.SERVICES, None, USERNAME, now)

    _retire(storage, APARTMENT)

    assert [g.apartment_id for g in store.list_active_grants(now)] == [OTHER_APARTMENT]
    # The waiting call is not handed out any more; the base station learns of the end.
    pending = store.pending_requests(APARTMENT, now)
    assert [request.revoke_grant_id for request in pending] == [grant.grant_id]
    entry = store.list_audit(APARTMENT)[0]
    assert (entry.person, entry.tool, entry.status) == ("landlord", "grant", "revoked")

    _retire(storage, APARTMENT, label="renamed")
    assert len(store.pending_requests(APARTMENT, now)) == 1


def test_a_grant_is_not_issued_for_an_apartment_retired_meanwhile(
    storage: Storage, ready: str, signer_key: Ed25519PrivateKey, user_id: int
) -> None:
    class RetiringSigner(_LocalSigner):
        def sign(self, grant: Any) -> Any:
            _retire(storage, OTHER_APARTMENT)
            return super().sign(grant)

    with pytest.raises(GrantError):
        MaintenanceStore(storage).create_grant(
            RetiringSigner(signer_key),
            apartment_id=OTHER_APARTMENT,
            user_id=user_id,
            username=USERNAME,
            reason="x",
            hours=1,
            now=datetime.now(UTC),
        )
    assert _other_grants(storage) == []


def test_maintenance_access_ends_when_the_apartment_is_removed(
    storage: Storage, ready: str, signer_key: Ed25519PrivateKey, user_id: int
) -> None:
    _access_of(storage, signer_key, user_id)
    assert storage.remove_apartment(OTHER_APARTMENT, ui_username="landlord") == []
    assert _other_grants(storage) == []


def test_an_answer_of_another_kind_is_a_failed_tool(storage: Storage, ready: str) -> None:
    now = datetime.now(UTC)
    store = MaintenanceStore(storage)
    (grant,) = store.list_active_grants(now)
    call = store.enqueue_call(grant, MaintenanceTool.SERVICES, None, USERNAME, now)
    free_text = ShellOutput(
        exit_code=0, timed_out=False, truncated=False, duration_ms=1, output="free text"
    )
    answer = MaintenanceResult(
        request_id=call.request_id, ok=True, tool=MaintenanceTool.SERVICES, output=free_text
    )
    assert store.store_result(APARTMENT, answer, now)
    result = store.get_result(call.request_id)
    assert result is not None
    assert (result.ok, result.rejection, result.output) == (
        False,
        RejectionReason.TOOL_FAILED,
        None,
    )
    assert take_shell_output(call.request_id) is None


# -- card 0934D374: "Wohnung 01" exists in every building ------------------------


def test_maintenance_page_tells_equal_apartment_labels_apart(
    client: TestClient, storage: Storage, user_id: int, password: str, totp_secret: str
) -> None:
    apartments = {"gartenweg8-w01": "Gartenweg 8", "lindenweg2-w01": "Lindenweg 2"}
    for apartment_id, property_name in apartments.items():
        property_ = storage.create_property(property_name, "Sample Street 7")
        storage.create_apartment(
            apartment_id,
            property_id=property_.id,
            label="Wohnung 01",
            floor=None,
            orientation=None,
            state="occupied",
            heating_circuits=1,
            pilot_mode=False,
        )
    _login(client, password, totp_secret)

    for apartment_id in apartments:
        response = _grant(client, apartment_id)
        assert response.status_code == 303
    created = client.get(response.headers["location"]).text
    page = client.get("/ui/maintenance").text

    def section(html: str, heading: str) -> str:
        match = re.search(rf'<section[^>]*aria-labelledby="{heading}".*?</section>', html, re.S)
        assert match is not None
        return match.group(0)

    notice = re.search(r'class="notice success".*?</div></div>', created, re.S)
    assert notice is not None
    assert "Lindenweg 2 · Wohnung 01" in notice.group(0)
    assert "Kennung lindenweg2-w01" in notice.group(0)
    options = re.findall(r"<option[^>]*>(.*?)</option>", section(page, "grant-heading"), re.S)
    assert options == [
        "Gartenweg 8 · Wohnung 01 (gartenweg8-w01)",
        "Lindenweg 2 · Wohnung 01 (lindenweg2-w01)",
    ]
    for heading in ("grants-heading", "audit-heading"):
        cells = re.findall(
            r'<td data-label="Basisstation">(.*?)</td>', section(page, heading), re.S
        )
        assert len(cells) == 2
        for apartment_id, property_name in apartments.items():
            assert any(
                f"<strong>{property_name} · Wohnung 01</strong>" in cell and apartment_id in cell
                for cell in cells
            ), (heading, cells)
