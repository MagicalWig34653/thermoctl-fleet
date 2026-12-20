"""Acceptance check f-4b82e4b7 round 3 (card 0DC50CB8), points 2-7 and nits."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from fleet.alarms import check_absence_alarms
from fleet.storage import Storage
from fleet.ui_house import build_house_overview
from fleet.ui_overview import _tile_item, build_overview
from fleet.ui_portfolio import attention_breakdown, build_activity
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.test_ui_faults import (  # noqa: F401 -- fixtures
    APARTMENT,
    _login,
    _make_apartment,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)

DEVICE = "0x00158d0007a1b2c3"


def _save(
    storage: Storage,
    *,
    reachable: bool = True,
    at: datetime | None = None,
    mode: str = "armed",
    bridge: str = "connected",
    faults: list[dict[str, str]] | None = None,
) -> None:
    at = at or datetime.now(UTC) - timedelta(seconds=30)
    body: dict[str, Any] = {
        "apartment": APARTMENT,
        "sent_at": at.isoformat(),
        "agent": "0.3.0",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"reachable": reachable},
        "system": {},
        "open_faults": faults or [],
    }
    if reachable:
        body["thermoctl"]["mode"] = mode
        body["system"] = {"uptime_s": 11 * 86400 + 60, "clock_drift_s": 0.4}
        body["devices"] = {
            "zigbee_bridge": bridge,
            "silent_devices": 0,
            "worst_signal_quality": 62,
            "per_device": [{"device_id": DEVICE, "battery_percent": 80, "signal_quality": 62}],
        }
    storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), at)


def _text(client: TestClient, tab: str) -> str:
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht={tab}").text
    return " ".join(re.sub(r"<[^>]+>", " ", page).split())


def test_unreachable_thermoctl_does_not_share_the_storage_symbol(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage, reachable=False)

    item = _tile_item(build_house_overview(storage, datetime.now(UTC))[0])
    _login(client, password, totp_secret)
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text

    assert item.icon == "unplug"
    # the glyph exists (an unknown name would fall back to the grid)
    assert "M9 2v6" in client.get("/ui/tasks").text
    assert "M9 2v6" in page


def test_device_list_names_unreachable_thermoctl_as_the_reason(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage, reachable=False)
    _login(client, password, totp_secret)

    text = _text(client, "ueberblick")

    assert (
        "Keine Angaben je Gerät, solange das Programm auf der Basisstation thermoctl nicht "
        "erreicht." in text
    )
    assert "sendet diese Liste noch nicht" not in text


def test_devices_have_a_readable_name_and_no_old_measure_jargon(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage)
    _login(client, password, totp_secret)

    text = _text(client, "ueberblick")

    assert "Funkgerät 1 Kennung endet auf b2c3" in text
    assert DEVICE not in text
    assert "Signal 62 von 100" in text
    assert "frühere Messart" not in text
    assert "frühere Messart" not in client.get("/ui/signal").text
    assert "frühere Messart" not in client.get("/ui/tasks").text


def test_alarm_appears_in_recent_activity_raised_and_cleared(storage: Storage) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=5)
    _save(storage, reachable=False, at=start)
    check_absence_alarms(storage, start + timedelta(seconds=10), [])

    def titles() -> list[str]:
        now = datetime.now(UTC)
        return [e.title for e in build_activity(storage, build_house_overview(storage, now), now)]

    assert "Heizungssteuerung nicht erreichbar" in titles()
    _save(storage, at=start + timedelta(minutes=2))
    check_absence_alarms(storage, start + timedelta(minutes=2, seconds=10), [])
    assert "Heizungssteuerung wieder erreichbar" in titles()


def test_mode_is_german(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _login(client, password, totp_secret)
    for mode, label in (
        ("armed", "Scharf geschaltet (schaltet die Heizung)"),
        ("dry_run", "Probebetrieb (schaltet nichts)"),
    ):
        _save(storage, mode=mode, at=datetime.now(UTC))
        text = _text(client, "technik")
        assert f"Modus {label}" in text
        assert mode not in text


def test_bridge_state_never_contradicts_an_open_bridge_fault(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _login(client, password, totp_secret)
    since = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    _save(storage, faults=[{"kind": "bridge_fault", "since": since, "zone": ""}])

    text = _text(client, "ueberblick")
    assert "Zigbee-Bridge gestört, siehe Störungen" in text
    assert "Zigbee-Bridge verbunden" not in text

    _save(storage, bridge="disconnected", at=datetime.now(UTC))
    assert "Zigbee-Bridge getrennt" in _text(client, "ueberblick")


def test_technik_numbers_are_german(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage)
    _login(client, password, totp_secret)

    text = _text(client, "technik")

    assert "Laufzeit seit 11 Tagen" in text
    assert "Uhrabweichung 0,4 s" in text


def test_attention_breakdown_adds_up_to_the_total(storage: Storage) -> None:
    _make_apartment(storage)
    _save(storage)
    counts = build_overview(storage, datetime.now(UTC)).kind_counts
    kinds = {*counts, "alarm", "fault", "unreachable", "storage_wear"}

    foot = attention_breakdown({kind: 2 for kind in kinds})

    shown = sum(int(n) for n in re.findall(r"(?:^|· |\+ )(\d+) ", foot))
    assert shown == 2 * len(kinds), foot


def test_zigbee_setup_hint_comes_after_the_values(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage)
    _login(client, password, totp_secret)

    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text

    assert page.index('id="zigbee-netz"') > page.index('id="devices-heading"')
