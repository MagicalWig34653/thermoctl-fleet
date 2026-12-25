"""Karte AC4045E5: interne Takte und Drosselungen sind Konstanten, die vier
Aufbewahrungsfristen stehen in den Server-Einstellungen (Oberfläche, Umgebung
hat Vorrang) und wirken beim nächsten Lauf, ohne Neustart."""

from __future__ import annotations

import os
import re
import subprocess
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
    "FLEET_RETENTION_HEARTBEAT_DAYS": ("Statusmeldungen", "90"),
    "FLEET_RETENTION_FAULT_DAYS": ("Störungen", "365"),
    "FLEET_LOG_RETENTION_DAYS": ("Protokolle", "14"),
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
    # Nachforderung der Abnahme (Befund 1): auch diese drei setzt niemand.
    "FLEET_UI_LOCKOUT_WINDOW_S",
    "FLEET_UI_IP_THROTTLE_WINDOW_S",
    "FLEET_UI_IP_THROTTLE_DURATION_S",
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


def test_login_throttle_windows_ignore_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from fleet import ui_auth

    monkeypatch.setenv("FLEET_UI_LOCKOUT_WINDOW_S", "1")
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_WINDOW_S", "1")
    monkeypatch.setenv("FLEET_UI_IP_THROTTLE_DURATION_S", "1")
    assert ui_auth.lockout_window_s() == 24 * 60 * 60.0
    assert ui_auth.ip_throttle_window_s() == 15 * 60.0
    assert ui_auth.ip_throttle_duration_s() == 15 * 60.0


def _test_block_variables() -> list[str]:
    """Die Namen im Block `# --- test ---` der Vorlage."""

    lines = (ROOT / ".env.example").read_text().split("# --- test ---", 1)[1].splitlines()
    return [m.group(1) for line in lines if (m := re.match(r"# (FLEET_[A-Z0-9_]+)=", line))]


def test_every_test_variable_is_set_by_a_test_the_simulation_or_smoke() -> None:
    names = _test_block_variables()
    assert len(names) >= 15
    sources = [
        path
        for folder in ("tests", "tools", ".github", "scripts")
        for path in (ROOT / folder).rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".yml", ".yaml", ".sh", ".env"}
        and path.name != "test_stellschrauben.py"
    ]
    text = "\n".join(path.read_text(errors="ignore") for path in sources)
    code = "\n".join(path.read_text() for path in (ROOT / "fleet").rglob("*.py"))

    def is_set(name: str) -> bool:
        # A test may set the variable by its name or through the code constant that holds it.
        constants = re.findall(rf'(\w+)\s*=\s*\(?\s*"{name}"', code)
        return name in text or any(re.search(rf"\b{c}\b", text) for c in constants)

    assert [name for name in names if not is_set(name)] == []


def test_the_public_docs_do_not_offer_test_variables_to_operators() -> None:
    docs = (ROOT / "site/assets/js/docs.js").read_text()
    assert [name for name in _test_block_variables() if name in docs] == []


def test_the_swarm_stack_hands_every_server_setting_to_the_container() -> None:
    import yaml

    stack = yaml.safe_load((ROOT / "deploy/swarm/stack.yaml").read_text())
    environment = stack["x-fleet"]["environment"]
    # Secrets travel as files (fleet_alerts), everything else as a variable like in Compose.
    from fleet.server_settings import SECRET_FIELDS

    assert [n for n in FIELDS if n not in SECRET_FIELDS and n not in environment] == []


def _compose_env(env_file: Path) -> dict[str, str]:
    """Compose: `env_file` passes every KEY=VALUE of ./.env to the container as it is."""

    assert "env_file:" in (ROOT / "deploy/compose/compose.yaml").read_text()
    return dict(
        line.split("=", 1)
        for line in env_file.read_text().splitlines()
        if line and not line.startswith("#")
    )


def _swarm_env(env_file: Path) -> dict[str, str]:
    """Swarm: `read_env` exports the file, stack.yaml names what the container gets."""

    import yaml

    script = f'env_file="{env_file}"; source "{ROOT}/deploy/swarm/lib.sh"; read_env; env'
    result = subprocess.run(  # noqa: S603 - fixed script, a temp file as the only input
        ["bash", "-c", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": os.environ["PATH"]},
    )
    exported = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    stack = yaml.safe_load((ROOT / "deploy/swarm/stack.yaml").read_text())
    return {n: exported[n] for n in stack["x-fleet"]["environment"] if n in exported}


@pytest.mark.parametrize("way", [_compose_env, _swarm_env], ids=["compose", "swarm"])
def test_a_period_in_env_does_the_same_in_compose_and_swarm(
    client: TestClient,
    database: Storage,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    way,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{name}={i + 11}\n" for i, name in enumerate(RETENTION)))
    reaching_the_container = way(env_file)
    assert {n: reaching_the_container.get(n) for n in RETENTION} == {
        n: str(i + 11) for i, n in enumerate(RETENTION)
    }
    for name, value in reaching_the_container.items():
        monkeypatch.setenv(name, value)
    assert retention_days(database) == (11, 12, 13, 14)
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    assert page.text.count("Durch .env vorgegeben") >= 4


def test_an_invalid_period_says_the_reason_and_marks_the_field(
    client: TestClient, database: Storage
) -> None:
    login_with_role(client, database, ensure_admin_role(database))
    page = client.get("/ui/settings")
    result = _save(client, page.text, FLEET_LOG_RETENTION_DAYS="5000")
    assert result.status_code == 400
    assert "ganze Zahl von 1 bis 3650" in result.text
    assert "„Abgerufene Protokolle aufbewahren (Tage)“" in result.text
    marked = re.findall(r'<input id="(\w+)"[^>]*aria-invalid="true"', result.text)
    assert marked == ["FLEET_LOG_RETENTION_DAYS"]
    assert 'aria-invalid="true"' not in client.get("/ui/settings").text


def test_the_help_of_every_period_names_the_range_and_that_older_data_is_deleted() -> None:
    for name in RETENTION:
        help_text = FIELDS[name].help
        assert "1 bis 3650" in help_text, name
        assert "löscht" in help_text and "endgültig" in help_text, name


@pytest.mark.parametrize("bad", ["0", "-3", "4000"])
def test_a_nonsense_retention_in_the_environment_deletes_nothing(
    database: Storage, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    for name in RETENTION:
        with monkeypatch.context() as patch:
            patch.setenv(name, bad)
            with pytest.raises(ValueError, match=name):
                retention_days(database)
