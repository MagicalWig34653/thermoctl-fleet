"""Card BC234E56 in Chromium: the operator fixes a typo, sees why a used entry
stays, and removes an empty test entry. Set `FLEET_INVENTORY_SCREENSHOTS` to a
directory to keep the pictures."""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from fleet.storage import create_storage
from tests.conftest import assign_device
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


def _shot(page: Page, name: str, widths: tuple[int, ...] = (1280, 390)) -> None:
    output = os.environ.get("FLEET_INVENTORY_SCREENSHOTS")
    if not output:
        return
    for scheme, width in ((s, w) for s in ("light", "dark") for w in widths):
        page.emulate_media(color_scheme=scheme)
        page.set_viewport_size({"width": width, "height": 900})
        page.wait_for_timeout(700)  # the side bar slides out after a resize
        page.screenshot(path=str(Path(output) / f"{name}-{scheme}-{width}.png"), full_page=True)
    page.emulate_media(color_scheme="light")
    page.set_viewport_size({"width": 1280, "height": 900})


def test_fix_a_typo_and_remove_an_empty_test_entry(
    instance: Instance,  # noqa: F811
    tmp_path: Path,
) -> None:
    storage = create_storage(f"sqlite:///{tmp_path / 'fleet.db'}")
    property_id = storage.create_property("Musterstrase 5", "Musterstraße 5, Hannover", None).id
    empty_id = storage.create_property("Testobjekt", "Testweg 1, Hannover", None).id
    rows = (("muster5-eg", "Wohnung EG links"), ("muster5-test", "Testwohnung"))
    for apartment_id, label in rows:
        storage.create_apartment(
            apartment_id,
            property_id=property_id,
            label=label,
            floor="EG",
            orientation=None,
            state="occupied",
            heating_circuits=3,
            pilot_mode=False,
        )
    storage.register_device(
        "BS-0042",
        model="Raspberry Pi 5",
        acquisition_date=date(2026, 9, 1),
        image_version="1",
        watchdog_version="1",
    )
    assign_device(storage, "BS-0042", "muster5-eg")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        def open_list(name: str) -> None:
            page.goto(instance.url + "/ui/inventory")
            page.locator("details.inventory-property", has_text=name).locator("summary").click()

        open_list("Musterstrase 5")
        _shot(page, "01-list-before")
        page.locator("details[open]").get_by_role("link", name="Liegenschaft bearbeiten").click()
        _shot(page, "02-edit-property")
        page.locator("#name").fill("Musterstraße 5")
        page.get_by_role("button", name="Speichern").click()
        expect(page.get_by_text("Änderungen an „Musterstraße 5“ gespeichert.")).to_be_visible()
        _shot(page, "03-saved")

        page.goto(instance.url + "/ui/inventory/apartments/muster5-eg/edit")
        _shot(page, "04-edit-apartment")
        page.get_by_role("link", name="Wohnung entfernen").click()
        expect(page.get_by_role("alert")).to_contain_text("BS-0042")
        _shot(page, "05-blocked-apartment")
        page.goto(f"{instance.url}/ui/inventory/properties/{property_id}/remove")
        expect(page.get_by_role("alert")).to_contain_text("Testwohnung")
        _shot(page, "06-blocked-property")

        open_list("Musterstraße 5")
        row = page.locator("li.inventory-apartment-row", has_text="Testwohnung")
        row.get_by_role("link", name="Bearbeiten").click()
        page.get_by_role("link", name="Wohnung entfernen").click()
        _shot(page, "07-confirm", (1280, 820, 390))
        page.get_by_role("button", name="Wohnung endgültig entfernen").click()
        expect(page.get_by_text("Die Wohnung wurde entfernt.")).to_be_visible()
        page.locator("details.inventory-property", has_text="Musterstraße 5").locator(
            "summary"
        ).click()
        expect(page.get_by_text("Testwohnung")).to_have_count(0)
        _shot(page, "08-removed")

        def back_shows_a_plain_page(name: str) -> None:
            page.go_back()
            expect(page.get_by_role("heading", name="Diese Seite gibt es nicht.")).to_be_visible()
            _shot(page, name)

        page.goto(instance.url + "/ui/inventory/apartments/muster5-eg/edit")
        page.goto(f"{instance.url}/ui/inventory/properties/{empty_id}/remove")
        page.get_by_role("button", name="Liegenschaft endgültig entfernen").click()
        expect(page.get_by_text("Die Liegenschaft wurde entfernt.")).to_be_visible()
        back_shows_a_plain_page("10-back-after-property")
        storage.create_apartment(
            "muster5-test2",
            property_id=property_id,
            label="Testwohnung 2",
            floor="EG",
            orientation=None,
            state="occupied",
            heating_circuits=3,
            pilot_mode=False,
        )
        page.goto(instance.url + "/ui/inventory/apartments/muster5-test2/remove")
        page.get_by_role("button", name="Wohnung endgültig entfernen").click()
        expect(page.get_by_text("Die Wohnung wurde entfernt.")).to_be_visible()
        back_shows_a_plain_page("09-back-after-apartment")
        browser.close()


