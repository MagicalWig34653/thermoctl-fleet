"""Card 2A6670BB: alarm and all-clear mails link to the apartment when
`FLEET_PUBLIC_URL` is set, and the link leads there even through the login."""

# ruff: noqa: F401, F811 -- imported pytest fixtures
from __future__ import annotations

import email
import email.policy
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import (
    ALARM_TEXTS,
    AlarmKind,
    WebhookNotifier,
    check_absence_alarms,
)
from fleet.server_settings import notification_channels
from fleet.storage import Storage
from tests.conftest import ensure_admin_role, login_with_role
from tests.fake_smtp import FakeSmtp
from tests.test_alarm_delivery import (
    APARTMENT,
    _silent_apartment,
    _smtp_env,
    client,
    database,
)
from tests.test_ui_overview import _make_heartbeat

LINK = f"Zur Wohnung: https://fleet.example.test/ui/apartments/{APARTMENT}"


@pytest.fixture(autouse=True)
def no_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLEET_PUBLIC_URL", raising=False)


def _raise_and_clear(database: Storage, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One real outage through the alarm check and SMTP; returns both mail texts."""

    now = _silent_apartment(database, timedelta(hours=1))
    with FakeSmtp() as server:
        _smtp_env(monkeypatch, server.port)
        check_absence_alarms(database, now, notification_channels(database))
        back = now + timedelta(minutes=1)
        database.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=back), back)
        check_absence_alarms(database, back, notification_channels(database))
    assert len(server.messages) == 2
    return [
        email.message_from_bytes(raw.encode(), policy=email.policy.default)
        .get_content()
        .replace("\r\n", "\n")
        for raw in server.messages
    ]


@pytest.mark.parametrize(
    "address", ["https://fleet.example.test", "https://fleet.example.test/"]
)
def test_alarm_and_all_clear_link_to_the_apartment(
    database: Storage, monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    monkeypatch.setenv("FLEET_PUBLIC_URL", address)
    raised, cleared = _raise_and_clear(database, monkeypatch)
    assert LINK in raised.splitlines()
    assert LINK in cleared.splitlines()


def test_address_saved_in_the_settings_is_used_too(
    database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    database.change_fleet_settings(
        {"FLEET_PUBLIC_URL": "https://fleet.example.test"}, lambda *_: None
    )
    for body in _raise_and_clear(database, monkeypatch):
        assert LINK in body.splitlines()


def test_mails_without_an_address_stay_as_they_are(
    database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    raised, cleared = _raise_and_clear(database, monkeypatch)
    text = ALARM_TEXTS[AlarmKind.NOT_REPORTING]
    title = text.mail_title or text.title
    all_clear = text.mail_cleared_title or text.cleared_title
    place = "Wohnung: Haus 7 · Wohnung 3"
    assert re.sub(r"(Gemeldet|Beendet): .*", r"\1: T", raised).rstrip("\n").split("\n") == [
        f"{title}.", "", place, "Dringlichkeit: hoch", "Gemeldet: T", "", text.next_step,
    ]
    assert re.sub(r"(Gemeldet|Beendet): .*", r"\1: T", cleared).rstrip("\n").split("\n") == [
        f"{all_clear}.", "", place, "Gemeldet: T", "Beendet: T",
    ]


def test_webhook_payload_is_unchanged_by_the_address(
    database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, str | None]] = []
    monkeypatch.setattr(WebhookNotifier, "_post", lambda self, payload: sent.append(payload))
    monkeypatch.setenv("FLEET_ALERT_WEBHOOK_URLS", "https://hook.example.test/x")
    monkeypatch.setenv("FLEET_PUBLIC_URL", "https://fleet.example.test")
    _raise_and_clear(database, monkeypatch)
    assert len(sent) == 2
    for payload in sent:
        assert set(payload) == {
            "apartment", "alarm_kind", "urgency", "event", "raised_at", "cleared_at",
        }
        assert "example.test" not in str(payload)


# -- the link through the login --------------------------------------------------


def _login_again(client: TestClient, database: Storage) -> str:
    """Logs in through the real form; returns where the login leads."""

    locations: list[str] = []
    post = client.post

    def record(*args: object, **kwargs: object) -> object:
        response = post(*args, **kwargs)  # type: ignore[arg-type]
        locations.append(response.headers.get("location", ""))
        return response

    client.post = record  # type: ignore[method-assign]
    try:
        login_with_role(client, database, ensure_admin_role(database))
    finally:
        client.post = post  # type: ignore[method-assign]
    return locations[-1]


def test_link_opened_without_a_session_ends_at_the_apartment(
    client: TestClient, database: Storage
) -> None:
    _silent_apartment(database, timedelta(minutes=1))
    target = f"/ui/apartments/{APARTMENT}"
    response = client.get(target, follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, "/ui/login")
    assert _login_again(client, database) == target
    # Used once: nothing is left that would redirect a later login.
    assert "fleet_ui_return_to" not in client.cookies


@pytest.mark.parametrize(
    "value",
    [None, "https://evil.example.test/", "//evil.example.test", "/ui/settings"],
)
def test_login_otherwise_leads_to_the_overview(
    client: TestClient, database: Storage, value: str | None
) -> None:
    if value is None:
        client.get("/ui/settings", follow_redirects=False)
    else:
        client.cookies.set("fleet_ui_return_to", value, domain="testserver.local", path="/ui/login")
    assert _login_again(client, database) == "/ui/"
