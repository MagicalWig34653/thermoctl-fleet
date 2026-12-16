"""Tests the endpoint scaffold of the fleet service, plus the token check
per apartment (P1.1, docs/specification.md sections 4, 18.1).

`GET /healthz` must respond (CLAUDE.md requires this for every endpoint). The
remaining endpoints are deliberately unfinished -- once authenticated, this
checks that they actually abort with `NotImplementedError` and a reference to
the specification, instead of silently pretending something happened that did
not (e.g. a 204 with no effect at all).

The four endpoints P1.1 protects (`receive_heartbeat`, `receive_event`,
`commands_stream`, `receive_command_result`) additionally get a real,
migrated SQLite database per test (`tmp_path`, via `fleet.storage.upgrade` --
no mock, following the same pattern as `tests/test_storage.py`), wired in via
`app.dependency_overrides[get_storage]`, and a token built at runtime with
`secrets.token_urlsafe` (CLAUDE.md: "no secrets in the repo, not even as a
real-looking example value").
"""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pydantic
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import fleet.app as fleet_app
import fleet.storage as storage_module
import protocol.commands as protocol_commands
from fleet.alarms import NotifierConfigError
from fleet.app import app
from fleet.storage import (
    CommandLogExcerptRecord,
    CommandRecord,
    Storage,
    create_storage,
    get_storage,
    upgrade,
)
from protocol import Heartbeat, LogExcerpt
from protocol.commands import CommandType
from protocol.version import PROTOCOL_VERSION
from tests import server_database
from tests.conftest import list_events, list_heartbeats, set_apartment_token

APARTMENT = "house7-a03"
OTHER_APARTMENT = "house7-a04"

HEARTBEAT_EXAMPLE = {
    "apartment": APARTMENT,
    "sent_at": "2026-09-22T14:03:11Z",
    "agent": "0.1.0",
    "protocol_version": PROTOCOL_VERSION,
    "thermoctl": {"version": "0.9.5", "reachable": True, "mode": "armed"},
    "control": {
        "last_decision": "2026-09-22T14:02:47Z",
        "zones": 6,
        "zones_with_heat_demand": 2,
        "zones_without_reading": 0,
    },
    "devices": {
        "zigbee_bridge": "connected",
        "weakest_battery_percent": 62,
        "worst_signal_quality": 47,
        "silent_devices": 0,
    },
    "system": {
        "uptime_s": 962114,
        "memory_free_percent": 41,
        "disk_free_percent": 68,
        "clock_drift_s": 0.4,
    },
    "open_faults": [],
}

EVENT_EXAMPLE = {
    "schluessel": "zigbee2mqtt:bridge",
    "schwere": "stoerung",
    "titel": "Zigbee2MQTT unreachable",
    "text": "The bridge has not responded for 5 minutes.",
}


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def db_path(tmp_path: object) -> str:
    return f"{tmp_path}/fleet-test.db"


@pytest.fixture
def storage(db_path: str) -> Storage:
    url = f"sqlite:///{db_path}"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    """A `TestClient` with `get_storage` overridden onto a real, migrated,
    per-test SQLite database -- not the module-level singleton, and not a
    mock (see the module docstring)."""

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, raise_server_exceptions=True)
    finally:
        app.dependency_overrides.pop(get_storage, None)


@pytest.fixture
def token(storage: Storage) -> str:
    """A valid, freshly generated token for `APARTMENT`."""

    generated = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, APARTMENT, generated)
    return generated


@pytest.fixture
def other_token(storage: Storage) -> str:
    """A valid token, but for `OTHER_APARTMENT`, not `APARTMENT`."""

    generated = f"agent_{OTHER_APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, OTHER_APARTMENT, generated)
    return generated


def test_healthz_responds(client: TestClient) -> None:
    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_lifespan_starts_and_cancels_the_alarm_background_task(
    monkeypatch: pytest.MonkeyPatch, db_path: str
) -> None:
    """P2.2 (section 8): `fleet.app.lifespan` starts the periodic
    absence-alarm background task on startup and cancels it cleanly on
    shutdown. The check logic itself (`check_absence_alarms`) is fully
    covered with an injected clock in `tests/test_alarms.py`; this only
    confirms the scheduling wrapper wires up and tears down without error
    -- see `fleet.app._alarm_check_loop`'s own `# pragma: no cover` for why
    its infinite loop body is deliberately not exercised here (it would
    otherwise need either a real wait or an artificial construction that
    tests the wrapper rather than anything real)."""

    upgrade(f"sqlite:///{db_path}")  # P5.1c: lifespan now rotates the epoch, needs the table
    monkeypatch.setenv("FLEET_DATABASE_URL", f"sqlite:///{db_path}")
    # Large on purpose -- the loop's single `asyncio.sleep` call must not
    # actually fire while this test's `with` block is open.
    monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "3600")
    storage_module._storage_singleton = None
    try:
        with TestClient(app) as lifespan_client:
            response = lifespan_client.get("/healthz")
            assert response.status_code == 200
    finally:
        storage_module._storage_singleton = None


def test_lifespan_fails_loudly_on_a_misconfigured_alert_channel(
    monkeypatch: pytest.MonkeyPatch, db_path: str
) -> None:
    """Cross-review: `load_notifiers_from_env` used to be called from
    *inside* `_alarm_check_loop`, so a misconfigured alert channel (here:
    `FLEET_ALERT_SMTP_HOST` set without the required `FLEET_ALERT_SMTP_FROM`/
    `FLEET_ALERT_SMTP_TO`) raised on the background task's first iteration,
    got caught by the task's own `except Exception`, logged once, and the
    service then ran forever with silently no notifier configured at all --
    contrary to what the surrounding comment claimed. `fleet.app.lifespan`
    now parses the configuration itself, before the task ever starts, so
    entering the app's lifespan (as `TestClient(app)`'s `with` block does)
    must raise `NotifierConfigError` here -- application *startup* fails
    loudly, not a background task nobody is watching."""

    upgrade(f"sqlite:///{db_path}")  # P5.1c: lifespan now rotates the epoch, needs the table
    monkeypatch.setenv("FLEET_DATABASE_URL", f"sqlite:///{db_path}")
    monkeypatch.setenv("FLEET_ALERT_SMTP_HOST", "smtp.example.invalid")
    monkeypatch.delenv("FLEET_ALERT_SMTP_FROM", raising=False)
    monkeypatch.delenv("FLEET_ALERT_SMTP_TO", raising=False)
    storage_module._storage_singleton = None
    try:
        with pytest.raises(NotifierConfigError), TestClient(app):
            pass
    finally:
        storage_module._storage_singleton = None


def test_lifespan_fails_loudly_when_the_epoch_rotation_cannot_resolve_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P5.1c, cross-review round 2 (main-session decision): a failed
    epoch rotation at startup must abort startup loudly, exactly like a
    misconfigured alert channel just above -- not be caught and merely
    logged (an earlier draft did catch every exception here and only log
    it, which was rejected: a silently failed rotation in production would
    mean the restore protection this whole package exists to provide is
    gone, without anyone noticing -- the wrong trade to make for what
    turned out to be a test-fixture ordering problem, fixed on the test
    side instead, see `tests/test_agent_fetch_logs.py`).

    No `FLEET_DATABASE_URL` and no `app.dependency_overrides[get_storage]`
    registered -- storage cannot be resolved at all, so entering the
    lifespan (`with TestClient(app)`) must raise `RuntimeError` straight
    out of `Storage`'s own `get_storage()`, not swallow it."""

    monkeypatch.delenv("FLEET_DATABASE_URL", raising=False)
    storage_module._storage_singleton = None
    try:
        with pytest.raises(RuntimeError), TestClient(app):
            pass
    finally:
        storage_module._storage_singleton = None


