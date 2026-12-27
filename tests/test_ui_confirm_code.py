"""Card 7B9611F1: every way a signed-in account confirms an action with its
authenticator code behaves the same -- wrong, used, valid, locked."""

# ruff: noqa: F401, F811 -- the fixtures are imported from the maintenance tests
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pyotp
import pytest
from fastapi.testclient import TestClient

from fleet.storage import MANUAL_LOCK_UNTIL, Storage, UiUserRecord
from fleet.ui_account import lock_notice
from fleet.ui_format import format_local_datetime
from fleet.ui_routes import get_ui_notifiers
from tests.test_fleet_maintenance import (
    APARTMENT,
    _csrf,
    _login,
    _make_apartment,
    client,
    password,
    signer_app,
    signer_key,
    signer_token,
    storage,
    totp_secret,
    user_id,
)

NEW_PASSWORD = "a-rather-long-new-passphrase"


def _reauth(client: TestClient, code: str, password: str) -> httpx.Response:
    return client.post(
        "/ui/account/reauth",
        data={"password": password, "totp_code": code, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _password_change(client: TestClient, code: str, password: str) -> httpx.Response:
    return client.post(
        "/ui/account/password",
        data={
            "old_password": password,
            "new_password": NEW_PASSWORD,
            "new_password_again": NEW_PASSWORD,
            "totp_code": code,
            "csrf_token": _csrf(client),
        },
        follow_redirects=False,
    )


def _grant(client: TestClient, code: str, password: str) -> httpx.Response:
    return client.post(
        "/ui/maintenance/grants",
        data={
            "apartment_id": APARTMENT,
            "reason": "Zigbee-Netz instabil",
            "hours": "1",
            "totp_code": code,
            "csrf_token": _csrf(client),
        },
        follow_redirects=False,
    )


def _token(client: TestClient, code: str, password: str) -> httpx.Response:
    return client.post(
        "/ui/maintenance/tokens",
        data={"totp_code": code, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


def _passkey_begin(client: TestClient, code: str, password: str) -> httpx.Response:
    return client.post(
        "/ui/account/webauthn/register/begin",
        data={"totp_code": code, "csrf_token": _csrf(client)},
        follow_redirects=False,
    )


Way = Callable[[TestClient, str, str], httpx.Response]
# way -> status of an accepted code
WAYS: dict[str, tuple[Way, int]] = {
    "reauth": (_reauth, 303),
    "password": (_password_change, 303),
    "grant": (_grant, 303),
    "token": (_token, 200),
    "passkey": (_passkey_begin, 200),
}


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    def notify_raw(self, *args: Any, **kwargs: Any) -> None:
        self.sent.append(args)


@pytest.fixture(params=list(WAYS))
def way(
    request: pytest.FixtureRequest,
    client: TestClient,
    storage: Storage,
    user_id: int,
    password: str,
    totp_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, Way, int]:
    monkeypatch.setenv("FLEET_WEBAUTHN_RP_ID", "testserver")
    monkeypatch.setenv("FLEET_WEBAUTHN_ORIGIN", "https://testserver")
    _make_apartment(storage, APARTMENT)
    _login(client, password, totp_secret)
    send, accepted = WAYS[request.param]
    return request.param, send, accepted


def _code(secret: str, steps_ahead: int = 0) -> str:
    return pyotp.TOTP(secret).at(datetime.now(UTC) + timedelta(seconds=30 * steps_ahead))


def _wrong(secret: str) -> str:
    near = {_code(secret, step) for step in (-1, 0, 1, 2)}
    return next(c for c in ("000000", "111111", "222222", "333333", "444444") if c not in near)


def _failures(storage: Storage, user_id: int) -> int:
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None
    return user.failed_attempts


def test_a_valid_code_is_accepted_once(
    way: tuple[str, Way, int],
    client: TestClient,
    password: str,
    totp_secret: str,
    storage: Storage,
    user_id: int,
) -> None:
    name, send, accepted = way
    # One step ahead: the login already consumed the current one.
    code = _code(totp_secret, 1)
    assert send(client, code, password).status_code == accepted
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None and user.failed_attempts == 0
    if name == "password":  # ends every session
        assert client.get("/ui/account", follow_redirects=False).status_code == 303
    else:
        assert send(client, code, password).status_code != accepted
        assert _failures(storage, user_id) == 1


def test_a_wrong_code_counts_against_the_account(
    way: tuple[str, Way, int],
    client: TestClient,
    password: str,
    totp_secret: str,
    storage: Storage,
    user_id: int,
) -> None:
    _, send, accepted = way
    assert send(client, _wrong(totp_secret), password).status_code != accepted
    assert _failures(storage, user_id) == 1


def test_a_locked_account_is_refused_and_stays_locked(
    way: tuple[str, Way, int],
    client: TestClient,
    password: str,
    totp_secret: str,
    storage: Storage,
    user_id: int,
) -> None:
    _, send, accepted = way
    # A manual lock already ends the session; the temporary one is what a request meets.
    storage.record_ui_login_failure(user_id, datetime.now(UTC), 1, 3600, 3600)
    before = storage.get_ui_user_by_id(user_id)
    assert before is not None and before.locked_until is not None
    response = send(client, _code(totp_secret, 1), password)
    assert response.status_code != accepted
    after = storage.get_ui_user_by_id(user_id)
    assert after is not None and after.locked_until == before.locked_until


def test_the_code_that_locks_the_account_raises_the_alarm(
    way: tuple[str, Way, int],
    client: TestClient,
    password: str,
    totp_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fleet.app import app

    _, send, _ = way
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "1")
    recorder = _Recorder()
    app.dependency_overrides[get_ui_notifiers] = lambda: [recorder]
    try:
        send(client, _wrong(totp_secret), password)
    finally:
        app.dependency_overrides.pop(get_ui_notifiers)
    assert len(recorder.sent) == 1


# What each way says was not done; "passkey" answers its script, not the person.
OUTCOMES = {
    "reauth": "Ihre Identität wurde nicht bestätigt.",
    "password": "Ihre Identität wurde nicht bestätigt.",
    "grant": "Keine Freigabe erteilt.",
    "token": "Kein Zugangsschlüssel erstellt.",
}


def test_the_lock_message_says_until_when_and_what_was_not_done(
    way: tuple[str, Way, int],
    client: TestClient,
    password: str,
    totp_secret: str,
    storage: Storage,
    user_id: int,
) -> None:
    name, send, _ = way
    if name not in OUTCOMES:
        return
    storage.record_ui_login_failure(user_id, datetime.now(UTC), 1, 3600, 3600)
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None and user.locked_until is not None
    until = format_local_datetime(user.locked_until + timedelta(seconds=59))
    text = send(client, _code(totp_secret, 1), password).text
    assert f"vorübergehend gesperrt. Versuchen Sie es nach {until} erneut." in text
    assert text.count(OUTCOMES[name]) == 1
    assert [o for o in set(OUTCOMES.values()) if o in text] == [OUTCOMES[name]]


def test_a_manual_lock_names_who_can_lift_it(
    storage: Storage, user_id: int
) -> None:
    with storage.session() as session:
        record = session.get(UiUserRecord, user_id)
        assert record is not None
        record.locked_until = MANUAL_LOCK_UNTIL
    user = storage.get_ui_user_by_id(user_id)
    assert user is not None
    assert lock_notice(user) == (
        "Das Konto ist gesperrt. Wenden Sie sich an eine Person, die Benutzer verwaltet."
    )
