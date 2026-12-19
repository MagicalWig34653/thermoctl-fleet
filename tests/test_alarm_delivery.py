"""Card B1C6A570: send a test message from the settings, and show alarms whose
message could not be delivered."""

from __future__ import annotations

import re
import smtplib
import ssl
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.alarms import SmtpNotifier, WebhookNotifier, check_absence_alarms
from fleet.permissions import Permission
from fleet.server_settings import notification_channels
from fleet.storage import Storage, create_storage, get_storage, upgrade
from tests.conftest import ensure_admin_role, ensure_assigned, login_with_role
from tests.fake_smtp import FakeSmtp
from tests.test_ui_account_settings import csrf
from tests.test_ui_overview import _make_heartbeat

APARTMENT = "house7-a03"


@pytest.fixture
def database(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/delivery.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(database: Storage, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from fleet.app import app

    for name in ("FLEET_ALERT_SMTP_HOST", "FLEET_ALERT_WEBHOOK_URLS"):
        monkeypatch.delenv(name, raising=False)
    app.dependency_overrides[get_storage] = lambda: database
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)
        database.engine.dispose()


def _smtp_env(monkeypatch: pytest.MonkeyPatch, port: int, to: str = "owner@example.test") -> None:
    values = {
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "FROM": "fleet@example.test",
        "TO": to,
        "TLS_MODE": "plaintext",
        "ALLOW_PLAINTEXT": "true",
    }
    for name, value in values.items():
        monkeypatch.setenv(f"FLEET_ALERT_SMTP_{name}", value)


def _send_test(client: TestClient) -> str:
    page = client.get("/ui/settings")
    response = client.post(
        "/ui/settings/test-notification", data={"csrf_token": csrf(page.text)}
    )
    assert response.status_code == 200
    return response.text


def _login_admin(client: TestClient, database: Storage) -> None:
    login_with_role(client, database, ensure_admin_role(database))


# -- test message ---------------------------------------------------------------


def test_settings_offer_exactly_one_test_message_button(
    client: TestClient, database: Storage
) -> None:
    _login_admin(client, database)
    assert client.get("/ui/settings").text.count("Testnachricht senden</button>") == 1


def test_test_message_is_delivered_and_reported(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    with FakeSmtp() as server:
        _smtp_env(monkeypatch, server.port)
        html = _send_test(client)
    assert "E-Mail: Testnachricht an den Mailserver übergeben." in html
    assert len(server.messages) == 1
    assert "Testnachricht" in server.messages[0]


def test_test_message_names_an_unreachable_server(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    with FakeSmtp() as server:
        port = server.port
    _smtp_env(monkeypatch, port)
    html = _send_test(client)
    assert "E-Mail: Nicht zugestellt. Der Mailserver ist nicht erreichbar." in html
    assert "ConnectionRefused" not in html and "Errno" not in html


def test_test_message_reports_a_refused_recipient(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    with FakeSmtp(refuse="typo@") as server:
        _smtp_env(monkeypatch, server.port, "owner@example.test,typo@example.test")
        html = _send_test(client)
    assert "Nicht zugestellt. Der Mailserver hat eine Empfängeradresse abgelehnt." in html


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (smtplib.SMTPAuthenticationError(535, b"no"), "Benutzername oder Passwort abgelehnt"),
        (smtplib.SMTPSenderRefused(553, b"no", "a@b"), "Absenderadresse abgelehnt"),
        (smtplib.SMTPNotSupportedError("STARTTLS"), "verschlüsselte Verbindung"),
        (ssl.SSLError("bad"), "verschlüsselte Verbindung"),
        (smtplib.SMTPServerDisconnected("closed"), "nicht erreichbar"),
        (TimeoutError(), "nicht erreichbar"),
        (smtplib.SMTPDataError(554, b"no"), "Der Mailserver hat die Nachricht abgelehnt"),
        (RuntimeError("secret internals"), "Details stehen im Serverprotokoll"),
    ],
)
def test_test_message_explains_each_failure(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    text: str,
) -> None:
    def fail(self: SmtpNotifier, subject: str, payload: object) -> None:
        raise error

    _login_admin(client, database)
    _smtp_env(monkeypatch, 25)
    monkeypatch.setattr(SmtpNotifier, "notify_raw", fail)
    html = _send_test(client)
    assert text in html
    assert "secret internals" not in html


def test_test_message_covers_the_webhook(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    monkeypatch.setenv("FLEET_ALERT_WEBHOOK_URLS", "http://127.0.0.1:1/hook")
    assert "Webhook: Nicht zugestellt." in _send_test(client)
    monkeypatch.setattr(WebhookNotifier, "notify_raw", lambda *args: None)
    assert "Webhook: Testnachricht übergeben." in _send_test(client)


def test_test_message_without_a_channel_says_what_to_do(
    client: TestClient, database: Storage
) -> None:
    _login_admin(client, database)
    assert "Noch kein Mailserver eingerichtet." in _send_test(client)


def test_test_message_with_a_broken_configuration(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    monkeypatch.setenv("FLEET_ALERT_SMTP_HOST", "mail.example.test")
    for name in ("FROM", "TO"):
        monkeypatch.delenv(f"FLEET_ALERT_SMTP_{name}", raising=False)
    assert "Prüfen Sie die Benachrichtigungen." in _send_test(client)


def test_test_message_needs_permission_and_csrf(
    client: TestClient, database: Storage
) -> None:
    reader = database.create_ui_role("Lesen", {Permission.VIEW})
    login_with_role(client, database, reader.id)
    token = csrf(client.get("/ui/").text)
    url = "/ui/settings/test-notification"
    assert client.post(url, data={"csrf_token": token}).status_code == 403
    assert client.post(url).status_code == 403


# -- undelivered alarms ------------------------------------------------------------


def _silent_apartment(database: Storage, age: timedelta) -> datetime:
    database.create_apartment(
        APARTMENT,
        property_id=database.create_property(name="Haus 7", address="Weg 7").id,
        label="Wohnung 3",
        floor="1",
        orientation="links",
        state="occupied",
        heating_circuits=2,
        pilot_mode=False,
    )
    seen = datetime.now(UTC) - age
    ensure_assigned(database, APARTMENT)
    database.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=seen), seen)
    return datetime.now(UTC)


def test_undelivered_alarm_shows_at_the_alarm_and_in_the_overview(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    now = _silent_apartment(database, timedelta(hours=1))
    with FakeSmtp() as server:
        port = server.port
    _smtp_env(monkeypatch, port)
    check_absence_alarms(database, now, notification_channels(database))

    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text
    assert "Nicht zugestellt" in page
    overview = client.get("/ui/").text
    assert "1 Alarm-Nachricht wurde nicht zugestellt." in overview
    assert f'href="/ui/apartments/{APARTMENT}?ansicht=ueberblick#alarms-heading"' in overview

    with FakeSmtp() as server:
        _smtp_env(monkeypatch, server.port)
        check_absence_alarms(database, now, notification_channels(database))
    assert "nicht zugestellt" not in client.get("/ui/").text
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text
    assert "Nicht zugestellt" not in page


def test_cleared_alarms_stay_visible_for_a_week(
    client: TestClient, database: Storage
) -> None:
    _login_admin(client, database)
    now = _silent_apartment(database, timedelta(minutes=1))
    for days, kind in ((1, "not_reporting"), (8, "thermoctl_unreachable")):
        raised = now - timedelta(days=days, hours=1)
        alarm = database.raise_alarm(APARTMENT, kind, "high", raised)
        assert alarm is not None
        database.clear_alarm(alarm.id, now - timedelta(days=days))
    overview = client.get("/ui/").text
    assert "1 Alarm-Nachricht wurde nicht zugestellt." in overview


def test_failed_all_clear_is_named_as_such(client: TestClient, database: Storage) -> None:
    _login_admin(client, database)
    now = _silent_apartment(database, timedelta(minutes=1))
    alarm = database.raise_alarm(APARTMENT, "not_reporting", "high", now - timedelta(hours=2))
    assert alarm is not None
    database.mark_alarm_raise_notified(alarm.id)
    database.clear_alarm(alarm.id, now - timedelta(hours=1))
    page = client.get(f"/ui/apartments/{APARTMENT}?ansicht=ueberblick").text
    assert "Entwarnung nicht zugestellt" in page
    assert "Entwarnung: Meldet sich nicht" in client.get("/ui/").text


# -- testing freshly typed values (acceptance finding) --------------------------------


def _form(client: TestClient, **values: str) -> dict[str, str]:
    html = client.get("/ui/settings").text
    revision = re.search(r'name="revision" value="([a-f0-9]{64})"', html)
    assert revision is not None
    return {"csrf_token": csrf(html), "revision": revision[1], **values}


def test_test_button_belongs_to_the_settings_form(
    client: TestClient, database: Storage
) -> None:
    _login_admin(client, database)
    html = client.get("/ui/settings").text
    form = re.search(r'<form class="settings-form".*?</form>', html, re.DOTALL)
    assert form is not None
    assert 'formaction="/ui/settings/test-notification#test-notification"' in form[0]
    # Enter in a field must keep meaning "save", not "send a mail".
    first_button = re.search(r"<button[^>]*>", form[0])
    assert first_button is not None and "formaction" not in first_button[0]


def test_unsaved_values_are_saved_and_then_tested(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    monkeypatch.setenv("FLEET_ALERT_SMTP_TLS_MODE", "plaintext")
    monkeypatch.setenv("FLEET_ALERT_SMTP_ALLOW_PLAINTEXT", "true")
    with FakeSmtp() as server:
        data = _form(
            client,
            FLEET_ALERT_SMTP_HOST="127.0.0.1",
            FLEET_ALERT_SMTP_PORT=str(server.port),
            FLEET_ALERT_SMTP_FROM="fleet@example.test",
            FLEET_ALERT_SMTP_TO="owner@example.test",
        )
        html = client.post("/ui/settings/test-notification", data=data).text
    assert "Einstellungen gespeichert." in html
    assert "Testnachricht an den Mailserver übergeben" in html
    assert 'value="127.0.0.1"' in html
    assert len(server.messages) == 1


def test_invalid_input_is_neither_saved_nor_tested(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _login_admin(client, database)
    sent: list[str] = []
    monkeypatch.setattr(SmtpNotifier, "notify_raw", lambda *args: sent.append("x"))
    data = _form(client, FLEET_ALERT_SMTP_HOST="mail.example.test")
    response = client.post("/ui/settings/test-notification", data=data)
    assert response.status_code == 400
    assert "Nicht gespeichert und nicht getestet." in response.text
    assert 'value="mail.example.test"' in response.text
    assert sent == []


def test_nothing_changed_is_not_reported_as_saved(
    client: TestClient, database: Storage
) -> None:
    _login_admin(client, database)
    # A browser also submits the prefilled defaults, as displayed.
    page = client.get("/ui/settings").text
    field = r'id="(FLEET_[A-Z_]+)" name="[^"]+"\s+type="[^"]+"\s+value="([^"]*)"'
    defaults = dict(re.findall(field, page))
    assert "Europe/Berlin" in defaults.values()
    derived = ("PASSKEY", "WEBAUTHN")
    data = _form(client, **{k: v for k, v in defaults.items() if not any(d in k for d in derived)})
    html = client.post("/ui/settings/test-notification", data=data).text
    assert "Noch kein Mailserver eingerichtet." in html
    assert "Einstellungen gespeichert." not in html