def test_lifespan_fails_loudly_when_rotate_epoch_itself_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the same guarantee: even when storage resolves
    successfully, a failure *inside* `Storage.rotate_epoch` itself (e.g. a
    database error) must still abort startup loudly, not be swallowed."""

    class _BrokenStorage:
        def rotate_epoch(self, now: datetime) -> str:
            raise RuntimeError("simulated database failure during epoch rotation")

    app.dependency_overrides[get_storage] = lambda: _BrokenStorage()
    storage_module._storage_singleton = None
    try:
        with (
            pytest.raises(RuntimeError, match="simulated database failure"),
            TestClient(app),
        ):
            pass
    finally:
        app.dependency_overrides.pop(get_storage, None)
        storage_module._storage_singleton = None


def test_lifespan_rotates_the_epoch_on_every_service_start(
    monkeypatch: pytest.MonkeyPatch, db_path: str
) -> None:
    """P5.1c, cross-review: `fleet.app.lifespan` rotates the fleet
    database epoch on every service start, not only via the manual
    `rotate-epoch` CLI -- entering the lifespan twice (two separate
    "service starts" against the same database) must produce two
    different epochs."""

    url = f"sqlite:///{db_path}"
    upgrade(url)
    monkeypatch.setenv("FLEET_DATABASE_URL", url)
    monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "3600")

    storage_module._storage_singleton = None
    try:
        with TestClient(app):
            pass
    finally:
        storage_module._storage_singleton = None
    first_epoch = create_storage(url).get_epoch()

    storage_module._storage_singleton = None
    try:
        with TestClient(app):
            pass
    finally:
        storage_module._storage_singleton = None
    second_epoch = create_storage(url).get_epoch()

    assert first_epoch != second_epoch


def test_lifespan_restart_an_old_bookmark_resumes_from_0_without_losing_a_pending_command(
    monkeypatch: pytest.MonkeyPatch, db_path: str
) -> None:
    """P5.1c, cross-review: the automatic epoch rotation on every service
    start must not lose a still-pending command -- an agent's
    `Last-Event-ID`, persisted before the "restart" (this test's own
    `upgrade`/`create_command` setup, done against the *pre-rotation*
    epoch), fails the epoch check on the *post-restart* service (a fresh
    `TestClient(app)` lifespan, which just rotated it) and falls back to
    `0`, delivering the still-pending command rather than skipping it."""

    url = f"sqlite:///{db_path}"
    upgrade(url)
    setup_storage = create_storage(url)
    token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(setup_storage, APARTMENT, token)
    old_epoch = setup_storage.get_epoch()
    command = setup_storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    pending = setup_storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    persisted_last_event_id = f"{old_epoch}.{pending[0].sequence}"

    monkeypatch.setenv("FLEET_DATABASE_URL", url)
    monkeypatch.setenv("FLEET_ALARM_CHECK_INTERVAL_S", "3600")
    storage_module._storage_singleton = None
    try:
        with TestClient(app) as restarted_client:
            response = restarted_client.get(
                "/v1/commands?wait=0",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Last-Event-ID": persisted_last_event_id,
                },
            )
    finally:
        storage_module._storage_singleton = None

    assert create_storage(url).get_epoch() != old_epoch
    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [command.id]


# -----------------------------------------------------------------------------
# POST /v1/heartbeat
# -----------------------------------------------------------------------------


def test_heartbeat_without_a_token_is_401(client: TestClient) -> None:
    response = client.post("/v1/heartbeat", json=HEARTBEAT_EXAMPLE)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_heartbeat_with_a_wrong_scheme_is_401(client: TestClient) -> None:
    response = client.post(
        "/v1/heartbeat",
        json=HEARTBEAT_EXAMPLE,
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )

    assert response.status_code == 401


def test_heartbeat_with_an_empty_token_is_401(client: TestClient) -> None:
    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers={"Authorization": "Bearer "}
    )

    assert response.status_code == 401


def test_heartbeat_with_a_wrong_token_is_403(
    client: TestClient, token: str
) -> None:
    wrong_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(wrong_token)
    )

    assert response.status_code == 403


def test_heartbeat_with_an_unregistered_apartment_token_is_403(client: TestClient) -> None:
    """No apartment has ever had a token set -- the hash lookup finds nothing."""

    unknown_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(unknown_token)
    )

    assert response.status_code == 403


def test_heartbeat_with_a_valid_token_is_204(client: TestClient, token: str) -> None:
    """P2.1: the endpoint is implemented, so a valid, well-formed request
    now returns 204, not `NotImplementedError`."""

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(token)
    )

    assert response.status_code == 204


def test_heartbeat_for_another_apartment_than_the_token_is_403(
    client: TestClient, other_token: str
) -> None:
    """`other_token` authenticates as `OTHER_APARTMENT`, but the body reports
    for `APARTMENT` -- an agent must not report for another apartment."""

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(other_token)
    )

    assert response.status_code == 403


def test_heartbeat_missing_token_and_malformed_body_is_401_not_422(client: TestClient) -> None:
    """The token check must run before the body is acted on -- an
    unauthenticated request gets 401, never a 422 that would leak which
    fields of the (rejected) body were wrong."""

    malformed = {k: v for k, v in HEARTBEAT_EXAMPLE.items() if k != "system"}

    response = client.post("/v1/heartbeat", json=malformed)

    assert response.status_code == 401


def test_heartbeat_endpoint_rejects_a_malformed_body_structurally(
    client: TestClient, token: str
) -> None:
    """With a valid token, a structurally malformed body still gets a 422 --
    the token check does not swallow ordinary validation."""

    malformed = {k: v for k, v in HEARTBEAT_EXAMPLE.items() if k != "system"}

    response = client.post("/v1/heartbeat", json=malformed, headers=_bearer(token))

    assert response.status_code == 422


def test_heartbeat_rejected_request_stores_nothing(
    client: TestClient, storage: Storage
) -> None:
    """A 401 must not have any side effect on storage."""

    response = client.post("/v1/heartbeat", json=HEARTBEAT_EXAMPLE)

    assert response.status_code == 401
    assert list_heartbeats(storage, APARTMENT) == []


def test_heartbeat_for_another_apartment_than_the_token_stores_nothing(
    client: TestClient, storage: Storage, other_token: str
) -> None:
    """The 403 for a body/token apartment mismatch (see above) must not have
    stored anything for either apartment."""

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(other_token)
    )

    assert response.status_code == 403
    assert list_heartbeats(storage, APARTMENT) == []
    assert list_heartbeats(storage, OTHER_APARTMENT) == []


# -----------------------------------------------------------------------------
# POST /v1/heartbeat -- storage and version compatibility (P2.1, sections 5, 18.2)
# -----------------------------------------------------------------------------


def _heartbeat_payload(protocol_version: int, **extra: object) -> dict[str, object]:
    return {**HEARTBEAT_EXAMPLE, "protocol_version": protocol_version, **extra}


def test_heartbeat_lower_protocol_version_is_flagged_outdated(
    client: TestClient, storage: Storage, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Section 18.2: a lower `protocol_version` than our own is accepted and
    stored, and the apartment is derived as "outdated version" on read."""

    monkeypatch.setattr("fleet.storage.PROTOCOL_VERSION", 5)

    response = client.post(
        "/v1/heartbeat", json=_heartbeat_payload(1), headers=_bearer(token)
    )

    assert response.status_code == 204
    latest = storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    assert latest.outdated is True


