"""Card 513F9CD2 (HIG findings 1-3) in Chromium: a long property and apartment
name cuts off nothing at 390, 820 and 1280 px. Set `FLEET_LONG_NAME_SCREENSHOTS`
to a directory to keep the pictures."""

from __future__ import annotations

import os
import secrets
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Browser, Page, sync_playwright  # noqa: E402

PROPERTY = "Wohnungsbaugenossenschaft Friedrich-Wilhelm-Raiffeisen, Nordflügel 112a–114c"
APARTMENT = "Dachgeschosswohnung links mit Galerie und Südwestbalkon"
WIDTHS = (390, 820, 1280)

# Hidden columns (a sideways scroll nobody sees) and controls or text that
# reach out of the card around them.
_CUT_OFF = """() => {
  const found = [];
  if (document.documentElement.scrollWidth > window.innerWidth) found.push('page scrolls');
  for (const wrap of document.querySelectorAll('.table-wrap')) {
    if (wrap.scrollWidth > wrap.clientWidth + 1)
      found.push('table hides ' + (wrap.scrollWidth - wrap.clientWidth) + ' px');
  }
  for (const card of document.querySelectorAll('main .panel')) {
    const edge = card.getBoundingClientRect().right;
    for (const node of card.querySelectorAll('*')) {
      if (!node.checkVisibility() || node.closest('.visually-hidden')) continue;
      const over = node.getBoundingClientRect().right - edge;
      if (over > 1) found.push(node.tagName + ' ' + Math.round(over) + ' px out of its card');
    }
  }
  return found;
}"""


def _lengthen_names(instance: Instance) -> None:  # noqa: F811
    storage = instance.storage
    now = datetime.now(UTC)
    first = storage.list_properties()[0]
    storage.update_property(
        first.id, name=PROPERTY, address=first.address, notes=None, ui_username="demo"
    )
    apartment = storage.list_apartments()[0]
    storage.update_apartment(
        apartment.id,
        label=APARTMENT,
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


def _pages(instance: Instance) -> dict[str, str]:  # noqa: F811
    rollout_id = instance.storage.list_rollouts()[0].id
    return {
        "apartments": "/ui/apartments",
        "overview-list": "/ui/?ansicht=liste",
        "rollout": f"/ui/rollouts/{rollout_id}",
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


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_long_names_cut_nothing_off(instance: Instance, scheme: str) -> None:  # noqa: F811
    _lengthen_names(instance)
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
                problems = page.evaluate(_CUT_OFF)
                if problems:
                    found[f"{name} {width}"] = problems[:4]
    assert not found, found
