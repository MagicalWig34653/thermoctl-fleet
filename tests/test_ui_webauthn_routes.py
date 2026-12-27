"""HTTP-level tests for the P6.2 WebAuthn routes in `fleet/ui_routes.py`:
`/ui/login/webauthn/begin`, `/ui/account/webauthn` (list), `/ui/account
/webauthn/register/begin`, `/ui/account/webauthn/register/complete`,
`/ui/account/webauthn/delete`. Runs against the real app via `TestClient`,
a real migrated SQLite database, and the real `webauthn` library through
`tests/webauthn_fixtures.py::SoftAuthenticator` -- no mocking of
verification, mirroring `tests/test_webauthn_auth.py`.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete
from starlette.responses import Response
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from fleet.app import app
from fleet.storage import (
    AdminOutcome,
    Storage,
    UiUserRecord,
    create_storage,
    get_storage,
    hash_token,
    upgrade,
)
from fleet.ui_auth import generate_totp_secret, hash_password
from fleet.webauthn_auth import (
    ORIGIN_ENV,
    RP_ID_ENV,
    begin_registration,
    complete_registration,
    rp_id,
)
from tests.conftest import (
    create_ui_user_with_totp,
    ensure_admin_role,
    store_encrypted_totp_secret,
)
from tests.webauthn_fixtures import SoftAuthenticator

USERNAME = "landlord"
RP_ID = "testserver"
ORIGIN = "https://testserver"


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/fleet-webauthn-routes-test.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def password() -> str:
    return secrets.token_urlsafe(16)


@pytest.fixture
def totp_secret() -> str:
    return generate_totp_secret()


@pytest.fixture
def user_id(storage: Storage, password: str, totp_secret: str) -> int:
    record = storage.create_ui_user(
        username=USERNAME,
        password_hash=hash_password(password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    return record.id


@pytest.fixture(autouse=True)
def _webauthn_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RP_ID_ENV, RP_ID)
    monkeypatch.setenv(ORIGIN_ENV, ORIGIN)


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url=ORIGIN)
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _extract_hidden_field(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"field {name!r} not found in response body"
    return match.group(1)


def _totp_now(totp_secret: str, now: datetime) -> str:
    return pyotp.TOTP(totp_secret).at(now)


def _get_login_form(client: TestClient) -> tuple[str, str]:
    response = client.get("/ui/login")
    assert response.status_code == 200
    pre_csrf = _extract_hidden_field(response.text, "pre_csrf")
    return pre_csrf, response.text


def _login_with_totp(
    client: TestClient, password: str, totp_secret: str, username: str = USERNAME
) -> None:
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login",
        data={
            "username": username,
            "password": password,
            "totp_code": _totp_now(totp_secret, datetime.now(UTC)),
            "pre_csrf": pre_csrf,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def _reset_totp_replay_watermark(storage: Storage, username: str) -> None:
    """Clears `last_totp_step` for `username` without changing its secret
    (`Storage.set_ui_user_totp_secret` always resets that watermark as a
    side effect, even when handed back the row's own current -- already
    encrypted -- value unchanged).

    **Why this is needed, and why it is not a timing hack:** both a login
    and a same-request re-authentication in these tests compute a TOTP code
    from the real wall clock (`datetime.now(UTC)`), exactly as a real
    browser would type one in. Two codes requested less than one 30s step
    apart from the real system clock can legitimately be for the *same*
    step -- correct replay protection then refuses the second one, same as
    it would for two genuinely identical codes pasted twice by a human.
    Advancing the *input* to `_totp_now` to fake a "later" step instead
    (an earlier version of this helper did exactly that) does not fix this:
    `fleet/ui_auth.py::verify_totp` checks the presented code against the
    real current step window, so a code computed for an artificially
    future step is simply invalid, not merely "already used" -- confirmed
    by reproducing a consistent 403 that way. Resetting the watermark here
    is test-only scaffolding for the re-authentication *ceremony itself*
    (already covered on its own terms by `test_register_begin_rejects_
    wrong_totp_reauth_code` and by `tests/test_ui_auth.py`'s own replay
    tests) -- it does not touch, weaken, or bypass replay protection for
    login itself.
    """

    user = storage.get_ui_user_by_username(username)
    assert user is not None
    storage.set_ui_user_totp_secret(user.id, user.totp_secret)


def _register_passkey_via_http(
    client: TestClient, password: str, totp_secret: str, storage: Storage
) -> tuple[bytes, SoftAuthenticator, str]:
    """Logs in with TOTP, then registers a passkey through the real
    `/ui/account/webauthn/register/*` endpoints. Returns the credential id,
    the authenticator (for later login assertions), and the account page's
    CSRF token."""

    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    assert account_page.status_code == 200
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    _reset_totp_replay_watermark(storage, USERNAME)
    begin_response = client.post(
        "/ui/account/webauthn/register/begin",
        data={
            "csrf_token": csrf_token,
            "totp_code": _totp_now(totp_secret, datetime.now(UTC)),
        },
    )
    assert begin_response.status_code == 200
    options = begin_response.json()

    authenticator = SoftAuthenticator()
    credential_id = b"routes-test-credential"
    credential_json = authenticator.create_credential(
        rp_id(), base64url_to_bytes(options["challenge"]), ORIGIN, credential_id
    )

    complete_response = client.post(
        "/ui/account/webauthn/register/complete",
        data={
            "csrf_token": csrf_token,
            "challenge_id": str(options["fleetChallengeId"]),
            "credential_json": credential_json,
            "label": "My Test Key",
        },
        follow_redirects=False,
    )
    assert complete_response.status_code == 303
    return credential_id, authenticator, csrf_token


# -- /ui/login/webauthn/begin ----------------------------------------------------


def test_login_webauthn_begin_requires_valid_csrf(client: TestClient, user_id: int) -> None:
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": "wrong-value"}
    )
    assert response.status_code == 403


def test_login_webauthn_begin_returns_404_when_not_configured(
    client: TestClient, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(RP_ID_ENV, raising=False)
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    assert response.status_code == 404


def test_login_webauthn_begin_names_no_passkey_and_answers_every_name_alike(
    client: TestClient, user_id: int, password: str, totp_secret: str, storage: Storage
) -> None:
    """Card 272FEDB8: the answer must not tell whether an account exists or
    which passkeys it has."""

    credential_id, _authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )
    create_ui_user_with_totp(
        storage, "no-passkey", hash_password(password), totp_secret, datetime.now(UTC)
    )
    client.cookies.clear()

    shapes = []
    for name in (USERNAME, "no-passkey", "no-such-user"):
        pre_csrf, _ = _get_login_form(client)
        response = client.post(
            "/ui/login/webauthn/begin", data={"username": name, "pre_csrf": pre_csrf}
        )
        assert response.status_code == 200
        assert bytes_to_base64url(credential_id) not in response.text
        options = response.json()
        assert options["allowCredentials"] == []
        del options["challenge"], options["fleetChallengeId"]
        shapes.append(options)

    assert shapes[0] == shapes[1] == shapes[2]


def test_login_webauthn_begin_is_rate_limited_per_ip(
    client: TestClient, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-review fix (2026-10-03): nothing throttled this endpoint
    before, so an unauthenticated caller could flood it with requests, each
    one inserting an unbounded `webauthn_challenges` row. It now reserves
    against its own budget (`FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD`, via the
    same `Storage.reserve_ip_login_attempt` mechanism `login_submit` uses,
    but under a distinct key -- see `test_login_webauthn_begin_throttle_is_
    independent_of_login_submit` below) -- `429` once *this* threshold is
    exceeded, no new table."""

    monkeypatch.setenv("FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD", "2")

    for _ in range(2):
        pre_csrf, _ = _get_login_form(client)
        response = client.post(
            "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
        )
        assert response.status_code == 200

    pre_csrf, _ = _get_login_form(client)
    blocked_response = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    assert blocked_response.status_code == 429


