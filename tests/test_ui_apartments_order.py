"""The apartment list is ordered by the colour of the sign it shows: red,
then yellow, then the rest (card 802FC529). The sign also counts open tasks,
so an apartment whose status is "ok" can be red."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fleet.ui_apartments_list import build_apartments_list_view
from fleet.ui_overview import build_overview
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

_TONE_ORDER = {"error": 0, "warn": 1}


def test_red_rows_come_before_yellow_and_green_ones(instance: Instance) -> None:
    overview = build_overview(instance.storage, datetime.now(UTC))
    rows = build_apartments_list_view(
        overview.tiles, overview.inbox, query="", property_filter="", state_filter=""
    ).rows

    # The demo portfolio has "ok" apartments turned red by a full disk.
    assert any(row.status == "ok" and row.tone == "error" for row in rows)
    ranks = [_TONE_ORDER.get(row.tone, 2) for row in rows]
    assert ranks == sorted(ranks), [(row.apartment_id, row.tone) for row in rows]
    # Within one colour the order by trouble stays: a silent apartment first.
    assert rows[0].status == "alarm"


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_both_lists_show_red_rows_on_top(instance: Instance, width: int, scheme: str) -> None:
    sync_api = pytest.importorskip("playwright.sync_api")
    output = os.environ.get("FLEET_ORDER_SCREENSHOTS")
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)
        for name, path in (("apartments", "/ui/apartments"), ("overview", "/ui/?ansicht=liste")):
            page.goto(instance.url + path)
            tones = page.locator("main table tbody tr").evaluate_all(
                "rows => rows.map(r => r.querySelector('.status-cell .badge.error') ? 0"
                " : r.querySelector('.status-cell .badge.warn') ? 1 : 2)"
            )
            assert 0 in tones and 2 in tones, name
            assert tones == sorted(tones), (name, tones)
            if output:
                page.screenshot(
                    path=str(Path(output) / f"{name}-{scheme}-{width}.png"), full_page=True
                )
        browser.close()
