"""Protocol side of the two independent fleet addresses (card B307C101):
the optional fallback fields of `agent-registration.json` and the additive
`fleet_path` heartbeat field. Written before the implementation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from protocol.heartbeat import (
    FleetPath,
    FleetPathReport,
    Heartbeat,
    PathState,
)
from protocol.registration import AgentRegistrationFile
from protocol.version import PROTOCOL_VERSION

PIN_A = "sha256:" + "ab" * 32
PIN_B = "sha256:" + "cd" * 32


def _file(**overrides: object) -> AgentRegistrationFile:
    values: dict[str, object] = {
        "fleet_address": "https://fleet.example.org",
        "certificate_fingerprint": PIN_A,
        "registration_code": "code",
    }
    values.update(overrides)
    return AgentRegistrationFile.model_validate(values)


def test_registration_file_without_fallback_is_unchanged() -> None:
    parsed = _file()
    assert parsed.fallback_fleet_address is None
    assert parsed.fallback_certificate_fingerprint is None


def test_registration_file_accepts_a_complete_fallback_on_another_host() -> None:
    parsed = _file(
        fallback_fleet_address="https://fleet.example.net:8443",
        fallback_certificate_fingerprint=PIN_B,
    )
    assert parsed.fallback_fleet_address == "https://fleet.example.net:8443"
    assert parsed.fallback_certificate_fingerprint == PIN_B


def test_registration_file_roundtrips_through_json() -> None:
    original = _file(
        fallback_fleet_address="https://fleet.example.net",
        fallback_certificate_fingerprint=PIN_B,
    )
    assert AgentRegistrationFile.model_validate_json(original.model_dump_json()) == original


def test_fallback_address_without_its_own_pin_is_refused() -> None:
    """Equally strict on both paths: no pin, no fallback -- there is no
    "reuse the primary's pin" shortcut."""

    with pytest.raises(ValidationError):
        _file(fallback_fleet_address="https://fleet.example.net")


def test_fallback_pin_without_an_address_is_refused() -> None:
    with pytest.raises(ValidationError):
        _file(fallback_certificate_fingerprint=PIN_B)


@pytest.mark.parametrize(
    "address",
    [
        "http://fleet.example.net",
        "ftp://fleet.example.net",
        "fleet.example.net",
        "https://",
    ],
)
def test_fallback_must_be_a_real_https_address(address: str) -> None:
    with pytest.raises(ValidationError):
        _file(fallback_fleet_address=address, fallback_certificate_fingerprint=PIN_B)


@pytest.mark.parametrize(
    "address",
    [
        "https://fleet.example.org",
        "https://FLEET.example.org",
        "https://fleet.example.org:8443",  # same host, other port: not an independent path
    ],
)
def test_fallback_on_the_primary_host_is_refused(address: str) -> None:
    with pytest.raises(ValidationError):
        _file(fallback_fleet_address=address, fallback_certificate_fingerprint=PIN_B)


def test_fallback_path_prefix_must_match_the_primary_one() -> None:
    """The transport only swaps the origin, never the path."""

    with pytest.raises(ValidationError):
        _file(
            fleet_address="https://fleet.example.org/api",
            fallback_fleet_address="https://fleet.example.net/other",
            fallback_certificate_fingerprint=PIN_B,
        )
    parsed = _file(
        fleet_address="https://fleet.example.org/api",
        fallback_fleet_address="https://fleet.example.net/api/",
        fallback_certificate_fingerprint=PIN_B,
    )
    assert parsed.fallback_fleet_address is not None


def _heartbeat_payload() -> dict[str, object]:
    return {
        "apartment": "house7-a03",
        "sent_at": datetime(2026, 12, 2, 12, 0, tzinfo=UTC).isoformat(),
        "agent": "0.1.0-dev",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"version": "1.0", "reachable": True, "mode": "armed"},
        "control": {
            "last_decision": datetime(2026, 12, 2, 11, 59, tzinfo=UTC).isoformat(),
            "zones": 3,
            "zones_with_heat_demand": 1,
            "zones_without_reading": 0,
        },
        "devices": {
            "zigbee_bridge": "connected",
            "weakest_battery_percent": 80,
            "worst_signal_quality": 90,
            "silent_devices": 0,
        },
        "system": {
            "uptime_s": 1,
            "memory_free_percent": 50,
            "disk_free_percent": 50,
            "clock_drift_s": 0.1,
        },
    }


def test_heartbeat_without_fleet_path_still_validates() -> None:
    assert Heartbeat.model_validate(_heartbeat_payload()).fleet_path is None


def test_heartbeat_carries_the_fleet_path_report() -> None:
    payload = _heartbeat_payload()
    payload["fleet_path"] = {"active": "fallback", "primary": "failing", "fallback": "ok"}
    report = Heartbeat.model_validate(payload).fleet_path
    assert report == FleetPathReport(
        active=FleetPath.FALLBACK, primary=PathState.FAILING, fallback=PathState.OK
    )


def test_fleet_path_report_without_configured_fallback() -> None:
    report = FleetPathReport(active=FleetPath.PRIMARY, primary=PathState.OK, fallback=None)
    assert report.fallback is None


def test_fleet_path_report_refuses_unknown_values() -> None:
    with pytest.raises(ValidationError):
        FleetPathReport.model_validate({"active": "third", "primary": "ok", "fallback": None})
