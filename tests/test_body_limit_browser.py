"""Card 4E96B34E in Chromium: a form that is too large for the server ends on a
German page with a way back, not on a line of JSON. Set
`FLEET_BODY_LIMIT_SCREENSHOTS` to a directory to keep the pictures."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.test_ui_account_browser import Instance, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_an_oversized_form_ends_on_a_readable_page(
    instance: Instance, width: int, height: int, scheme: str
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": height}, color_scheme=scheme
        ).new_page()
        page.goto(instance.url + "/ui/login")
        # A real form post by the browser, past the fields' own limits.
        with page.expect_navigation():
            page.evaluate(
                """() => {
                    const form = document.querySelector("form");
                    const field = document.createElement("input");
                    field.type = "hidden";
                    field.name = "padding";
                    field.value = "a".repeat(2 * 1024 * 1024);
                    form.appendChild(field);
                    HTMLFormElement.prototype.submit.call(form);
                }"""
            )
        expect(page.get_by_role("alert")).to_contain_text("Die Eingabe ist zu groß.")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        output = os.environ.get("FLEET_BODY_LIMIT_SCREENSHOTS")
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(output) / f"too-large-{scheme}-{width}.png"))
        page.get_by_role("link", name="Zurück").click()
        expect(page.locator("#username")).to_be_visible()
        browser.close()
