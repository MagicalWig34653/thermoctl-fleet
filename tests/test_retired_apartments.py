"""Card BB17D150: an apartment that is retired or has no open device assignment
raises no alarm, has its open alarms ended, and produces no task and no count.

The operator's actions go through the real UI routes (`POST .../edit`,
`Storage.remove_device`), the alarm run is the one the background loop calls.
"""

# ruff: noqa: F811 -- pytest fixtures imported from the overview tests

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import AlarmNotification, check_absence_alarms
from fleet.storage import Storage
from fleet.ui_nav import build_nav_counts
from fleet.ui_overview import build_overview, build_undelivered_alarms
from protocol.events import Event
from protocol.zigbee_topology import ZigbeeTopology
from tests.conftest import assign_device, set_apartment_token
from tests.test_ui_overview import (  # noqa: F401 -- fixtures
    _extract_hidden_field,
    _login,
    _make_heartbeat,
    client,
    password,
    storage,
    totp_secret,
    user_id,
)
from tests.test_zigbee_topology_e2e import snapshot

RETIRED = "house7-a03"
ACTIVE = "house7-a04"


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, notification: AlarmNotification) -> None:
        self.sent.append(
            (notification.apartment_id, notification.kind.value, notification.event)
        )

    def notify_raw(self, subject: str, payload: object) -> None:  # pragma: no cover
        raise AssertionError("not used")


def _report(
    storage: Storage, apartment: str, at: datetime, **heartbeat: object
) -> None:
    set_apartment_token(storage, apartment, secrets.token_urlsafe(32))
    storage.save_heartbeat(apartment, _make_heartbeat(apartment, sent_at=at, **heartbeat), at)


def _retire(storage: Storage, apartment: str) -> None:
    record = storage.get_apartment(apartment)
    assert record is not None
    storage.update_apartment(
        apartment,
        label=record.label or apartment,
        floor=record.floor,
        orientation=record.orientation,
        heating_circuits=record.heating_circuits,
        state="retired",
        pilot_mode=record.pilot_mode,
        ui_username="landlord",
        reason="Verkauft",
    )


def _remove_device(storage: Storage, apartment: str, now: datetime) -> None:
    assignment = storage.get_current_assignment(apartment)
    assert assignment is not None
    storage.remove_device(
        apartment,
        expected_assignment_id=assignment.id,
        target_state="in_storage",
        reason="Ausgebaut",
        ui_username="landlord",
        now=now,
    )


@pytest.mark.parametrize("take_out", ["retire", "remove_device"])
def test_no_alarm_for_an_apartment_out_of_operation(storage: Storage, take_out: str) -> None:
    start = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, RETIRED, start)
    _report(storage, ACTIVE, start)
    if take_out == "retire":
        _retire(storage, RETIRED)
    else:
        _remove_device(storage, RETIRED, start)
    notifier = _Recorder()

    check_absence_alarms(storage, start + timedelta(hours=1), [notifier])

    assert notifier.sent == [(ACTIVE, "not_reporting", "raised")]
    assert storage.get_latest_alarm(RETIRED, "not_reporting") is None


@pytest.mark.parametrize("take_out", ["retire", "remove_device"])
def test_open_alarms_are_ended_once(storage: Storage, take_out: str) -> None:
    start = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, RETIRED, start)
    notifier = _Recorder()
    check_absence_alarms(storage, start + timedelta(minutes=10), [notifier])
    storage.raise_alarm(RETIRED, "thermoctl_unreachable", "high", start)
    storage.raise_alarm(RETIRED, "control_stalled", "high", start)
    if take_out == "retire":
        _retire(storage, RETIRED)
    else:
        _remove_device(storage, RETIRED, start + timedelta(minutes=11))
    notifier.sent.clear()

    check_absence_alarms(storage, start + timedelta(minutes=12), [notifier])
    check_absence_alarms(storage, start + timedelta(minutes=13), [notifier])

    assert sorted(notifier.sent) == [
        (RETIRED, "control_stalled", "cleared"),
        (RETIRED, "not_reporting", "cleared"),
        (RETIRED, "thermoctl_unreachable", "cleared"),
    ]
    for kind in ("control_stalled", "not_reporting", "thermoctl_unreachable"):
        alarm = storage.get_latest_alarm(RETIRED, kind)
        assert alarm is not None
        assert alarm.cleared_at is not None


def test_no_task_and_no_count_for_apartments_out_of_operation(storage: Storage) -> None:
    now = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    fault = {"kind": "sensor_fault", "zone": "Bad", "since": (now - timedelta(days=3)).isoformat()}
    _report(storage, RETIRED, now, weakest_battery_percent=5, worst_signal_quality=5,
            open_faults=[fault])
    _retire(storage, RETIRED)
    storage.create_apartment(
        "house7-a05", property_id=None, label="Neu", floor=None, orientation=None,
        heating_circuits=1, state="occupied", pilot_mode=False,
    )
    _report(storage, ACTIVE, now)

    overview = build_overview(storage, now + timedelta(minutes=1))

    assert overview.inbox == []
    assert overview.headline == "Alles in Ordnung."
    assert build_nav_counts(storage, now).tasks == 0
    assert build_nav_counts(storage, now).weak_signals == 0
    metrics = overview.metrics
    assert (metrics.reachable_count, metrics.monitored_count) == (1, 1)
    assert metrics.reachable_ok
    labels = {tile.apartment_id: tile.status_label for tile in overview.tiles}
    assert labels[RETIRED] == "Außer Betrieb"
    assert labels["house7-a05"] == "Keine Basisstation"
    assert overview.activity == [] or all(
        "house7-a03" not in entry.subtitle for entry in overview.activity
    )


