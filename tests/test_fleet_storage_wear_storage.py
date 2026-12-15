"""Storing the eMMC wear telemetry (card 027AE586): every heartbeat with a
`storage` field updates one `storage_wear_days` row per gateway and day,
through the real `POST /v1/heartbeat(s)` endpoints on a migrated database.
Written before the implementation."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.app import app
from fleet.storage import Storage, create_storage, get_storage, upgrade
from fleet.storage_wear import WearDay
from protocol import Heartbeat
from protocol.version import PROTOCOL_VERSION
from tests.conftest import set_apartment_token

APARTMENT = "house7-a03"
OTHER_APARTMENT = "house7-a04"
DAY_ONE = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def _heartbeat(
    sent_at: datetime,
    storage: dict[str, Any] | None,
    *,
    apartment: str = APARTMENT,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "apartment": apartment,
        "sent_at": sent_at.isoformat(),
        "agent": "0.1.0",
        "protocol_version": PROTOCOL_VERSION,
        "thermoctl": {"version": "0.9.5", "reachable": True, "mode": "armed"},
        "control": {
            "last_decision": sent_at.isoformat(),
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
            "uptime_s": 1000,
            "memory_free_percent": 41,
            "disk_free_percent": 68,
            "clock_drift_s": 0.4,
        },
    }
    if storage is not None:
        body["storage"] = storage
    return body


def _emmc(counter: int | None, a: int = 1, b: int = 2, pre_eol: int = 1) -> dict[str, Any]:
    return {
        "medium": "emmc",
        "life_time_a": a,
        "life_time_b": b,
        "pre_eol": pre_eol,
        "written_bytes_since_boot": counter,
        "fs_errors": 0,
    }


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/wear.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, raise_server_exceptions=True)
    finally:
        app.dependency_overrides.pop(get_storage, None)


def _token(storage: Storage, apartment: str = APARTMENT) -> dict[str, str]:
    token = f"agent_{apartment}_{secrets.token_urlsafe(32)}"
    set_apartment_token(storage, apartment, token)
    return {"Authorization": f"Bearer {token}"}


def _post(client: TestClient, headers: dict[str, str], body: dict[str, Any]) -> None:
    response = client.post("/v1/heartbeat", json=body, headers=headers)
    assert response.status_code == 204, response.text


def test_live_heartbeats_build_one_row_per_day(client: TestClient, storage: Storage) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, _emmc(1_000)))
    _post(client, headers, _heartbeat(DAY_ONE + timedelta(minutes=2), _emmc(1_500)))
    _post(client, headers, _heartbeat(DAY_ONE + timedelta(hours=5), _emmc(4_000)))
    # Next day, after a reboot (counter starts at 0 again), level B rose.
    _post(client, headers, _heartbeat(DAY_ONE + timedelta(days=1), _emmc(700, b=3)))

    assert storage.list_storage_wear_days(APARTMENT) == [
        # The first counter is only a baseline: 500 + 2500 bytes written after it.
        WearDay(
            day=date(2026, 11, 30), life_time_a=1, life_time_b=2, pre_eol=1, written_bytes=3_000
        ),
        WearDay(day=date(2026, 12, 1), life_time_a=1, life_time_b=3, pre_eol=1, written_bytes=700),
    ]


def test_a_repeated_heartbeat_is_not_counted_twice(client: TestClient, storage: Storage) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, _emmc(1_000)))
    second = _heartbeat(DAY_ONE + timedelta(minutes=2), _emmc(1_500))
    _post(client, headers, second)
    _post(client, headers, second)
    assert storage.list_storage_wear_days(APARTMENT)[0].written_bytes == 500


def test_an_older_heartbeat_arriving_late_does_not_rewind(
    client: TestClient, storage: Storage
) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, _emmc(1_000)))
    _post(client, headers, _heartbeat(DAY_ONE + timedelta(hours=1), _emmc(3_000, b=4)))
    _post(client, headers, _heartbeat(DAY_ONE + timedelta(minutes=30), _emmc(2_000)))
    [day] = storage.list_storage_wear_days(APARTMENT)
    assert day.life_time_b == 4
    assert day.written_bytes == 2_000


def test_catch_up_batch_is_applied_in_order(client: TestClient, storage: Storage) -> None:
    headers = _token(storage)
    batch = [
        _heartbeat(DAY_ONE + timedelta(days=1), _emmc(3_000)),
        _heartbeat(DAY_ONE, _emmc(1_000)),
        # 22:00 UTC is 23:00 in Berlin: still 30 November (days are Berlin days).
        _heartbeat(DAY_ONE + timedelta(hours=12), _emmc(2_000)),
    ]
    response = client.post("/v1/heartbeats", json=batch, headers=headers)
    assert response.status_code == 204, response.text
    assert [(day.day, day.written_bytes) for day in storage.list_storage_wear_days(APARTMENT)] == [
        (date(2026, 11, 30), 1_000),
        (date(2026, 12, 1), 1_000),
    ]


def test_heartbeat_without_storage_from_an_older_agent_adds_no_row(
    client: TestClient, storage: Storage
) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, None))
    assert storage.list_storage_wear_days(APARTMENT) == []


def test_sd_card_counts_volume_without_levels(client: TestClient, storage: Storage) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, {"medium": "sd", "written_bytes_since_boot": 10}))
    _post(
        client,
        headers,
        _heartbeat(
            DAY_ONE + timedelta(minutes=2), {"medium": "sd", "written_bytes_since_boot": 50}
        ),
    )
    assert storage.list_storage_wear_days(APARTMENT) == [
        WearDay(day=date(2026, 11, 30), written_bytes=40)
    ]


def test_missing_counter_keeps_the_levels(client: TestClient, storage: Storage) -> None:
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, _emmc(None, a=5)))
    [day] = storage.list_storage_wear_days(APARTMENT)
    assert (day.life_time_a, day.written_bytes) == (5, 0)


def test_rows_are_per_gateway(client: TestClient, storage: Storage) -> None:
    _post(client, _token(storage), _heartbeat(DAY_ONE, _emmc(1)))
    other = _token(storage, OTHER_APARTMENT)
    _post(client, other, _heartbeat(DAY_ONE, _emmc(1, a=7), apartment=OTHER_APARTMENT))
    assert storage.list_storage_wear_days(APARTMENT)[0].life_time_a == 1
    assert storage.list_storage_wear_days(OTHER_APARTMENT)[0].life_time_a == 7


def test_a_failing_wear_update_never_fails_the_heartbeat(
    client: TestClient, storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    def broken(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("UPDATE storage_wear_days", {}, Exception("locked"))

    monkeypatch.setattr("fleet.storage._apply_storage_wear", broken)
    headers = _token(storage)
    _post(client, headers, _heartbeat(DAY_ONE, _emmc(1)))
    assert storage.get_latest_heartbeat(APARTMENT) is not None
    assert storage.list_storage_wear_days(APARTMENT) == []


def test_heartbeat_from_a_clock_far_ahead_does_not_freeze_the_history(storage: Storage) -> None:
    # Cross-review finding: one heartbeat dated half a year ahead set
    # `last_sent_at` into the future, and every correct heartbeat after it
    # was skipped as "older" until real time caught up.
    received = DAY_ONE
    wrong_clock = Heartbeat.model_validate(_heartbeat(DAY_ONE + timedelta(days=180), _emmc(9_000)))
    storage.save_heartbeat(APARTMENT, wrong_clock, received)
    for minutes, counter in ((2, 1_000), (4, 1_600)):
        heartbeat = Heartbeat.model_validate(
            _heartbeat(DAY_ONE + timedelta(minutes=minutes), _emmc(counter))
        )
        storage.save_heartbeat(APARTMENT, heartbeat, received + timedelta(minutes=minutes))

    days = storage.list_storage_wear_days(APARTMENT)
    assert [day.day for day in days] == [DAY_ONE.date()]
    assert days[0].written_bytes == 600


def test_small_clock_drift_ahead_is_still_counted(storage: Storage) -> None:
    for minutes, counter in ((0, 1_000), (2, 1_400)):
        heartbeat = Heartbeat.model_validate(
            _heartbeat(DAY_ONE + timedelta(minutes=minutes + 5), _emmc(counter))
        )
        storage.save_heartbeat(APARTMENT, heartbeat, DAY_ONE + timedelta(minutes=minutes))
    assert storage.list_storage_wear_days(APARTMENT)[0].written_bytes == 400


@pytest.mark.parametrize(
    ("before_midnight", "after_midnight", "day_before"),
    [
        # Winter: 23:50 and 00:10 Berlin time are 22:50 and 23:10 UTC.
        (
            datetime(2026, 12, 3, 22, 50, tzinfo=UTC),
            datetime(2026, 12, 3, 23, 10, tzinfo=UTC),
            date(2026, 12, 3),
        ),
        # Summer: the same local times are 21:50 and 22:10 UTC.
        (
            datetime(2026, 7, 1, 21, 50, tzinfo=UTC),
            datetime(2026, 7, 1, 22, 10, tzinfo=UTC),
            date(2026, 7, 1),
        ),
    ],
)
def test_the_day_turns_at_midnight_in_berlin(
    client: TestClient,
    storage: Storage,
    before_midnight: datetime,
    after_midnight: datetime,
    day_before: date,
) -> None:
    # Acceptance check round 5, B1: rows were keyed by the UTC date, so what
    # was written between 0 and 1 (summer 2) o'clock landed on yesterday.
    headers = _token(storage)
    _post(client, headers, _heartbeat(before_midnight - timedelta(minutes=10), _emmc(1_000)))
    _post(client, headers, _heartbeat(before_midnight, _emmc(1_400)))
    _post(client, headers, _heartbeat(after_midnight, _emmc(2_000)))

    days = storage.list_storage_wear_days(APARTMENT)
    assert [(day.day, day.written_bytes) for day in days] == [
        (day_before, 400),
        (day_before + timedelta(days=1), 600),
    ]
