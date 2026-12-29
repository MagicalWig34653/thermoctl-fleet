"""Card E53881D2 in Chromium: a property manager changes the tenant, saves the
desired state, starts a restore, revokes an invitation and deletes an account,
and reads on the following page that it worked. Set `FLEET_SUCCESS_SCREENSHOTS`
to a directory to keep the pictures."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
import secrets
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from pyrage import x25519

from protocol.backups import BackupKind
from tests.conftest import assign_device
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

APARTMENT = "linden-a01"


@pytest.fixture(autouse=True)
def _bundle_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tenant change needs it; the server of `instance` inherits it."""
    monkeypatch.setenv("FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR", str(tmp_path / "bundles"))


def _prepare(instance: Instance) -> None:
    """An apartment with a confirmed base station and one operating backup."""
    storage = instance.storage
    now = datetime.now(UTC)
    property_ = storage.create_property("Lindenhof 12", "Lindenstr. 12, 30159 Hannover")
    storage.create_apartment(
        APARTMENT,
        property_id=property_.id,
        label="EG links",
        floor="Erdgeschoss",
        orientation=None,
        state="occupied",
        heating_circuits=3,
        pilot_mode=False,
    )
    storage.register_device(
        "sn-linden-1",
        model="Raspberry Pi 5",
        acquisition_date=date(2026, 1, 1),
        image_version="2026.1",
        watchdog_version="0.1.0",
    )
    assign_device(storage, "sn-linden-1", APARTMENT)
    assert storage.set_device_age_recipient(
        "sn-linden-1", str(x25519.Identity.generate().to_public())
    )
    storage.create_backup_record(
        APARTMENT,
        BackupKind.OPERATIONAL_DATA,
        size_bytes=2048,
        content_hash="0" * 64,
        storage_path=f"{APARTMENT}/backup.age",
        now=now,
    )


def _expect_line(page: Page, title: str, name: str) -> None:
    """The success line is on the following page and visible without scrolling."""
    line = page.locator(".notice.success")
    expect(line.locator("strong")).to_have_text(title)
    expect(line).to_be_in_viewport(ratio=1)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    output = os.environ.get("FLEET_SUCCESS_SCREENSHOTS")
    if not output:
        return
    Path(output).mkdir(parents=True, exist_ok=True)
    width = page.viewport_size["width"] if page.viewport_size else 0
    for scheme in ("light", "dark"):
        page.emulate_media(color_scheme=scheme)
        page.wait_for_timeout(700)  # colour transitions
        page.screenshot(path=str(Path(output) / f"{name}-{scheme}-{width}.png"))
    page.emulate_media(color_scheme="light")


@pytest.mark.parametrize("width,height", [(1280, 900), (390, 844)], ids=["desktop", "phone"])
def test_each_action_is_confirmed_on_the_following_page(
    instance: Instance, width: int, height: int
) -> None:
    _prepare(instance)
    apartment_url = f"{instance.url}/ui/apartments/{APARTMENT}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(viewport={"width": width, "height": height}).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        page.goto(apartment_url + "?ansicht=wartung")
        page.locator("#restore-key-plaintext").fill("AGE-SECRET-KEY-1" + secrets.token_hex(29))
        page.get_by_role("button", name="Wiederherstellung anstoßen").click()
        _expect_line(page, "Wiederherstellung angestoßen.", "restore")

        page.goto(apartment_url + "/desired-state/edit")
        for field in page.locator("input[id^=version_]").all():
            field.fill("1.2.3")
        for field in page.locator("input[id^=digest_]").all():
            field.fill("sha256:" + "a" * 64)
        page.locator("#window_from").fill("02:00")
        page.locator("#window_until").fill("04:00")
        page.locator("#window_temp").fill("5")
        page.locator("#window_temp").press("Enter")
        page.locator("#reason").fill("Geplante Wartung")
        page.get_by_role("button", name="Bestätigen").click()
        _expect_line(page, "Sollzustand gespeichert.", "desired-state")

        page.goto(apartment_url + "/tenant-change/confirm")
        page.locator("#reason").fill("Mieter ausgezogen")
        page.get_by_role("button", name="Mieterwechsel bestätigen").click()
        _expect_line(page, "Mieterwechsel durchgeführt.", "tenant-change")
        expect(page.locator(".notice.success p")).to_have_text(
            "Die Basisstation meldet sich in wenigen Minuten neu."
        )
        # Nothing below the line may contradict it.
        expect(page.locator("main")).to_contain_text("Wartet auf Meldung")
        expect(page.locator("main")).not_to_contain_text("Noch nie gemeldet")

        page.goto(instance.url + "/ui/users")
        page.locator("#invite-username").fill("jonas")
        page.locator("#invite-role").select_option(label="Lesen")
        page.get_by_role("button", name="Einladung erstellen").click()
        page.goto(instance.url + "/ui/users")
        page.get_by_role("button", name="Einladung zurückziehen").click()
        _expect_line(page, "Einladung zurückgezogen.", "invitation")

        role = next(r for r in instance.storage.list_ui_roles() if r.name == "Lesen")
        instance.storage.create_ui_user("ben", "unused", "", datetime.now(UTC), role_id=role.id)
        page.goto(instance.url + "/ui/users")
        row = page.locator("tr", has_text="ben")
        row.locator("summary", has_text="Konto löschen").click()
        row.get_by_role("button", name="Endgültig löschen").click()
        _expect_line(page, "Konto gelöscht.", "account")
        browser.close()
