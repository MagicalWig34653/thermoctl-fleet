"""Card DAAB0A00 in Chromium: real app, the operator's own walk through it."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from fleet.storage import Storage
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tests.test_ui_device_registration import _prepare_and_report
from tests.test_ui_overview import _make_heartbeat
from tests.test_ui_rollout import _desired_state

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

APARTMENT = "wohnung-3b"
LABEL = "3. OG links"


def _seed(storage: Storage) -> str:
    """Invented data on top of the demo house; returns the rollout id."""

    property_ = storage.create_property("Lindenhaus", "Lindenstraße 4")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label=LABEL,
        floor="3. OG",
        orientation="links",
        heating_circuits=2,
        state="occupied",
        pilot_mode=False,
    )
    for device_id in ("sn-1024", "sn-0007", "sn-0815"):
        storage.register_device(
            device_id,
            model="Raspberry Pi 5",
            acquisition_date=date(2026, 3, 2),
            image_version="2026.3",
            watchdog_version="0.1.0",
        )
    storage.change_device_state(
        "sn-0007",
        target_state="decommissioned",
        ui_username="mara",
        reason="Wasserschaden",
        now=datetime.now(UTC),
    )
    _prepare_and_report(storage, "sn-1024")
    storage.create_desired_state_revision(
        APARTMENT, _desired_state(), ui_username="mara", reason="Start", now=datetime.now(UTC)
    )
    rollout = storage.create_rollout(
        service="thermoctl",
        version="1.1",
        digest="sha256:" + "a" * 64,
        apartment_ids=[APARTMENT],
        stagger_hours=48.0,
        timeout_hours=2.0,
        ui_username="mara",
        reason="Sicherheitsupdate",
        test_apartment_id=APARTMENT,
        now=datetime.now(UTC),
    )
    storage.mark_rollout_apartment_timed_out(rollout.id, APARTMENT, datetime.now(UTC))
    return rollout.id


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_CHECKLIST_SCREENSHOTS")
    if output:
        page.screenshot(path=str(Path(output) / f"{name}.png"))


def _fits(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_assign_remove_and_open_a_rollout(
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
) -> None:
    suffix = f"{scheme}-{width}"
    rollout_id = _seed(instance.storage)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 844}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        def done(name: str, text: str) -> None:
            line = page.locator(".notice.success")
            expect(line).to_contain_text(text)
            expect(line).to_be_in_viewport()
            _fits(page)
            _shot(page, f"{name}-{suffix}")

        page.goto(instance.url + "/ui/inventory/devices/confirm")
        form = page.locator("article", has_text="sn-1024")
        form.locator("select[name=apartment_id]").select_option(APARTMENT)
        form.get_by_label("Bestätigungscode").fill("falsch")
        form.locator("input[name=reason]").fill("Erstinstallation")
        form.get_by_role("button", name="Bestätigen und zuweisen").click()
        error = page.get_by_role("alert")
        expect(error).to_have_text("Falscher Bestätigungscode.")
        # Recognisable as an error: its own box in the warning colours.
        expect(error).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
        expect(error).to_have_css("border-top-style", "solid")
        _fits(page)
        _shot(page, f"wrong-code-{suffix}")
        # Only the code is typed again: apartment and reason are still there.
        select = form.locator("select[name=apartment_id]")
        expect(select).to_have_value(APARTMENT)
        expect(form.locator("input[name=reason]")).to_have_value("Erstinstallation")
        select.scroll_into_view_if_needed()
        _shot(page, f"wrong-code-kept-{suffix}")
        # Shown as a list box: an open native drop-down is not in screenshots.
        select.evaluate(
            "e => { e.size = 8; e.options[e.selectedIndex].scrollIntoView({block: 'center'}) }"
        )
        _shot(page, f"choice-{suffix}")
        select.evaluate("e => { e.size = 0 }")
        form.get_by_label("Bestätigungscode").fill("verif-abc")
        form.get_by_role("button", name="Bestätigen und zuweisen").click()
        done("assigned", f"der Wohnung {LABEL} (Lindenhaus) zugeordnet")

        # Silent, then back before the alarm loop ran: no "Meldet sich nicht".
        now = datetime.now(UTC)
        instance.storage.raise_alarm(
            APARTMENT, "not_reporting", "high", now - timedelta(minutes=5)
        )
        instance.storage.save_heartbeat(
            APARTMENT, _make_heartbeat(APARTMENT, sent_at=now), now
        )
        page.goto(f"{instance.url}/ui/apartments/{APARTMENT}")
        expect(page.get_by_text("Letzter Kontakt").first).to_be_visible()
        expect(page.locator(".badge", has_text="Meldet sich nicht")).to_have_count(0)
        _fits(page)
        _shot(page, f"back-online-{suffix}")

        page.goto(f"{instance.url}/ui/inventory/apartments/{APARTMENT}/edit")
        page.get_by_label("Grund").fill("Angaben geprüft")
        page.get_by_role("button", name="Speichern").click()
        done("saved", f"Änderungen an der Wohnung {LABEL} (Lindenhaus) gespeichert.")

        page.goto(f"{instance.url}/ui/inventory/apartments/{APARTMENT}/replace-device")
        page.get_by_label("Grund").fill("Gerät wird getauscht")
        _shot(page, f"replace-{suffix}")
        page.locator("form.ui-form button[type=submit]").click()
        done("removed", f"aus der Wohnung {LABEL} (Lindenhaus) ausgebaut")

        page.goto(instance.url + "/ui/inventory?bereich=basisstationen")
        expect(page.get_by_text("sn-0815").first).to_be_visible()
        expect(page.get_by_text("sn-0007")).to_have_count(0)
        _fits(page)
        _shot(page, f"stock-{suffix}")
        filters = page.get_by_role("navigation", name="Filter")
        filters.get_by_role("link", name="Defekt").click()
        expect(page.get_by_role("heading", name="Defekt", exact=True)).to_be_visible()
        _shot(page, f"faulty-{suffix}")
        filters.get_by_role("link", name="Außer Dienst").click()
        expect(page.get_by_text("sn-0007").first).to_be_visible()
        _fits(page)
        _shot(page, f"decommissioned-{suffix}")

        page.goto(f"{instance.url}/ui/rollouts/{rollout_id}")
        expect(page.get_by_text(f"Wohnung {LABEL}: Zeitüberschreitung.")).to_be_visible()
        _fits(page)
        _shot(page, f"rollout-{suffix}")
        page.locator(".rollout-table").scroll_into_view_if_needed()
        expect(page.locator(".rollout-table")).to_contain_text(LABEL)
        _shot(page, f"rollout-table-{suffix}")

        page.goto(instance.url + "/ui/rollouts/does-not-exist")
        expect(page.get_by_role("heading", name="Diese Seite gibt es nicht.")).to_be_visible()
        _shot(page, f"not-found-{suffix}")
        browser.close()
