"""What `main` added to the login after the port began, against both servers:
a locked account and its codes, the maintenance access of an account that goes,
the way back to an apartment after the login, and the command channel of a
token that no longer counts."""

from __future__ import annotations

import re
import secrets
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pyotp
import pytest
from fleet.maintenance import (
    MaintenanceGrantRecord,
    MaintenanceTokenRecord,
)
from fleet.permissions import Permission
from fleet.storage import hash_token
from tests.conftest import set_apartment_token

import harness
import ui_support as ui
from test_ui_refusals import (  # noqa: F401 -- fixtures
    Side,
    now,
    refused,
    set_user,
    sides,
    stamp,
    with_passkey,
)

# --- A locked account and its codes --------------------------------------------

# One moment for both servers, so both name the same time.
_LOCKED_UNTIL = now() + timedelta(hours=2)


def locked(side: Side, name: str) -> tuple[ui.Account, ui.Browser]:
    account = side.account(name)
    browser = side.browser(account)
    set_user(side, account, "locked_until", stamp(_LOCKED_UNTIL))
    return account, browser


def column(side: Side, account: ui.Account, name: str) -> object:
    return side.db.scalar(f"SELECT {name} FROM ui_users WHERE id = :i", i=account.id)


def test_a_locked_account_cannot_confirm_itself(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, browser = locked(side, name)
        response = browser.act(
            "/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": account.code()}
        )
        # A code that is accepted would lift the lock.
        assert column(side, account, "locked_until") is not None
        assert column(side, account, "last_totp_step") is None
        return response

    answer = refused(scenario, 403, "Das Konto ist vorübergehend gesperrt. Versuchen Sie es nach ")
    assert "Ihre Identität wurde nicht bestätigt." in answer.text
    named = re.search(r"nach (.+?) erneut\.", answer.text)
    assert named and named.group(1).endswith(" Uhr")


def test_both_servers_name_the_same_end_of_the_lock(sides) -> None:
    texts = []
    for side in sides:
        account, browser = locked(side, "same-end")
        response = browser.act(
            "/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": account.code()}
        )
        found = re.search(r"Versuchen Sie es nach (.+?) erneut\.", response.text)
        assert found, f"{side.server.kind}: {response.status_code} {response.text[:300]}"
        texts.append(found.group(1))
    assert texts[0] == texts[1]


def test_the_end_of_the_lock_is_named_in_the_display_time_zone(sides) -> None:
    texts = []
    for side in sides:
        side.db.execute(
            "INSERT INTO fleet_settings (name, value) VALUES "
            "('FLEET_DISPLAY_TIMEZONE', 'Pacific/Auckland')"
        )
        try:
            account, browser = locked(side, "time-zone")
            response = browser.act(
                "/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": account.code()}
            )
            found = re.search(r"Versuchen Sie es nach (.+?) erneut\.", response.text)
            assert found, f"{side.server.kind}: {response.status_code} {response.text[:300]}"
            texts.append(found.group(1))
        finally:
            side.db.execute("DELETE FROM fleet_settings WHERE name = 'FLEET_DISPLAY_TIMEZONE'")
    assert texts[0] == texts[1]


def test_a_locked_account_cannot_change_its_password(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, browser = locked(side, name)
        before = column(side, account, "password_hash")
        response = browser.act("/ui/account/password", {
            "old_password": ui.PASSWORD, "new_password": "a new long password",
            "new_password_again": "a new long password", "totp_code": account.code(),
        })
        assert column(side, account, "password_hash") == before
        return response

    refused(scenario, 403, "Ihre Identität wurde nicht bestätigt.")


def test_a_locked_account_cannot_add_a_passkey(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, browser = locked(side, name)
        response = browser.act(
            "/ui/account/webauthn/register/begin", {"totp_code": account.code()}
        )
        assert column(side, account, "locked_until") is not None
        assert side.db.scalar(
            "SELECT COUNT(*) FROM ui_login_throttle WHERE ip = :k", k=f"confirm:{account.id}"
        ) == 0, "a locked account takes no attempt"
        return response

    assert refused(scenario, 403).json() == {"detail": "Re-authentication failed."}


@pytest.mark.parametrize(("path", "form"), [
    ("/ui/account/reauth", {"password": ui.PASSWORD}),
    ("/ui/account/password", {
        "old_password": ui.PASSWORD, "new_password": "a new long password",
        "new_password_again": "a new long password",
    }),
    ("/ui/account/webauthn/register/begin", {}),
], ids=["reauth", "password", "passkey"])
def test_a_wrong_code_counts_against_the_account(sides, path: str, form: dict) -> None:
    for side in sides:
        account = side.account(f"counted-{secrets.token_hex(4)}")
        browser = side.browser(account)
        browser.act(path, {**form, "totp_code": "000000x"})
        assert column(side, account, "failed_attempts") == 1, side.server.kind


def test_wrong_codes_lock_the_account_as_the_login_does(sides) -> None:
    for side in sides:
        account = side.account("locks")
        browser = side.browser(account)
        set_user(side, account, "failed_attempts", 49)
        set_user(side, account, "failure_window_started_at", stamp(now()))
        browser.act("/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": "000000x"})
        assert column(side, account, "locked_until") is not None, side.server.kind
        answer = browser.act(
            "/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": account.code()}
        )
        assert answer.status_code == 403, side.server.kind


