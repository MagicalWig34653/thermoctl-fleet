"""Shared fixtures for the maintenance access tests (thermoctl-fleet-mcp).

`seeded_sources` builds a fake gateway whose every readable source -- logs,
container inspect data, network files, resolver config, sysfs -- is laced with
tenant names, room names, room temperatures, setpoints, a Wi-Fi password, an
IEEE address and a MAC address. `SEEDED` lists every one of them; the tests assert
that none appears in any tool answer, on the agent side and in the MCP response.

All "secrets" here are generated per test run or obviously fake markers, never a
real-looking credential (CLAUDE.md: no secrets in the repo).
"""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.maintenance import MaintenanceSources
from fleet.maintenance_signer import sign_grant
from protocol.maintenance import (
    MAINTENANCE_REQUEST_EXPIRY,
    ControlProbeOutput,
    ControlProbeStatusOutput,
    MaintenanceGrant,
    MaintenanceRequest,
    MaintenanceTool,
    SignedGrant,
    ToolClass,
)

TENANT = "Anna Beispielmieterin"
ROOM = "Wohnzimmer Süd"
# Markers, not realistic temperatures: no timestamp's "seconds.fraction" starts at 60 or above,
# so they cannot turn up by chance in an answer that carries the current time.
ROOM_TEMPERATURE = "73.7119"
SETPOINT = "86.4621"
IEEE = "0x00124b0012345678"
MAC = "dc:a6:32:01:02:03"
WIFI_PASSWORD = "Geheimnis-WLAN-7731"
SSID = "FRITZ!Box Beispielmieterin"

SEEDED: tuple[str, ...] = (
    TENANT,
    "Beispielmieterin",
    ROOM,
    "Wohnzimmer",
    ROOM_TEMPERATURE,
    SETPOINT,
    IEEE,
    MAC,
    WIFI_PASSWORD,
    SSID,
)

_LOG_LINES = [
    f"2026-12-03 10:00:00,000 INFO thermoctl.control zone={ROOM} temperature={ROOM_TEMPERATURE}",
    f"2026-12-03 10:00:01,000 INFO thermoctl.control setpoint {SETPOINT} for {ROOM}",
    f"2026-12-03 10:00:02,000 WARNING thermoctl.users tenant {TENANT} logged in",
    f"2026-12-03 10:00:03,000 ERROR thermoctl.zigbee device {IEEE} ({ROOM}) not answering",
    f"2026-12-03 10:00:04,000 INFO thermoctl.wifi password={WIFI_PASSWORD} ssid={SSID}",
]


def seeded_log_reader(container: str, lines: int) -> list[str]:
    return list(_LOG_LINES[-lines:])


def seeded_container_state(container: str) -> dict[str, object]:
    return {
        "status": "running",
        "started_at": "2026-12-03T09:00:00Z",
        "restart_count": 2,
        "health": "healthy",
        "image": "sha256:" + "ab" * 32,
        # Never read by the agent, present only to prove it stays out:
        "name": f"/thermoctl-{TENANT}",
        "env": [f"WIFI_PASSWORD={WIFI_PASSWORD}", f"ROOM={ROOM}"],
    }


PROBE_OUTPUTS = [17, 23]


class RecordingProbe:
    """Stands in for thermoctl's control probe endpoint: records each start and
    answers like thermoctl would, with a refusal code or a deadline."""

    def __init__(self, rejection: str | None = None) -> None:
        self.rejection = rejection
        self.calls: list[tuple[int, str, str]] = []

    def start(self, output: int, person: str, grant_id: str) -> ControlProbeOutput:
        self.calls.append((output, person, grant_id))
        if self.rejection is not None:
            return ControlProbeOutput(accepted=False, rejection=self.rejection, ends_at=None)  # type: ignore[arg-type]
        return ControlProbeOutput(
            accepted=True,
            rejection=None,
            ends_at=datetime(2026, 12, 3, 12, 5, tzinfo=UTC),
        )

    def status(self) -> ControlProbeStatusOutput:
        return ControlProbeStatusOutput(
            outputs=list(PROBE_OUTPUTS), active_output=None, active_until=None, last_switch=None
        )


