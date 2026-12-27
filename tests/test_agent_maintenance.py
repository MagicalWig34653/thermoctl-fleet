"""The agent is the security boundary of the maintenance access (CLAUDE.md
principle 5): signature, target gateway, validity window, revocation and the
closed tool list are checked here, locally, with no fleet involved at all.

These tests drive `agent.maintenance.MaintenanceExecutor` directly -- no fleet
server exists in them, which is exactly the point of "expiry works without fleet".
"""

from __future__ import annotations

import argparse
import json
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.maintenance import MaintenanceExecutor, load_maintenance_public_key
from protocol.maintenance import (
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
    NetworkOutput,
    RejectionReason,
    SignedGrant,
    ToolClass,
)
from tests.maintenance_fixtures import SEEDED, call, make_grant, seeded_sources, signed

APARTMENT = "house7-a03"
OTHER = "house9-b01"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _executor(
    tmp_path: Path,
    key: Ed25519PrivateKey | None,
    *,
    apartment: str = APARTMENT,
    now: datetime = NOW,
    **source_overrides: object,
) -> MaintenanceExecutor:
    return MaintenanceExecutor(
        apartment_id=apartment,
        public_key=key.public_key() if key is not None else None,
        state_path=tmp_path / "maintenance-state.json",
        local_log_path=tmp_path / "local.log",
        sources=seeded_sources(tmp_path, **source_overrides),
        now=lambda: now,
    )


def _assert_rejected(result: MaintenanceResult, reason: RejectionReason) -> None:
    assert result.ok is False
    assert result.rejection == reason
    assert result.output is None


# -- every tool, against seeded tenant data -------------------------------------


# The shell has its own grant and its own tests (tests/test_agent_maintenance_shell.py).
# The probe has its own grant too (tests/test_agent_maintenance_probe.py).
@pytest.mark.parametrize(
    "tool",
    [t for t in MaintenanceTool if t not in (MaintenanceTool.SHELL, MaintenanceTool.CONTROL_PROBE)],
)
def test_every_tool_answers_without_any_seeded_name_value_or_secret(
    tmp_path: Path, key: Ed25519PrivateKey, tool: MaintenanceTool
) -> None:
    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))

    result = executor.handle(call(grant, tool, now=NOW))

    assert result.ok is True, result
    assert result.tool == tool
    assert result.output is not None
    text = result.model_dump_json()
    for seeded in SEEDED:
        assert seeded not in text, f"{seeded!r} leaked through {tool}"


def test_tool_outputs_carry_the_technical_state(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))

    def output(tool: MaintenanceTool) -> dict[str, object]:
        result = executor.handle(call(grant, tool, now=NOW))
        assert result.output is not None
        return json.loads(result.output.model_dump_json())

    status = output(MaintenanceTool.SYSTEM_STATUS)
    assert status["agent_version"] == "0.4.2"
    assert status["uptime_s"] == 12345
    assert status["memory_total_bytes"] == 2000000 * 1024
    assert status["soc_temperature_c"] == pytest.approx(51.234)
    assert status["throttled_flags"] == 0x50005
    assert status["rtc_present"] is True
    assert status["clock_plausible"] is True

    services = {s["name"]: s for s in output(MaintenanceTool.SERVICES)["services"]}  # type: ignore[union-attr]
    assert services["thermoctl"]["status"] == "running"
    assert services["thermoctl"]["restart_count"] == 2
    assert services["thermoctl"]["image_digest"] == "sha256:" + "ab" * 32

    network = output(MaintenanceTool.NETWORK)
    kinds = {(i["kind"], i["up"]) for i in network["interfaces"]}  # type: ignore[union-attr]
    assert kinds == {("ethernet", True), ("wifi", False), ("wireguard", True), ("mobile", False)}
    assert network["default_route"] is True
    assert network["dns_servers"] == 2

    zigbee = output(MaintenanceTool.ZIGBEE)
    assert zigbee["coordinator_present"] is True
    assert (zigbee["routers"], zigbee["end_devices"], zigbee["weak_links"]) == (1, 1, 1)

    logs = output(MaintenanceTool.LOGS)
    assert logs["dropped_lines"] + len(logs["lines"]) == 5  # type: ignore[arg-type]

    self_test = {c["name"]: c["ok"] for c in output(MaintenanceTool.SELF_TEST)["checks"]}  # type: ignore[union-attr]
    assert self_test["state_dir_writable"] is True
    assert self_test["local_log_writable"] is True
    assert self_test["docker_socket"] is False


