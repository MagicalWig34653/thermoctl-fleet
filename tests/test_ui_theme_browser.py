"""Browser checks for the Fleet UI against a real server and migrated database."""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyotp
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent.zigbee_report import read_snapshot, send_snapshot
from fleet.maintenance import MaintenanceStore
from fleet.maintenance_signer import sign_grant
from fleet.permissions import Permission
from fleet.storage import create_storage, upgrade
from fleet.ui_users import create_invitation
from protocol.maintenance import MaintenanceGrant, SignedGrant
from protocol.zigbee_topology import ZigbeeTopology
from tests.test_ui_signal import _heartbeat as signal_heartbeat
from tests.test_zigbee_topology_e2e import snapshot
from tools import docs_screenshots as demo

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Locator, expect, sync_playwright  # noqa: E402

from tests.conftest import set_apartment_token

MAIN_PAGES = (
    *demo._REBUILT_PAGES,
    ("/ui/users", "nutzer"),
    ("/ui/users/roles/new", "rolle-neu"),
    ("/ui/inventory/devices/confirm", "geräte-bestätigen"),
    ("/ui/inventory/devices/demo-shelf/prepare", "gerät-vorbereiten"),
    ("/ui/inventory/apartments/lindenstr12-w06/replace-device", "gerät-ersetzen"),
    ("/ui/inventory/apartments/lindenstr12-w06/edit", "wohnung-bearbeiten"),
    ("/ui/apartments/lindenstr12-w06/tenant-change/confirm", "mieterwechsel"),
    ("/ui/maintenance", "wartungszugang"),
    (
        "/ui/apartments/gartenweg8-w01/desired-state/edit",
        "sollzustand",
    ),
)


# The demo user is shared by every test on `demo_server`, and Fleet rejects a TOTP
# code whose time step was already used (replay guard, `fleet/ui_auth.py`). Two
# logins within the same 30-second step would make the second one fail at random.
_LAST_TOTP_STEP: dict[str, int] = {}


def unused_totp(secret: str) -> str:
    totp = pyotp.TOTP(secret)
    while int(time.time()) // totp.interval <= _LAST_TOTP_STEP.get(secret, -1):
        time.sleep(1)
    now = int(time.time())
    _LAST_TOTP_STEP[secret] = now // totp.interval
    return totp.at(now)


@dataclass(frozen=True)
class BrowserDemo:
    base: str
    password: str = field(repr=False)
    totp: str = field(repr=False)
    invite: str = field(repr=False)
    role_id: int
    rollout_id: str
    reader_totp: str = field(repr=False)


# Shell audit rows for the maintenance page (card 068303EB): short and long
# commands, every result, with and without exit code.
_MAINTENANCE_AUDIT = [
    ("uptime", "no_grant", None),
    ("df -h /var/lib", "timeout", None),
    ("journalctl -f", "command_timeout", 124),
    ("sudo thermoctl-shell-hilfe dienste | grep -v running", "ok", 1),
    ("systemctl --failed --no-legend", "ok", 0),
]


class _LocalSigner:
    def __init__(self, key: Ed25519PrivateKey) -> None:
        self._key = key

    def sign(self, grant: MaintenanceGrant) -> SignedGrant:
        return sign_grant(self._key, grant)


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
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FLEET_TOTP_KEY", key)
        reader = subprocess.run(  # noqa: S603 -- fixed argv, values made here
            [sys.executable, "-m", "fleet.admin", "create-user", "leser", "--role", "Lesen"],
            input=f"{password}\n{password}\n", capture_output=True, text=True, check=True,
            env=dict(os.environ, FLEET_DATABASE_URL=database),
        )
    reader_secret = demo._parse_totp_secret(reader.stdout)
    rollout_id = storage.list_rollouts()[0].id
    storage.register_device(
        "demo-shelf", model="Pi 5", acquisition_date=date.today(),
        image_version="1.0", watchdog_version="1.0",
    )
    audit = MaintenanceStore(storage)
    for command, status, code in _MAINTENANCE_AUDIT:
        audit.audit("demo", "lindenstr12-w06", "g", "shell", status, now, command, code)
    audit.audit("demo", "lindenstr12-w06", "g", "logs", "bad_signature", now)
    # Control probe (card E5305D78): a refused probe with its reason, and a probe grant.
    audit.audit(
        "demo", "lindenstr12-w06", "g", "control_probe", "probe_trockenlauf", now,
        "Ausgang 17: Bad bleibt kalt, Heizkörper bleibt kalt",
    )
    signing_key = Ed25519PrivateKey.generate()
    audit.create_grant(
        _LocalSigner(signing_key), apartment_id="lindenstr12-w06", user_id=1,
        username="demo", reason="Bad bleibt kalt", hours=1, now=now, probe=True,
    )
    storage.engine.dispose()
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FLEET_TOTP_KEY", key)
        port = demo._free_port()
        server = demo.start_server(database, port)
    base = f"http://127.0.0.1:{port}"
    try:
        demo._wait_for_server(f"{base}/healthz")
        yield BrowserDemo(base, password, secret, invite, role.id, rollout_id, reader_secret)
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


def test_a_building_with_open_tasks_is_not_shown_as_fine(demo_server: BrowserDemo) -> None:
    """Card 5445E825: Gartenweg 8 has full storage on Wohnung 05."""

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")

        house = page.locator("article.building", has_text="Gartenweg 8")
        expect(house.locator(".badge.error")).to_have_count(1)
        full = house.locator('a.window[aria-label*="Speicher der Basisstation fast voll"]')
        expect(full).to_have_class("window error")
        expect(house.locator(".building-reason")).to_contain_text(
            "Speicher der Basisstation fast voll"
        )
        badge = house.locator(".badge").inner_text()

        # The badge counts what the task list shows for this house, red and amber.
        page.goto(demo_server.base + "/ui/tasks")
        rows = page.locator("a.issue", has_text="Gartenweg 8 ·").count()
        assert rows > 1
        assert badge == f"! {rows} Aufgaben offen"
        browser.close()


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
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")

        for width, theme in (
            (1440, "light"), (1440, "dark"), (390, "light"), (390, "dark"),
        ):
            page.set_viewport_size({"width": width, "height": 900})
            page.emulate_media(color_scheme=theme)
            for path, label in pages:
                response = page.goto(base + path)
                assert response is not None and response.ok, (label, response)
                expect(page.locator("main h1").first).to_be_visible()
                expect(page.locator("#nav a.nav-link svg").first, label).to_be_attached()
                assert page.evaluate("document.documentElement.scrollWidth") == width, label
                actual_theme = page.evaluate(
                    "getComputedStyle(document.documentElement).colorScheme"
                )
                assert actual_theme == theme
                if path == "/ui/":
                    expect(page.locator(".metric-cards")).to_contain_text("16")
                if label == "funk":
                    # The demo base stations report without a Zigbee map: since round 5
                    # (card 1E9E3185) they are not graded and no table row, only listed
                    # under "Ohne Netzkarte" with the earlier value, weakest first, and
                    # "!" only under the alarm limit of 30 (specification section 8).
                    expect(page.locator(".signal-table tbody tr")).to_have_count(1)
                    items = page.locator(".signal-no-map li")
                    expect(items.nth(0)).to_contain_text("Signal 18 von 100")
                    expect(items.nth(0).locator(".badge.error")).to_have_count(1)
                    expect(items.nth(1)).to_contain_text("Signal 41 von 100")
                    expect(items.nth(1).locator(".badge")).to_have_count(0)
                    expect(page.locator(".signal-no-map")).not_to_contain_text("Grenzwertig")
                    for tone, surface in (("--red", "--redbg"), ("--amber", "--amberbg")):
                        assert contrast(page, tone, surface) >= 4.5, (theme, tone)
                if label == "wohnungen":
                    enhance = page.locator("#fleet-apartments")
                    expect(enhance.locator("tbody tr")).to_have_count(16)
                    assert contrast(
                        page, "color", "backgroundColor", "#fleet-apartments button",
                    ) >= 4.5
                    enhance.get_by_label("Zustand filtern").select_option("fault")
                    page.wait_for_url("**/ui/apartments?*state=fault")
                    expect(enhance.locator("tbody tr")).to_have_count(1)
                    enhance.get_by_role("link", name="Wohnung 06", exact=False).click()
                    expect(page.get_by_role("heading", level=1)).to_contain_text("Wohnung 06")

                if label == "wohnung-ueberblick":
                    expect(page.get_by_text("Letzte Meldung der Basisstation")).to_be_visible()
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
                expect(nav.get_by_role("link", name="Benutzer und Rollen")).to_be_visible()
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
                denied = public.request.get(base + "/ui/apartments", max_redirects=0)
                assert denied.status in (302, 303, 401, 403)

                for path, status in (
                    (f"/ui/invite/{demo_server.invite}", 200),
                    ("/ui/invite/ungültig", 404),
                ):
                    response = login.goto(base + path)
                    assert response is not None and response.status == status
                    expect(login.locator("main h1")).to_be_visible()
                    assert login.evaluate("document.documentElement.scrollWidth") == width

        # One view: with JavaScript the page stays what the server sent, without any
        # further read (card 64AEE63E).
        fetched: list[str] = []
        page.on("request", lambda request: fetched.append(request.url)
                if request.resource_type in ("fetch", "xhr") else None)
        page.goto(base + "/ui/apartments")
        page.wait_for_load_state("networkidle")
        expect(page.get_by_role("button", name="Darstellung ändern")).to_be_visible()
        assert fetched == []

        def rendered(target: Any) -> tuple[str, str]:
            # The ages ("vor < 1 Min.") move on between the two page loads.
            rows = target.locator("#fleet-apartments tbody").text_content()
            return (target.locator("#nav").inner_html(),
                    re.sub(r"vor (< )?\d+ Min\.", "vor … Min.", rows))

        with_script = rendered(page)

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
            assert rendered(plain) == with_script
            plain.get_by_role("link", name="Menü öffnen").click()
            expect(plain.get_by_role("navigation").get_by_role(
                "link", name="Benutzer und Rollen"
            )).to_be_visible()

        appearance = page.get_by_role("button", name="Darstellung ändern")
        appearance.click()
        page.get_by_label("Farbschema").select_option("light")
        page.reload()
        expect(page.locator("html")).to_have_attribute("data-theme", "light")
        page.get_by_role("button", name="Darstellung ändern").click()
        page.get_by_label("Farbschema").select_option("system")
        expect(page.locator("html")).not_to_have_attribute("data-theme", "light")


