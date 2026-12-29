"""Card 513F9CD2 (HIG findings 1-3) in Chromium: a long property and apartment
name cuts off nothing from a phone to a computer, also where the menu leaves
little room and when one word is longer than any column. Set `FLEET_LONG_NAME_SCREENSHOTS`
to a directory to keep the pictures."""

from __future__ import annotations

import os
import secrets
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fleet.maintenance import MaintenanceStore
from fleet.maintenance_signer import sign_grant
from protocol.maintenance import MaintenanceGrant, SignedGrant
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Browser, Page, sync_playwright  # noqa: E402

PROPERTY = "Wohnungsbaugenossenschaft Friedrich-Wilhelm-Raiffeisen, Nordflügel 112a–114c"
APARTMENT = "Dachgeschosswohnung links mit Galerie und Südwestbalkon"
# One word each that no column can hold: these may break, but nothing may hide.
LONG_PROPERTY = "Gemeinnützige Wohnungsbaugenossenschaftsverwaltungsgesellschaft"
LONG_APARTMENT = "Erdgeschosshinterhauseinliegerwohnung"
# 651/820: tablet without the menu; 1024/1100: the menu beside the content.
WIDTHS = (320, 390, 651, 820, 1024, 1100, 1280)

# Hidden columns (a sideways scroll nobody sees) and controls or text that
# reach out of the card around them.
# Linux and Windows fonts run wider than the Mac ones; set through the DOM, as
# the content security policy allows. The extra spacing leaves room to spare.
_WIDE_FONT = """() => document.querySelectorAll('body *').forEach(node => {
    node.style.fontFamily = 'Verdana, "DejaVu Sans", sans-serif';
    node.style.letterSpacing = '0.3px';
})"""

_CUT_OFF = """() => {
  const found = [];
  if (document.documentElement.scrollWidth > window.innerWidth) found.push('page scrolls');
  for (const wrap of document.querySelectorAll('.table-wrap')) {
    if (wrap.scrollWidth > wrap.clientWidth + 1)
      found.push('table hides ' + (wrap.scrollWidth - wrap.clientWidth) + ' px');
  }
  for (const card of document.querySelectorAll('main .panel, main .building')) {
    const edge = card.getBoundingClientRect().right;
    for (const node of card.querySelectorAll('*')) {
      if (!node.checkVisibility() || node.closest('.visually-hidden')) continue;
      const over = node.getBoundingClientRect().right - edge;
      if (over > 1) found.push(node.tagName + ' ' + Math.round(over) + ' px out of its card');
    }
  }
  // A heading is not clipped or slid under the picture beside it.
  for (const title of document.querySelectorAll('.building-heading h3')) {
    const icon = title.closest('.building-heading').lastElementChild.getBoundingClientRect();
    if (title.scrollWidth > title.clientWidth + 1) found.push('building name clipped');
    if (icon.width && title.getBoundingClientRect().right > icon.left + 1)
      found.push('building name under icon');
  }
  // An ordinary word of a name stays whole: it sits on one line.
  // Words of more than 30 letters (15 on the narrowest phone) may break.
  const walker = document.createTreeWalker(document.querySelector('main'), NodeFilter.SHOW_TEXT);
  for (let node; (node = walker.nextNode()); ) {
    const box = node.parentElement;
    if (!box.closest('table, .cell-label') || !box.checkVisibility()) continue;
    for (const word of node.data.matchAll(/[A-Za-zÄÖÜäöüß]{2,}/g)) {
      const range = document.createRange();
      range.setStart(node, word.index);
      range.setEnd(node, word.index + word[0].length);
      const longest = window.innerWidth < 390 ? 15 : 30;
      const lines = word[0].length > longest ? 1 : range.getClientRects().length;
      if (lines > 1) found.push('word broken: ' + word[0]);
    }
  }
  return found;
}"""


class _Signer:
    def sign(self, grant: MaintenanceGrant) -> SignedGrant:
        return sign_grant(Ed25519PrivateKey.generate(), grant)


