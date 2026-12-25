"""Card 93C781DB in Chromium (desktop, tablet, phone): deleting an unused role asks
first, confirms the deletion, and keeps its distance from "Bearbeiten". Set
`FLEET_ROLE_SCREENSHOTS` to a directory to keep the pictures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fleet.permissions import Permission
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


def _output() -> str | None:
    output = os.environ.get("FLEET_ROLE_SCREENSHOTS")
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
    return output


def _shot(page: Page, name: str) -> None:
    output = _output()
    if output:
        page.locator("section[aria-labelledby=roles-heading]").screenshot(
            path=str(Path(output) / f"{name}.png")
        )


def _page_shot(page: Page, name: str) -> None:
    output = _output()
    if output:
        page.screenshot(path=str(Path(output) / f"{name}.png"))


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 820, 390], ids=["desktop", "tablet", "phone"])
def test_deleting_a_role_asks_first_and_confirms(
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
) -> None:
    storage = instance.storage
    spare = storage.create_ui_role("Aushilfe", {Permission.VIEW}).id
    with sync_playwright() as playwright:
        page = (
            playwright.chromium.launch()
            .new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
            .new_page()
        )
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)
        page.goto(instance.url + "/ui/users")
        card = page.locator("section[aria-labelledby=roles-heading] tbody tr").filter(
            has_text="Aushilfe"
        )
        _shot(page, f"roles-{width}-{scheme}")
        # hovering may scroll the page, so it comes before any position is measured
        card.get_by_role("link", name="Bearbeiten").hover()
        neutral_hover = card.get_by_role("link", name="Bearbeiten").evaluate(
            "node => getComputedStyle(node).backgroundColor"
        )
        edit = card.get_by_role("link", name="Bearbeiten").bounding_box()
        delete = card.locator("summary, button").filter(has_text="Löschen").first.bounding_box()
        assert edit is not None and delete is not None
        below = delete["y"] - (edit["y"] + edit["height"])
        beside = delete["x"] - (edit["x"] + edit["width"])
        assert max(below, beside) >= 12
        assert delete["height"] >= 28

        summary = card.locator("summary")
        closed = summary.bounding_box()
        summary.click()
        confirm = card.get_by_role("button", name="Endgültig löschen")
        expect(confirm).to_be_visible()
        opened = summary.bounding_box()
        assert closed is not None and opened is not None
        # the card may move on a narrow table, the button stays next to "Bearbeiten"
        edit_open = card.get_by_role("link", name="Bearbeiten").bounding_box()
        assert edit_open is not None
        assert abs((opened["y"] - edit_open["y"]) - (closed["y"] - edit["y"])) < 2
        expect(summary).to_have_text("Abbrechen", use_inner_text=True)
        # "Abbrechen" is the harmless choice: no danger colour, not even under the pointer
        summary.hover()
        expect(summary).to_have_css("background-color", neutral_hover)
        summary.click()
        expect(confirm).to_be_hidden()
        expect(summary).to_have_text("Löschen", use_inner_text=True)
        summary.click()
        expect(card).to_contain_text("Die Rolle „Aushilfe“ wird endgültig gelöscht.")
        assert storage.get_ui_role(spare) is not None
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert page.locator("section[aria-labelledby=roles-heading] .table-wrap").evaluate(
            "node => node.scrollWidth <= node.clientWidth"
        )
        summary.hover()
        _shot(page, f"roles-asking-{width}-{scheme}")

        confirm.click()
        expect(page.get_by_role("status")).to_have_text("Rolle gelöscht.")
        expect(page.get_by_role("status")).to_be_in_viewport()
        assert storage.get_ui_role(spare) is None
        _page_shot(page, f"roles-deleted-{width}-{scheme}")
