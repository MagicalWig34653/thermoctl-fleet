"""Card 310AB986 end to end: an agent creates a property with an apartment over MCP
(real HTTP against a running server), and the operator sees both in Chromium. Set
`FLEET_MCP_CREATE_SCREENSHOTS` to a directory to keep the pictures."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from fleet.maintenance import MaintenanceStore
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_MCP_CREATE_SCREENSHOTS")
    if not output:
        return
    for scheme, width in ((s, w) for s in ("light", "dark") for w in (1280, 390)):
        page.emulate_media(color_scheme=scheme)
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(700)  # the side bar slides out after a resize
        page.screenshot(path=str(Path(output) / f"{name}-{scheme}-{width}.png"), full_page=True)
    page.emulate_media(color_scheme="light")
    page.set_viewport_size({"width": 1280, "height": 900})


def _mark(page: Page, selector: str, text: str) -> None:
    """Frames what the agent created, so the pictures show it at a glance."""
    page.locator(selector).filter(has_text=text).last.evaluate(
        "element => element.style.outline = '3px solid #e8590c'"
    )


def _send(url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = httpx.post(
        url + "/mcp/maintenance",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()["result"]  # type: ignore[no-any-return]


def _call(url: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = _send(url, token, tool, arguments)
    assert not result["isError"], result
    return result["structuredContent"]  # type: ignore[no-any-return]


def test_agent_creates_over_mcp_and_the_operator_sees_both(instance: Instance) -> None:
    token, _ = MaintenanceStore(instance.storage).create_token(instance.user_id, datetime.now(UTC))
    property_id = _call(
        instance.url,
        token,
        "create_property",
        {"name": "Lindenhof 12", "address": "Lindenstr. 12, 30159 Hannover"},
    )["property"]
    _call(
        instance.url,
        token,
        "create_apartment",
        {
            "apartment": "linden12-a01",
            "property": property_id,
            "label": "Wohnung 1, EG links",
            "floor": "EG",
            "heating_circuits": 3,
        },
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        page.goto(instance.url + "/ui/inventory?bereich=objekte")
        expect(page.locator("main")).to_contain_text("Lindenhof 12")
        expect(page.locator("main")).to_contain_text("Wohnung 1, EG links")
        _mark(page, "main strong, main h3, main b, main a, main div", "Lindenhof 12")
        _shot(page, "01-inventory")

        page.goto(instance.url + "/ui/apartments?q=linden12-a01")
        expect(page.locator("main table tbody tr")).to_have_count(1)
        _mark(page, "main table tbody tr", "Wohnung 1, EG links")
        _shot(page, "02-apartments")
        browser.close()


def test_agent_update_with_invalid_characters_is_refused(instance: Instance) -> None:
    """Card 919330BE: over real HTTP the refusal comes back and the page keeps the old name."""
    token, _ = MaintenanceStore(instance.storage).create_token(instance.user_id, datetime.now(UTC))
    property_id = _call(
        instance.url,
        token,
        "create_property",
        {"name": "Lindenhof 12", "address": "Lindenstr. 12, 30159 Hannover"},
    )["property"]
    _call(
        instance.url,
        token,
        "create_apartment",
        {
            "apartment": "linden12-a01",
            "property": property_id,
            "label": "Wohnung 1, EG links",
            "heating_circuits": 3,
        },
    )

    answers = []
    for tool, arguments in (
        ("update_property", {"property": property_id, "name": "Linden\x00hof"}),
        ("update_apartment", {"apartment": "linden12-a01", "label": "a\x00b", "reason": "Test"}),
    ):
        result = _send(instance.url, token, tool, arguments)
        assert result["isError"], result
        answers.append(result["structuredContent"]["error"])
    assert answers == ["name: Text erwartet.", "label: Text erwartet."]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)
        # One row shows both names the assistant tried to change.
        page.goto(instance.url + "/ui/apartments?q=linden12-a01")
        row = page.locator("main table tbody tr")
        expect(row).to_have_count(1)
        expect(row).to_contain_text("Wohnung 1, EG links")
        expect(row).to_contain_text("Lindenhof 12")
        # Test annotation on the picture only: what the assistant was told.
        page.locator("main").evaluate(
            """(main, text) => {
                const note = document.createElement('div');
                note.textContent = text;
                note.style.cssText =
                    'border:3px solid #e8590c;padding:12px;margin-bottom:16px;font-weight:600';
                main.prepend(note);
            }""",
            "Hier prüfen (Testhinweis): Der Assistent wollte beide Namen mit ungültigen Zeichen "
            f"ändern. Antwort: „{answers[0]}“ und „{answers[1]}“ "
            "Wohnung und Liegenschaft unten heißen wie vorher.",
        )
        _shot(page, "03-update-refused")
        browser.close()
