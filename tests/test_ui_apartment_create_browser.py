"""Cards D2FDE3E7 and 39D6CA43 in Chromium: the operator opens the apartment
list, is told what is wrong with a new apartment, and creates it. Set
`FLEET_CREATE_SCREENSHOTS` to a directory to keep the pictures."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_CREATE_SCREENSHOTS")
    if not output:
        return
    for scheme, width in ((s, w) for s in ("light", "dark") for w in (1280, 390)):
        page.emulate_media(color_scheme=scheme)
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(700)  # the side bar slides out after a resize
        page.screenshot(path=str(Path(output) / f"{name}-{scheme}-{width}.png"), full_page=True)
    page.emulate_media(color_scheme="light")
    page.set_viewport_size({"width": 1280, "height": 900})


def test_open_the_list_and_create_an_apartment(instance: Instance) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        page.goto(instance.url + "/ui/apartments")
        expect(page.locator("main table tbody tr").first).to_be_visible()
        _shot(page, "01-list")

        page.goto(instance.url + "/ui/inventory")
        page.get_by_text("Wohnung anlegen").first.click()
        page.locator("#apartment_id").fill("neu-01")
        page.locator("#apartment_label").fill("Wohnung 99 " + "x" * 260)
        page.locator("#apartment_heating_circuits").fill("3")
        form = page.locator("#apartment-create")
        form.get_by_role("button", name="Anlegen").click()
        expect(form.get_by_role("alert")).to_have_text(
            "Bezeichnung darf höchstens 255 Zeichen lang sein."
        )
        _shot(page, "02-rejected")

        page.locator("#apartment_label").fill("Wohnung 99")
        form.get_by_role("button", name="Anlegen").click()
        # The browser keeps the form action's fragment across the redirect.
        expect(page).to_have_url(re.compile(r"/ui/inventory\?bereich=objekte(#apartment-create)?$"))
        _shot(page, "03-created")

        page.goto(instance.url + "/ui/apartments?q=neu-01")
        expect(page.locator("main table tbody tr")).to_have_count(1)
        _shot(page, "04-list-with-new")
        browser.close()
