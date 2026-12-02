"""Browser checks for the Fleet UI against a real server and migrated database."""

from __future__ import annotations

import base64
import re
import secrets
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import pyotp
import pytest

from fleet.permissions import Permission
from fleet.storage import create_storage
from fleet.ui_users import create_invitation
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Route, expect, sync_playwright  # noqa: E402

MAIN_PAGES = (
    *demo._REBUILT_PAGES,
    ("/ui/users", "nutzer"),
    ("/ui/users/roles/new", "rolle-neu"),
    ("/ui/inventory/devices/confirm", "geräte-bestätigen"),
    ("/ui/inventory/devices/demo-shelf/prepare", "gerät-vorbereiten"),
    ("/ui/inventory/apartments/lindenstr12-w06/replace-device", "gerät-ersetzen"),
    ("/ui/inventory/apartments/lindenstr12-w06/edit", "wohnung-bearbeiten"),
    ("/ui/apartments/lindenstr12-w06/tenant-change/confirm", "mieterwechsel"),
    (
        "/ui/apartments/gartenweg8-w01/desired-state/edit",
        "sollzustand",
    ),
)


@dataclass(frozen=True)
class BrowserDemo:
    base: str
    password: str = field(repr=False)
    totp: str = field(repr=False)
    invite: str = field(repr=False)
    role_id: int
    rollout_id: str


@pytest.fixture(scope="module")
def demo_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[BrowserDemo]:
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    database = f"sqlite:///{tmp_path_factory.mktemp('ui-theme') / 'fleet.db'}"
    demo.seed(database)
    password = secrets.token_urlsafe(24)
    secret = demo.create_ui_user(database, key, "demo", password)
    storage = create_storage(database)
    role = storage.create_ui_role("Lesen", {Permission.VIEW})
    now = datetime.now(UTC)
    invite = create_invitation(storage, "eingeladen", role.id, None, now)
    rollout_id = storage.list_rollouts()[0].id
    for device_id in ("demo-shelf", "demo-assigned"):
        storage.register_device(
            device_id, model="Pi 5", acquisition_date=date.today(),
            image_version="1.0", watchdog_version="1.0",
        )
    storage.create_assignment(
        "demo-assigned", "lindenstr12-w06", now, "Einrichtung im Test", "demo",
    )
    storage.engine.dispose()
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FLEET_TOTP_KEY", key)
        port = demo._free_port()
        server = demo.start_server(database, port)
    base = f"http://127.0.0.1:{port}"
    try:
        demo._wait_for_server(f"{base}/healthz")
        yield BrowserDemo(base, password, secret, invite, role.id, rollout_id)
    finally:
        server.terminate()
        server.wait(timeout=10)


def contrast(
    page: Any, foreground: str, background: str, selector: str | None = None,
) -> float:
    return float(page.evaluate(
        """([foreground, background, selector]) => {
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d', { willReadFrequently: true });
            const sample = document.createElement('span');
            document.body.appendChild(sample);
            const target = selector ? document.querySelector(selector) : null;
            function luminance(token) {
                if (!target) sample.style.color = `var(${token})`;
                ctx.fillStyle = getComputedStyle(target ?? sample)[target ? token : 'color'];
                ctx.fillRect(0, 0, 1, 1);
                return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3)
                    .map(v => v / 255)
                    .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
                    .reduce((sum, v, index) => sum + v * [0.2126, 0.7152, 0.0722][index], 0);
            }
            const values = [luminance(foreground), luminance(background)].sort((a, b) => b - a);
            sample.remove();
            return (values[0] + 0.05) / (values[1] + 0.05);
        }""",
        [foreground, background, selector],
    ))