def _lengthen_names(
    instance: Instance,  # noqa: F811
    property_name: str = PROPERTY,
    label: str = APARTMENT,
) -> None:
    storage = instance.storage
    now = datetime.now(UTC)
    first = storage.list_properties()[0]
    storage.update_property(
        first.id, name=property_name, address=first.address, notes=None, ui_username="demo"
    )
    apartment = storage.list_apartments()[0]
    storage.update_apartment(
        apartment.id,
        label=label,
        floor=apartment.floor,
        orientation=apartment.orientation,
        heating_circuits=apartment.heating_circuits,
        state=apartment.state,
        pilot_mode=apartment.pilot_mode,
        ui_username="demo",
        reason="Test",
    )
    # A device waiting for its confirmation, for the "Bestätigen" page.
    storage.register_device(
        "sn-waiting",
        model="Raspberry Pi 5",
        acquisition_date=date(2026, 1, 1),
        image_version="1",
        watchdog_version="1",
    )
    code = storage.prepare_device(
        "sn-waiting", ui_username="demo", confirmed_reset=False, now=now
    )
    assert storage.record_device_report(code, "pubkey-waiting", secrets.token_hex(4), now)
    # An active grant, so the maintenance table shows the long name too.
    MaintenanceStore(storage).create_grant(
        _Signer(),
        apartment_id=apartment.id,
        user_id=instance.user_id,
        username=instance.username,
        reason="Heizkreis im Dachgeschoss wird nicht warm, bitte Ventile und Fühler prüfen",
        hours=2,
        now=now,
    )


def _pages(instance: Instance) -> dict[str, str]:  # noqa: F811
    rollout_id = instance.storage.list_rollouts()[0].id
    return {
        "overview": "/ui/",
        "apartments": "/ui/apartments",
        "overview-list": "/ui/?ansicht=liste",
        "rollout": f"/ui/rollouts/{rollout_id}",
        "rollout-list": "/ui/rollouts",
        "confirm": "/ui/inventory/devices/confirm",
        "maintenance": "/ui/maintenance",
    }


def _open(browser: Browser, instance: Instance, width: int, scheme: str) -> Page:  # noqa: F811
    page = browser.new_context(
        viewport={"width": width, "height": 900}, color_scheme=scheme
    ).new_page()
    page.set_default_timeout(20000)
    _login(page, instance.url, instance.username, instance.password, instance.totp)
    return page


@pytest.mark.parametrize(
    ("scheme", "property_name", "label"),
    [
        ("light", PROPERTY, APARTMENT),
        ("dark", PROPERTY, APARTMENT),
        ("light", LONG_PROPERTY, LONG_APARTMENT),
    ],
    ids=["light", "dark", "very-long-words"],
)
def test_long_names_cut_nothing_off(
    instance: Instance,  # noqa: F811
    scheme: str,
    property_name: str,
    label: str,
) -> None:
    _lengthen_names(instance, property_name, label)
    output = os.environ.get("FLEET_LONG_NAME_SCREENSHOTS")
    found: dict[str, list[str]] = {}
    with sync_playwright() as playwright:
        page = _open(playwright.chromium.launch(), instance, WIDTHS[0], scheme)
        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": 900})
            for name, path in _pages(instance).items():
                page.goto(instance.url + path)
                if output:
                    page.screenshot(
                        path=Path(output) / f"{name}-{width}-{scheme}.png", full_page=True
                    )
                for font in ("", " wide font"):
                    if font:
                        page.evaluate(_WIDE_FONT)
                    problems = page.evaluate(_CUT_OFF)
                    if problems:
                        found[f"{name} {width}{font}"] = problems[:4]
    assert not found, found


def test_the_wrapping_rules_leave_other_layouts_alone(instance: Instance) -> None:  # noqa: F811
    with sync_playwright() as playwright:
        page = _open(playwright.chromium.launch(), instance, 1280, "light")
        page.goto(instance.url + "/ui/settings")
        columns = page.eval_on_selector(
            ".settings-fields", "node => getComputedStyle(node).gridTemplateColumns"
        )
        assert len(columns.split()) == 2, columns  # still side by side on a computer
        page.set_viewport_size({"width": 390, "height": 900})
        page.goto(instance.url + "/ui/apartments")
        padding = page.eval_on_selector_all(
            ".apartment-table tbody tr:first-child td",
            "cells => cells.map(node => getComputedStyle(node).paddingLeft)",
        )
        assert set(padding) == {"0px"}, padding  # the phone card stays aligned
