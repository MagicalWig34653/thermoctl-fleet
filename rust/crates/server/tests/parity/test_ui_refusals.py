"""One test per refusal, each against both servers (each on its own database,
filled the same way): the same status, headers, cookies and sentence."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pyotp
import pytest
from fleet.permissions import Permission
from fleet.storage import MANUAL_LOCK_UNTIL, hash_token
from fleet.totp_crypto import decrypt_secret, load_totp_key

import harness
import ui_support as ui

_numbers = itertools.count(1)


@dataclass
class Side:
    server: harness.Server
    db: ui.Database
    member_role: int
    admin_role: int

    def account(self, name: str, role: int | None = None) -> ui.Account:
        return self.db.account(name, self.member_role if role is None else role)

    def browser(self, account: ui.Account | None = None) -> ui.Browser:
        browser = ui.Browser(self.server)
        if account is not None:
            browser.use(self.db.session(account))
        return browser


@pytest.fixture(scope="module")
def sides(tmp_path_factory: pytest.TempPathFactory):
    root: Path = tmp_path_factory.mktemp("refusals")
    result: list[Side] = []
    try:
        for kind in ("python", "rust"):
            url = harness.new_database(root / f"{kind}.db")
            database = ui.Database(url)
            member = database.role("member", set())
            admin = database.role("admin", set(Permission))
            server = ui.new_server(kind, url, root / kind, {})
            result.append(Side(server, database, member, admin))
        yield result
    finally:
        for side in result:
            side.server.stop()


Scenario = Callable[[Side, str], httpx.Response]


@pytest.fixture
def refused(sides):
    def run(scenario: Scenario, status: int, message: str | None = None) -> httpx.Response:
        name = f"case-{next(_numbers)}"
        python, rust = (scenario(side, name) for side in sides)
        assert python.status_code == status, f"python {python.status_code} {python.text[:300]}"
        ui.assert_same(python, rust, message)
        return rust

    return run


PASSKEY_FAILED = "Anmeldung fehlgeschlagen. Dieser Passkey wurde nicht erkannt."
LOGIN_FAILED = (
    "Anmeldung fehlgeschlagen. Bitte Benutzername, Passwort und Bestätigungscode prüfen."
)


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def set_user(side: Side, account: ui.Account, column: str, value: object) -> None:
    side.db.execute(f"UPDATE ui_users SET {column} = :v WHERE id = :i", v=value, i=account.id)


# --- Sessions ---------------------------------------------------------------


def probe(browser: ui.Browser) -> httpx.Response:
    return browser.post("/ui/account/totp/cancel", {"csrf_token": "x"})


def test_without_a_cookie(refused) -> None:
    refused(lambda side, name: probe(side.browser()), 303)


def test_with_a_token_nobody_issued(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser()
        browser.cookies["fleet_ui_session"] = secrets.token_urlsafe(32)
        return probe(browser)

    refused(scenario, 303)


@pytest.mark.parametrize("change", [
    "expires", "idle", "user_deleted", "locked_by_hand",
])
def test_a_session_that_no_longer_counts(refused, change: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser(account)
        if change == "expires":
            side.db.execute(
                "UPDATE ui_sessions SET expires_at = :v WHERE user_id = :i",
                v=stamp(now() - timedelta(seconds=1)), i=account.id,
            )
        elif change == "idle":
            side.db.execute(
                "UPDATE ui_sessions SET last_seen_at = :v WHERE user_id = :i",
                v=stamp(now() - timedelta(seconds=3601)), i=account.id,
            )
        elif change == "user_deleted":
            side.db.execute("DELETE FROM ui_users WHERE id = :i", i=account.id)
        else:
            set_user(side, account, "locked_until", stamp(MANUAL_LOCK_UNTIL))
        return probe(browser)

    refused(scenario, 303)


def test_a_temporary_lock_leaves_the_session(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser(account)
        set_user(side, account, "locked_until", stamp(now() + timedelta(hours=1)))
        return browser.act("/ui/account/totp/cancel")

    refused(scenario, 303)


@pytest.mark.parametrize("token", [None, "", "wrong"], ids=["missing", "empty", "wrong"])
def test_a_form_without_the_sessions_token(refused, token: str | None) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser(side.account(name))
        form = {} if token is None else {"csrf_token": token}
        return browser.post("/ui/account/profile", {"display_name": "x", **form})

    refused(scenario, 403)


def test_the_token_of_another_session(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        other = side.db.session(account)
        return side.browser(account).post("/ui/logout", {"csrf_token": other.csrf})

    refused(scenario, 403)


def test_a_permission_the_role_does_not_have(refused) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act("/ui/users/1/lock"), 403)


def test_a_role_that_is_gone_grants_nothing(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        role = side.db.role(name, set(Permission))
        browser = side.browser(side.account(name, role))
        # Keeps the number taken, so that no later role inherits the rows.
        side.db.role(f"{name}-keeper", set())
        side.db.remove_despite_references("DELETE FROM ui_roles WHERE id = :i", i=role)
        return browser.act("/ui/users/1/lock")

    refused(scenario, 403)


# --- Before the login -------------------------------------------------------


@pytest.mark.parametrize("case", ["no_cookie", "no_field", "differ"])
@pytest.mark.parametrize("path", [
    "/ui/login", "/ui/login/passkey", "/ui/login/passkey/begin", "/ui/login/webauthn/begin",
])
def test_a_form_without_the_token_before_login(refused, path: str, case: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser()
        form = {"username": "a", "password": "b", "pre_csrf": "one"}
        if case != "no_cookie":
            browser.cookies["fleet_ui_pre_csrf"] = "one" if case == "no_field" else "two"
        if case == "no_field":
            del form["pre_csrf"]
        return browser.post(path, form)

    # A required field that is missing is refused before the token check.
    refused(scenario, 422 if case == "no_field" else 403)


def test_an_unknown_name(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        return side.browser().login(ui.Account(0, "nobody", pyotp.random_base32(), 0))

    refused(scenario, 401, LOGIN_FAILED)


@pytest.mark.parametrize("wrong", [
    {"password": "wrong password"}, {"code": "000000x"}, {"code": ""}, {"step": -3},
    {"step": 3},
], ids=["password", "code", "no_code", "old_code", "future_code"])
def test_wrong_credentials_count_as_a_failure(sides, refused, wrong: dict) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        response = side.browser().login(account, **wrong)
        assert side.db.scalar("SELECT failed_attempts FROM ui_users WHERE id = :i",
                              i=account.id) == 1
        return response

    refused(scenario, 401, LOGIN_FAILED)


def test_a_code_used_before(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        code = account.code()
        assert side.browser().login(account, code=code).status_code == 303
        return side.browser().login(account, code=code)

    refused(scenario, 401, LOGIN_FAILED)


@pytest.mark.parametrize("until", [now() + timedelta(hours=1), MANUAL_LOCK_UNTIL],
                         ids=["for_a_while", "by_hand"])
def test_a_locked_account(refused, until: datetime) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        set_user(side, account, "locked_until", stamp(until))
        return side.browser().login(account)

    refused(scenario, 401, LOGIN_FAILED)


def test_too_many_failures_lock_the_account(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        set_user(side, account, "failed_attempts", 49)
        set_user(side, account, "failure_window_started_at", stamp(now()))
        side.browser().login(account, password="wrong password")
        until = side.db.scalar("SELECT locked_until FROM ui_users WHERE id = :i", i=account.id)
        assert until is not None
        return side.browser().login(account)

    refused(scenario, 401, LOGIN_FAILED)


def test_the_address_is_throttled(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser()
        for _ in range(5):
            browser.login(account, password="wrong password")
        return browser.login(account)

    refused(scenario, 401, LOGIN_FAILED)


def test_a_forwarded_address_from_an_untrusted_peer_changes_nothing(tmp_path: Path) -> None:
    """Without a trusted proxy the header must not move the throttle."""

    answers = []
    for kind in ("python", "rust"):
        url = harness.new_database(tmp_path / f"{kind}.db")
        database = ui.Database(url)
        account = database.account("a", database.role("member", set()))
        server = ui.new_server(kind, url, tmp_path / kind, {"FLEET_UI_TRUSTED_PROXIES": ""})
        try:
            for _ in range(5):
                ui.Browser(server).login(account, password="wrong password")
            answers.append(ui.Browser(server).login(account).status_code)
        finally:
            server.stop()
    assert answers == [401, 401]


@pytest.mark.parametrize("secret", ["", "not base64 !", "A" * 64], ids=["empty", "garbage", "tag"])
def test_a_secret_that_cannot_be_decrypted(refused, secret: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        set_user(side, account, "totp_secret", secret)
        return side.browser().login(account)

    refused(scenario, 401, LOGIN_FAILED)


def test_the_secret_of_another_account(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, other = side.account(name), side.account(f"{name}-other")
        blob = side.db.scalar("SELECT totp_secret FROM ui_users WHERE id = :i", i=other.id)
        set_user(side, account, "totp_secret", blob)
        account.secret = other.secret
        return side.browser().login(account)

    refused(scenario, 401, LOGIN_FAILED)


# --- Passkeys ---------------------------------------------------------------


def with_passkey(
    side: Side, name: str, algorithm: str = "ES256"
) -> tuple[ui.Account, bytes]:
    account = side.account(name)
    account.authenticator = ui.KeyAuthenticator(algorithm=algorithm)
    response, credential = side.browser(account).register_passkey(account)
    assert response.status_code == 303, response.text
    return account, credential


@pytest.mark.parametrize("flaw", [
    {"origin": "https://elsewhere.test"}, {"rp_id": "elsewhere.test"},
    {"origin": ui.ORIGIN + "/"}, {"user_verified": False}, {"handle": None},
    {"handle": b"999999"}, {"sign_count": 0},
], ids=["origin", "rp_id", "origin_with_slash", "no_user_verification", "no_handle",
        "another_handle", "counter_back"])
@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])
def test_a_flawed_passkey_login(refused, flaw: dict, algorithm: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name, algorithm)
        if "sign_count" in flaw:
            side.db.execute("UPDATE webauthn_credentials SET sign_count = 5 WHERE user_id = :i",
                            i=account.id)
            account.authenticator._credentials[credential].sign_count = 3
            return side.browser().passkey_login(account, credential)
        return side.browser().passkey_login(account, credential, **flaw)

    refused(scenario, 401, PASSKEY_FAILED)


@pytest.mark.parametrize("algorithm", ui.ALGORITHMS)
def test_a_passkey_with_a_false_signature(refused, algorithm: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name, algorithm)
        second, other = with_passkey(side, f"{name}-other", algorithm)
        # Signed with the other account's key under this credential's name.
        account.authenticator._credentials[credential].private_key = (
            second.authenticator._credentials[other].private_key
        )
        return side.browser().passkey_login(account, credential)

    refused(scenario, 401, PASSKEY_FAILED)


def rewritten(field: str, change: Callable[[bytes], bytes], account: ui.Account,
              credential: bytes, answer: str) -> str:
    """The same assertion with one field changed and signed again."""

    payload = json.loads(answer)
    response = payload["response"]
    response[field] = encoded(change(ui.b64(response[field])))
    message = ui.b64(response["authenticatorData"]) + hashlib.sha256(
        ui.b64(response["clientDataJSON"])
    ).digest()
    key = account.authenticator._credentials[credential].private_key
    response["signature"] = encoded(key.sign(message, None))
    return json.dumps(payload)


def encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def client_data(**changes: object) -> Callable[[bytes], bytes]:
    return lambda raw: json.dumps({**json.loads(raw), **changes}).encode()


def flags(value: int) -> Callable[[bytes], bytes]:
    return lambda raw: raw[:32] + bytes([value]) + raw[33:]


# Each is signed with the right key, so only the content is wrong.
@pytest.mark.parametrize(("field", "change"), [
    ("clientDataJSON", client_data(type="webauthn.create")),
    ("clientDataJSON", client_data(challenge=encoded(b"c" * 64))),
    ("clientDataJSON", client_data(origin="https://fleet.test:444")),
    ("clientDataJSON", lambda raw: b"{"),
    ("authenticatorData", flags(0x04)),
    ("authenticatorData", flags(0x15)),
    ("authenticatorData", lambda raw: raw[:20]),
], ids=["other_ceremony", "other_challenge", "other_port", "no_json", "nobody_present",
        "backed_up_but_not_eligible", "too_short"])
@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])
def test_an_answer_with_wrong_content(refused, algorithm: str, field: str, change) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name, algorithm)
        browser = side.browser()
        form, _ = browser.passkey_assertion(account, credential)
        form["webauthn_assertion"] = rewritten(
            field, change, account, credential, form["webauthn_assertion"]
        )
        return browser.post("/ui/login/passkey", form)

    refused(scenario, 401, PASSKEY_FAILED)


@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])
def test_an_answer_from_inside_a_foreign_frame(sides, algorithm: str) -> None:
    """Stricter than Python, which does not look at `crossOrigin`."""

    rust = sides[1]
    account, credential = with_passkey(rust, f"framed-{algorithm.lower()}", algorithm)
    browser = rust.browser()
    form, _ = browser.passkey_assertion(account, credential)
    form["webauthn_assertion"] = rewritten(
        "clientDataJSON", client_data(crossOrigin=True), account, credential,
        form["webauthn_assertion"],
    )
    assert browser.post("/ui/login/passkey", form).status_code == 401


@pytest.mark.parametrize("flaw", ["unknown_credential", "expired", "other_browser", "other_purpose",
                                  "used_twice", "garbage", "no_id", "not_configured_fields"])
def test_a_challenge_that_does_not_hold(refused, flaw: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name)
        browser = side.browser()
        path = "/ui/login/webauthn/begin" if flaw == "other_purpose" else "/ui/login/passkey/begin"
        form, pre_csrf = browser.passkey_assertion(account, credential, path=path)
        if flaw == "unknown_credential":
            side.db.execute("DELETE FROM webauthn_credentials WHERE user_id = :i", i=account.id)
        elif flaw == "expired":
            side.db.execute("UPDATE webauthn_challenges SET expires_at = :v",
                            v=stamp(now() - timedelta(seconds=1)))
        elif flaw == "other_browser":
            form["pre_csrf"] = browser.pre_csrf()
        elif flaw == "used_twice":
            assert browser.post("/ui/login/passkey", form).status_code == 303
            browser.cookies["fleet_ui_pre_csrf"] = pre_csrf
        elif flaw == "garbage":
            form["webauthn_assertion"] = "{not json"
        elif flaw == "no_id":
            form["webauthn_challenge_id"] = "1" * 19
        elif flaw == "not_configured_fields":
            form["webauthn_assertion"] = ""
        return browser.post("/ui/login/passkey", form)

    refused(scenario, 401, PASSKEY_FAILED)


def test_a_passkey_of_another_account_as_second_factor(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        owner, credential = with_passkey(side, f"{name}-owner")
        browser = side.browser()
        form, _ = browser.passkey_assertion(owner, credential, path="/ui/login/webauthn/begin")
        return browser.post("/ui/login", {
            "username": account.username, "password": ui.PASSWORD, **form,
        })

    refused(scenario, 401, LOGIN_FAILED)


def test_a_passkey_login_to_a_locked_account(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name)
        set_user(side, account, "locked_until", stamp(MANUAL_LOCK_UNTIL))
        return side.browser().passkey_login(account, credential)

    refused(scenario, 401, PASSKEY_FAILED)


@pytest.mark.parametrize("path", ["/ui/login/passkey/begin", "/ui/login/webauthn/begin"])
def test_too_many_challenges(refused, path: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        browser = side.browser()
        for _ in range(30):
            assert browser.post(path, {"pre_csrf": browser.pre_csrf()}).status_code == 200
        return browser.post(path, {"pre_csrf": browser.pre_csrf()})

    refused(scenario, 429)


@pytest.mark.parametrize("flaw", [
    {"origin": "https://elsewhere.test"}, {"rp_id": "elsewhere.test"}, {"user_verified": False},
    {"statement": "forged"}, {"statement": "filled"},
], ids=["origin", "rp_id", "no_user_verification", "forged_statement", "filled_statement"])
@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])
def test_a_flawed_registration_stores_nothing(refused, flaw: dict, algorithm: str) -> None:
    flaw = dict(flaw)
    statement = flaw.pop("statement", "none")

    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        account.authenticator = ui.KeyAuthenticator(algorithm=algorithm, statement=statement)
        response, _ = side.browser(account).register_passkey(account, **flaw)
        assert side.db.scalar("SELECT COUNT(*) FROM webauthn_credentials WHERE user_id = :i",
                              i=account.id) == 0
        return response

    refused(scenario, 400)


@pytest.mark.parametrize("challenge", ["x", "999999"], ids=["no_number", "unknown"])
def test_a_registration_without_its_challenge(refused, challenge: str) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act(
        "/ui/account/webauthn/register/complete",
        {"challenge_id": challenge, "credential_json": "{}", "label": "x"},
    ), 400)


@pytest.mark.parametrize("code", ["", "000000x"])
def test_adding_a_passkey_without_a_fresh_code(refused, code: str) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act(
        "/ui/account/webauthn/register/begin", {"totp_code": code},
    ), 403)


def test_adding_a_passkey_is_limited_per_account(tmp_path: Path) -> None:
    """Successes are given back, failures are not."""

    url = harness.new_database(tmp_path / "rust.db")
    database = ui.Database(url)
    account = database.account("a", database.role("member", set()))
    server = ui.new_server("rust", url, tmp_path / "rust", {"FLEET_UI_IP_THROTTLE_THRESHOLD": "3"})
    try:
        browser = ui.Browser(server)
        browser.use(database.session(account))

        def begin(code: str | None = None) -> int:
            database.execute("UPDATE ui_users SET last_totp_step = NULL WHERE id = :i",
                             i=account.id)
            return browser.act("/ui/account/webauthn/register/begin",
                               {"totp_code": account.code() if code is None else code}).status_code

        assert [begin() for _ in range(4)] == [200] * 4
        assert [begin("000000x") for _ in range(4)] == [403, 403, 403, 429]
        assert begin() == 429
    finally:
        server.stop()


@pytest.mark.parametrize("credential", ["zz", "a"])
def test_removing_a_passkey_that_is_no_id(refused, credential: str) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act(
        "/ui/account/webauthn/delete", {"credential_id": credential},
    ), 400)


def test_removing_a_passkey_without_confirmation(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name)
        response = side.browser(account).act(
            "/ui/account/webauthn/delete", {"credential_id": credential.hex()}
        )
        assert side.db.scalar("SELECT COUNT(*) FROM webauthn_credentials WHERE user_id = :i",
                              i=account.id) == 1
        return response

    assert refused(scenario, 303).headers["location"].startswith("/ui/account?confirm=1")


def confirmed(side: Side, account: ui.Account, browser: ui.Browser) -> None:
    proof = {"password": ui.PASSWORD, "totp_code": account.code(1)}
    assert browser.act("/ui/account/reauth", proof).status_code == 303


def test_removing_the_passkey_of_another_account(sides, refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        _, credential = with_passkey(side, f"{name}-owner")
        account = side.account(name)
        browser = side.browser(account)
        confirmed(side, account, browser)
        response = browser.act(
            "/ui/account/webauthn/delete", {"credential_id": credential.hex()}
        )
        assert side.db.scalar(
            "SELECT COUNT(*) FROM webauthn_credentials WHERE id = :i", i=credential) == 1
        return response

    refused(scenario, 303)


# --- The account page -------------------------------------------------------


@pytest.mark.parametrize(("form", "status", "message"), [
    ({"password": "wrong password"}, 400, None),
    ({"password": ui.PASSWORD, "totp_code": "000000x"}, 400,
     "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein."),
    ({"webauthn_assertion": "{}", "webauthn_challenge_id": "999999"}, 400,
     "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut."),
    ({"webauthn_assertion": "{}"}, 400,
     "Der Passkey konnte nicht bestätigt werden. Versuchen Sie es erneut."),
    ({"password": ui.PASSWORD, "totp_code": "1" * 13}, 422, None),
    ({"password": "a" * 1025}, 422, None),
    ({"webauthn_challenge_id": "0"}, 422, None),
], ids=["password", "code", "passkey", "passkey_without_id", "long_code", "long_password",
        "bad_id"])
def test_a_confirmation_that_fails(refused, form: dict, status: int, message: str | None) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act("/ui/account/reauth", form),
            status, message)


def test_confirmations_are_throttled(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser(account)
        for _ in range(5):
            browser.act("/ui/account/reauth", {"totp_code": "000000x"})
        return browser.act("/ui/account/reauth", {"totp_code": account.code()})

    refused(scenario, 429, "Zu viele Versuche. Warten Sie kurz und versuchen Sie es erneut.")


def test_a_confirmation_without_the_key(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        set_user(side, account, "totp_secret", "A" * 64)
        return side.browser(account).act(
            "/ui/account/reauth", {"password": ui.PASSWORD, "totp_code": "123456"}
        )

    refused(scenario, 503, "Die Authenticator-App konnte nicht geprüft werden.")


@pytest.mark.parametrize(("new", "again"), [("short", "short"), ("a" * 12, "b" * 12)],
                         ids=["short", "different"])
def test_a_new_password_that_does_not_do(refused, new: str, again: str) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act(
        "/ui/account/password", {"new_password": new, "new_password_again": again},
    ), 400, "Beide Eingaben müssen übereinstimmen und mindestens 12 Zeichen haben.")


@pytest.mark.parametrize(("old", "code", "message"), [
    ("wrong password", None, "Das bisherige Passwort stimmt nicht. Prüfen Sie Ihre Eingabe."),
    (ui.PASSWORD, "000000x",
     "Der Code stimmt nicht oder wurde schon verwendet. Geben Sie einen neuen ein."),
], ids=["old_password", "second_factor"])
def test_a_password_change_without_proof(refused, old: str, code: str | None, message: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        response = side.browser(account).act("/ui/account/password", {
            "old_password": old, "new_password": "a new long password",
            "new_password_again": "a new long password",
            "totp_code": code or account.code(),
        })
        assert side.browser().login(account, step=1).status_code == 303
        return response

    refused(scenario, 400, message)


def test_a_new_password_ends_every_session(sides) -> None:
    for side in sides:
        account = side.account(f"changed-{next(_numbers)}")
        first, second = side.browser(account), side.browser(account)
        response = first.act("/ui/account/password", {
            "old_password": ui.PASSWORD, "new_password": "a new long password",
            "new_password_again": "a new long password", "totp_code": account.code(),
        })
        assert response.status_code == 303
        assert response.headers["location"] == "/ui/login?changed=password"
        assert not second.logged_in()
        assert side.browser().login(account, step=1).status_code == 401
        assert side.browser().login(
            account, password="a new long password", step=1
        ).status_code == 303


def test_a_new_authenticator_without_confirmation(refused) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act("/ui/account/totp/start"), 403,
            "Bestätigen Sie Ihre Identität, um die Sicherheitseinstellungen zu ändern.")


def test_an_old_confirmation_no_longer_counts(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        browser = side.browser(account)
        confirmed(side, account, browser)
        side.db.execute("UPDATE ui_sessions SET reauthenticated_at = :v WHERE user_id = :i",
                        v=stamp(now() - timedelta(seconds=301)), i=account.id)
        return browser.act("/ui/account/totp/start")

    refused(scenario, 403,
            "Bestätigen Sie Ihre Identität, um die Sicherheitseinstellungen zu ändern.")


@pytest.mark.parametrize("path", ["/ui/account/webauthn/delete",
                                  "/ui/account/webauthn/register/begin"])
def test_passkeys_need_a_recent_confirmation(refused, path: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, credential = with_passkey(side, name)
        browser = side.browser(account)
        confirmed(side, account, browser)
        side.db.execute("UPDATE ui_sessions SET reauthenticated_at = :v WHERE user_id = :i",
                        v=stamp(now() - timedelta(seconds=301)), i=account.id)
        response = browser.act(path, {"credential_id": credential.hex()})
        assert side.db.scalar(
            "SELECT COUNT(*) FROM webauthn_credentials WHERE id = :i", i=credential) == 1
        return response

    refused(scenario, 303 if path.endswith("delete") else 403)


def test_a_code_alone_does_not_confirm(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        return side.browser(account).act(
            "/ui/account/reauth", {"password": "wrong password", "totp_code": account.code()}
        )

    refused(scenario, 400, "Das Passwort stimmt nicht. Prüfen Sie Ihre Eingabe.")


def test_unlocking_does_not_bring_sessions_back(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        _, admin = manager(side, f"{name}-admin")
        account = side.account(name)
        browser = side.browser(account)
        token = browser.csrf()  # the row is gone after the lock
        assert admin.act(f"/ui/users/{account.id}/lock").status_code == 303
        assert admin.act(f"/ui/users/{account.id}/unlock").status_code == 303
        return browser.post("/ui/account/totp/cancel", {"csrf_token": token})

    refused(scenario, 303)


def start_totp(side: Side, account: ui.Account) -> tuple[ui.Browser, str]:
    browser = side.browser()
    session = browser.use(side.db.session(account))
    confirmed(side, account, browser)
    assert browser.act("/ui/account/totp/start").status_code == 303
    pending = side.db.session_row(session, "pending_totp_secret")
    context = f"fleet-totp-enrolment:{hash_token(session.token)}".encode()
    return browser, decrypt_secret(pending, context, load_totp_key(ui.TOTP_KEY))


@pytest.mark.parametrize("case", ["wrong_code", "nothing_started", "throttled", "other_session"])
def test_a_new_authenticator_that_is_not_confirmed(refused, case: str) -> None:
    messages = {
        "wrong_code": (400, "Der Code stimmt nicht. Geben Sie den Code aus dem neuen Eintrag ein."),
        "nothing_started": (404, "Die Einrichtung ist abgelaufen. Starten Sie sie erneut."),
        "throttled": (429, "Zu viele Versuche. Versuchen Sie es später erneut."),
        "other_session": (403, "Bestätigen Sie Ihre Identität, um die Sicherheitseinstellungen "
                               "zu ändern."),
    }

    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        if case == "nothing_started":
            browser = side.browser(account)
            confirmed(side, account, browser)
            return browser.act("/ui/account/totp/confirm", {"totp_code": "123456"})
        browser, secret = start_totp(side, account)
        if case == "other_session":
            return side.browser(account).act(
                "/ui/account/totp/confirm", {"totp_code": pyotp.TOTP(secret).now()}
            )
        if case == "throttled":
            for _ in range(5):
                browser.act("/ui/account/totp/confirm", {"totp_code": "000000x"})
            return browser.act("/ui/account/totp/confirm", {"totp_code": pyotp.TOTP(secret).now()})
        return browser.act("/ui/account/totp/confirm", {"totp_code": "000000x"})

    refused(scenario, *messages[case])


@pytest.mark.parametrize("target", ["unknown", "other_account"])
def test_a_device_that_is_not_signed_in(refused, target: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account = side.account(name)
        other = side.db.session(side.account(f"{name}-other"))
        row = 999999 if target == "unknown" else side.db.session_row(other, "id")
        response = side.browser(account).act("/ui/account/devices/revoke", {"session_id": row})
        assert side.db.session_row(other, "id") is not None
        return response

    refused(scenario, 404, "Dieses Gerät ist nicht mehr angemeldet.")


@pytest.mark.parametrize("form", [
    {"email": "not an address"}, {"email": "a..b@c"}, {"display_name": "a\u0007b"},
], ids=["address", "two_dots", "control_character"])
def test_a_profile_that_is_refused(refused, form: dict) -> None:
    refused(lambda side, name: side.browser(side.account(name)).act("/ui/account/profile", form),
            400, "Prüfen Sie den Anzeigenamen und die E-Mail-Adresse.")


# --- Users and roles --------------------------------------------------------

LAST_MANAGER = (
    "Dies ist das letzte Konto mit der Berechtigung zur Benutzerverwaltung und bleibt erhalten."
)


def manager(side: Side, name: str) -> tuple[ui.Account, ui.Browser]:
    account = side.account(name, side.admin_role)
    return account, side.browser(account)


@pytest.mark.parametrize(("action", "form", "message"), [
    ("role", {"role_id": "member"}, "Sie können Ihre eigene Rolle nicht ändern."),
    ("lock", {}, "Sie können Ihr eigenes Konto nicht sperren."),
    ("delete", {}, "Sie können sich nicht selbst entfernen."),
])
def test_nothing_against_oneself(refused, action: str, form: dict, message: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        account, browser = manager(side, name)
        data = {k: side.member_role for k in form}
        return browser.act(f"/ui/users/{account.id}/{action}", data)

    refused(scenario, 400, message)


@pytest.mark.parametrize("action", ["role", "lock", "delete"])
def test_an_unknown_account(refused, action: str) -> None:
    refused(lambda side, name: manager(side, name)[1].act(
        f"/ui/users/999999/{action}", {"role_id": side.member_role}
    ), 400, "Das Konto existiert nicht.")


def test_unlocking_an_unknown_account(refused) -> None:
    refused(lambda side, name: manager(side, name)[1].act("/ui/users/999999/unlock"),
            400, "Das Konto existiert nicht.")


@pytest.mark.parametrize("path", [
    "/ui/users/0/lock", "/ui/users/x/lock", "/ui/users/2147483648/lock",
])
def test_an_account_number_out_of_range(refused, path: str) -> None:
    refused(lambda side, name: manager(side, name)[1].act(path), 422)


def test_an_unknown_role_for_an_account(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        other = side.account(f"{name}-other")
        return manager(side, name)[1].act(f"/ui/users/{other.id}/role", {"role_id": 999999})

    refused(scenario, 400, "Die gewählte Rolle existiert nicht.")


def test_the_last_user_manager_keeps_the_permission(tmp_path: Path) -> None:
    """Its own databases: there must be exactly one manager. Locking, removing
    or moving that account takes another manager, so only the role itself can
    be edited away."""

    answers = []
    for kind in ("python", "rust"):
        url = harness.new_database(tmp_path / f"{kind}.db")
        database = ui.Database(url)
        managers = database.role("managers", {Permission.USERS_MANAGE})
        actor = database.account("actor", managers)
        side = Side(ui.new_server(kind, url, tmp_path / kind, {}), database, managers, managers)
        try:
            answers.append(side.browser(actor).act(
                f"/ui/users/roles/{managers}/edit", {"name": "managers", "permissions": "view"}
            ))
            assert database.scalar(
                "SELECT COUNT(*) FROM ui_role_permissions "
                "WHERE permission = 'users.manage' AND role_id = :r", r=managers,
            ) == 1
        finally:
            side.server.stop()
    ui.assert_same(
        answers[0], answers[1],
        "Diese Änderung würde dazu führen, dass niemand mehr Benutzer und Rollen verwalten "
        "darf. Sie wurde nicht gespeichert.",
    )


@pytest.mark.parametrize(("name_field", "message"), [
    ("", "Der Name der Rolle darf nicht leer sein."),
    ("   ", "Der Name der Rolle darf nicht leer sein."),
    ("x" * 101, "Der Name der Rolle ist zu lang (höchstens 100 Zeichen)."),
    ("admin", "Eine Rolle mit diesem Namen gibt es bereits."),
], ids=["empty", "blank", "long", "taken"])
@pytest.mark.parametrize("which", ["new", "edit"])
def test_a_role_name_that_is_refused(refused, which: str, name_field: str, message: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        _, browser = manager(side, name)
        path = "/ui/users/roles/new"
        if which == "edit":
            path = f"/ui/users/roles/{side.db.role(name, set())}/edit"
        return browser.act(path, {"name": name_field})

    refused(scenario, 400, message)


def test_a_role_that_does_not_exist(refused) -> None:
    refused(lambda side, name: manager(side, name)[1].act(
        "/ui/users/roles/999999/edit", {"name": "x"}), 404)


def test_deleting_an_unknown_role(refused) -> None:
    refused(lambda side, name: manager(side, name)[1].act("/ui/users/roles/999999/delete"),
            400, "Die gewählte Rolle existiert nicht.")


@pytest.mark.parametrize("holder", ["account", "invitation"])
def test_a_role_in_use_stays(refused, holder: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        _, browser = manager(side, name)
        role = side.db.role(name, set())
        if holder == "account":
            side.account(f"{name}-holder", role)
        else:
            assert browser.act(
                "/ui/users/invite", {"username": f"{name}-guest", "role_id": role}
            ).status_code == 200
        return browser.act(f"/ui/users/roles/{role}/delete")

    refused(scenario, 400, "Diese Rolle ist noch einem Konto oder einer offenen Einladung "
                           "zugewiesen und kann nicht gelöscht werden.")


@pytest.mark.parametrize(("username", "role", "message"), [
    ("  ", None, "Der Benutzername darf nicht leer sein."),
    ("new", 999999, "Die gewählte Rolle existiert nicht."),
    ("TAKEN", None, "Benutzername ist bereits vergeben."),
], ids=["empty", "unknown_role", "taken"])
def test_an_invitation_that_is_refused(refused, username: str, role: int | None,
                                       message: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        taken = side.account(f"{name}-taken")
        asked = taken.username.upper() if username == "TAKEN" else username
        return manager(side, name)[1].act("/ui/users/invite", {
            "username": asked, "role_id": role or side.member_role,
        })

    refused(scenario, 400, message)


def test_revoking_an_invitation_that_is_not_open(refused) -> None:
    refused(lambda side, name: manager(side, name)[1].act("/ui/users/invitations/999999/revoke"),
            400, "Diese Einladung gibt es nicht mehr oder sie wurde bereits verwendet.")


# --- Accepting an invitation ------------------------------------------------

INVALID = "Dieser Einladungslink ist nicht mehr gültig."


def invitation(side: Side, name: str) -> str:
    response = manager(side, f"{name}-host")[1].act(
        "/ui/users/invite", {"username": name, "role_id": side.member_role}
    )
    return re.search(r"/ui/invite/([A-Za-z0-9_\-]{43})", response.text).group(1)


def signature(token: str, secret: str) -> str:
    import hashlib
    import hmac

    key = base64.urlsafe_b64decode(ui.TOTP_KEY)
    subkey = hmac.new(key, b"invite-hmac-v1", hashlib.sha256).digest()
    return hmac.new(subkey, f"{token}:{secret}".encode(), hashlib.sha256).hexdigest()


def accept(side: Side, token: str, **changes: str) -> httpx.Response:
    browser = side.browser()
    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    browser.cookies["fleet_ui_pre_csrf"] = "t"
    form = {
        "password": ui.PASSWORD, "password_confirm": ui.PASSWORD, "totp_secret": secret,
        "totp_signature": signature(token, secret), "totp_code": pyotp.TOTP(secret).now(),
        "pre_csrf": "t", **changes,
    }
    return browser.post(f"/ui/invite/{token}", form)


@pytest.mark.parametrize("case", ["unknown", "expired", "revoked", "used"])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_an_invitation_that_is_not_open(refused, case: str, method: str) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        token = invitation(side, name)
        if case == "unknown":
            token = "t" * 43
        elif case == "expired":
            side.db.execute("UPDATE ui_invitations SET expires_at = :v WHERE token_hash = :h",
                            v=stamp(now() - timedelta(seconds=1)), h=hash_token(token))
        elif case == "revoked":
            side.db.execute("DELETE FROM ui_invitations WHERE token_hash = :h", h=hash_token(token))
        else:
            assert accept(side, token).status_code == 303
        if method == "GET":
            return side.browser().get(f"/ui/invite/{token}")
        return accept(side, token)

    refused(scenario, 404, INVALID)


@pytest.mark.parametrize(("changes", "message"), [
    ({"totp_signature": "0" * 64},
     "Die Eingaben waren ungültig. Bitte richten Sie die Authenticator-App neu ein."),
    ({"password_confirm": "something else"}, "Die Passwörter stimmen nicht überein."),
    ({"password": "short", "password_confirm": "short"},
     "Das Passwort muss mindestens 12 Zeichen lang sein."),
    ({"totp_code": "000000x"}, "Der Bestätigungscode ist nicht korrekt. Bitte erneut versuchen."),
], ids=["signature", "mismatch", "short", "code"])
def test_an_invitation_answered_wrongly(refused, changes: dict, message: str) -> None:
    refused(lambda side, name: accept(side, invitation(side, name), **changes), 400, message)


def test_an_invitation_without_the_token_before_login(refused) -> None:
    refused(lambda side, name: accept(side, invitation(side, name), pre_csrf="other"), 403)


def test_invitations_are_throttled_by_address(refused) -> None:
    def scenario(side: Side, name: str) -> httpx.Response:
        token = invitation(side, name)
        browser = side.browser()
        for _ in range(5):
            browser.get(f"/ui/invite/{'u' * 43}")
        return browser.get(f"/ui/invite/{token}")

    refused(scenario, 404)
