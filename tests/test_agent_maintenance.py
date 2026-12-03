"""The agent is the security boundary of the maintenance access (CLAUDE.md
principle 5): signature, target gateway, validity window, revocation and the
closed tool list are checked here, locally, with no fleet involved at all.

These tests drive `agent.maintenance.MaintenanceExecutor` directly -- no fleet
server exists in them, which is exactly the point of "expiry works without fleet".
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.maintenance import MaintenanceExecutor, load_maintenance_public_key
from protocol.maintenance import (
    MaintenanceRequest,
    MaintenanceResult,
    MaintenanceTool,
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


@pytest.mark.parametrize("tool", list(MaintenanceTool))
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
    grant = signed(key, make_grant(APARTMENT, now=NOW))
    executor = _executor(tmp_path, key)
    request = call(grant, MaintenanceTool.SERVICES, now=NOW)
    assert executor.handle(request).ok is True
    _assert_rejected(executor.handle(request), RejectionReason.DUPLICATE)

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
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    path = tmp_path / "maintenance.pub"
    from protocol.maintenance import encode_signature

    path.write_text(encode_signature(raw) + "\n", encoding="utf-8")
    loaded = load_maintenance_public_key(path)
    assert loaded is not None
    assert loaded.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ) == raw


@pytest.mark.parametrize("content", ["", "not base64 !!", "AAAA", "A" * 43])
def test_unusable_public_key_file_means_not_configured(tmp_path: Path, content: str) -> None:
    path = tmp_path / "maintenance.pub"
    path.write_text(content, encoding="utf-8")
    assert load_maintenance_public_key(path) is None
    assert load_maintenance_public_key(tmp_path / "missing.pub") is None