def test_connectivity_check_reports_codes_not_exception_text(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    executor = _executor(tmp_path, key, fleet_host="127.0.0.1", fleet_port=1)
    grant = signed(key, make_grant(APARTMENT, now=NOW))

    result = executor.handle(call(grant, MaintenanceTool.CONNECTIVITY_CHECK, now=NOW))

    assert result.ok is True
    assert result.output is not None
    checks = {c.name: c for c in result.output.checks}  # type: ignore[union-attr]
    assert checks["fleet_dns"].ok is True
    assert checks["fleet_tcp"].ok is False
    assert checks["fleet_tcp"].error in {"refused", "unreachable", "timeout"}
    assert "fleet_tls" not in checks


# -- the local checks: signature, target, validity, revocation -------------------


def test_expiry_holds_without_fleet(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW, hours=8))
    later = NOW + timedelta(hours=8, seconds=1)
    executor = _executor(tmp_path, key, now=later)

    result = executor.handle(call(grant, MaintenanceTool.SYSTEM_STATUS, now=later))

    _assert_rejected(result, RejectionReason.EXPIRED)
    assert "abgelehnt" in (tmp_path / "local.log").read_text(encoding="utf-8")


def test_not_yet_valid_grant_is_rejected(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW + timedelta(hours=1)))
    result = _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.NOT_YET_VALID)


def test_implausible_clock_rejects_everything(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    then = datetime(2001, 1, 1, tzinfo=UTC)
    grant = signed(key, make_grant(APARTMENT, now=then))
    result = _executor(tmp_path, key, now=then).handle(
        call(grant, MaintenanceTool.SERVICES, now=then)
    )
    _assert_rejected(result, RejectionReason.CLOCK_IMPLAUSIBLE)


def test_grant_for_another_gateway_is_rejected(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(OTHER, now=NOW))
    result = _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.WRONG_GATEWAY)


def test_grant_signed_by_another_key_is_rejected(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    foreign = Ed25519PrivateKey.generate()
    grant = signed(foreign, make_grant(APARTMENT, now=NOW))
    result = _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.BAD_SIGNATURE)


def test_tampered_payload_is_rejected(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(OTHER, now=NOW))
    tampered = SignedGrant(
        payload=grant.payload.replace(OTHER, APARTMENT), signature=grant.signature
    )
    result = _executor(tmp_path, key).handle(call(tampered, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.BAD_SIGNATURE)


def test_without_a_local_public_key_nothing_runs(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    result = _executor(tmp_path, None).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.NOT_CONFIGURED)


def test_class_not_granted_is_rejected(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW, classes=(ToolClass.SEE,)))
    executor = _executor(tmp_path, key)
    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SELF_TEST, now=NOW)),
        RejectionReason.CLASS_NOT_GRANTED,
    )
    assert executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)).ok is True


def test_check_class_needs_a_writable_local_log(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    executor = _executor(tmp_path, key)
    (tmp_path / "local.log").mkdir()  # not a regular file: nothing can be appended
    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SELF_TEST, now=NOW)),
        RejectionReason.NO_LOCAL_LOG,
    )


def test_revocation_sticks_even_if_fleet_replays_a_valid_grant(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    grant_model = make_grant(APARTMENT, now=NOW)
    grant = signed(key, grant_model)
    executor = _executor(tmp_path, key)
    assert executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)).ok is True

    revoke = MaintenanceRequest(
        request_id="f" * 32,
        expires_at=NOW + timedelta(minutes=2),
        revoke_grant_id=grant_model.grant_id,
    )
    assert executor.handle(revoke).ok is True

    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)), RejectionReason.REVOKED
    )
    # Persisted: a restarted agent still refuses it.
    restarted = _executor(tmp_path, key)
    _assert_rejected(
        restarted.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)), RejectionReason.REVOKED
    )


