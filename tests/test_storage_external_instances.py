"""Card 6ADE9278, step 1: storage of external instances, migration 0021 and the
UI row derivation (`fleet.ui_external.build_row`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import inspect

from fleet.storage import Storage, create_storage, downgrade, upgrade
from fleet.ui_external import build_row, generate_pairing_code
from protocol.external import PAIRING_CODE_ALPHABET, normalize_pairing_code

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
CODE_HASH = "c" * 64
TOKEN_HASH = "t" * 64


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/external.db"
    upgrade(url)
    return create_storage(url)


def _create(storage: Storage, name: str = "HA", *, code_hash: str = CODE_HASH) -> int:
    return storage.create_external_instance(
        name=name,
        pairing_code_hash=code_hash,
        created_by=None,
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
    ).id


def _pair(storage: Storage, *, code_hash: str = CODE_HASH, now: datetime = NOW):  # type: ignore[no-untyped-def]
    return storage.pair_external_instance(
        code_hash, TOKEN_HASH, thermoctl_version="2.4.1", platform="standalone", now=now
    )


def test_pairing_spends_the_code_exactly_once(storage: Storage) -> None:
    instance_id = _create(storage)
    paired = _pair(storage)
    assert paired is not None and paired.id == instance_id
    assert paired.pairing_code_hash is None and paired.token_hash == TOKEN_HASH
    assert paired.thermoctl_version == "2.4.1" and paired.platform == "standalone"
    assert _pair(storage) is None  # the hash is gone, a second call matches nothing


def test_pairing_fails_after_expiry_but_not_on_the_last_second(storage: Storage) -> None:
    _create(storage)
    assert _pair(storage, now=NOW + timedelta(hours=24, seconds=1)) is None
    assert _pair(storage, now=NOW + timedelta(hours=24)) is not None


def test_pairing_fails_for_an_ended_instance(storage: Storage) -> None:
    instance_id = _create(storage)
    assert storage.end_external_instance(instance_id, ended_by="landlord", now=NOW)
    assert _pair(storage) is None


def test_token_lookup_status_and_end(storage: Storage) -> None:
    instance_id = _create(storage)
    _pair(storage)
    found = storage.get_external_instance_by_token_hash(TOKEN_HASH)
    assert found is not None and found.id == instance_id
    assert storage.get_external_instance_by_token_hash("x" * 64) is None

    assert storage.record_external_status(
        instance_id,
        thermoctl_version="2.4.2",
        platform="home_assistant",
        health="degraded",
        room_count=3,
        now=NOW + timedelta(minutes=5),
    )
    row = storage.get_external_instance(instance_id)
    assert row is not None
    assert (row.thermoctl_version, row.platform, row.health, row.room_count) == (
        "2.4.2",
        "home_assistant",
        "degraded",
        3,
    )

    assert storage.end_external_instance(instance_id, ended_by="owner", now=NOW)
    assert not storage.end_external_instance(instance_id, ended_by="owner", now=NOW)
    assert storage.get_external_instance_by_token_hash(TOKEN_HASH) is None
    assert not storage.record_external_status(
        instance_id,
        thermoctl_version="x",
        platform="standalone",
        health="ok",
        room_count=1,
        now=NOW,
    )
    ended = storage.get_external_instance(instance_id)
    assert ended is not None and ended.ended_by == "owner" and ended.token_hash is None


def test_status_for_an_unpaired_or_unknown_instance_is_refused(storage: Storage) -> None:
    instance_id = _create(storage)
    for target in (instance_id, 999):
        assert not storage.record_external_status(
            target,
            thermoctl_version="1",
            platform="standalone",
            health="ok",
            room_count=0,
            now=NOW,
        )
    assert storage.get_external_instance(999) is None


def test_list_is_ordered_by_id(storage: Storage) -> None:
    first = _create(storage, "A", code_hash="1" * 64)
    second = _create(storage, "B", code_hash="2" * 64)
    assert [r.id for r in storage.list_external_instances()] == [first, second]


def test_migration_0021_creates_and_drops_the_table(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path}/m.db"
    upgrade(url)
    engine = create_storage(url).engine
    columns = {c["name"] for c in inspect(engine).get_columns("external_instances")}
    assert {"pairing_code_hash", "token_hash", "room_count", "ended_by"} <= columns
    # Nothing from specification section 6 has a column.
    assert not [c for c in columns if "temp" in c or "tenant" in c or "setpoint" in c]
    downgrade(url, "0020")
    assert "external_instances" not in set(inspect(create_storage(url).engine).get_table_names())
    upgrade(url)


def test_generated_codes_use_the_alphabet_and_do_not_repeat() -> None:
    codes = {generate_pairing_code() for _ in range(50)}
    assert len(codes) == 50
    for code in codes:
        assert len(code) == 12 and set(code) <= set(PAIRING_CODE_ALPHABET)
        assert normalize_pairing_code(code) == code


def test_build_row_covers_every_state(storage: Storage) -> None:
    waiting = storage.get_external_instance(_create(storage))
    assert waiting is not None
    assert build_row(waiting, NOW).status == "Wartet auf Kopplung"
    row = build_row(waiting, NOW + timedelta(days=2))
    assert row.status == "Code abgelaufen" and not row.version.strip("–")

    storage.end_external_instance(waiting.id, ended_by="landlord", now=NOW)
    ended = storage.get_external_instance(waiting.id)
    assert ended is not None
    ended_row = build_row(ended, NOW)
    assert ended_row.status == "Getrennt" and "Von Ihnen" in ended_row.detail
    assert not ended_row.can_end

    other = _create(storage, "B", code_hash="2" * 64)
    storage.pair_external_instance(
        "2" * 64, "u" * 64, thermoctl_version="1", platform="unknown", now=NOW
    )
    paired = storage.get_external_instance(other)
    assert paired is not None
    assert build_row(paired, NOW).status == "Gekoppelt"
    assert build_row(paired, NOW).platform == "–"  # an unknown platform is not invented
    storage.record_external_status(
        other, thermoctl_version="1", platform="standalone", health="weird", room_count=1, now=NOW
    )
    reported = storage.get_external_instance(other)
    assert reported is not None
    assert build_row(reported, NOW).status == "weird"
