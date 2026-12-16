"""Changing the TOTP key without an outage (card 32781EA5).

While the key is changed the service knows both: `FLEET_TOTP_KEY` (new) and
`FLEET_TOTP_KEY_PREVIOUS` (old, read only). The whole path on a real Swarm is
`tools/swarm-e2e.sh`, the scripts are in `tests/test_swarm_secrets.py`.
"""

from __future__ import annotations

import base64
import os
import secrets
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from fastapi.testclient import TestClient

from fleet import admin, server_settings
from fleet import storage as storage_module
from fleet.app import app
from fleet.storage import Storage, create_storage, upgrade
from fleet.totp_crypto import (
    TotpDecryptionError,
    TotpKeyError,
    decrypt_totp_secret,
    encrypt_totp_secret,
    load_totp_key,
)
from fleet.ui_auth import authenticate, hash_password
from tests.conftest import ensure_admin_role

PASSWORD = secrets.token_urlsafe(16)


def _new_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


@pytest.fixture
def database_url(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path}/fleet.sqlite3"
    upgrade(url)
    monkeypatch.setenv("FLEET_DATABASE_URL", url)
    monkeypatch.delenv("FLEET_TOTP_KEY_NEW", raising=False)
    monkeypatch.delenv("FLEET_TOTP_KEY_PREVIOUS", raising=False)
    return url


@pytest.fixture
def storage(database_url: str) -> Storage:
    return create_storage(database_url)


def _account(storage: Storage, name: str, key: str) -> tuple[int, str]:
    record = storage.create_ui_user(
        username=name,
        password_hash=hash_password(PASSWORD),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=ensure_admin_role(storage),
    )
    totp_secret = pyotp.random_base32()
    storage.set_ui_user_totp_secret(
        record.id, encrypt_totp_secret(totp_secret, record.id, load_totp_key(key))
    )
    return record.id, totp_secret


def _sign_in(storage: Storage, name: str, totp_secret: str, later: int = 0) -> bool:
    now = datetime.now(UTC) + timedelta(seconds=later)
    return authenticate(storage, name, PASSWORD, pyotp.TOTP(totp_secret).at(now), now) is not None


