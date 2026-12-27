"""Card 2A6670BB in Chromium: real app, real alarm loop, real mail; the link is
clicked in a webmail page on another origin, without a session."""

from __future__ import annotations

import email
import email.policy
import html
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import pytest

from tests.conftest import ensure_assigned
from tests.fake_smtp import FakeSmtp
from tests.test_ui_account_browser import Instance, _code, instance  # noqa: F401
from tests.test_ui_overview import _make_heartbeat

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, Route, expect, sync_playwright  # noqa: E402

APARTMENT = "silent-flat"
WEBMAIL = "https://webmail.example.test/"


@pytest.fixture
def server() -> Iterator[FakeSmtp]:
    with FakeSmtp() as smtp:
        yield smtp


@pytest.fixture(autouse=True)
def mail_settings(monkeypatch: pytest.MonkeyPatch, server: FakeSmtp) -> None:
    values = {
        "HOST": "127.0.0.1",
        "PORT": str(server.port),
        "FROM": "fleet@example.org",
        "TO": "verwaltung@example.org",
        "TLS_MODE": "plaintext",
        "ALLOW_PLAINTEXT": "true",
    }
    for name, value in values.items():
        monkeypatch.setenv(f"FLEET_ALERT_SMTP_{name}", value)
    monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "1")


def _shot(page: Page, name: str) -> None:
    output = os.environ.get("FLEET_LINK_SCREENSHOTS")
    if output:
        page.screenshot(path=str(Path(output) / f"{name}.png"))


def _mail_for_apartment(page: Page, server: FakeSmtp) -> EmailMessage:
    for _ in range(40):
        for raw in list(server.messages):
            message = email.message_from_bytes(raw.encode(), policy=email.policy.default)
            if "Dachgeschoss" in message["Subject"]:
                return message
        page.wait_for_timeout(500)
    raise AssertionError("no alarm mail arrived")


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_mail_link_leads_through_the_login_to_the_apartment(
    instance: Instance,  # noqa: F811
    server: FakeSmtp,
    width: int,
    scheme: str,
) -> None:
    suffix = f"{scheme}-{width}"
    storage = instance.storage
    storage.change_fleet_settings({"FLEET_PUBLIC_URL": instance.url}, lambda *_: None)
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

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)

        message = _mail_for_apartment(page, server)
        body = message.get_content()
        target = f"{instance.url}/ui/apartments/{APARTMENT}"
        assert target in body

        linked = re.sub(r"(http://\S+)", r'<a href="\1">\1</a>', html.escape(body))

        def webmail(route: Route) -> None:
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body='<meta name="viewport" content="width=device-width">'
                '<meta name="color-scheme" content="light dark">'
                '<body style="font: 16px system-ui; margin: 24px; overflow-wrap: anywhere">'
                f"<p><small>Postfach verwaltung@example.org</small></p>"
                f"<h3>{html.escape(message['Subject'])}</h3>"
                f'<div style="white-space: pre-wrap">{linked}</div>',
            )

        page.route(WEBMAIL, webmail)
        page.goto(WEBMAIL)
        _shot(page, f"1-mail-{suffix}")

        page.get_by_role("link", name=target).click()
        expect(page).to_have_url(instance.url + "/ui/login")
        _shot(page, f"2-login-{suffix}")
        page.locator("#username").fill(instance.username)
        page.locator("#password").fill(instance.password)
        page.locator("#step-next").click()
        page.locator("#totp_code").press_sequentially(_code(instance.totp))

        expect(page).to_have_url(target)
        expect(page.get_by_text("Dachgeschoss").first).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _shot(page, f"3-apartment-{suffix}")
        browser.close()
