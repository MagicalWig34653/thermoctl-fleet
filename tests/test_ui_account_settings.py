"""Authenticated Fleet pages against the migrated database and real routes."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.permissions import Permission
from fleet.storage import Storage, create_storage, get_storage, upgrade
from tests.conftest import ensure_admin_role, login_with_role


@pytest.fixture
def database(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/account.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(database: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: database
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)
        database.engine.dispose()


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None
    return match.group(1)


def settings_revision(html: str) -> str:
    match = re.search(r'name="revision" value="([a-f0-9]{64})"', html)
    assert match is not None
    return match.group(1)


def test_avatar_reaches_account_and_admin_pages(client: TestClient, database: Storage) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    overview = client.get("/ui/").text
    menu = re.search(r'<details class="avatar-menu".*?</details>', overview, re.DOTALL)
    assert menu is not None
    for target, label in [
        ("/ui/account", "Mein Konto"),
        ("/ui/users", "Benutzer und Rollen"),
        ("/ui/settings", "Einstellungen"),
        ("/ui/logout", "Abmelden"),
    ]:
        assert target in menu[0] and label in menu[0]
    assert "Benutzer und Rollen" in client.get("/ui/users").text


def test_settings_are_permission_protected(client: TestClient, database: Storage) -> None:
    reader = database.create_ui_role("Lesen", {Permission.VIEW, Permission.USERS_MANAGE})
    login_with_role(client, database, reader.id)
    overview = client.get("/ui/")
    assert 'href="/ui/account"' in overview.text
    assert 'href="/ui/settings"' not in overview.text
    assert client.get("/ui/settings").status_code == 403
    assert client.post("/ui/settings", data={"csrf_token": csrf(overview.text)}).status_code == 403


def test_settings_save_live_and_never_echo_secrets(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import secrets

    monkeypatch.setenv("FLEET_TOTP_KEY", base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
    monkeypatch.setenv("FLEET_UI_TRUSTED_PROXIES", "192.0.2.1")
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert page.status_code == 200 and "Durch .env vorgegeben" in page.text

    secret = secrets.token_urlsafe(24)
    result = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_PUBLIC_URL": "https://fleet.example.invalid:8443",
            "FLEET_ALERT_SMTP_PASSWORD": secret,
            "FLEET_EXTERNAL_STALE_AFTER_S": "720",
        },
    )
    assert result.status_code == 200
    assert "Einstellungen gespeichert" in result.text
    assert "fleet.example.invalid:8443" in result.text
    assert secret not in result.text

    from fleet.server_settings import read_settings

    assert (
        database.fleet_settings({"FLEET_ALERT_SMTP_PASSWORD"})["FLEET_ALERT_SMTP_PASSWORD"]
        != secret
    )
    assert (
        read_settings(database, "FLEET_ALERT_SMTP_PASSWORD")["FLEET_ALERT_SMTP_PASSWORD"] == secret
    )
    stale = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_PUBLIC_URL": "https://outdated.example.invalid",
        },
    )
    assert stale.status_code == 409
    assert "fleet.example.invalid:8443" in stale.text

    locked_result = client.post(
        "/ui/settings",
        data={"csrf_token": csrf(page.text), "FLEET_UI_TRUSTED_PROXIES": "192.0.2.9"},
    )
    assert locked_result.status_code == 400
    assert "192.0.2.9" not in locked_result.text


def test_account_profile_and_devices(client: TestClient, database: Storage) -> None:
    reader = database.create_ui_role("Lesen", {Permission.VIEW})
    login_with_role(client, database, reader.id)
    page = client.get("/ui/account")
    assert page.status_code == 200
    assert "Angemeldete Geräte" in page.text
    assert "Dieses Gerät" in page.text
    assert "Überall außer hier abmelden" not in page.text

    result = client.post(
        "/ui/account/profile",
        data={
            "csrf_token": csrf(page.text),
            "display_name": "Mara Beispiel",
            "email": "mara@example.invalid",
        },
    )
    assert result.status_code == 200
    assert "Mara Beispiel" in result.text and "mara@example.invalid" in result.text


def login_with_credentials(client: TestClient, database: Storage) -> tuple[str, str, int]:
    import secrets
    from datetime import UTC, datetime, timedelta

    import pyotp

    from fleet.ui_auth import hash_password
    from tests.conftest import create_ui_user_with_totp

    password = secrets.token_urlsafe(24)
    secret = pyotp.random_base32()
    now = datetime.now(UTC)
    user = create_ui_user_with_totp(database, "mara", hash_password(password), secret, now)
    login = client.get("/ui/login")
    pre_csrf = re.search(r'name="pre_csrf" value="([^"]+)"', login.text)
    assert pre_csrf is not None
    response = client.post(
        "/ui/login",
        data={
            "username": "mara",
            "password": password,
            "pre_csrf": pre_csrf[1],
            # Computed right before the request: a `now` from before the password
            # hashing can be two 30s steps old by the time it is checked.
            "totp_code": pyotp.TOTP(secret).at(datetime.now(UTC) - timedelta(seconds=30)),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    return password, secret, user.id


def test_password_requires_both_factors_and_ends_every_session(
    client: TestClient,
    database: Storage,
) -> None:
    import secrets
    from datetime import UTC, datetime

    import pyotp

    from fleet.storage import hash_token
    from fleet.ui_auth import create_session

    password, secret, user_id = login_with_credentials(client, database)
    other = create_session(database, user_id, datetime.now(UTC))
    page = client.get("/ui/account")
    assert page.status_code == 200
    new_password = secrets.token_urlsafe(24)
    data = {
        "csrf_token": csrf(page.text),
        "old_password": "wrong",
        "new_password": new_password,
        "new_password_again": new_password,
        "totp_code": pyotp.TOTP(secret).now(),
    }
    invalid = client.post("/ui/account/password", data=data)
    assert invalid.status_code == 400
    assert "Das bisherige Passwort stimmt nicht" in invalid.text
    data.update(old_password=password, totp_code="falsch")
    invalid = client.post("/ui/account/password", data=data)
    assert invalid.status_code == 400
    assert "Der Code stimmt nicht" in invalid.text
    data["totp_code"] = pyotp.TOTP(secret).now()
    changed = client.post("/ui/account/password", data=data, follow_redirects=False)
    assert changed.status_code == 303
    assert client.get("/ui/account", follow_redirects=False).headers["location"] == "/ui/login"
    assert database.get_ui_session_by_token_hash(hash_token(other.token)) is None


def test_totp_replacement_only_changes_the_secret_after_confirmation(
    client: TestClient,
    database: Storage,
) -> None:
    import pyotp

    from fleet.totp_crypto import decrypt_secret, decrypt_totp_secret
    from fleet.ui_auth import totp_key

    password, secret, user_id = login_with_credentials(client, database)
    page = client.get("/ui/account")
    assert page.status_code == 200
    token = csrf(page.text)
    assert client.post("/ui/account/totp/start", data={"csrf_token": token}).status_code == 403
    response = client.post(
        "/ui/account/reauth",
        data={
            "csrf_token": token,
            "password": password,
            "totp_code": pyotp.TOTP(secret).now(),
        },
    )
    assert response.status_code == 200
    assert "5 Minuten" in response.text
    pending = client.post("/ui/account/totp/start", data={"csrf_token": token})
    assert pending.status_code == 200 and "QR-Code" in pending.text
    from datetime import UTC, datetime

    from fleet.ui_auth import SESSION_COOKIE_NAME, session_idle_timeout_s

    sessions = database.list_active_ui_sessions(
        user_id, datetime.now(UTC), session_idle_timeout_s()
    )
    assert client.cookies.get(SESSION_COOKIE_NAME)
    session = sessions[0]
    assert session.pending_totp_secret is not None
    new_secret = decrypt_secret(
        session.pending_totp_secret,
        f"fleet-totp-enrolment:{session.token_hash}".encode(),
        totp_key(),
    )
    qr = client.get("/ui/account/totp/qr")
    assert qr.content.startswith(b"\x89PNG") and qr.headers["cache-control"] == "no-store"
    assert new_secret != secret and new_secret not in pending.text
    invalid = client.post(
        "/ui/account/totp/confirm",
        data={
            "csrf_token": token,
            "totp_code": "falsch",
        },
    )
    assert invalid.status_code == 400
    user = database.get_ui_user_by_id(user_id)
    assert user is not None
    assert decrypt_totp_secret(user.totp_secret, user_id, totp_key()) == secret
    success = client.post(
        "/ui/account/totp/confirm",
        data={
            "csrf_token": token,
            "totp_code": pyotp.TOTP(new_secret).now(),
        },
    )
    assert success.status_code == 200
    assert "Authenticator-App wurde neu eingerichtet" in success.text
    user = database.get_ui_user_by_id(user_id)
    assert user is not None
    assert decrypt_totp_secret(user.totp_secret, user_id, totp_key()) == new_secret


def test_device_revocation_is_scoped_and_excludes_expired_sessions(
    client: TestClient,
    database: Storage,
) -> None:
    from datetime import UTC, datetime, timedelta

    from fleet.storage import hash_token
    from fleet.ui_auth import create_session

    _, _, user_id = login_with_credentials(client, database)
    foreign = database.create_ui_user(
        "other",
        "unused",
        "",
        datetime.now(UTC),
        role_id=ensure_admin_role(database),
    )
    now = datetime.now(UTC)
    other_device = create_session(database, user_id, now, user_agent="Firefox Linux")
    expired = create_session(
        database, user_id, now - timedelta(days=100), user_agent="Chrome Windows"
    )
    foreign_device = create_session(database, foreign.id, now, user_agent="Safari iPhone")
    foreign_session = database.get_ui_session_by_token_hash(hash_token(foreign_device.token))
    assert foreign_session is not None
    page = client.get("/ui/account")
    assert "Firefox auf Linux" in page.text and "Dieses Gerät" in page.text
    assert "Überall außer hier abmelden" in page.text
    assert "Chrome auf Windows" not in page.text and "Safari auf iPhone" not in page.text
    assert (
        client.post(
            "/ui/account/devices/revoke",
            data={
                "session_id": foreign_session.id,
                "csrf_token": csrf(page.text),
            },
        ).status_code
        == 404
    )
    assert database.get_ui_session_by_token_hash(hash_token(foreign_device.token)) is not None
    result = client.post("/ui/account/devices/revoke", data={"csrf_token": csrf(page.text)})
    assert result.status_code == 200 and "Alle anderen Geräte wurden abgemeldet" in result.text
    assert database.get_ui_session_by_token_hash(hash_token(other_device.token)) is None
    assert database.get_ui_session_by_token_hash(hash_token(expired.token)) is None
    assert database.get_ui_session_by_token_hash(hash_token(foreign_device.token)) is not None


def test_reauthentication_expires_per_session(client: TestClient, database: Storage) -> None:
    from datetime import UTC, datetime, timedelta

    import pyotp

    from fleet.ui_auth import SESSION_COOKIE_NAME, create_session, get_valid_session

    password, secret, user_id = login_with_credentials(client, database)
    page = client.get("/ui/account")
    token = csrf(page.text)
    response = client.post(
        "/ui/account/reauth",
        data={
            "csrf_token": token,
            "password": password,
            "totp_code": pyotp.TOTP(secret).now(),
        },
    )
    assert response.status_code == 200
    now = datetime.now(UTC)
    another = create_session(database, user_id, now)
    other_client = TestClient(client.app, base_url="https://testserver")
    other_client.cookies.set(SESSION_COOKIE_NAME, another.token)
    other_page = other_client.get("/ui/account")
    assert (
        other_client.post(
            "/ui/account/totp/start",
            data={
                "csrf_token": csrf(other_page.text),
            },
        ).status_code
        == 403
    )
    original = client.cookies.get(SESSION_COOKIE_NAME)
    assert original is not None
    session = get_valid_session(database, original, now)
    assert session is not None
    database.mark_ui_reauthenticated(
        user_id,
        session.session.id,
        now - timedelta(minutes=5),
        session.user.totp_secret,
    )
    assert client.post("/ui/account/totp/start", data={"csrf_token": token}).status_code == 403
    assert client.get("/ui/account/totp/qr").status_code == 404


def test_saved_webhook_delivers_without_a_restart(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import secrets

    from fleet.alarms import WebhookNotifier
    from fleet.ui_routes import get_ui_notifiers
    from tests.tls_support import run_recording_tls_server

    monkeypatch.delenv("FLEET_ALERT_WEBHOOK_URLS", raising=False)
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    with run_recording_tls_server(tmp_path) as (base, ca, _, received):
        monkeypatch.setenv("SSL_CERT_FILE", ca)
        destination = f"{base}/alarm/{secrets.token_urlsafe(24)}"
        saved = client.post(
            "/ui/settings",
            data={
                "csrf_token": csrf(page.text),
                "revision": settings_revision(page.text),
                "FLEET_ALERT_WEBHOOK_URLS": destination,
            },
        )
        assert saved.status_code == 200 and "Einstellungen gespeichert" in saved.text
        assert destination not in saved.text
        channel = next(
            notifier
            for notifier in get_ui_notifiers(database)
            if isinstance(notifier, WebhookNotifier)
        )
        channel.notify_raw("Alarm", {"status": "triggered"})
        assert [item["method"] for item in received] == ["POST"]
        assert destination.endswith(received[0]["path"])

        removed = client.post(
            "/ui/settings",
            data={
                "csrf_token": csrf(saved.text),
                "revision": settings_revision(saved.text),
                "FLEET_ALERT_WEBHOOK_URLS": "",
                "clear_FLEET_ALERT_WEBHOOK_URLS": "1",
            },
        )
        assert removed.status_code == 200
        assert not any(
            isinstance(notifier, WebhookNotifier) for notifier in get_ui_notifiers(database)
        )


def test_setting_secret_rotates_with_existing_command(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import secrets

    from fleet.admin import rotate_totp_key
    from fleet.server_settings import read_settings

    _, _, _ = login_with_credentials(client, database)
    page = client.get("/ui/settings")
    monkeypatch.delenv("FLEET_ALERT_SMTP_PASSWORD", raising=False)
    secret = secrets.token_urlsafe(24)
    saved = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_ALERT_SMTP_PASSWORD": secret,
        },
    )
    assert saved.status_code == 200
    old_ciphertext = database.fleet_settings({"FLEET_ALERT_SMTP_PASSWORD"})
    fresh_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    monkeypatch.setenv("FLEET_TOTP_KEY_NEW", fresh_key)
    monkeypatch.setenv(
        "FLEET_DATABASE_URL", database.engine.url.render_as_string(hide_password=False)
    )
    assert rotate_totp_key() == 0
    assert rotate_totp_key() == 0
    monkeypatch.setenv("FLEET_TOTP_KEY", fresh_key)
    assert (
        read_settings(database, "FLEET_ALERT_SMTP_PASSWORD")["FLEET_ALERT_SMTP_PASSWORD"] == secret
    )
    assert database.fleet_settings({"FLEET_ALERT_SMTP_PASSWORD"}) != old_ciphertext


def test_smtp_host_change_requires_replacing_saved_credentials(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import secrets

    from fleet.server_settings import read_settings

    for name in (
        "FLEET_ALERT_SMTP_PASSWORD",
        "FLEET_ALERT_SMTP_USER",
        "FLEET_ALERT_SMTP_HOST",
        "FLEET_ALERT_SMTP_FROM",
        "FLEET_ALERT_SMTP_TO",
    ):
        monkeypatch.delenv(name, raising=False)
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    configured = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_ALERT_SMTP_HOST": "smtp.example.invalid",
            "FLEET_ALERT_SMTP_FROM": "fleet@example.invalid",
            "FLEET_ALERT_SMTP_TO": "alerts@example.invalid",
            "FLEET_ALERT_SMTP_PASSWORD": secrets.token_urlsafe(24),
        },
    )
    assert configured.status_code == 200 and "Einstellungen gespeichert" in configured.text
    moved = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(configured.text),
            "revision": settings_revision(configured.text),
            "FLEET_ALERT_SMTP_HOST": "new-smtp.example.invalid",
        },
    )
    assert moved.status_code == 400
    assert "Zugangsdaten" in moved.text
    assert read_settings(database, "FLEET_ALERT_SMTP_HOST") == {
        "FLEET_ALERT_SMTP_HOST": "smtp.example.invalid",
    }


def test_settings_validation_preserves_other_input_without_echoing_secrets(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import secrets

    monkeypatch.delenv("FLEET_PUBLIC_URL", raising=False)
    monkeypatch.delenv("FLEET_DISPLAY_TIMEZONE", raising=False)
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    secret = secrets.token_urlsafe(24)
    result = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_PUBLIC_URL": "http://fleet.example.invalid",
            "FLEET_DISPLAY_TIMEZONE": "UTC",
            "FLEET_ALERT_SMTP_PASSWORD": secret,
        },
    )
    assert result.status_code == 400
    assert 'value="http://fleet.example.invalid"' in result.text
    assert 'value="UTC"' in result.text
    assert secret not in result.text
    assert database.fleet_settings({"FLEET_DISPLAY_TIMEZONE", "FLEET_ALERT_SMTP_PASSWORD"}) == {}


def test_menu_names_the_signed_in_person_and_role(client: TestClient, database: Storage) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    menu = re.search(r'<details class="avatar-menu".*?</details>', client.get("/ui/").text, re.S)
    assert menu is not None
    who = re.search(r'<p class="avatar-menu-who">(.*?)</p>', menu[0], re.S)
    assert who is not None
    assert "<strong>" in who[1] and "<span>" in who[1]


def test_missing_permission_page_keeps_the_app_frame(client: TestClient, database: Storage) -> None:
    reader = database.create_ui_role("Lesen", {Permission.VIEW})
    login_with_role(client, database, reader.id)
    page = client.get("/ui/settings", headers={"accept": "text/html"})
    assert page.status_code == 403
    assert "Dafür fehlt Ihnen die Berechtigung." in page.text
    assert 'aria-label="Kontomenü"' in page.text and 'class="sidebar' in page.text


def test_thresholds_are_shown_and_saved_in_minutes_and_hours(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("FLEET_EXTERNAL_STALE_AFTER_S", "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S"):
        monkeypatch.delenv(name, raising=False)
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert "überfällig nach (Minuten)" in page.text and "überfällig nach (Stunden)" in page.text
    assert 'name="FLEET_EXTERNAL_STALE_AFTER_S"\n                    type="number"' in page.text
    assert 'value="20"' in page.text and 'value="36"' in page.text
    saved = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(page.text),
            "revision": settings_revision(page.text),
            "FLEET_EXTERNAL_STALE_AFTER_S": "30",
            "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S": "1.5",
        },
    )
    assert saved.status_code == 200
    stored = database.fleet_settings(
        {"FLEET_EXTERNAL_STALE_AFTER_S", "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S"}
    )
    assert stored == {
        "FLEET_EXTERNAL_STALE_AFTER_S": "1800",
        "FLEET_EXTERNAL_BACKUP_STALE_AFTER_S": "5400",
    }
    assert 'value="1.5"' in saved.text
    bad = client.post(
        "/ui/settings",
        data={
            "csrf_token": csrf(saved.text),
            "revision": settings_revision(saved.text),
            "FLEET_EXTERNAL_STALE_AFTER_S": "NaN",
        },
    )
    assert bad.status_code == 400


def test_invite_link_page_offers_copying(client: TestClient, database: Storage) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    users = client.get("/ui/users")
    created = client.post(
        "/ui/users/invite",
        data={
            "csrf_token": csrf(users.text),
            "username": "kollegin",
            "role_id": str(ensure_admin_role(database)),
        },
    )
    assert created.status_code == 200, created.text[:300]
    assert 'class="button primary copy-button" data-copy="https://' in created.text
    assert "/ui/static/copy.js" in created.text
