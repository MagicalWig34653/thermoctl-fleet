"""Card 7B9611F1 in a real browser: a signed-in person confirms with their code
and is accepted or refused. `FLEET_SHOTS=<dir>` also writes the screenshots."""

from __future__ import annotations

import os
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.test_ui_passkey_browser import Instance, _code, _previous_code, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

_SIZES = (("desktop", 1280, 800), ("tablet", 820, 1000), ("phone", 390, 780))


def _shot(page: Page, name: str) -> None:
    directory = os.environ.get("FLEET_SHOTS")
    if not directory:
        return
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)  # type: ignore[arg-type]
        for label, width, height in _SIZES:
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(200)
            page.screenshot(
                path=Path(directory) / f"{name}-{label}-{scheme}.png",
                mask=[page.locator("code.mcp-token")],  # no key in a picture
                mask_color="#9a9a9a",
            )
    page.set_viewport_size({"width": 1100, "height": 800})


def _wrong(secret: str) -> str:
    near = {_code(secret, offset) for offset in (-1, 0, 1)}
    return next(code for code in ("000000", "111111", "222222", "333333") if code not in near)


@pytest.fixture
def signer_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant form posts only with a signer configured; a refused code never
    reaches it."""

    monkeypatch.setenv("FLEET_MAINTENANCE_SIGNER_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("FLEET_MAINTENANCE_SIGNER_TOKEN", secrets.token_urlsafe(24))


def test_confirmations_in_the_browser(
    signer_configured: None,
    instance: Instance,  # noqa: F811
) -> None:
    def confirm(page: Page, value: str) -> None:
        page.goto(instance.url + "/ui/account?confirm=1")
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Passwort", exact=True).fill(instance.password)
        dialog.get_by_label("Code aus der Authenticator-App").fill(value)
        dialog.get_by_role("button", name="Identität bestätigen").click()
        page.wait_for_load_state("load")

    def token(page: Page, value: str) -> None:
        page.goto(instance.url + "/ui/maintenance")
        field = page.locator('form[action$="/maintenance/tokens"] input[name="totp_code"]')
        field.evaluate(
            "e => { let d = e.closest('details');"
            " while (d) { d.open = true; d = d.parentElement.closest('details') } }"
        )
        field.fill(value)
        field.evaluate("e => e.form.requestSubmit()")
        page.wait_for_load_state("load")

    def grant(page: Page, value: str) -> None:
        page.goto(instance.url + "/ui/maintenance")
        form = page.locator("form:has(#grant-reason)")
        form.locator('[name="reason"]').fill("Zigbee-Netz instabil")
        form.locator('[name="totp_code"]').fill(value)
        form.evaluate("f => f.requestSubmit()")
        page.wait_for_load_state("load")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1100, "height": 800})
        page.goto(instance.url + "/ui/login")
        page.locator("#username").fill(instance.username)
        page.locator("#password").fill(instance.password)
        page.locator("#step-next").click()
        page.locator("#totp_code").press_sequentially(_previous_code(instance.totp))
        expect(page).to_have_url(re.compile(r"/ui/$"))

        confirm(page, _wrong(instance.totp))
        expect(page.get_by_text("Der Code stimmt nicht").first).to_be_visible()
        _shot(page, "1-account-wrong")
        used = _code(instance.totp)
        confirm(page, used)
        expect(page.get_by_text("Identität bestätigt.").first).to_be_visible()
        _shot(page, "2-account-accepted")

        token(page, used)
        refused = page.get_by_text("Der Code stimmt nicht oder wurde schon verwendet.").first
        expect(refused).to_be_visible()
        refused.scroll_into_view_if_needed()
        _shot(page, "3-token-used-code")
        token(page, _code(instance.totp, 1))
        expect(refused).to_have_count(0)
        _shot(page, "4-token-accepted")

        # Failed attempts elsewhere lock the account while this session stays open.
        instance.storage.record_ui_login_failure(
            instance.user_id, datetime.now(UTC), 1, 3600, 3600
        )
        time.sleep(30 - time.time() % 30 + 0.5)  # a code not used yet
        confirm(page, _code(instance.totp, 1))
        temporary = page.get_by_text("vorübergehend gesperrt. Versuchen Sie es nach")
        expect(temporary.first).to_be_visible()
        _shot(page, "5-account-locked")

        grant(page, _code(instance.totp, 1))
        locked = page.get_by_text("Keine Freigabe erteilt.").first
        expect(locked).to_be_visible()
        locked.scroll_into_view_if_needed()
        _shot(page, "6-grant-locked")
        browser.close()
