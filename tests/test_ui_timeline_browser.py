"""Browser check of the reachability bar (card 4A0358DE): a freshly assigned
apartment must not look reachable for the days before its first heartbeat."""

from __future__ import annotations

import base64
import os
import secrets
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from fleet.storage import create_storage
from tests.conftest import assign_device, set_apartment_token
from tests.test_ui_apartment import _make_heartbeat
from tests.test_ui_theme_browser import shoot_for_review, unused_totp
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

APARTMENT = "lindenstr12-w07"

_BAR = """(bar) => [...bar.querySelectorAll('i')].map((segment) => ({
    classes: segment.className,
    share: segment.getBoundingClientRect().width / bar.getBoundingClientRect().width,
    color: getComputedStyle(segment).backgroundColor,
}))"""


@pytest.mark.parametrize(
    ("case", "age", "expected", "caption"),
    [
        (
            "timeline", timedelta(minutes=1), [[], ["unknown"]],
            "Vor der ersten Meldung ist der Balken grau (keine Angaben).",
        ),
        (
            "silent", timedelta(days=2), [["unknown"], [], ["unknown"]],
            "Seit 2 Tagen still: links grau statt grün.",
        ),
    ],
)
def test_time_without_data_is_not_shown_as_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    case: str, age: timedelta, expected: list[list[str]], caption: str,
) -> None:
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    database = f"sqlite:///{tmp_path / 'fleet.db'}"
    demo.seed(database)
    password = secrets.token_urlsafe(24)
    totp = demo.create_ui_user(database, key, "demo", password)
    storage = create_storage(database)
    now = datetime.now(UTC)
    property_id = storage.get_apartment("lindenstr12-w06").property_id
    storage.create_apartment(
        APARTMENT, property_id=property_id, label="Wohnung 07", floor="2. OG",
        orientation="links", state="occupied", heating_circuits=4, pilot_mode=False,
    )
    storage.register_device(
        "new-station", model="Pi 5", acquisition_date=date.today(),
        image_version="1.0", watchdog_version="1.0",
    )
    assign_device(
        storage, "new-station", APARTMENT, now=now - age - timedelta(minutes=3),
        reason="Einzug", ui_user="demo",
    )
    token = secrets.token_urlsafe(32)
    set_apartment_token(storage, APARTMENT, token)
    heartbeat = _make_heartbeat(APARTMENT, sent_at=now - age)
    live = age < timedelta(hours=1)
    if not live:  # Received back then as well: the HTTP route would stamp it "now".
        storage.save_heartbeat(APARTMENT, heartbeat, now - age)
    storage.engine.dispose()
    monkeypatch.setenv("FLEET_TOTP_KEY", key)
    port = demo._free_port()
    server = demo.start_server(database, port)
    base = f"http://127.0.0.1:{port}"
    pictures = os.environ.get("FLEET_SHOT_DIR")
    try:
        demo._wait_for_server(f"{base}/healthz")
        if live:
            httpx.post(
                f"{base}/v1/heartbeat", content=heartbeat.model_dump_json(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            ).raise_for_status()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page: Any = context.new_page()
            page.goto(f"{base}/ui/login")
            page.fill("#username", "demo")
            page.fill("#password", password)
            page.click("#step-next")
            page.locator("#totp_code").press_sequentially(unused_totp(totp))
            page.wait_for_url("**/ui/")
            for scheme in ("light", "dark"):
                for name, width in (("desktop", 1280), ("phone", 390)):
                    page.emulate_media(color_scheme=scheme)
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto(f"{base}/ui/apartments/{APARTMENT}?ansicht=ueberblick&days=3")
                    panel = page.locator("section[aria-labelledby=history-heading]")
                    expect(panel).to_contain_text("Keine Angaben")
                    expect(panel).to_contain_text("Grau = keine Angaben")
                    segments = panel.locator(".health-bars").evaluate(_BAR)
                    assert [s["classes"].split()[1:] for s in segments] == expected
                    reachable = [s for s in segments if "unknown" not in s["classes"]]
                    unknown = [s for s in segments if "unknown" in s["classes"]]
                    assert sum(s["share"] for s in unknown) > 0.9
                    assert unknown[0]["color"] != reachable[0]["color"]
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= window.innerWidth"
                    )
                    if pictures:
                        panel.scroll_into_view_if_needed()
                        shoot_for_review(
                            page, Path(pictures) / f"{case}-{name}-{scheme}.png", caption,
                            [panel],
                        )
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
