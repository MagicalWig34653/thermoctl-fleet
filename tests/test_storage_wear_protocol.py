"""Protocol side of the eMMC wear telemetry (card 027AE586, thermoctl
`docs/konzept-gateway-updates.md`, "Verschleißwerte als Telemetrie in
Fleet"): the additive `storage` heartbeat field. Written before the
implementation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from protocol.heartbeat import Heartbeat, StorageMedium, StorageReport
from protocol.version import PROTOCOL_VERSION


def _heartbeat(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "apartment": "whg-1",
        "sent_at": datetime(2026, 12, 3, 12, 0, tzinfo=UTC).isoformat(),
        "agent": "0.1.0",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"version": "1", "reachable": True, "mode": "armed"},
        "control": {
            "last_decision": datetime(2026, 12, 3, 11, 59, tzinfo=UTC).isoformat(),
            "zones": 3,
            "zones_with_heat_demand": 1,
            "zones_without_reading": 0,
        },
        "devices": {
            "zigbee_bridge": "connected",
            "weakest_battery_percent": 60,
            "worst_signal_quality": 70,
            "silent_devices": 0,
        },
        "system": {
            "uptime_s": 100,
            "memory_free_percent": 50,
            "disk_free_percent": 80,
            "clock_drift_s": 0.1,
        },
    }
    values.update(overrides)
    return values


def test_heartbeat_without_storage_from_an_older_agent_stays_valid() -> None:
    heartbeat = Heartbeat.model_validate(_heartbeat())
    assert heartbeat.storage is None


def test_emmc_report_round_trips() -> None:
    heartbeat = Heartbeat.model_validate(
        _heartbeat(
            storage={
                "medium": "emmc",
                "life_time_a": 1,
                "life_time_b": 2,
                "pre_eol": 1,
                "written_bytes_since_boot": 123_456_789,
                "fs_errors": 0,
            }
        )
    )
    assert heartbeat.storage == StorageReport(
        medium=StorageMedium.EMMC,
        life_time_a=1,
        life_time_b=2,
        pre_eol=1,
        written_bytes_since_boot=123_456_789,
        fs_errors=0,
    )
    again = Heartbeat.model_validate_json(heartbeat.model_dump_json())
    assert again.storage == heartbeat.storage


def test_non_emmc_medium_carries_no_wear_values() -> None:
    report = StorageReport.model_validate({"medium": "sd", "written_bytes_since_boot": 5})
    assert report.life_time_a is None
    assert report.life_time_b is None
    assert report.pre_eol is None


@pytest.mark.parametrize("value", [0, 12, 255, -1])
def test_life_time_outside_the_jedec_levels_is_refused(value: int) -> None:
    # 0x00 "not defined" and 0x0C..0xFF "reserved" are mapped to None by the
    # agent; on the wire only the eleven JEDEC levels 0x01..0x0B exist.
    with pytest.raises(ValidationError):
        StorageReport.model_validate({"medium": "emmc", "life_time_a": value})


@pytest.mark.parametrize("value", [0, 4])
def test_pre_eol_outside_normal_warning_urgent_is_refused(value: int) -> None:
    with pytest.raises(ValidationError):
        StorageReport.model_validate({"medium": "emmc", "pre_eol": value})


def test_unknown_field_is_refused_so_no_free_text_can_ride_along() -> None:
    # Section 6: only counters and register levels, never a kernel message,
    # a mount path or a serial number.
    with pytest.raises(ValidationError):
        StorageReport.model_validate({"medium": "emmc", "serial": "0x1234"})


def test_negative_counters_are_refused() -> None:
    with pytest.raises(ValidationError):
        StorageReport.model_validate({"medium": "emmc", "written_bytes_since_boot": -1})
    with pytest.raises(ValidationError):
        StorageReport.model_validate({"medium": "emmc", "fs_errors": -1})


def test_protocol_version_was_bumped_for_the_storage_field() -> None:
    assert PROTOCOL_VERSION >= 14


def test_fill_level_of_data_and_staging_round_trips() -> None:
    report = StorageReport(
        medium=StorageMedium.EMMC, data_free_percent=63, staging_used_bytes=1_200_000_000
    )
    assert StorageReport.model_validate_json(report.model_dump_json()) == report


@pytest.mark.parametrize("value", [-1, 101])
def test_data_free_percent_outside_0_to_100_is_refused(value: int) -> None:
    with pytest.raises(ValidationError):
        StorageReport(medium=StorageMedium.EMMC, data_free_percent=value)


def test_negative_staging_size_is_refused() -> None:
    with pytest.raises(ValidationError):
        StorageReport(medium=StorageMedium.SD, staging_used_bytes=-1)
