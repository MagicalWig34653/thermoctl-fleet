"""Passkey login without username and password, end to end in Chromium (card 9F48F785).

Real app, real database, a real browser with a virtual authenticator (CDP
`WebAuthn.*`: CTAP2, internal, resident keys, user verification on): the passkey is
registered on the account page, the session is thrown away, and "Mit Passkey anmelden"
logs in again without typing anything. Also the two ways it can fail: no passkey on the
device (the browser refuses before the server is asked) and a locked account (the server
refuses with its one generic page).

Run it through `~/Development/orchestrator/tools/sparsam` (it starts Chromium). Set
`FLEET_PASSKEY_SCREENSHOTS=<dir>` to also write the pictures for the card.
"""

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

import cbor2
import pyotp
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from fleet.storage import AdminOutcome, Storage, create_storage
from fleet.ui_auth import SESSION_COOKIE_NAME, get_valid_session, hash_password
from fleet.ui_format import format_local_datetime
from tests.conftest import create_ui_user_with_totp
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import (
    BrowserContext,
    CDPSession,
    Locator,
    Page,
    Route,
    expect,
    sync_playwright,
)  # noqa: E402


@dataclass
class Instance:
    url: str
    storage: Storage
    username: str
    user_id: int
    password: str = field(repr=False)
    totp: str = field(repr=False)


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Instance]:
    key_text = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    monkeypatch.setenv("FLEET_TOTP_KEY", key_text)
    monkeypatch.delenv("FLEET_PUBLIC_URL", raising=False)

    database = f"sqlite:///{tmp_path / 'fleet.db'}"
    demo.seed(database)
    storage = create_storage(database)
    password = secrets.token_urlsafe(24)
    secret = pyotp.random_base32()
    now = datetime.now(UTC)
    account = create_ui_user_with_totp(storage, "mara", hash_password(password), secret, now)
    # A second administrator, so that "mara" can be locked in the last test.
    create_ui_user_with_totp(
        storage, "jonas", hash_password(secrets.token_urlsafe(24)), pyotp.random_base32(), now
    )

    port = demo._free_port()
    server = demo.start_server(database, port)
    base = f"http://localhost:{port}"
    try:
        demo._wait_for_server(f"{base}/healthz")
        yield Instance(base, storage, "mara", account.id, password, secret)
    finally:
        server.terminate()
        server.wait(timeout=10)
        storage.engine.dispose()


def _code(secret: str, offset: int = 0) -> str:
    return pyotp.TOTP(secret).at(datetime.now(UTC) + timedelta(seconds=30 * offset))


def _previous_code(secret: str) -> str:
    # Log in with the previous step so the current code stays usable for the
    # identity confirmation (a code is accepted once per step).
    until_boundary = 30 - time.time() % 30
    if until_boundary < 8:
        time.sleep(until_boundary + 0.1)
    return _code(secret, -1)


def _virtual_authenticator(context: BrowserContext, page: Page) -> tuple[CDPSession, str]:
    cdp = context.new_cdp_session(page)
    cdp.send("WebAuthn.enable")
    created = cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )
    return cdp, str(created["authenticatorId"])


def _sign_in_and_confirm(page: Page, instance: Instance) -> None:
    page.goto(instance.url + "/ui/login")
    page.locator("#username").fill(instance.username)
    page.locator("#password").fill(instance.password)
    page.locator("#step-next").click()
    page.locator("#totp_code").press_sequentially(_previous_code(instance.totp))
    expect(page).to_have_url(re.compile(r"/ui/$"))

    page.goto(instance.url + "/ui/account")
    page.locator("#authenticator").click()
    page.get_by_role("link", name="Identität bestätigen").first.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Passwort", exact=True).fill(instance.password)
    dialog.get_by_label("Code aus der Authenticator-App").fill(_code(instance.totp))
    dialog.get_by_role("button", name="Identität bestätigen").click()
    expect(dialog).to_have_count(0)


