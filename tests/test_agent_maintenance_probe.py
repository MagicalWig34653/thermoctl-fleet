"""The control probe on the agent side (card E5305D78, owner decision 10): tool
`control_probe` in its own grant class `fix`, passed to thermoctl's
`POST /api/v1/control-probe`, which keeps every rule of the probe itself
(one output, at most five minutes, return by control, dry run refused).

The agent is the boundary for *whether* the call reaches thermoctl at all: signed
grant with class `fix`, at most one hour, writable local log. What it passes on is
the output number plus person and grant id from the signed grant -- never a value
fleet could choose beyond the number.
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
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from agent.control_probe import ThermoctlProbeClient
from agent.maintenance import MaintenanceExecutor
from protocol.maintenance import (
    MAX_FIX_GRANT_DURATION,
    TOOL_CLASSES,
    ControlProbeOutput,
    ControlProbeStatusOutput,
    MaintenanceRequest,
    MaintenanceTool,
    RejectionReason,
    ToolClass,
)
from tests.maintenance_fixtures import (
    PROBE_OUTPUTS,
    SEEDED,
    RecordingProbe,
    call,
    make_grant,
    seeded_sources,
    signed,
)

APARTMENT = "house7-a03"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
FIX = (ToolClass.SEE, ToolClass.CHECK, ToolClass.FIX)


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _executor(
    tmp_path: Path, key: Ed25519PrivateKey, **source_overrides: object
) -> MaintenanceExecutor:
    return MaintenanceExecutor(
        apartment_id=APARTMENT,
        public_key=key.public_key(),
        state_path=tmp_path / "maintenance-state.json",
        local_log_path=tmp_path / "local.log",
        sources=seeded_sources(tmp_path, **source_overrides),
        now=lambda: NOW,
    )


def _probe_grant(key: Ed25519PrivateKey, hours: float = 1) -> Any:
    return signed(key, make_grant(APARTMENT, now=NOW, hours=hours, classes=FIX))


# -- the contract -------------------------------------------------------------------


def test_the_probe_has_its_own_class_and_status_only_looks() -> None:
    assert TOOL_CLASSES[MaintenanceTool.CONTROL_PROBE] == ToolClass.FIX
    assert TOOL_CLASSES[MaintenanceTool.CONTROL_PROBE_STATUS] == ToolClass.SEE


def test_a_fix_grant_lasts_at_most_one_hour_and_never_with_the_shell() -> None:
    assert MAX_FIX_GRANT_DURATION == timedelta(hours=1)
    with pytest.raises(ValidationError, match="one hour"):
        make_grant(APARTMENT, now=NOW, hours=1.5, classes=FIX)
    with pytest.raises(ValidationError, match="alone"):
        make_grant(APARTMENT, now=NOW, hours=1, classes=(ToolClass.FIX, ToolClass.SHELL))
    make_grant(APARTMENT, now=NOW, hours=1, classes=FIX)


def test_an_output_number_belongs_to_the_probe_and_the_probe_needs_one(
    key: Ed25519PrivateKey,
) -> None:
    grant = _probe_grant(key)
    with pytest.raises(ValidationError, match="output"):
        call(grant, MaintenanceTool.CONTROL_PROBE, now=NOW)
    with pytest.raises(ValidationError, match="output"):
        call(grant, MaintenanceTool.SERVICES, now=NOW, output=3)
    with pytest.raises(ValidationError):
        call(grant, MaintenanceTool.CONTROL_PROBE, now=NOW, output=0)
    assert call(grant, MaintenanceTool.CONTROL_PROBE, now=NOW, output=3).output == 3


def test_the_answer_knows_only_thermoctls_refusal_codes() -> None:
    ControlProbeOutput(accepted=False, rejection="trockenlauf", ends_at=None)
    with pytest.raises(ValidationError):
        ControlProbeOutput(accepted=False, rejection="Wohnzimmer 21,5 °C", ends_at=None)
    with pytest.raises(ValidationError):
        ControlProbeOutput(accepted=True, rejection=None, ends_at=None, temperature=21.5)  # type: ignore[call-arg]


# -- the agent decides ----------------------------------------------------------------


def test_probe_passes_number_person_and_grant_to_thermoctl(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    probe = RecordingProbe()
    executor = _executor(tmp_path, key, thermoctl_probe=probe)
    grant = _probe_grant(key)

    result = executor.handle(call(grant, MaintenanceTool.CONTROL_PROBE, now=NOW, output=17))

    assert result.ok is True, result
    assert isinstance(result.output, ControlProbeOutput)
    assert result.output.accepted is True
    assert result.output.ends_at is not None
    assert probe.calls == [(17, "techniker", grant.grant().grant_id)]
    log = (tmp_path / "local.log").read_text(encoding="utf-8")
    assert "werkzeug=control_probe" in log and "ausgang=17" in log
    assert "stellprobe-ende" in log and "angenommen=ja" in log


def test_a_refusal_from_thermoctl_is_an_answer_not_an_error(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    probe = RecordingProbe(rejection="trockenlauf")
    executor = _executor(tmp_path, key, thermoctl_probe=probe)

    result = executor.handle(
        call(_probe_grant(key), MaintenanceTool.CONTROL_PROBE, now=NOW, output=17)
    )

    assert result.ok is True
    assert isinstance(result.output, ControlProbeOutput)
    assert (result.output.accepted, result.output.rejection) == (False, "trockenlauf")
    assert "grund=trockenlauf" in (tmp_path / "local.log").read_text(encoding="utf-8")


def test_a_maintenance_grant_never_reaches_the_outputs(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    probe = RecordingProbe()
    executor = _executor(tmp_path, key, thermoctl_probe=probe)
    ordinary = signed(key, make_grant(APARTMENT, now=NOW))

    result = executor.handle(call(ordinary, MaintenanceTool.CONTROL_PROBE, now=NOW, output=17))

    assert result.rejection == RejectionReason.CLASS_NOT_GRANTED
    assert probe.calls == []


def test_without_a_local_log_no_probe(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    probe = RecordingProbe()
    executor = _executor(tmp_path, key, thermoctl_probe=probe)
    (tmp_path / "local.log").mkdir()  # not writable as a file

    result = executor.handle(
        call(_probe_grant(key), MaintenanceTool.CONTROL_PROBE, now=NOW, output=17)
    )

    assert result.rejection == RejectionReason.NO_LOCAL_LOG
    assert probe.calls == []


def test_an_expired_probe_grant_is_refused_without_fleet(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    probe = RecordingProbe()
    grant = _probe_grant(key)
    later = NOW + timedelta(hours=1, seconds=1)
    executor = MaintenanceExecutor(
        apartment_id=APARTMENT,
        public_key=key.public_key(),
        state_path=tmp_path / "state.json",
        local_log_path=tmp_path / "local.log",
        sources=seeded_sources(tmp_path, thermoctl_probe=probe),
        now=lambda: later,
    )

    result = executor.handle(call(grant, MaintenanceTool.CONTROL_PROBE, now=later, output=17))

    assert result.rejection == RejectionReason.EXPIRED
    assert probe.calls == []


def test_the_same_request_starts_at_most_one_probe(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    probe = RecordingProbe()
    executor = _executor(tmp_path, key, thermoctl_probe=probe)
    request = call(_probe_grant(key), MaintenanceTool.CONTROL_PROBE, now=NOW, output=17)

    first = executor.handle(request)
    again = executor.handle(MaintenanceRequest.model_validate_json(request.model_dump_json()))

    assert again == first
    assert len(probe.calls) == 1


def test_status_answers_with_numbers_only(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    executor = _executor(tmp_path, key)
    grant = signed(key, make_grant(APARTMENT, now=NOW))

    result = executor.handle(call(grant, MaintenanceTool.CONTROL_PROBE_STATUS, now=NOW))

    assert result.ok is True
    assert isinstance(result.output, ControlProbeStatusOutput)
    assert result.output.outputs == PROBE_OUTPUTS
    text = result.model_dump_json()
    for seeded in SEEDED:
        assert seeded not in text


def test_without_a_thermoctl_connection_the_probe_fails_by_code(
    tmp_path: Path, key: Ed25519PrivateKey
) -> None:
    from agent.maintenance import MaintenanceSources

    sources = seeded_sources(tmp_path)
    executor = MaintenanceExecutor(
        apartment_id=APARTMENT,
        public_key=key.public_key(),
        state_path=tmp_path / "state.json",
        local_log_path=tmp_path / "local.log",
        # The dataclass defaults: no thermoctl configured.
        sources=MaintenanceSources(state_dir=sources.state_dir),
        now=lambda: NOW,
    )

    result = executor.handle(
        call(_probe_grant(key), MaintenanceTool.CONTROL_PROBE, now=NOW, output=17)
    )
    assert result.rejection == RejectionReason.TOOL_FAILED
    status = executor.handle(
        call(
            signed(key, make_grant(APARTMENT, now=NOW)),
            MaintenanceTool.CONTROL_PROBE_STATUS,
            now=NOW,
        )
    )
    assert status.rejection == RejectionReason.TOOL_FAILED


# -- the thermoctl client ---------------------------------------------------------------


def _token_file(tmp_path: Path) -> tuple[Path, str]:
    token = secrets.token_urlsafe(24)
    path = tmp_path / "thermoctl-token"
    path.write_text(token + "\n", encoding="ascii")
    return path, token


def _client(
    tmp_path: Path, handler: Any, seen: list[httpx.Request] | None = None
) -> tuple[ThermoctlProbeClient, str]:
    token_file, token = _token_file(tmp_path)

    def record(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return handler(request)  # type: ignore[no-any-return]

    return (
        ThermoctlProbeClient(
            "http://127.0.0.1:8000", token_file, transport=httpx.MockTransport(record)
        ),
        token,
    )


def test_client_posts_the_probe_with_the_local_token(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    ends = "2026-12-03T12:05:00Z"
    client, token = _client(
        tmp_path,
        lambda _r: httpx.Response(
            200, json={"accepted": True, "rejection": None, "ends_at": ends}
        ),
        seen,
    )

    output = client.start(17, "techniker", "ab" * 16)

    assert output.accepted is True
    assert output.ends_at == datetime(2026, 12, 3, 12, 5, tzinfo=UTC)
    request = seen[0]
    assert (request.method, request.url.path) == ("POST", "/api/v1/control-probe")
    assert request.headers["Authorization"] == f"Bearer {token}"
    assert json.loads(request.content) == {
        "output": 17,
        "person": "techniker",
        "grant_id": "ab" * 16,
    }


def test_client_reads_the_status(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    client, _token = _client(
        tmp_path,
        lambda _r: httpx.Response(
            200,
            json={
                "outputs": [17, 23],
                "active_output": 17,
                "active_until": "2026-12-03T12:05:00+00:00",
                "last_switch": "executed",
            },
        ),
        seen,
    )

    status = client.status()

    assert (seen[0].method, seen[0].url.path) == ("GET", "/api/v1/control-probe")
    assert status.outputs == [17, 23]
    assert status.last_switch == "executed"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"detail": "Missing permission."}),
        httpx.Response(404),
        httpx.Response(302, headers={"Location": "http://elsewhere.example/"}),
        httpx.Response(200, json={"accepted": True, "rejection": None}),
        httpx.Response(200, json={"accepted": False, "rejection": "neu", "ends_at": None}),
        httpx.Response(200, content=b"kein json"),
        # A thermoctl that would hand a reading along: refused, not passed through.
        httpx.Response(
            200, json={"accepted": True, "rejection": None, "ends_at": None, "temp": 21.5}
        ),
    ],
)
def test_client_refuses_any_other_answer(tmp_path: Path, response: httpx.Response) -> None:
    client, _token = _client(tmp_path, lambda _r: response)
    with pytest.raises((httpx.HTTPError, ValueError)):
        client.start(17, "techniker", "ab" * 16)


def test_client_without_a_token_file_fails(tmp_path: Path) -> None:
    client = ThermoctlProbeClient(
        "http://127.0.0.1:8000",
        tmp_path / "missing",
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    with pytest.raises(OSError):
        client.status()


@pytest.mark.parametrize("content", [None, "", "two words\n"])
def test_client_with_missing_or_unusable_token_sends_nothing(
    tmp_path: Path, content: str | None
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without a token")

    token_file = tmp_path / "thermoctl-token"
    if content is not None:
        token_file.write_text(content, encoding="ascii")
    client = ThermoctlProbeClient(
        "http://127.0.0.1:8000", token_file, transport=httpx.MockTransport(handler)
    )

    with pytest.raises((OSError, ValueError)):
        client.status()


def test_cli_wires_the_probe_to_the_local_thermoctl(tmp_path: Path) -> None:
    from agent.__main__ import _maintenance_executor
    from protocol.registration import AgentRegistrationFile

    config = AgentRegistrationFile.model_construct(fleet_address="https://fleet.example")
    args = argparse.Namespace(
        apartment_id=APARTMENT,
        maintenance_public_key=str(tmp_path / "missing.pub"),
        zigbee_snapshot_file=str(tmp_path / "zigbee.json"),
        thermoctl_url="http://thermoctl.local:8000",
        thermoctl_token_file=None,
    )
    executor = _maintenance_executor(args, config, tmp_path, "unused")
    assert executor is not None
    probe = executor._sources.thermoctl_probe
    assert isinstance(probe, ThermoctlProbeClient)
    assert probe.base_url == "http://thermoctl.local:8000"
    assert probe.token_file == tmp_path / "thermoctl-token"
