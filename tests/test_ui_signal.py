"""Funkempfang: Uebersicht schwacher Wohnungen (Karte "Zigbee-Netzkarte",
Schritt Fleet). Datenbasis sind nur die vorhandenen Heartbeat-Felder
`devices.worst_signal_quality` und `devices.per_device[].signal_quality`
-- keine Protokolländerung, keine Namen (Spezifikation Abschnitt 6).

Echte, migrierte SQLite-Datenbank, echte Test-App (kein Mock), Login wie in
`tests/test_ui_tasks.py`.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.permissions import Permission
from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_overview import build_overview
from fleet.ui_signal import build_signal_view
from fleet.ui_tasks import (
    SIGNAL_BORDERLINE_BELOW,
    SIGNAL_WEAK_BELOW,
    build_task_overview,
    classify_signal,
)
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import ensure_admin_role

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _heartbeat(
    apartment: str, worst: int, per_device: list[dict[str, object]] | None = None
) -> Heartbeat:
    return Heartbeat.model_validate(
        {
            "apartment": apartment,
            "sent_at": NOW.isoformat(),
            "agent": "0.1.0",
            "protocol_version": PROTOCOL_VERSION,
            "thermoctl": {"version": "0.9.5", "reachable": True, "mode": "armed"},
            "control": {
                "last_decision": NOW.isoformat(),
                "zones": 6,
                "zones_with_heat_demand": 2,
                "zones_without_reading": 0,
            },
            "devices": {
                "zigbee_bridge": "connected",
                "weakest_battery_percent": 80,
                "worst_signal_quality": worst,
                "silent_devices": 0,
                "per_device": per_device or [],
            },
            "system": {
                "uptime_s": 962114,
                "memory_free_percent": 41,
                "disk_free_percent": 68,
                "clock_drift_s": 0.4,
            },
            "open_faults": [],
        }
    )


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/signal.db"
    upgrade(url)
    return create_storage(url)


def _report(
    storage: Storage,
    apartment: str,
    worst: int,
    *,
    age: timedelta = timedelta(minutes=3),
    per_device: list[dict[str, object]] | None = None,
    base: datetime = NOW,
) -> None:
    storage.set_apartment_token(apartment, secrets.token_urlsafe(32))
    storage.save_heartbeat(apartment, _heartbeat(apartment, worst, per_device), base - age)


# -- thresholds -----------------------------------------------------------------


def test_threshold_constants_follow_the_specification() -> None:
    # Specification section 8: "worst value under 30" is the signal alarm.
    assert SIGNAL_WEAK_BELOW == 30
    assert SIGNAL_BORDERLINE_BELOW == 50


@pytest.mark.parametrize(
    ("value", "level"),
    [
        (0, "weak"),
        (29, "weak"),
        (30, "borderline"),
        (49, "borderline"),
        (50, "good"),
        (100, "good"),
    ],
)
def test_classify_signal_at_the_boundaries(value: int, level: str) -> None:
    assert classify_signal(value) == level


# -- view builder ---------------------------------------------------------------


def test_view_sorts_weakest_first_and_separates_good_and_unknown(storage: Storage) -> None:
    _report(storage, "h-b", 45)
    _report(storage, "h-a", 12)
    _report(storage, "h-c", 29)
    _report(storage, "h-good", 50)
    storage.set_apartment_token("h-never", secrets.token_urlsafe(32))

    view = build_signal_view(storage.get_house_overview(), NOW)

    assert [(r.apartment_id, r.worst_signal_quality, r.level) for r in view.rows] == [
        ("h-a", 12, "weak"),
        ("h-c", 29, "weak"),
        ("h-b", 45, "borderline"),
    ]
    assert view.good_count == 1
    assert [r.apartment_id for r in view.unknown_rows] == ["h-never"]
    assert view.weak_count == 2
    assert view.borderline_count == 1


def test_ties_are_ordered_by_apartment_id(storage: Storage) -> None:
    _report(storage, "h-z", 20)
    _report(storage, "h-a", 20)

    view = build_signal_view(storage.get_house_overview(), NOW)

    assert [r.apartment_id for r in view.rows] == ["h-a", "h-z"]


def test_row_carries_label_link_level_label_and_heartbeat_age(storage: Storage) -> None:
    prop = storage.create_property(name="Haus 1", address="Musterweg 1")
    storage.create_apartment(
        "h/1-a", property_id=prop.id, label="Wohnung 01", floor="EG", orientation=None,
        state="occupied", heating_circuits=2, pilot_mode=False,
    )
    _report(storage, "h/1-a", 22, age=timedelta(minutes=7))

    (row,) = build_signal_view(storage.get_house_overview(), NOW).rows

    assert row.label == "Wohnung 01"
    assert row.property_name == "Haus 1"
    assert row.href == "/ui/apartments/h%2F1-a"
    assert row.level_label == "Schwach"
    assert row.last_contact_text == "vor 7 Min."
    assert row.stale_hint is None


def test_borderline_row_is_labelled_in_words(storage: Storage) -> None:
    _report(storage, "h-a", 40)

    (row,) = build_signal_view(storage.get_house_overview(), NOW).rows

    assert row.level_label == "Grenzwertig"


def test_per_device_counts_only_with_values(storage: Storage) -> None:
    _report(
        storage,
        "h-a",
        18,
        per_device=[
            {"device_id": "0x00158d00000000a1", "signal_quality": 18},
            {"device_id": "0x00158d00000000a2", "signal_quality": 29},
            {"device_id": "0x00158d00000000a3", "signal_quality": 30},
            {"device_id": "0x00158d00000000a4", "signal_quality": None, "battery_percent": 50},
        ],
    )
    _report(storage, "h-b", 20)  # no per_device list at all

    rows = {r.apartment_id: r for r in build_signal_view(storage.get_house_overview(), NOW).rows}

    assert rows["h-a"].devices_below == 2
    assert rows["h-a"].devices_measured == 3
    assert rows["h-b"].devices_below is None
    assert rows["h-b"].devices_measured is None


def test_apartment_with_open_alarm_is_listed_but_marked_stale(storage: Storage) -> None:
    _report(storage, "h-a", 10, age=timedelta(hours=2))
    storage.raise_alarm(
        "h-a", kind="not_reporting", urgency="high", raised_at=NOW - timedelta(hours=1),
    )

    (row,) = build_signal_view(storage.get_house_overview(), NOW).rows

    assert row.stale_hint is not None
    assert "meldet sich nicht" in row.stale_hint
    assert row.last_contact_text == "vor 2 Std."


def test_empty_fleet_gives_an_empty_view() -> None:
    view = build_signal_view([], NOW)

    assert view.rows == []
    assert view.unknown_rows == []
    assert view.good_count == 0


# -- inbox (Aufgaben/Übersicht) -------------------------------------------------


def test_task_overview_lists_only_weak_apartments(storage: Storage) -> None:
    _report(storage, "h-a", 29)
    _report(storage, "h-b", 30)
    _report(storage, "h-c", 5)

    tasks = build_task_overview(storage, NOW).weak_signals

    assert [(t.apartment_id, t.worst_signal_quality) for t in tasks] == [("h-c", 5), ("h-a", 29)]


def test_inbox_has_one_weak_signal_item_without_double_counting(storage: Storage) -> None:
    _report(storage, "h-a", 12)

    overview = build_overview(storage, NOW)

    items = [i for i in overview.inbox if i.kind == "weak_signal"]
    assert len(items) == 1
    assert items[0].title == "Schwacher Funkempfang"
    assert "12" in items[0].subtitle
    assert items[0].action_href == "/ui/funk"
    assert items[0].apartment_id == "h-a"
    # Only this one apartment is affected; battery/update/fault are untouched.
    assert [i.kind for i in overview.inbox] == ["weak_signal"]
    assert overview.kind_counts == {"weak_signal": 1}


def test_borderline_apartment_is_not_an_inbox_item(storage: Storage) -> None:
    _report(storage, "h-a", 40)

    assert build_overview(storage, NOW).inbox == []


# -- HTTP -----------------------------------------------------------------------


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_unauthenticated_redirects_to_login(client: TestClient) -> None:
    response = client.get("/ui/funk", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login"


def test_page_renders_rows_in_order_with_links_and_age(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    prop = storage.create_property(name="Haus 1", address="Musterweg 1")
    for apartment, label in (("h-a", "Wohnung Anna"), ("h-b", "Wohnung Berta")):
        storage.create_apartment(
            apartment, property_id=prop.id, label=label, floor=None, orientation=None,
            state="occupied", heating_circuits=2, pilot_mode=False,
        )
    _report(storage, "h-b", 44, age=timedelta(minutes=2), base=datetime.now(UTC))
    _report(
        storage, "h-a", 15, age=timedelta(minutes=9), base=datetime.now(UTC),
        per_device=[{"device_id": "0x00158d00000000a1", "signal_quality": 15},
                    {"device_id": "0x00158d00000000a2", "signal_quality": 80}],
    )
    _report(storage, "h-fine", 90)
    storage.set_apartment_token("h-never", secrets.token_urlsafe(32))
    login_as(role_id=ensure_admin_role(storage))

    response = client.get("/ui/funk")

    assert response.status_code == 200
    html = response.text
    assert "Zigbee-Netz" in html
    assert html.index("Wohnung Anna") < html.index("Wohnung Berta")
    assert 'href="/ui/apartments/h-a"' in html
    assert "Schwach" in html
    assert "Grenzwertig" in html
    assert "vor 9 Min." in html
    assert "1 von 2 Geräten" in html
    assert "keine angabe" in html.lower()
    assert "h-never" in html
    # Good apartments are only counted, never a table row. h-fine reports without a
    # map, so it is named once more under "Ohne Netzkarte" (where to switch it on).
    table = html[html.index("<table"):html.index("</table>")]
    assert "h-fine" not in table
    no_map = html[html.index('class="signal-no-map"'):]
    assert 'href="/ui/apartments/h-fine"' in no_map[:no_map.index("</section>")]
    assert response.headers["cache-control"] == "no-store"
    assert 'aria-current="page"' in html  # the sidebar entry is active


def test_page_without_weak_apartments_is_calm(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    _report(storage, "h-a", 80)
    login_as(role_id=ensure_admin_role(storage))

    response = client.get("/ui/funk")

    assert response.status_code == 200
    assert "Kein schwacher Empfang" in response.text


def test_read_only_role_can_open_the_page_and_the_route_is_guarded(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """`view` is implicit in every role (storage adds it), so "no permission"
    is not reachable through roles; what protects the page is the declared
    `view` permission (also covered fleet-wide by test_ui_route_coverage)
    and the login redirect above."""

    from tests.test_ui_route_coverage import dependency_permissions, ui_api_routes

    _report(storage, "h-a", 15)
    login_as(role_id=storage.create_ui_role("Lesen", set()).id)

    assert client.get("/ui/funk").status_code == 200
    (route,) = [r for r in ui_api_routes() if r.path == "/ui/funk"]
    assert dependency_permissions(route) == {Permission.VIEW}


def test_sidebar_links_to_the_page(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    login_as(role_id=ensure_admin_role(storage))

    assert 'href="/ui/funk"' in client.get("/ui/").text