# --- The maintenance access of an account ----------------------------------------


def seed_access(side: Side, user_id: int, username: str) -> str:
    """A personal token and a running grant, as the maintenance pages leave them."""

    moment = now()
    grant_id = secrets.token_hex(16)
    with side.db.storage.session() as session:
        session.add(MaintenanceTokenRecord(
            user_id=user_id, token_hash=hash_token(secrets.token_urlsafe(32)),
            created_at=moment, expires_at=moment + timedelta(days=30),
        ))
        session.add(MaintenanceGrantRecord(
            grant_id=grant_id, apartment_id="house-a", user_id=user_id, username=username,
            reason="r", classes="see", created_at=moment,
            expires_at=moment + timedelta(hours=1), payload="p", signature="s",
        ))
    return grant_id


def access(side: Side, grant_id: str, user_id: int) -> tuple[int, object, int, int]:
    """Tokens of the account, who revoked the grant, the requests that tell the
    gateway and the audit rows."""

    return (
        side.db.scalar(
            "SELECT COUNT(*) FROM maintenance_mcp_tokens WHERE user_id = :i", i=user_id
        ),
        side.db.scalar(
            "SELECT revoked_by FROM maintenance_grants WHERE grant_id = :g", g=grant_id
        ),
        side.db.scalar(
            "SELECT COUNT(*) FROM maintenance_requests WHERE body LIKE :g", g=f"%{grant_id}%"
        ),
        side.db.scalar(
            "SELECT COUNT(*) FROM maintenance_audit WHERE grant_id = :g AND status = 'revoked'",
            g=grant_id,
        ),
    )


def administrator(side: Side, name: str) -> ui.Browser:
    return side.browser(side.account(name, side.admin_role))


def test_removing_an_account_ends_its_maintenance_access(sides) -> None:
    for side in sides:
        admin = administrator(side, "remover")
        account = side.account("leaving")
        bystander = side.account("staying")
        grant = seed_access(side, account.id, account.username)
        kept = seed_access(side, bystander.id, bystander.username)
        assert admin.act(f"/ui/users/{account.id}/delete").status_code == 303
        assert access(side, grant, account.id) == (0, account.username, 1, 1), side.server.kind
        assert access(side, kept, bystander.id) == (1, None, 0, 0), side.server.kind


def invite(side: Side, admin: ui.Browser, name: str) -> None:
    created = admin.act("/ui/users/invite", {"username": name, "role_id": side.member_role})
    token = re.search(r"/ui/invite/([A-Za-z0-9_\-]{43})", created.text).group(1)
    visitor = ui.Browser(side.server)
    page = visitor.get(f"/ui/invite/{token}")
    secret = re.search(r'name="totp_secret" value="([A-Z2-7]{32})"', page.text).group(1)
    signature = re.search(r'name="totp_signature" value="([0-9a-f]{64})"', page.text).group(1)
    answered = visitor.post(f"/ui/invite/{token}", {
        "password": ui.PASSWORD, "password_confirm": ui.PASSWORD, "totp_secret": secret,
        "totp_signature": signature, "totp_code": pyotp.TOTP(secret).now(),
        "pre_csrf": visitor.cookies["fleet_ui_pre_csrf"],
    })
    assert answered.status_code == 303, answered.text


def test_a_new_account_inherits_no_maintenance_access(sides) -> None:
    for side in sides:
        admin = administrator(side, "inviter")
        # Rows left behind under numbers a new account may get.
        highest = side.db.scalar("SELECT MAX(id) FROM ui_users")
        leftovers = {i: seed_access(side, i, "gone") for i in range(highest + 1, highest + 80)}
        invite(side, admin, "newcomer")
        new = side.db.scalar("SELECT id FROM ui_users WHERE username = 'newcomer'")
        assert access(side, leftovers[new], new) == (0, "gone", 1, 1), side.server.kind


