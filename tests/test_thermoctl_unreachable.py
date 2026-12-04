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


def _save(storage: Storage, reachable: bool, at: datetime) -> None:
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
        "thermoctl nicht erreichbar",
        False,
    )

    check_absence_alarms(storage, now, [])
    _login(client, password, totp_secret)
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text
    assert "thermoctl nicht erreichbar" in page
    assert "In Ordnung" not in page
    assert "Meldet sich nicht" not in page  # the other alarm kind has its own words
    assert "thermoctl nicht erreichbar" in client.get("/ui/").text
    assert "thermoctl nicht erreichbar" in client.get("/ui/tasks").text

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