def test_request_is_executed_at_most_once_and_not_late(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    from tests.maintenance_fixtures import seeded_container_state

    reads: list[str] = []

    def counting_reader(container: str) -> dict[str, object]:
        reads.append(container)
        return seeded_container_state(container)

    grant = signed(key, make_grant(APARTMENT, now=NOW))
    executor = _executor(tmp_path, key, container_state_reader=counting_reader)
    request = call(grant, MaintenanceTool.SERVICES, now=NOW)
    first = executor.handle(request)
    assert first.ok is True
    runs = len(reads)
    # Delivered again (the result upload failed): the same answer, not run again.
    assert executor.handle(request) == first
    assert len(reads) == runs
    # After a restart the answer is gone, the id is still known: refused.
    restarted = _executor(tmp_path, key, container_state_reader=counting_reader)
    _assert_rejected(restarted.handle(request), RejectionReason.DUPLICATE)
    assert len(reads) == runs

    stale = call(grant, MaintenanceTool.SERVICES, now=NOW - timedelta(minutes=10))
    _assert_rejected(executor.handle(stale), RejectionReason.REQUEST_EXPIRED)


def test_corrupt_state_file_fails_closed(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    (tmp_path / "maintenance-state.json").write_text("{not json", encoding="utf-8")
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    result = _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.NOT_CONFIGURED)


def test_failing_reader_is_reported_as_tool_failed(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    def broken(container: str, lines: int) -> list[str]:
        raise RuntimeError(f"secret path /home/{container}")

    grant = signed(key, make_grant(APARTMENT, now=NOW))
    result = _executor(tmp_path, key, log_reader=broken).handle(
        call(grant, MaintenanceTool.LOGS, now=NOW, lines=10)
    )
    _assert_rejected(result, RejectionReason.TOOL_FAILED)
    assert "secret path" not in result.model_dump_json()


# -- the locally provisioned public key -------------------------------------------


def test_public_key_file_round_trip(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    path = tmp_path / "maintenance.pub"
    from protocol.maintenance import encode_signature

    path.write_text(encode_signature(raw) + "\n", encoding="utf-8")
    loaded = load_maintenance_public_key(path)
    assert loaded is not None
    assert loaded.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw) == raw


@pytest.mark.parametrize("content", ["", "not base64 !!", "AAAA", "A" * 43])
def test_unusable_public_key_file_means_not_configured(tmp_path: Path, content: str) -> None:
    path = tmp_path / "maintenance.pub"
    path.write_text(content, encoding="utf-8")
    assert load_maintenance_public_key(path) is None
    assert load_maintenance_public_key(tmp_path / "missing.pub") is None


# -- wiring: agent loop and CLI -----------------------------------------------------


def _recording_client(posted: list[tuple[str, bytes]]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        posted.append((request.url.path, request.content))
        return httpx.Response(204)

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="https://fleet.test")


def test_loop_answers_a_maintenance_event_through_the_executor(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    from agent.commands_channel import MaintenanceReceived
    from agent.loop import _handle_maintenance

    posted: list[tuple[str, bytes]] = []
    request = call(signed(key, make_grant(APARTMENT, now=NOW)), MaintenanceTool.SERVICES, now=NOW)
    with _recording_client(posted) as client:
        _handle_maintenance(client, MaintenanceReceived(request), _executor(tmp_path, key))
    assert [path for path, _ in posted] == ["/v1/maintenance/results"]
    result = MaintenanceResult.model_validate_json(posted[0][1])
    assert result.ok and result.request_id == request.request_id


def test_loop_without_executor_drops_the_request(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    from agent.commands_channel import MaintenanceReceived
    from agent.loop import _handle_maintenance

    posted: list[tuple[str, bytes]] = []
    request = call(signed(key, make_grant(APARTMENT, now=NOW)), MaintenanceTool.SERVICES, now=NOW)
    with _recording_client(posted) as client:
        _handle_maintenance(client, MaintenanceReceived(request), None)
    assert posted == []


def _cli_args(tmp_path: Path, apartment_id: str | None) -> argparse.Namespace:
    return argparse.Namespace(
        apartment_id=apartment_id,
        maintenance_public_key=str(tmp_path / "missing.pub"),
        zigbee_snapshot_file=str(tmp_path / "zigbee.json"),
        thermoctl_url="http://127.0.0.1:8000",
        thermoctl_token_file=None,
    )


def test_cli_builds_the_executor_from_local_files_only(tmp_path: Path) -> None:
    from agent.__main__ import _maintenance_executor
    from protocol.registration import AgentRegistrationFile

    config = AgentRegistrationFile.model_construct(fleet_address="https://fleet.example:8443")
    token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    executor = _maintenance_executor(_cli_args(tmp_path, None), config, tmp_path, token)
    assert executor is not None
    # No key file: every request is refused, nothing runs.
    foreign = signed(Ed25519PrivateKey.generate(), make_grant(APARTMENT))
    result = executor.handle(call(foreign, MaintenanceTool.LOGS))
    _assert_rejected(result, RejectionReason.NOT_CONFIGURED)
    assert executor._sources.fleet_host == "fleet.example"
    assert executor._sources.fleet_port == 8443


def test_cli_without_apartment_id_has_no_executor(tmp_path: Path) -> None:
    from agent.__main__ import _maintenance_executor
    from protocol.registration import AgentRegistrationFile

    config = AgentRegistrationFile.model_construct(fleet_address="https://fleet.example")
    assert _maintenance_executor(_cli_args(tmp_path, None), config, tmp_path, "no-shape") is None


def test_unwritable_state_refuses_instead_of_crashing(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    """A full or read-only disk must not crash the agent loop: refused, closed."""

    state_dir = tmp_path / "ro"
    state_dir.mkdir()
    executor = MaintenanceExecutor(
        apartment_id=APARTMENT,
        public_key=key.public_key(),
        state_path=state_dir / "maintenance-state.json",
        local_log_path=tmp_path / "local.log",
        sources=seeded_sources(tmp_path),
        now=lambda: NOW,
    )
    state_dir.chmod(0o500)
    try:
        grant = signed(key, make_grant(APARTMENT, now=NOW))
        _assert_rejected(
            executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)),
            RejectionReason.NOT_CONFIGURED,
        )
        revoke = MaintenanceRequest(
            request_id="f" * 32,
            expires_at=NOW + timedelta(minutes=2),
            revoke_grant_id=grant.grant().grant_id,
        )
        _assert_rejected(executor.handle(revoke), RejectionReason.NOT_CONFIGURED)
    finally:
        state_dir.chmod(0o700)


def test_unsafe_state_file_refuses(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text('{"seen": {}, "revoked": {}}', encoding="utf-8")
    (tmp_path / "maintenance-state.json").symlink_to(target)
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    result = _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW))
    _assert_rejected(result, RejectionReason.NOT_CONFIGURED)


def test_many_revocations_never_push_out_a_real_one(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    import agent.maintenance as module

    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))

    def revoke(grant_id: str) -> MaintenanceRequest:
        return MaintenanceRequest(
            request_id=secrets.token_hex(16),
            expires_at=NOW + timedelta(minutes=2),
            revoke_grant_id=grant_id,
        )

    assert executor.handle(revoke(grant.grant().grant_id)).ok
    for _ in range(module._MAX_ENTRIES + 5):
        executor.handle(revoke(secrets.token_hex(16)))
    # Over the limit everything is refused; the real revocation was never dropped.
    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)),
        RejectionReason.NOT_CONFIGURED,
    )
    state = json.loads((tmp_path / "maintenance-state.json").read_text(encoding="utf-8"))
    assert grant.grant().grant_id in state["revoked"]


