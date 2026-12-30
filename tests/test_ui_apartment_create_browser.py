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


def _expect_line(page: Page, title: str | re.Pattern[str]) -> None:
    """The success line is on the following page and visible without scrolling."""
    line = page.locator(".notice.success")
    expect(line.locator("strong")).to_have_text(title)
    expect(line).to_be_in_viewport(ratio=1)


@pytest.mark.parametrize("width,height", [(1280, 900), (390, 844)])
def test_creating_and_state_change_are_confirmed_on_screen(
    instance: Instance, width: int, height: int
) -> None:
    """Card 71A88215, at desktop and phone size."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": width, "height": height}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        def seen(name: str) -> None:
            output = os.environ.get("FLEET_CREATE_SCREENSHOTS")
            if not output:
                return
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                page.wait_for_timeout(700)  # colour transitions
                page.screenshot(path=str(Path(output) / f"{name}-{scheme}-{width}.png"))
            page.emulate_media(color_scheme="light")

        page.goto(instance.url + "/ui/inventory?bereich=objekte")
        page.locator("summary", has_text="Liegenschaft anlegen").click()
        page.locator("#property_name").fill("Lindenhof 12")
        page.locator("#property_address").fill("Lindenstr. 12, 30159 Hannover")
        page.locator("#property_address").press("Enter")
        _expect_line(page, "Liegenschaft „Lindenhof 12“ angelegt.")
        seen("property")

        page.locator("#apartment-create summary").click()
        page.locator("#apartment_id").fill("linden-a01")
        page.locator("#apartment_property_id").select_option(label="Lindenhof 12")
        page.locator("#apartment_label").fill("EG links")
        page.locator("#apartment_heating_circuits").fill("3")
        page.locator("#apartment-create").get_by_role("button", name="Anlegen").click()
        _expect_line(page, "Wohnung EG links (Lindenhof 12) angelegt.")
        seen("apartment")

        page.goto(instance.url + "/ui/inventory?bereich=basisstationen")
        page.locator("#device_id").fill("sn-neu-1")
        page.locator("#device_model").fill("Raspberry Pi 5")
        page.get_by_role("button", name="Registrieren").click()
        _expect_line(page, "Basisstation sn-neu-1 registriert.")
        seen("device")

        row = page.locator(".inventory-device-row", has_text="sn-neu-1")
        row.locator("select[name=target_state]").select_option("faulty")
        row.locator("input[name=reason]").fill("Kein Strom")
        row.get_by_role("button", name="Zustand ändern").click()
        _expect_line(page, "Basisstation sn-neu-1 steht jetzt auf „Defekt“.")
        seen("state")
        browser.close()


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
        expect(page).to_have_url(re.compile(r"bereich=objekte&created=neu-01#top$"))
        _expect_line(page, re.compile(r"^Wohnung 99 \(.+\) angelegt\.$"))
        _shot(page, "03-created")

        page.goto(instance.url + "/ui/apartments?q=neu-01")
        expect(page.locator("main table tbody tr")).to_have_count(1)
        _shot(page, "04-list-with-new")
        browser.close()
