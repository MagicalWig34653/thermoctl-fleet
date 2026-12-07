"""`agent.thermoctl_reader` (card 0DC50CB8): `GET /api/v1/health` -> `ThermoctlSnapshot`.

Everything that goes wrong ends as `reachable=False` with unknown values --
never as an invented number. The E2E case at the bottom reads a real thermoctl.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agent.thermoctl_reader import read_system_state, read_thermoctl
from tests.thermoctl_instance import migrated_thermoctl, running_thermoctl, seed

HEALTH = {
    "version": "0.30.0",
    "mode": "armed",
    "control": {
        "last_decision": "2026-12-04T07:29:00Z",
        "zones": 6,
        "zones_with_heat_demand": 2,
        "zones_without_reading": 1,
    },
    "devices": {
        "zigbee_bridge": "connected",
        "weakest_battery_percent": None,
        "worst_signal_quality": 47,
        "silent_devices": 0,
        "per_device": [
            {"device_id": "0x00124b0000000001", "battery_percent": None, "signal_quality": 47}
        ],
    },
    "open_faults": [{"kind": "sensor_fault", "since": "2026-12-03T06:12:00Z", "zone": "Bad"}],
}


def _token_file(tmp_path: Path, content: str = "secret-token\n") -> Path:
    path = tmp_path / "thermoctl-token"
    path.write_text(content)
    return path


def _read(tmp_path: Path, handler, token_file: Path | None = None):
    return read_thermoctl(
        "http://thermoctl.test",
        token_file or _token_file(tmp_path),
        transport=httpx.MockTransport(handler),
    )


def test_reads_every_part_and_sends_the_token(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=HEALTH)

    snapshot = _read(tmp_path, handler)

    assert str(seen[0].url) == "http://thermoctl.test/api/v1/health"
    assert seen[0].headers["Authorization"] == "Bearer secret-token"
    assert snapshot.thermoctl.reachable is True
    assert (snapshot.thermoctl.version, snapshot.thermoctl.mode) == ("0.30.0", "armed")
    assert snapshot.control is not None and snapshot.control.zones_without_reading == 1
    assert snapshot.devices is not None and snapshot.devices.weakest_battery_percent is None
    assert snapshot.devices.per_device[0].signal_quality == 47
    assert [fault.zone for fault in snapshot.open_faults] == ["Bad"]


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _refused,
        lambda request: httpx.Response(403, json={"detail": "Recht health.read fehlt"}),
        lambda request: httpx.Response(404),
        lambda request: httpx.Response(302, headers={"Location": "http://elsewhere.test/"}),
        lambda request: httpx.Response(200, text="<html>"),
        lambda request: httpx.Response(200, json={"status": "ok"}),
    ],
    ids=["refused", "forbidden", "old-thermoctl", "redirect", "not-json", "wrong-shape"],
)
def test_anything_unreadable_is_not_reachable_and_invents_nothing(tmp_path: Path, handler) -> None:
    snapshot = _read(tmp_path, handler)

    assert snapshot.thermoctl.reachable is False
    assert snapshot.thermoctl.version is None and snapshot.thermoctl.mode is None
    assert snapshot.control is None and snapshot.devices is None
    assert snapshot.open_faults == []


@pytest.mark.parametrize("content", [None, "", "two words\n"])
def test_missing_or_unusable_token_sends_nothing(tmp_path: Path, content: str | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request without a token")

    path = tmp_path / "absent" if content is None else _token_file(tmp_path, content)

    assert _read(tmp_path, handler, path).thermoctl.reachable is False


def test_token_never_reaches_the_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _read(tmp_path, lambda request: httpx.Response(401))
    assert "401" in caplog.text
    assert "secret-token" not in caplog.text


def test_system_state_reads_proc_and_leaves_unreadable_unknown(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "uptime").write_text("962114.52 100.0\n")
    (proc / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 410 kB\n")

    state = read_system_state(proc_root=proc, data_path=tmp_path, clock_drift_s=0.4)
    assert (state.uptime_s, state.memory_free_percent, state.clock_drift_s) == (962114, 41, 0.4)
    assert state.disk_free_percent is not None

    empty = read_system_state(
        proc_root=tmp_path / "none", data_path=tmp_path / "none", clock_drift_s=None
    )
    assert json.loads(empty.model_dump_json()) == {
        "uptime_s": None,
        "memory_free_percent": None,
        "disk_free_percent": None,
        "clock_drift_s": None,
    }


def test_reads_a_real_thermoctl_instance(tmp_path: Path) -> None:
    with running_thermoctl(tmp_path) as (base_url, token):
        token_file = _token_file(tmp_path, token)
        snapshot = read_thermoctl(base_url, token_file)
        wrong = read_thermoctl(base_url, _token_file(tmp_path, "wrong"))

    assert snapshot.thermoctl.reachable is True
    assert snapshot.thermoctl.mode == "dry_run"
    assert snapshot.control is not None
    assert (snapshot.control.zones, snapshot.control.zones_with_heat_demand) == (1, 1)
    assert snapshot.control.last_decision is not None
    assert snapshot.devices is not None and snapshot.devices.zigbee_bridge == "unknown"
    assert wrong.thermoctl.reachable is False

    # thermoctl gone: same URL, nothing listening.
    assert read_thermoctl(base_url, token_file).thermoctl.reachable is False


def test_shipped_token_script_works_against_a_real_thermoctl(tmp_path: Path) -> None:
    """The Python that `thermoctl-agent-token.sh` runs inside the thermoctl
    container, run unchanged against a real thermoctl: it imports thermoctl
    internals, so a moved module only shows up like this."""

    script = Path("image/common/thermoctl/thermoctl-agent-token.sh").read_text()
    code = script.split("python -c '\n", 1)[1].split("\n')\"", 1)[0]
    *_, run = migrated_thermoctl(tmp_path)
    assert run("-c", code).strip() == "NOSETUP"
    seed(run)
    answer = run("-c", code).strip()
    assert answer.startswith("NEW tctl_"), answer
    assert run("-c", code, stdin=answer.removeprefix("NEW ") + "\n").strip() == "KEEP"
