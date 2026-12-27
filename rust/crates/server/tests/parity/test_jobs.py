"""The background jobs of both servers at the same injected times, each on its
own copy of one database: changed rows, webhook messages and files."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fleet.alarms import check_absence_alarms, load_notifiers_from_env
from fleet.backup_retention import run_backup_retention, run_external_backup_retention
from fleet.backup_storage import BackupBlobStorage
from fleet.bundle_storage import DiagnosticBundleBlobStorage
from fleet.data_retention import run_data_retention
from fleet.rollout import advance_all_rollouts
from protocol import (
    BackupKind,
    CommandType,
    DesiredState,
    DesiredStateOutcomeReport,
    Event,
    Heartbeat,
    LogExcerpt,
)
from sqlalchemy import text
from tests.conftest import set_apartment_token

import harness

# Far enough from the real time that the harness keeps these values as they are.
BASE = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
JOBS = (
    "alarms", "backup-retention", "data-retention", "log-retention",
    "restore-purge", "bundle-retention", "rollouts",
)


@pytest.fixture
def sink() -> Iterator[tuple[str, dict[str, list[Any]]]]:
    received: dict[str, list[Any]] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.setdefault(self.path, []).append(json.loads(body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", received
    finally:
        server.shutdown()


def heartbeat(apartment: str, at: datetime, **changes: Any) -> Heartbeat:
    stamp = at.isoformat()
    data: dict[str, Any] = {
        "apartment": apartment, "sent_at": stamp, "agent": "1.9.0", "protocol_version": 1,
        "thermoctl": {"version": "2.0.0", "reachable": True, "mode": "active"},
        "control": {
            "last_decision": stamp, "zones": 2,
            "zones_with_heat_demand": 0, "zones_without_reading": 0,
        },
        "devices": {
            "zigbee_bridge": "online", "weakest_battery_percent": 90,
            "worst_signal_quality": 100, "silent_devices": 0,
        },
        "system": {"uptime_s": 90000, "disk_free_percent": 60, "clock_drift_s": 0.0},
        "open_faults": [],
    }
    data.update(changes)
    return Heartbeat.model_validate(data)


def beat(storage: Any, apartment: str, at: datetime, **changes: Any) -> None:
    storage.save_heartbeat(apartment, heartbeat(apartment, at, **changes), at)


def seed(url: str, blob_roots: list[Path]) -> None:
    storage = harness.fleet_storage.create_storage(url)
    apartments = (
        "absent", "bad", "unreachable", "good", "retired", "recovered", "silent",
        "r1", "r2", "r3",
    )
    for apartment in apartments:
        set_apartment_token(storage, apartment, f"token-{apartment}")
    with storage.engine.begin() as connection:
        connection.execute(
            text("UPDATE assignments SET started_at = :at"),
            {"at": (BASE - timedelta(days=200)).replace(tzinfo=None)},
        )

    beat(storage, "absent", BASE - timedelta(hours=1))
    for days in (4, 3, 2, 1):
        beat(storage, "bad", BASE - timedelta(days=days, minutes=1), devices={
            "zigbee_bridge": "online", "worst_signal_quality": 10, "silent_devices": 0,
        })
    beat(
        storage, "bad", BASE - timedelta(minutes=1), agent="1.0.0",
        control={
            "last_decision": (BASE - timedelta(hours=1)).isoformat(), "zones": 2,
            "zones_with_heat_demand": 0, "zones_without_reading": 0,
        },
        devices={
            "zigbee_bridge": "online", "weakest_battery_percent": 5,
            "worst_signal_quality": 10, "silent_devices": 1,
        },
        system={"uptime_s": 90000, "disk_free_percent": 3, "clock_drift_s": -90.0},
        open_faults=[{
            "kind": "sensor_fault", "since": (BASE - timedelta(hours=3)).isoformat(),
            "zone": "bad",
        }],
    )
    beat(storage, "unreachable", BASE - timedelta(minutes=2),
         thermoctl={"version": None, "reachable": False, "mode": None}, control=None,
         devices=None)
    beat(storage, "good", BASE - timedelta(minutes=1))
    beat(storage, "retired", BASE - timedelta(minutes=1))
    storage.raise_alarm("retired", "not_reporting", "high", BASE - timedelta(days=1))
    storage.raise_alarm("recovered", "not_reporting", "high", BASE - timedelta(hours=2))
    beat(storage, "recovered", BASE - timedelta(seconds=30))
    with storage.engine.begin() as connection:
        connection.execute(text("UPDATE apartments SET state = 'retired' WHERE id = 'retired'"))

    # Rows old enough to be deleted, and some just inside the period.
    for age in (400, 100, 91, 89):
        beat(storage, "silent", BASE - timedelta(days=age))
        storage.save_event(
            "silent", Event(schluessel="bridge:x", schwere="stoerung", titel="t", text="x"),
            BASE - timedelta(days=age),
        )
    for age in (400, 200):
        raised = storage.raise_alarm("good", "battery_low", "low", BASE - timedelta(days=age))
        storage.clear_alarm(raised.id, BASE - timedelta(days=age - 1))
        storage.mark_alarm_clear_notified(raised.id)

    for age, apartment in ((20, "good"), (13, "good")):
        command = storage.create_command(
            apartment, CommandType.FETCH_LOGS, lines=10, ui_username="ui",
            now=BASE - timedelta(days=age), reason="test",
        )
        storage.store_log_excerpt(
            apartment,
            LogExcerpt(command_id=command.id, lines=["x"], dropped_lines=0, source="agent",
                       captured_at=BASE),
            BASE - timedelta(days=age),
        )
        command = storage.create_command(
            apartment, CommandType.DIAGNOSTIC_BUNDLE, lines=None, ui_username="ui",
            now=BASE - timedelta(days=age), reason="test",
        )
        path = f"good/bundle-{age}.age"
        for root in blob_roots:
            (root / "bundles" / "good").mkdir(parents=True, exist_ok=True)
            (root / "bundles" / path).write_bytes(b"x")
        storage.store_diagnostic_bundle(
            apartment, command.id, size_bytes=1, content_hash="0" * 64, storage_path=path,
            now=BASE - timedelta(days=age),
        )

    for age in range(0, 90, 1):
        kind = BackupKind.DEVICE_CONFIG
        path = f"good/{kind}/{age}.bin"
        for root in blob_roots:
            target = root / "backups" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(str(age).encode())
        storage.create_backup_record(
            "good", kind, size_bytes=1,
            content_hash=hashlib.sha256(str(age).encode()).hexdigest(), storage_path=path,
            now=BASE - timedelta(days=age, hours=age % 3),
        )
    # The same days as the device configuration: the two kinds are kept apart.
    for age in range(0, 30):
        path = f"good/{BackupKind.OPERATIONAL_DATA}/{age}.bin"
        for root in blob_roots:
            target = root / "backups" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(str(age).encode())
        storage.create_backup_record(
            "good", BackupKind.OPERATIONAL_DATA, size_bytes=1, content_hash="2" * 64,
            storage_path=path, now=BASE - timedelta(days=age, hours=2),
        )
    # Older than the fault retention and still open: it stays.
    storage.raise_alarm("silent", "not_reporting", "high", BASE - timedelta(days=400))
    operational = storage.create_backup_record(
        "r1", BackupKind.OPERATIONAL_DATA, size_bytes=1, content_hash="1" * 64,
        storage_path="r1/operational_data/1.bin", now=BASE - timedelta(days=2),
    )
    storage.create_pending_restore(
        "r1", operational.backup_id, b"block", ui_username="ui",
        now=BASE - timedelta(days=2), ttl_s=60,
    )

    service = {"image": "x/y", "version": "1.0.0", "digest": "sha256:" + "a" * 64}
    for apartment in ("r1", "r2", "r3"):
        storage.create_desired_state_revision(
            apartment,
            DesiredState.model_validate({
                "revision": 0,
                "services": {
                    n: service for n in ("thermoctl", "agent", "zigbee2mqtt", "mosquitto")
                },
                "window": {"from_": "02:00", "until": "04:00", "not_below_outdoor_temp_c": -5},
            }),
            ui_username="ui", reason="test", now=BASE - timedelta(days=1),
        )
    storage.create_rollout(
        service="thermoctl", version="2.0.0", digest="sha256:" + "b" * 64,
        apartment_ids=["r1", "r2", "r3"], stagger_hours=2, timeout_hours=5,
        ui_username="ui", reason="update", now=BASE - timedelta(minutes=1),
        test_apartment_id="r1",
    )
    storage.engine.dispose()


def report(url: str, apartment: str, successful: bool, reason: str, at: datetime) -> None:
    storage = harness.fleet_storage.create_storage(url)
    revision = storage.get_desired_state(apartment).revision
    storage.record_desired_state_outcome(
        apartment,
        DesiredStateOutcomeReport(revision=revision, successful=successful, reason=reason,
                                  service="thermoctl"),
        now=at,
    )
    beat(storage, apartment, at + timedelta(minutes=1))
    storage.engine.dispose()


def run_python(url: str, env: dict[str, str], files: Path, now: datetime) -> None:
    storage = harness.fleet_storage.create_storage(url)
    blobs = BackupBlobStorage(files / "backups")
    check_absence_alarms(storage, now, load_notifiers_from_env(env))
    run_backup_retention(storage, blobs, now)
    run_external_backup_retention(storage, blobs, now)
    run_data_retention(
        storage, now, heartbeat_retention_days=90, fault_retention_days=365
    )
    storage.delete_expired_log_excerpts(now, timedelta(days=14))
    storage.purge_expired_pending_restores(now)
    bundles = DiagnosticBundleBlobStorage(files / "bundles")
    for path in storage.delete_expired_diagnostic_bundles(now, timedelta(days=14)):
        bundles.delete(path)
    advance_all_rollouts(storage, now)
    storage.engine.dispose()


def run_rust(url: str, env: dict[str, str], files: Path, now: datetime) -> None:
    environment = {
        **env,
        "FLEET_DATABASE_URL": url,
        "FLEET_BACKUP_STORAGE_DIR": str(files / "backups"),
        "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR": str(files / "bundles"),
    }
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    for job in JOBS:
        done = subprocess.run(
            [harness.rust_binary(), "run-once", job, "--now", stamp],
            env=environment, capture_output=True, text=True, timeout=60,
        )
        assert done.returncode == 0, done.stderr


def listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_jobs_change_the_same_rows(
    tmp_path: Path, sink: tuple[str, dict[str, list[Any]]]
) -> None:
    harness.rust_binary()
    base_url, received = sink
    python_files, rust_files = tmp_path / "python-files", tmp_path / "rust-files"
    source = tmp_path / "python.db"
    python_url = harness.new_database(source)
    seed(python_url, [python_files, rust_files])
    rust_url = harness.clone(source, tmp_path / "rust.db")
    python_env = {"FLEET_ALERT_WEBHOOK_URLS": f"{base_url}/python"}
    rust_env = {"FLEET_ALERT_WEBHOOK_URLS": f"{base_url}/rust"}

    def both(change: Any) -> None:
        change(python_url)
        change(rust_url)

    def healthy_again(url: str) -> None:
        storage = harness.fleet_storage.create_storage(url)
        beat(storage, "absent", BASE + timedelta(hours=3) - timedelta(minutes=1))
        beat(storage, "bad", BASE + timedelta(hours=3) - timedelta(minutes=1))
        storage.engine.dispose()

    rounds: list[tuple[datetime, Any]] = [
        (BASE, None),
        (BASE + timedelta(minutes=5),
         lambda url: report(url, "r1", True, "ok", BASE + timedelta(minutes=2))),
        (BASE + timedelta(hours=3), healthy_again),
        (BASE + timedelta(hours=3, minutes=10),
         lambda url: report(
             url, "r2", False, "image refused", BASE + timedelta(hours=3, minutes=5))),
    ]
    compared = 0
    for now, change in rounds:
        if change is not None:
            both(change)
        run_python(python_url, python_env, python_files, now)
        run_rust(rust_url, rust_env, rust_files, now)
        expected, actual = harness.dump(python_url), harness.dump(rust_url)
        for table in expected:
            assert actual[table] == expected[table], f"{now}: {table}"
            compared += len(expected[table])
        assert received.get("/rust") == received.get("/python"), now
        assert listing(rust_files) == listing(python_files), now

    rows = harness.dump(python_url)
    # The scenario did what it is meant to compare.
    assert {r["kind"] for r in rows["alarms"]} >= {
        "not_reporting", "thermoctl_unreachable", "control_stalled", "fault_open",
        "battery_low", "disk_full", "clock_drift", "signal_weak", "version_gap",
    }
    assert rows["rollouts"][0]["state"] == "stopped"
    assert [r["status"] for r in rows["rollout_apartments"]] == ["converged", "failed", "queued"]
    assert len(listing(python_files)) < 122
    print(f"\ncompared {compared} rows, {len(received['/python'])} messages")