def nav_symbol_offsets(page: Any) -> list[tuple[str, bool, float]]:
    """Per sidebar entry of the server navigation: label, whether a
    symbol with a drawn path exists, and the symbol's left edge."""

    expect(page.locator("#nav a.nav-link").first).to_be_attached()
    return [
        (entry[0], bool(entry[1]), float(entry[2]))
        for entry in page.locator("#nav a.nav-link").evaluate_all(
            """(links) => links.map((link) => {
                const svg = link.querySelector('svg');
                const drawn = svg && svg.querySelector('path, circle, rect, line, polyline');
                return [link.textContent.trim(), Boolean(drawn),
                        svg ? svg.getBoundingClientRect().left : -1];
            })"""
        )
    ]


def test_storage_panel_values_stay_inside_the_panel_on_a_phone(demo_server: BrowserDemo) -> None:
    # Acceptance check round 3 (card 027AE586, B1): the badge "3,4 GB (vorgesehen
    # 2 GB)" ran past the panel's edge on 390 px. gartenweg8-w05 is the demo
    # gateway with the full data area and the oversized staging directory.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.goto(demo_server.base + "/ui/apartments/gartenweg8-w05?ansicht=technik")
        panel = page.locator(".wear-panel")
        expect(panel).to_contain_text("vorgesehen 2 GB")
        overflowing = page.evaluate(
            """() => {
                const panel = document.querySelector('.wear-panel').getBoundingClientRect();
                return [...document.querySelectorAll('.wear-panel .list-row *')]
                    .filter(el => el.getBoundingClientRect().right > panel.right - 1)
                    .map(el => el.textContent.trim());
            }"""
        )
        assert overflowing == []
        assert page.evaluate("document.documentElement.scrollWidth") == 390
        browser.close()


_STAGING_BADGE_LINES = """() => {
    const badge = [...document.querySelectorAll('.wear-panel .list-row .badge')]
        .find(el => el.textContent.includes('vorgesehen'));
    const lineTops = range => new Set(
        [...range.getClientRects()].filter(r => r.width > 0).map(r => Math.round(r.top))
    ).size;
    const whole = document.createRange();
    whole.selectNodeContents(badge);
    const split = [];
    const walker = document.createTreeWalker(badge, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        for (const m of node.data.matchAll(/\\d+(?:,\\d+)?\\s+[GM]B/g)) {
            const range = document.createRange();
            range.setStart(node, m.index);
            range.setEnd(node, m.index + m[0].length);
            if (lineTops(range) > 1) split.push(m[0]);
        }
    }
    return {lines: lineTops(whole), split};
}"""


@pytest.mark.parametrize("width", [1440, 390])
def test_the_staging_badge_never_splits_a_number_from_its_unit(
    demo_server: BrowserDemo, width: int
) -> None:
    # Acceptance check round 4 (card 027AE586, B1): the wrap that fixed 390 px
    # also broke the badge on the desktop, between "2" and "GB". On the desktop
    # the badge fits on one line again; on a phone it may wrap, never inside
    # "3,4 GB" or "2 GB".
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.goto(demo_server.base + "/ui/apartments/gartenweg8-w05?ansicht=technik")
        expect(page.locator(".wear-panel")).to_contain_text("vorgesehen")
        result = page.evaluate(_STAGING_BADGE_LINES)
        assert result["split"] == []
        if width == 1440:
            assert result["lines"] == 1
        browser.close()


_CUT_OFF_SELECTS = """() => {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;white-space:nowrap';
    document.body.append(probe);
    const cut = [];
    for (const select of document.querySelectorAll('form.toolbar select')) {
        const style = getComputedStyle(select);
        probe.style.font = style.font;
        probe.textContent = select.selectedOptions[0].textContent;
        // Chromium draws the menu arrow in about 20 px inside the padding box.
        const room = select.clientWidth - parseFloat(style.paddingLeft)
            - parseFloat(style.paddingRight) - 20;
        if (probe.getBoundingClientRect().width > room) cut.push(probe.textContent);
    }
    probe.remove();
    return cut;
}"""


def test_the_apartment_filters_show_their_whole_choice_on_a_phone(
    demo_server: BrowserDemo,
) -> None:
    # Acceptance check round 4/5 (card 027AE586): on 390 px the chosen state
    # read "Datenträger prü…" and the property filter "Alle Liegenschaf…".
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.goto(demo_server.base + "/ui/apartments?state=storage")
        expect(page.locator("#apartments-state")).to_have_value("storage")
        assert page.evaluate(_CUT_OFF_SELECTS) == []
        assert page.evaluate("document.documentElement.scrollWidth") == 390
        browser.close()


def test_sidebar_symbols_line_up(demo_server: BrowserDemo) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        for width in (1280, 390):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(demo_server.base + "/ui/funk")
            if width == 390:
                page.get_by_role("link", name="Menü öffnen").click()
            entries = nav_symbol_offsets(page)
            assert any(label.startswith("Zigbee-Netz") for label, _, _ in entries)
            for label, drawn, _ in entries:
                assert drawn, (width, label)
            lefts = {round(left, 1) for _, _, left in entries}
            assert len(lefts) == 1, (width, entries)
        browser.close()