def test_revocation_expires_only_after_the_longest_grant(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW, hours=24))
    revoke = MaintenanceRequest(
        request_id="e" * 32,
        expires_at=NOW + timedelta(minutes=2),
        revoke_grant_id=grant.grant().grant_id,
    )
    assert _executor(tmp_path, key).handle(revoke).ok
    later = NOW + timedelta(hours=23, minutes=59)
    result = _executor(tmp_path, key, now=later).handle(
        call(grant, MaintenanceTool.SERVICES, now=later)
    )
    _assert_rejected(result, RejectionReason.REVOKED)


def test_connectivity_check_survives_a_hanging_resolver(
    tmp_path: Path, key: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import agent.maintenance as module

    release = threading.Event()

    def hanging(*args: object, **kwargs: object) -> object:
        release.wait(5)
        raise OSError("late")

    monkeypatch.setattr(module, "_CHECK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(module.socket, "getaddrinfo", hanging)
    try:
        executor = _executor(tmp_path, key, fleet_host="fleet.invalid")
        grant = signed(key, make_grant(APARTMENT, now=NOW))
        result = executor.handle(call(grant, MaintenanceTool.CONNECTIVITY_CHECK, now=NOW))
    finally:
        release.set()
    assert result.ok and result.output is not None
    dumped = result.output.model_dump()
    assert dumped["checks"] == [
        {"name": "fleet_dns", "ok": False, "duration_ms": None, "error": "dns"}
    ]


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(503),
        lambda request: httpx.Response(200, content=b"not json"),
        lambda request: httpx.Response(200, json={"not": "a list"}),
    ],
)
def test_maintenance_poll_is_best_effort(respond: Any) -> None:
    from agent.commands_channel import _poll_maintenance

    client = httpx.Client(transport=httpx.MockTransport(respond), base_url="http://fleet")
    assert _poll_maintenance(client) == []


