"""Card 6ADE9278, step 2: storage of external-instance backups, the Knopfdruck flag,
migration 0022 and the "last backup" cell of the list
(`fleet.ui_external.build_row`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import inspect

from fleet.storage import Storage, create_storage, downgrade, upgrade
from fleet.ui_external import build_row
from protocol.backups import BackupKind

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/external-backups.db"
    upgrade(url)
    return create_storage(url)


def _paired(storage: Storage, suffix: str = "1") -> int:
    instance = storage.create_external_instance(
        name=f"HA {suffix}",
        pairing_code_hash=suffix * 64,
        created_by=None,
        created_at=NOW,
        expires_at=NOW + timedelta(hours=24),
    )
    assert (
        storage.pair_external_instance(
            suffix * 64,
            "t" * 63 + suffix,
            thermoctl_version="2.4.1",
            platform="standalone",
            now=NOW,
        )
        is not None
    )
    return instance.id


def _backup(
    storage: Storage, instance_id: int, *, at: datetime = NOW, path: str = "p/a.bin"
) -> str:
    return storage.create_external_backup_record(
        instance_id, size_bytes=12, content_hash="c" * 64, storage_path=path, now=at
    ).backup_id


def test_create_list_get_and_path_are_scoped_to_the_instance(storage: Storage) -> None:
    first, second = _paired(storage, "1"), _paired(storage, "2")
    older = _backup(storage, first, at=NOW - timedelta(days=1), path="first/old.bin")
    newer = _backup(storage, first, path="first/new.bin")
    foreign = _backup(storage, second, path="second/x.bin")

    listed = storage.list_external_backups(first)
    assert [b.backup_id for b in listed] == [newer, older]  # newest first
    assert listed[0].kind == BackupKind.OPERATIONAL_DATA.value
    assert listed[0].size_bytes == 12 and listed[0].created_at.tzinfo is not None

    assert storage.get_external_backup(first, newer) is not None
    assert storage.get_external_backup(first, foreign) is None  # not another instance's
    assert storage.get_external_backup_storage_path(first, newer) == "first/new.bin"
    assert storage.get_external_backup_storage_path(first, foreign) is None
    assert storage.get_external_backup_storage_path(first, "nope") is None


def test_create_refuses_unknown_and_ended_instances(storage: Storage) -> None:
    with pytest.raises(ValueError):
        _backup(storage, 999)
    instance_id = _paired(storage)
    storage.end_external_instance(instance_id, ended_by="owner", now=NOW)
    with pytest.raises(ValueError):
        _backup(storage, instance_id)


def test_latest_backup_time_per_instance(storage: Storage) -> None:
    first, second = _paired(storage, "1"), _paired(storage, "2")
    _backup(storage, first, at=NOW - timedelta(days=3))
    _backup(storage, first, at=NOW - timedelta(days=1))
    assert storage.latest_external_backup_at_by_instance() == {first: NOW - timedelta(days=1)}
    assert second not in storage.latest_external_backup_at_by_instance()


def test_delete_returns_paths_and_ignores_unknown_ids(storage: Storage) -> None:
    instance_id = _paired(storage)
    keep = _backup(storage, instance_id, path="k.bin")
    drop = _backup(storage, instance_id, path="d.bin")
    assert storage.delete_external_backups([]) == []
    assert storage.delete_external_backups([drop, "missing"]) == ["d.bin"]
    assert [b.backup_id for b in storage.list_external_backups(instance_id)] == [keep]


def test_grouped_listing_is_per_instance(storage: Storage) -> None:
    first, second = _paired(storage, "1"), _paired(storage, "2")
    a, b = _backup(storage, first), _backup(storage, second)
    grouped = storage.list_all_external_backups_grouped()
    assert {key: [s.backup_id for s in value] for key, value in grouped.items()} == {
        first: [a],
        second: [b],
    }


def test_request_flag_is_set_by_the_landlord_and_cleared_by_the_upload(storage: Storage) -> None:
    instance_id = _paired(storage)
    assert storage.get_external_instance(instance_id).backup_requested_at is None  # type: ignore[union-attr]
    assert storage.request_external_backup(instance_id, NOW) is True
    requested = storage.get_external_instance(instance_id)
    assert requested is not None and requested.backup_requested_at == NOW.replace(tzinfo=None)
    _backup(storage, instance_id)
    cleared = storage.get_external_instance(instance_id)
    assert cleared is not None and cleared.backup_requested_at is None


def test_request_flag_needs_a_paired_active_instance(storage: Storage) -> None:
    waiting = storage.create_external_instance(
        name="W",
        pairing_code_hash="w" * 64,
        created_by=None,
        created_at=NOW,
        expires_at=NOW + timedelta(hours=1),
    )
    assert storage.request_external_backup(waiting.id, NOW) is False  # not paired
    assert storage.request_external_backup(999, NOW) is False
    instance_id = _paired(storage)
    storage.end_external_instance(instance_id, ended_by="landlord", now=NOW)
    assert storage.request_external_backup(instance_id, NOW) is False


def test_migration_0022_adds_table_and_column_and_downgrades(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path}/m.db"
    upgrade(url)
    engine = create_storage(url).engine
    columns = {c["name"] for c in inspect(engine).get_columns("external_backups")}
    assert {"backup_id", "instance_id", "created_at", "size_bytes", "content_hash"} <= columns
    # The bytes live on disk; no column holds content or key material.
    assert not [c for c in columns if "key" in c or "content" == c or "data" in c]
    assert "backup_requested_at" in {
        c["name"] for c in inspect(engine).get_columns("external_instances")
    }
    downgrade(url, "0021")
    after = inspect(create_storage(url).engine)
    assert "external_backups" not in set(after.get_table_names())
    assert "backup_requested_at" not in {c["name"] for c in after.get_columns("external_instances")}
    upgrade(url)


def test_build_row_shows_missing_fresh_overdue_and_requested(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance_id = _paired(storage)
    record = storage.get_external_instance(instance_id)
    assert record is not None

    none = build_row(record, NOW)
    assert none.backup == "Noch kein Backup" and none.backup_badge == "gray"
    fresh = build_row(record, NOW, latest_backup_at=NOW - timedelta(hours=5))
    assert fresh.backup.startswith("vor 5") and fresh.backup_badge == ""
    overdue = build_row(record, NOW, latest_backup_at=NOW - timedelta(hours=40))
    assert "Backup überfällig" in overdue.backup and overdue.backup_badge == "warn"

    monkeypatch.setenv("FLEET_EXTERNAL_BACKUP_STALE_AFTER_S", str(72 * 3600))
    assert build_row(record, NOW, latest_backup_at=NOW - timedelta(hours=40)).backup_badge == ""

    storage.request_external_backup(instance_id, NOW)
    requested = storage.get_external_instance(instance_id)
    assert requested is not None
    assert "Backup angefordert" in build_row(requested, NOW).backup

    storage.end_external_instance(instance_id, ended_by="landlord", now=NOW)
    ended = storage.get_external_instance(instance_id)
    assert ended is not None and build_row(ended, NOW).backup == "–"


@pytest.mark.parametrize(
    ("size", "text"),
    [(512, "512 B"), (1024, "1.0 KB"), (48_213, "47.1 KB"), (3 * 1024 * 1024, "3.0 MB")],
)
def test_size_text_uses_b_kb_and_mb(size: int, text: str) -> None:
    from fleet.ui_external import _size_text

    assert _size_text(size) == text