def seeded_sources(tmp_path: Path, **overrides: object) -> MaintenanceSources:
    root = tmp_path / "gateway"
    net = root / "sys-class-net"
    for name, state in (
        ("eth0", "up"),
        ("wlan0", "dormant"),
        ("wg0", "unknown"),
        ("wwan0", "down"),
    ):
        (net / name).mkdir(parents=True, exist_ok=True)
        (net / name / "operstate").write_text(state + "\n", encoding="utf-8")
        (net / name / "address").write_text(MAC + "\n", encoding="utf-8")
    (net / "wlan0" / "ssid").write_text(SSID, encoding="utf-8")
    (root / "resolv.conf").write_text(
        "nameserver 192.168.178.1\nnameserver 9.9.9.9\nsearch beispielmieterin.fritz.box\n",
        encoding="utf-8",
    )
    (root / "route").write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "eth0\t00000000\t01B2A8C0\t0003\t0\t0\t100\t00000000\n",
        encoding="utf-8",
    )
    proc = root / "proc"
    proc.mkdir(exist_ok=True)
    (proc / "uptime").write_text("12345.67 40000.00\n", encoding="utf-8")
    (proc / "loadavg").write_text("0.42 0.30 0.20 1/123 4567\n", encoding="utf-8")
    (proc / "meminfo").write_text(
        "MemTotal:        2000000 kB\nMemFree:          500000 kB\nMemAvailable:    1500000 kB\n",
        encoding="utf-8",
    )
    (root / "thermal").write_text("51234\n", encoding="utf-8")
    (root / "throttled").write_text("throttled=0x50005\n", encoding="utf-8")
    (root / "rtc0").write_text("", encoding="utf-8")
    snapshot = {
        "taken_at": "2026-12-03T09:59:00+00:00",
        "nodes": [
            {"role": "coordinator", "depth": 0, "lqi": None},
            {"role": "router", "depth": 1, "lqi": 140},
            {"role": "end_device", "depth": 2, "lqi": 30},
        ],
        "links": [{"source": 0, "target": 1, "lqi": 140}, {"source": 1, "target": 2, "lqi": 30}],
    }
    (root / "zigbee-topology.json").write_text(json.dumps(snapshot), encoding="utf-8")
    state_dir = root / "state"
    state_dir.mkdir(exist_ok=True)
    values: dict[str, object] = {
        "state_dir": state_dir,
        "agent_version": "0.4.2",
        "zigbee_snapshot_path": root / "zigbee-topology.json",
        "log_reader": seeded_log_reader,
        "container_state_reader": seeded_container_state,
        "sys_class_net": net,
        "resolv_conf": root / "resolv.conf",
        "proc_route": root / "route",
        "proc_dir": proc,
        "thermal_path": root / "thermal",
        "throttled_path": root / "throttled",
        "rtc_path": root / "rtc0",
        "docker_socket": root / "no-docker.sock",
        "fleet_host": None,
        "thermoctl_probe": RecordingProbe(),
    }
    values.update(overrides)
    return MaintenanceSources(**values)  # type: ignore[arg-type]


def make_grant(
    apartment_id: str,
    *,
    now: datetime | None = None,
    hours: float = 8,
    classes: tuple[ToolClass, ...] = (ToolClass.SEE, ToolClass.CHECK),
    grant_id: str | None = None,
) -> MaintenanceGrant:
    start = now or datetime.now(UTC)
    return MaintenanceGrant(
        grant_id=grant_id or uuid.uuid4().hex,
        apartment_id=apartment_id,
        classes=list(classes),
        person="techniker",
        reason="Gateway meldet sich unregelmäßig",
        not_before=start,
        expires_at=start + timedelta(hours=hours),
    )


def signed(private_key: Ed25519PrivateKey, grant: MaintenanceGrant) -> SignedGrant:
    return sign_grant(private_key, grant)


def call(
    grant: SignedGrant,
    tool: MaintenanceTool,
    *,
    now: datetime | None = None,
    lines: int | None = None,
    command: str | None = None,
    output: int | None = None,
) -> MaintenanceRequest:
    return MaintenanceRequest(
        request_id=uuid.uuid4().hex,
        expires_at=(now or datetime.now(UTC)) + MAINTENANCE_REQUEST_EXPIRY,
        tool=tool,
        grant=grant,
        lines=lines,
        command=command,
        output=output,
    )


def random_marker() -> str:
    return secrets.token_hex(8)
