"""One table test for the two per-IP throttles (login, device registration).

Both public method pairs must behave identically; they share one private
implementation (`Storage._reserve_throttle` / `_release_throttle`).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from fleet.storage import (
    DeviceRegistrationThrottleRecord,
    Storage,
    UiLoginThrottleRecord,
    create_storage,
    upgrade,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
Reserve = Callable[[Storage, str, datetime, int, float, float], bool]
Release = Callable[[Storage, str, datetime], None]


def _login_reserve(s: Storage, ip: str, now: datetime, n: int, w: float, d: float) -> bool:
    return s.reserve_ip_login_attempt(ip, now, n, w, d)


def _reg_reserve(s: Storage, ip: str, now: datetime, n: int, w: float, d: float) -> bool:
    return s.reserve_registration_throttle(ip, "token", now, n, w, d)


def _login_release(s: Storage, ip: str, now: datetime) -> None:
    s.release_ip_login_attempt(ip, now)


def _reg_release(s: Storage, ip: str, now: datetime) -> None:
    s.release_registration_throttle(ip, "token", now)


WAYS = [
    pytest.param(UiLoginThrottleRecord, _login_reserve, _login_release, id="login"),
    pytest.param(DeviceRegistrationThrottleRecord, _reg_reserve, _reg_release, id="registration"),
]


@pytest.fixture
def storage(tmp_path: object) -> Storage:
    url = f"sqlite:///{tmp_path}/fleet-throttle-both.db"
    upgrade(url)
    return create_storage(url)


def _failures(storage: Storage, model: type, ip: str) -> int:
    with storage.session() as session:
        return int(session.query(model).filter_by(ip=ip).one().failures)


@pytest.mark.parametrize(("model", "reserve", "release"), WAYS)
def test_threshold_block_lapse_and_release(
    storage: Storage, model: type, reserve: Reserve, release: Release
) -> None:
    ip = "203.0.113.7"
    assert [reserve(storage, ip, NOW, 3, 900, 900) for _ in range(5)] == [
        True, True, True, False, False,
    ]
    # still blocked later inside the duration, free again after it
    assert reserve(storage, ip, NOW + timedelta(seconds=899), 3, 900, 900) is False
    assert reserve(storage, ip, NOW + timedelta(seconds=901), 3, 900, 900) is True
    # other address has its own budget
    assert reserve(storage, "203.0.113.8", NOW, 3, 900, 900) is True
    # release gives one slot back, floored at zero
    before = _failures(storage, model, "203.0.113.8")
    release(storage, "203.0.113.8", NOW)
    release(storage, "203.0.113.8", NOW)
    assert _failures(storage, model, "203.0.113.8") == max(before - 2, 0) == 0
    release(storage, "198.51.100.1", NOW)  # unknown row: no error


@pytest.mark.parametrize(("model", "reserve", "release"), WAYS)
def test_threshold_zero_blocks_everything(
    storage: Storage, model: type, reserve: Reserve, release: Release
) -> None:
    assert reserve(storage, "203.0.113.9", NOW, 0, 900, 900) is False


def test_registration_purposes_are_separate_budgets(storage: Storage) -> None:
    ip = "203.0.113.10"
    for _ in range(3):
        storage.reserve_registration_throttle(ip, "token", NOW, 2, 900, 900)
    assert storage.reserve_registration_throttle(ip, "token", NOW, 2, 900, 900) is False
    assert storage.reserve_registration_throttle(ip, "rotation", NOW, 2, 900, 900) is True


def test_both_ways_share_one_private_implementation(storage: Storage) -> None:
    assert callable(storage._reserve_throttle)  # noqa: SLF001
    assert callable(storage._release_throttle)  # noqa: SLF001
