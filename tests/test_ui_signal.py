"""Funkempfang: Übersicht `/ui/funk` (Karte "Zigbee-Netzkarte", Schritt Fleet).

Eingestuft (schwach/mittel/gut) wird nur nach dem LQI der Netzkarte, die die
Basisstation schickt. Die frühere Messart (`devices.worst_signal_quality` aus der
Statusmeldung, 0-100) stuft auf dieser Seite nichts mehr ein; sie steht nur als
Rohwert bei Wohnungen ohne Netzkarte (Nachforderung Runde 5, Befund 2). Im
Posteingang bleibt sie der Auslöser des Alarms aus Spezifikation Abschnitt 8.

Echte, migrierte SQLite-Datenbank, echte Test-App (kein Mock), Login wie in
`tests/test_ui_tasks.py`.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.permissions import Permission
from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_overview import build_overview
from fleet.ui_signal import SignalView, build_signal_view
from fleet.ui_tasks import (
    SIGNAL_BORDERLINE_BELOW,
    SIGNAL_WEAK_BELOW,
    build_task_overview,
    classify_signal,
)
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from protocol.zigbee_topology import GOOD_FROM, WEAK_BELOW, ZigbeeTopology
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
#
# Nachforderung Runde 5, Befund 2 (Karte 1E9E3185): Die Übersicht stuft nur nach
# einer Messart ein, dem LQI der Netzkarte. Jede eingestufte Wohnung steht in der
# Tabelle, auch die guten; eine Wohnung ohne Netzkarte wird nicht eingestuft, sondern
# steht unter „Ohne Netzkarte“ mit dem Rohwert der früheren Messart.


def _map(storage: Storage, apartment: str, worst_lqi: int | None, *,
         no_path: bool = False, age: timedelta = timedelta(minutes=3),
         base: datetime = NOW) -> None:
    """Coordinator, router (LQI 200) and an end device with `worst_lqi`."""

    nodes: list[dict[str, object]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 200},
    ]
    links: list[dict[str, object]] = [{"source": 0, "target": 1, "lqi": 200}]
    if worst_lqi is not None:
        nodes.append({"role": "end_device", "depth": 2, "lqi": worst_lqi})
        links.append({"source": 1, "target": 2, "lqi": worst_lqi})
    if no_path:
        nodes.append({"role": "end_device", "depth": None, "lqi": None})
    storage.set_apartment_token(apartment, secrets.token_urlsafe(32))
    storage.save_zigbee_topology(apartment, ZigbeeTopology.model_validate(
        {"taken_at": (base - age).isoformat(), "nodes": nodes, "links": links}
    ))


def _view(storage: Storage) -> SignalView:
    return build_signal_view(storage.get_house_overview(include_zigbee=True), NOW)


def test_every_mapped_apartment_is_a_row_weakest_first_including_the_good(
    storage: Storage,
) -> None:
    _map(storage, "h-mid", 100)
    _map(storage, "h-good", 210)
    _map(storage, "h-weak", 40)
    _map(storage, "h-path", 180, no_path=True)
    _map(storage, "h-good2", 150)

    view = _view(storage)

    assert [(r.apartment_id, r.level, r.level_label) for r in view.rows] == [
        ("h-path", "weak", "Schwach"),
        ("h-weak", "weak", "Schwach"),
        ("h-mid", "borderline", "Mittel"),
        ("h-good2", "good", "Gut"),
        ("h-good", "good", "Gut"),
    ]
    assert (view.weak_count, view.borderline_count, view.good_count) == (2, 1, 2)


def test_apartment_without_map_is_not_graded_by_the_earlier_measure(storage: Storage) -> None:
    """Die frühere Messart (0-100 aus der Statusmeldung) stuft nicht mehr ein: Die
    Wohnung zählt weder als schwach/mittel/gut noch als „keine Angabe“, sondern steht
    unter „Ohne Netzkarte“, mit ihrem Rohwert."""

    _report(storage, "h-low", 12)
    _report(storage, "h-high", 80)
    _map(storage, "h-mapped", 200)

    view = _view(storage)

    assert [r.apartment_id for r in view.rows] == ["h-mapped"]
    assert (view.weak_count, view.borderline_count, view.good_count) == (0, 0, 1)
    assert view.unknown_rows == []
    assert [(r.apartment_id, r.signal_quality, r.signal_alarm) for r in view.without_map] == [
        ("h-low", 12, True),
        ("h-high", 80, False),
    ]


def test_without_map_is_ordered_weakest_earlier_value_first(storage: Storage) -> None:
    _report(storage, "h-b", 45)
    _report(storage, "h-a", 45)
    _report(storage, "h-c", 29)

    view = _view(storage)

    assert [r.apartment_id for r in view.without_map] == ["h-c", "h-a", "h-b"]
    assert [r.signal_alarm for r in view.without_map] == [True, False, False]


def test_never_reported_and_empty_map_are_no_value_not_without_map(storage: Storage) -> None:
    storage.set_apartment_token("h-never", secrets.token_urlsafe(32))
    storage.set_apartment_token("h-empty", secrets.token_urlsafe(32))
    storage.save_zigbee_topology("h-empty", ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": [], "links": []}
    ))

    view = _view(storage)

    assert view.rows == [] and view.without_map == []
    assert [(r.apartment_id, r.never_reported) for r in view.unknown_rows] == [
        ("h-empty", False), ("h-never", True),
    ]


def test_ties_are_ordered_by_apartment_id(storage: Storage) -> None:
    _map(storage, "h-z", 40)
    _map(storage, "h-a", 40)

    assert [r.apartment_id for r in _view(storage).rows] == ["h-a", "h-z"]


def test_row_carries_label_link_level_label_and_map_age(storage: Storage) -> None:
    prop = storage.create_property(name="Haus 1", address="Musterweg 1")
    storage.create_apartment(
        "h/1-a", property_id=prop.id, label="Wohnung 01", floor="EG", orientation=None,
        state="occupied", heating_circuits=2, pilot_mode=False,
    )
    _map(storage, "h/1-a", 40, age=timedelta(minutes=7))

    (row,) = _view(storage).rows

    assert row.label == "Wohnung 01"
    assert row.property_name == "Haus 1"
    assert row.href == "/ui/apartments/h%2F1-a#zigbee-netz"
    assert row.level_label == "Schwach"
    assert row.worst_lqi == 40
    assert row.last_contact_text == "vor 7 Min."
    assert row.stale_hint is None
    assert (row.devices_below, row.devices_measured) == (1, 2)


def test_empty_fleet_gives_an_empty_view() -> None:
    view = build_signal_view([], NOW)

    assert view.rows == []
    assert view.unknown_rows == []
    assert view.without_map == []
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


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


def _section(html: str, css_class: str) -> str:
    match = re.search(rf'<section[^>]*class="{css_class}".*?</section>', html, re.S)
    return match.group(0) if match else ""


def test_every_headline_number_is_found_on_the_page_in_the_same_words(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Befund 2: Die Kopfzeile zählte „1 gut“ für eine Wohnung, die in keiner
    Tabellenzeile stand, sondern nur unter „Ohne Netzkarte“. Jede Zahl der Kopfzeile
    muss sich jetzt in der Tabelle bzw. im gleichnamigen Abschnitt abzählen lassen."""

    _map(storage, "h-weak", 40)
    _map(storage, "h-path", 200, no_path=True)
    _map(storage, "h-mid", 100)
    _map(storage, "h-good", 200)
    _report(storage, "h-quiet", 80)
    storage.set_apartment_token("h-never", secrets.token_urlsafe(32))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    summary = _text(re.search(r'<p[^>]*id="signal-summary".*?</p>', html, re.S).group(0))
    assert summary == "2 schwach · 1 mittel · 1 gut · 1 ohne Netzkarte · 1 keine Angabe"

    table = html[html.index("<tbody"):html.index("</tbody>")]
    rows = re.findall(r"<tr>.*?</tr>", table, re.S)
    levels = [re.search(r"(Schwach|Mittel|Gut) ·", _text(row)).group(1) for row in rows]
    assert levels == ["Schwach", "Schwach", "Mittel", "Gut"]
    assert "h-good" in rows[-1] and "LQI 200" in _text(rows[-1])
    no_map = _section(html, "signal-no-map")
    unknown = _section(html, "signal-unknown")
    assert re.findall(r'class="row-link"', no_map) == ['class="row-link"']
    assert "h-quiet" in no_map
    assert re.findall(r'class="row-link"', unknown) == ['class="row-link"']
    assert "h-never" in unknown
    # Kopfzeile und Abschnitte benutzen dieselben Wörter.
    assert re.search(r"<h2[^>]*>Ohne Netzkarte</h2>", no_map)
    assert re.search(r"<h2[^>]*>Keine Angabe</h2>", unknown)
    # Die Wohnung ohne Netzkarte steht nirgends in der Tabelle und hat keine Einstufung.
    assert "h-quiet" not in table
    assert not re.search(r"\b(Schwach|Mittel|Gut|schwach|mittel|gut)\b", _text(no_map).split(
        "h-quiet"
    )[1])


