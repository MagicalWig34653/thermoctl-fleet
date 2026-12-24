""""Wohnungen" -- the fleet UI's searchable/filterable apartment list
(UI-redesign stage 2, information-architecture area 2).

Mirrors `tests/test_ui_house.py`/`tests/test_ui_overview.py`'s own pattern.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime

import pyotp
import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage, create_storage, get_storage, upgrade
from fleet.ui_apartments_list import build_apartments_list_view
from fleet.ui_auth import generate_totp_secret, hash_password
from fleet.ui_house import ApartmentTile, build_house_overview
from fleet.ui_overview import InboxItem, build_overview
from protocol import PROTOCOL_VERSION, Heartbeat
from protocol.heartbeat import StorageMedium, StorageReport
from tests.conftest import ensure_admin_role, set_apartment_token, store_encrypted_totp_secret

USERNAME = "landlord"
APARTMENT_A = "house7-a03"
APARTMENT_B = "house7-a04"
BASE_TIME = datetime(2026, 9, 22, 12, 0, 0, tzinfo=UTC)


_FULL = "Speicher der Basisstation fast voll"
_LOW = "Speicher der Basisstation wird knapp"


def _make_heartbeat(apartment: str, sent_at: datetime, **overrides: object) -> Heartbeat:
    data = {
        "apartment": apartment,
        "sent_at": sent_at.isoformat(),
        "agent": "0.1.0",
        "protocol_version": 1,
        "thermoctl": {"version": "0.9.5", "reachable": True, "mode": "armed"},
        "control": {
            "last_decision": sent_at.isoformat(),
            "zones": 6,
            "zones_with_heat_demand": 2,
            "zones_without_reading": 0,
        },
        "devices": {
            "zigbee_bridge": "connected",
            "weakest_battery_percent": 62,
            "worst_signal_quality": 47,
            "silent_devices": 0,
        },
        "system": {
            "uptime_s": 962114,
            "memory_free_percent": 41,
            "disk_free_percent": 68,
            "clock_drift_s": 0.4,
        },
        "open_faults": [],
    }
    data.update(overrides)
    return Heartbeat.model_validate(data)


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/apartments-list-test.db"
    upgrade(url)
    return create_storage(url)


def _two_properties(storage: Storage) -> tuple[int, int]:
    property_a = storage.create_property("Musterstraße", "Musterstraße 1")
    property_b = storage.create_property("Beispielweg", "Beispielweg 9")
    storage.create_apartment(
        APARTMENT_A, property_id=property_a.id, label="A", floor="1. OG", orientation=None,
        state="occupied", heating_circuits=1, pilot_mode=False,
    )
    storage.create_apartment(
        APARTMENT_B, property_id=property_b.id, label="B", floor="EG", orientation=None,
        state="occupied", heating_circuits=1, pilot_mode=False,
    )
    return property_a.id, property_b.id


# -- fleet.ui_apartments_list unit tests ---------------------------------------


def test_no_filter_returns_every_apartment(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(tiles, [], query="", property_filter="", state_filter="")

    assert {row.apartment_id for row in view.rows} == {APARTMENT_A, APARTMENT_B}
    assert view.total_count == 2


def test_query_matches_apartment_id_case_insensitively(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(tiles, [], query="A03", property_filter="", state_filter="")

    assert [row.apartment_id for row in view.rows] == [APARTMENT_A]


def test_query_matches_property_name(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(
        tiles, [], query="Beispielweg", property_filter="", state_filter=""
    )

    assert [row.apartment_id for row in view.rows] == [APARTMENT_B]


def test_property_filter_narrows_to_one_property(storage: Storage) -> None:
    property_a_id, _property_b_id = _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(
        tiles, [], query="", property_filter=str(property_a_id), state_filter=""
    )

    assert [row.apartment_id for row in view.rows] == [APARTMENT_A]


def test_state_filter_narrows_to_matching_status(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT_A, _make_heartbeat(APARTMENT_A, sent_at=BASE_TIME), BASE_TIME)
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))  # never reported
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(
        tiles, [], query="", property_filter="", state_filter="never_reported"
    )

    assert [row.apartment_id for row in view.rows] == [APARTMENT_B]


def _tile_with(storage: Storage, *, status: str, storage_tone: str) -> ApartmentTile:
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    storage.save_heartbeat(APARTMENT_A, _make_heartbeat(APARTMENT_A, sent_at=BASE_TIME), BASE_TIME)
    (tile,) = build_house_overview(storage, BASE_TIME)
    return replace(
        tile, status=status, storage_tone=storage_tone, storage_label=_FULL
    )


def _task(kind: str, title: str, *, warn: bool) -> InboxItem:
    return InboxItem(
        kind=kind, title=title, subtitle="", since_text=None, action_label="", action_href="",
        warn=warn, apartment_id=APARTMENT_A,
    )


@pytest.mark.parametrize(("task", "label", "tone"), [
    (_task("storage_wear", _LOW, warn=True), "Datenträger prüfen", "warn"),
    (_task("storage_wear", _FULL, warn=False), _FULL, "error"),
    (_task("battery", "Batterie fast leer", warn=True), "Batterie fast leer", "warn"),
    (_task("weak_signal", "Schwacher Funkempfang", warn=True), "Schwacher Funkempfang", "warn"),
])
def test_an_open_task_colours_a_fine_row_like_the_task_list(
    storage: Storage, task: InboxItem, label: str, tone: str
) -> None:
    tile = _tile_with(storage, status="ok", storage_tone="")

    (row,) = build_apartments_list_view(
        [tile], [task], query="", property_filter="", state_filter=""
    ).rows

    assert (row.status_label, row.tone) == (label, tone)


@pytest.mark.parametrize(("status", "warn", "label", "tone"), [
    # Something at least as bad keeps its own words.
    ("fault", False, None, "error"),
    ("outdated", True, None, "warn"),
    # A red task outranks the amber "outdated".
    ("outdated", False, "Datenträger prüfen", "error"),
])
def test_the_row_shows_whatever_is_worse_status_or_task(
    storage: Storage, status: str, warn: bool, label: str | None, tone: str
) -> None:
    tile = _tile_with(storage, status=status, storage_tone="")
    task = _task("storage_wear", "Datenbereich", warn=warn)

    (row,) = build_apartments_list_view(
        [tile], [task], query="", property_filter="", state_filter=""
    ).rows

    assert (row.status_label, row.tone) == (label or tile.status_label, tone)


def test_the_in_ordnung_filter_leaves_out_a_row_with_an_open_task(storage: Storage) -> None:
    tile = _tile_with(storage, status="ok", storage_tone="")

    view = build_apartments_list_view(
        [tile], [_task("battery", "Batterie fast leer", warn=True)],
        query="", property_filter="", state_filter="ok",
    )

    assert view.rows == []


@pytest.mark.parametrize(("devices", "label"), [
    ({"weakest_battery_percent": 8, "worst_signal_quality": 80}, "Batterie fast leer"),
    ({"weakest_battery_percent": 90, "worst_signal_quality": 12}, "Schwacher Funkempfang"),
])
@pytest.mark.parametrize("url", ["/ui/apartments", "/ui/?ansicht=liste"])
def test_both_lists_show_the_task_list_colour(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int,
    devices: dict[str, object], label: str, url: str,
) -> None:
    """Real heartbeat, real task list, both rendered lists (card 1C9ECCA2)."""

    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    now = datetime.now(UTC)
    heartbeat = _make_heartbeat(
        APARTMENT_A, sent_at=now, protocol_version=PROTOCOL_VERSION,
        devices={"zigbee_bridge": "connected", "silent_devices": 0, **devices},
    )
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)
    (item,) = [i for i in build_overview(storage, now).inbox if i.title == label]
    assert item.warn

    _login(client, password, totp_secret)
    html = client.get(url).text

    cell = html.split('class="status-cell">')[1].split("</td>")[0]
    assert 'class="badge warn"' in cell
    assert label in cell


@pytest.mark.parametrize(("status", "tone", "label"), [
    ("alarm", "", "In Ordnung (veraltet)"),
    ("alarm", "gray", "In Ordnung"),
    ("ok", "", "In Ordnung"),
])
def test_the_storage_light_of_a_silent_station_is_marked_stale(
    storage: Storage, status: str, tone: str, label: str
) -> None:
    # Round 3, B5: the panel says "veraltet" while the station is silent, the list did not.
    tile = _tile_with(storage, status=status, storage_tone=tone)
    tile = replace(tile, storage_label="In Ordnung")

    (row,) = build_apartments_list_view(
        [tile], [], query="", property_filter="", state_filter=""
    ).rows

    assert row.storage_label == label


def test_state_filter_finds_every_storage_finding_whatever_the_status(storage: Storage) -> None:
    fine = _tile_with(storage, status="ok", storage_tone="")
    tiles = [
        replace(fine, apartment_id="a-red", storage_tone="error"),
        replace(fine, apartment_id="b-fault-yellow", status="fault", storage_tone="warn"),
        replace(fine, apartment_id="c-fine"),
        replace(fine, apartment_id="d-gray", storage_tone="gray"),
    ]

    view = build_apartments_list_view(
        tiles, [], query="", property_filter="", state_filter="storage"
    )

    # The fault sign is red, so it comes first; "a-red" has no task here (card 802FC529).
    assert [row.apartment_id for row in view.rows] == ["b-fault-yellow", "a-red"]
    assert ("storage", "Datenträger prüfen") in [
        (option.value, option.label) for option in view.state_options
    ]


def test_unknown_filter_value_yields_an_empty_result_not_an_error(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(
        tiles, [], query="", property_filter="does-not-exist", state_filter=""
    )

    assert view.rows == []


def test_property_options_list_every_property_once(storage: Storage) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))
    tiles = build_house_overview(storage, BASE_TIME)

    view = build_apartments_list_view(tiles, [], query="", property_filter="", state_filter="")

    labels = {option.label for option in view.property_options}
    assert "Musterstraße" in labels
    assert "Beispielweg" in labels
    assert "Alle Liegenschaften" in labels


def test_empty_fleet_has_no_rows_and_no_property_options_beyond_the_default(
    storage: Storage,
) -> None:
    view = build_apartments_list_view([], [], query="", property_filter="", state_filter="")

    assert view.rows == []
    assert view.total_count == 0
    assert [option.label for option in view.property_options] == ["Alle Liegenschaften"]


# -- HTTP -----------------------------------------------------------------------


@pytest.fixture
def password() -> str:
    return secrets.token_urlsafe(16)


@pytest.fixture
def totp_secret() -> str:
    return generate_totp_secret()


@pytest.fixture
def user_id(storage: Storage, password: str, totp_secret: str) -> int:
    record = storage.create_ui_user(
        username=USERNAME,
        password_hash=hash_password(password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    return record.id


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _extract_hidden_field(html: str, name: str) -> str:
    import re

    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"field {name!r} not found in response body"
    return match.group(1)


def _login(client: TestClient, password: str, totp_secret: str) -> None:
    login_page = client.get("/ui/login")
    pre_csrf = _extract_hidden_field(login_page.text, "pre_csrf")
    now = datetime.now(UTC)
    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "totp_code": pyotp.TOTP(totp_secret).at(now),
            "pre_csrf": pre_csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_unauthenticated_apartments_list_redirects_to_login(client: TestClient) -> None:
    response = client.get("/ui/apartments", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login"


def test_apartments_list_renders_every_stored_apartment(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get("/ui/apartments")

    assert response.status_code == 200
    assert APARTMENT_A in response.text
    assert APARTMENT_B in response.text


def test_apartments_list_query_param_filters_via_get(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    """Works without JavaScript: a plain `?q=` query parameter narrows the
    result, round-trippable by a plain `<form method="get">`."""

    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    set_apartment_token(storage, APARTMENT_B, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get("/ui/apartments", params={"q": "a03"})

    assert response.status_code == 200
    assert APARTMENT_A in response.text
    assert APARTMENT_B not in response.text


def test_apartments_list_no_match_shows_an_inviting_empty_state(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _two_properties(storage)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get("/ui/apartments", params={"q": "does-not-exist"})

    assert response.status_code == 200
    assert "Keine Wohnung entspricht dieser Suche." in response.text
    assert 'href="/ui/apartments"' in response.text


def test_apartments_list_escapes_an_apartment_id_with_html_special_characters(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    dangerous_id = "<script>alert(1)</script>"
    set_apartment_token(storage, dangerous_id, secrets.token_urlsafe(32))

    _login(client, password, totp_secret)
    response = client.get("/ui/apartments")

    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


def test_apartments_list_carries_the_security_headers(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int
) -> None:
    _login(client, password, totp_secret)
    response = client.get("/ui/apartments")

    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == "default-src 'self'; script-src 'self'"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"


# -- list and apartment page share one sign (card 995FADF5) ------------------------

_EMMC = {"medium": "emmc"}


def _badge_after(html: str, anchor: str) -> tuple[str, str]:
    """Tone and text of the first badge after `anchor`, nested icon span included."""

    start = html.index('<span class="badge', html.index(anchor))
    tone_end = html.index('">', start)
    tone = html[start + len('<span class="badge') : tone_end].strip()
    depth, pos = 1, tone_end + 2
    while depth:
        opening, closing = html.find("<span", pos), html.index("</span>", pos)
        if 0 <= opening < closing:
            depth, pos = depth + 1, opening + 5
        else:
            depth, pos = depth - 1, closing + 7
    text = re.sub(r"<[^>]+>", "", html[tone_end + 2 : pos - 7])
    return tone, " ".join(text.split())


@pytest.mark.parametrize(
    ("update", "title", "tone"),
    [
        ({"storage": {**_EMMC, "life_time_a": 10, "life_time_b": 1, "pre_eol": 1}},
         "Datenträger prüfen", "error"),
        ({"storage": {**_EMMC, "life_time_a": 8, "life_time_b": 1, "pre_eol": 1}},
         "Datenträger prüfen", "warn"),
        ({"storage": {**_EMMC, "life_time_a": 1, "life_time_b": 1, "pre_eol": 1, "fs_errors": 3}},
         "Datenträger prüfen", "warn"),
        ({"devices": {"zigbee_bridge": "connected", "silent_devices": 0,
                      "weakest_battery_percent": 90, "worst_signal_quality": 12}},
         "Schwacher Funkempfang", "warn"),
    ],
    ids=["storage-wear-red", "storage-wear-amber", "file-system-errors", "weak-signal"],
)
def test_the_apartment_page_shows_the_same_sign_as_the_list(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int,
    update: dict[str, object], title: str, tone: str,
) -> None:
    """Before: the list showed the open task, the page said "In Ordnung"."""

    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    now = datetime.now(UTC)
    heartbeat = _make_heartbeat(APARTMENT_A, sent_at=now, protocol_version=PROTOCOL_VERSION)
    heartbeat = Heartbeat.model_validate({**heartbeat.model_dump(mode="json"), **update})
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)
    (task,) = build_overview(storage, now).inbox  # the heartbeat opens exactly one task
    _login(client, password, totp_secret)

    in_list = _badge_after(client.get("/ui/apartments").text, 'class="status-cell">')
    page = client.get(f"/ui/apartments/{APARTMENT_A}?ansicht=ueberblick").text
    on_page = _badge_after(page, 'class="detail-top"')

    assert in_list == (tone, f"{'!' if tone == 'error' else '◔'} {title}")
    assert on_page == in_list
    # The tab "Überblick" names the open task (as the task list does), not only the sign.
    assert f"<b>{task.title}</b>" in page.split('class="tabs"')[1]
    if task.kind == "weak_signal":  # acceptance B2: the box says what to do
        assert "Gerät mit Netzstecker" in page.split('class="tabs"')[1]


@pytest.mark.parametrize(
    ("devices", "outdated", "other_title", "task_title"),
    [
        # An equally bad second state must not hide the file system task.
        ({}, True, "Veraltete Version", "Veraltete Protokollversion"),
        ({"weakest_battery_percent": 90, "worst_signal_quality": 12}, False,
         "Schwacher Funkempfang", "Schwacher Funkempfang"),
        ({"weakest_battery_percent": 8}, False, "Batterie fast leer", "Batterie fast leer"),
    ],
    ids=["outdated", "weak-signal", "battery"],
)
def test_the_overview_names_every_open_task_of_the_apartment(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int,
    monkeypatch: pytest.MonkeyPatch, devices: dict[str, object], outdated: bool,
    other_title: str, task_title: str,
) -> None:
    """Card 995FADF5, acceptance B1: two open tasks, both are named on the page."""

    import fleet.storage as storage_module

    monkeypatch.setattr(storage_module, "PROTOCOL_VERSION", 2)
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    now = datetime.now(UTC)
    heartbeat = _make_heartbeat(
        APARTMENT_A, sent_at=now, protocol_version=1 if outdated else 2,
        devices={"zigbee_bridge": "connected", "silent_devices": 0, **devices},
    )
    heartbeat = heartbeat.model_copy(
        update={"storage": StorageReport(
            medium=StorageMedium.EMMC, life_time_a=1, life_time_b=1, pre_eol=1, fs_errors=3
        )}
    )
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)
    titles = {item.title for item in build_overview(storage, now).inbox}
    assert {"Dateisystemfehler gemeldet", task_title} <= titles
    _login(client, password, totp_secret)

    page = client.get(f"/ui/apartments/{APARTMENT_A}?ansicht=ueberblick").text
    overview = page.split('class="tabs"')[1].split('id="history-heading"')[0]

    assert "Dateisystemfehler gemeldet" in overview
    assert other_title in overview


def test_an_open_alarm_and_its_task_are_named_once(
    client: TestClient, storage: Storage, password: str, totp_secret: str, user_id: int,
) -> None:
    set_apartment_token(storage, APARTMENT_A, secrets.token_urlsafe(32))
    now = datetime.now(UTC)
    heartbeat = _make_heartbeat(
        APARTMENT_A, sent_at=now, protocol_version=PROTOCOL_VERSION,
        devices={"zigbee_bridge": "connected", "silent_devices": 0, "weakest_battery_percent": 8},
    )
    storage.save_heartbeat(APARTMENT_A, heartbeat, now)
    storage.raise_alarm(APARTMENT_A, "battery_low", "medium", now)
    _login(client, password, totp_secret)

    page = client.get(f"/ui/apartments/{APARTMENT_A}?ansicht=ueberblick").text

    boxes = page.split('class="tabs"')[1].split('id="history-heading"')[0]
    assert boxes.count("<b>Batterie fast leer</b>") == 1
