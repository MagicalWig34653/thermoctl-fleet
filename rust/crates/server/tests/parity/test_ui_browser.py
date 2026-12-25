"""The login in a real browser. Chromium talks to one address; behind it the
Python server shows the pages (the Rust ones are placeholders until the
templates are ported) and either server answers the forms: login, passkeys,
own account, user management. Both run on the same database.

What an account sees after a login by the Rust server is what it sees after
one by the Python server, for every role and every way to log in.

Needs Playwright with Chromium; skipped without. `FLEET_RUST_LOGIN_SCREENSHOTS`
names a directory for pictures."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fleet.permissions import Permission
from tools import docs_screenshots as demo

import harness
import ui_support as ui

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import (  # noqa: E402
    Browser,
    BrowserContext,
    Error,
    Page,
    expect,
    sync_playwright,
)

ROLES = {
    "Lesen": {Permission.VIEW},
    "Störungsdienst": {Permission.VIEW, Permission.FAULTS_ACKNOWLEDGE, Permission.COMMANDS_SEND},
    "Verwaltung": set(Permission),
}
PAGES = ("/ui/", "/ui/apartments", "/ui/inventory", "/ui/users", "/ui/settings", "/ui/rollouts")
APARTMENT = "/ui/apartments/parkallee3-w02"
COMMANDS = APARTMENT + "?ansicht=wartung"
FORMS = ("/ui/login", "/ui/logout", "/ui/account", "/ui/users", "/ui/invite")


class Front:
    """One address for the browser. `forms` is the server that answers them."""

    def __init__(self) -> None:
        self.pages = self.forms = ""
        self.answered: list[tuple[str, int]] = []
        front = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self) -> None:
                form = self.command == "POST" and self.path.startswith(FORMS)
                length = int(self.headers.get("Content-Length") or 0)
                answer = httpx.request(
                    self.command, (front.forms if form else front.pages) + self.path,
                    content=self.rfile.read(length), timeout=60,
                    headers=[(k, v) for k, v in self.headers.items()
                             if k.lower() not in ("connection", "accept-encoding")],
                )
                if form:
                    front.answered.append((self.path, answer.status_code))
                self.send_response(answer.status_code)
                for name, value in answer.headers.multi_items():
                    if name not in ("content-length", "transfer-encoding", "connection",
                                    "server", "date"):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content)

            do_GET = do_POST = handle_one

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://localhost:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@dataclass
class World:
    front: Front
    servers: dict[str, harness.Server]
    database: ui.Database
    roles: dict[str, int]
    browser: Browser


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    root: Path = tmp_path_factory.mktemp("browser")
    front = Front()
    servers: dict[str, harness.Server] = {}
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Error as error:
                pytest.skip(f"no Chromium: {error.message.splitlines()[0]}")
            demo.seed(f"sqlite:///{root / 'fleet.db'}")
            url = harness.database_url(root / "fleet.db")
            database = ui.Database(url)
            roles = {name: database.role(name, granted) for name, granted in ROLES.items()}
            # The last account that manages users cannot be removed.
            database.account("standing", roles["Verwaltung"])
            env = {
                "FLEET_WEBAUTHN_RP_ID": "localhost",
                "FLEET_WEBAUTHN_ORIGIN": front.base,
                # All logins of this module come from one address.
                "FLEET_UI_IP_THROTTLE_THRESHOLD": "1000",
            }
            for kind in ("python", "rust"):
                servers[kind] = ui.new_server(kind, url, root / kind, env)
            front.pages = servers["python"].base
            yield World(front, servers, database, roles, browser)
            browser.close()
    finally:
        front.server.shutdown()
        for server in servers.values():
            server.stop()


def password_and_code(page: Page, base: str, account: ui.Account, step: int) -> None:
    page.goto(base + "/ui/login")
    page.locator("#username").fill(account.username)
    page.locator("#password").fill(ui.PASSWORD)
    page.locator("#step-next").click()
    page.locator("#totp_code").press_sequentially(account.code(step))
    expect(page).to_have_url(re.compile(r"/ui/$"))


def add_passkey(context: BrowserContext, page: Page, base: str, account: ui.Account) -> None:
    cdp = context.new_cdp_session(page)
    cdp.send("WebAuthn.enable")
    cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
        "protocol": "ctap2", "transport": "internal", "hasResidentKey": True,
        "hasUserVerification": True, "isUserVerified": True,
        "automaticPresenceSimulation": True,
    }})
    page.goto(base + "/ui/account")
    page.locator("#authenticator").click()
    page.get_by_role("link", name="Identität bestätigen").first.click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Passwort", exact=True).fill(ui.PASSWORD)
    dialog.get_by_label("Code aus der Authenticator-App").fill(account.code())
    dialog.get_by_role("button", name="Identität bestätigen").click()
    expect(dialog).to_have_count(0)
    passkeys = page.get_by_role("region", name="Passkeys")
    passkeys.get_by_label("Bezeichnung").fill("Dieses Gerät")
    passkeys.get_by_role("button", name="Passkey hinzufügen").click()
    expect(passkeys.get_by_text("Dieses Gerät")).to_be_visible()


def rights(page: Page, base: str, account: ui.Account) -> dict[str, Any]:
    """What this login may do: the status of the pages, and on each one the
    links and buttons."""

    seen: dict[str, Any] = {}
    for path in (*PAGES, APARTMENT, COMMANDS):
        response = page.goto(base + path)
        assert response is not None
        controls = page.locator("a:visible, button:visible").all_inner_texts()
        names = [" ".join(text.split()).replace(account.username, "<name>") for text in controls]
        # "vor 2 Minuten" may move on between two visits.
        seen[path] = (response.status, [re.sub(r"\d+", "0", name) for name in names])
    seen["commands"] = page.locator("a[href*='/commands/'][href$='/confirm']").count()
    return seen


@pytest.mark.parametrize("role", ROLES)
def test_every_way_to_log_in_gives_the_rights_of_the_role(world: World, role: str) -> None:
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    pictures = os.environ.get("FLEET_RUST_LOGIN_SCREENSHOTS")
    base = world.front.base
    for kind, server in world.servers.items():
        world.front.forms = server.base
        world.front.answered.clear()
        account = world.database.account(f"{kind}-{len(role)}", world.roles[role])
        context = world.browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.set_default_timeout(20000)
        password_and_code(page, base, account, -1)
        seen[kind, "password"] = rights(page, base, account)

        add_passkey(context, page, base, account)
        context.clear_cookies()
        page.goto(base + "/ui/login")
        page.get_by_role("button", name="Mit Passkey anmelden").click()
        expect(page).to_have_url(re.compile(r"/ui/$"))
        seen[kind, "passkey"] = rights(page, base, account)
        if pictures:  # the last page: the apartment with its commands
            Path(pictures).mkdir(parents=True, exist_ok=True)
            page.evaluate("document.fonts.ready")
            page.screenshot(path=Path(pictures) / f"{kind}-{role}.png", full_page=True)

        # The server under test, and no other, answered the forms.
        assert ("/ui/login", 303) in world.front.answered
        assert ("/ui/login/passkey", 303) in world.front.answered
        assert ("/ui/account/webauthn/register/complete", 303) in world.front.answered

        page.goto(base + "/ui/account")
        page.get_by_role("button", name="Kontomenü öffnen").click()
        menu = page.get_by_role("navigation", name="Kontomenü")
        menu.get_by_role("button", name="Abmelden").click()
        expect(page).to_have_url(re.compile(r"/ui/login$"))
        context.close()
        # The next one finds the same list of users.
        removed = world.database.storage.remove_ui_user(account.id, datetime.now(UTC))
        assert removed.name == "OK"

    expected = seen["python", "password"]
    for way, found in seen.items():
        assert found == expected, way
    assert bool(expected.pop("commands")) == (Permission.COMMANDS_SEND in ROLES[role])
    allowed = {path for path, (status, _) in expected.items() if status == 200}
    assert ("/ui/users" in allowed) == (Permission.USERS_MANAGE in ROLES[role])
    assert ("/ui/settings" in allowed) == (Permission.SETTINGS_MANAGE in ROLES[role])
