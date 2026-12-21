"""Fleet administration in Chromium with the real app and a temporary database."""

from __future__ import annotations

import base64
import os
import re
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyotp
import pytest

from fleet.permissions import Permission
from fleet.storage import Storage, create_storage
from fleet.totp_crypto import decrypt_secret
from fleet.ui_auth import create_session, hash_password
from tests.conftest import create_ui_user_with_totp
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


@dataclass
class Instance:
    url: str
    storage: Storage
    username: str
    password: str = field(repr=False)
    totp: str = field(repr=False)
    key: bytes = field(repr=False)
    user_id: int


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Instance]:
    key = secrets.token_bytes(32)
    key_text = base64.urlsafe_b64encode(key).decode()
    monkeypatch.setenv("FLEET_TOTP_KEY", key_text)
    monkeypatch.setenv("FLEET_UI_TRUSTED_PROXIES", "192.0.2.10")
    for key_name in ("FLEET_PUBLIC_URL", "FLEET_ALERT_SMTP_PASSWORD"):
        monkeypatch.delenv(key_name, raising=False)

    database = f"sqlite:///{tmp_path / 'fleet.db'}"
    demo.seed(database)
    storage = create_storage(database)
    storage.create_ui_role("Lesen", {Permission.VIEW})
    storage.create_ui_role("Technik", {Permission.VIEW, Permission.INVENTORY_MANAGE})
    password = secrets.token_urlsafe(24)
    secret = pyotp.random_base32()
    now = datetime.now(UTC)
    account = create_ui_user_with_totp(storage, "mara", hash_password(password), secret, now)
    for agent in ("Firefox Windows", "Safari iPhone"):
        create_session(storage, account.id, now - timedelta(minutes=3), user_agent=agent)

    port = demo._free_port()
    server = demo.start_server(database, port)
    base = f"http://localhost:{port}"
    try:
        demo._wait_for_server(f"{base}/healthz")
        yield Instance(base, storage, "mara", password, secret, key, account.id)
    finally:
        server.terminate()
        server.wait(timeout=10)
        storage.engine.dispose()


def _code(secret: str, offset: int = 0) -> str:
    return pyotp.TOTP(secret).at(datetime.now(UTC) + timedelta(seconds=30 * offset))


def _previous_code(secret: str) -> str:
    # Use a previous step for the initial login so the current code remains
    # available to re-authenticate. Avoid crossing a step while submitting.
    until_boundary = 30 - time.time() % 30
    if until_boundary < 8:
        time.sleep(until_boundary + 0.1)
    return _code(secret, -1)


def _wrong_code(secret: str) -> str:
    valid = {_code(secret, step) for step in range(-2, 3)}
    return next(f"{i:06d}" for i in range(10) if f"{i:06d}" not in valid)