def test_login_webauthn_begin_throttle_does_not_spend_login_submits_budget(
    client: TestClient,
    user_id: int,
    password: str,
    totp_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Main-session review finding (2026-10-03): an earlier version of this
    fix reserved `begin` calls against `login_submit`'s own per-IP counter,
    which -- since `begin` never releases its reservation -- meant a
    legitimate passkey login (one `begin` call plus one `login_submit`
    call) could exhaust `login_submit`'s much smaller default budget (5 per
    15 minutes) on its own, locking that IP out of *password* logins too.
    Proven here: exhausting `/ui/login/webauthn/begin`'s own (separate,
    larger) budget leaves `login_submit`'s budget completely untouched --
    a correct-password-and-TOTP login still succeeds afterward."""

    monkeypatch.setenv("FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD", "1")
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_THRESHOLD", "5")

    pre_csrf, _ = _get_login_form(client)
    first = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    assert first.status_code == 200

    # `begin`'s own budget (threshold 1) is now exhausted...
    pre_csrf2, _ = _get_login_form(client)
    blocked_begin = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf2}
    )
    assert blocked_begin.status_code == 429

    # ...but `login_submit`'s own, separate budget (threshold 5) is
    # completely unaffected -- a real login still succeeds.
    pre_csrf3, _ = _get_login_form(client)
    successful_login = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "totp_code": _totp_now(totp_secret, datetime.now(UTC)),
            "pre_csrf": pre_csrf3,
        },
        follow_redirects=False,
    )
    assert successful_login.status_code == 303


def test_login_submit_failures_do_not_spend_webauthn_begins_budget(
    client: TestClient, user_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reverse direction of the independence proven above: repeated
    `login_submit` failures (spending *that* endpoint's own budget) leave
    `/ui/login/webauthn/begin`'s separate budget untouched."""

    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_THRESHOLD", "1")
    monkeypatch.setenv("FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD", "5")

    pre_csrf, _ = _get_login_form(client)
    first_failure = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": "wrong",
            "totp_code": "000000",
            "pre_csrf": pre_csrf,
        },
    )
    assert first_failure.status_code == 401

    # `login_submit`'s own budget (threshold 1) is now exhausted...
    pre_csrf2, _ = _get_login_form(client)
    blocked_login = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": "wrong-again",
            "totp_code": "000000",
            "pre_csrf": pre_csrf2,
        },
    )
    assert blocked_login.status_code == 401

    # ...but `/ui/login/webauthn/begin`'s own, separate budget (threshold
    # 5) is completely unaffected.
    pre_csrf3, _ = _get_login_form(client)
    begin_still_works = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf3}
    )
    assert begin_still_works.status_code == 200


# -- /ui/account/webauthn (page + register + delete) -----------------------------


