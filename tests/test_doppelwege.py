"""Drei Doppelwege sind weg und bleiben weg (Pflege-Befund 3, Karte 42AEB2BF):
ein Upload-Leser im Agent, eine Quelle fuer die Grenzwerte von `build_row`, kein
Produktcode nur fuer einen Test in `fleet.ui_zigbee`."""

from __future__ import annotations

import ast
import inspect
import re
from datetime import timedelta
from pathlib import Path

import agent.loop
import fleet.alarms
import fleet.app
import fleet.ui_external
import fleet.ui_zigbee
from fleet.server_settings import DEFAULT_BACKUP_STALE, DEFAULT_EXTERNAL_STALE
from fleet.storage import AlarmRecord, Storage

ROOT = Path(__file__).resolve().parent.parent


def test_agent_hat_genau_einen_upload_leser() -> None:
    source = (ROOT / "agent" / "loop.py").read_text()
    readers = re.findall(r"^def (_read_\w*chunks)\b", source, flags=re.MULTILINE)
    assert readers == ["_read_upload_chunks"], readers
    # Beide Uploads rufen ihn auf.
    assert source.count("content=_read_upload_chunks(artifact.path)") == 2


def test_upload_leser_liefert_die_datei_in_stuecken(tmp_path: Path) -> None:
    path = tmp_path / "artifact.bin"
    path.write_bytes(b"abcdefgh")
    assert list(agent.loop._read_upload_chunks(path, chunk_size=3)) == [b"abc", b"def", b"gh"]


def test_agent_has_exactly_one_way_to_thermoctl() -> None:
    """Card 3816910E: the token file is read and the client built in one place."""

    probe = (ROOT / "agent" / "control_probe.py").read_text()
    assert "read_text" not in probe
    assert "httpx.Client(" not in probe
    reader = (ROOT / "agent" / "thermoctl_reader.py").read_text()
    assert reader.count("token_file.read_text(") == 1
    assert reader.count("httpx.Client(") == 1
    assert "thermoctl_client(" in probe


def test_build_row_liest_keine_umgebung() -> None:
    assert "os.environ" not in inspect.getsource(fleet.ui_external)
    defaults = inspect.signature(fleet.ui_external.build_row).parameters
    assert defaults["stale_after"].default == timedelta(seconds=DEFAULT_EXTERNAL_STALE)
    assert defaults["backup_stale_after"].default == timedelta(seconds=DEFAULT_BACKUP_STALE)


def test_foreign_crossings_ist_kein_produktcode() -> None:
    assert not hasattr(fleet.ui_zigbee, "foreign_crossings")


def test_storage_hat_keine_test_zweitwege() -> None:
    """Pflege-Befunde 1 und 4 (Karte 2602650B): im Betrieb ruft das niemand auf."""

    for name in (
        "set_apartment_token",
        "is_ip_login_blocked",
        "list_apartments_by_property",
        # Karte AA27C39B: Lesewege, die nur Tests nutzten.
        "list_events",
        "list_heartbeats",
        "list_audit_log_for_entity",
        "get_apartment_label",
    ):
        assert not hasattr(Storage, name), name
    assert not hasattr(fleet.app, "_DIAGNOSTIC_BUNDLE_STATUS")


def test_alarm_snooze_is_gone_and_only_the_column_remains() -> None:
    """Card D242BBAA (decision 782F8B04): no button ever set a snooze, so the
    setter and the check are removed. The column stays (migrations only add)."""

    assert not hasattr(Storage, "set_alarm_snoozed_until")
    assert not hasattr(fleet.alarms, "_is_snoozed")
    assert "snoozed_until" in AlarmRecord.__table__.columns


def _definitions(folder: str, pattern: str) -> list[str]:
    found = []
    for path in sorted((ROOT / folder).rglob("*.py")):
        names = re.findall(rf"^\s*def ({pattern})\(", path.read_text(), flags=re.MULTILINE)
        found += [f"{path.relative_to(ROOT)}:{name}" for name in names]
    return found


def test_fleet_hashes_a_token_in_exactly_one_place() -> None:
    """Card 919330BE: the maintenance token is login code like the agent token."""

    assert _definitions("fleet", r"hash_token|_hash") == ["fleet/storage.py:hash_token"]
    source = (ROOT / "fleet" / "maintenance.py").read_text()
    assert "hashlib" not in source
    assert source.count("hash_token(raw)") == 2


def test_sim_helpers_exist_once() -> None:
    """Card 919330BE: private state file, compose runner and UTC conversion."""

    assert _definitions("tools/sim", r"_?as_utc|_utc") == ["tools/sim/clock.py:as_utc"]
    assert _definitions("tools/sim", r"_?write_private_text") == [
        "tools/sim/env/host.py:write_private_text"
    ]
    assert _definitions("tools/sim", r"_?run_checked") == ["tools/sim/env/host.py:run_checked"]
    for module in ("tenant", "up_fleet"):
        source = (ROOT / "tools" / "sim" / "env" / f"{module}.py").read_text()
        assert not re.search(r"^def (_write_private|_run)\(", source, flags=re.MULTILINE), module


def test_a_signed_in_accounts_code_is_checked_in_one_place() -> None:
    """Card 7B9611F1: lock, attempt counting and code consumption in one function."""

    pages = [p for p in (ROOT / "fleet").glob("*.py") if p.name != "ui_auth.py"]
    source = "".join(p.read_text() for p in pages)
    assert source.count("record_ui_login_success(") == 2  # storage definition + one caller
    assert source.count("def check_account_code(") == 1


def test_uploads_are_checked_for_age_in_one_place_only() -> None:
    """Card A242AA8F: size, emptiness, hash and the age check (security principle 4)
    of the three upload paths live in `fleet.upload_streaming`."""

    callers = [
        path.name
        for path in sorted((ROOT / "fleet").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None)) == "looks_like_an_age_file"
    ]
    assert callers == ["upload_streaming.py"], callers
