"""Real server, real mail sink, real browser: the four system rules of section 8
(card B6895EC3) reach the landlord by mail, show on both pages and are cleared."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import html
import os
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from pathlib import Path

import httpx
import pytest

from protocol import Heartbeat
from tests.conftest import ensure_assigned, set_apartment_token
from tests.fake_smtp import FakeSmtp
from tests.test_fault_battery_browser import (  # noqa: F401 -- fixtures
    APARTMENT,
    _check,
    _wait_for_mails,
    mail_server,
)
from tests.test_system_alarms import _body
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

RAISED = (
    "Speicher der Basisstation fast voll",
    "Uhr der Basisstation geht falsch",
    "Software veraltet",
    "Funkempfang seit Tagen schwach",
)
CLEARED = (
    "Wieder genug Speicher frei",
    "Uhr der Basisstation geht wieder richtig",
    "Software wieder aktuell genug",
    "Funkempfang wieder in Ordnung",
)


def _alarm_card(page: object, name: str) -> None:
    output = os.environ.get("FLEET_ALARM_SCREENSHOTS")
    if not output:
        return
    card = page.locator("section[aria-labelledby='alarms-heading']")  # type: ignore[attr-defined]
    card.screenshot(path=str(Path(output) / name))


def _mail_picture(browser: object, server: FakeSmtp, name: str) -> None:
    output = os.environ.get("FLEET_ALARM_SCREENSHOTS")
    if not output:
        return
    cards = ""
    for raw in list(server.messages):
        # From bytes: an 8bit body parsed from `str` loses its umlauts.
        message = message_from_bytes(raw.encode(), policy=policy.default)
        if "Wohnung 09" in str(message["Subject"]):
            cards += (
                f"<div style='border:1px solid #bbb;border-radius:8px;padding:12px'>"
                f"<b>{html.escape(str(message['Subject']))}</b><pre style='font:14px sans-serif;"
                f"white-space:pre-wrap'>{html.escape(message.get_content())}</pre></div>"
            )
    # A fresh page: the UI's CSP would block the inline styles.
    page = browser.new_page(viewport={"width": 1100, "height": 600})  # type: ignore[attr-defined]
    page.set_content(
        "<meta charset='utf-8'><body style='font:14px sans-serif;margin:16px'>"
        "<h2>E-Mails an die Verwaltung: vier Alarme, vier Entwarnungen (Wohnung 09)</h2>"
        "<div style='display:grid;grid-template-columns:1fr 1fr;gap:10px'>"
        f"{cards}</div>"
    )
    page.screenshot(path=str(Path(output) / name), full_page=True)


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_system_alarms_and_all_clears(
    mail_server: FakeSmtp, instance: Instance, width: int, scheme: str
) -> None:
    storage = instance.storage
    storage.create_apartment(
        APARTMENT,
        property_id=storage.list_properties()[0].id,
        label="Wohnung 09",
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )
    ensure_assigned(storage, APARTMENT)
    set_apartment_token(storage, APARTMENT, "device-token")
    # The demo apartments report the base station program 0.3.0 and thermoctl 0.9.5.
    old = {"agent": "0.3.0", "thermoctl": "0.6.0"}
    current = {"agent": "0.3.0", "thermoctl": "0.9.5"}

    def report(**state: object) -> None:
        response = httpx.post(
            f"{instance.url}/v1/heartbeat",
            json=_body(datetime.now(UTC), apartment=APARTMENT, **state),  # type: ignore[arg-type]
            headers={"Authorization": "Bearer device-token"},
        )
        assert response.status_code == 204, response.text

    for hours in (73, 50, 40, 10, 0):
        at = datetime.now(UTC) - timedelta(hours=hours)
        body = _body(at, apartment=APARTMENT, signal=18, **old)  # type: ignore[arg-type]
        storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), at)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        report(signal=18, disk=5, drift=120.0, **old)
        subjects = _wait_for_mails(mail_server, 4)
        for text in RAISED:
            assert any(s.startswith(f"Alarm: {text} – ") for s in subjects), subjects
        _check(page, instance, RAISED, RAISED, f"system-alarm-{scheme}-{width}")
        _alarm_card(page, f"card-alarm-{scheme}-{width}.png")

        report(**current)
        subjects = _wait_for_mails(mail_server, 8)
        for text in CLEARED:
            assert any(s.startswith(f"Entwarnung: {text} – ") for s in subjects), subjects
        _check(page, instance, CLEARED, (*RAISED, "beendet"), f"system-cleared-{scheme}-{width}")
        _alarm_card(page, f"card-cleared-{scheme}-{width}.png")
        if scheme == "light" and width == 1280:
            _mail_picture(browser, mail_server, "system-mails.png")
        browser.close()
