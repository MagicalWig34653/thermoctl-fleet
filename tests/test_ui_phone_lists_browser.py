"""Cards 34C6CC09 and 694BFB0E in Chromium at 390 px: every list shows each card
with the same layout, and "Benutzer und Rollen" names its values. Set
`FLEET_LIST_SCREENSHOTS` to a directory to keep the pictures."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fleet.ui_users import create_invitation
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, Playwright, sync_playwright  # noqa: E402

# Layout of every card per table body, plus the generated label of each value.
_CARDS = """() => [...document.querySelectorAll('.table-wrap tbody')].map(body =>
  [...body.rows].filter(row => !row.querySelector('td.empty')).map(row => ({
    layout: ['display', 'gridTemplateColumns', 'paddingLeft', 'paddingTop']
      .map(name => name + '=' + (name === 'gridTemplateColumns'
        ? getComputedStyle(row)[name].split(' ').length
        : getComputedStyle(row)[name])).join(';'),
    labels: [...row.cells].map(cell => getComputedStyle(cell, '::before').content),
  })))"""


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_LIST_SCREENSHOTS")
    if output:
        demo._shoot_full_page(page, Path(output) / f"{name}.png", 390)
        page.set_viewport_size({"width": 390, "height": 900})


def _phone(playwright: Playwright, scheme: str, instance: Instance) -> Page:  # noqa: F811
    page = (
        playwright.chromium.launch()
        .new_context(viewport={"width": 390, "height": 900}, color_scheme=scheme)
        .new_page()
    )
    page.set_default_timeout(20000)
    _login(page, instance.url, instance.username, instance.password, instance.totp)
    return page


def _invite(instance: Instance) -> None:  # noqa: F811
    storage = instance.storage
    role = next(role for role in storage.list_ui_roles() if role.name == "Lesen")
    for name in ("jonas", "petra"):
        create_invitation(storage, name, role.id, None, datetime.now(UTC))


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_card_of_a_list_has_the_same_layout_on_a_phone(
    instance: Instance,  # noqa: F811
    scheme: str,
) -> None:
    _invite(instance)
    rollout_id = instance.storage.list_rollouts()[0].id
    pages = {
        "users": "/ui/users",
        "external": "/ui/external",
        "external-backups": "/ui/external/1/backups",
        "rollout": f"/ui/rollouts/{rollout_id}",
        "rollouts": "/ui/rollouts",
        "apartments": "/ui/apartments",
        "maintenance": "/ui/maintenance",
        "signal": "/ui/funk",
        "overview-list": "/ui/?ansicht=liste",
    }
    with sync_playwright() as playwright:
        page = _phone(playwright, scheme, instance)
        uneven: set[str] = set()
        for name, path in pages.items():
            page.goto(instance.url + path)
            _shot(page, f"{name}-{scheme}")
            for cards in page.evaluate(_CARDS):
                if len({card["layout"] for card in cards}) > 1:
                    uneven.add(name)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name
        assert not uneven, sorted(uneven)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_users_and_roles_name_their_values_on_a_phone(
    instance: Instance,  # noqa: F811
    scheme: str,
) -> None:
    _invite(instance)
    with sync_playwright() as playwright:
        page = _phone(playwright, scheme, instance)
        page.goto(instance.url + "/ui/users")
        accounts, invitations, roles = page.evaluate(_CARDS)
        for cards, names in (
            (accounts, ["Benutzername", "Rolle", "Status", "Aktionen"]),
            (invitations, ["Benutzername", "Rolle", "Gültig bis", "Aktionen"]),
            (roles, ["Rolle", "Darf", "Konten", "Aktionen"]),
        ):
            assert cards
            for card in cards:
                assert card["labels"] == [f'"{name}: "' for name in names]


def test_rollout_cards_name_the_position_on_a_phone(instance: Instance) -> None:  # noqa: F811
    rollout_id = instance.storage.list_rollouts()[0].id
    with sync_playwright() as playwright:
        page = _phone(playwright, "light", instance)
        page.goto(f"{instance.url}/ui/rollouts/{rollout_id}")
        (cards,) = page.evaluate(_CARDS)
        assert cards
        for card in cards:
            assert card["labels"][0] == '"Position: "'