def test_heartbeat_equal_protocol_version_is_not_outdated(
    client: TestClient, storage: Storage, token: str
) -> None:
    response = client.post(
        "/v1/heartbeat",
        json=_heartbeat_payload(PROTOCOL_VERSION),
        headers=_bearer(token),
    )

    assert response.status_code == 204
    latest = storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    assert latest.outdated is False


def test_heartbeat_higher_protocol_version_is_accepted_and_not_outdated(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Forward compatibility (section 18.2): a higher version is never
    rejected, and is not flagged "outdated" either -- only *lower* is."""

    response = client.post(
        "/v1/heartbeat",
        json=_heartbeat_payload(PROTOCOL_VERSION + 1),
        headers=_bearer(token),
    )

    assert response.status_code == 204
    latest = storage.get_latest_heartbeat(APARTMENT)
    assert latest is not None
    assert latest.outdated is False


def test_heartbeat_higher_version_with_an_unknown_extra_field_is_204(
    client: TestClient, token: str
) -> None:
    """A future agent on a higher protocol version may send a field this
    service does not know yet -- `Heartbeat` must ignore it (Pydantic's
    default `extra="ignore"`), not reject the request with a 422."""

    payload = _heartbeat_payload(
        PROTOCOL_VERSION + 1, a_field_this_version_does_not_know_yet="unexpected"
    )

    response = client.post("/v1/heartbeat", json=payload, headers=_bearer(token))

    assert response.status_code == 204


def test_heartbeat_stored_and_read_back_equals_what_was_sent(
    client: TestClient, storage: Storage, token: str
) -> None:
    """The spec-section-5 example (`HEARTBEAT_EXAMPLE`), reused here as
    P1.2's tests reuse it for events -- round-trips through storage
    unchanged."""

    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(token)
    )

    assert response.status_code == 204
    stored = list_heartbeats(storage, APARTMENT)
    assert len(stored) == 1
    assert stored[0] == Heartbeat.model_validate(HEARTBEAT_EXAMPLE)


def test_heartbeat_is_stored_under_the_authenticated_apartment(
    client: TestClient, storage: Storage, token: str
) -> None:
    response = client.post(
        "/v1/heartbeat", json=HEARTBEAT_EXAMPLE, headers=_bearer(token)
    )

    assert response.status_code == 204
    assert len(list_heartbeats(storage, APARTMENT)) == 1
    assert list_heartbeats(storage, OTHER_APARTMENT) == []


# -----------------------------------------------------------------------------
# POST /v1/heartbeats -- catch-up batch (P2.1b, sections 5, 18.2)
# -----------------------------------------------------------------------------


def _heartbeat_at(sent_at: str, apartment: str = APARTMENT) -> dict[str, object]:
    return {**HEARTBEAT_EXAMPLE, "apartment": apartment, "sent_at": sent_at}


def _batch(count: int, apartment: str = APARTMENT) -> list[dict[str, object]]:
    """`count` heartbeats with distinct, ascending `sent_at` values, 2
    minutes apart (the real heartbeat interval, section 5) -- 240 of them
    span 8 hours, matching "at most the last 240, i.e. eight hours"."""

    base = datetime(2026, 9, 22, 0, 0, 0, tzinfo=UTC)
    return [
        _heartbeat_at(
            (base + timedelta(minutes=2 * i)).isoformat().replace("+00:00", "Z"),
            apartment,
        )
        for i in range(count)
    ]


def test_heartbeats_batch_without_a_token_is_401(client: TestClient) -> None:
    response = client.post("/v1/heartbeats", json=_batch(3))

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_heartbeats_batch_without_a_token_stores_nothing(
    client: TestClient, storage: Storage
) -> None:
    response = client.post("/v1/heartbeats", json=_batch(3))

    assert response.status_code == 401
    assert list_heartbeats(storage, APARTMENT) == []


def test_heartbeats_batch_missing_token_and_malformed_body_is_401_not_422(
    client: TestClient,
) -> None:
    """Same rule as the singular endpoint (P1.1): the token check runs
    before the body is acted on, so an unauthenticated request gets 401
    even for a structurally malformed body."""

    malformed = [{k: v for k, v in HEARTBEAT_EXAMPLE.items() if k != "system"}]

    response = client.post("/v1/heartbeats", json=malformed)

    assert response.status_code == 401


def test_heartbeats_batch_of_several_is_204_and_all_stored_in_sent_at_order(
    client: TestClient, storage: Storage, token: str
) -> None:
    response = client.post("/v1/heartbeats", json=_batch(5), headers=_bearer(token))

    assert response.status_code == 204
    stored = list_heartbeats(storage, APARTMENT)
    assert len(stored) == 5
    assert [hb.sent_at for hb in stored] == sorted(hb.sent_at for hb in stored)


def test_heartbeats_batch_exactly_240_is_accepted(
    client: TestClient, storage: Storage, token: str
) -> None:
    response = client.post("/v1/heartbeats", json=_batch(240), headers=_bearer(token))

    assert response.status_code == 204
    assert len(list_heartbeats(storage, APARTMENT)) == 240


def test_heartbeats_batch_of_241_is_422(client: TestClient, token: str) -> None:
    response = client.post("/v1/heartbeats", json=_batch(241), headers=_bearer(token))

    assert response.status_code == 422


def test_heartbeats_batch_empty_list_is_422(client: TestClient, token: str) -> None:
    response = client.post("/v1/heartbeats", json=[], headers=_bearer(token))

    assert response.status_code == 422


def test_heartbeats_batch_one_entry_for_another_apartment_is_403(
    client: TestClient, storage: Storage, token: str
) -> None:
    """One entry names a different apartment than the token -- the whole
    batch is rejected and nothing from it is stored, not just the bad
    entry."""

    batch = _batch(3) + [_heartbeat_at("2026-09-22T09:00:00Z", OTHER_APARTMENT)]

    response = client.post("/v1/heartbeats", json=batch, headers=_bearer(token))

    assert response.status_code == 403
    assert list_heartbeats(storage, APARTMENT) == []
    assert list_heartbeats(storage, OTHER_APARTMENT) == []


def test_heartbeats_batch_resent_is_not_duplicated(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Re-sending the same batch (e.g. after a lost response) must not
    produce duplicate rows -- idempotency keyed on `sent_at` per apartment."""

    batch = _batch(5)

    first = client.post("/v1/heartbeats", json=batch, headers=_bearer(token))
    second = client.post("/v1/heartbeats", json=batch, headers=_bearer(token))

    assert first.status_code == 204
    assert second.status_code == 204
    assert len(list_heartbeats(storage, APARTMENT)) == 5


def test_heartbeats_batch_overlapping_a_live_heartbeat_is_not_duplicated(
    client: TestClient, storage: Storage, token: str
) -> None:
    """A heartbeat already received live via `POST /v1/heartbeat` and then
    contained in a later catch-up batch must not be stored twice."""

    live = _heartbeat_at("2026-09-22T05:00:00Z")
    live_response = client.post("/v1/heartbeat", json=live, headers=_bearer(token))
    assert live_response.status_code == 204

    batch = [live, *_batch(3)]
    batch_response = client.post("/v1/heartbeats", json=batch, headers=_bearer(token))

    assert batch_response.status_code == 204
    stored = list_heartbeats(storage, APARTMENT)
    assert len(stored) == 4
    assert len({hb.sent_at for hb in stored}) == 4


# -----------------------------------------------------------------------------
# POST /v1/events/{apartment}
# -----------------------------------------------------------------------------


def test_event_without_a_token_is_401(client: TestClient) -> None:
    response = client.post(f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_event_with_a_wrong_scheme_is_401(client: TestClient) -> None:
    response = client.post(
        f"/v1/events/{APARTMENT}",
        json=EVENT_EXAMPLE,
        headers={"Authorization": "Token abc"},
    )

    assert response.status_code == 401


def test_event_with_a_wrong_token_is_403(client: TestClient, token: str) -> None:
    wrong_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(wrong_token)
    )

    assert response.status_code == 403


def test_event_with_an_unknown_apartment_is_403(client: TestClient) -> None:
    unknown_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(unknown_token)
    )

    assert response.status_code == 403


