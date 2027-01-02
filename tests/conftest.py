"""Shared, repository-wide test fixtures (P6.2).

**`FLEET_TOTP_KEY` (P6.2, `fleet/totp_crypto.py`):** every test that creates
a UI account and then logs in through the real `/ui/login` flow or calls
`fleet.ui_auth.authenticate` directly needs a valid encryption key present
-- `authenticate` now decrypts `ui_users.totp_secret` before checking a
code. Set once, session-wide, here, so every existing test file's `user_id`
fixture only needs the one additional change of storing an *encrypted*
secret (via `store_encrypted_totp_secret` below) instead of also having to
manage this environment variable itself. A test that specifically exercises
"what happens with no/a wrong key" (`tests/test_totp_crypto.py`,
`tests/test_ui_auth.py`) uses `monkeypatch.delenv`/`monkeypatch.setenv`
instead, which restores this session default afterward."""

from __future__ import annotations

import base64
import os
import re
import secrets
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pyotp
import pytest
from sqlalchemy import delete, or_, select

from fleet.permissions import ADMIN_ROLE_NAME, ALL_PERMISSIONS, Permission
from fleet.storage import (
    AdminOutcome,
    ApartmentRecord,
    AssignmentRecord,
    DeviceRecord,
    DeviceRegistrationRecord,
    EventRecord,
    HeartbeatRecord,
    InventoryAuditLogRecord,
    PendingRestoreRecord,
    Storage,
    UiLoginThrottleRecord,
    UiUserRecord,
    hash_token,
    naive_utc,
)
from fleet.totp_crypto import encrypt_totp_secret
from fleet.ui_auth import generate_totp_secret, hash_password
from protocol.heartbeat import Heartbeat
from tests import server_database

# `FLEET_TEST_DATABASE_URL` (MariaDB/PostgreSQL run): redirect every
# `sqlite:///...` test database to a fresh server database. Must happen
# here, at import time, before any test module does `from fleet.storage
# import create_engine_from_url` -- see `tests/server_database.py`.
server_database.install()

_TEST_TOTP_KEY = base64.urlsafe_b64encode(b"\x42" * 32).decode("ascii")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "sqlite_only(reason): tests SQLite itself (file access, PRAGMA, a separate "
        "process on a SQLite URL); skipped when FLEET_TEST_DATABASE_URL is set.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not server_database.active():
        return
    skip = pytest.mark.skip(reason=f"sqlite_only, suite runs on {server_database.backend()}")
    for item in items:
        if item.get_closest_marker("sqlite_only") is not None:
            item.add_marker(skip)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    server_database.drop_all()


# Runs in every page of a browser test: a mailto:/tel:/sms: link would open a real app on the
# machine running it.
_SYSTEM_LINK_GUARD = """
addEventListener('click', event => {
  const link = event.target.closest && event.target.closest('a[href]');
  const href = link && link.getAttribute('href');
  if (href && /^(mailto|tel|sms):/i.test(href)) {
    event.preventDefault();
    console.error('SYSTEM-LINK ' + href);
  }
}, true);
"""


