"""Real server, real mail sink, real browser: five apartments with exactly one
open alarm each. Page, apartments list and task list name it, nothing reads
"In Ordnung"; after the all-clear they are quiet again (card B6895EC3)."""

# ruff: noqa: F811 -- pytest fixtures imported from the neighbouring browser tests
from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from email import message_from_string, policy
from pathlib import Path

import httpx
import pytest

from fleet.alarms import ALARM_TEXTS, AlarmKind
from protocol import Heartbeat
from tests.conftest import ensure_assigned, set_apartment_token
from tests.fake_smtp import FakeSmtp
from tests.test_fault_battery_browser import mail_server  # noqa: F401
from tests.test_system_alarms import _body
from tests.test_ui_account_browser import Instance, _login, instance  # noqa: F401

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, sync_playwright  # noqa: E402

_CURRENT = {"agent": "0.3.0", "thermoctl": "0.9.5"}
# apartment id, label, alarm, the heartbeat values that raise it
_CASES = (
    ("a11", "Wohnung 11", AlarmKind.BATTERY_LOW, {"battery": 12}),
    ("a12", "Wohnung 12", AlarmKind.CLOCK_DRIFT, {"drift": 120.0}),
    ("a13", "Wohnung 13", AlarmKind.DISK_FULL, {"disk": 5}),
    ("a14", "Wohnung 14", AlarmKind.SIGNAL_WEAK, {"signal": 18}),
    ("a15", "Wohnung 15", AlarmKind.VERSION_GAP, {"thermoctl": "0.6.0"}),
)


def _title(prefix: str, kind: AlarmKind) -> str:
    text = ALARM_TEXTS[kind]
    return text.title if prefix == "Alarm: " else text.cleared_title


def _state(apartment: str, at: datetime, values: dict[str, object]) -> dict[str, object]:
    values = dict(values)
    battery = values.pop("battery", 80)
    body = _body(at, apartment=apartment, **{**_CURRENT, **values})  # type: ignore[arg-type]
    body["devices"]["weakest_battery_percent"] = battery  # type: ignore[index]
    return body


def _shoot(page: Page, instance: Instance, suffix: str) -> dict[str, str]:  # noqa: F811
    """Visits every view and returns its text; with `FLEET_ALARM_SCREENSHOTS`
    set it also keeps the relevant parts as pictures."""

    output = os.environ.get("FLEET_ALARM_SCREENSHOTS")
    views = [
        ("list", "/ui/apartments?q=Wohnung+1", ["main"]),
        ("overview", "/ui/", ["main"]),
        ("tasks", "/ui/tasks", [".task-list"]),
        *(
            (
                apartment,
                f"/ui/apartments/{apartment}",
                [".detail-top", ".notice", "section[aria-labelledby='alarms-heading']"],
            )
            for apartment, *_ in _CASES
        ),
    ]
    texts: dict[str, str] = {}
    for name, path, parts in views:
        page.goto(instance.url + path)
        texts[name] = page.locator("main").inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name
        if output:
            # Pictures of the task list show only the five apartments under test.
            page.evaluate(
                "document.querySelectorAll('.task-list .issue').forEach("
                "c => /Wohnung 1[1-5]/.test(c.textContent) || c.remove())"
            )
            for index, part in enumerate(parts):
                element = page.locator(part).first
                if element.count() and element.is_visible():
                    element.screenshot(path=str(Path(output) / f"{name}-{index}-{suffix}.png"))
    return texts


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "phone"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_one_alarm_per_apartment_is_named_everywhere(
    mail_server: FakeSmtp, instance: Instance, width: int, scheme: str
) -> None:
    storage = instance.storage
    for apartment, label, _kind, values in _CASES:
        storage.create_apartment(
            apartment,
            property_id=storage.list_properties()[0].id,
            label=label,
            floor=None,
            orientation=None,
            state="occupied",
            heating_circuits=1,
            pilot_mode=False,
        )
        ensure_assigned(storage, apartment)
        set_apartment_token(storage, apartment, f"token-{apartment}")
        # The weak radio rule needs three full days.
        for hours in (73, 50, 26, 0):
            at = datetime.now(UTC) - timedelta(hours=hours)
            body = _state(apartment, at, values)
            storage.save_heartbeat(apartment, Heartbeat.model_validate(body), at)

    def report(healthy: bool) -> None:
        for apartment, _label, _kind, values in _CASES:
            response = httpx.post(
                f"{instance.url}/v1/heartbeat",
                json=_state(apartment, datetime.now(UTC), {} if healthy else values),
                headers={"Authorization": f"Bearer token-{apartment}"},
            )
            assert response.status_code == 204, response.text

    def wait_until(prefix: str) -> None:
        """The server's own check (every second here) sends the mails."""

        deadline = time.monotonic() + 30
        while True:
            subjects = [
                str(message_from_string(raw, policy=policy.default)["Subject"])
                for raw in list(mail_server.messages)
            ]
            missing = [
                label
                for _apartment, label, kind, _values in _CASES
                if not any(
                    s.startswith(prefix + _title(prefix, kind)) and label in s for s in subjects
                )
            ]
            if not missing:
                return
            assert time.monotonic() < deadline, subjects
            time.sleep(0.2)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_context(
            viewport={"width": width, "height": 900}, color_scheme=scheme
        ).new_page()
        page.set_default_timeout(20000)
        _login(page, instance.url, instance.username, instance.password, instance.totp)

        report(healthy=False)
        wait_until("Alarm: ")
        open_texts = _shoot(page, instance, f"open-{scheme}-{width}")
        report(healthy=True)
        wait_until("Entwarnung: ")
        cleared_texts = _shoot(page, instance, f"cleared-{scheme}-{width}")
        browser.close()

    for apartment, label, kind, _values in _CASES:
        text = ALARM_TEXTS[kind]
        assert text.title in open_texts[apartment] and text.on_page in open_texts[apartment]
        assert "In Ordnung" not in open_texts[apartment].split("Was tun?")[0], label
        assert text.title in open_texts["list"]
        assert text.title in open_texts["overview"]
        assert text.title in open_texts["tasks"] and label in open_texts["tasks"]
        assert "In Ordnung" in cleared_texts[apartment].split("Alarme")[0], label
        assert text.on_page not in cleared_texts[apartment]
        assert label not in cleared_texts["tasks"]