def test_without_map_shows_the_earlier_value_raw_and_marks_the_alarm_limit(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    _report(storage, "h-low", 12)
    _report(storage, "h-high", 80)
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    no_map = _section(html, "signal-no-map")
    items = re.findall(r"<li>.*?</li>", no_map, re.S)

    assert "h-low" in items[0] and "Signal 12 von 100 (frühere Messart)" in _text(items[0])
    assert 'class="badge error"' in items[0]
    assert "h-high" in items[1] and "Signal 80 von 100 (frühere Messart)" in _text(items[1])
    assert "badge" not in items[1]
    assert "unter 30" in _text(no_map)
    summary = _text(re.search(r'<p[^>]*id="signal-summary".*?</p>', html, re.S).group(0))
    assert summary == "2 ohne Netzkarte"


def test_without_map_with_open_alarm_says_the_apartment_is_silent_and_how_old_the_value_is(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Kreuzreview zu 6e4b836: Der Posteingang meldet „Wohnung meldet sich nicht“ und
    verlinkt hierher. Ohne Netzkarte steht dort nur der Rohwert der früheren Messart;
    ohne Hinweis wirkt ein altes rotes „!“ wie ein aktueller Funkbefund. Der Hinweis
    trägt das Alter der letzten Statusmeldung, eingestuft wird trotzdem nichts."""

    now = datetime.now(UTC)  # the page computes ages against the real clock
    _report(storage, "h-silent", 10, age=timedelta(hours=2), base=now)
    storage.raise_alarm(
        "h-silent", kind="not_reporting", urgency="high", raised_at=now - timedelta(hours=1),
    )
    _report(storage, "h-fresh", 10, base=now)
    login_as(role_id=ensure_admin_role(storage))

    view = build_signal_view(storage.get_house_overview(include_zigbee=True), now)
    assert view.rows == []
    silent, fresh = sorted(view.without_map, key=lambda r: r.apartment_id != "h-silent")
    assert silent.stale_hint is not None and "Wohnung meldet sich nicht" in silent.stale_hint
    assert "vor 2 Std." in silent.stale_hint
    assert fresh.stale_hint is None

    html = client.get("/ui/funk").text
    no_map = _section(html, "signal-no-map")
    items = {
        ("h-silent" if "h-silent" in item else "h-fresh"): _text(item)
        for item in re.findall(r"<li>.*?</li>", no_map, re.S)
    }
    assert "Wohnung meldet sich nicht" in items["h-silent"]
    assert "Stand der letzten Meldung vor 2 Std." in items["h-silent"]
    assert "meldet sich nicht" not in items["h-fresh"]
    # Weiterhin keine Einstufung und keine Tabellenzeile.
    table = html[html.index("<tbody"):html.index("</tbody>")]
    assert "h-silent" not in table
    assert not re.search(r"\b(Schwach|Mittel|Gut|schwach|mittel|gut)\b", items["h-silent"])


def test_page_renders_rows_in_order_with_links_and_age(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    prop = storage.create_property(name="Haus 1", address="Musterweg 1")
    for apartment, label in (("h-a", "Wohnung Anna"), ("h-b", "Wohnung Berta")):
        storage.create_apartment(
            apartment, property_id=prop.id, label=label, floor=None, orientation=None,
            state="occupied", heating_circuits=2, pilot_mode=False,
        )
    _map(storage, "h-b", 100, age=timedelta(minutes=2), base=datetime.now(UTC))
    _map(storage, "h-a", 40, age=timedelta(minutes=9), base=datetime.now(UTC))
    login_as(role_id=ensure_admin_role(storage))

    response = client.get("/ui/funk")

    assert response.status_code == 200
    html = response.text
    assert "Zigbee-Netz" in html
    assert html.index("Wohnung Anna") < html.index("Wohnung Berta")
    assert 'href="/ui/apartments/h-a#zigbee-netz"' in html
    assert "Schwach · LQI 40" in _text(html)
    assert "Mittel · LQI 100" in _text(html)
    assert "vor 9 Min." in html
    assert "1 von 2 Geräten schwach" in _text(html)
    assert response.headers["cache-control"] == "no-store"
    assert 'aria-current="page"' in html  # the sidebar entry is active


def test_page_without_weak_apartments_is_calm(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    _map(storage, "h-a", 200)
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text

    summary = _text(re.search(r'<p[^>]*id="signal-summary".*?</p>', html, re.S).group(0))
    assert summary == "Kein schwacher Empfang · 1 gut"
    table = html[html.index("<tbody"):html.index("</tbody>")]
    assert "Gut · LQI 200" in _text(table)


def test_page_without_any_value_says_so(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text

    summary = _text(re.search(r'<p[^>]*id="signal-summary".*?</p>', html, re.S).group(0))
    assert summary == "Noch keine Messwerte"
    assert "sobald ihre Basisstation eine Netzkarte" in _text(html)


def test_intro_promises_only_what_the_table_holds(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    login_as(role_id=ensure_admin_role(storage))

    page = _text(client.get("/ui/funk").text)

    assert "Empfang je Wohnung nach der letzten Netzkarte ihrer Basisstation" in page
    assert "zeigen noch die frühere Messart" not in page


def test_intro_says_how_the_table_is_really_sorted(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Kreuzreview Runde 7, Nit 3: „die schwächste zuerst“ klang nach reiner
    LQI-Reihenfolge. Sortiert wird aber zuerst nach der Zahl der Geräte ohne Pfad (die
    meisten vorn), erst dann nach dem schlechtesten LQI (der niedrigste vorn): Eine
    Wohnung mit einem Gerät ohne Pfad und sonst LQI 200 steht vor einer mit LQI 40."""

    _map(storage, "s-weak", 40)
    _map(storage, "s-path", 200, no_path=True)
    _map(storage, "s-good", 210)
    # Zwei Geräte ohne Pfad, sonst LQI 220: vor der Wohnung mit nur einem.
    storage.set_apartment_token("s-twopaths", secrets.token_urlsafe(32))
    nodes: list[dict[str, object]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "end_device", "depth": 1, "lqi": 220},
        {"role": "end_device", "depth": None, "lqi": None},
        {"role": "end_device", "depth": None, "lqi": None},
    ]
    storage.save_zigbee_topology("s-twopaths", ZigbeeTopology.model_validate({
        "taken_at": (NOW - timedelta(minutes=2)).isoformat(), "nodes": nodes,
        "links": [{"source": 0, "target": 1, "lqi": 220}],
    }))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    table = html[html.index("<tbody"):html.index("</tbody>")]
    order = list(dict.fromkeys(re.findall(r"\bs-[a-z]+", table)))
    assert order == ["s-twopaths", "s-path", "s-weak", "s-good"], order
    heading = re.search(r'<div class="page-heading">.*?</p>', html, re.S)
    assert heading is not None
    intro = _text(heading.group(0))
    assert "schwächste zuerst" not in intro
    assert (
        "Sortiert ist nach der Zahl der Geräte ohne Pfad, die meisten zuerst, dann nach dem "
        "schlechtesten LQI, der niedrigste zuerst." in intro
    )


def test_intro_tells_the_two_ungraded_groups_apart_in_the_heading_words(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Abnahme Runde 5, Nit 1: Der Einleitungssatz sprach nur von „Basisstationen ohne
    Netzkarte“ und warf damit beide Abschnitte darunter zusammen. Er nennt jetzt beide
    mit den Wörtern ihrer Überschriften und sagt, worin sie sich unterscheiden."""

    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    heading = re.search(r'<div class="page-heading">.*?</p>', html, re.S)
    assert heading is not None
    intro = _text(heading.group(0))

    assert (
        "„Ohne Netzkarte“: Die Basisstation hat sich gemeldet, aber noch keine Netzkarte "
        "geschickt." in intro
    )
    assert (
        "„Keine Angabe“: Die Basisstation hat sich noch nie gemeldet, oder ihre Netzkarte "
        "zeigt außer ihr selbst nichts oder nur verbundene Geräte ohne Empfangswert." in intro
    )
    assert "Basisstationen ohne Netzkarte stehen darunter" not in intro


def _map_without_values(storage: Storage, apartment: str, *, unconnected: bool) -> None:
    """Netzkarte ganz ohne LQI-Werte; mit `unconnected` zusätzlich ein Gerät ohne Pfad."""

    nodes: list[dict[str, object]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "end_device", "depth": 1, "lqi": None},
    ]
    if unconnected:
        nodes.append({"role": "end_device", "depth": None, "lqi": None})
    storage.set_apartment_token(apartment, secrets.token_urlsafe(32))
    storage.save_zigbee_topology(apartment, ZigbeeTopology.model_validate(
        {"taken_at": datetime.now(UTC).isoformat(), "nodes": nodes, "links": []}
    ))


def test_intro_names_each_case_in_the_group_it_really_lands_in(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Kreuzreview zu Runde 5: Die Einleitung muss für jeden Fall aus
    `fleet.ui_signal` stimmen, nicht nur für die beiden naheliegenden. Jeder Fall wird
    echt angelegt; geprüft wird, in welchem Teil der Seite die Wohnung landet und dass
    genau der Satz der Einleitung für diesen Teil ihren Grund nennt."""

    # Nie gemeldet: weder Statusmeldung noch Netzkarte.
    storage.set_apartment_token("c-never", secrets.token_urlsafe(32))
    # Netzkarte ohne Geräte.
    storage.set_apartment_token("c-empty", secrets.token_urlsafe(32))
    storage.save_zigbee_topology("c-empty", ZigbeeTopology.model_validate(
        {"taken_at": datetime.now(UTC).isoformat(), "nodes": [], "links": []}
    ))
    # Nur die Basisstation selbst, mit Empfangswert (Kreuzreview Runde 7, Nit 3): der
    # Koordinator zählt nicht als Gerät, also keine Angabe.
    storage.set_apartment_token("c-coordinator", secrets.token_urlsafe(32))
    storage.save_zigbee_topology("c-coordinator", ZigbeeTopology.model_validate({
        "taken_at": datetime.now(UTC).isoformat(),
        "nodes": [{"role": "coordinator", "depth": 0, "lqi": 255}], "links": [],
    }))
    # Netzkarte ohne Empfangswerte, alle Geräte verbunden.
    _map_without_values(storage, "c-novalues", unconnected=False)
    # Netzkarte ohne Empfangswerte, aber mit einem Gerät ohne Pfad: Tabelle, „Schwach“.
    _map_without_values(storage, "c-nopath", unconnected=True)
    # Veraltete Statusmeldung (zwei Tage alt), nie eine Netzkarte.
    _report(storage, "c-stale", 80, age=timedelta(days=2), base=datetime.now(UTC))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    heading = re.search(r'<div class="page-heading">.*?</p>', html, re.S)
    assert heading is not None
    intro = _text(heading.group(0))
    table_part, rest = intro.split("„Ohne Netzkarte“:")
    no_map_part, unknown_part = rest.split("„Keine Angabe“:")
    sentence = {"table": table_part, "signal-no-map": no_map_part,
                "signal-unknown": unknown_part}
    table = html[html.index("<tbody"):html.index("</tbody>")]
    place = {
        "table": table,
        "signal-no-map": _section(html, "signal-no-map"),
        "signal-unknown": _section(html, "signal-unknown"),
    }
    cases = {
        "c-never": ("signal-unknown", "Die Basisstation hat sich noch nie gemeldet"),
        "c-empty": ("signal-unknown", "ihre Netzkarte zeigt außer ihr selbst nichts"),
        "c-coordinator": ("signal-unknown", "ihre Netzkarte zeigt außer ihr selbst nichts"),
        "c-novalues": ("signal-unknown", "oder nur verbundene Geräte ohne Empfangswert"),
        "c-nopath": ("table", "Ein Gerät ohne Pfad zur Basisstation zählt als schwach"),
        "c-stale": ("signal-no-map", "Die Basisstation hat sich gemeldet, aber noch keine "
                    "Netzkarte geschickt"),
    }
    for apartment, (group, reason) in cases.items():
        landed = [name for name, part in place.items() if apartment in part]
        assert landed == [group], (apartment, landed)
        assert reason in sentence[group], (apartment, group, sentence[group])
    row = next(r for r in re.findall(r"<tr>.*?</tr>", table, re.S) if "c-nopath" in r)
    assert "Schwach · Kein Pfad" in _text(row)


def test_intro_is_short_and_says_each_group_positively(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord]
) -> None:
    """Abnahme Runde 6, Befund 5: Der letzte Satz („…keine Empfangswerte und kein Gerät
    ohne Pfad“) hatte doppelte Verneinung und Fachbegriff. Runde 8, Befund 5: Statt
    weniger, aber verschachtelter Sätze höchstens sechs kurze, ohne Semikolon.
    „Pfad zum Koordinator“ heißt hier „Verbindung zur Basisstation“, „LQI“ und „ohne
    Pfad“ bleiben, weil die Tabelle darunter genau diese Wörter zeigt („LQI 40“,
    „Kein Pfad“)."""

    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    heading = re.search(r'<div class="page-heading">.*?</p>', html, re.S)
    assert heading is not None
    intro = _text(heading.group(0)).split("Zigbee-Netz", 1)[1].strip()

    sentences = re.findall(r"[^.]+\.(?:\s|$)", intro)
    assert len(sentences) <= 6, sentences
    # Abnahme Runde 8, Befund 5: Der erste Satz reihte Maß, drei Grenzen und die Regel
    # „ohne Pfad zählt als schwach“ mit Semikolons aneinander. Jeder Satz bleibt kurz,
    # keine Semikolonkette, und die Grenzen stehen so da, wie der Code einstuft.
    assert ";" not in intro
    for sentence_text in sentences:
        assert len(sentence_text.split()) <= 25, sentence_text
    assert (
        f"Gemessen wird die Empfangsstärke (LQI, 0 bis 255): unter {WEAK_BELOW} schwach, "
        f"{WEAK_BELOW} bis {GOOD_FROM - 1} mittel, ab {GOOD_FROM} gut." in intro
    ), intro
    assert "Ein Gerät ohne Pfad zur Basisstation zählt als schwach." in intro
    assert "Koordinator" not in intro
    assert "und kein" not in intro and "weder" not in intro
    assert "LQI" in intro and "ohne Pfad" in intro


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
