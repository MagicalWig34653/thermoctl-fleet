"""Card 0934D374 in Chromium, 390 px light and 1440 px dark: grant maintenance
access, read the rollout hint and swap a base station -- property and apartment
stay recognisable. Set `FLEET_NAMES_SCREENSHOTS` to a directory to keep the
pictures."""

from __future__ import annotations

import os
import re
import secrets
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pyotp
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text

from fleet.maintenance_signer import create_signer_app
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402


@pytest.fixture
def signer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The separate signer, so that the page really issues a grant. Request this
    before `instance`: the fleet server reads these variables at start."""

    token = secrets.token_urlsafe(32)
    port = demo._free_port()
    app = create_signer_app(Ed25519PrivateKey.generate(), token, tmp_path / "signer.jsonl")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    monkeypatch.setenv("FLEET_MAINTENANCE_SIGNER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("FLEET_MAINTENANCE_SIGNER_TOKEN", token)
    yield
    server.should_exit = True
    thread.join(timeout=10)


def _check(page: Page, name: str, selector: str) -> None:
    """No sideways scrolling; keeps a picture of the part under test."""

    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    ), name
    output = os.environ.get("FLEET_NAMES_SCREENSHOTS")
    if output:
        size = page.viewport_size
        assert size is not None
        # A tall window for the picture: the sticky header and the skip link would
        # otherwise lie across a tall part.
        page.set_viewport_size({"width": size["width"], "height": 2400})
        path = Path(output) / f"{name}-{size['width']}.png"
        page.locator(selector).first.screenshot(path=str(path))
        page.set_viewport_size(size)


def _no_device_word(page: Page) -> None:
    text = page.locator("main").inner_text() + page.title()
    assert re.findall(r".{0,40}Gerät.{0,40}", text) == [], page.url


@pytest.mark.parametrize(
    "width,scheme", [(390, "light"), (1440, "dark")], ids=["handy-hell", "rechner-dunkel"]
)
def test_property_and_apartment_stay_recognisable(
    signer: None,
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        # Two buildings, each with a "Wohnung 01": choose, grant, read back.
        page.goto(instance.url + "/ui/maintenance")
        for apartment_id in ("lindenstr12-w01", "gartenweg8-w01"):
            page.locator("#grant-apartment").select_option(apartment_id)
            page.locator("#grant-reason").fill("Zigbee-Netz instabil")
            if apartment_id == "gartenweg8-w01":
                _check(page, "1-auswahl", "section[aria-labelledby=grant-heading]")
            # Every grant asks for a fresh code; the replay guard is reset so that two
            # grants fit into one 30 s step.
            with instance.storage.session() as session:
                session.execute(text("UPDATE ui_users SET last_totp_step = NULL"))
            page.locator("#grant-totp").fill(pyotp.TOTP(instance.totp).now())
            page.get_by_role("button", name="Freigabe erteilen").click()
            expect(page.locator(".notice.success")).to_be_visible()
        expect(page.locator(".notice.success")).to_contain_text(
            "Gartenweg 8 · Wohnung 01 (Kennung gartenweg8-w01)"
        )
        _check(page, "2-freigaben", "section[aria-labelledby=grants-heading]")
        for heading in ("grants-heading", "audit-heading"):
            names = page.locator(
                f"section[aria-labelledby={heading}] td[data-label=Basisstation] strong"
            )
            assert sorted(names.all_inner_texts()) == [
                "Gartenweg 8 · Wohnung 01",
                "Lindenstraße 12 · Wohnung 01",
            ]
        _check(page, "3-protokoll", "section[aria-labelledby=audit-heading]")

        # The running rollout of the demo fleet.
        page.goto(instance.url + "/ui/apartments/gartenweg8-w06/desired-state/edit")
        link = page.get_by_role("link", name="thermoctl 0.9.6 ansehen")
        expect(link).to_be_visible()
        box = link.bounding_box()
        assert box is not None and box["height"] >= 28, box
        _check(page, "4-rollout", ".notice.warn:has-text('Laufender Rollout')")
        link.click()
        expect(page.locator(".rollout-card h2")).to_have_text("thermoctl 0.9.6")
        expect(page).to_have_title("Rollout thermoctl 0.9.6 – thermoctl-fleet")

        # "Remove apartment" names what is in the way and leads to the swap.
        page.goto(instance.url + "/ui/inventory/apartments/gartenweg8-w01/remove")
        expect(page.get_by_text("ist 1 Sicherung gespeichert")).to_be_visible()
        _check(page, "5-entfernen", "section[aria-labelledby=remove-heading]")
        page.get_by_role("link", name="Basisstation ausbauen/austauschen").click()
        expect(page.locator(".subpage-title")).to_contain_text("Wohnung 01 (Gartenweg 8)")
        _check(page, "6-tausch", "main")
        page.locator("#target_state").select_option("in_storage")
        page.locator("#reason").fill("Austausch")
        page.get_by_role("button", name="Bestätigen: Basisstation ausbauen").click()
        expect(page.locator(".notice.success")).to_contain_text(
            "Basisstation gateway-gartenweg8-w01 ist aus der Wohnung 01 (Gartenweg 8) ausgebaut."
        )
        _check(page, "7-ausgebaut", ".notice.success")

        # The second half of the swap: register, prepare and confirm the replacement.
        page.goto(instance.url + "/ui/inventory?bereich=basisstationen")
        _no_device_word(page)
        page.locator("#device_id").fill("sn-ersatz")
        page.locator("#device_model").fill("Raspberry Pi 5")
        page.get_by_role("button", name="Registrieren").click()
        expect(page.locator(".notice.success")).to_contain_text(
            "Basisstation sn-ersatz registriert."
        )
        _no_device_word(page)

        page.goto(instance.url + "/ui/inventory/devices/sn-ersatz/prepare")
        _no_device_word(page)
        _check(page, "8-vorbereiten", "main")
        page.locator("main form button[type=submit]").click()
        expect(page.locator(".subpage-title")).to_have_text("Basisstation sn-ersatz vorbereitet")
        _no_device_word(page)
        _check(page, "9-vorbereitet", "main")

        # The base station reports with the code of this preparation.
        code = instance.storage.prepare_device(
            "sn-ersatz", ui_username="mara", confirmed_reset=False, now=datetime.now(UTC)
        )
        assert instance.storage.record_device_report(
            code, "pubkey-ersatz", "4711-0815", datetime.now(UTC)
        )
        page.goto(instance.url + "/ui/inventory/devices/confirm")
        _no_device_word(page)
        _check(page, "10-bestaetigen", "main")
        page.locator("#verification_code_sn-ersatz").fill("4711-0815")
        page.locator("select[name=apartment_id]").select_option("gartenweg8-w01")
        page.locator("#reason_sn-ersatz").fill("Austausch")
        page.locator("main form button[type=submit]").click()
        expect(page.locator(".notice.success")).to_be_visible()
        _no_device_word(page)
        _check(page, "11-eingebaut", ".notice.success")
        assert errors == []
        browser.close()
