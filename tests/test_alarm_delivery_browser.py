"""Card B1C6A570 in Chromium: real app, real alarm loop, real SMTP conversation."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import ensure_assigned
from tests.fake_smtp import FakeSmtp
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401
from tests.test_ui_overview import _make_heartbeat

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

APARTMENT = "silent-flat"


@pytest.fixture(autouse=True)
def fast_loop(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("HOST", "PORT", "FROM", "TO", "USER", "PASSWORD"):
        monkeypatch.delenv(f"FLEET_ALERT_SMTP_{name}", raising=False)
    # The test server speaks plaintext only; host, port and addresses are
    # entered in the browser.
    monkeypatch.setenv("FLEET_ALERT_SMTP_TLS_MODE", "plaintext")
    monkeypatch.setenv("FLEET_ALERT_SMTP_ALLOW_PLAINTEXT", "true")
    monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "1")
    yield


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_DELIVERY_SCREENSHOTS")
    if output:
        page.screenshot(path=str(Path(output) / f"{name}.png"))


def _fits(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_test_message_and_undelivered_alarm(
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
) -> None:
    suffix = f"{scheme}-{width}"
    with sync_playwright() as playwright, FakeSmtp() as server:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(
            page,
            instance.url,
            instance.username,
            instance.password,
            instance.totp,
        )
        button = page.get_by_role("button", name="Testnachricht senden")

        page.goto(instance.url + "/ui/settings")
        button.click()
        expect(page.get_by_text("Noch kein Mailserver eingerichtet.")).to_be_visible()
        _shot(page, f"test-none-{suffix}")

        # Typed but not saved: the button saves first, nothing gets lost.
        page.goto(instance.url + "/ui/settings")
        page.get_by_label("Mailserver (SMTP)").fill("127.0.0.1")
        page.get_by_label("SMTP-Port").fill(str(server.port))
        page.get_by_label("Absenderadresse").fill("fleet@example.org")
        page.get_by_label("Empfängeradressen").fill("verwaltung@example.org")
        button.evaluate("element => element.scrollIntoView({block: 'end'})")
        _shot(page, f"unsaved-before-{suffix}")
        button.click()
        expect(page.get_by_text("Testnachricht an den Mailserver übergeben")).to_be_visible()
        expect(page.locator("#test-notification")).to_contain_text("Einstellungen gespeichert.")
        expect(page.get_by_label("Mailserver (SMTP)")).to_have_value("127.0.0.1")
        assert len(server.messages) == 1
        _fits(page)
        _shot(page, f"test-sent-{suffix}")

        # Enter in a field saves and sends nothing.
        page.get_by_label("Empfängeradressen").press("Enter")
        expect(page.get_by_text("Einstellungen gespeichert.")).to_be_visible()
        assert len(server.messages) == 1

        server.close()
        button.click()
        expect(page.get_by_text("Der Mailserver ist nicht erreichbar.")).to_be_visible()
        _fits(page)
        _shot(page, f"test-failed-{suffix}")

        # A real outage: the running alarm loop raises it and cannot send it.
        storage = instance.storage
        storage.create_apartment(
            APARTMENT,
            property_id=storage.list_properties()[0].id,
            label="Dachgeschoss",
            floor="4",
            orientation="links",
            state="occupied",
            heating_circuits=2,
            pilot_mode=False,
        )
        seen = datetime.now(UTC) - timedelta(minutes=20)
        ensure_assigned(storage, APARTMENT)
        storage.save_heartbeat(APARTMENT, _make_heartbeat(APARTMENT, sent_at=seen), seen)

        link = page.get_by_role("link", name="Dachgeschoss")
        notice = page.locator(".notice.undelivered")
        for _ in range(20):
            page.goto(instance.url + "/ui/")
            if notice.filter(has=link).count():
                break
            page.wait_for_timeout(500)
        expect(notice).to_contain_text("nicht zugestellt")
        _fits(page)
        _shot(page, f"overview-{suffix}")

        notice.get_by_role("link", name="Dachgeschoss").click()
        expect(page.get_by_text("Nicht zugestellt. Fleet versucht")).to_be_visible()
        _fits(page)
        page.locator("section[aria-labelledby=alarms-heading]").evaluate(
            "element => element.scrollIntoView({block: 'center'})"
        )
        _shot(page, f"apartment-{suffix}")
        browser.close()
