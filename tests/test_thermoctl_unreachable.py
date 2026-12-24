"""Section 8 "thermoctl not responding": a heartbeat with
`thermoctl.reachable=false` is a high-urgency alarm and never shows as
"In Ordnung" (acceptance check f-4b82e4b7, point 1). Point 5: the "unbekannt"
values name the reason and the next step."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from fleet.alarms import AlarmKind, AlarmNotification, Urgency, check_absence_alarms
from fleet.storage import Storage
from fleet.ui_house import build_house_overview
from fleet.ui_overview import _tile_item
from fleet.ui_portfolio import build_metrics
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


class _Notifier:
    def __init__(self) -> None:
        self.seen: list[AlarmNotification] = []

    def notify(self, notification: AlarmNotification) -> None:
        self.seen.append(notification)

    def notify_raw(self, subject: str, payload: object) -> None:
        raise AssertionError("not used")


def _save(
    storage: Storage, reachable: bool, at: datetime, *, zones: int | None = None
) -> None:
    control = {} if zones is None else {
        "control": {
            "last_decision": None,
            "zones": zones,
            "zones_with_heat_demand": 0,
            "zones_without_reading": 0,
        }
    }  # fmt: skip
    storage.save_heartbeat(
        APARTMENT,
        Heartbeat.model_validate(
            {
                "apartment": APARTMENT,
                "sent_at": at.isoformat(),
                "agent": "0.1.0",
                "protocol_version": PROTOCOL_VERSION,
                "thermoctl": {"reachable": reachable},
                "system": {},
                "open_faults": [],
                **control,
            }
        ),
        at,
    )


def test_unreachable_thermoctl_raises_one_high_alarm_and_clears_again(storage: Storage) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(minutes=4)
    notifier = _Notifier()
    _save(storage, False, start)

    check_absence_alarms(storage, start + timedelta(seconds=10), [notifier])
    check_absence_alarms(storage, start + timedelta(seconds=40), [notifier])

    assert [(n.kind, n.urgency, n.event) for n in notifier.seen] == [
        (AlarmKind.THERMOCTL_UNREACHABLE, Urgency.HIGH, "raised")
    ]

    _save(storage, True, start + timedelta(minutes=2))
    check_absence_alarms(storage, start + timedelta(minutes=2, seconds=10), [notifier])

    assert [n.event for n in notifier.seen] == ["raised", "cleared"]


def test_silent_apartment_keeps_the_thermoctl_alarm_open(storage: Storage) -> None:
    _make_apartment(storage)
    start = datetime.now(UTC) - timedelta(hours=1)
    notifier = _Notifier()
    _save(storage, False, start)

    check_absence_alarms(storage, start + timedelta(seconds=10), [notifier])
    check_absence_alarms(storage, start + timedelta(minutes=20), [notifier])

    assert [(n.kind, n.event) for n in notifier.seen] == [
        (AlarmKind.THERMOCTL_UNREACHABLE, "raised"),
        (AlarmKind.NOT_REPORTING, "raised"),
    ]


def test_tile_and_chip_never_say_in_ordnung(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    _save(storage, False, now - timedelta(seconds=30))

    # before any alarm run: the heartbeat alone decides what is shown
    (tile,) = build_house_overview(storage, now)
    assert (tile.status, tile.status_label, tile.quiet) == (
        "unreachable",
        "Heizungssteuerung nicht erreichbar",
        False,
    )

    check_absence_alarms(storage, now, [])
    _login(client, password, totp_secret)
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text
    assert "Heizungssteuerung nicht erreichbar" in page
    assert "In Ordnung" not in page
    assert "Meldet sich nicht" not in page  # the other alarm kind has its own words
    assert "Heizungssteuerung nicht erreichbar" in client.get("/ui/").text
    assert "Heizungssteuerung nicht erreichbar" in client.get("/ui/tasks").text

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik").text
    assert "Warum „unbekannt“?" in technik
    assert "Nächster Schritt:" in technik


def test_reachable_apartment_with_missing_values_names_the_reason(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage, True, datetime.now(UTC) - timedelta(seconds=30))
    _login(client, password, totp_secret)

    technik = client.get(f"/ui/apartments/{APARTMENT}?ansicht=technik").text

    assert "Die Basisstation hat diese Werte nicht mitgeschickt" in technik
    assert "Nächster Schritt:" in technik


def _page(client: TestClient, tab: str) -> str:
    return client.get(f"/ui/apartments/{APARTMENT}?ansicht={tab}").text


def test_technik_gives_one_next_step_and_no_agent_update_for_a_current_agent(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    _save(storage, False, datetime.now(UTC) - timedelta(seconds=30))
    _login(client, password, totp_secret)

    technik = _page(client, "technik")

    assert technik.count("Nächster Schritt:") == 1
    assert "Agent aktualisieren" not in technik
    assert "Diese Meldung enthält keine Speicherwerte" in technik


def test_overview_shows_the_alarm_first_and_no_all_clear_in_the_fault_panel(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    _save(storage, False, now - timedelta(seconds=30))
    check_absence_alarms(storage, now, [])
    _login(client, password, totp_secret)

    page = _page(client, "ueberblick")

    assert page.index('class="notice error"') < page.index("Zigbee-Netz</h2>")
    assert "Keine offenen Störungen." not in page
    assert 'href="#alarms-heading"' in page


def test_each_disorder_has_one_term_one_symbol_and_is_not_counted_reachable(
    storage: Storage,
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    _save(storage, False, now - timedelta(seconds=30))
    tiles = build_house_overview(storage, now)

    metrics = build_metrics(tiles, [], {}, now)
    item = _tile_item(tiles[0])

    assert (metrics.reachable_count, metrics.reachable_ok) == (0, False)
    assert item.icon == "unplug"


def test_new_base_station_without_rooms_is_not_told_to_update(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC) - timedelta(seconds=30)
    _save(storage, True, now, zones=0)
    _login(client, password, totp_secret)

    for tab in ("ueberblick", "technik"):
        page = client.get(f"/ui/apartments/{APARTMENT}?ansicht={tab}").text
        assert "noch keine Räume angelegt" in page, tab
        assert "aktuellen Stand bringen" not in page, tab
        assert "sendet diese Liste noch nicht" not in page, tab