def _login(
    page: Page,
    base: str,
    username: str,
    password: str,
    secret: str,
    *,
    previous: bool = False,
) -> None:
    page.goto(base + "/ui/login")
    page.locator("#username").fill(username)
    page.locator("#password").fill(password)
    page.locator("#step-next").click()
    code = _previous_code(secret) if previous else _code(secret)
    page.locator("#totp_code").press_sequentially(code)
    expect(page).to_have_url(re.compile(r"/ui/$"))


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_account_and_server_settings_in_browser(
    instance: Instance,
    width: int,
    scheme: str,
) -> None:
    output = os.environ.get("FLEET_ACCOUNT_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        reader_context = browser.new_context(
            viewport={"width": width, "height": 900},
            color_scheme=scheme,
        )
        reader = reader_context.new_page()
        reader.set_default_timeout(20000)

        def capture(name: str, view: Page = page) -> None:
            assert view.evaluate("document.documentElement.scrollWidth") == width
            if output:
                target = Path(output) / f"{width}-{scheme}-{name}.png"
                target.parent.mkdir(parents=True, exist_ok=True)
                view.evaluate("document.fonts.ready")
                # The test below verifies the real PNG before capture. Enrollment
                # secrets represented in the QR code stay out of shared artifacts.
                view.screenshot(
                    path=target,
                    animations="disabled",
                    mask=[view.locator(".totp-qr")],
                    mask_color="#71717a",
                )

        _login(
            page, instance.url, instance.username, instance.password, instance.totp, previous=True
        )
        notice = page.get_by_text("Keine Alarm-Mail eingerichtet.")
        expect(notice).to_be_visible()
        expect(page.get_by_role("link", name="Benachrichtigungen einrichten")).to_be_visible()
        assert "settings.sh" not in page.content()
        decoration = page.get_by_role("link", name="Benachrichtigungen einrichten").evaluate(
            "node => getComputedStyle(node).textDecorationLine"
        )
        assert decoration == "underline"
        capture("00-uebersicht-alarmhinweis")
        menu_button = page.get_by_role("button", name="Kontomenü öffnen")
        menu_button.focus()
        page.keyboard.press("Enter")
        menu = page.get_by_role("navigation", name="Kontomenü")
        expect(menu.get_by_role("link", name="Einstellungen")).to_be_visible()
        expect(menu.get_by_role("link", name="Mein Konto")).to_be_visible()
        expect(menu.get_by_role("button", name="Abmelden")).to_be_visible()
        expect(menu.locator(".avatar-menu-who")).to_contain_text("Administrator")
        capture("01-kontomenue")
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(menu_button).to_be_focused()
        menu_button.click()
        menu.get_by_role("link", name="Benutzer und Rollen").click()
        expect(page.get_by_role("heading", name="Benutzer und Rollen")).to_be_visible()
        expect(page.get_by_role("button", name="Rolle ändern")).to_have_count(0)
        page.get_by_role("link", name="Benutzer einladen").click()
        expect(page.get_by_text("Keine offenen Einladungen")).to_be_visible()
        capture("02-benutzer-einladen")
        page.locator("#invite-username").fill("Alex")
        page.locator("#invite-role").select_option(label="Lesen")
        page.get_by_role("button", name="Einladung erstellen").click()
        expect(page.get_by_role("heading", name="Einladung erstellt.")).to_be_visible()
        link = page.locator("#invite-link").input_value()
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=instance.url)
        page.get_by_role("button", name="Link kopieren").click()
        expect(page.get_by_role("button", name="Kopiert")).to_be_visible()
        assert page.evaluate("navigator.clipboard.readText()") == link
        capture("02a-einladung-link-kopiert")
        page.get_by_role("button", name="Kopiert").evaluate("node => node.blur()")
        page.get_by_role("link", name="Zurück zu Benutzer und Rollen").click()
        pending_invites = page.get_by_role("heading", name="Offene Einladungen")
        expect(pending_invites).to_be_visible()
        pending_invites.scroll_into_view_if_needed()
        capture("02b-einladung-erstellt")
        reader.goto(link)
        reader_password = secrets.token_urlsafe(24)
        reader.locator("#password").fill(reader_password)
        reader.locator("#password_confirm").fill(reader_password)
        reader_secret = reader.locator("#totp_secret_display").input_value()
        reader.locator("#totp_code").fill(_previous_code(reader_secret))
        reader.get_by_role("button", name="Konto anlegen").click()
        expect(reader).to_have_url(re.compile(r"/ui/login"))
        _login(reader, instance.url, "Alex", reader_password, reader_secret)
        reader.get_by_role("button", name="Kontomenü öffnen").click()
        expect(
            reader.get_by_role("navigation", name="Kontomenü").get_by_role(
                "link",
                name="Einstellungen",
            )
        ).to_have_count(0)
        denied = reader.goto(instance.url + "/ui/settings")
        assert denied is not None and denied.status == 403
        expect(
            reader.get_by_role(
                "heading",
                name="Dafür fehlt Ihnen die Berechtigung.",
            )
        ).to_be_visible()
        capture("03-ohne-berechtigung", reader)

        page.reload()
        expect(pending_invites).to_have_count(0)
        user_row = page.get_by_role("row").filter(has_text="alex")
        expect(user_row).to_be_visible()
        user_row.get_by_role("combobox").select_option(label="Technik")
        user_row.get_by_role("button", name="Rolle ändern").click()
        expect(page.get_by_role("status").filter(has_text="Rolle")).to_be_visible()
        expect(user_row.get_by_role("combobox").locator("option:checked")).to_have_text("Technik")
        capture("04-benutzer-rolle-geaendert")

        menu_button.click()
        menu.get_by_role("link", name="Einstellungen").click()
        public = page.get_by_label("Öffentliche Adresse")
        expect(page.get_by_label("Vertrauenswürdige Proxys")).to_be_disabled()
        expect(page.get_by_text("Durch .env vorgegeben.", exact=False).first).to_be_visible()
        capture("05a-einstellungen-vorher")
        public.fill("http://fleet.example.invalid")
        page.get_by_role("button", name="Einstellungen speichern").click()
        expect(page.get_by_role("alert")).to_contain_text("Öffentliche Adresse")
        expect(public).to_have_value("http://fleet.example.invalid")
        capture("05-einstellungen-fehler")
        public.fill("https://fleet.example.invalid")
        secret = secrets.token_urlsafe(24)
        page.get_by_label("SMTP-Passwort").fill(secret)
        page.get_by_role("textbox", name="Zeitzone", exact=True).fill("UTC")
        page.get_by_role("button", name="Einstellungen speichern").click()
        expect(page.get_by_role("status")).to_have_text("Einstellungen gespeichert.")
        expect(public).to_have_value("https://fleet.example.invalid")
        expect(page.get_by_role("alert")).to_have_count(0)
        expect(page.get_by_label("Vertrauenswürdige Proxys")).to_have_value("192.0.2.10")
        capture("06-einstellungen-gespeichert")
        smtp = page.get_by_label("SMTP-Passwort")
        expect(smtp).to_have_value("")
        assert secret not in page.content()
        smtp.scroll_into_view_if_needed()
        capture("07-einstellungen-geheimnis")
        expect(page.get_by_label("Sicherung überfällig nach (Stunden)")).to_have_value("36")
        expect(page.get_by_label("Externe Instanz überfällig nach (Minuten)")).to_have_value("20")
        page.get_by_label("Sicherung überfällig nach (Stunden)").scroll_into_view_if_needed()
        capture("07b-einstellungen-grenzwerte")

        menu_button.click()
        menu.get_by_role("link", name="Mein Konto").click()
        expect(page.get_by_role("heading", name="Mein Konto")).to_be_visible()
        expect(page.get_by_role("heading", name="Angemeldete Geräte")).to_be_visible()
        expect(page.get_by_text("Dieses Gerät", exact=True)).to_be_visible()
        devices = page.get_by_role("region", name="Angemeldete Geräte")
        page.get_by_label("Anzeigename").fill("Mara Beispiel")
        page.get_by_label("E-Mail-Adresse").fill("mara@example.invalid")
        page.get_by_role("button", name="Profil speichern").click()
        expect(page.get_by_role("status")).to_have_text("Profil gespeichert.")
        capture("08-konto-profil-und-geraete")
        devices.get_by_role("button", name="Firefox auf Windows abmelden").click()
        expect(devices.get_by_text("Firefox auf Windows")).to_have_count(0)
        devices.get_by_role("button", name="Überall außer hier abmelden").click()
        expect(devices.get_by_role("status")).to_have_text("Alle anderen Geräte wurden abgemeldet.")
        expect(devices.get_by_role("listitem")).to_have_count(1)
        expect(devices.get_by_role("button", name="Überall außer hier abmelden")).to_have_count(0)
        capture("09-konto-nur-dieses-geraet")

        passkeys = page.get_by_role("region", name="Passkeys")
        passkey_hint = passkeys.get_by_text(
            "Bestätigen Sie Ihre Identität, um Passkeys zu verwalten."
        )
        passkey_link = passkeys.get_by_role("link", name="Identität bestätigen")
        hint_box = passkey_hint.bounding_box()
        link_box = passkey_link.bounding_box()
        assert hint_box is not None and link_box is not None
        assert link_box["y"] - (hint_box["y"] + hint_box["height"]) >= 8

        page.locator("#authenticator").click()
        page.get_by_role("link", name="Identität bestätigen").first.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_text("Die Bestätigung gilt 5 Minuten", exact=False)).to_be_visible()
        capture("10-konto-bestaetigen")
        dialog.get_by_role("link", name="Abbrechen").click()
        expect(dialog).to_have_count(0)
        expect(page.get_by_role("button", name="QR-Code anzeigen")).to_have_count(0)
        page.locator("#authenticator").click()
        page.get_by_role("link", name="Identität bestätigen").first.click()
        dialog.get_by_label("Passwort", exact=True).fill(instance.password)
        dialog.get_by_label("Code aus der Authenticator-App").fill(_wrong_code(instance.totp))
        dialog.get_by_role("button", name="Identität bestätigen").click()
        expect(dialog.get_by_role("alert")).to_contain_text("Der Code stimmt nicht")
        capture("10b-konto-bestaetigen-codefehler")
        dialog.get_by_label("Passwort", exact=True).fill(instance.password)
        dialog.get_by_label("Code aus der Authenticator-App").fill(_code(instance.totp))
        dialog.get_by_role("button", name="Identität bestätigen").click()
        expect(dialog).to_have_count(0)

        cdp = context.new_cdp_session(page)
        cdp.send("WebAuthn.enable")
        authenticator = cdp.send(
            "WebAuthn.addVirtualAuthenticator",
            {
                "options": {
                    "protocol": "ctap2",
                    "transport": "internal",
                    "hasResidentKey": True,
                    "hasUserVerification": True,
                    "isUserVerified": True,
                }
            },
        )
        passkeys.get_by_label("Bezeichnung").fill("Chromium auf diesem Gerät")
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        expect(passkeys.get_by_text("Chromium auf diesem Gerät")).to_be_visible()
        capture("11-konto-passkey")
        page.get_by_role("button", name="QR-Code anzeigen").click()
        qr = page.get_by_role("img", name="QR-Code zum Einrichten der Authenticator-App")
        expect(qr).to_be_visible()
        expect(qr).to_have_js_property("complete", True)
        assert qr.evaluate("(image) => image.naturalWidth") > 0
        qr.scroll_into_view_if_needed()
        capture("12-konto-authenticator-qr")
        page.get_by_role("button", name="Abbrechen").click()
        cancelled = page.get_by_role("status").filter(has_text="Ihr bisheriger Code gilt weiter")
        expect(cancelled).to_be_in_viewport()
        summary_box = page.locator("#authenticator").bounding_box()
        notice_box = cancelled.bounding_box()
        assert summary_box is not None and notice_box is not None
        assert notice_box["y"] - (summary_box["y"] + summary_box["height"]) >= 8
        expect(qr).to_have_count(0)
        unchanged = instance.storage.get_ui_user_by_id(instance.user_id)
        assert unchanged is not None
        from fleet.totp_crypto import decrypt_totp_secret

        assert (
            decrypt_totp_secret(unchanged.totp_secret, instance.user_id, instance.key)
            == instance.totp
        )
        capture("12b-konto-authenticator-abgebrochen")
        page.get_by_role("button", name="QR-Code anzeigen").click()
        expect(qr).to_be_visible()

        session = instance.storage.list_active_ui_sessions(
            instance.user_id, datetime.now(UTC), 600
        )[0]
        assert session.pending_totp_secret
        replacement = decrypt_secret(
            session.pending_totp_secret,
            f"fleet-totp-enrolment:{session.token_hash}".encode(),
            instance.key,
        )
        page.get_by_label("Neuer Bestätigungscode").fill(_wrong_code(replacement))
        page.get_by_role("button", name="Neuen Code bestätigen").click()
        code_error = page.get_by_role("alert").filter(has_text="Der Code stimmt nicht")
        expect(code_error).to_be_visible()
        capture("13-konto-authenticator-codefehler")
        page.get_by_label("Neuer Bestätigungscode").fill(_code(replacement))
        page.get_by_role("button", name="Neuen Code bestätigen").click()
        expect(page.get_by_role("status")).to_contain_text("wurde neu eingerichtet")
        expect(qr).to_have_count(0)
        expect(code_error).to_have_count(0)
        page.get_by_role("status").scroll_into_view_if_needed()
        capture("13b-konto-authenticator-geaendert")

        page.goto(instance.url + "/ui/account")
        page.locator("#passwort").click()
        password_form = page.locator('form[action="/ui/account/password"]')
        new_password = secrets.token_urlsafe(24)
        expect(password_form.get_by_label("Bisheriges Passwort")).to_have_value("")
        expect(page.get_by_role("alert")).to_have_count(0)
        page.locator("#passwort").evaluate("element => element.scrollIntoView()")
        capture("13c-konto-passwort-vorher")

        def fill_password(old_password: str, code: str) -> None:
            password_form.get_by_label("Bisheriges Passwort").fill(old_password)
            password_form.get_by_label("Neues Passwort", exact=True).fill(new_password)
            password_form.get_by_label("Neues Passwort wiederholen").fill(new_password)
            password_form.get_by_label("Code aus der Authenticator-App").fill(code)

        fill_password(instance.password, "")
        # Cancel one native browser request with an AbortSignal. The server
        # still provides the real challenge and the browser handles the abort.
        page.evaluate("""() => {
          const get = navigator.credentials.get.bind(navigator.credentials);
          navigator.credentials.get = function (options) {
            delete this.get;
            return get({ ...options, signal: AbortSignal.abort() });
          };
        }""")
        use_passkey = password_form.get_by_role("button", name="Mit Passkey ändern")
        use_passkey.click()
        browser_error = password_form.locator("[data-passkey-error]")
        expect(browser_error).to_contain_text("Der Passkey konnte nicht bestätigt werden")
        expect(use_passkey).to_be_enabled()
        expect(password_form.get_by_label("Bisheriges Passwort")).to_have_value(instance.password)
        browser_error.scroll_into_view_if_needed()
        capture("13d-konto-passkey-browser-fehler")

        fill_password("falsch", _wrong_code(replacement))
        password_form.get_by_role("button", name="Passwort ändern").click()
        expect(password_form).to_be_visible()
        expect(browser_error).to_be_hidden()
        expect(page.get_by_role("alert").filter(has_text="bisherige Passwort")).to_be_visible()
        capture("14-konto-altes-passwort-falsch")
        fill_password(instance.password, _wrong_code(replacement))
        password_form.get_by_role("button", name="Passwort ändern").click()
        expect(page.get_by_role("alert").filter(has_text="Der Code stimmt nicht")).to_be_visible()
        capture("15-konto-passwort-codefehler")
        fill_password(instance.password, "")
        cdp.send(
            "WebAuthn.setResponseOverrideBits",
            {
                "authenticatorId": authenticator["authenticatorId"],
                "isBogusSignature": True,
            },
        )
        password_form.get_by_role("button", name="Mit Passkey ändern").click()
        expect(
            page.get_by_role("alert").filter(has_text="Der Passkey konnte nicht bestätigt werden")
        ).to_be_visible()
        capture("15b-konto-passkey-fehler")
        cdp.send(
            "WebAuthn.setResponseOverrideBits",
            {
                "authenticatorId": authenticator["authenticatorId"],
                "isBogusSignature": False,
            },
        )
        fill_password(instance.password, "")
        password_form.get_by_role("button", name="Mit Passkey ändern").click()
        expect(page.get_by_role("status").filter(has_text="Passwort geändert")).to_be_visible()
        capture("16-konto-passwort-geaendert")

        assert errors == []
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_retention_periods_are_set_in_the_browser(
    instance: Instance, monkeypatch: pytest.MonkeyPatch, width: int, scheme: str
) -> None:
    """Karte AC4045E5: the four periods sit in their own section, save, and survive a reload."""

    from fleet.server_settings import retention_days

    for name in (
        "FLEET_RETENTION_HEARTBEAT_DAYS",
        "FLEET_RETENTION_FAULT_DAYS",
        "FLEET_LOG_RETENTION_DAYS",
        "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)
    output = os.environ.get("FLEET_ACCOUNT_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)

        def capture(name: str, *, whole_page: bool = False) -> None:
            assert page.evaluate("document.documentElement.scrollWidth") == width
            if output:
                target = Path(output) / f"{width}-{scheme}-{name}.png"
                target.parent.mkdir(parents=True, exist_ok=True)
                page.evaluate("document.fonts.ready")
                page.screenshot(path=target, animations="disabled", full_page=whole_page)

        _login(
            page, instance.url, instance.username, instance.password, instance.totp, previous=True
        )
        page.goto(instance.url + "/ui/settings")
        heading = page.get_by_role("heading", name="Aufbewahrung")
        expect(heading).to_be_visible()
        heartbeats = page.get_by_label("Statusmeldungen aufbewahren (Tage)")
        expect(heartbeats).to_have_value("90")
        expect(page.get_by_label("Störungen aufbewahren (Tage)")).to_have_value("365")
        expect(page.get_by_label("Abgerufene Protokolle aufbewahren (Tage)")).to_have_value("14")
        expect(page.get_by_label("Diagnosepakete aufbewahren (Tage)")).to_have_value("14")
        heading.scroll_into_view_if_needed()
        page.evaluate("window.scrollBy(0, -80)")
        capture("10-aufbewahrung")

        heartbeats.fill("60")
        page.get_by_label("Abgerufene Protokolle aufbewahren (Tage)").fill("7")
        page.get_by_role("button", name="Einstellungen speichern").click()
        expect(page.get_by_text("Einstellungen gespeichert.")).to_be_visible()
        expect(page.get_by_label("Statusmeldungen aufbewahren (Tage)")).to_have_value("60")
        assert retention_days(instance.storage) == (60, 365, 7, 14)
        capture("11-aufbewahrung-gespeichert", whole_page=True)

        page.get_by_label("Statusmeldungen aufbewahren (Tage)").fill("5000")
        page.get_by_role("button", name="Einstellungen speichern").click()
        expect(page.get_by_role("alert")).to_contain_text("ganze Zahl von 1 bis 3650")
        invalid = page.get_by_label("Statusmeldungen aufbewahren (Tage)")
        expect(invalid).to_have_attribute("aria-invalid", "true")
        expect(invalid).to_be_focused()
        expect(page.get_by_label("Abgerufene Protokolle aufbewahren (Tage)")).not_to_have_attribute(
            "aria-invalid", "true"
        )
        page.get_by_role("heading", name="Aufbewahrung").scroll_into_view_if_needed()
        page.evaluate("window.scrollBy(0, -80)")
        capture("12-aufbewahrung-ungueltig")
        page.evaluate("window.scrollTo(0, 0)")
        capture("13-meldung-oben")
        assert retention_days(instance.storage) == (60, 365, 7, 14)
        browser.close()
