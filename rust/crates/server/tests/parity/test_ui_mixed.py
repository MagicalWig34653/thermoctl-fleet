"""Mixed operation of the login: both servers on **one** database. What one
of them made (session, authenticator secret, passkey) works in the other,
expires there and is revoked there, in both directions."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fleet.permissions import Permission
from fleet.storage import hash_token
from fleet.totp_crypto import decrypt_secret, load_totp_key

import harness
import ui_support as ui

DIRECTIONS = [("python", "rust"), ("rust", "python")]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("mixed")
    url = harness.new_database(root / "fleet.db")
    database = ui.Database(url)
    role = database.role("member", {Permission.VIEW})
    admin = database.role("admin", set(Permission))
    servers: dict[str, harness.Server] = {}
    try:
        for kind in ("python", "rust"):
            servers[kind] = ui.new_server(kind, url, root / kind, {})
        yield servers, database, role, admin
    finally:
        for server in servers.values():
            server.stop()


@pytest.fixture(params=DIRECTIONS, ids=["python-to-rust", "rust-to-python"])
def pair(request, world):
    servers, database, role, admin = world
    made, used = request.param
    name = f"{made}-{request.node.name}"[:60].lower() + f"-{secrets.token_hex(4)}"
    account = database.account(name, role)
    return servers[made], servers[used], database, account, admin


def moved(browser: ui.Browser, server: harness.Server) -> ui.Browser:
    """The same browser, now answered by the other server."""

    other = ui.Browser(server, browser.address)
    other.cookies = dict(browser.cookies)
    return other


def test_a_session_works_in_the_other_server(pair) -> None:
    made, used, database, account, _ = pair
    browser = ui.Browser(made)
    assert browser.login(account).status_code == 303
    assert moved(browser, used).logged_in()
    row = ui.Session(browser.cookies["fleet_ui_session"], browser.csrf())
    assert database.session_row(row, "user_agent") == "Mozilla/5.0 Firefox/130"
    # The token of the login is the one the other server asks for.
    other = moved(browser, used)
    assert other.act("/ui/account/profile", {"display_name": "Anna"}).status_code == 303


@pytest.mark.parametrize(
    "column_and_age", [("expires_at", 1), ("last_seen_at", 3601)], ids=["absolute", "idle"]
)
def test_a_session_expires_in_the_other_server(pair, column_and_age) -> None:
    made, used, database, account, _ = pair
    column, seconds = column_and_age
    browser = ui.Browser(made)
    assert browser.login(account).status_code == 303
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=seconds)
    database.execute(
        f"UPDATE ui_sessions SET {column} = :at WHERE user_id = :u",
        at=past.strftime("%Y-%m-%d %H:%M:%S.%f"), u=account.id,
    )
    assert not moved(browser, used).logged_in()


def test_logout_in_the_other_server_ends_the_session(pair) -> None:
    made, used, _, account, _ = pair
    browser = ui.Browser(made)
    assert browser.login(account).status_code == 303
    token = browser.cookies["fleet_ui_session"]
    assert moved(browser, used).act("/ui/logout").status_code == 303
    browser.cookies["fleet_ui_session"] = token
    assert not browser.logged_in()


def test_revoking_all_other_devices_in_the_other_server(pair) -> None:
    made, used, _, account, _ = pair
    first, second = ui.Browser(made), ui.Browser(used)
    assert first.login(account).status_code == 303
    assert second.login(account, step=1).status_code == 303
    assert second.act("/ui/account/devices/revoke").status_code == 303
    assert not first.logged_in()
    assert second.logged_in()


@pytest.mark.parametrize("action", ["lock", "delete"])
def test_an_administrator_ends_sessions_from_the_other_server(pair, action: str) -> None:
    made, used, database, account, admin_role = pair
    browser = ui.Browser(made)
    assert browser.login(account).status_code == 303
    admin = ui.Browser(used)
    admin.use(database.session(database.account(f"boss-{secrets.token_hex(8)}", admin_role)))
    assert admin.act(f"/ui/users/{account.id}/{action}").status_code == 303
    assert not browser.logged_in()
    assert not moved(browser, used).logged_in()
    refused = ui.Browser(made).login(account, step=1)
    assert refused.status_code == 401


def test_a_used_code_is_used_up_for_both(pair) -> None:
    made, used, _, account, _ = pair
    code = account.code()
    assert ui.Browser(made).login(account, code=code).status_code == 303
    assert ui.Browser(used).login(account, code=code).status_code == 401


def test_a_new_authenticator_secret_works_in_the_other_server(pair) -> None:
    made, used, database, account, _ = pair
    browser = ui.Browser(made)
    session = browser.use(database.session(account))
    proof = {"password": ui.PASSWORD, "totp_code": account.code(-1)}
    assert browser.act("/ui/account/reauth", proof).status_code == 303
    assert browser.act("/ui/account/totp/start").status_code == 303
    pending = database.session_row(session, "pending_totp_secret")
    context = f"fleet-totp-enrolment:{hash_token(session.token)}".encode()
    old_secret, account.secret = account.secret, decrypt_secret(
        pending, context, load_totp_key(ui.TOTP_KEY)
    )
    # Started on one server, confirmed on the other.
    confirmed = moved(browser, used).act(
        "/ui/account/totp/confirm", {"totp_code": account.code(-1)}
    )
    assert confirmed.status_code == 303, confirmed.text
    assert ui.Browser(made).login(account).status_code == 303
    assert ui.Browser(used).login(account, step=1).status_code == 303
    account.secret = old_secret
    assert ui.Browser(used).login(account, step=1).status_code == 401


def test_a_passkey_of_one_server_logs_in_at_the_other_and_back(pair) -> None:
    made, used, database, account, _ = pair
    browser = ui.Browser(made)
    browser.use(database.session(account))
    response, credential = browser.register_passkey(account)
    assert response.status_code == 303, response.text

    def stored_count() -> int:
        return database.scalar(
            "SELECT sign_count FROM webauthn_credentials WHERE user_id = :u", u=account.id
        )

    for number, server in enumerate((used, made, used), start=1):
        assert ui.Browser(server).passkey_login(account, credential).status_code == 303
        assert stored_count() == number
    # As a second factor after the password, too.
    second = ui.Browser(used)
    form, _ = second.passkey_assertion(account, credential, path="/ui/login/webauthn/begin")
    response = second.post(
        "/ui/login", {"username": account.username, "password": ui.PASSWORD, **form}
    )
    assert response.status_code == 303
    # A counter the other server has already seen means a copy.
    account.authenticator._credentials[credential].sign_count = 0
    assert ui.Browser(made).passkey_login(account, credential).status_code == 401


@pytest.mark.parametrize("statement", ["none", "self"])
@pytest.mark.parametrize("algorithm", ui.ALGORITHMS)
def test_every_offered_kind_of_passkey_works_in_both(pair, algorithm: str, statement: str) -> None:
    made, used, database, account, _ = pair
    account.authenticator = ui.KeyAuthenticator(algorithm=algorithm, statement=statement)
    browser = ui.Browser(made)
    browser.use(database.session(account))
    response, credential = browser.register_passkey(account)
    assert response.status_code == 303, response.text
    for server in (used, made):
        assert ui.Browser(server).passkey_login(account, credential).status_code == 303
    second = ui.Browser(used)
    form, _ = second.passkey_assertion(account, credential, path="/ui/login/webauthn/begin")
    response = second.post(
        "/ui/login", {"username": account.username, "password": ui.PASSWORD, **form}
    )
    assert response.status_code == 303


def test_a_challenge_of_one_server_is_answered_at_the_other(pair) -> None:
    made, used, database, account, _ = pair
    browser = ui.Browser(made)
    browser.use(database.session(account))
    response, credential = browser.register_passkey(account)
    assert response.status_code == 303
    start = ui.Browser(made)
    form, _ = start.passkey_assertion(account, credential)
    assert moved(start, used).post("/ui/login/passkey", form).status_code == 303
    # ... and is used up for the server that issued it.
    assert start.post("/ui/login/passkey", form).status_code == 401


def test_a_passkey_removed_in_the_other_server_is_gone(pair) -> None:
    made, used, database, account, _ = pair
    browser = ui.Browser(made)
    browser.use(database.session(account))
    response, credential = browser.register_passkey(account)
    assert response.status_code == 303
    other = moved(browser, used)
    proof = {"password": ui.PASSWORD, "totp_code": account.code(1)}
    assert other.act("/ui/account/reauth", proof).status_code == 303
    removed = other.act("/ui/account/webauthn/delete", {"credential_id": credential.hex()})
    assert removed.status_code == 303
    assert removed.headers["location"] == "/ui/account?saved=passkey_removed#passkeys"
    assert ui.Browser(made).passkey_login(account, credential).status_code == 401


def test_an_invitation_of_one_server_is_accepted_at_the_other(pair) -> None:
    import re

    import pyotp

    made, used, database, account, admin_role = pair
    admin = ui.Browser(made)
    admin.use(database.session(database.account(f"boss-{secrets.token_hex(8)}", admin_role)))
    name = f"new-{secrets.token_hex(8)}"
    created = admin.act("/ui/users/invite", {"username": name, "role_id": account.role_id})
    assert created.status_code == 200, created.text
    token = re.search(r"/ui/invite/([A-Za-z0-9_\-]{43})", created.text).group(1)

    visitor = ui.Browser(used)
    page = visitor.get(f"/ui/invite/{token}")
    assert page.status_code == 200
    secret = re.search(r'name="totp_secret" value="([A-Z2-7]{32})"', page.text).group(1)
    signature = re.search(r'name="totp_signature" value="([0-9a-f]{64})"', page.text).group(1)
    pre_csrf = visitor.cookies["fleet_ui_pre_csrf"]
    answered = visitor.post(f"/ui/invite/{token}", {
        "password": ui.PASSWORD, "password_confirm": ui.PASSWORD, "totp_secret": secret,
        "totp_signature": signature, "totp_code": pyotp.TOTP(secret).now(), "pre_csrf": pre_csrf,
    })
    assert answered.status_code == 303, answered.text
    new = ui.Account(0, name, secret, account.role_id)
    assert ui.Browser(made).login(new, step=1).status_code == 303
    assert visitor.get(f"/ui/invite/{token}").status_code == 404