def test_ui_retiring_an_apartment_silences_it(
    client: TestClient,
    storage: Storage,
    user_id: int,
    password: str,
    totp_secret: str,
) -> None:
    now = datetime.now(UTC)
    _report(storage, RETIRED, now - timedelta(hours=2))
    check_absence_alarms(storage, now, [_Recorder()])
    _login(client, password, totp_secret)
    assert "Meldet sich nicht" in client.get("/ui/").text

    form = client.get(f"/ui/inventory/apartments/{RETIRED}/edit")
    response = client.post(
        f"/ui/inventory/apartments/{RETIRED}/edit",
        data={
            "csrf_token": _extract_hidden_field(form.text, "csrf_token"),
            "label": RETIRED,
            "floor": "",
            "orientation": "",
            "heating_circuits": "0",
            "state": "retired",
            "reason": "Verkauft",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    check_absence_alarms(storage, datetime.now(UTC), [_Recorder()])

    home = client.get("/ui/").text
    assert "Meldet sich nicht" not in home
    assert "Meldet sich wieder" not in home
    listing = client.get("/ui/apartments").text
    assert "Außer Betrieb" in listing
    assert "Meldet sich nicht</span>" not in listing
    detail = client.get(f"/ui/apartments/{RETIRED}").text
    assert "Außer Betrieb" in detail
    assert "Vor Ort prüfen" not in detail
    # Neutral notice, an ended (not "fixed") alarm, no setup prompt for the gateway.
    assert '<div class="notice gray">' in detail
    assert ">beendet</span>" in detail
    assert ">behoben</span>" not in detail
    assert "Nächster Schritt" not in detail
    assert RETIRED not in client.get("/ui/funk").text
    assert "Nicht überwacht" in listing


def test_failed_all_clear_of_a_retired_apartment_is_retried(storage: Storage) -> None:
    start = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, RETIRED, start)
    check_absence_alarms(storage, start + timedelta(minutes=10), [_Recorder()])
    _retire(storage, RETIRED)

    class _Broken(_Recorder):
        def notify(self, notification: AlarmNotification) -> None:
            raise RuntimeError("channel down")

    check_absence_alarms(storage, start + timedelta(minutes=11), [_Broken()])
    notifier = _Recorder()
    check_absence_alarms(storage, start + timedelta(minutes=12), [notifier])
    check_absence_alarms(storage, start + timedelta(minutes=13), [notifier])

    assert notifier.sent == [(RETIRED, "not_reporting", "cleared")]


def test_fault_reports_of_a_retired_apartment_leave_the_activity_feed(storage: Storage) -> None:
    now = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, RETIRED, now)
    event = Event(schluessel="zigbee2mqtt:bridge", schwere="stoerung", titel="t", text="x")
    storage.save_event(RETIRED, event, now)
    assert build_overview(storage, now).activity

    _retire(storage, RETIRED)

    assert build_overview(storage, now).activity == []


def test_a_newly_assigned_gateway_gets_the_grace_time_first(storage: Storage) -> None:
    start = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, RETIRED, start)
    _remove_device(storage, RETIRED, start)
    storage.register_device(
        "replacement", model="rpi4", acquisition_date=start.date(),
        image_version="1", watchdog_version="1",
    )
    confirmed = start + timedelta(days=7)
    assign_device(storage, "replacement", RETIRED, now=confirmed)
    notifier = _Recorder()

    # The old gateway's heartbeat says nothing about the new one.
    check_absence_alarms(storage, confirmed + timedelta(minutes=3), [notifier])
    assert notifier.sent == []

    check_absence_alarms(storage, confirmed + timedelta(minutes=30), [notifier])
    assert notifier.sent == [(RETIRED, "not_reporting", "raised")]


def test_idle_apartments_do_not_crowd_others_out_of_the_activity_feed(storage: Storage) -> None:
    now = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
    _report(storage, ACTIVE, now)
    storage.raise_alarm(ACTIVE, "not_reporting", "high", now)
    for number in range(6):
        idle = f"idle-{number}"
        _report(storage, idle, now)
        storage.raise_alarm(idle, "not_reporting", "high", now + timedelta(minutes=1))
        storage.save_event(
            idle,
            Event(schluessel="zigbee2mqtt:bridge", schwere="stoerung", titel="t", text="x"),
            now + timedelta(minutes=2),
        )
        _retire(storage, idle)

    titles = [entry.title for entry in build_overview(storage, now + timedelta(hours=1)).activity]

    assert titles == ["Meldet sich nicht"]


def test_apartment_page_with_a_network_map_still_says_out_of_operation(
    client: TestClient,
    storage: Storage,
    user_id: int,
    password: str,
    totp_secret: str,
) -> None:
    set_apartment_token(storage, RETIRED, secrets.token_urlsafe(32))
    storage.save_zigbee_topology(
        RETIRED, ZigbeeTopology.model_validate(snapshot(datetime.now(UTC)))
    )
    _retire(storage, RETIRED)
    _login(client, password, totp_secret)

    detail = client.get(f"/ui/apartments/{RETIRED}").text

    assert '<div class="notice gray">' in detail
    assert "Betriebsstatus unbekannt" not in detail
    assert "Betriebsdaten zur Heizung stehen noch aus" not in detail


def test_undelivered_banner_skips_apartments_out_of_operation(storage: Storage) -> None:
    set_apartment_token(storage, RETIRED, secrets.token_urlsafe(32))
    now = datetime.now(UTC).replace(tzinfo=None)
    alarm = storage.raise_alarm(RETIRED, kind="not_reporting", urgency="high", raised_at=now)
    assert alarm is not None
    storage.clear_alarm(alarm.id, now)
    assert build_undelivered_alarms(storage, now)
    _retire(storage, RETIRED)

    assert build_undelivered_alarms(storage, now) == []