def test_event_endpoint_accepts_the_real_webhook_payload_with_a_valid_token(
    client: TestClient, token: str
) -> None:
    """Section 18.1: the apartment is embedded in the address, not in the
    body. P1.2: the endpoint is implemented, so a valid, well-formed request
    now returns 204, not `NotImplementedError`."""

    response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(token)
    )

    assert response.status_code == 204


def test_event_with_another_apartments_token_on_this_address_is_403(
    client: TestClient, other_token: str
) -> None:
    """`other_token` is valid for `OTHER_APARTMENT` but presented on
    `APARTMENT`'s address."""

    response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(other_token)
    )

    assert response.status_code == 403


def test_event_missing_token_and_malformed_body_is_401_not_422(client: TestClient) -> None:
    response = client.post(
        f"/v1/events/{APARTMENT}",
        json={"schwere": "stoerung", "titel": "...", "text": "..."},
    )

    assert response.status_code == 401


def test_event_endpoint_rejects_a_malformed_body_structurally(
    client: TestClient, token: str
) -> None:
    response = client.post(
        f"/v1/events/{APARTMENT}",
        json={"schwere": "stoerung", "titel": "...", "text": "..."},
        headers=_bearer(token),
    )

    assert response.status_code == 422


def test_rotated_token_old_one_is_403_new_one_passes(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Section 4: "the cloud can issue a new token; the old token is invalid
    immediately afterward." """

    old_token = token
    new_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, APARTMENT, new_token)

    old_response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(old_token)
    )
    assert old_response.status_code == 403

    new_response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(new_token)
    )
    assert new_response.status_code == 204


# -----------------------------------------------------------------------------
# POST /v1/events/{apartment} -- storage (P1.2, sections 6, 8, 18.1, 22.1)
# -----------------------------------------------------------------------------


def _event_payload(schluessel: str, schwere: str = "stoerung") -> dict[str, str]:
    return {
        "schluessel": schluessel,
        "schwere": schwere,
        "titel": "irrelevant title",
        "text": "irrelevant text",
    }


@pytest.mark.parametrize(
    ("schluessel", "expected_kind"),
    [
        ("fenster:bathroom", "window_alarm"),
        ("schaltbefehl:radiator-3", "command_failure"),
        ("zigbee2mqtt:brücke", "bridge_fault"),
        ("tenant-report:bathroom:heating_cold", "tenant_report"),
    ],
)
def test_event_stores_the_derived_fault_kind_for_known_prefixes(
    client: TestClient,
    storage: Storage,
    token: str,
    schluessel: str,
    expected_kind: str,
) -> None:
    """Section 22.1's key table, four of the six kinds (the fifth and sixth,
    sensor fault and stuck reading, are the `sensor:` special case below,
    since both map to the very same key)."""

    before = datetime.now(UTC)

    response = client.post(
        f"/v1/events/{APARTMENT}",
        json=_event_payload(schluessel),
        headers=_bearer(token),
    )

    after = datetime.now(UTC)
    assert response.status_code == 204

    rows = list_events(storage, APARTMENT)
    assert len(rows) == 1
    row = rows[0]
    assert row.apartment_id == APARTMENT
    assert row.schluessel == schluessel
    assert row.schwere == "stoerung"
    assert row.fault_kind == expected_kind
    received_at = row.received_at.replace(tzinfo=UTC)
    assert before <= received_at <= after


