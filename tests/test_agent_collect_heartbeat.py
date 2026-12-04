"""Tests for `agent.loop.collect_heartbeat` and `agent.loop.send_heartbeat`
(card 8FE03FDC, follow-up of 027AE586 B2): the agent assembles the
heartbeat, fills `storage` from the base station's sysfs and the `data`
mount, and the values actually arrive in Fleet.

The end-to-end case uses the **real** `fleet.app.app` over **real** TLS
(`tests.tls_support.run_tls_fleet_app`), a fake sysfs tree of an eMMC
base station and a real directory as `data`, exactly like
`tests/test_agent_heartbeat_sender.py` does for the transport alone.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from agent.loop import ThermoctlSnapshot, collect_heartbeat, send_heartbeat
from agent.transport import build_client
from fleet.app import app
from fleet.storage import Storage, create_storage, get_storage, upgrade
from fleet.storage_wear import WearDay
from protocol.heartbeat import (
    ControlState,
    DeviceState,
    FleetPath,
    FleetPathReport,
    OpenFault,
    PathState,
    StorageMedium,
    SystemState,
    ThermoctlState,
)
from protocol.version import PROTOCOL_VERSION
from tests.test_agent_heartbeat_sender import APARTMENT, _issue_token
from tests.tls_support import run_tls_fleet_app

SENT_AT = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)


def _emmc_base_station(sys_root: Path, *, sectors_written: int) -> None:
    """A CM4-like eMMC (`mmcblk0`) with wear levels A=1, B=2, PRE_EOL normal,
    one ext4 partition with 3 errors (same layout as the kernel's sysfs, see
    `tests/test_agent_storage_wear.py`)."""

    block = sys_root / "block" / "mmcblk0"
    device = block / "device"
    device.mkdir(parents=True)
    (device / "type").write_text("MMC\n")
    (device / "life_time").write_text("0x01 0x02\n")
    (device / "pre_eol_info").write_text("0x01\n")
    fields = [4711, 12, 98765, 3000, 2222, 33, sectors_written, 4000, 0, 5000, 7000]
    (block / "stat").write_text(" ".join(str(value) for value in fields) + "\n")
    ext4 = sys_root / "fs" / "ext4" / "mmcblk0p2"
    ext4.mkdir(parents=True)
    (ext4 / "errors_count").write_text("3\n")


def _thermoctl() -> ThermoctlSnapshot:
    return ThermoctlSnapshot(
        thermoctl=ThermoctlState(version="0.9.5", reachable=True, mode="armed"),
        control=ControlState(
            last_decision=datetime(2026, 12, 4, 7, 29, tzinfo=UTC),
            zones=6,
            zones_with_heat_demand=2,
            zones_without_reading=0,
        ),
        devices=DeviceState(
            zigbee_bridge="connected",
            weakest_battery_percent=62,
            worst_signal_quality=47,
            silent_devices=0,
        ),
        open_faults=[
            OpenFault(
                kind="sensor_fault",
                since=datetime(2026, 12, 3, 6, 12, tzinfo=UTC),
                zone="bathroom",
            )
        ],
    )


def _system() -> SystemState:
    return SystemState(
        uptime_s=962114, memory_free_percent=41, disk_free_percent=68, clock_drift_s=0.4
    )


def _data_with_staging(tmp_path: Path) -> tuple[Path, Path]:
    data = tmp_path / "data"
    staging = data / "staging"
    staging.mkdir(parents=True)
    (staging / "update.raucb.part").write_bytes(b"x" * 1500)
    return data, staging


# -- collect_heartbeat ----------------------------------------------------------


def test_collect_heartbeat_assembles_all_parts_and_fills_storage(tmp_path: Path) -> None:
    sys_root = tmp_path / "sys"
    _emmc_base_station(sys_root, sectors_written=2_000)
    data, staging = _data_with_staging(tmp_path)
    path = FleetPathReport(active=FleetPath.PRIMARY, primary=PathState.OK)

    heartbeat = collect_heartbeat(
        apartment=APARTMENT,
        agent_version="0.2.0",
        thermoctl=_thermoctl(),
        system=_system(),
        now=SENT_AT,
        sys_root=sys_root,
        data_path=data,
        staging_path=staging,
        fleet_path=path,
    )

    assert heartbeat.apartment == APARTMENT
    assert heartbeat.sent_at == SENT_AT
    assert heartbeat.agent == "0.2.0"
    assert heartbeat.protocol_version == PROTOCOL_VERSION
    assert heartbeat.thermoctl.mode == "armed"
    assert heartbeat.control.zones_with_heat_demand == 2
    assert heartbeat.devices.weakest_battery_percent == 62
    assert [fault.zone for fault in heartbeat.open_faults] == ["bathroom"]
    assert heartbeat.system.uptime_s == 962114
    assert heartbeat.fleet_path == path
    storage = heartbeat.storage
    assert storage is not None
    assert storage.medium is StorageMedium.EMMC
    assert (storage.life_time_a, storage.life_time_b, storage.pre_eol) == (1, 2, 1)
    assert storage.written_bytes_since_boot == 2_000 * 512
    assert storage.fs_errors == 3
    assert storage.staging_used_bytes == 1500
    assert storage.data_free_percent is not None


def test_collect_heartbeat_reports_storage_even_without_data_mount(tmp_path: Path) -> None:
    """A base station whose `data` mount is missing still reports its wear
    levels; the fill level stays unknown instead of failing the heartbeat."""

    sys_root = tmp_path / "sys"
    _emmc_base_station(sys_root, sectors_written=10)

    heartbeat = collect_heartbeat(
        apartment=APARTMENT,
        agent_version="0.2.0",
        thermoctl=_thermoctl(),
        system=_system(),
        now=SENT_AT,
        sys_root=sys_root,
        data_path=tmp_path / "missing",
        staging_path=None,
    )

    assert heartbeat.storage is not None
    assert heartbeat.storage.life_time_b == 2
    assert heartbeat.storage.data_free_percent is None
    assert heartbeat.storage.staging_used_bytes is None
    assert heartbeat.fleet_path is None


def test_collect_heartbeat_rejects_a_naive_timestamp(tmp_path: Path) -> None:
    """`sent_at` without a time zone would be read as UTC by Fleet even if it
    was local time -- refused locally instead of drifting by an hour."""

    with pytest.raises(ValueError, match="time zone"):
        collect_heartbeat(
            apartment=APARTMENT,
            agent_version="0.2.0",
            thermoctl=_thermoctl(),
            system=_system(),
            now=datetime(2026, 12, 4, 7, 30),
            sys_root=tmp_path / "sys",
        )


# -- end to end: collected on the "device", arrives in Fleet ------------------------


@pytest.fixture
def app_storage(tmp_path: Path) -> Iterator[Storage]:
    url = f"sqlite:///{tmp_path}/collect-heartbeat-test.db"
    upgrade(url)
    storage = create_storage(url)
    app.dependency_overrides[get_storage] = lambda: storage
    yield storage
    app.dependency_overrides.pop(get_storage, None)


def test_collected_storage_values_arrive_in_fleet(tmp_path: Path, app_storage: Storage) -> None:
    token = _issue_token(app_storage)
    sys_root = tmp_path / "sys"
    _emmc_base_station(sys_root, sectors_written=2_000)
    data, staging = _data_with_staging(tmp_path)
    buffer_path = tmp_path / "heartbeat-buffer.json"

    heartbeat = collect_heartbeat(
        apartment=APARTMENT,
        agent_version="0.2.0",
        thermoctl=_thermoctl(),
        system=_system(),
        now=datetime.now(UTC),
        sys_root=sys_root,
        data_path=data,
        staging_path=staging,
    )
    with run_tls_fleet_app(app, tmp_path / "tls") as (base_url, ca_file, fingerprint):
        with build_client(base_url, fingerprint, ca_file=ca_file, timeout=5.0) as client:
            client.headers["Authorization"] = f"Bearer {token}"
            send_heartbeat(client, heartbeat, apartment=APARTMENT, buffer_path=buffer_path)

    latest = app_storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    stored = latest.heartbeat.storage
    assert stored is not None
    assert stored.medium is StorageMedium.EMMC
    assert (stored.life_time_a, stored.life_time_b, stored.pre_eol) == (1, 2, 1)
    assert stored.fs_errors == 3
    assert stored.staging_used_bytes == 1500
    assert stored.data_free_percent == heartbeat.storage.data_free_percent  # type: ignore[union-attr]
    # Fleet's wear history picked the levels up (migration 0024).
    days = app_storage.list_storage_wear_days(APARTMENT)
    assert [(d.life_time_a, d.life_time_b, d.pre_eol) for d in days] == [(1, 2, 1)]
    assert isinstance(days[0], WearDay) and isinstance(days[0].day, date)
    assert not buffer_path.exists() or json.loads(buffer_path.read_text()) == []


def test_heartbeat_with_storage_is_buffered_while_fleet_is_down(tmp_path: Path) -> None:
    """Fleet unreachable: the heartbeat including `storage` goes to the
    catch-up buffer (section 5) instead of being lost."""

    sys_root = tmp_path / "sys"
    _emmc_base_station(sys_root, sectors_written=7)
    heartbeat = collect_heartbeat(
        apartment=APARTMENT,
        agent_version="0.2.0",
        thermoctl=_thermoctl(),
        system=_system(),
        now=SENT_AT,
        sys_root=sys_root,
    )
    buffer_path = tmp_path / "heartbeat-buffer.json"


    with httpx.Client(base_url="http://127.0.0.1:1", timeout=1.0) as client:
        send_heartbeat(client, heartbeat, apartment=APARTMENT, buffer_path=buffer_path)

    buffered = json.loads(buffer_path.read_text())
    assert len(buffered) == 1
    assert buffered[0]["storage"]["medium"] == "emmc"
    assert buffered[0]["storage"]["written_bytes_since_boot"] == 7 * 512