# Stricter than Python, which only refuses at the next use (docs/entscheidungen.md):
# the Rust server ends the access when the permission is taken away.


def maintainer(side: Side, name: str) -> tuple[ui.Account, int, str]:
    role = side.db.role(f"role-{name}", {Permission.MAINTENANCE_MCP})
    account = side.account(name, role)
    return account, role, seed_access(side, account.id, account.username)


def test_a_role_without_the_permission_ends_the_access(sides) -> None:
    rust = sides[1]
    admin = administrator(rust, "demoter")
    account, _, grant = maintainer(rust, "demoted")
    answer = admin.act(f"/ui/users/{account.id}/role", {"role_id": rust.member_role})
    assert answer.status_code == 303
    assert access(rust, grant, account.id) == (0, account.username, 1, 1)


def test_a_role_that_keeps_the_permission_keeps_the_access(sides) -> None:
    rust = sides[1]
    admin = administrator(rust, "mover")
    account, _, grant = maintainer(rust, "moved")
    other = rust.db.role("other-maintainers", {Permission.MAINTENANCE_MCP})
    assert admin.act(f"/ui/users/{account.id}/role", {"role_id": other}).status_code == 303
    assert access(rust, grant, account.id) == (1, None, 0, 0)


def test_editing_the_permission_out_of_a_role_ends_the_access_of_its_accounts(sides) -> None:
    rust = sides[1]
    admin = administrator(rust, "editor")
    account, role, grant = maintainer(rust, "edited")
    second = rust.account("edited-too", role)
    second_grant = seed_access(rust, second.id, second.username)
    bystander, _, kept = maintainer(rust, "untouched")

    kept_permission = admin.act(f"/ui/users/roles/{role}/edit", {
        "name": "role-edited", "permissions": "maintenance.mcp",
    })
    assert kept_permission.status_code == 303
    assert access(rust, grant, account.id) == (1, None, 0, 0)

    answer = admin.act(f"/ui/users/roles/{role}/edit", {"name": "role-edited"})
    assert answer.status_code == 303
    assert access(rust, grant, account.id) == (0, account.username, 1, 1)
    assert access(rust, second_grant, second.id) == (0, second.username, 1, 1)
    assert access(rust, kept, bystander.id) == (1, None, 0, 0)


# --- Back to the apartment after the login ---------------------------------------

_APARTMENT = "/ui/apartments/house%207/a-1"


@pytest.mark.parametrize("path", [
    _APARTMENT, "/ui/apartments/a-1/commands/agent_restart/confirm", "/ui/apartments/w%C3%BC",
    "/ui/apartments/a%3Fb", "/ui/apartments/a%22b%3Bc",
    "/ui/apartments/a%23b", "/ui/apartments/a%5Cb", "/ui/apartments/a%09b",
])
def test_a_link_to_an_apartment_is_remembered(refused, path: str) -> None:
    answer = refused(lambda side, name: side.browser().get(path), 303)
    assert "fleet_ui_return_to=" in answer.headers["set-cookie"]


def test_a_dead_session_on_an_apartment_page_is_remembered_too(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser()
        browser.cookies["fleet_ui_session"] = "nobody"
        return browser.get(_APARTMENT)

    answer = refused(scenario, 303)
    assert "fleet_ui_return_to=" in answer.headers["set-cookie"]


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/ui/users"), ("GET", "/ui/apartments"), ("GET", "/ui/account"),
    ("POST", "/ui/apartments/a-1/faults/acknowledge"),
])
def test_nothing_else_is_remembered(refused, method: str, path: str) -> None:
    answer = refused(lambda side, name: side.browser().request(method, path), 303)
    assert "set-cookie" not in answer.headers