def _sign_in(page: Any, demo_server: BrowserDemo, username: str, secret: str) -> None:
    page.goto(demo_server.base + "/ui/login")
    page.fill("#username", username)
    page.fill("#password", demo_server.password)
    page.click("#step-next")
    page.locator("#totp_code").press_sequentially(unused_totp(secret))
    page.wait_for_url("**/ui/")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_error_pages_look_right_with_one_stylesheet(
    demo_server: BrowserDemo, theme: str
) -> None:
    # Card DAEA8DED: 403 and 404 were the last pages drawn with legacy.css.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 900}, color_scheme=theme)
        _sign_in(page, demo_server, "leser", demo_server.reader_totp)
        sheets: list[str] = []
        page.on("request", lambda request: sheets.append(request.url)
                if request.resource_type == "stylesheet" else None)
        for path, status, heading in (
            ("/ui/users", 403, "Dafür fehlt Ihnen die Berechtigung."),
            ("/ui/gibt-es-nicht", 404, "Diese Seite gibt es nicht."),
        ):
            response = page.goto(demo_server.base + path)
            assert response is not None and response.status == status
            expect(page.get_by_role("heading", level=1)).to_have_text(heading)
            link = page.get_by_role("link", name="Zur Übersicht", exact=True)
            expect(link).to_have_css("text-decoration-line", "underline")
            assert page.evaluate("document.documentElement.scrollWidth") == 390
        assert sheets
        assert [url for url in sheets if "legacy" in url] == []
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_rollout_confirm_page_digest_stays_inside_the_screen_on_a_phone(
    demo_server: BrowserDemo, theme: str
) -> None:
    # Card BBF9DC30: the 71-character digest ran over the right edge on 390 px.
    digest = "sha256:" + "b" * 64
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 900}, color_scheme=theme)
        _sign_in(page, demo_server, "demo", demo_server.totp)
        page.goto(demo_server.base + "/ui/rollouts/new")
        page.fill("#version", "1.1")
        page.fill("#digest", digest)
        page.locator('input[name="apartment_ids"]').first.check()
        page.get_by_role("button", name="Weiter").click()
        page.wait_for_url("**/ui/rollouts/new")
        expect(page.get_by_role("heading", level=1)).to_have_text("Rollout prüfen.")
        assert page.evaluate("document.documentElement.scrollWidth") == 390
        shown = page.locator(".id-text", has_text=digest)
        expect(shown).to_be_visible()
        box = shown.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390
        browser.close()


def test_rules_that_moved_out_of_legacy_css_still_apply(demo_server: BrowserDemo) -> None:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        _sign_in(page, demo_server, "demo", demo_server.totp)
        page.goto(demo_server.base + "/ui/inventory")
        optional = page.locator(".field-optional").first
        expect(optional).to_have_css("font-size", "12.8px")
        expect(optional).to_have_css("opacity", "0.65")
        # The demo has no pilot apartment and no property notes, so the markup of
        # inventory.html is added to the real page.
        page.evaluate(
            """() => document.querySelector('.inventory-property').insertAdjacentHTML(
                'beforeend',
                '<p class="apartment-detail__note">Notiz</p>'
                + '<span class="apartment-tile__tag">Pilotbetrieb</span>')"""
        )
        relative_size = """e => parseFloat(getComputedStyle(e).fontSize)
            / parseFloat(getComputedStyle(e.parentElement).fontSize)"""
        tag = page.locator(".apartment-tile__tag")
        expect(tag).to_have_css("display", "inline-block")
        expect(tag).to_have_css("border-top-width", "1px")
        assert tag.evaluate(relative_size) == pytest.approx(0.85, abs=0.01)
        note = page.locator(".apartment-detail__note")
        expect(note).to_have_css("opacity", "0.8")
        assert note.evaluate(relative_size) == pytest.approx(0.9, abs=0.01)
        page.goto(demo_server.base + "/ui/apartments/gartenweg8-w01?ansicht=technik")
        expect(page.locator("code.digest").first).to_have_css("font-size", "13.6px")
        browser.close()


SHOT_WIDTHS = (390, 1280)  # widths that get a picture; 768 is only checked
# Pictures of the current acceptance round; the other states are only checked.
REVIEW_SHOTS = {
    "netzkarte", "nie-gemeldet", "keine-karte", "veraltet", "viele-knoten",
    "funkuebersicht-nie-gemeldet", "funkuebersicht-gut-und-ohne-karte",
}
CAPTION_STYLE = {
    "background": "#1d1d1f", "color": "#ffffff", "font": "600 15px/1.35 system-ui, sans-serif",
    "padding": "10px 14px", "borderBottom": "3px solid #ff00ff", "position": "relative",
    "zIndex": "30",
}
CAPTION_JS = """([caption, style]) => {
    // The bar is its own block in the flow, never laid over the page: first above the
    // page head (topbar with the breadcrumb, title). If the framed element is then
    // below the fold, the bar moves right above that element instead and the page
    // scrolls so that it sits just below the sticky topbar, which stays visible.
    document.getElementById('abnahme-caption')?.remove();
    const bar = document.createElement('div');
    bar.id = 'abnahme-caption';
    bar.textContent = caption;
    Object.assign(bar.style, style);
    (document.querySelector('.shell') ?? document.body).prepend(bar);
    window.scrollTo(0, 0);
    return bar.getBoundingClientRect().height;
}"""
CAPTION_INLINE_JS = """(element) => {
    const bar = document.getElementById('abnahme-caption');
    bar.style.marginBottom = '14px';
    element.before(bar);
    const head = document.querySelector('.topbar')?.getBoundingClientRect().height ?? 0;
    window.scrollTo(0, bar.getBoundingClientRect().top + window.scrollY - head);
}"""
MARK_JS = """(element) => {
    element.style.outline = '3px dashed #ff00ff';
    element.style.outlineOffset = '4px';
}"""
CENTRE_JS = """([caption, style]) => {
    // Enlarged cut-out round the coordinator: a dashed magenta frame in the drawing
    // around ring 1 and its label, the caption bar right above the cut-out.
    document.getElementById('abnahme-caption')?.remove();
    const svg = document.querySelector('.zigbee-topology');
    const ring = [...svg.querySelectorAll('.zigbee-ring')]
        .sort((a, b) => a.r.baseVal.value - b.r.baseVal.value)[0];
    const [cx, cy, r] = [ring.cx.baseVal.value, ring.cy.baseVal.value, ring.r.baseVal.value];
    const half = Math.min(r + 80, svg.closest('.zigbee-scroll').clientWidth / 2 - 12);
    const frame = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    for (const [key, value] of Object.entries({
        x: cx - half, y: cy - half, width: 2 * half, height: 2 * half, fill: 'none',
        stroke: '#ff00ff', 'stroke-width': 3, 'stroke-dasharray': '9 6',
    })) frame.setAttribute(key, value);
    svg.appendChild(frame);
    frame.scrollIntoView({block: 'center', inline: 'center'});
    const box = frame.getBoundingClientRect();
    const pad = 20;
    const left = Math.max(0, box.left - pad);
    const right = Math.min(window.innerWidth, box.right + pad);
    const bar = document.createElement('div');
    bar.id = 'abnahme-caption';
    bar.textContent = caption;
    Object.assign(bar.style, style, {
        position: 'fixed', left: `${left}px`, width: `${right - left}px`,
        boxSizing: 'border-box',
    });
    document.body.appendChild(bar);
    const top = box.top - pad - bar.offsetHeight;
    bar.style.top = `${top}px`;
    return {x: left, y: top, width: right - left, height: box.bottom + pad - top};
}"""


def shoot_for_review(
    page: Any, path: Path, caption: str, targets: list[Locator],
) -> None:
    """Picture for the human review ("Bildnutzen"): a caption bar "Hier prüfen: ..."
    as its own block above the page head (or right above the framed element when
    that is below the fold), the changed element(s) framed 3 px dashed magenta, and a
    viewport screenshot -- the bar never covers the title or the breadcrumb."""

    for target in targets:
        target.evaluate(MARK_JS)
    page.evaluate(CAPTION_JS, [f"Hier prüfen: {caption}", CAPTION_STYLE])
    box = targets[0].bounding_box()
    viewport = page.viewport_size
    assert box is not None and viewport is not None
    if box["y"] + box["height"] > viewport["height"] - 8:
        targets[0].evaluate(CAPTION_INLINE_JS)
    # A frame cut off at the bottom edge would be wrongly marked: a framed element
    # taller than the rest of the screen gets a taller viewport for this one picture.
    bottom = max(
        (b["y"] + b["height"] for t in targets if (b := t.bounding_box()) is not None),
        default=0.0,
    )
    if bottom > viewport["height"] - 12:
        page.set_viewport_size({"width": viewport["width"], "height": int(bottom) + 16})
    page.screenshot(path=str(path), full_page=False)
    page.set_viewport_size(viewport)


def shoot_centre(page: Any, path: Path, caption: str) -> None:
    """Enlarged cut-out round the coordinator (the page has deviceScaleFactor 2)."""

    clip = page.evaluate(CENTRE_JS, [f"Hier prüfen: {caption}", CAPTION_STYLE])
    page.screenshot(path=str(path), clip=clip)


