"""Card B6895EC3 in Chromium: real app, real alarm loop, real SMTP conversation
for "fault open" and "battery low" and their all-clears."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email import message_from_string, policy
from pathlib import Path

import pytest

from protocol import Heartbeat
from tests.conftest import ensure_assigned
from tests.fake_smtp import FakeSmtp
from tests.test_fault_battery_alarms import _payload
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

APARTMENT = "alarm-flat"
RAISED = ("Störung seit über 2 Stunden offen", "Batterie fast leer")
CLEARED = ("Keine lange offene Störung mehr", "Batterie wieder in Ordnung")


@pytest.fixture
def mail_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSmtp]:
    """Set up before `instance`, so that the server process inherits it."""

    with FakeSmtp() as server:
        for name, value in {
            "HOST": "127.0.0.1",
            "PORT": str(server.port),
            "FROM": "fleet@example.org",
            "TO": "verwaltung@example.org",
            "TLS_MODE": "plaintext",
            "ALLOW_PLAINTEXT": "true",
        }.items():
            monkeypatch.setenv(f"FLEET_ALERT_SMTP_{name}", value)
        monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "1")
        yield server


def _report(instance: Instance, **state: object) -> None:  # noqa: F811
    now = datetime.now(UTC)
    body = _payload(now, **state) | {"apartment": APARTMENT}  # type: ignore[arg-type]
    instance.storage.save_heartbeat(APARTMENT, Heartbeat.model_validate(body), now)


def _wait_for_mails(server: FakeSmtp, count: int) -> list[str]:
    """Subjects about this apartment only: the demo data raises alarms of its own."""

    deadline = time.monotonic() + 30
    while True:
        subjects = [
            str(message_from_string(raw, policy=policy.default)["Subject"])
            for raw in list(server.messages)
        ]
        ours = [subject for subject in subjects if "Wohnung 09" in subject]
        if len(ours) >= count or time.monotonic() > deadline:
            return ours
        time.sleep(0.2)


def _check(
    page: Page,
    instance: Instance,  # noqa: F811
    overview_texts: tuple[str, str],
    apartment_texts: tuple[str, ...],
    suffix: str,
) -> None:
    for name, path, texts in (
        ("overview", "/ui/", overview_texts),
        ("apartment", f"/ui/apartments/{APARTMENT}", apartment_texts),
    ):
        page.goto(instance.url + path)
        for text in texts:
            expect(page.get_by_text(text).first).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        output = os.environ.get("FLEET_ALARM_SCREENSHOTS")
        if output:
            page.screenshot(path=str(Path(output) / f"{name}-{suffix}.png"), full_page=True)


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_fault_and_battery_alarm_and_all_clear(
    mail_server: FakeSmtp,
    instance: Instance,  # noqa: F811
    width: int,
    scheme: str,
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
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        _report(instance, fault_age=timedelta(hours=3), battery=12)
        subjects = _wait_for_mails(mail_server, 2)
        for text in RAISED:
            assert any(s.startswith(f"Alarm: {text} – ") for s in subjects), subjects
        _check(page, instance, RAISED, RAISED, f"alarm-{scheme}-{width}")

        _report(instance, battery=100)
        subjects = _wait_for_mails(mail_server, 4)
        for text in CLEARED:
            assert any(s.startswith(f"Entwarnung: {text} – ") for s in subjects), subjects
        _check(page, instance, CLEARED, (*RAISED, "beendet"), f"cleared-{scheme}-{width}")
        browser.close()
