"""Card 93E655F3 in Chromium: real server, demo data, desktop and phone, light
and dark. Set `FLEET_CALM_SCREENSHOTS` to a directory to keep the pictures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

FAULT_APARTMENT = "lindenstr12-w06"  # demo data: one open sensor fault


def _shot(page: Page, name: str, width: int) -> None:
    output = os.environ.get("FLEET_CALM_SCREENSHOTS")
    if output:
        demo._shoot_full_page(page, Path(output) / f"{name}.png", width)
        page.set_viewport_size({"width": width, "height": 900})


def _box(page: Page, selector: str) -> dict[str, float]:
    box = page.locator(selector).first.bounding_box()
    assert box is not None, selector
    return box


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_overview_and_apartment_are_calm(
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        page.goto(instance.url + "/ui/")
        _shot(page, f"overview-{scheme}-{width}", width)
        expect(page.locator(".metric-number")).to_have_count(3)
        expect(page.get_by_text("Handlungsbedarf")).to_have_count(0)
        cards = page.locator(".issues .issue")
        expect(cards).to_have_count(3)
        for index in range(3):
            box = cards.nth(index).bounding_box()
            assert box is not None and box["height"] <= 180, box
        if width == 1280:  # three figures fill one row
            tops = {
                page.locator(".metric-number").nth(i).bounding_box()["y"]  # type: ignore[index]
                for i in range(3)
            }
            assert len(tops) == 1, tops
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

        page.goto(f"{instance.url}/ui/apartments/{FAULT_APARTMENT}")
        _shot(page, f"apartment-{scheme}-{width}", width)
        expect(page.locator(".notice.error")).to_have_count(0)
        expect(page.get_by_text("Was tun?")).to_be_visible()
        expect(page.get_by_role("button", name="Quittieren")).to_be_visible()
        # No "Keine Alarme" line beside an open fault (card 69D05838).
        expect(page.locator("section[aria-labelledby=alarms-heading]")).to_have_count(0)
        faults = _box(page, "section[aria-labelledby=faults-heading]")
        history = _box(page, "section[aria-labelledby=history-heading]")
        if width == 390:  # without the box, the open fault comes first on a phone
            assert faults["y"] < history["y"]
        else:
            assert history["x"] < faults["x"] and history["y"] == faults["y"]
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