def test_event_sensor_prefix_special_case_stores_no_kind_for_either_fault(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Section 22.1: sensor fault and stuck reading deliberately share the
    exact same key `sensor:<zone-id>` -- thermoctl maps both onto the same
    Home Assistant entity, so the fleet service must not (and structurally
    cannot) infer which of the two occurred from the key alone. Both reports
    are stored with `fault_kind` = None ("other report"), not guessed."""

    key = "sensor:bathroom"

    for _ in range(2):  # once "as" a sensor fault, once "as" a stuck reading
        response = client.post(
            f"/v1/events/{APARTMENT}",
            json=_event_payload(key),
            headers=_bearer(token),
        )
        assert response.status_code == 204

    rows = list_events(storage, APARTMENT)
    assert len(rows) == 2
    assert all(row.schluessel == key for row in rows)
    assert all(row.fault_kind is None for row in rows)


def test_event_with_unknown_prefix_is_204_and_stored_as_other_report(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Section 18.1/22.1: an unknown prefix is "other report", never an
    error -- 204, `fault_kind` None."""

    response = client.post(
        f"/v1/events/{APARTMENT}",
        json=_event_payload("some-future-prefix:42"),
        headers=_bearer(token),
    )

    assert response.status_code == 204
    rows = list_events(storage, APARTMENT)
    assert len(rows) == 1
    assert rows[0].fault_kind is None


def test_event_titel_and_text_never_reach_the_database(
    client: TestClient, storage: Storage, db_path: str, token: str
) -> None:
    """Privacy test (section 6, decided afterward in section 22.1): unique
    marker strings placed in `titel`/`text` -- the kind of content thermoctl
    actually sends there (a fake tenant name, a room temperature) -- must
    appear nowhere in the stored event, checked two independent ways: via
    `Storage.list_events` and via the raw bytes of the SQLite file itself, so
    a bug in the ORM mapping could not hide a leak."""

    tenant_name_marker = "Reported-by-Erika-Musterfrau-Unique98765"
    room_temperature_marker = "room-temperature-21.3-C-Unique98765"
    payload = {
        "schluessel": "tenant-report:bathroom:heating_cold",
        "schwere": "stoerung",
        "titel": tenant_name_marker,
        "text": room_temperature_marker,
    }

    response = client.post(
        f"/v1/events/{APARTMENT}", json=payload, headers=_bearer(token)
    )
    assert response.status_code == 204

    # 1. Through the storage API and its underlying engine via raw SQL.
    rows = list_events(storage, APARTMENT)
    assert len(rows) == 1
    for row in rows:
        for value in vars(row).values():
            assert tenant_name_marker not in str(value)
            assert room_temperature_marker not in str(value)

    with storage.engine.connect() as connection:
        raw_rows = connection.exec_driver_sql("SELECT * FROM events").fetchall()
    assert len(raw_rows) == 1
    for raw_row in raw_rows:
        for value in raw_row:
            assert tenant_name_marker not in str(value)
            assert room_temperature_marker not in str(value)

    # 2. Through the raw bytes of the database file, independent of any ORM
    # or SQL layer -- a leaked marker anywhere in the file (a stray column,
    # a WAL/journal artifact) would still show up here.
    # On a MariaDB/PostgreSQL run: every value of every table instead.
    if server_database.active():
        raw_bytes = server_database.stored_bytes(f"sqlite:///{db_path}")
    else:
        sqlite_connection = sqlite3.connect(db_path)
        try:
            sqlite_connection.commit()  # flush any pending SQLite journal/WAL content
        finally:
            sqlite_connection.close()
        raw_bytes = b""
        for suffix in ("", "-wal", "-journal"):
            try:
                raw_bytes += open(f"{db_path}{suffix}", "rb").read()
            except FileNotFoundError:
                pass
    assert tenant_name_marker.encode() not in raw_bytes
    assert room_temperature_marker.encode() not in raw_bytes


def test_event_is_stored_under_the_address_apartment_only(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """Events are stored under the apartment from the address and are not
    visible for another apartment."""

    response = client.post(
        f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE, headers=_bearer(token)
    )
    assert response.status_code == 204

    assert len(list_events(storage, APARTMENT)) == 1
    assert list_events(storage, OTHER_APARTMENT) == []


def test_event_rejected_request_stores_nothing(
    client: TestClient, storage: Storage
) -> None:
    """A 401/403 must not have any side effect on storage."""

    response = client.post(f"/v1/events/{APARTMENT}", json=EVENT_EXAMPLE)

    assert response.status_code == 401
    assert list_events(storage, APARTMENT) == []


# -----------------------------------------------------------------------------
# GET /v1/commands
# -----------------------------------------------------------------------------


def test_commands_stream_without_a_token_is_401(client: TestClient) -> None:
    response = client.get("/v1/commands")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_commands_stream_with_a_wrong_scheme_is_401(client: TestClient) -> None:
    response = client.get("/v1/commands", headers={"Authorization": "abc123"})

    assert response.status_code == 401


def test_commands_stream_with_a_wrong_token_is_403(client: TestClient, token: str) -> None:
    wrong_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.get("/v1/commands", headers=_bearer(wrong_token))

    assert response.status_code == 403


def test_commands_stream_with_an_unknown_apartment_token_is_403(client: TestClient) -> None:
    unknown_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.get("/v1/commands", headers=_bearer(unknown_token))

    assert response.status_code == 403


def test_commands_stream_wait_0_with_no_pending_commands_is_an_empty_list(
    client: TestClient, token: str
) -> None:
    """P5.1, section 3's own fallback: `wait=0` with nothing pending closes
    immediately with an empty JSON list, not a hanging connection."""

    response = client.get("/v1/commands?wait=0", headers=_bearer(token))

    assert response.status_code == 200
    assert response.json() == []


def test_commands_stream_wait_0_returns_a_pending_command(
    client: TestClient, storage: Storage, token: str
) -> None:
    """The section-3 fallback (`?wait=0`): a command created for the
    apartment shows up in the one-shot response, JSON-shaped exactly like
    `protocol.commands.Command`."""

    command = storage.create_command(
        APARTMENT,
        CommandType.REPORT_NOW,
        lines=None,
        ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.get("/v1/commands?wait=0", headers=_bearer(token))

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["id"] == command.id
    assert body[0]["command"] == "report_now"
    assert body[0]["protocol_version"] == PROTOCOL_VERSION


def test_commands_stream_wait_0_never_shows_another_apartments_command(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """A command created for `OTHER_APARTMENT` must never appear in
    `APARTMENT`'s own stream, `wait=0` or otherwise -- the SSE stream must
    not leak other apartments' data (this package's own constraint)."""

    storage.create_command(
        OTHER_APARTMENT,
        CommandType.REPORT_NOW,
        lines=None,
        ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.get("/v1/commands?wait=0", headers=_bearer(token))

    assert response.status_code == 200
    assert response.json() == []


def test_commands_stream_wait_0_never_returns_an_expired_command(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Section 7: "if an apartment comes back after three days, an old
    command is not executed any more" -- an expired command must never be
    delivered at all, checked here with an injected clock (the command was
    "created" 20 minutes ago, past the 15-minute default expiry)."""

    storage.create_command(
        APARTMENT,
        CommandType.REPORT_NOW,
        lines=None,
        ui_username="landlord",
        now=datetime.now(UTC) - timedelta(minutes=20),
    )

    response = client.get("/v1/commands?wait=0", headers=_bearer(token))

    assert response.status_code == 200
    assert response.json() == []


def test_commands_stream_wait_0_honours_last_event_id(
    client: TestClient, storage: Storage, token: str
) -> None:
    """`Last-Event-ID` resumption applies to the `wait=0` fallback too, not
    only to an open SSE connection -- a polling client that already saw
    the first command must not see it again.

    **P5.1c:** the header is now `<epoch>.<sequence>`, not a bare sequence
    -- `storage.get_epoch()` is this test database's own current epoch,
    exactly what `fleet.app.commands_stream` itself reads and compares
    against."""

    first = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    second = storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    # Fetch once to learn the first command's own sequence number (its
    # response-visible `id` is the wire uuid, not the sequence -- the
    # sequence only ever appears as the SSE `id:` field, so we read it back
    # from storage directly, exactly as the agent would from `Last-Event-ID`
    # after its first delivery).
    pending = storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    assert [item.command.id for item in pending] == [first.id, second.id]
    first_sequence = pending[0].sequence
    epoch = storage.get_epoch()

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": f"{epoch}.{first_sequence}"},
    )

    assert response.status_code == 200
    body = response.json()
    assert [entry["id"] for entry in body] == [second.id]


def test_commands_stream_wait_0_out_of_range_last_event_id_does_not_hide_own_command(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """Cross-review reproduction, at the HTTP level: `Last-Event-ID` is a
    global sequence shared by every apartment's commands, so a value that
    is syntactically valid but was never actually sent to *this*
    apartment (here: `OTHER_APARTMENT`'s ten commands push the global
    counter well past anything `APARTMENT` has ever seen) must not hide
    `APARTMENT`'s own, genuinely pending command."""

    for _ in range(10):
        storage.create_command(
            OTHER_APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
            now=datetime.now(UTC),
        )
    own_command = storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    epoch = storage.get_epoch()

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": f"{epoch}.16"},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [own_command.id]


def test_commands_stream_wait_0_between_range_last_event_id_does_not_hide_own_command(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """Round-2 cross-review reproduction, at the HTTP level: a
    `Last-Event-ID` strictly *between* two of `APARTMENT`'s own sequences,
    but belonging to `OTHER_APARTMENT`, must not hide `APARTMENT`'s own
    still-pending, earlier command -- the gap the round-1 `MAX()`-only
    clamp missed."""

    first = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    for _ in range(9):
        storage.create_command(
            OTHER_APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
            now=datetime.now(UTC),
        )
    eleventh = storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    all_pending = storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    assert [item.command.id for item in all_pending] == [first.id, eleventh.id]
    other_apartments_between_sequence = all_pending[0].sequence + 1
    epoch = storage.get_epoch()

    response = client.get(
        "/v1/commands?wait=0",
        headers={
            **_bearer(token),
            "Last-Event-ID": f"{epoch}.{other_apartments_between_sequence}",
        },
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [first.id, eleventh.id]


def test_commands_stream_wait_0_with_a_malformed_last_event_id_is_treated_as_0(
    client: TestClient, storage: Storage, token: str
) -> None:
    """A non-numeric `Last-Event-ID` (a forged or corrupted header --
    CLAUDE.md security principle 5 applied to a client-supplied value)
    falls back to `0` ("everything still pending"), never a 500."""

    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": "not-a-number"},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [command.id]


# -----------------------------------------------------------------------------
# P5.1c -- SSE resume survives a fleet database restore (epoch id)
# -----------------------------------------------------------------------------


def test_epoch_is_created_once_and_stable_across_repeated_reads(storage: Storage) -> None:
    """`Storage.get_epoch` returns the same value on every call -- the
    epoch inserted once by `0012_fleet_epoch.py`'s own data migration, not
    regenerated per read."""

    first = storage.get_epoch()
    second = storage.get_epoch()

    assert first == second
    assert len(first) == 32
    assert all(char in "0123456789abcdef" for char in first)


def test_commands_stream_wait_0_old_style_plain_integer_last_event_id_is_treated_as_0(
    client: TestClient, storage: Storage, token: str
) -> None:
    """A bare integer `Last-Event-ID` (the pre-P5.1c shape, e.g. from an
    agent that has not yet reconnected since this package's fleet-side
    upgrade) no longer matches `<epoch>.<sequence>` at all -- treated
    exactly like a malformed header, falling back to `0`, never trusted as
    a sequence number without an epoch to check it against."""

    first = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    second = storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    pending = storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    first_sequence = pending[0].sequence

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": str(first_sequence)},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [first.id, second.id]


@pytest.mark.parametrize(
    "raw_header",
    [
        "not-a-number",
        "",
        ".",
        "1",
        "deadbeef.1",  # too short an epoch
        "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef.1",  # too long an epoch
        "DEADBEEFDEADBEEFDEADBEEFDEADBEEF.1",  # uppercase, never generated
        "deadbeefdeadbeefdeadbeefdeadbeef.-1",  # negative sequence
        "deadbeefdeadbeefdeadbeefdeadbeef.1\r\nX-Injected: yes",  # header injection attempt
        "deadbeefdeadbeefdeadbeefdeadbeef.",  # missing sequence
        "deadbeefdeadbeefdeadbeefdeadbeef.1\n",  # trailing newline
    ],
)
def test_commands_stream_wait_0_garbage_last_event_id_is_treated_as_0(
    client: TestClient, storage: Storage, token: str, raw_header: str
) -> None:
    """Garbage, an out-of-shape epoch, or a header-injection attempt in
    `Last-Event-ID` -- all fall back to `0`, never a 500 and never treated
    as a valid resume point (CLAUDE.md security principle 5)."""

    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": raw_header},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [command.id]


def test_commands_stream_wait_0_a_different_epoch_is_treated_as_0(
    client: TestClient, storage: Storage, token: str
) -> None:
    """A `Last-Event-ID` naming a real sequence but the *wrong* epoch (a
    bookmark persisted before a database restore/reset that produced a new
    epoch) must not be honoured -- exactly the case `0012_fleet_epoch.py`
    exists for."""

    own_command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    pending = storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    sequence = pending[0].sequence
    wrong_epoch = "0" * 32
    assert wrong_epoch != storage.get_epoch()

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": f"{wrong_epoch}.{sequence}"},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [own_command.id]


def test_commands_stream_wait_0_current_epoch_with_a_trailing_newline_is_treated_as_0(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Cross-review: `_EVENT_ID_PATTERN` used to be matched with `.match()`
    against a `$`-anchored pattern -- `re`'s `$` matches "end of string, or
    just before a trailing newline", so `"<current epoch>.<own sequence>\\n"`
    would have incorrectly matched and been honoured despite not being the
    exact header value. Uses the real, current epoch (not a wrong one) so
    only the trailing `\\n` is under test -- `.fullmatch()` must reject it."""

    own_command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    pending = storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    sequence = pending[0].sequence
    epoch = storage.get_epoch()

    response = client.get(
        "/v1/commands?wait=0",
        headers={**_bearer(token), "Last-Event-ID": f"{epoch}.{sequence}\n"},
    )

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [own_command.id]


def test_commands_stream_sse_survives_a_simulated_restore_new_command_not_skipped(
    tmp_path: object, token: str
) -> None:
    """**The core P5.1c reproduction.** An agent persists a bookmark from
    one fleet database ("before the restore"); the fleet database is then
    reset ("simulated restore" -- a brand-new, freshly migrated database at
    a different path, which gets its own fresh epoch and starts its own
    `commands.id` autoincrement counter back at 1, exactly like a restored
    or reset database would). A brand-new command for the same apartment
    then reuses sequence 1 -- the exact scenario that hung for hours in the
    P5.E end-to-end run (2026-09-28): the pre-P5.1c bare-integer
    `Last-Event-ID` would have matched this reused sequence and hidden the
    new command. With the epoch check in place, the mismatched epoch part
    makes the persisted bookmark invalid, `after_sequence` falls back to
    `0`, and the new command is delivered."""

    old_url = f"sqlite:///{tmp_path}/fleet-before-restore.db"
    upgrade(old_url)
    old_storage = create_storage(old_url)
    set_apartment_token(old_storage, APARTMENT, token)
    old_storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    old_pending = old_storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    persisted_last_event_id = f"{old_storage.get_epoch()}.{old_pending[0].sequence}"

    # "Restore": a brand-new database, own fresh epoch, own sequence
    # counter starting back at 1.
    new_url = f"sqlite:///{tmp_path}/fleet-after-restore.db"
    upgrade(new_url)
    new_storage = create_storage(new_url)
    set_apartment_token(new_storage, APARTMENT, token)
    new_command = new_storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    new_pending = new_storage.pending_commands(APARTMENT, 0, datetime.now(UTC))
    assert new_pending[0].sequence == 1  # the reused sequence number

    app.dependency_overrides[get_storage] = lambda: new_storage
    try:
        with TestClient(app, raise_server_exceptions=True) as restored_client:
            response = restored_client.get(
                "/v1/commands?wait=0",
                headers={**_bearer(token), "Last-Event-ID": persisted_last_event_id},
            )
    finally:
        app.dependency_overrides.pop(get_storage, None)

    assert response.status_code == 200
    assert [entry["id"] for entry in response.json()] == [new_command.id]


def test_commands_stream_sse_delivers_pending_command_with_correct_id_and_data(
    storage: Storage, token: str
) -> None:
    """Direct test of `fleet.app._stream_command_events` (the open-connection
    SSE generator `commands_stream` builds `EventSourceResponse` from) --
    see the module import comment above for why this is driven directly
    rather than through `TestClient`'s own streaming transport, which does
    not read an `EventSourceResponse` incrementally.

    Asserts the SSE event's `id:` is `<epoch>.<sequence>` (P5.1c -- what
    `Last-Event-ID` resumes from) and `data:` round-trips to the exact
    `Command` that was created.
    """

    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    epoch = storage.get_epoch()

    calls = {"n": 0}

    async def is_disconnected() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # stop after a couple of empty/one-event polls

    async def run() -> list[dict[str, object]]:
        events = []
        async for event in fleet_app._stream_command_events(
            storage, APARTMENT, 0, 0.001, 5000, is_disconnected, epoch
        ):
            events.append(event)
        return events

    events = asyncio.run(run())

    assert len(events) == 1
    assert events[0]["event"] == "message"
    assert events[0]["id"] == f"{epoch}.1"
    raw_data = events[0]["data"]
    assert isinstance(raw_data, str)
    delivered = protocol_commands.Command.model_validate_json(raw_data)
    assert delivered == command


def test_commands_stream_sse_last_event_id_resume_skips_older_ones(
    storage: Storage, token: str
) -> None:
    """A resuming client (`after_sequence` = the first command's own
    sequence) never sees that first command again -- only the one created
    after it."""

    storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    second = storage.create_command(
        APARTMENT, CommandType.BACKUP_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    epoch = storage.get_epoch()
    calls = {"n": 0}

    async def is_disconnected() -> bool:
        calls["n"] += 1
        return calls["n"] > 2

    async def run() -> list[dict[str, object]]:
        events = []
        async for event in fleet_app._stream_command_events(
            storage, APARTMENT, 1, 0.001, 5000, is_disconnected, epoch
        ):
            events.append(event)
        return events

    events = asyncio.run(run())

    assert len(events) == 1
    raw_data = events[0]["data"]
    assert isinstance(raw_data, str)
    delivered = protocol_commands.Command.model_validate_json(raw_data)
    assert delivered.id == second.id


def test_commands_stream_sse_never_delivers_another_apartments_command(
    storage: Storage, other_token: str
) -> None:
    storage.create_command(
        OTHER_APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    epoch = storage.get_epoch()

    async def is_disconnected() -> bool:
        return True

    async def run() -> list[dict[str, object]]:
        events = []
        async for event in fleet_app._stream_command_events(
            storage, APARTMENT, 0, 0.001, 5000, is_disconnected, epoch
        ):
            events.append(event)
        return events

    assert asyncio.run(run()) == []


# -----------------------------------------------------------------------------
# POST /v1/commands/{id}/result
# -----------------------------------------------------------------------------

COMMAND_RESULT_EXAMPLE = {"id": "abc123", "successful": True, "duration_s": 1.2}


def test_command_result_without_a_token_is_401(client: TestClient) -> None:
    response = client.post("/v1/commands/abc123/result", json=COMMAND_RESULT_EXAMPLE)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_command_result_with_a_wrong_scheme_is_401(client: TestClient) -> None:
    response = client.post(
        "/v1/commands/abc123/result",
        json=COMMAND_RESULT_EXAMPLE,
        headers={"Authorization": "Digest abc"},
    )

    assert response.status_code == 401


def test_command_result_with_a_wrong_token_is_403(client: TestClient, token: str) -> None:
    wrong_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        "/v1/commands/abc123/result",
        json=COMMAND_RESULT_EXAMPLE,
        headers=_bearer(wrong_token),
    )

    assert response.status_code == 403


def test_command_result_with_an_unknown_apartment_token_is_403(client: TestClient) -> None:
    unknown_token = f"agent_{APARTMENT}_{secrets.token_urlsafe(32)}"

    response = client.post(
        "/v1/commands/abc123/result",
        json=COMMAND_RESULT_EXAMPLE,
        headers=_bearer(unknown_token),
    )

    assert response.status_code == 403


def test_command_result_missing_token_and_malformed_body_is_401_not_422(
    client: TestClient,
) -> None:
    response = client.post("/v1/commands/abc123/result", json={"id": "abc123"})

    assert response.status_code == 401


def test_command_result_unknown_command_id_is_404(
    client: TestClient, token: str
) -> None:
    """P5.1: an unknown command id (never created) is a 404 -- the same
    response an id belonging to a different apartment gets, see the next
    test."""

    response = client.post(
        "/v1/commands/does-not-exist/result",
        json={"id": "does-not-exist", "successful": True, "duration_s": 1.0},
        headers=_bearer(token),
    )

    assert response.status_code == 404


def test_command_result_another_apartments_command_id_is_404(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """Section 7 result reporting, this package's own constraint: a command
    id that exists, but belongs to a different apartment, must be
    indistinguishable from an unknown one -- 404, not some other status
    that would let a caller learn "that id exists, just not for you"."""

    command = storage.create_command(
        OTHER_APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/result",
        json={"id": command.id, "successful": True, "duration_s": 1.0},
        headers=_bearer(token),
    )

    assert response.status_code == 404


def test_command_result_path_and_body_id_mismatch_is_400(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/result",
        json={"id": "a-different-id", "successful": True, "duration_s": 1.0},
        headers=_bearer(token),
    )

    assert response.status_code == 400


def test_command_result_stored_fields(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/result",
        json={
            "id": command.id,
            "successful": False,
            "duration_s": 2.5,
            "error_text": "disk full",
        },
        headers=_bearer(token),
    )

    assert response.status_code == 204

    with storage.session() as session:
        row = session.scalar(
            select(CommandRecord).where(CommandRecord.command_id == command.id)
        )
        assert row is not None
        assert row.successful is False
        assert row.duration_s == 2.5
        assert row.error_text == "disk full"
        assert row.result_received_at is not None


def test_command_result_double_report_with_identical_content_is_204(
    client: TestClient, storage: Storage, token: str
) -> None:
    """P5.1's decided idempotency: a second report with the exact same
    content (an agent retry after a lost response) is a no-op success, not
    an error."""

    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )
    payload = {"id": command.id, "successful": True, "duration_s": 1.0}

    first = client.post(f"/v1/commands/{command.id}/result", json=payload, headers=_bearer(token))
    second = client.post(f"/v1/commands/{command.id}/result", json=payload, headers=_bearer(token))

    assert first.status_code == 204
    assert second.status_code == 204


def test_command_result_double_report_with_conflicting_content_is_409(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.REPORT_NOW, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    first = client.post(
        f"/v1/commands/{command.id}/result",
        json={"id": command.id, "successful": True, "duration_s": 1.0},
        headers=_bearer(token),
    )
    second = client.post(
        f"/v1/commands/{command.id}/result",
        json={"id": command.id, "successful": False, "duration_s": 2.0, "error_text": "oops"},
        headers=_bearer(token),
    )

    assert first.status_code == 204
    assert second.status_code == 409


# -----------------------------------------------------------------------------
# Former inventory endpoints (section 20) -- **removed from `/v1` by P4.1**
# (project owner decision, 2026-09-26): inventory management is a
# server-rendered `/ui` form, behind the P3.0 login, not an agent-reachable
# `/v1` endpoint -- see `fleet/app.py`'s own comment where these six stubs
# used to sit, and `fleet/ui_inventory.py`/`fleet/ui_routes.py` for where
# this functionality now lives. What is tested here instead: the six old
# paths are genuinely gone from the agent API, not merely renamed.
# -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/inventory"),
        ("POST", "/v1/devices"),
        ("POST", "/v1/devices/sn-12345/prepare"),
        ("POST", "/v1/devices/sn-12345/confirm"),
        ("POST", f"/v1/apartments/{APARTMENT}/replace-device"),
        ("POST", "/v1/devices/sn-12345/state"),
    ],
)
def test_old_v1_inventory_routes_no_longer_exist(
    client: TestClient, method: str, path: str
) -> None:
    """P4.1: the six `/v1` inventory stubs are gone -- FastAPI returns 404
    for a path with no matching route at all (not 405, since no other
    method is registered on any of these paths either)."""

    response = client.request(method, path, json={})

    assert response.status_code == 404


# -----------------------------------------------------------------------------
# NULL `apartments.token_hash` (P4.1, `0006_inventory.py`): "an apartment
# exists before any device is confirmed" -- `fleet/auth.py` must behave
# identically for such an apartment as for one that never existed at all
# (403, never a match), on every endpoint that checks a token. Neither
# dependency in `fleet/auth.py` needed a code change for this (see that
# migration's own docstring) -- these tests confirm that claim directly,
# not just assume it.
# -----------------------------------------------------------------------------


def _create_apartment_without_a_token(storage: Storage, apartment_id: str) -> None:
    property_ = storage.create_property("House 7", "Sample Street 7")
    storage.create_apartment(
        apartment_id,
        property_id=property_.id,
        label=apartment_id,
        floor=None,
        orientation=None,
        state="occupied",
        heating_circuits=1,
        pilot_mode=False,
    )


def test_null_token_hash_apartment_gets_403_on_heartbeat(
    client: TestClient, storage: Storage
) -> None:
    _create_apartment_without_a_token(storage, APARTMENT)
    heartbeat = dict(HEARTBEAT_EXAMPLE)

    response = client.post(
        "/v1/heartbeat", json=heartbeat, headers=_bearer("agent_house7-a03_anything")
    )

    assert response.status_code == 403


def test_null_token_hash_apartment_gets_403_on_heartbeats_batch(
    client: TestClient, storage: Storage
) -> None:
    _create_apartment_without_a_token(storage, APARTMENT)
    heartbeat = dict(HEARTBEAT_EXAMPLE)

    response = client.post(
        "/v1/heartbeats", json=[heartbeat], headers=_bearer("agent_house7-a03_anything")
    )

    assert response.status_code == 403


def test_null_token_hash_apartment_gets_403_on_event(
    client: TestClient, storage: Storage
) -> None:
    _create_apartment_without_a_token(storage, APARTMENT)

    response = client.post(
        f"/v1/events/{APARTMENT}",
        json={"schluessel": "zigbee2mqtt:bruecke", "schwere": "stoerung"},
        headers=_bearer("agent_house7-a03_anything"),
    )

    assert response.status_code == 403


def test_null_token_hash_apartment_gets_403_on_commands_stream(
    client: TestClient, storage: Storage
) -> None:
    _create_apartment_without_a_token(storage, APARTMENT)

    response = client.get("/v1/commands", headers=_bearer("agent_house7-a03_anything"))

    assert response.status_code == 403


def test_null_token_hash_apartment_gets_403_on_command_result(
    client: TestClient, storage: Storage
) -> None:
    _create_apartment_without_a_token(storage, APARTMENT)

    response = client.post(
        "/v1/commands/abc123/result",
        json=COMMAND_RESULT_EXAMPLE,
        headers=_bearer("agent_house7-a03_anything"),
    )

    assert response.status_code == 403


def test_get_apartment_token_hash_returns_none_for_a_null_hash(storage: Storage) -> None:
    """Direct storage-level check (not only through the HTTP layer above):
    `get_apartment_token_hash` returns `None` for an apartment that exists
    but has no token yet -- indistinguishable, on purpose, from an unknown
    apartment, which is exactly what `fleet/auth.py::require_apartment_token`
    relies on (`stored_hash is None or ...`)."""

    _create_apartment_without_a_token(storage, APARTMENT)

    assert storage.get_apartment_token_hash(APARTMENT) is None


def test_get_apartment_id_by_token_hash_never_matches_a_null_hash(storage: Storage) -> None:
    """Direct storage-level check for the other lookup direction
    (`fleet/auth.py::require_apartment_token_by_hash`): a `NULL` column
    value can never satisfy a `WHERE token_hash == <hash>` lookup, so no
    hash at all -- including the hash of an empty string, checked
    explicitly here -- ever resolves to an apartment with a `NULL` token."""

    _create_apartment_without_a_token(storage, APARTMENT)

    assert storage.get_apartment_id_by_token_hash(storage_module.hash_token("")) is None


# --- POST /v1/commands/{id}/logs (P5.3a, sections 6, 7, 21.5) ----------------


def _log_excerpt_payload(command_id: str, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "command_id": command_id,
        "lines": ["<temperatur>", "<name>"],
        "dropped_lines": 2,
        "source": "thermoctl",
        "captured_at": "2026-09-27T12:00:00Z",
    }
    payload.update(overrides)
    return payload


def test_log_excerpt_without_a_token_is_401(client: TestClient) -> None:
    response = client.post(
        "/v1/commands/abc123/logs", json=_log_excerpt_payload("abc123")
    )

    assert response.status_code == 401


def test_log_excerpt_with_a_wrong_token_is_403(client: TestClient) -> None:
    response = client.post(
        "/v1/commands/abc123/logs",
        json=_log_excerpt_payload("abc123"),
        headers=_bearer("agent_house7-a03_anything"),
    )

    assert response.status_code == 403


def test_log_excerpt_unknown_command_id_is_404(client: TestClient, token: str) -> None:
    response = client.post(
        "/v1/commands/does-not-exist/logs",
        json=_log_excerpt_payload("does-not-exist"),
        headers=_bearer(token),
    )

    assert response.status_code == 404


def test_log_excerpt_another_apartments_command_id_is_404(
    client: TestClient, storage: Storage, token: str, other_token: str
) -> None:
    """The same "unknown vs. not yours" indistinguishability as
    `receive_command_result`'s own 404 -- an agent must not learn from this
    endpoint's response that a `fetch_logs` command with this id exists at
    all for some other apartment."""

    command = storage.create_command(
        OTHER_APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/logs",
        json=_log_excerpt_payload(command.id),
        headers=_bearer(token),
    )

    assert response.status_code == 404


def test_log_excerpt_for_a_non_fetch_logs_command_is_404(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.AGENT_RESTART, lines=None, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/logs",
        json=_log_excerpt_payload(command.id),
        headers=_bearer(token),
    )

    assert response.status_code == 404


def test_log_excerpt_path_and_body_id_mismatch_is_400(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/logs",
        json=_log_excerpt_payload("a-different-id"),
        headers=_bearer(token),
    )

    assert response.status_code == 400


def test_log_excerpt_stored_fields(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )

    response = client.post(
        f"/v1/commands/{command.id}/logs",
        json=_log_excerpt_payload(command.id),
        headers=_bearer(token),
    )

    assert response.status_code == 204
    stored = storage.get_log_excerpt_for_command(command.id)
    assert stored is not None
    assert stored.lines == ["<temperatur>", "<name>"]
    assert stored.dropped_lines == 2
    assert stored.source == "thermoctl"

    with storage.session() as session:
        row = session.scalar(
            select(CommandLogExcerptRecord).where(
                CommandLogExcerptRecord.command_id == command.id
            )
        )
        assert row is not None
        assert row.apartment_id == APARTMENT


def test_log_excerpt_second_upload_for_the_same_command_is_409(
    client: TestClient, storage: Storage, token: str
) -> None:
    command = storage.create_command(
        APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )
    payload = _log_excerpt_payload(command.id)

    first = client.post(f"/v1/commands/{command.id}/logs", json=payload, headers=_bearer(token))
    second = client.post(f"/v1/commands/{command.id}/logs", json=payload, headers=_bearer(token))

    assert first.status_code == 204
    assert second.status_code == 409


def test_log_excerpt_oversized_upload_is_refused(
    client: TestClient, storage: Storage, token: str
) -> None:
    """Project owner: "the fleet does no filtering of its own -- but it
    must refuse obviously oversized input" -- an upload technically within
    `LogExcerpt`'s own per-field bounds (line count, per-line length) but
    still unreasonably large in aggregate."""

    command = storage.create_command(
        APARTMENT, CommandType.FETCH_LOGS, lines=100, ui_username="landlord",
        now=datetime.now(UTC),
    )
    huge_lines = ["x" * 3000 for _ in range(100)]  # 300_000 bytes total

    response = client.post(
        f"/v1/commands/{command.id}/logs",
        json=_log_excerpt_payload(command.id, lines=huge_lines, dropped_lines=0),
        headers=_bearer(token),
    )

    assert response.status_code == 413
    assert storage.get_log_excerpt_for_command(command.id) is None


def test_log_excerpt_model_rejects_more_than_max_lines() -> None:
    """`protocol.commands.LogExcerpt`'s own per-field bound -- structural,
    at the model level, independent of the fleet's own aggregate-size
    check above."""

    with pytest.raises(pydantic.ValidationError):
        LogExcerpt(
            command_id="abc",
            lines=["x"] * 501,
            dropped_lines=0,
            source="thermoctl",
            captured_at=datetime.now(UTC),
        )