def test_create_apartment_explains_wrong_input_and_keeps_the_form(
    instance: Instance,  # noqa: F811
    tmp_path: Path,
) -> None:
    storage = create_storage(f"sqlite:///{tmp_path / 'fleet.db'}")
    property_id = storage.create_property("Lindenhof", "Lindenweg 4, Hannover", None).id
    storage.create_apartment(
        "lindenhof-02",
        property_id=property_id,
        label="Wohnung 02",
        floor="1. OG",
        orientation=None,
        state="occupied",
        heating_circuits=3,
        pilot_mode=False,
    )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.set_default_timeout(20000)
        console: list[str] = []
        _login(page, instance.url, instance.username, instance.password, instance.totp)
        page.on("console", lambda m: console.append(m.text) if m.type == "error" else None)

        page.goto(instance.url + "/ui/inventory")
        card = page.locator("details.inventory-create--apartment")
        card.locator("summary").click()
        field = page.locator("#apartment_id")
        for wrong in ("Wohnung 3", "-a", "a-"):
            field.fill(wrong)
            assert field.evaluate("e => e.validity.patternMismatch"), wrong
        for right in ("a", "lindenhof-03"):
            field.fill(right)
            assert field.evaluate("e => e.validity.valid"), right
        assert console == []

        entered = {
            "#apartment_id": "lindenhof-02",
            "#apartment_label": "Dachgeschoss links",
            "#apartment_floor": "2. OG",
            "#apartment_orientation": "Süd",
            "#apartment_heating_circuits": "4",
        }
        for selector, value in entered.items():
            page.locator(selector).fill(value)
        page.locator("#apartment_property_id").select_option(label="Lindenhof")
        page.get_by_role("button", name="Anlegen").click()

        expect(page.get_by_role("alert")).to_contain_text("Diese Wohnungs-ID ist schon vergeben.")
        expect(page.get_by_role("alert")).to_be_in_viewport()
        for selector, value in entered.items():
            expect(page.locator(selector)).to_have_value(value)
        expect(page.locator("#apartment_property_id")).to_have_value(str(property_id))
        hint = page.get_by_role("alert").bounding_box()
        label = page.locator('label[for="apartment_id"]').bounding_box()
        assert hint and label
        assert label["y"] - (hint["y"] + hint["height"]) >= 8, "hint sticks to the first field"
        _shot(page, "20-create-rejected")
        # Chromium reports the expected 400 itself; anything else is a fault.
        assert [m for m in console if "400 (Bad Request)" not in m] == []

        page.locator("#apartment_id").fill("lindenhof-03")
        page.get_by_role("button", name="Anlegen").click()
        page.locator("details.inventory-property", has_text="Lindenhof").locator(
            "summary"
        ).click()
        expect(page.locator(".notice.success")).to_contain_text("angelegt.")
        expect(page.get_by_role("link", name="Dachgeschoss links")).to_be_visible()
        browser.close()