# Warnring, Warndreieck and "LQI 40"/"Kein Pfad" of every weak device, each with
# whether it lies wholly inside the visible part of the scroll frame.
WEAK_PARTS_JS = """(frame) => {
    const box = frame.getBoundingClientRect();
    const left = box.left + frame.clientLeft;
    const right = left + frame.clientWidth;
    return [...frame.querySelectorAll('.zigbee-node[data-weak="true"]')].flatMap((node) =>
        ['.zigbee-weak-ring', '.zigbee-weak-mark', '.zigbee-label'].map((part) => {
            const r = node.querySelector(part).getBoundingClientRect();
            return {
                node: node.querySelector('title').textContent, part,
                left: r.left - left, right: r.right - left,
                inside: r.left >= left && r.right <= right
                    && r.top >= box.top && r.bottom <= box.bottom,
            };
        }));
}"""


# Kreuzreview Runde 7, Befund 2: schwache Geräte an zwei Routern (der zweite Zweig liegt
# rechts neben dem oberen), und sechs schwache Endgeräte an einem von acht Routern -- der
# Fächer ist dann breiter als der Rahmen auf 390 px.
WEAK_FANS = {
    "gateway-acht": [[40] * 3, [40] * 3, [180] * 4, [180] * 4, [180] * 4],
    "gateway-sieben": [[40] * 6] + [[]] * 7,
}


def weak_fan_report(branches: list[list[int]]) -> ZigbeeTopology:
    """Coordinator, one router per branch, the branch's end devices with these LQIs."""

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    links: list[dict[str, Any]] = []
    for kids in branches:
        router = len(nodes)
        nodes.append({"role": "router", "depth": 1, "lqi": 200})
        links.append({"source": 0, "target": router, "lqi": 200})
        for lqi in kids:
            links.append({"source": router, "target": len(nodes), "lqi": lqi})
            nodes.append({"role": "end_device", "depth": 2, "lqi": lqi})
    return ZigbeeTopology.model_validate(
        {"taken_at": datetime.now(UTC).isoformat(), "nodes": nodes, "links": links}
    )


# Where the frame stands and where the weak devices are, in the frame's scroll coordinates.
WEAK_SPAN_JS = """(frame) => {
    const box = frame.getBoundingClientRect();
    const offset = frame.scrollLeft - box.left - frame.clientLeft;
    const nodes = [...frame.querySelectorAll('.zigbee-node[data-weak="true"]')]
        .map((n) => n.getBoundingClientRect())
        .map((r) => [r.left + offset, r.right + offset]);
    return {
        scrollLeft: frame.scrollLeft, clientWidth: frame.clientWidth,
        scrollWidth: frame.scrollWidth, nodes,
        left: Math.min(...nodes.map((n) => n[0])), right: Math.max(...nodes.map((n) => n[1])),
    };
}"""


def assert_centred_on_weak(span: dict[str, Any]) -> None:
    """The visible part of the frame is centred on all weak devices together (as far as
    the frame can scroll), and shows every weak device whole that fits round that centre."""

    most = span["scrollWidth"] - span["clientWidth"]
    middle = (span["left"] + span["right"]) / 2
    expected = max(0.0, min(most, middle - span["clientWidth"] / 2))
    assert abs(span["scrollLeft"] - expected) <= 1, (span, expected)
    seen = (span["scrollLeft"], span["scrollLeft"] + span["clientWidth"])
    whole = [n for n in span["nodes"] if seen[0] - 0.5 <= n[0] and n[1] <= seen[1] + 0.5]
    if span["right"] - span["left"] <= span["clientWidth"]:
        assert len(whole) == len(span["nodes"]), (span, whole)
    else:
        window = (middle - span["clientWidth"] / 2, middle + span["clientWidth"] / 2)
        fits = [n for n in span["nodes"] if window[0] <= n[0] and n[1] <= window[1]]
        assert len(whole) >= len(fits) > 0, (span, whole)


def smallest_chart_text_px(page: Any) -> float:
    """Smallest rendered font size inside the Zigbee diagram, in CSS px."""

    return float(page.evaluate("""() => {
        const svg = document.querySelector('.zigbee-topology');
        const scale = svg.getBoundingClientRect().width / svg.viewBox.baseVal.width;
        return Math.min(...[...svg.querySelectorAll('text')]
            .map((text) => parseFloat(getComputedStyle(text).fontSize) * scale));
    }"""))