def test_maintenance_poll_survives_a_transport_error() -> None:
    from agent.commands_channel import _poll_maintenance

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.Client(transport=httpx.MockTransport(refuse), base_url="http://fleet")
    assert _poll_maintenance(client) == []


# -- revocations are never lost, the list never locks the gateway for good ------


def _revocation(grant_id: str) -> MaintenanceRequest:
    return MaintenanceRequest(
        request_id=secrets.token_hex(16),
        expires_at=NOW + timedelta(hours=24),
        revoke_grant_id=grant_id,
    )


def test_a_revocation_that_could_not_be_saved_counts_and_is_saved_later(
    tmp_path: Path, key: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent.maintenance as module

    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    other = signed(key, make_grant(APARTMENT, now=NOW))
    revocation = _revocation(grant.grant().grant_id)
    real_write = module.write_bytes_safe

    def full_disk(path: Path, data: bytes) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(module, "write_bytes_safe", full_disk)
    _assert_rejected(executor.handle(revocation), RejectionReason.NOT_CONFIGURED)
    monkeypatch.setattr(module, "write_bytes_safe", real_write)

    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)), RejectionReason.REVOKED
    )
    assert executor.handle(call(other, MaintenanceTool.SERVICES, now=NOW)).ok
    # On disk now, so a restart does not forget it ...
    restarted = _executor(tmp_path, key)
    _assert_rejected(
        restarted.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)), RejectionReason.REVOKED
    )
    # ... and the same request sent again succeeds instead of repeating the failure.
    assert executor.handle(revocation).ok


def test_a_full_revocation_list_opens_again_when_the_grants_have_expired(
    tmp_path: Path, key: Ed25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.maintenance._MAX_ENTRIES", 20)
    executor = _executor(tmp_path, key)
    for _ in range(30):
        assert executor.handle(_revocation(secrets.token_hex(16))).ok
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    _assert_rejected(
        executor.handle(call(grant, MaintenanceTool.SERVICES, now=NOW)),
        RejectionReason.NOT_CONFIGURED,
    )
    later = NOW + timedelta(hours=25)
    fresh = signed(key, make_grant(APARTMENT, now=later))
    assert _executor(tmp_path, key, now=later).handle(
        call(fresh, MaintenanceTool.SERVICES, now=later)
    ).ok


def test_a_revocation_with_a_wrong_clock_is_bounded_once_the_clock_is_right(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    no_clock = _executor(tmp_path, key, now=datetime(1970, 1, 1, tzinfo=UTC))
    assert no_clock.handle(_revocation(grant.grant().grant_id)).ok
    _assert_rejected(
        _executor(tmp_path, key).handle(call(grant, MaintenanceTool.SERVICES, now=NOW)),
        RejectionReason.REVOKED,
    )
    state = json.loads((tmp_path / "maintenance-state.json").read_text(encoding="utf-8"))
    until = datetime.fromisoformat(state["revoked"][grant.grant().grant_id])
    assert until <= NOW + timedelta(hours=25)


def test_requests_that_claim_to_live_long_do_not_fill_the_list(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    far = call(grant, MaintenanceTool.SERVICES, now=NOW + timedelta(days=3650))
    _assert_rejected(executor.handle(far), RejectionReason.REQUEST_EXPIRED)
    assert not (tmp_path / "maintenance-state.json").exists()


def test_a_name_never_starts_a_new_line_in_the_local_log(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    grant = make_grant(APARTMENT, now=NOW).model_copy(update={"person": "a\nb wartung: c"})
    assert _executor(tmp_path, key).handle(
        call(signed(key, grant), MaintenanceTool.SERVICES, now=NOW)
    ).ok
    assert len((tmp_path / "local.log").read_text(encoding="utf-8").splitlines()) == 1


def test_the_network_tool_reads_a_linked_resolv_conf(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    (tmp_path / "stub-resolv.conf").write_text("nameserver 192.0.2.1\n", encoding="utf-8")
    (tmp_path / "linked.conf").symlink_to(tmp_path / "stub-resolv.conf")
    executor = _executor(tmp_path, key, resolv_conf=tmp_path / "linked.conf")
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    result = executor.handle(call(grant, MaintenanceTool.NETWORK, now=NOW))
    assert isinstance(result.output, NetworkOutput)
    assert result.output.dns_servers == 1
