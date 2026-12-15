"""No browser test may open mail, phone or SMS apps (rulebook E2E-SYSTEMPROTOKOLLE)."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402


@pytest.mark.parametrize("opener", ["new_page", "new_context"])
def test_a_click_on_a_system_link_is_stopped_and_recorded(
    system_links: list[str], opener: str
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        opened = getattr(browser, opener)()
        page = opened if opener == "new_page" else opened.new_page()
        page.goto("data:text/html," '<a href="mailto:a@b.de">m</a><a href="tel:+491">t</a>')
        page.click("text=m")
        page.click("text=t")
        page.wait_for_timeout(200)
        browser.close()
    assert system_links == ["SYSTEM-LINK mailto:a@b.de", "SYSTEM-LINK tel:+491"]
    system_links.clear()  # wanted here; any other test fails in the fixture