@pytest.fixture(autouse=True)
def system_links(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Blocks system links in every Playwright context and fails the test that clicks one."""
    opened: list[str] = []
    try:
        from playwright.sync_api import Browser
    except ImportError:  # pragma: no cover -- no browser extra, so no browser tests either
        yield opened
        return

    def guard(context: Any) -> None:
        context.add_init_script(_SYSTEM_LINK_GUARD)
        context.on("console", lambda message: opened.append(message.text)
                   if message.text.startswith("SYSTEM-LINK ") else None)

    def guarded(name: str, original: Any) -> Any:
        def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            result = original(self, *args, **kwargs)
            guard(result if name == "new_context" else result.context)
            return result

        return call

    for name in ("new_context", "new_page"):
        monkeypatch.setattr(Browser, name, guarded(name, getattr(Browser, name)))
    yield opened
    assert not opened, f"a browser test clicked a system link: {opened}"


@pytest.fixture(autouse=True)
def _server_database_cleanup(request: pytest.FixtureRequest) -> Any:
    """Drops the server databases a test created under its own `tmp_path`
    once it is done (no-op on SQLite)."""

    if not server_database.active():
        yield
        return
    tmp_path = str(request.getfixturevalue("tmp_path"))
    before = server_database.snapshot()
    yield
    server_database.drop_new(before, tmp_path)


@pytest.fixture
def database_backend() -> str:
    """`sqlite`, `mysql` or `postgresql`."""

    return server_database.backend()


@pytest.fixture(autouse=True, scope="session")
def _fleet_totp_key_env() -> None:
    os.environ.setdefault("FLEET_TOTP_KEY", _TEST_TOTP_KEY)


def running_clock_from(start: datetime) -> Callable[[], datetime]:
    """A clock that advances in real time from `start` instead of from the wall clock.

    For code that waits on its own `now()` (a health deadline): a frozen clock would never
    reach the deadline, the wall clock makes the test depend on the time of day (outside
    an update window between 23:59 and midnight, card D837E75D)."""

    started = time.monotonic()
    return lambda: start + timedelta(seconds=time.monotonic() - started)


def ensure_assigned(storage: Storage, apartment_id: str) -> None:
    """An apartment is only in operation with an open device assignment; gives
    an existing, not retired one a stand-in device if it has none."""

    record = storage.get_apartment(apartment_id)
    assert record is not None
    if record.state == "retired" or storage.get_current_assignment(apartment_id) is not None:
        return
    device_id = f"{_STAND_IN_PREFIX}{apartment_id}"
    storage.register_device(
        device_id,
        model="rpi4",
        acquisition_date=date(2026, 1, 1),
        image_version="1",
        watchdog_version="1",
    )
    assign_device(storage, device_id, apartment_id)


def set_apartment_token(storage: Storage, apartment_id: str, token: str) -> None:
    """Gives `apartment_id` a known bearer token (only its hash is stored),
    creating the apartment if there is none. In operation a token only exists
    together with an open device assignment (`Storage.issue_device_token`), so
    an unassigned apartment that is not retired gets one here, the way the
    service assigns a device (`assign_device`)."""

    with storage.session() as session:
        record = session.get(ApartmentRecord, apartment_id)
        if record is None:
            record = ApartmentRecord(
                id=apartment_id,
                label=apartment_id,
                state="occupied",
                heating_circuits=0,
                pilot_mode=False,
            )
            session.add(record)
    ensure_assigned(storage, apartment_id)
    with storage.session() as session:
        record = session.get(ApartmentRecord, apartment_id)
        assert record is not None
        record.token_hash = hash_token(token)


def is_ip_login_blocked(storage: Storage, ip: str, now: datetime) -> bool:
    """Whether the login throttle currently blocks `ip` (read only)."""

    with storage.session() as session:
        record = session.get(UiLoginThrottleRecord, ip)
        if record is None or record.blocked_until is None:
            return False
        return naive_utc(now) < record.blocked_until


def list_apartments_by_property(storage: Storage, property_id: int) -> list[ApartmentRecord]:
    return [a for a in storage.list_apartments() if a.property_id == property_id]


def list_heartbeats(storage: Storage, apartment_id: str) -> list[Heartbeat]:
    """Every stored heartbeat in full, oldest first (test read-back only)."""

    with storage.session() as session:
        rows = session.scalars(
            select(HeartbeatRecord)
            .where(HeartbeatRecord.apartment_id == apartment_id)
            .order_by(HeartbeatRecord.received_at)
        ).all()
        return [Heartbeat.model_validate_json(row.payload_json) for row in rows]


def list_events(storage: Storage, apartment_id: str) -> list[EventRecord]:
    """Every stored fault event, oldest first, detached (test read-back only)."""

    with storage.session() as session:
        rows = list(
            session.scalars(
                select(EventRecord)
                .where(EventRecord.apartment_id == apartment_id)
                .order_by(EventRecord.received_at)
            ).all()
        )
        session.expunge_all()
        return rows


def list_audit_log_for_entity(
    storage: Storage, entity_type: str, entity_id: str
) -> list[InventoryAuditLogRecord]:
    """One entity's audit log, newest first (the product has no such view)."""

    with storage.session() as session:
        rows = list(
            session.scalars(
                select(InventoryAuditLogRecord)
                .where(
                    InventoryAuditLogRecord.entity_type == entity_type,
                    InventoryAuditLogRecord.entity_id == entity_id,
                )
                .order_by(InventoryAuditLogRecord.timestamp.desc())
            ).all()
        )
        session.expunge_all()
        return rows


# The device `set_apartment_token` assigns on its own; a test that assigns a
# device of its choice afterwards replaces it without a trace.
_STAND_IN_PREFIX = "test-device-"


def _drop_stand_in_assignment(storage: Storage, apartment_id: str) -> None:
    stand_in = f"{_STAND_IN_PREFIX}{apartment_id}"
    with storage.session() as session:
        for model, column in (
            (AssignmentRecord, AssignmentRecord.device_id),
            (DeviceRegistrationRecord, DeviceRegistrationRecord.device_id),
            (DeviceRecord, DeviceRecord.id),
        ):
            session.execute(delete(model).where(column == stand_in))
        session.execute(delete(InventoryAuditLogRecord).where(or_(
            InventoryAuditLogRecord.entity_id == stand_in,
            InventoryAuditLogRecord.entity_id.endswith(f":{stand_in}"),
        )))


def assign_device(
    storage: Storage,
    device_id: str,
    apartment_id: str,
    *,
    now: datetime = datetime(2026, 1, 1, tzinfo=UTC),
    reason: str = "Erstinbetriebnahme",
    ui_user: str = "landlord",
) -> None:
    """Assigns a registered device to a free apartment the way the service
    does: prepare, the device's report, then the landlord's confirmation
    (`Storage.confirm_device`, the only way an assignment arises in
    operation, section 20.2). The device ends `in_service`, the
    registration confirmed; there is no second route that skips the
    verification code (card 0DE1BB96)."""

    if device_id != f"{_STAND_IN_PREFIX}{apartment_id}":
        _drop_stand_in_assignment(storage, apartment_id)
    raw_code = storage.prepare_device(
        device_id, ui_username=ui_user, confirmed_reset=False, now=now
    )
    verification_code = secrets.token_hex(4)
    assert storage.record_device_report(
        raw_code, f"pubkey-{device_id}", verification_code, now
    )
    storage.confirm_device(
        device_id,
        apartment_id,
        verification_code,
        ui_user=ui_user,
        reason=reason,
        replace_previous=False,
        previous_device_target_state=None,
        now=now + timedelta(minutes=1),
    )


def store_encrypted_totp_secret(storage: Storage, user_id: int, secret: str) -> None:
    """Encrypts `secret` for `user_id` with the session's `FLEET_TOTP_KEY`
    and writes it -- the one extra step every `user_id` fixture across the
    test suite now needs after `Storage.create_ui_user` (P6.2: that column
    holds ciphertext, not the plaintext base32 secret, from migration 0019
    onward)."""

    key = base64.urlsafe_b64decode(os.environ.get("FLEET_TOTP_KEY", _TEST_TOTP_KEY))
    storage.set_ui_user_totp_secret(user_id, encrypt_totp_secret(secret, user_id, key))


def ensure_admin_role(storage: Storage) -> int:
    """Id of the "Administrator" role (all permissions). Migration 0020
    creates it; recreated here for a storage that bypassed the migration."""

    role = storage.get_ui_role_by_name(ADMIN_ROLE_NAME)
    if role is None:  # pragma: no cover -- migration 0020 always creates it
        role = storage.create_ui_role(ADMIN_ROLE_NAME, ALL_PERMISSIONS)
    return role.id


def set_role_permissions(storage: Storage, role_id: int, permissions: set[Permission]) -> None:
    """Changes a role's permissions the way the service does
    (`Storage.update_ui_role`, name unchanged) and fails on a refusal."""

    role = storage.get_ui_role(role_id)
    assert role is not None
    outcome = storage.update_ui_role(role_id, role.name, permissions, datetime.now(UTC))
    assert outcome is AdminOutcome.OK, outcome


def create_ui_user_with_totp(
    storage: Storage,
    username: str,
    password_hash: str,
    totp_secret: str,
    created_at: object,
    role_id: int | None = None,
) -> UiUserRecord:
    """`Storage.create_ui_user` plus the P6.2 encryption step, in one call
    -- for the handful of tests that create a user inline (not via the
    `user_id` fixture) and then log in for real."""

    record = storage.create_ui_user(
        username=username,
        password_hash=password_hash,
        totp_secret="",
        created_at=created_at,  # type: ignore[arg-type]
        role_id=ensure_admin_role(storage) if role_id is None else role_id,
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    return storage.get_ui_user_by_id(record.id)  # type: ignore[return-value]


_LOGIN_USERNAME = "roleuser"


def login_with_role(client: Any, storage: Storage, role_id: int) -> UiUserRecord:
    """Creates a user with `role_id` and logs `client` in through the real
    `/ui/login` flow (password + TOTP). Returns the user."""

    password = secrets.token_urlsafe(16)
    totp_secret = generate_totp_secret()
    record = storage.create_ui_user(
        username=_LOGIN_USERNAME,
        password_hash=hash_password(password),
        totp_secret="",
        created_at=datetime.now(UTC),
        role_id=role_id,
    )
    store_encrypted_totp_secret(storage, record.id, totp_secret)
    page = client.get("/ui/login")
    match = re.search(r'name="pre_csrf" value="([^"]*)"', page.text)
    assert match is not None
    response = client.post(
        "/ui/login",
        data={
            "username": _LOGIN_USERNAME,
            "password": password,
            "totp_code": pyotp.TOTP(totp_secret).at(datetime.now(UTC)),
            "pre_csrf": match.group(1),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    return storage.get_ui_user_by_id(record.id)  # type: ignore[return-value]


@pytest.fixture
def login_as(client: Any, storage: Storage) -> Callable[..., UiUserRecord]:
    """`login_as(role_id=...)`: creates a user with that role and logs the
    module's `client` fixture in (needs `client` and `storage` fixtures)."""

    def _login(role_id: int) -> UiUserRecord:
        return login_with_role(client, storage, role_id)

    return _login


def pending_restore(storage: Storage, apartment_id: str) -> PendingRestoreRecord | None:
    """The still fetchable restore of an apartment."""

    with storage.session() as session:
        row = session.scalar(
            select(PendingRestoreRecord).where(
                PendingRestoreRecord.apartment_id == apartment_id,
                PendingRestoreRecord.expires_at > datetime.now(UTC).replace(tzinfo=None),
            )
        )
        session.expunge_all()
        return row
