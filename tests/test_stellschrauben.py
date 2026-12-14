"""Karte AC4045E5: interne Takte und Drosselungen sind Konstanten, die vier
Aufbewahrungsfristen stehen in den Server-Einstellungen (Oberfläche, Umgebung
hat Vorrang) und wirken beim nächsten Lauf, ohne Neustart."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet import app as fleet_app
from fleet import ui_routes
from fleet.data_retention import run_data_retention
from fleet.server_settings import FIELDS, SECTIONS, retention_days
from fleet.storage import Storage, create_storage, get_storage, upgrade
from tests.conftest import ensure_admin_role, login_with_role
from tests.test_data_retention import _heartbeat, _make_apartment
from tests.test_ui_account_settings import csrf, settings_revision

ROOT = Path(__file__).resolve().parents[1]

RETENTION = {
    "FLEET_RETENTION_HEARTBEAT_DAYS": ("Herzschläge", "90"),
    "FLEET_RETENTION_FAULT_DAYS": ("Störungen", "365"),
    "FLEET_LOG_RETENTION_DAYS": ("Logs", "14"),
    "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_DAYS": ("Diagnosepakete", "14"),
}

# Nur Konstanten, keine Umgebungsvariable mehr: Tests, tools/sim und Smoke setzen sie nicht.
CONSTANTS = (
    "FLEET_COMMANDS_POLL_INTERVAL_S",
    "FLEET_COMMANDS_SSE_RETRY_MS",
    "FLEET_RESTORE_PURGE_INTERVAL_S",
    "FLEET_RESTORE_KEY_BLOCK_TTL_S",
    "FLEET_REGISTRATION_TOKEN_THROTTLE_THRESHOLD",
    "FLEET_REGISTRATION_TOKEN_THROTTLE_WINDOW_S",
    "FLEET_REGISTRATION_TOKEN_THROTTLE_DURATION_S",
    "FLEET_TOKEN_ROTATION_THROTTLE_THRESHOLD",
    "FLEET_TOKEN_ROTATION_THROTTLE_WINDOW_S",
    "FLEET_TOKEN_ROTATION_THROTTLE_DURATION_S",
)


@pytest.fixture
def database(tmp_path: Path) -> Storage:
    url = f"sqlite:///{tmp_path}/stellschrauben.db"
    upgrade(url)
    return create_storage(url)


@pytest.fixture
def client(database: Storage, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    for name in RETENTION:
        monkeypatch.delenv(name, raising=False)
    fleet_app.app.dependency_overrides[get_storage] = lambda: database
    try:
        yield TestClient(fleet_app.app, base_url="https://testserver")
    finally:
        fleet_app.app.dependency_overrides.pop(get_storage, None)
        database.engine.dispose()


def _save(client: TestClient, page_text: str, **values: str):
    return client.post(
        "/ui/settings",
        data={"csrf_token": csrf(page_text), "revision": settings_revision(page_text)} | values,
    )


def test_the_four_retention_periods_are_server_settings_with_the_old_defaults() -> None:
    assert set(RETENTION) <= set(FIELDS)
    names = {name: {f.name for f in fields} for name, fields in SECTIONS}
    section = next(name for name, found in names.items() if found == set(RETENTION))
    assert section == "Aufbewahrung"
    for name, (word, default) in RETENTION.items():
        assert FIELDS[name].default == default
        assert word in FIELDS[name].label
        assert "Tage" in FIELDS[name].label


def test_settings_page_shows_and_saves_the_retention_periods(
    client: TestClient, database: Storage
) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert page.status_code == 200 and "Aufbewahrung" in page.text
    for name, (word, default) in RETENTION.items():
        assert word in page.text
        assert re.search(rf'name="{name}"[^>]*value="{default}"', page.text, re.DOTALL)
    assert retention_days(database) == (90, 365, 14, 14)

    saved = _save(
        client,
        page.text,
        FLEET_RETENTION_HEARTBEAT_DAYS="30",
        FLEET_RETENTION_FAULT_DAYS="200",
        FLEET_LOG_RETENTION_DAYS="7",
        FLEET_DIAGNOSTIC_BUNDLE_RETENTION_DAYS="5",
    )
    assert saved.status_code == 200 and "Einstellungen gespeichert" in saved.text
    assert retention_days(database) == (30, 200, 7, 5)


@pytest.mark.parametrize("bad", ["0", "-3", "abc", "1.5", "4000", "٣"])
def test_retention_periods_reject_nonsense(client: TestClient, database: Storage, bad: str) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    for name in RETENTION:
        result = _save(client, page.text, **{name: bad})
        assert result.status_code == 400, (name, bad)
    assert retention_days(database) == (90, 365, 14, 14)


def test_environment_wins_over_the_ui_value_and_locks_the_field(
    client: TestClient, database: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLEET_LOG_RETENTION_DAYS", "3")
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert "Durch .env vorgegeben" in page.text
    assert retention_days(database)[2] == 3
    assert _save(client, page.text, FLEET_LOG_RETENTION_DAYS="9").status_code == 400
    assert retention_days(database)[2] == 3


def test_a_saved_period_deletes_what_the_next_run_finds_without_a_restart(
    client: TestClient, database: Storage
) -> None:
    _make_apartment(database)
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    sent = now - timedelta(days=40)
    database.save_heartbeat("apt-1", _heartbeat("apt-1", sent), sent)

    heartbeat_days, fault_days, *_ = retention_days(database)
    assert (
        run_data_retention(
            database, now, heartbeat_retention_days=heartbeat_days, fault_retention_days=fault_days
        ).heartbeats_deleted
        == 0
    )

    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert _save(client, page.text, FLEET_RETENTION_HEARTBEAT_DAYS="30").status_code == 200

    heartbeat_days, fault_days, *_ = retention_days(database)
    assert (
        run_data_retention(
            database, now, heartbeat_retention_days=heartbeat_days, fault_retention_days=fault_days
        ).heartbeats_deleted
        == 1
    )


def test_the_background_jobs_ask_the_settings_on_every_run() -> None:
    source = (ROOT / "fleet/app.py").read_text()
    for name in (
        "_DATA_RETENTION_HEARTBEAT_DAYS_ENV",
        "_DATA_RETENTION_FAULT_DAYS_ENV",
        "_LOG_RETENTION_DAYS_ENV",
        "_DIAGNOSTIC_BUNDLE_RETENTION_DAYS_ENV",
    ):
        assert name not in source
    assert source.count("retention_days, get_storage()") == 3


def test_constants_ignore_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in CONSTANTS:
        monkeypatch.setenv(name, "1")
    assert fleet_app._registration_throttle_config(fleet_app._THROTTLE_PURPOSE_TOKEN) == (
        10,
        900.0,
        900.0,
    )
    assert fleet_app._registration_throttle_config(fleet_app._THROTTLE_PURPOSE_TOKEN_ROTATION) == (
        10,
        900.0,
        900.0,
    )
    assert ui_routes.RESTORE_KEY_BLOCK_TTL_S == 15 * 60.0
    assert fleet_app.COMMANDS_POLL_INTERVAL_S == 1.0
    assert fleet_app.COMMANDS_SSE_RETRY_MS == 5_000
    assert fleet_app.RESTORE_PURGE_INTERVAL_S == 60.0


def test_no_code_reads_a_variable_that_became_a_constant() -> None:
    code = "\n".join(path.read_text() for path in (ROOT / "fleet").rglob("*.py"))
    assert not [name for name in CONSTANTS if name in code]
    template = (ROOT / ".env.example").read_text()
    assert not [name for name in CONSTANTS if name in template]
