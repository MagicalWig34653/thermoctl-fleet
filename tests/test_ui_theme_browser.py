"""Browser checks for the Fleet UI against a real server and migrated database."""

from __future__ import annotations

import base64
import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pyotp
import pytest

from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

MAIN_PAGES = (
    *demo._REBUILT_PAGES,
    ("/ui/users", "nutzer"),
    ("/ui/users/roles/new", "rolle-neu"),
    ("/ui/inventory/apartments/lindenstr12-w06/edit", "wohnung-bearbeiten"),
    ("/ui/apartments/lindenstr12-w06/tenant-change/confirm", "mieterwechsel"),
    (
        "/ui/apartments/gartenweg8-w01/desired-state/edit",
        "sollzustand",
    ),
)


@pytest.fixture(scope="module")
def demo_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str, str]]:
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    database = f"sqlite:///{tmp_path_factory.mktemp('ui-theme') / 'fleet.db'}"
    demo.seed(database)
    password = secrets.token_urlsafe(24)
    secret = demo.create_ui_user(database, key, "demo", password)
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FLEET_TOTP_KEY", key)
        port = demo._free_port()
        server = demo.start_server(database, port)
    base = f"http://127.0.0.1:{port}"
    try:
        demo._wait_for_server(f"{base}/healthz")
        yield base, password, secret
    finally:
        server.terminate()
        server.wait(timeout=10)


def contrast(page: Any, foreground: str, background: str) -> float:
    return float(page.evaluate(
        """([foreground, background]) => {
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d', { willReadFrequently: true });
            const style = getComputedStyle(document.documentElement);
            function luminance(token) {
                ctx.fillStyle = style.getPropertyValue(token).trim();
                ctx.fillRect(0, 0, 1, 1);
                return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
                    .map(v => v / 255)
                    .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
                    .reduce((sum, v, index) => sum + v * [0.2126, 0.7152, 0.0722][index], 0);
            }
            const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
            return (values[0] + 0.05) / (values[1] + 0.05);
        }""",
        [foreground, background],
    ))


def test_fleet_styles_use_theme_tokens() -> None:
    static = Path(__file__).resolve().parents[1] / "fleet" / "static" / "ui"
    for name in ("fleet-ui.css", "legacy.css", "auth.css"):
        css = (static / name).read_text()
        assert not re.search(r"#[\da-fA-F]{3,8}\b", css), name


def test_fleet_ui_on_desktop_and_mobile(demo_server: tuple[str, str, str]) -> None:
    base, password, secret = demo_server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(pyotp.TOTP(secret).now())
        page.wait_for_url("**/ui/")

        shell = page.request.get(base + "/ui/api/v1/shell")
        assert shell.status == 200
        assert shell.headers["cache-control"] == "no-store"
        assert shell.json()["counts"]["properties"] == 3
        assert shell.json()["metrics"]["apartment_count"] == 16

        for width, theme in ((1440, "light"), (390, "dark")):
            page.set_viewport_size({"width": width, "height": 900})
            page.emulate_media(color_scheme=theme)
            for path, label in MAIN_PAGES:
                response = page.goto(base + path)
                assert response is not None and response.ok, (label, response)
                expect(page.locator("main h1").first).to_be_visible()
                expect(page.locator("[data-fleet-navigation]")).to_be_attached()
                assert page.evaluate("document.documentElement.scrollWidth") == width, label
                actual_theme = page.evaluate("getComputedStyle(document.documentElement).colorScheme")
                assert actual_theme == theme
                if path == "/ui/":
                    expect(page.locator("[data-fleet-metrics]")).to_contain_text("16")
                if label == "wohnung-ueberblick":
                    expect(page.get_by_text("Zusammenfassung vom Heartbeat")).to_be_visible()
                    expect(page.get_by_text("0 Geräte", exact=False)).to_have_count(0)
                if label == "wohnung-wartung":
                    technical = page.get_by_text("Technische Details", exact=True).first
                    expect(technical).to_be_visible()
                    details = technical.locator("..")
                    expect(details).not_to_have_attribute("open", "")
                    technical.click()
                    expect(details).to_contain_text("Hash:")

            for text, surface in (
                ("--foreground", "--background"),
                ("--fleet-muted-text", "--background"),
                ("--fleet-muted-text", "--sidebar"),
                ("--primary-foreground", "--primary"),
                ("--success", "--success-surface"),
                ("--warning", "--warning-surface"),
                ("--danger", "--danger-surface"),
            ):
                assert contrast(page, text, surface) >= 4.5, (theme, text, surface)

            if width == 390:
                menu = page.get_by_role("link", name="Menü öffnen")
                menu.click()
                nav = page.get_by_role("navigation", name="Hauptnavigation")
                expect(nav.get_by_role("link", name="Nutzer und Rollen")).to_be_visible()
                page.keyboard.press("Escape")
                expect(menu).to_be_focused()

            with browser.new_context(color_scheme=theme) as public:
                login = public.new_page()
                login.goto(base + "/ui/login")
                expect(login.locator("#username")).to_be_visible()
                assert login.evaluate(
                    "getComputedStyle(document.documentElement).colorScheme"
                ) == theme
                denied = public.request.get(base + "/ui/api/v1/shell", max_redirects=0)
                assert denied.status in (302, 303, 401, 403)

        appearance = page.get_by_role("button", name="Darstellung ändern")
        appearance.click()
        page.get_by_label("Farbschema").select_option("light")
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.get_by_role("button", name="Darstellung ändern").click()
        page.get_by_label("Farbschema").select_option("system")
        expect(page.locator("html")).not_to_have_attribute("data-theme", "light")
