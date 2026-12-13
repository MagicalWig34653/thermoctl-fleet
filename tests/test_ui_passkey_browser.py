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

import pyotp
import pytest

from fleet.storage import AdminOutcome, Storage, create_storage
from fleet.ui_auth import hash_password
from tests.conftest import create_ui_user_with_totp
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import BrowserContext, CDPSession, Page, expect, sync_playwright  # noqa: E402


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


def _register_passkey(page: Page, instance: Instance) -> None:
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

    passkeys = page.get_by_role("region", name="Passkeys")
    passkeys.get_by_label("Bezeichnung").fill("Chromium auf diesem Gerät")
    passkeys.get_by_role("button", name="Passkey hinzufügen").click()
    expect(passkeys.get_by_text("Chromium auf diesem Gerät")).to_be_visible()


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