def test_gateway_report_reaches_zigbee_overview_and_apartment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    database = f"sqlite:///{tmp_path / 'zigbee.db'}"
    upgrade(database)
    password = secrets.token_urlsafe(24)
    secret = demo.create_ui_user(database, key, "demo", password)
    token = secrets.token_urlsafe(32)
    stale_token = secrets.token_urlsafe(32)
    storage = create_storage(database)
    set_apartment_token(storage, "gateway-eins", token)
    set_apartment_token(storage, "gateway-zwei", stale_token)
    set_apartment_token(storage, "gateway-drei", secrets.token_urlsafe(32))  # nie gemeldet
    # Meldet sich (Statusmeldung), schickt aber keine Netzkarte.
    set_apartment_token(storage, "gateway-vier", secrets.token_urlsafe(32))
    storage.save_heartbeat(
        "gateway-vier", signal_heartbeat("gateway-vier", 80), datetime.now(UTC),
    )
    # Runde 5, Befund 2: je eine Wohnung mit Netzkarte und gutem bzw. mittlerem Empfang.
    for apartment, lqi in (("gateway-fuenf", 190), ("gateway-sechs", 100)):
        set_apartment_token(storage, apartment, secrets.token_urlsafe(32))
        storage.save_zigbee_topology(apartment, ZigbeeTopology.model_validate({
            "taken_at": datetime.now(UTC).isoformat(),
            "nodes": [
                {"role": "coordinator", "depth": 0, "lqi": None},
                {"role": "router", "depth": 1, "lqi": 200},
                {"role": "end_device", "depth": 2, "lqi": lqi},
            ],
            "links": [
                {"source": 0, "target": 1, "lqi": 200}, {"source": 1, "target": 2, "lqi": lqi},
            ],
        }))
    storage.engine.dispose()

    monkeypatch.setenv("FLEET_TOTP_KEY", key)
    port = demo._free_port()
    server = demo.start_server(database, port)
    base = f"http://127.0.0.1:{port}"

    # In CI this is a protocol fixture. When run alongside thermoctl's MQTT
    # E2E, read the file written by the actual external Zigbee2MQTT path.
    supplied_snapshot = os.environ.get("FLEET_E2E_SNAPSHOT")
    snapshot_path = Path(supplied_snapshot) if supplied_snapshot else tmp_path / "zigbee.json"
    if supplied_snapshot is None:
        fixture = snapshot(datetime.now(UTC))
        # A device the map shows without a path: weak like in thermoctl.
        fixture["nodes"].append({"role": "end_device", "depth": None, "lqi": None})
        snapshot_path.write_text(json.dumps(fixture))
    report = read_snapshot(snapshot_path)
    assert report is not None
    assert report.worst_lqi == 40
    shot_dir = os.environ.get("FLEET_ZIGBEE_SHOT_DIR")

    try:
        demo._wait_for_server(f"{base}/healthz")
        with sync_playwright() as playwright, httpx.Client(
            base_url=base, headers={"Authorization": f"Bearer {token}"},
        ) as gateway:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(base + "/ui/login")
            page.fill("#username", "demo")
            page.fill("#password", password)
            page.click("#step-next")
            page.locator("#totp_code").press_sequentially(pyotp.TOTP(secret).now())
            page.wait_for_url("**/ui/")

            def capture(
                path: str,
                label: str,
                expected: Callable[[], Locator],
                caption: str | Callable[[int], str] | None = None,
                targets: Callable[[int], list[Locator]] | None = None,
                prepare: Callable[[int], None] | None = None,
            ) -> None:
                for width in (390, 768, 1280):
                    for mode in ("light", "dark"):
                        height = 844 if width == 390 else 900
                        page.set_viewport_size({"width": width, "height": height})
                        page.emulate_media(color_scheme=mode)
                        url = base + path
                        response = page.reload() if page.url == url else page.goto(url)
                        assert response is not None and response.ok
                        expect(page.locator("#nav a.nav-link").first).to_be_attached(
                            timeout=10000
                        )
                        if prepare:
                            prepare(width)
                        expect(expected()).to_be_visible()
                        assert page.evaluate("document.documentElement.scrollWidth") == width
                        if path == "/ui/funk":
                            table = page.locator(".signal-table")
                            extent = table.evaluate("(e) => [e.scrollWidth, e.clientWidth]")
                            assert extent[0] <= extent[1], (label, width, mode, extent)
                        if page.locator(".zigbee-topology").count():
                            assert smallest_chart_text_px(page) >= 11, (label, width)
                        if (
                            shot_dir and caption and targets and width in SHOT_WIDTHS
                            and label in REVIEW_SHOTS
                        ):
                            theme = "hell" if mode == "light" else "dunkel"
                            shoot_for_review(
                                page,
                                Path(shot_dir) / f"fleet-{label}-{theme}-{width}.png",
                                caption(width) if callable(caption) else caption,
                                targets(width),
                            )

            send_snapshot(gateway, report)
            stale = ZigbeeTopology.model_validate({
                **snapshot(datetime.now(UTC) - timedelta(hours=3)),
            })
            with httpx.Client(
                base_url=base, headers={"Authorization": f"Bearer {stale_token}"},
            ) as stale_gateway:
                send_snapshot(stale_gateway, stale)

            # Runde 5, Befund 2: Jede Zahl der Kopfzeile steht darunter, eingestuft wird nur
            # nach LQI. gateway-fuenf (gut) und gateway-sechs (mittel) haben eine Netzkarte und
            # stehen in der Tabelle; gateway-vier meldet sich ohne Netzkarte und steht nur
            # unter „Ohne Netzkarte“, ohne Einstufung, mit dem Rohwert der früheren Messart.
            capture(
                "/ui/funk", "funkuebersicht-gut-und-ohne-karte",
                lambda: page.locator(".signal-table tbody tr", has_text="gateway-fuenf"),
                "Kopfzeile „2 schwach · 1 mittel · 1 gut · 1 ohne Netzkarte · 1 keine Angabe“: "
                "jede Zahl ist darunter abzuzählen, das Bild reicht bis „Keine Angabe“. Die "
                "Einleitung hat sechs kurze Sätze ohne Semikolon, darunter „Gemessen wird die "
                "Empfangsstärke (LQI, 0 bis 255): unter 60 schwach, 60 bis 129 mittel, ab 130 "
                "gut.“ und „Ein Gerät ohne Pfad zur Basisstation zählt als schwach.“ Sie trennt "
                "„Ohne Netzkarte“ (hat sich gemeldet, "
                "keine Netzkarte) und „Keine Angabe“ (nie gemeldet, oder Karte zeigt außer "
                "der Basisstation nichts oder nur verbundene Geräte ohne Empfangswert) und "
                "sagt, wie sortiert ist (Geräte ohne Pfad, dann LQI). gateway-fuenf (gut, "
                "mit Netzkarte) steht als letzte Tabellenzeile; "
                "gateway-vier steht nur unter „Ohne Netzkarte“, ohne „gut“/„mittel“/"
                "„schwach“, mit „Signal 80 von 100“; gateway-drei unter "
                "„Keine Angabe“.",
                # Abnahme Runde 5: Die Kopfzeile verspricht jede Zahl darunter, also rahmt das
                # Bild jeden Abschnitt bis „Keine Angabe“; der unterste Rahmen verlängert das
                # Bild (shoot_for_review), statt am Bildrand abzuschneiden. Die Tabelle bekommt
                # keinen eigenen Rahmen: Er läge 4 px über ihr und striche die Kopfzeile durch.
                lambda width: [
                    page.locator(".page-heading .subtitle"), page.locator("#signal-summary"),
                    page.locator(".signal-no-map"), page.locator(".signal-unknown"),
                ],
            )
            expect(page.locator("#signal-summary")).to_have_text(re.compile(
                r"^\s*2 schwach · 1 mittel · 1 gut · 1 ohne Netzkarte · 1 keine Angabe\s*$"
            ))
            table_rows = page.locator(".signal-table tbody tr")
            expect(table_rows).to_have_count(4)
            expect(table_rows.last).to_contain_text("gateway-fuenf")
            expect(table_rows.last).to_contain_text("Gut · LQI 190")
            expect(table_rows.nth(2)).to_contain_text("Mittel · LQI 100")
            expect(page.locator(".signal-table")).not_to_contain_text("gateway-vier")
            expect(page.locator(".signal-no-map")).to_contain_text(
                "Signal 80 von 100"
            )
            # Unter „Keine Angabe“ steht nur gateway-drei, das sich noch nie gemeldet hat:
            # Ursache und nächster Schritt an der Zeile, kein Hinweis zum Einschalten. Den
            # bekommt getrennt nur gateway-vier, das sich meldet, aber keine Karte schickt.
            capture(
                "/ui/funk", "funkuebersicht-nie-gemeldet",
                lambda: page.get_by_role("heading", name="Keine Angabe"),
                "Die kurze Einleitung (sechs Sätze, Grenzen „unter 60 schwach, 60 bis 129 "
                "mittel, ab 130 gut“ in einem eigenen Satz) steht über der Tabelle, außerhalb "
                "dieses Ausschnitts, und ist im Bild funkuebersicht-gut-und-ohne-karte zu "
                "prüfen. "
                "„Keine Angabe“ beginnt mit einem kurzen Satz; Ursache und nächster Schritt "
                "stehen an der Zeile: „gateway-drei · hat sich noch nie gemeldet – Einrichtung "
                "der Basisstation prüfen (Strom, Internet, Registrierung)“, ohne Hinweis zum "
                "Einschalten der Netzkarte. Den gibt es getrennt unter „Ohne Netzkarte“, nur "
                "für die Basisstation, die sich meldet, aber keine Karte schickt (gateway-vier).",
                lambda width: [page.locator(".signal-no-map"), page.locator(".signal-unknown")],
            )
            unknown = page.locator(".signal-unknown")
            expect(unknown).to_contain_text(
                "hat sich noch nie gemeldet – Einrichtung der Basisstation prüfen "
                "(Strom, Internet, Registrierung)"
            )
            expect(unknown).not_to_contain_text("dabei:")
            expect(unknown).not_to_contain_text("nicht eingeschaltet")
            expect(unknown).not_to_contain_text("THERMOCTL_FLEET_ZIGBEE_SNAPSHOT")
            expect(page.locator(".signal-no-map")).to_contain_text(
                "1 Basisstation meldet sich, hat aber noch keine Netzkarte geschickt"
            )
            no_map_links = page.locator(".signal-no-map a.row-link")
            expect(no_map_links).to_have_count(1)
            expect(no_map_links).to_have_text("gateway-vier")
            expect(no_map_links).to_have_attribute("href", "/ui/apartments/gateway-vier")
            capture(
                "/ui/apartments/gateway-drei", "nie-gemeldet",
                lambda: page.get_by_text(
                    "Die Basisstation hat sich noch nie gemeldet", exact=False
                ),
                "Zigbee-Kasten und Hinweis darunter nennen dieselbe Ursache mit demselben "
                "Wort: Die Basisstation hat sich noch nie gemeldet, Einrichtung prüfen; "
                "keine Variable im Kasten.",
                lambda width: [page.locator("#zigbee-netz"), page.locator(".notice")],
            )
            nie = page.locator("#zigbee-netz")
            expect(nie).not_to_contain_text("THERMOCTL_FLEET_ZIGBEE_SNAPSHOT")
            expect(nie).not_to_contain_text("nicht eingeschaltet")
            expect(page.locator(".notice")).to_contain_text("Einrichtung der Basisstation")
            capture(
                "/ui/apartments/gateway-vier", "keine-karte",
                lambda: page.get_by_text(
                    "Diese Basisstation meldet sich, hat aber noch keine Netzkarte geschickt",
                    exact=False,
                ),
                "Meldet sich die Basisstation ohne Netzkarte, kommt der Hinweis zum "
                "Einschalten in Alltagssprache; darunter abgesetzt, wer die Netzkarte "
                "einschaltet, mit Link zur Anleitung.",
                lambda width: [page.locator("#zigbee-netz")],
            )
            expect(page.locator("#zigbee-netz .zigbee-setup")).to_contain_text(
                "wird nicht hier in Fleet eingeschaltet"
            )
            capture(
                "/ui/funk", "schwacher-empfang",
                lambda: page.get_by_text("LQI 40", exact=False).first,
            )
            row = page.locator(".signal-table tbody tr", has_text="gateway-eins")
            expect(row).to_contain_text("2 von 3 Geräten schwach")
            hint = page.locator(".zigbee-scroll-hint")
            expect(row).to_contain_text("kein Pfad")

            def resize_without_reload(width: int, height: int) -> bool:
                """Abnahme Runde 5: Der Hinweis folgt dem Rahmen auch, wenn nur das Fenster
                seine Größe ändert. Ein früherer Test lud dazu neu und bewies daher nichts;
                die Marke auf `window` überlebt nur, solange die Seite nicht neu lädt."""

                page.evaluate("window.__ohneNeuladen = true")
                page.set_viewport_size({"width": width, "height": height})
                frame = page.locator(".zigbee-scroll")
                overflow = bool(frame.evaluate("(e) => e.scrollWidth > e.clientWidth"))
                if overflow:
                    expect(hint).to_be_visible()
                else:
                    expect(hint).to_be_hidden()
                assert page.evaluate("window.__ohneNeuladen === true"), "Seite neu geladen"
                return overflow

            page.get_by_role("link", name="gateway-eins").click()
            page.wait_for_url("**/ui/apartments/gateway-eins#zigbee-netz")
            chart = page.get_by_role("img", name=re.compile("Netzdiagramm"))
            expect(chart).to_be_visible()
            assert chart.locator("[data-role]").count() == len(report.nodes)
            expect(page.get_by_text("Repeater nötig?")).to_be_visible()
            expect(page.locator("#zigbee-netz")).to_contain_text(
                "Ein Zigbee-Router zwischen Basisstation und betroffenem Bereich"
            )
            expect(page.locator("#zigbee-netz")).not_to_contain_text("Zentrale")
            expect(page.get_by_text("Betriebsstatus unbekannt")).to_be_visible()
            expect(page.get_by_text("Keller Heizung", exact=False)).to_have_count(0)
            expect(page.get_by_text("0x00124b", exact=False)).to_have_count(0)
            weak_nodes = chart.locator('[data-weak="true"]')
            expect(weak_nodes).to_have_count(2)
            expect(weak_nodes.locator(".zigbee-weak-mark")).to_have_count(2)
            expect(chart.locator(".zigbee-label")).to_have_text(["LQI 40", "Kein Pfad"])
            expect(page.locator(".zigbee-stand")).not_to_contain_text("UTC")
            page.get_by_text("Geräte und Verbindungen als Liste").click()
            weak = re.compile(r"Endgerät \d+ · Abstand 2 Funkstationen · LQI 40 · schwach")
            expect(page.get_by_text(weak)).to_be_visible()
            expect(page.get_by_text(re.compile(
                r"Endgerät \d+ · Kein Pfad zum Koordinator · schwach"
            ))).to_be_visible()

            chart_url = "/ui/apartments/gateway-eins#zigbee-netz"
            capture(
                chart_url, "netzkarte", lambda: chart,
                lambda width: (
                    "Schwache Geräte tragen ein rotes Warndreieck mit „!“; "
                    + (
                        "die Legende beginnt erst unter dem Diagramm."
                        if width < 1024
                        else "die Legende unter dem Diagramm erklärt die Umrandungsfarbe der "
                        "Symbole und das Warndreieck."
                    )
                ),
                # Auf schmalen Bildschirmen reicht die Legende über den Bildrand; ein
                # angeschnittener Rahmen wäre falsch markiert, also nur das Diagramm.
                lambda width: [page.locator(".zigbee-scroll")]
                + ([page.locator(".zigbee-legend")] if width >= 1024 else []),
            )
            # Runde 5, Nit 6: Bei 1280 px passt das kleine Netz in den Rahmen, der
            # Verschiebe-Hinweis bleibt weg.
            page.set_viewport_size({"width": 1280, "height": 900})
            page.reload()
            expect(page.locator(".zigbee-scroll")).to_be_visible()
            expect(hint).to_be_hidden()
            # Ohne Neuladen: auf 390 px läuft auch das kleine Netz über (Hinweis da), zurück
            # auf 1280 px passt es wieder (Hinweis weg).
            assert resize_without_reload(390, 844)
            assert not resize_without_reload(1280, 900)
            # Auf 390 px steht das Diagramm im ersten Bildschirm, die Legende folgt.
            page.set_viewport_size({"width": 390, "height": 844})
            page.reload()
            top = page.locator(".zigbee-scroll").evaluate("(e) => e.getBoundingClientRect().top")
            assert top <= 844 - 250, top
            legend_top = page.locator(".zigbee-legend").evaluate(
                "(e) => e.getBoundingClientRect().top"
            )
            assert legend_top > top
            expect(chart.locator(".zigbee-weak-mark polygon")).to_have_count(2)

            def open_list(width: int) -> None:
                page.locator(".zigbee-values summary").click()
                expect(page.locator(".zigbee-values")).to_have_attribute("open", "")

            capture(
                chart_url, "liste-aufgeklappt",
                lambda: page.get_by_text(re.compile("Kein Pfad zum Koordinator · schwach")),
                "Die aufgeklappte Liste markiert schwache Geräte mit „!“ und „schwach“, "
                "auch das Gerät ohne Pfad.",
                lambda width: [page.locator(".zigbee-values")],
                open_list,
            )
            capture(
                "/ui/apartments/gateway-zwei#zigbee-netz", "veraltet",
                lambda: page.get_by_text("Veraltet:", exact=False),
                "„Veraltet“ steht in Warnfarbe mit Warndreieck unter dem Kartenstand "
                "(Ortszeit, „vor 3 Std.“).",
                lambda width: [page.locator(".zigbee-stand")],
            )
            expect(page.locator(".zigbee-stand")).to_contain_text("vor 3 Std.")
            for mode in ("light", "dark"):
                page.emulate_media(color_scheme=mode)
                stale_mark = page.locator(".zigbee-stale")
                expect(stale_mark.locator("svg polygon")).to_have_count(1)
                assert stale_mark.evaluate("""(e) => {
                    const probe = document.createElement('span');
                    probe.style.color = 'var(--warning)';
                    document.body.appendChild(probe);
                    const same = getComputedStyle(probe).color === getComputedStyle(e).color;
                    probe.remove();
                    return same;
                }"""), mode
                assert contrast(page, "--warning", "--background") >= 4.5, mode

            # A second snapshot may change the whole anonymous graph.
            rich = report.model_dump(mode="json")
            rich["taken_at"] = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
            for i in range(len(rich["nodes"]), 30):
                rich["nodes"].append({"role": "end_device", "depth": 2, "lqi": 60 + i})
                rich["links"].append({"source": 1, "target": i, "lqi": 60 + i})
            send_snapshot(gateway, ZigbeeTopology.model_validate(rich))
            def many_caption(width: int) -> str:
                # Counted like the page: devices without the coordinator (Runde 6, Befund 4).
                if width >= 1024:
                    return (
                        "29 Geräte und Koordinator: die Endgeräte liegen im Fächer um ihren "
                        "Router, das schwache Gerät 3 oben in der Mitte; keine Linie läuft "
                        "durch das Koordinator-Symbol, über ein fremdes Symbol oder über "
                        "„Abstand 1“/„Abstand 2“. Das Diagramm endet unter dem tiefsten Gerät, "
                        "ohne leeren Ringteil darunter; es passt in den Rahmen, deshalb steht "
                        "kein Verschiebe-Hinweis darüber."
                    )
                return (
                    "29 Geräte und Koordinator, beim Laden: Beide schwachen Geräte, 3 („LQI "
                    "40“, oben) und 4 („Kein Pfad“, unten), sind mit Warnzeichen ohne "
                    "Verschieben zu sehen; zwischen „Abstand 1“ und dem Band keine Leerfläche. "
                    "Das Netz ist breiter als der Rahmen, deshalb steht der Verschiebe-Hinweis "
                    "darüber."
                )

            capture(
                chart_url, "viele-knoten",
                lambda: page.get_by_role(
                    "img", name=re.compile("Netzdiagramm: Koordinator und 29 anonyme Geräte"),
                ),
                many_caption,
                # Der Hinweis erscheint nur, wenn der Rahmen überläuft (Runde 5, Nit 6).
                lambda width: (
                    [page.locator(".zigbee-scroll-hint")] if width < 1024 else []
                ) + [page.locator(".zigbee-scroll")],
            )
            counted = re.search(
                r"(\d+) von (\d+) Geräten", page.locator("#zigbee-netz").inner_text(),
            )
            assert counted is not None
            for width in SHOT_WIDTHS:
                # Die ganze Zahl, nicht nur ihr Ende: „9 Geräte“ steckt auch in „29 Geräte“
                # (Kreuzreview Runde 7, Nit 4).
                named = re.findall(r"(?<!\d)(\d+) Geräte und Koordinator", many_caption(width))
                assert named == [counted.group(2)], (named, counted.group(2))
            if shot_dir:
                for width in SHOT_WIDTHS:
                    for mode in ("light", "dark"):
                        height = 844 if width == 390 else 900
                        with browser.new_context(
                            viewport={"width": width, "height": height},
                            device_scale_factor=2,
                            color_scheme="light" if mode == "light" else "dark",
                            storage_state=page.context.storage_state(),
                        ) as zoom:
                            centre_page = zoom.new_page()
                            centre_page.goto(base + chart_url)
                            expect(centre_page.locator("#nav a.nav-link").first).to_be_attached(
                                timeout=10000
                            )
                            theme = "hell" if mode == "light" else "dunkel"
                            shoot_centre(
                                centre_page,
                                Path(shot_dir) / f"fleet-viele-knoten-mitte-{theme}-{width}.png",
                                "Ausschnitt um den Koordinator, doppelt vergrößert: nur die "
                                "eigene Linie des Koordinators berührt sein Symbol; "
                                "„Abstand 1“ steht frei über den Linien.",
                            )
            # At 1280 px the 30-device net fits its frame whole: no sideways scrolling and
            # every symbol inside the frame (the fan at its router keeps 60 degrees clear
            # either side of the line back to the coordinator, so it uses the room below).
            page.set_viewport_size({"width": 1280, "height": 900})
            page.reload()
            scroll = page.locator(".zigbee-scroll")
            extent = scroll.evaluate("(e) => [e.scrollWidth, e.clientWidth]")
            assert extent[0] <= extent[1], extent
            expect(hint).to_be_hidden()  # nichts zu verschieben, also kein Hinweis
            outside = scroll.evaluate("""(e) => {
                const frame = e.getBoundingClientRect();
                return [...e.querySelectorAll('.zigbee-node')].map((n) => {
                    const r = n.getBoundingClientRect();
                    return r.left < frame.left || r.right > frame.right
                        ? n.querySelector('title').textContent : null;
                }).filter(Boolean);
            }""")
            assert outside == [], outside
            page.set_viewport_size({"width": 390, "height": 844})
            page.reload()  # goto to the same URL with a hash would not load the page again
            scroll = page.locator(".zigbee-scroll")
            extent = scroll.evaluate("(e) => [e.scrollWidth, e.clientWidth]")
            assert extent[0] > extent[1], extent  # natural size, scrolls in its own frame
            expect(hint).to_be_visible()
            expect(hint).to_have_text(
                "Das Diagramm ist breiter als der Platz hier und lässt sich waagerecht verschieben."
            )
            assert scroll.evaluate("(e) => e.scrollLeft") > 0  # starts centred on the middle
            assert page.evaluate("document.documentElement.scrollWidth") == 390
            # Abnahme Runde 6, Befund 4: Beim Laden stehen beide schwachen Geräte (LQI 40
            # und ohne Pfad) samt Warnzeichen und Beschriftung ganz im sichtbaren Teil des
            # Rahmens, ohne zu verschieben -- in natürlicher Größe, die kleinste Schrift
            # im Diagramm bleibt mindestens 11 px.
            weak_parts = scroll.evaluate(WEAK_PARTS_JS)
            assert len(weak_parts) == 2 * 3, weak_parts
            cut = [part for part in weak_parts if not part["inside"]]
            assert cut == [], cut
            assert smallest_chart_text_px(page) >= 11
            # Ohne Neuladen, 30 Geräte: bei 1280 px passt das Netz (kein Hinweis); bei 1024 px
            # ist es schmaler als der Bildschirm, aber breiter als der Rahmen neben der
            # Seitenleiste -- deshalb sagt der Hinweis „Platz hier“, nicht „Bildschirm“.
            assert not resize_without_reload(1280, 900)
            assert resize_without_reload(1024, 900)
            drawing = page.locator(".zigbee-topology").evaluate(
                "(e) => e.getBoundingClientRect().width"
            )
            assert drawing < 1024, drawing
            assert resize_without_reload(390, 844)

            # Kreuzreview Runde 7, Befund 2: Beim Laden auf 390 px steht der sichtbare
            # Ausschnitt mittig über allen schwachen Geräten zusammen, nicht über der Mitte
            # des Diagramms; nach einer Größenänderung wieder, bis man selbst verschoben hat.
            # Die Netze (WEAK_FANS) erst hier angelegt, damit die Übersicht oben ihre
            # Zahlen behält.
            later = create_storage(database)
            for apartment, branches in WEAK_FANS.items():
                set_apartment_token(later, apartment, secrets.token_urlsafe(32))
                later.save_zigbee_topology(apartment, weak_fan_report(branches))
            later.engine.dispose()
            for apartment in WEAK_FANS:
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(f"{base}/ui/apartments/{apartment}#zigbee-netz")
                frame = page.locator(".zigbee-scroll")
                assert frame.evaluate("(e) => e.scrollWidth > e.clientWidth"), apartment
                expect(hint).to_be_visible()
                span = frame.evaluate(WEAK_SPAN_JS)
                assert len(span["nodes"]) == 6, span
                assert_centred_on_weak(span)
                if span["right"] - span["left"] <= span["clientWidth"]:
                    cut = [p for p in frame.evaluate(WEAK_PARTS_JS) if not p["inside"]]
                    assert cut == [], (apartment, cut)
                assert not resize_without_reload(1280, 900)
                assert resize_without_reload(390, 844)
                assert_centred_on_weak(frame.evaluate(WEAK_SPAN_JS))
                frame.evaluate("(e) => { e.scrollLeft = 0; }")
                # Let the scroll event arrive (it fires with the next frame).
                page.evaluate(
                    "() => new Promise((r) => requestAnimationFrame(() => "
                    "requestAnimationFrame(r)))"
                )
                assert resize_without_reload(360, 844)
                assert resize_without_reload(390, 844)
                assert frame.evaluate("(e) => e.scrollLeft") == 0, "eigenes Verschieben bleibt"
                # Kreuzreview Runde 7, Nachprüfung B: Passt das Diagramm zwischendurch ganz
                # in den Rahmen, setzt der Browser die Verschiebung auf 0; beim Schmalerwerden
                # steht der Ausschnitt dann wieder über den schwachen Geräten, nicht bei 0.
                frame.evaluate("(e) => { e.scrollLeft = 150; }")
                page.evaluate(
                    "() => new Promise((r) => requestAnimationFrame(() => "
                    "requestAnimationFrame(r)))"
                )
                assert frame.evaluate("(e) => e.scrollLeft") > 0
                assert not resize_without_reload(1280, 900)
                assert frame.evaluate("(e) => e.scrollLeft") == 0
                assert resize_without_reload(390, 844)
                assert_centred_on_weak(frame.evaluate(WEAK_SPAN_JS))

            def open_menu(width: int) -> None:
                if width < 1024:
                    page.get_by_role("link", name="Menü öffnen").click()
                    expect(page.locator("#nav")).to_be_in_viewport()
                    # The drawer slides in: wait until it has arrived before measuring.
                    page.wait_for_function("""() => {
                        const sidebar = document.getElementById('sidebar');
                        return sidebar.getAnimations({subtree: true}).length === 0
                            && sidebar.getBoundingClientRect().left >= 0;
                    }""")

            capture(
                "/ui/funk", "seitenleiste",
                lambda: page.locator("#nav").get_by_role("link", name=re.compile("Zigbee-Netz")),
                "„Zigbee-Netz“ hat ein Symbol und steht mit Symbol und Text in einer Flucht "
                "mit den anderen Einträgen.",
                lambda width: [page.locator("#nav")],
                open_menu,
            )
            lefts = {round(left, 1) for _, _, left in nav_symbol_offsets(page)}
            assert len(lefts) == 1, lefts

            empty = ZigbeeTopology(
                taken_at=datetime.now(UTC) + timedelta(seconds=2), nodes=[], links=[],
            )
            send_snapshot(gateway, empty)
            capture(chart_url, "leer", lambda: page.get_by_text(
                "Die letzte Netzkarte enthält keine Geräte.", exact=False
            ))
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)