@pytest.mark.parametrize("path", [_APARTMENT, "/ui/apartments/w%C3%BC%20x"])
def test_the_login_leads_back_to_the_apartment(refused, path: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser()
        browser.get(path)
        return browser.login(account)

    assert refused(scenario, 303).headers["location"].startswith("/ui/apartments/")


def test_a_passkey_login_leads_back_too(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name)
        browser = side.browser()
        browser.get(_APARTMENT)
        return browser.passkey_login(account, credential)

    assert refused(scenario, 303).headers["location"] == "/ui/apartments/house%207/a-1"


@pytest.mark.parametrize("value", [
    "/ui/users", "https://evil.example/ui/apartments/a", "//evil.example/", "",
    "/ui/apartments", '"/ui/apartments/quoted"',
])
def test_the_login_never_leads_elsewhere(refused, value: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser()
        browser.cookies["fleet_ui_return_to"] = value
        return browser.login(account)

    refused(scenario, 303)


def test_a_failed_login_keeps_the_way_back(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser()
        browser.get(_APARTMENT)
        response = browser.login(account, password="wrong password")
        assert "fleet_ui_return_to" in browser.cookies
        return response

    refused(scenario, 401)


# --- Refusals and confirmations a person reads ------------------------------------

_HTML = {"Accept": "text/html,application/xhtml+xml"}
_STALE = "Das passt nicht zum aktuellen Stand. Laden Sie die Seite neu."
_NOT_SAVED = "Der Passkey wurde nicht gespeichert. Versuchen Sie es noch einmal."


@pytest.mark.parametrize(("path", "form", "message"), [
    ("/ui/account/webauthn/register/complete",
     {"challenge_id": "x", "credential_json": "{}", "label": "x"}, _STALE),
    ("/ui/account/webauthn/delete", {"credential_id": "not hex"}, _STALE),
    ("/ui/account/webauthn/register/complete",
     {"challenge_id": "999999", "credential_json": "{}", "label": "x"}, _NOT_SAVED),
], ids=["no_number", "no_credential", "not_saved"])
def test_a_browser_reads_why_a_form_was_refused(
    refused, path: str, form: dict, message: str
) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser(side.account(name))
        return browser.post(path, {"csrf_token": browser.csrf(), **form}, headers=_HTML)

    refused(scenario, 400, message)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_browser_is_told_that_a_role_is_gone(refused, method: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser(side.account(name, side.admin_role))
        form = {"csrf_token": browser.csrf(), "name": "gone"} if method == "POST" else None
        return browser.request(method, "/ui/users/roles/999999/edit", form, headers=_HTML)

    refused(scenario, 404, "Seite nicht gefunden")


@pytest.mark.parametrize("change", ["role_deleted", "invitation_revoked", "account_deleted"])
def test_a_change_names_its_confirmation(sides, change: str) -> None:
    locations = []
    for side in sides:
        admin = administrator(side, f"confirms-{change}")
        if change == "role_deleted":
            number = side.db.role("unused-role", {Permission.VIEW})
            path = f"/ui/users/roles/{number}/delete"
        elif change == "invitation_revoked":
            admin.act("/ui/users/invite", {"username": "revoked", "role_id": side.member_role})
            number = side.db.scalar("SELECT id FROM ui_invitations WHERE username = 'revoked'")
            path = f"/ui/users/invitations/{number}/revoke"
        else:
            path = f"/ui/users/{side.account('deleted').id}/delete"
        answer = admin.act(path)
        assert answer.status_code == 303, f"{side.server.kind}: {answer.text[:300]}"
        locations.append(answer.headers["location"])
    assert locations[0] == locations[1]


# --- The command channel ---------------------------------------------------------


@pytest.mark.parametrize("change", ["rotated", "removed"])
def test_an_open_command_stream_ends_with_its_token(tmp_path: Path, change: str) -> None:
    for kind in ("python", "rust"):
        url = harness.new_database(tmp_path / f"{kind}.db")
        database = ui.Database(url)
        token = f"agent_stream_{secrets.token_urlsafe(16)}"
        set_apartment_token(database.storage, "stream", token)
        server = ui.new_server(
            kind, url, tmp_path / kind, {"FLEET_COMMANDS_SSE_PING_INTERVAL_S": "0.5"}
        )
        try:
            bearer = {"Authorization": f"Bearer {token}"}
            with httpx.stream(
                "GET", f"{server.base}/v1/commands", headers=bearer, timeout=30
            ) as response:
                assert response.status_code == 200
                chunks = response.iter_raw()
                next(chunks)
                database.execute(
                    "UPDATE apartments SET token_hash = :h WHERE id = 'stream'",
                    h=hash_token("another") if change == "rotated" else None,
                )
                started = time.monotonic()
                for _ in chunks:
                    assert time.monotonic() - started < 15, f"{kind}: the stream stays open"
            after = httpx.get(f"{server.base}/v1/commands?wait=0", headers=bearer, timeout=30)
            assert after.status_code in (401, 403), f"{kind}: {after.status_code}"
        finally:
            server.stop()
