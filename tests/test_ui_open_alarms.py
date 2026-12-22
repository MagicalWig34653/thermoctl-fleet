"""An apartment with an open alarm never reads "In Ordnung": its page, the
apartments list and the task list name the alarm with one title and say what to
do, and all three are quiet again after the all-clear (card B6895EC3)."""

# ruff: noqa: F811 -- pytest fixtures imported from test_ui_faults
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import ALARM_TEXTS, AlarmKind, check_absence_alarms
from fleet.storage import Storage
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import ensure_assigned
from tests.test_system_alarms import _body, _save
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

_PILL = re.compile(r'<span class="badge( \w+)?">[!◔✓–] ([^<]+)</span>')


def _state(
    at: datetime, *, battery: int = 80, **system: object
) -> dict[str, object]:
    body = _body(at, apartment=APARTMENT, **system)  # type: ignore[arg-type]
    body["devices"]["weakest_battery_percent"] = battery  # type: ignore[index]
    return body


def _report(storage: Storage, at: datetime, **state: object) -> None:
    body = _state(at, **state)  # type: ignore[arg-type]
    storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), at)
    check_absence_alarms(storage, at + timedelta(seconds=1), [])


def _other_apartment(storage: Storage) -> None:
    """Reports the newest versions, so the version rule has something to compare with."""

    storage.create_apartment(
        "other",
        property_id=None,
        label="Andere",
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )
    ensure_assigned(storage, "other")
    _save(storage, datetime.now(UTC), apartment="other", agent="0.3.0", thermoctl="0.9.5")


_CURRENT = {"agent": "0.3.0", "thermoctl": "0.9.5"}

_CASES = {
    "battery": (AlarmKind.BATTERY_LOW, {"battery": 12}, "warn"),
    "clock": (AlarmKind.CLOCK_DRIFT, {"drift": 120.0}, "error"),
    "disk": (AlarmKind.DISK_FULL, {"disk": 5}, "error"),
    "data-partition": (AlarmKind.DISK_FULL, {"data": 8}, "error"),
    "signal": (AlarmKind.SIGNAL_WEAK, {"signal": 18}, "warn"),
    "version": (AlarmKind.VERSION_GAP, {"thermoctl": "0.6.0"}, "warn"),
}


@pytest.mark.parametrize("case", list(_CASES))
def test_one_open_alarm_shows_on_page_list_and_tasks(
    client: TestClient,
    storage: Storage,
    user_id: int,
    password: str,
    totp_secret: str,
    case: str,
) -> None:
    kind, bad, tone = _CASES[case]
    text = ALARM_TEXTS[kind]
    _make_apartment(storage)
    _other_apartment(storage)
    now = datetime.now(UTC)
    for hours in (73, 50, 26):
        at = now - timedelta(hours=hours)
        body = _state(at, **{**_CURRENT, **bad})
        storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), at)
    _report(storage, now - timedelta(seconds=30), **{**_CURRENT, **bad})
    _login(client, password, totp_secret)

    page = client.get(f"/ui/apartments/{APARTMENT}").text
    assert _PILL.search(page).groups() == (f" {tone}", text.title)  # type: ignore[union-attr]
    notice = page.split('class="notice', 1)[1].split("</div>\n</div>", 1)[0]
    assert text.next_step in notice
    alarm_box = page.split('id="alarms-heading"', 1)[1].split("</section>", 1)[0]
    assert text.title in alarm_box and text.next_step in alarm_box

    listing = client.get("/ui/apartments").text
    row = next(r for r in listing.split("<tr") if f"/ui/apartments/{APARTMENT}" in r)
    assert text.title in row and "In Ordnung</span>" not in row.split('class="storage-cell"')[0]

    tasks = client.get("/ui/tasks").text
    cards = tasks.split('class="task-list"', 1)[1].split("</section>", 1)[0]
    assert cards.count(text.title) == 1
    for other in ("Batterie schwach", "Datenbereich fast voll", "Datenbereich wird knapp"):
        assert other not in page and other not in listing and other not in tasks

    _report(storage, datetime.now(UTC), **_CURRENT)

    page = client.get(f"/ui/apartments/{APARTMENT}").text
    assert _PILL.search(page).groups() == (None, "In Ordnung")  # type: ignore[union-attr]
    assert text.next_step not in page
    tasks = client.get("/ui/tasks").text
    assert text.title not in tasks.split('class="task-list"', 1)[1].split("</section>", 1)[0]
    listing = client.get("/ui/apartments").text
    row = next(r for r in listing.split("<tr") if f"/ui/apartments/{APARTMENT}" in r)
    assert text.title not in row


def test_stalled_alarm_and_unknown_kind_stay_visible(
    client: TestClient, storage: Storage, user_id: int, password: str, totp_secret: str
) -> None:
    """A control alarm can stay open while the heartbeat cannot tell (after a
    reboot), and a newer release may have written a kind this one does not know."""

    _make_apartment(storage)
    now = datetime.now(UTC)
    _report(storage, now)
    stalled = storage.raise_alarm(APARTMENT, AlarmKind.CONTROL_STALLED.value, "high", now)
    _login(client, password, totp_secret)
    tasks = client.get("/ui/tasks").text
    assert ALARM_TEXTS[AlarmKind.CONTROL_STALLED].title in tasks

    storage.clear_alarm(stalled.id, now)  # type: ignore[union-attr]
    storage.raise_alarm(APARTMENT, "future_kind", "high", now)
    for url in (f"/ui/apartments/{APARTMENT}", "/ui/apartments", "/ui/tasks", "/ui/"):
        page = client.get(url)
        assert page.status_code == 200, url
        assert "future_kind" not in page.text, url
        assert "Alarm offen" in page.text, url


def test_outdated_filter_keeps_an_apartment_with_a_version_alarm(
    client: TestClient, storage: Storage, user_id: int, password: str, totp_secret: str
) -> None:
    _make_apartment(storage)
    now = datetime.now(UTC)
    body = _state(now, **_CURRENT)
    body["protocol_version"] = PROTOCOL_VERSION - 1
    storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), now)
    storage.raise_alarm(APARTMENT, AlarmKind.VERSION_GAP.value, "low", now)
    _login(client, password, totp_secret)
    listing = client.get("/ui/apartments?state=outdated").text
    assert f"/ui/apartments/{APARTMENT}" in listing