def test_fleet_ui_on_desktop_and_mobile(demo_server: BrowserDemo) -> None:
    base = demo_server.base
    pages = (
        *MAIN_PAGES,
        (f"/ui/users/roles/{demo_server.role_id}/edit", "rolle-bearbeiten"),
        (f"/ui/rollouts/{demo_server.rollout_id}", "rollout-details"),
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(pyotp.TOTP(demo_server.totp).now())
        page.wait_for_url("**/ui/")

        shell = page.request.get(base + "/ui/api/v1/shell")
        assert shell.status == 200
        assert shell.headers["cache-control"] == "no-store"
        assert shell.json()["counts"]["properties"] == 3
        assert shell.json()["metrics"]["apartment_count"] == 16

        apartments = page.request.get(base + "/ui/api/v1/apartments", params={"state": "fault"})
        assert apartments.status == 200
        assert apartments.headers["cache-control"] == "no-store"
        assert len(apartments.json()["rows"]) == 1
        assert apartments.json()["rows"][0]["apartment_id"] == "lindenstr12-w06"

        for width, theme in (
            (1440, "light"), (1440, "dark"), (390, "light"), (390, "dark"),
        ):
            page.set_viewport_size({"width": width, "height": 900})
            page.emulate_media(color_scheme=theme)
            for path, label in pages:
                response = page.goto(base + path)
                assert response is not None and response.ok, (label, response)
                expect(page.locator("main h1").first).to_be_visible()
                expect(page.locator("[data-fleet-navigation]"), label).to_be_attached(timeout=10000)
                assert page.evaluate("document.documentElement.scrollWidth") == width, label
                actual_theme = page.evaluate(
                    "getComputedStyle(document.documentElement).colorScheme"
                )
                assert actual_theme == theme
                if path == "/ui/":
                    expect(page.locator("[data-fleet-metrics]")).to_contain_text("16")
                if label == "funk":
                    rows = page.locator(".signal-table tbody tr")
                    expect(rows).to_have_count(4)  # 18 (weak), then 41, 45, 45 (borderline)
                    expect(rows.nth(0)).to_contain_text("Schwach")
                    expect(rows.nth(0)).to_contain_text("18 von 100")
                    expect(rows.nth(0)).to_contain_text("2 von 3 Geräten")
                    expect(rows.nth(1)).to_contain_text("41 von 100")
                    for position in (1, 2, 3):
                        expect(rows.nth(position)).to_contain_text("Grenzwertig")
                    for tone, surface in (("--red", "--redbg"), ("--amber", "--amberbg")):
                        assert contrast(page, tone, surface) >= 4.5, (theme, tone)
                if label == "wohnungen":
                    enhance = page.locator("[data-fleet-apartments]")
                    expect(enhance.locator("tbody tr")).to_have_count(16)
                    assert contrast(
                        page, "color", "backgroundColor", "[data-fleet-apartments] button",
                    ) >= 4.5
                    enhance.get_by_label("Zustand filtern").select_option("fault")
                    page.wait_for_url("**/ui/apartments?*state=fault")
                    expect(enhance.locator("tbody tr")).to_have_count(1)
                    enhance.get_by_role("link", name="Wohnung 06", exact=False).click()
                    expect(page.get_by_role("heading", level=1)).to_contain_text("Wohnung 06")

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
                expect(page.locator("a.skip")).to_have_attribute("inert", "")
                page.keyboard.press("Escape")
                expect(menu).to_be_focused()

            with browser.new_context(
                color_scheme=theme, viewport={"width": width, "height": 900},
            ) as public:
                login = public.new_page()
                login.goto(base + "/ui/login")
                expect(login.locator("#username")).to_be_visible()
                assert login.evaluate(
                    "getComputedStyle(document.documentElement).colorScheme"
                ) == theme
                denied = public.request.get(base + "/ui/api/v1/shell", max_redirects=0)
                assert denied.status in (302, 303, 401, 403)

                for path, status in (
                    (f"/ui/invite/{demo_server.invite}", 200),
                    ("/ui/invite/ungültig", 404),
                ):
                    response = login.goto(base + path)
                    assert response is not None and response.status == status
                    expect(login.locator("main h1")).to_be_visible()
                    assert login.evaluate("document.documentElement.scrollWidth") == width

        fetched: list[str] = []
        page.on("request", lambda request: fetched.append(request.url)
                if "/ui/api/v1/" in request.url else None)
        page.goto(base + "/ui/apartments")
        expect(page.locator("[data-fleet-apartments]")).to_be_visible()
        assert fetched == []

        # A separate frontend can use the same components with the HTTP view contracts.
        def without_initial_views(route: Route) -> None:
            response = route.fetch()
            html = re.sub(r' data-ui-view="[^"]*"', '', response.text())
            route.fulfill(response=response, body=html)

        page.route(base + "/ui/apartments", without_initial_views)
        page.reload()
        expect(page.locator("[data-fleet-apartments]")).to_be_visible()
        expect(page.locator("[data-fleet-navigation]")).to_be_attached()
        assert set(fetched) == {base + "/ui/api/v1/shell", base + "/ui/api/v1/apartments"}
        page.unroute(base + "/ui/apartments", without_initial_views)

        with browser.new_context(
            java_script_enabled=False,
            color_scheme="dark",
            storage_state=page.context.storage_state(),
            viewport={"width": 390, "height": 900},
        ) as fallback:
            plain = fallback.new_page()
            plain.goto(base + "/ui/apartments")
            expect(plain.get_by_role("heading", level=1)).to_have_text("Wohnungen")
            expect(plain.locator("tbody tr")).to_have_count(16)
            plain.get_by_role("link", name="Menü öffnen").click()
            expect(plain.get_by_role("navigation").get_by_role(
                "link", name="Nutzer und Rollen"
            )).to_be_visible()

        appearance = page.get_by_role("button", name="Darstellung ändern")
        appearance.click()
        page.get_by_label("Farbschema").select_option("light")
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.get_by_role("button", name="Darstellung ändern").click()
        page.get_by_label("Farbschema").select_option("system")
        expect(page.locator("html")).not_to_have_attribute("data-theme", "light")