@pytest.mark.parametrize("width", [1440, 390])
def test_the_maintenance_audit_stays_inside_its_card(demo_server: BrowserDemo, width: int) -> None:
    """Acceptance of card 068303EB, second round: on 1440 px the command column
    was squeezed to a few letters ("uptim|e") and "Rückgabe" was cut off at the
    card's edge; on 390 px every value carries its column name."""

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.goto(demo_server.base + "/ui/maintenance")
        audit = page.locator("section[aria-labelledby=audit-heading]")
        expect(audit).to_contain_text("1 · Befehl meldet Fehler")
        expect(audit).to_contain_text("Von thermoctl abgelehnt: Basisstation im Probebetrieb")
        grants = page.locator("section[aria-labelledby=grants-heading]")
        expect(grants).to_contain_text("Ansehen, Prüfen und Stellprobe")
        layout = page.evaluate(
            """() => {
                const wrap = document.querySelector('#audit-heading ~ .table-wrap');
                const edge = wrap.getBoundingClientRect().right;
                const outside = [...wrap.querySelectorAll('td, td *')]
                    .filter(el => el.getBoundingClientRect().right > edge + 1)
                    .map(el => el.textContent.trim());
                const broken = [...wrap.querySelectorAll('.shell-command')]
                    .filter(el => !el.textContent.includes(' '))
                    .filter(el => el.getBoundingClientRect().height
                        > 2 * parseFloat(getComputedStyle(el).fontSize))
                    .map(el => el.textContent);
                const labels = [...wrap.querySelectorAll('tbody td')]
                    .filter(td => td.textContent.trim())
                    .map(td => getComputedStyle(td, '::before').content);
                return {outside, broken, labels, scroll: wrap.scrollWidth - wrap.clientWidth};
            }"""
        )
        assert layout["outside"] == [], layout
        assert layout["broken"] == [], layout
        assert layout["scroll"] <= 0, layout
        if width == 390:
            labelled = [label.startswith('"') and label != '""' for label in layout["labels"]]
            assert labelled and all(labelled), layout
        assert page.evaluate("document.documentElement.scrollWidth") == width
        browser.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_the_new_grant_row_is_marked_as_a_whole_card(demo_server: BrowserDemo, width: int) -> None:
    """Acceptance round 2 of card 068303EB: the grant just issued is the last row,
    and on a phone `tr:last-child` painted its card white around the marked cells."""

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.goto(demo_server.base + "/ui/maintenance")
        colours = page.evaluate(
            """() => {
                const rows = document.querySelectorAll('#audit-heading ~ .table-wrap tbody tr');
                const row = rows[rows.length - 1];
                row.classList.add('is-new');
                const probe = document.createElement('div');
                probe.style.background = 'var(--mint)';
                document.body.append(probe);
                return {row: getComputedStyle(row).backgroundColor,
                        cell: getComputedStyle(row.cells[0]).backgroundColor,
                        mint: getComputedStyle(probe).backgroundColor};
            }"""
        )
        assert colours["row"] == colours["mint"] == colours["cell"], colours
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_active_menu_entry_is_readable_and_the_sidebar_fills_a_long_page(
    demo_server: BrowserDemo, theme: str
) -> None:
    # Acceptance f-a8295936 (B5, B6): a dark screenshot showed a light pill and a short sidebar;
    # both came from the shot, not the page. This keeps the page honest.
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 700})
        page.goto(demo_server.base + "/ui/login")
        page.evaluate(f"document.documentElement.dataset.theme = '{theme}'")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")
        page.evaluate(f"document.documentElement.dataset.theme = '{theme}'")
        # The menu fades its colours over .15 s: a reading taken at once sees the old theme (the
        # "unreadable" finding was such a screenshot, taken in the middle of the fade).
        page.wait_for_timeout(400)
        active = page.locator("#nav a.nav-link.active")
        expect(active).to_have_count(1)
        ratio = page.evaluate(
            """() => {
                const link = document.querySelector('#nav a.nav-link.active');
                const canvas = document.createElement('canvas');
                const ctx = canvas.getContext('2d', { willReadFrequently: true });
                const lum = (css) => {
                    ctx.clearRect(0, 0, 1, 1); ctx.fillStyle = css; ctx.fillRect(0, 0, 1, 1);
                    return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).map(v => v / 255)
                        .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
                        .reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
                };
                const style = getComputedStyle(link);
                const pair = [lum(style.color), lum(style.backgroundColor)].sort((a, b) => b - a);
                return (pair[0] + 0.05) / (pair[1] + 0.05);
            }"""
        )
        assert ratio >= 4.5, (theme, ratio)
        sidebar = page.locator(".sidebar").bounding_box()
        assert sidebar is not None
        assert sidebar["height"] >= 700
        page.evaluate("document.body.style.minHeight = '2400px'; window.scrollTo(0, 1500)")
        scrolled = page.locator(".sidebar").bounding_box()
        assert scrolled is not None and scrolled["y"] == 0
        browser.close()