def _switch(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """The service as the first rollout of a key change leaves it."""
    old, new = os.environ["FLEET_TOTP_KEY"], _new_key()
    monkeypatch.setenv("FLEET_TOTP_KEY", new)
    monkeypatch.setenv("FLEET_TOTP_KEY_PREVIOUS", old)
    return old, new


def test_sign_in_with_a_code_works_at_every_step_of_a_key_change(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, first = _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    assert _sign_in(storage, "landlord", first)
    _, new = _switch(monkeypatch)
    assert _sign_in(storage, "landlord", first, later=30), "beide Schlüssel, Zeile noch alt"
    assert admin.main(["rotate-totp-key"]) == 0
    assert _sign_in(storage, "landlord", first, later=60), "umgeschlüsselt, noch vor dem Rollout"
    monkeypatch.delenv("FLEET_TOTP_KEY_PREVIOUS")
    assert os.environ["FLEET_TOTP_KEY"] == new
    assert _sign_in(storage, "landlord", first, later=90), "nur noch der neue Schlüssel"


def test_rekeying_keeps_the_replay_protection_and_a_lock(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_UI_LOCKOUT_THRESHOLD", "3")
    user_id, totp_secret = _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    assert _sign_in(storage, "landlord", totp_secret)
    for _ in range(3):
        authenticate(storage, "landlord", "falsch", "000000", datetime.now(UTC))
    before = storage.get_ui_user_by_id(user_id)
    assert before is not None and before.locked_until is not None
    _, new = _switch(monkeypatch)

    assert admin.main(["rotate-totp-key"]) == 0

    after = storage.get_ui_user_by_id(user_id)
    assert after is not None
    assert decrypt_totp_secret(after.totp_secret, user_id, load_totp_key(new)) == totp_secret
    assert (after.last_totp_step, after.failed_attempts, after.locked_until) == (
        before.last_totp_step, before.failed_attempts, before.locked_until
    )


def test_rekeying_does_not_undo_a_change_the_running_service_made(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    record = storage.get_ui_user_by_id(user_id)
    assert record is not None
    storage.set_ui_user_totp_secret(user_id, "changed-meanwhile")

    assert not storage.replace_ui_user_totp_ciphertext(user_id, record.totp_secret, "rekeyed")

    after = storage.get_ui_user_by_id(user_id)
    assert after is not None and after.totp_secret == "changed-meanwhile"


def test_saved_credentials_are_readable_during_and_after_a_key_change(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = next(iter(server_settings.SECRET_FIELDS))
    storage.change_fleet_settings(
        {name: server_settings.encode_setting(name, "geheim",
                                              load_totp_key(os.environ["FLEET_TOTP_KEY"]))}
    )
    _, new = _switch(monkeypatch)
    stored = storage.fleet_settings([name])[name]
    assert server_settings.decode_setting(name, stored, load_totp_key(new)) == "geheim"
    assert admin.main(["rotate-totp-key"]) == 0
    monkeypatch.delenv("FLEET_TOTP_KEY_PREVIOUS")
    stored = storage.fleet_settings([name])[name]
    assert server_settings.decode_setting(name, stored, load_totp_key(new)) == "geheim"


def test_without_the_previous_key_an_old_row_stays_unreadable(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id, _ = _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    record = storage.get_ui_user_by_id(user_id)
    assert record is not None
    with pytest.raises(TotpDecryptionError):
        decrypt_totp_secret(record.totp_secret, user_id, load_totp_key(_new_key()))


def test_a_malformed_previous_key_stops_the_start(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    monkeypatch.setenv("FLEET_TOTP_KEY_PREVIOUS", "zu-kurz")
    # Open this test's database, not one an earlier test left cached (dropped on a server).
    monkeypatch.setattr(storage_module, "_storage_singleton", None)
    with pytest.raises(TotpKeyError, match="FLEET_TOTP_KEY_PREVIOUS"), TestClient(app):
        pass


def test_a_code_checked_while_its_row_is_re_encrypted_is_still_accepted(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service compares the stored ciphertext it read; rekeying changes that, not the secret."""
    user_id, _ = _account(storage, "landlord", os.environ["FLEET_TOTP_KEY"])
    _switch(monkeypatch)
    seen = storage.get_ui_user_by_id(user_id)  # what a sign-in in flight has read
    assert seen is not None
    assert admin.main(["rotate-totp-key"]) == 0
    now = datetime.now(UTC)
    credentials = (seen.password_hash, seen.totp_secret)

    assert storage.create_ui_session(
        user_id, "hash", "csrf", now, 3600, expected_credentials=credentials
    )
    session = storage.get_ui_session_by_token_hash("hash")
    assert session is not None
    assert storage.mark_ui_reauthenticated(user_id, session.id, now, seen.totp_secret)
    assert storage.record_ui_login_success(user_id, 1, expected_secret=seen.totp_secret)

    # Another secret (reset-totp, new authenticator) is still refused.
    key = load_totp_key(os.environ["FLEET_TOTP_KEY"])
    storage.set_ui_user_totp_secret(
        user_id, encrypt_totp_secret(pyotp.random_base32(), user_id, key)
    )
    assert not storage.record_ui_login_success(user_id, 2, expected_secret=seen.totp_secret)
    assert not storage.mark_ui_reauthenticated(user_id, session.id, now, seen.totp_secret)
    assert not storage.create_ui_session(
        user_id, "hash2", "csrf", now, 3600, expected_credentials=credentials
    )


def test_a_credential_changed_while_rekeying_keeps_the_new_value(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = next(iter(server_settings.SECRET_FIELDS))
    old = load_totp_key(os.environ["FLEET_TOTP_KEY"])
    storage.change_fleet_settings({name: server_settings.encode_setting(name, "alt", old)})
    new = load_totp_key(_switch(monkeypatch)[1])
    original = storage.change_fleet_settings
    saved_meanwhile: list[str] = []

    def admin_saves_first(changes, validate=None) -> None:  # type: ignore[no-untyped-def]
        if not saved_meanwhile:
            saved_meanwhile.append("neu")
            original({name: server_settings.encode_setting(name, "neu", new)})
        original(changes, validate)

    monkeypatch.setattr(storage, "change_fleet_settings", admin_saves_first)
    server_settings.rotate_setting_secrets(storage, old, new)

    stored = storage.fleet_settings([name])[name]
    assert server_settings.decode_setting(name, stored, new) == "neu"