def _register_passkey(page: Page, instance: Instance) -> None:
    _sign_in_and_confirm(page, instance)
    passkeys = page.get_by_role("region", name="Passkeys")
    passkeys.get_by_label("Bezeichnung").fill("Chromium auf diesem Gerät")
    passkeys.get_by_role("button", name="Passkey hinzufügen").click()
    expect(passkeys.get_by_text("Chromium auf diesem Gerät")).to_be_visible()


OLD_PASSKEY_ID = b"old-passkey-without-resident-key"


def _old_passkey_on_this_device(
    instance: Instance,
    cdp: CDPSession,
    authenticator_id: str,
    label: str = "Alter Passkey",
    added: datetime | None = None,
) -> None:
    """A passkey from before the nameless login: registered without a resident
    key, so the browser cannot offer it for "Mit Passkey anmelden" -- known to
    the server and held by the very device that is signing in."""

    key = ec.generate_private_key(ec.SECP256R1())
    numbers = key.public_key().public_numbers()
    cose = cbor2.dumps(
        {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
    )
    instance.storage.create_webauthn_credential(
        OLD_PASSKEY_ID, instance.user_id, cose, 0, None, label, added or datetime.now(UTC)
    )
    cdp.send(
        "WebAuthn.addCredential",
        {
            "authenticatorId": authenticator_id,
            "credential": {
                "credentialId": base64.b64encode(OLD_PASSKEY_ID).decode(),
                "isResidentCredential": False,
                "rpId": "localhost",
                "privateKey": base64.b64encode(
                    key.private_bytes(
                        serialization.Encoding.DER,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                ).decode(),
                "signCount": 0,
            },
        },
    )


def _announce_old_passkey_to_the_browser(page: Page) -> None:
    """Makes the browser behave like the old server did: it is told to refuse a
    second passkey on a device that already holds the old one."""

    def handler(route):  # type: ignore[no-untyped-def]
        response = route.fetch()
        body = response.json()
        body["excludeCredentials"] = [
            {
                "type": "public-key",
                "id": base64.urlsafe_b64encode(OLD_PASSKEY_ID).rstrip(b"=").decode(),
            }
        ]
        route.fulfill(response=response, json=body)

    page.route("**/ui/account/webauthn/register/begin", handler)


def _to_the_second_step(page: Page, instance: Instance) -> None:
    page.goto(instance.url + "/ui/login")
    page.locator("#username").fill(instance.username)
    page.locator("#password").fill(instance.password)
    page.locator("#step-next").click()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_passkey_as_second_factor_without_the_server_naming_it_in_browser(
    instance: Instance, width: int, scheme: str
) -> None:
    """Card 272FEDB8: password plus passkey still logs in although the server
    no longer says which passkeys the typed name has. A passkey the browser
    cannot find by itself (registered before 2026-12-13 without a resident key)
    ends in a message that names the way in."""

    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        cdp, authenticator_id = _virtual_authenticator(context, page)
        _register_passkey(page, instance)

        context.clear_cookies()
        _to_the_second_step(page, instance)
        # Read the answer before the page gets it: after the login navigates away,
        # Chromium no longer hands out the body.
        answers: list[dict[str, object]] = []

        def record(route: Route) -> None:
            response = route.fetch()
            answers.append(response.json())
            route.fulfill(response=response)

        page.route("**/ui/login/webauthn/begin", record)
        page.get_by_role("button", name="Mit Passkey bestätigen").click()
        expect(page).to_have_url(re.compile(r"/ui/$"))
        assert [answer["allowCredentials"] for answer in answers] == [[]]

        context.clear_cookies()
        cdp.send("WebAuthn.clearCredentials", {"authenticatorId": authenticator_id})
        _old_passkey_on_this_device(instance, cdp, authenticator_id)
        _to_the_second_step(page, instance)
        page.get_by_role("button", name="Mit Passkey bestätigen").click()
        expect(page.locator("#webauthn-error")).to_have_text(
            "Anmeldung mit Passkey nicht möglich. Geben Sie den Code aus der "
            "Authenticator-App ein. Wird Ihr Passkey nie angeboten, fügen Sie ihn danach "
            "unter „Mein Konto“ neu hinzu."
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if output:
            page.evaluate("document.fonts.ready")
            target = Path(output) / f"{width}-{scheme}-zweiter-faktor-alter-passkey.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=target, full_page=True)

        assert errors == []
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_passkey_login_without_name_and_password_in_browser(
    instance: Instance, width: int, scheme: str
) -> None:
    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def capture(name: str, *, full_page: bool = False) -> None:
            assert page.evaluate("document.documentElement.scrollWidth") == width
            if output:
                target = Path(output) / f"{width}-{scheme}-{name}.png"
                target.parent.mkdir(parents=True, exist_ok=True)
                page.evaluate("document.fonts.ready")
                page.screenshot(path=target, full_page=full_page)

        cdp, authenticator_id = _virtual_authenticator(context, page)
        _register_passkey(page, instance)

        # Registered as a resident key for this account (the user handle is the account id).
        stored = instance.storage.list_webauthn_credentials(instance.user_id)
        assert len(stored) == 1
        on_device = cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})
        (credential,) = on_device["credentials"]
        assert credential["isResidentCredential"] is True
        assert base64.b64decode(credential["userHandle"]) == str(instance.user_id).encode()

        # A fresh browser session: nothing typed, one click.
        context.clear_cookies()
        page.goto(instance.url + "/ui/login")
        button = page.get_by_role("button", name="Mit Passkey anmelden")
        expect(button).to_be_visible()
        expect(page.locator("#username")).to_have_value("")
        expect(page.locator("#password")).to_have_value("")
        capture("1-anmeldeseite")
        button.click()
        expect(page).to_have_url(re.compile(r"/ui/$"))
        capture("2-angemeldet")
        # The session belongs to the passkey's account.
        page.goto(instance.url + "/ui/account")
        expect(page).to_have_url(re.compile(r"/ui/account$"))
        expect(page.locator("#passkey-renew-help")).to_be_visible()

        # No passkey on this device: the browser refuses, the page explains what to do.
        context.clear_cookies()
        cdp.send("WebAuthn.clearCredentials", {"authenticatorId": authenticator_id})
        page.goto(instance.url + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        error = page.locator("#passkey-error")
        expect(error).to_have_text("Anmeldung mit Passkey nicht möglich.")
        expect(page.locator("#passkey-renew-hint")).to_be_visible()
        expect(page.get_by_role("button", name="Mit Passkey anmelden")).to_be_enabled()
        capture("3-kein-passkey")

        assert errors == []
        browser.close()


def test_passkey_login_of_a_locked_account_shows_the_generic_failure_page(
    instance: Instance,
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 900})
        page = context.new_page()
        page.set_default_timeout(20000)
        _virtual_authenticator(context, page)
        _register_passkey(page, instance)

        assert instance.storage.lock_ui_user(instance.user_id, datetime.now(UTC)) is AdminOutcome.OK
        context.clear_cookies()
        page.goto(instance.url + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        expect(page.locator("#passkey-error")).to_contain_text("Anmeldung fehlgeschlagen")
        expect(page.locator("#passkey-renew-hint")).to_be_visible()
        expect(page).to_have_url(re.compile(r"/ui/login/passkey$"))
        page.goto(instance.url + "/ui/")
        expect(page).to_have_url(re.compile(r"/ui/login"))
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_an_old_passkey_is_renewed_on_the_device_that_holds_it(
    instance: Instance, width: int, scheme: str
) -> None:
    """Card 9F48F785, acceptance round 1: "neuen hinzufügen, dann alten
    entfernen" has to work on the device that holds the old passkey (which the
    server must not tell the browser to refuse), and "Mit Passkey anmelden"
    must work afterwards."""

    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)

        def capture(name: str, section: Locator | None = None) -> None:
            assert page.evaluate("document.documentElement.scrollWidth") == width
            if output:
                target = Path(output) / f"{width}-{scheme}-{name}.png"
                target.parent.mkdir(parents=True, exist_ok=True)
                page.evaluate("document.fonts.ready")
                if section is not None:
                    section.screenshot(path=target)
                else:
                    page.screenshot(path=target)

        cdp, authenticator_id = _virtual_authenticator(context, page)
        _old_passkey_on_this_device(instance, cdp, authenticator_id)

        # Nameless login cannot find the old passkey: the hint names the way out.
        page.goto(instance.url + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        hint = page.locator("#passkey-renew-hint")
        expect(hint).to_be_visible()
        expect(hint).to_contain_text("Passkey hinzufügen")
        expect(hint).not_to_contain_text("neu anlegen")
        capture("3-kein-passkey")

        # The way the hint describes, on the same device.
        _sign_in_and_confirm(page, instance)
        passkeys = page.get_by_role("region", name="Passkeys")
        expect(passkeys.get_by_text("Alter Passkey")).to_be_visible()
        expect(page.locator("#passkey-renew-help")).to_contain_text("Passkey hinzufügen")
        capture("4-konto-erneuern", passkeys)
        passkeys.get_by_label("Bezeichnung").fill("Neuer Passkey")
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        expect(passkeys.get_by_text("Neuer Passkey")).to_be_visible()
        capture("5-konto-erneuert", passkeys)
        passkeys.get_by_role("listitem").filter(has_text="Alter Passkey").get_by_role(
            "button", name="Entfernen"
        ).click()
        expect(passkeys.get_by_text("Alter Passkey")).to_have_count(0)

        context.clear_cookies()
        page.goto(instance.url + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        expect(page).to_have_url(re.compile(r"/ui/$"))
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_adding_a_passkey_that_the_device_refuses_says_why_and_what_next(
    instance: Instance, width: int, scheme: str
) -> None:
    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        cdp, authenticator_id = _virtual_authenticator(context, page)
        _old_passkey_on_this_device(instance, cdp, authenticator_id)
        _sign_in_and_confirm(page, instance)
        _announce_old_passkey_to_the_browser(page)

        passkeys = page.get_by_role("region", name="Passkeys")
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        error = passkeys.locator("#webauthn-register-error")
        expect(error).to_contain_text("Auf diesem Gerät gibt es schon einen Passkey")
        expect(error).to_contain_text("Entfernen")
        assert len(instance.storage.list_webauthn_credentials(instance.user_id)) == 1
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if output:
            target = Path(output) / f"{width}-{scheme}-6-hinzufuegen-fehler.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            passkeys.screenshot(path=target)
        browser.close()


def test_adding_a_passkey_names_the_reason_when_the_device_or_the_server_says_no(
    instance: Instance,
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": 390, "height": 900})
        page = context.new_page()
        page.set_default_timeout(20000)
        cdp, authenticator_id = _virtual_authenticator(context, page)
        _sign_in_and_confirm(page, instance)
        passkeys = page.get_by_role("region", name="Passkeys")
        error = passkeys.locator("#webauthn-register-error")

        # The person does not confirm at the device (or the time runs out).
        cdp.send(
            "WebAuthn.setUserVerified",
            {"authenticatorId": authenticator_id, "isUserVerified": False},
        )
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        expect(error).to_contain_text("nicht bestätigt")
        expect(error).to_contain_text("noch einmal")
        cdp.send(
            "WebAuthn.setUserVerified",
            {"authenticatorId": authenticator_id, "isUserVerified": True},
        )

        # The server refuses the finished passkey.
        page.route(
            "**/ui/account/webauthn/register/complete",
            lambda route: route.fulfill(status=400, body="no"),
        )
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        expect(error).to_contain_text("Der Server hat den Passkey nicht angenommen")
        expect(error).to_contain_text("Identität")
        assert instance.storage.list_webauthn_credentials(instance.user_id) == []
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_the_old_and_the_new_passkey_with_the_default_label_can_be_told_apart(
    instance: Instance, width: int, scheme: str
) -> None:
    """Card 9F48F785, acceptance round 2: with the pre-filled label both
    passkeys are called "Passkey". The list says when each one was added and
    whether it was ever used, so "remove the old one" can be carried out."""

    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    now = datetime.now(UTC)
    added = now - timedelta(days=40)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        cdp, authenticator_id = _virtual_authenticator(context, page)
        _old_passkey_on_this_device(instance, cdp, authenticator_id, "Passkey", added)
        instance.storage.update_webauthn_sign_count(OLD_PASSKEY_ID, 3, now - timedelta(days=2))
        _sign_in_and_confirm(page, instance)

        passkeys = page.get_by_role("region", name="Passkeys")
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()  # label stays "Passkey"
        rows = passkeys.get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.nth(0)).to_contain_text("Hinzugefügt " + format_local_datetime(added))
        expect(rows.nth(0)).to_contain_text("Zuletzt benutzt")
        expect(rows.nth(0)).not_to_contain_text("noch nie")
        expect(rows.nth(1)).to_contain_text("Hinzugefügt " + format_local_datetime(now)[:10])
        expect(rows.nth(1)).to_contain_text("Zuletzt benutzt noch nie")
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if output:
            target = Path(output) / f"{width}-{scheme}-7-gleiche-namen.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            passkeys.screenshot(path=target)

        # The first row is the old one: removing it leaves the new one working.
        rows.nth(0).get_by_role("button", name="Entfernen").click()
        expect(passkeys.get_by_role("listitem")).to_have_count(1)
        context.clear_cookies()
        page.goto(instance.url + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        expect(page).to_have_url(re.compile(r"/ui/$"))
        browser.close()


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "handy"])
@pytest.mark.parametrize("scheme", ["light", "dark"], ids=["hell", "dunkel"])
def test_adding_a_passkey_after_the_confirmation_ran_out_says_so_and_leads_back(
    instance: Instance, width: int, scheme: str
) -> None:
    """Card 9F48F785, acceptance round 2: after 5 minutes the server refuses
    the start of the registration. The message names that reason and offers
    the step that helps: confirming the identity again."""

    output = os.environ.get("FLEET_PASSKEY_SCREENSHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        page = context.new_page()
        page.set_default_timeout(20000)
        cdp, authenticator_id = _virtual_authenticator(context, page)
        _old_passkey_on_this_device(
            instance, cdp, authenticator_id, "Passkey", datetime.now(UTC) - timedelta(days=40)
        )
        _sign_in_and_confirm(page, instance)

        cookie = next(c for c in context.cookies() if c["name"] == SESSION_COOKIE_NAME)
        now = datetime.now(UTC)
        valid = get_valid_session(instance.storage, cookie["value"], now)
        assert valid is not None
        instance.storage.mark_ui_reauthenticated(
            instance.user_id, valid.session.id, now - timedelta(minutes=6), valid.user.totp_secret
        )

        passkeys = page.get_by_role("region", name="Passkeys")
        passkeys.get_by_role("button", name="Passkey hinzufügen").click()
        error = passkeys.locator("#webauthn-register-error")
        expect(error).to_contain_text("Die Bestätigung Ihrer Identität ist abgelaufen")
        expect(error).to_contain_text("5 Minuten")
        expect(error).not_to_contain_text("anderes Gerät")
        assert len(instance.storage.list_webauthn_credentials(instance.user_id)) == 1
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if output:
            target = Path(output) / f"{width}-{scheme}-8-bestaetigung-abgelaufen.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            passkeys.screenshot(path=target)

        # The way on: the link in the message opens the confirmation dialog.
        error.get_by_role("link", name="Identität noch einmal bestätigen").click()
        expect(page.get_by_role("dialog")).to_be_visible()
        browser.close()