def test_starting_an_update_without_desired_state_names_what_is_missing(
    demo_server: BrowserDemo,
) -> None:
    """Card E6815845: the refusal stays on the confirm page and links the fix."""

    shots = os.environ.get("ROLLOUT_REFUSAL_SHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")

        page.goto(demo_server.base + "/ui/rollouts/new")
        page.fill("#version", "1.4.0")
        page.fill("#digest", "sha256:" + "c" * 64)
        page.check('input[name="apartment_ids"][value="lindenstr12-w06"]')
        page.get_by_role("button", name="Weiter").click()
        page.fill("#reason", "Monatliches Update")
        page.get_by_role("button", name="Rollout starten").click()

        alert = page.locator(".notice.error")
        expect(alert).to_contain_text("noch kein Sollzustand gespeichert")
        expect(page.locator("#reason")).to_have_value("Monatliches Update")
        link = alert.get_by_role("link", name=re.compile("Sollzustand für .* eintragen"))
        if shots:
            for scheme in ("light", "dark"):
                for width in (1440, 390):
                    page.emulate_media(color_scheme=scheme)
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_timeout(500)  # the sidebar slides out on narrow screens
                    demo._shoot_full_page(page, Path(shots) / f"refusal-{scheme}-{width}.png",
                                          width)
        link.click()
        page.wait_for_url("**/ui/apartments/lindenstr12-w06/desired-state/edit")
        browser.close()