def test_account_webauthn_page_requires_login(client: TestClient) -> None:
    response = client.get("/ui/account/webauthn", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login"


def test_account_webauthn_page_lists_no_credentials_initially(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    response = client.get("/ui/account/webauthn")
    assert response.status_code == 200
    assert "Noch kein Passkey registriert" in response.text


def test_register_begin_requires_csrf(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": "wrong", "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert response.status_code == 403


def test_register_begin_returns_404_when_not_configured(
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    monkeypatch.delenv(RP_ID_ENV, raising=False)
    response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert response.status_code == 404


def test_register_complete_requires_csrf(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    _reset_totp_replay_watermark(storage, USERNAME)
    begin_response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert begin_response.status_code == 200
    options = begin_response.json()

    response = client.post(
        "/ui/account/webauthn/register/complete",
        data={
            "csrf_token": "wrong",
            "challenge_id": str(options["fleetChallengeId"]),
            "credential_json": "{}",
            "label": "x",
        },
    )
    assert response.status_code == 403


def test_register_begin_requires_login(client: TestClient) -> None:
    response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": "x", "totp_code": "000000"},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_register_begin_limits_the_attempts_per_account(
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    storage: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_THRESHOLD", "3")

    def begin(code: str) -> int:
        _reset_totp_replay_watermark(storage, USERNAME)
        return client.post(
            "/ui/account/webauthn/register/begin",
            data={"csrf_token": csrf_token, "totp_code": code},
        ).status_code

    # Successes are given back, failures are not.
    for _ in range(4):
        assert begin(_totp_now(totp_secret, datetime.now(UTC))) == 200
    assert [begin("x") for _ in range(4)] == [403, 403, 403, 429]
    assert begin(_totp_now(totp_secret, datetime.now(UTC))) == 429


def test_register_begin_rejects_wrong_totp_reauth_code(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": "000000"},
    )
    assert response.status_code == 403


def test_register_complete_happy_path_creates_a_listable_credential(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, _authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )

    account_page = client.get("/ui/account/webauthn")
    assert account_page.status_code == 200
    assert "My Test Key" in account_page.text
    assert storage.get_webauthn_credential(credential_id) is not None


def test_register_complete_rejects_replayed_challenge(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    _reset_totp_replay_watermark(storage, USERNAME)
    begin_response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert begin_response.status_code == 200
    options = begin_response.json()
    authenticator = SoftAuthenticator()
    credential_json = authenticator.create_credential(
        rp_id(), base64url_to_bytes(options["challenge"]), ORIGIN, b"replay-cred"
    )
    payload = {
        "csrf_token": csrf_token,
        "challenge_id": str(options["fleetChallengeId"]),
        "credential_json": credential_json,
        "label": "First",
    }
    first = client.post(
        "/ui/account/webauthn/register/complete", data=payload, follow_redirects=False
    )
    assert first.status_code == 303

    second = client.post("/ui/account/webauthn/register/complete", data=payload)
    assert second.status_code == 400
    assert second.json()["detail"].startswith("Der Passkey wurde nicht gespeichert.")


def _confirm_account(
    client: TestClient, storage: Storage, username: str, password: str, secret: str, csrf: str,
) -> None:
    _reset_totp_replay_watermark(storage, username)
    result = client.post("/ui/account/reauth", data={
        "csrf_token": csrf, "password": password, "totp_code": _totp_now(secret, datetime.now(UTC)),
    })
    assert result.status_code == 200 and "Identität bestätigt" in result.text


def test_delete_credential_removes_it_and_is_audited(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, _authenticator, csrf_token = _register_passkey_via_http(
        client, password, totp_secret, storage
    )

    _confirm_account(client, storage, USERNAME, password, totp_secret, csrf_token)

    response = client.post(
        "/ui/account/webauthn/delete",
        data={"csrf_token": csrf_token, "credential_id": credential_id.hex()},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert storage.get_webauthn_credential(credential_id) is None

    account_page = client.get("/ui/account/webauthn")
    assert "Noch kein Passkey registriert" in account_page.text


def test_delete_credential_requires_csrf(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, _authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )
    response = client.post(
        "/ui/account/webauthn/delete",
        data={"csrf_token": "wrong", "credential_id": credential_id.hex()},
    )
    assert response.status_code == 403


def test_delete_credential_cannot_remove_another_users_credential(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, _authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )

    other_password = secrets.token_urlsafe(16)
    other_totp_secret = generate_totp_secret()
    other_record = storage.create_ui_user(
        username="other-landlord",
        password_hash=hash_password(other_password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    store_encrypted_totp_secret(storage, other_record.id, other_totp_secret)

    app.dependency_overrides[get_storage] = lambda: storage
    other_client = TestClient(app, base_url=ORIGIN)
    _login_with_totp(other_client, other_password, other_totp_secret, username="other-landlord")
    other_account_page = other_client.get("/ui/account/webauthn")
    other_csrf = _extract_hidden_field(other_account_page.text, "csrf_token")

    _confirm_account(
        other_client, storage, "other-landlord", other_password, other_totp_secret, other_csrf
    )
    response = other_client.post(
        "/ui/account/webauthn/delete",
        data={"csrf_token": other_csrf, "credential_id": credential_id.hex()},
        follow_redirects=False,
    )
    assert response.status_code == 303
    # Untouched -- it belongs to the first user, not this one.
    assert storage.get_webauthn_credential(credential_id) is not None


# -- full login via passkey, through /ui/login ------------------------------------


def test_full_login_via_passkey_through_the_real_login_endpoint(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )
    client.post("/ui/logout", data={"csrf_token": _extract_hidden_field(
        client.get("/ui/account/webauthn").text, "csrf_token"
    )}, follow_redirects=False)

    pre_csrf, _ = _get_login_form(client)
    begin = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    options = begin.json()
    assertion_json = authenticator.get_assertion(
        rp_id(), base64url_to_bytes(options["challenge"]), ORIGIN, credential_id
    )

    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "pre_csrf": pre_csrf,
            "webauthn_assertion": assertion_json,
            "webauthn_challenge_id": str(options["fleetChallengeId"]),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/ui/"
    assert client.cookies.get("fleet_ui_session") is not None


def test_login_via_passkey_lockout_counts_a_failed_assertion(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task requirement: throttling/lockout applies equally to passkey
    attempts -- a bogus assertion must increment the same account-level
    failure counter a wrong TOTP code would."""

    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "1")
    pre_csrf, _ = _get_login_form(client)
    begin = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    options = begin.json()

    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "pre_csrf": pre_csrf,
            "webauthn_assertion": json.dumps({"rawId": "bm90LXJlYWw", "response": {}}),
            "webauthn_challenge_id": str(options["fleetChallengeId"]),
        },
        follow_redirects=False,
    )
    assert response.status_code == 401

    user = storage.get_ui_user_by_username(USERNAME)
    assert user is not None
    assert user.locked_until is not None


def test_login_submit_with_non_integer_webauthn_challenge_id_is_generic_failure(
    client: TestClient, user_id: int, password: str
) -> None:
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "pre_csrf": pre_csrf,
            "webauthn_assertion": "{}",
            "webauthn_challenge_id": "not-an-integer",
        },
        follow_redirects=False,
    )
    assert response.status_code == 401


def test_register_begin_fails_cleanly_when_totp_key_undecryptable(
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import os as os_module

    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    monkeypatch.setenv(
        "FLEET_TOTP_KEY", base64.urlsafe_b64encode(os_module.urandom(32)).decode()
    )
    response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert response.status_code == 403


def test_register_complete_returns_404_when_not_configured(
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    monkeypatch.delenv(RP_ID_ENV, raising=False)
    response = client.post(
        "/ui/account/webauthn/register/complete",
        data={
            "csrf_token": csrf_token,
            "challenge_id": "1",
            "credential_json": "{}",
            "label": "x",
        },
    )
    assert response.status_code == 404


def test_register_complete_rejects_non_integer_challenge_id(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    response = client.post(
        "/ui/account/webauthn/register/complete",
        data={
            "csrf_token": csrf_token,
            "challenge_id": "not-an-integer",
            "credential_json": "{}",
            "label": "x",
        },
    )
    assert response.status_code == 400


def test_delete_credential_rejects_non_hex_credential_id(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    response = client.post(
        "/ui/account/webauthn/delete",
        data={"csrf_token": csrf_token, "credential_id": "not-hex!!"},
    )
    assert response.status_code == 400


# -- user-verification enforcement, through the real routes (cross-review) ----------


def test_register_complete_rejects_a_credential_with_user_not_verified(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    _login_with_totp(client, password, totp_secret)
    account_page = client.get("/ui/account/webauthn")
    csrf_token = _extract_hidden_field(account_page.text, "csrf_token")

    _reset_totp_replay_watermark(storage, USERNAME)
    begin_response = client.post(
        "/ui/account/webauthn/register/begin",
        data={"csrf_token": csrf_token, "totp_code": _totp_now(totp_secret, datetime.now(UTC))},
    )
    assert begin_response.status_code == 200
    options = begin_response.json()

    authenticator = SoftAuthenticator()
    credential_id = b"not-verified-cred"
    credential_json = authenticator.create_credential(
        rp_id(),
        base64url_to_bytes(options["challenge"]),
        ORIGIN,
        credential_id,
        user_verified=False,
    )

    response = client.post(
        "/ui/account/webauthn/register/complete",
        data={
            "csrf_token": csrf_token,
            "challenge_id": str(options["fleetChallengeId"]),
            "credential_json": credential_json,
            "label": "Unverified",
        },
    )
    assert response.status_code == 400
    assert storage.get_webauthn_credential(credential_id) is None


def test_login_via_passkey_rejects_an_assertion_with_user_not_verified(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    credential_id, authenticator, _csrf = _register_passkey_via_http(
        client, password, totp_secret, storage
    )
    client.post(
        "/ui/logout",
        data={
            "csrf_token": _extract_hidden_field(
                client.get("/ui/account/webauthn").text, "csrf_token"
            )
        },
        follow_redirects=False,
    )

    pre_csrf, _ = _get_login_form(client)
    begin = client.post(
        "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
    )
    options = begin.json()
    assertion_json = authenticator.get_assertion(
        rp_id(),
        base64url_to_bytes(options["challenge"]),
        ORIGIN,
        credential_id,
        user_verified=False,
    )

    response = client.post(
        "/ui/login",
        data={
            "username": USERNAME,
            "password": password,
            "pre_csrf": pre_csrf,
            "webauthn_assertion": assertion_json,
            "webauthn_challenge_id": str(options["fleetChallengeId"]),
        },
        follow_redirects=False,
    )
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


# --- Passkey login without username and password (card 9F48F785, owner decision 2026-12-13) ---
#
# Replaces the 2026-10-03 decision "passkey alone only from known networks":
# the button "Mit Passkey anmelden" works from anywhere, asks for nothing, and
# finds the account from the passkey itself (`userHandle`).

OTHER_IP = "198.51.100.9"  # TEST-NET-2: "from anywhere" is just any address
SECOND_USERNAME = "caretaker"


def _client_from(ip: str) -> TestClient:
    return TestClient(app, base_url=ORIGIN, client=(ip, 50000))


def _passkey_for(
    storage: Storage, user: int, credential_id: bytes = b"routes-test-credential"
) -> SoftAuthenticator:
    """A registered passkey held by a software authenticator, set up the
    short way (the HTTP registration has its own tests above)."""

    record = storage.get_ui_user_by_id(user)
    assert record is not None
    authenticator = SoftAuthenticator()
    now = datetime.now(UTC)
    options = json.loads(begin_registration(storage, record, f"session-{user}", now))
    credential_json = authenticator.create_credential(
        rp_id(), base64url_to_bytes(options["challenge"]), ORIGIN, credential_id
    )
    outcome = complete_registration(
        storage, record, f"session-{user}", options["fleetChallengeId"], credential_json, "Key", now
    )
    assert outcome.ok
    return authenticator


def _second_user(storage: Storage) -> int:
    return storage.create_ui_user(
        username=SECOND_USERNAME,
        password_hash=hash_password("unused-password-value"),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    ).id


def _handle(user: int) -> bytes:
    return str(user).encode("ascii")


def _passkey_begin(client: TestClient) -> tuple[str, dict[str, object]]:
    pre_csrf, _ = _get_login_form(client)
    response = client.post("/ui/login/passkey/begin", data={"pre_csrf": pre_csrf})
    assert response.status_code == 200
    return pre_csrf, response.json()


def _passkey_submit(
    client: TestClient, pre_csrf: str, options: dict[str, object], assertion_json: str
) -> Response:
    return client.post(
        "/ui/login/passkey",
        data={
            "pre_csrf": pre_csrf,
            "webauthn_assertion": assertion_json,
            "webauthn_challenge_id": str(options["fleetChallengeId"]),
        },
        follow_redirects=False,
    )


def _passkey_login(
    client: TestClient,
    authenticator: SoftAuthenticator,
    credential_id: bytes,
    handle: bytes | None,
    **assertion_options: object,
) -> Response:
    pre_csrf, options = _passkey_begin(client)
    assertion = authenticator.get_assertion(
        rp_id(),
        base64url_to_bytes(str(options["challenge"])),
        ORIGIN,
        credential_id,
        user_handle=handle,
        **assertion_options,  # type: ignore[arg-type]
    )
    return _passkey_submit(client, pre_csrf, options, assertion)


def _without_tokens(html: str) -> str:
    return re.sub(r'(name="pre_csrf" value=")[^"]*', r"\1", html)


CREDENTIAL = b"routes-test-credential"


def test_passkey_begin_asks_for_nothing_and_names_no_passkey(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    _passkey_for(storage, user_id)
    _pre_csrf, options = _passkey_begin(client)
    assert options["allowCredentials"] == []
    assert options["userVerification"] == "required"
    assert options["rpId"] == RP_ID


def test_passkey_begin_requires_a_valid_csrf_token(client: TestClient) -> None:
    pre_csrf, _ = _get_login_form(client)
    assert client.post("/ui/login/passkey/begin", data={"pre_csrf": "x" * 43}).status_code == 403
    client.cookies.clear()
    assert client.post("/ui/login/passkey/begin", data={"pre_csrf": pre_csrf}).status_code == 403


def test_passkey_begin_is_404_when_passkeys_are_not_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pre_csrf, _ = _get_login_form(client)
    monkeypatch.delenv(RP_ID_ENV)
    response = client.post("/ui/login/passkey/begin", data={"pre_csrf": pre_csrf})
    assert response.status_code == 404


def test_passkey_begin_is_throttled_per_ip_under_its_own_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD", "2")
    pre_csrf, _ = _get_login_form(client)
    codes = [
        client.post("/ui/login/passkey/begin", data={"pre_csrf": pre_csrf}).status_code
        for _ in range(3)
    ]
    assert codes == [200, 200, 429]


def test_passkey_alone_logs_in_from_any_address(
    user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        for address in (OTHER_IP, "192.0.2.77", "2001:db8::5"):
            visitor = _client_from(address)
            response = _passkey_login(
                visitor, authenticator, CREDENTIAL, _handle(user_id)
            )
            assert response.status_code == 303
            assert response.headers["location"] == "/ui/"
            assert visitor.cookies.get("fleet_ui_session") is not None
            assert visitor.get("/ui/", follow_redirects=False).status_code == 200
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_passkey_login_picks_the_account_the_passkey_belongs_to(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    other_id = _second_user(storage)
    _passkey_for(storage, user_id, b"landlord-key")
    caretaker = _passkey_for(storage, other_id, b"caretaker-key")

    response = _passkey_login(client, caretaker, b"caretaker-key", _handle(other_id))
    assert response.status_code == 303
    session = storage.get_ui_session_by_token_hash(
        hash_token(client.cookies["fleet_ui_session"])
    )
    assert session is not None and session.user_id == other_id


def test_passkey_login_refuses_a_passkey_without_user_verification(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    response = _passkey_login(
        client, authenticator, CREDENTIAL, _handle(user_id), user_verified=False
    )
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


@pytest.mark.parametrize("lock", ["manual", "temporary"])
def test_passkey_login_refuses_a_locked_account(
    client: TestClient, user_id: int, storage: Storage, lock: str
) -> None:
    authenticator = _passkey_for(storage, user_id)
    now = datetime.now(UTC)
    _second_user(storage)  # the last administrator cannot be locked
    if lock == "manual":
        assert storage.lock_ui_user(user_id, now) is AdminOutcome.OK
    else:
        storage.record_ui_login_failure(user_id, now, 1, 900.0, 900.0)
        locked = storage.get_ui_user_by_id(user_id)
        assert locked is not None and locked.locked_until is not None
    response = _passkey_login(client, authenticator, CREDENTIAL, _handle(user_id))
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


def test_passkey_login_refuses_an_unknown_passkey(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    _passkey_for(storage, user_id)
    stranger = SoftAuthenticator()
    stranger.create_credential(rp_id(), b"x" * 32, ORIGIN, b"never-registered")
    response = _passkey_login(client, stranger, b"never-registered", _handle(user_id))
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


@pytest.mark.parametrize("which", ["missing", "other_account", "garbage"])
def test_passkey_login_refuses_a_user_handle_that_is_not_the_passkeys_owner(
    client: TestClient, user_id: int, storage: Storage, which: str
) -> None:
    """A passkey of one account presented with another account's (or no)
    user handle is a foreign passkey: refused, never a login as either."""

    authenticator = _passkey_for(storage, user_id)
    handle = {
        "missing": None,
        "other_account": _handle(user_id + 1),
        "garbage": b"\xff\x00landlord",
    }[which]
    response = _passkey_login(client, authenticator, CREDENTIAL, handle)
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


def test_passkey_login_refuses_a_second_use_of_the_same_challenge(
    user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        owner = _client_from("192.0.2.8")
        pre_csrf, options = _passkey_begin(owner)
        assertion = authenticator.get_assertion(
            rp_id(), base64url_to_bytes(str(options["challenge"])), ORIGIN, CREDENTIAL,
            user_handle=_handle(user_id),
        )
        assert _passkey_submit(owner, pre_csrf, options, assertion).status_code == 303
        # A successful login clears the pre-session cookie; an attacker who
        # recorded the request and holds the very same values still fails.
        owner.cookies.clear()
        owner.cookies.set(
            "fleet_ui_pre_csrf", pre_csrf, domain="testserver.local", path="/ui/login"
        )
        replay = _client_from(OTHER_IP)
        replay.cookies.set(
            "fleet_ui_pre_csrf", pre_csrf, domain="testserver.local", path="/ui/login"
        )
        again = _passkey_submit(replay, pre_csrf, options, assertion)
        assert again.status_code == 401
        assert replay.cookies.get("fleet_ui_session") is None
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_passkey_login_challenge_is_bound_to_the_browser_that_asked(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    _pre_csrf, options = _passkey_begin(client)
    other_pre_csrf, _ = _get_login_form(client)  # a second tab: new pre-session value
    assertion = authenticator.get_assertion(
        rp_id(), base64url_to_bytes(str(options["challenge"])), ORIGIN, CREDENTIAL,
        user_handle=_handle(user_id),
    )
    assert _passkey_submit(client, other_pre_csrf, options, assertion).status_code == 401


def test_passkey_login_requires_the_pre_session_csrf_token(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    pre_csrf, options = _passkey_begin(client)
    assertion = authenticator.get_assertion(
        rp_id(), base64url_to_bytes(str(options["challenge"])), ORIGIN, CREDENTIAL,
        user_handle=_handle(user_id),
    )
    assert _passkey_submit(client, "forged" * 7, options, assertion).status_code == 403
    assert _passkey_submit(client, pre_csrf, options, assertion).status_code == 303


@pytest.mark.parametrize("challenge_id", ["", "abc", "1.5", "-1", "9" * 40, "１２"])
def test_passkey_login_with_a_malformed_challenge_id_is_the_generic_failure(
    client: TestClient, challenge_id: str
) -> None:
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login/passkey",
        data={
            "pre_csrf": pre_csrf,
            "webauthn_assertion": "{}",
            "webauthn_challenge_id": challenge_id,
        },
        follow_redirects=False,
    )
    assert response.status_code == 401
    assert "Anmeldung fehlgeschlagen" in response.text


def test_passkey_login_gives_no_hint_whether_an_account_exists(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    """Unknown passkey, wrong signature, foreign handle, missing
    verification and locked account all answer with the very same page."""

    authenticator = _passkey_for(storage, user_id)
    impostor = SoftAuthenticator()
    impostor.create_credential(rp_id(), b"x" * 32, ORIGIN, CREDENTIAL)  # same id, other key
    stranger = SoftAuthenticator()
    stranger.create_credential(rp_id(), b"x" * 32, ORIGIN, b"never-registered")

    attempts = {
        "unknown passkey": lambda: _passkey_login(
            client, stranger, b"never-registered", _handle(user_id)
        ),
        "wrong signature": lambda: _passkey_login(
            client, impostor, CREDENTIAL, _handle(user_id)
        ),
        "foreign handle": lambda: _passkey_login(
            client, authenticator, CREDENTIAL, _handle(user_id + 1)
        ),
        "no verification": lambda: _passkey_login(
            client, authenticator, CREDENTIAL, _handle(user_id), user_verified=False
        ),
    }
    pages = {name: attempt() for name, attempt in attempts.items()}
    _second_user(storage)  # the last administrator cannot be locked
    assert storage.lock_ui_user(user_id, datetime.now(UTC)) is AdminOutcome.OK
    pages["locked account"] = _passkey_login(
        client, authenticator, CREDENTIAL, _handle(user_id)
    )
    assert {name: response.status_code for name, response in pages.items()} == dict.fromkeys(
        pages, 401
    )
    assert len({_without_tokens(response.text) for response in pages.values()}) == 1


def test_a_failed_passkey_login_counts_towards_the_account_lockout(
    client: TestClient, user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _passkey_for(storage, user_id)
    impostor = SoftAuthenticator()
    impostor.create_credential(rp_id(), b"x" * 32, ORIGIN, CREDENTIAL)
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "1")
    response = _passkey_login(client, impostor, CREDENTIAL, _handle(user_id))
    assert response.status_code == 401
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None and user.locked_until is not None


def test_a_successful_passkey_login_resets_the_failure_count(
    client: TestClient, user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    authenticator = _passkey_for(storage, user_id)
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "2")
    storage.record_ui_login_failure(user_id, datetime.now(UTC), 2, 900.0, 900.0)
    assert _passkey_login(client, authenticator, CREDENTIAL, _handle(user_id)).status_code == 303
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None and user.failed_attempts == 0


def test_passkey_login_notifies_when_it_locks_the_account(
    client: TestClient, user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _passkey_for(storage, user_id)
    sent: list[str] = []
    monkeypatch.setattr(
        "fleet.ui_auth.notify_ui_account_locked",
        lambda _notifiers, username, _now: sent.append(username),
    )
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "1")
    impostor = SoftAuthenticator()
    impostor.create_credential(rp_id(), b"x" * 32, ORIGIN, CREDENTIAL)
    _passkey_login(client, impostor, CREDENTIAL, _handle(user_id))
    assert sent == [USERNAME]


def test_a_cloned_passkey_is_logged_and_refused(
    client: TestClient, user_id: int, storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    authenticator = _passkey_for(storage, user_id)
    assert _passkey_login(client, authenticator, CREDENTIAL, _handle(user_id)).status_code == 303
    client.cookies.clear()
    with caplog.at_level("WARNING", logger="fleet.ui_auth"):
        response = _passkey_login(
            client, authenticator, CREDENTIAL, _handle(user_id), sign_count_override=1
        )
    assert response.status_code == 401
    assert "possible cloned authenticator" in caplog.text


def test_passkey_login_shares_the_per_ip_budget_of_the_password_login(
    user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    authenticator = _passkey_for(storage, user_id)
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_THRESHOLD", "2")
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        visitor = _client_from(OTHER_IP)
        impostor = SoftAuthenticator()
        impostor.create_credential(rp_id(), b"x" * 32, ORIGIN, CREDENTIAL)
        # One wrong password and one wrong passkey spend the same budget ...
        pre_csrf, _ = _get_login_form(visitor)
        wrong = visitor.post(
            "/ui/login",
            data={"username": USERNAME, "password": "wrong", "pre_csrf": pre_csrf},
            follow_redirects=False,
        )
        assert wrong.status_code == 401
        assert _passkey_login(visitor, impostor, CREDENTIAL, _handle(user_id)).status_code == 401
        # ... so now even the owner's real passkey is turned away from this address.
        assert (
            _passkey_login(visitor, authenticator, CREDENTIAL, _handle(user_id)).status_code
            == 401
        )
        assert visitor.cookies.get("fleet_ui_session") is None
        # Another address is unaffected.
        assert (
            _passkey_login(
                _client_from("192.0.2.99"), authenticator, CREDENTIAL, _handle(user_id)
            ).status_code
            == 303
        )
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_a_successful_passkey_login_gives_its_throttle_slot_back(
    user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    authenticator = _passkey_for(storage, user_id)
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_THRESHOLD", "1")
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        visitor = _client_from(OTHER_IP)
        for _ in range(3):
            assert (
                _passkey_login(visitor, authenticator, CREDENTIAL, _handle(user_id)).status_code
                == 303
            )
    finally:
        app.dependency_overrides.pop(get_storage, None)


def test_passkey_alone_no_longer_works_through_the_password_form(
    client: TestClient, user_id: int, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 2026-10-03 shortcut (empty password plus passkey from a listed
    network) is gone: `FLEET_UI_PASSWORDLESS_NETWORKS` does nothing."""

    authenticator = _passkey_for(storage, user_id)
    monkeypatch.setenv("FLEET_UI_PASSWORDLESS_NETWORKS", f"{OTHER_IP}/32")
    visitor = _client_from(OTHER_IP)
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        pre_csrf, _ = _get_login_form(visitor)
        options = visitor.post(
            "/ui/login/webauthn/begin", data={"username": USERNAME, "pre_csrf": pre_csrf}
        ).json()
        assertion = authenticator.get_assertion(
            rp_id(), base64url_to_bytes(options["challenge"]), ORIGIN, CREDENTIAL
        )
        response = visitor.post(
            "/ui/login",
            data={
                "username": USERNAME,
                "password": "",
                "pre_csrf": pre_csrf,
                "webauthn_assertion": assertion,
                "webauthn_challenge_id": str(options["fleetChallengeId"]),
            },
            follow_redirects=False,
        )
    finally:
        app.dependency_overrides.pop(get_storage, None)
    assert response.status_code == 401
    assert visitor.cookies.get("fleet_ui_session") is None


def test_login_form_offers_the_passkey_button_without_any_input_everywhere(
    storage: Storage,
) -> None:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        pages = [_client_from(ip).get("/ui/login").text for ip in ("192.0.2.1", OTHER_IP)]
    finally:
        app.dependency_overrides.pop(get_storage, None)
    for html in pages:
        assert 'id="passkey-login-button"' in html
        assert 'action="/ui/login/passkey"' in html
        assert "passwordless-hint" not in html
        assert re.search(r'id="password"[^>]*required', html) is not None


def test_login_form_has_no_passkey_button_when_passkeys_are_not_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(RP_ID_ENV)
    html = client.get("/ui/login").text
    assert "passkey-login-button" not in html
    assert "/ui/login/passkey" not in html


def test_a_failed_passkey_login_explains_what_to_do_with_an_old_passkey(
    client: TestClient, user_id: int
) -> None:
    pre_csrf, _ = _get_login_form(client)
    response = client.post(
        "/ui/login/passkey",
        data={"pre_csrf": pre_csrf, "webauthn_assertion": "{}", "webauthn_challenge_id": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 401
    assert 'id="passkey-renew-hint">' in response.text  # shown, not hidden
    assert "Passkey hinzufügen" in response.text
    # The password form's own failure page keeps the hint hidden.
    other_pre_csrf = _extract_hidden_field(response.text, "pre_csrf")
    password_failure = client.post(
        "/ui/login",
        data={"username": USERNAME, "password": "wrong", "pre_csrf": other_pre_csrf},
        follow_redirects=False,
    )
    assert password_failure.status_code == 401
    assert 'id="passkey-renew-hint" hidden>' in password_failure.text


def test_account_page_tells_how_to_renew_an_old_passkey(
    client: TestClient, password: str, totp_secret: str, user_id: int
) -> None:
    _login_with_totp(client, password, totp_secret)
    page = client.get("/ui/account/webauthn")
    assert page.status_code == 200
    assert "Passkey hinzufügen" in page.text


def test_two_passkeys_with_the_same_label_can_be_told_apart_in_the_list(
    client: TestClient, password: str, totp_secret: str, user_id: int, storage: Storage
) -> None:
    older = datetime(2026, 12, 1, 8, 15, tzinfo=UTC)
    newer = datetime(2026, 12, 13, 20, 30, tzinfo=UTC)
    for credential_id, moment in ((b"older-passkey", older), (b"newer-passkey", newer)):
        storage.create_webauthn_credential(
            credential_id, user_id, b"key", 0, None, "Passkey", moment
        )
    used = datetime(2026, 12, 12, 7, 5, tzinfo=UTC)
    assert storage.update_webauthn_sign_count(b"older-passkey", 5, used)
    _login_with_totp(client, password, totp_secret)
    html = client.get("/ui/account/webauthn").text
    rows = re.findall(r'<li class="list-row" data-passkey>(.*?)</li>', html, flags=re.S)
    passkey_rows = rows
    assert len(passkey_rows) == 2
    # Oldest first, each row says when it was added and whether it was ever used.
    assert "Hinzugefügt 01.12.2026, 09:15 Uhr" in passkey_rows[0]
    assert "Zuletzt benutzt 12.12.2026, 08:05 Uhr" in passkey_rows[0]
    assert "Hinzugefügt 13.12.2026, 21:30 Uhr" in passkey_rows[1]
    assert "Zuletzt benutzt noch nie" in passkey_rows[1]


def test_the_known_networks_variable_is_gone_from_the_code() -> None:
    root = Path(__file__).resolve().parent.parent
    hits = [
        str(path.relative_to(root))
        for folder in ("fleet", "deploy")
        for path in (root / folder).rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".html", ".js", ".yaml", ".yml", ".sh", ".tsv", ".md", ""}
        and "PASSWORDLESS_NETWORKS" in path.read_text(errors="ignore")
    ]
    assert hits == []


def test_reauth_passkey_failure_does_not_authorize_totp_setup(
    client: TestClient,
    password: str,
    totp_secret: str,
    user_id: int,
    storage: Storage,
) -> None:
    credential_id, authenticator, csrf_token = _register_passkey_via_http(
        client,
        password,
        totp_secret,
        storage,
    )
    begin = client.post("/ui/account/reauth/passkey", data={"csrf_token": csrf_token})
    assert begin.status_code == 200
    options = begin.json()
    wrong_origin = authenticator.get_assertion(
        rp_id(),
        base64url_to_bytes(options["challenge"]),
        "https://other.invalid",
        credential_id,
    )
    refused = client.post(
        "/ui/account/reauth",
        data={
            "csrf_token": csrf_token,
            "webauthn_assertion": wrong_origin,
            "webauthn_challenge_id": options["fleetChallengeId"],
        },
    )
    assert refused.status_code == 400
    assert "Der Passkey konnte nicht bestätigt werden." in refused.text
    assert client.post("/ui/account/totp/start", data={"csrf_token": csrf_token}).status_code == 403


def test_removing_an_account_removes_its_passkeys(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    """The credential table has no foreign key: a leftover passkey would
    otherwise log in whoever later gets the same account id."""

    other = _second_user(storage)
    authenticator = _passkey_for(storage, other, b"caretaker-key")
    assert storage.remove_ui_user(other, datetime.now(UTC)) is AdminOutcome.OK
    assert storage.get_webauthn_credential(b"caretaker-key") is None
    response = _passkey_login(client, authenticator, b"caretaker-key", _handle(other))
    assert response.status_code == 401


def test_a_passkey_whose_account_is_gone_logs_nobody_in(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    authenticator = _passkey_for(storage, user_id)
    with storage.session() as session:
        session.execute(delete(UiUserRecord).where(UiUserRecord.id == user_id))
    response = _passkey_login(client, authenticator, CREDENTIAL, _handle(user_id))
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None


@pytest.mark.parametrize("which", ["no_client_data", "non_string_fields", "type_is_a_number"])
def test_passkey_login_with_a_structurally_broken_assertion_is_the_generic_failure(
    client: TestClient, user_id: int, storage: Storage, which: str
) -> None:
    """Review finding: with a known passkey and the right user handle, a
    response the library cannot even parse used to escape as a 500 (an
    oracle for "this credential id exists") and was not counted."""

    authenticator = _passkey_for(storage, user_id)
    pre_csrf, options = _passkey_begin(client)
    assertion = json.loads(
        authenticator.get_assertion(
            rp_id(),
            base64url_to_bytes(str(options["challenge"])),
            ORIGIN,
            CREDENTIAL,
            user_handle=_handle(user_id),
        )
    )
    if which == "no_client_data":
        del assertion["response"]["clientDataJSON"]
        del assertion["response"]["signature"]
    elif which == "non_string_fields":
        assertion["response"]["clientDataJSON"] = 7
        assertion["response"]["signature"] = ["x"]
    else:
        assertion["type"] = 5
    response = _passkey_submit(client, pre_csrf, options, json.dumps(assertion))
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None and user.failed_attempts == 1


def test_a_passkey_left_behind_by_an_old_deletion_does_not_log_in_the_next_account(
    client: TestClient, user_id: int, storage: Storage
) -> None:
    """Review finding: passkeys of accounts deleted *before* the cleanup in
    `remove_ui_user` existed stay in the table, and SQLite hands the freed
    account id to the next account. A new account must start without them."""

    other = _second_user(storage)
    authenticator = _passkey_for(storage, other, b"old-caretaker-key")
    with storage.session() as session:  # the old deletion: account only
        session.execute(delete(UiUserRecord).where(UiUserRecord.id == other))
    if _second_user(storage) != other:
        # MariaDB and PostgreSQL never hand out a freed id again; the danger
        # (and so this check) exists where the id is reused, as on SQLite.
        pytest.skip("this database does not reuse account ids")
    assert storage.get_webauthn_credential(b"old-caretaker-key") is None
    response = _passkey_login(client, authenticator, b"old-caretaker-key", _handle(other))
    assert response.status_code == 401
    assert client.cookies.get("fleet_ui_session") is None