@pytest.mark.parametrize(("width", "height"), [(1280, 900), (390, 844)])
def test_refusal_of_an_update_for_all_apartments_is_visible_without_scrolling(
    demo_server: BrowserDemo, width: int, height: int,
) -> None:
    """Card E6815845: a long selection must not push the refusal out of the window."""

    shots = os.environ.get("ROLLOUT_REFUSAL_SHOTS")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.goto(demo_server.base + "/ui/login")
        page.fill("#username", "demo")
        page.fill("#password", demo_server.password)
        page.click("#step-next")
        page.locator("#totp_code").press_sequentially(unused_totp(demo_server.totp))
        page.wait_for_url("**/ui/")

        page.goto(demo_server.base + "/ui/rollouts/new")
        page.fill("#version", "1.4.0")
        page.fill("#digest", "sha256:" + "c" * 64)
        boxes = page.locator('input[name="apartment_ids"]')
        for index in range(boxes.count()):
            boxes.nth(index).check()
        page.get_by_role("button", name="Weiter").click()
        page.fill("#reason", "Monatliches Update")
        page.get_by_role("button", name="Rollout starten").click()

        alert = page.locator(".notice.error")
        expect(alert).to_contain_text("Der Rollout wurde nicht gestartet")
        page.wait_for_timeout(500)  # the sidebar slides out on narrow screens
        if shots:
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                page.wait_for_timeout(500)  # colour transitions
                page.screenshot(path=str(Path(shots) / f"window-{scheme}-{width}.png"))
        assert page.evaluate("window.scrollY") == 0
        box = alert.bounding_box()
        assert box is not None and box["y"] >= 0
        assert box["y"] + box["height"] <= height, box
        browser.close()
