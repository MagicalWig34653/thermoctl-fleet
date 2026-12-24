"""Card 002C3792: the named UI texts are plain German and point to the place in the UI,
without variable names, file paths or agent jargon."""

from __future__ import annotations

import ast
import html as html_module
import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from fleet.hardening import _page_of, install_error_handlers
from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_format import _KNOWN_REASON_PREFIXES, format_technical_reason
from protocol import Event, Heartbeat
from protocol.commands import CommandResult, CommandType
from protocol.heartbeat import StorageMedium, StorageReport
from tests.conftest import ensure_admin_role
from tests.test_ui_desired_state import _valid_form
from tests.test_ui_rollout import _make_apartment as _make_rollout_apartment
from tests.test_ui_rollout import _new_form
from tests.test_ui_zigbee_texts import _gateway, _heartbeat, _reporting, _text, _zigbee_section

ROOT = Path(__file__).resolve().parents[1]
HANDBOOK_LINK = "docs/EINRICHTUNG.md#zigbee-netzkarte-einschalten"


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    url = f"sqlite:///{tmp_path}/wording.db"
    upgrade(url)
    storage = create_storage(url)
    try:
        yield storage
    finally:
        storage.engine.dispose()


@pytest.fixture
def client(storage: Storage) -> Iterator[TestClient]:
    from fleet.app import app

    app.dependency_overrides[get_storage] = lambda: storage
    try:
        yield TestClient(app, base_url="https://testserver")
    finally:
        app.dependency_overrides.pop(get_storage, None)


@pytest.fixture
def admin(storage: Storage, login_as: Callable[..., UiUserRecord]) -> None:
    login_as(role_id=ensure_admin_role(storage))


def _visible(html: str) -> str:
    """The page text as a person reads it (no tags, no attributes)."""

    return _text(html[html.index("<h1") :])


def _register(storage: Storage, device_id: str) -> None:
    storage.register_device(
        device_id,
        model="Pi 5",
        acquisition_date=date(2026, 1, 1),
        image_version="1.0",
        watchdog_version="1.0",
    )


def _silent(storage: Storage, apartment: str) -> None:
    """Reported once, now with an open "not reporting" alarm."""

    _gateway(storage, apartment)
    # Before the alarm: a later heartbeat would mean it is back.
    storage.save_heartbeat(
        apartment, _heartbeat(apartment, 80), datetime.now(UTC) - timedelta(hours=5)
    )
    storage.raise_alarm(
        apartment, "not_reporting", "high", datetime.now(UTC) - timedelta(hours=4)
    )


def test_prepared_page_points_to_the_settings_page(
    client: TestClient, storage: Storage, admin: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FLEET_PUBLIC_URL", raising=False)
    _register(storage, "sn-1")
    form = client.get("/ui/inventory/devices/sn-1/prepare").text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', form)
    assert csrf

    html = client.post(
        "/ui/inventory/devices/sn-1/prepare", data={"csrf_token": csrf.group(1)}
    ).text

    text = _visible(html)
    assert "FLEET_" not in text and "settings.sh" not in text
    assert "Einstellungen → Adresse und Proxy" in text
    assert 'href="/ui/settings#settings-1"' in html
    assert 'href="/ui/inventory/devices/sn-1/prepare"' in html
    # The link target exists on the settings page.
    assert 'id="settings-1">Adresse und Proxy' in client.get("/ui/settings").text


def test_confirm_page_shows_no_device_path(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _register(storage, "sn-1")
    now = datetime.now(UTC)
    code = storage.prepare_device("sn-1", ui_username="t", confirmed_reset=False, now=now)
    assert storage.record_device_report(code, "pubkey", "123456", now)

    text = _visible(client.get("/ui/inventory/devices/confirm").text)

    assert "/var/lib" not in text and "registration_status" not in text
    assert "„View logs“ (Punkt 5) und dann „Fleet registration“ (Punkt 4)" in text


@pytest.mark.parametrize("page", ["/ui/apartments/w-quiet", "/ui/funk"])
def test_zigbee_map_hint_has_no_variable_or_path(
    client: TestClient, storage: Storage, admin: None, page: str
) -> None:
    _reporting(storage, "w-quiet")

    html = client.get(page).text

    text = _visible(html)
    assert "THERMOCTL_" not in text and "/data" not in text and "/var/lib" not in text
    assert "Container" not in text
    assert "wird nicht hier in Fleet" in text
    assert HANDBOOK_LINK in html


def test_handbook_has_the_linked_section() -> None:
    handbook = (ROOT / "docs/EINRICHTUNG.md").read_text()

    section = handbook.split("## Zigbee-Netzkarte einschalten")[1]

    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section


def test_silent_apartment_is_not_said_to_be_reporting(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _silent(storage, "w-silent")

    section = _text(_zigbee_section(client.get("/ui/apartments/w-silent").text))

    assert "Basisstation meldet sich, hat" not in section
    assert "meldet sich gerade nicht" in section
    assert "Strom und Netzwerk" in section


def test_signal_page_separates_silent_from_reporting(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _silent(storage, "w-silent")
    _reporting(storage, "w-quiet")
    _gateway(storage, "w-never")

    html = client.get("/ui/funk").text
    section = _text(html.split('class="signal-no-map"')[1].split("</section>")[0])

    assert "1 Basisstation meldet sich, hat" in section
    assert "2 Basisstationen" not in section
    assert "1 Basisstation meldet sich gerade nicht" in section


def test_signal_page_with_only_silent_apartments_gives_no_opt_in_step(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _silent(storage, "w-silent")

    html = client.get("/ui/funk").text
    section = _text(html.split('class="signal-no-map"')[1].split("</section>")[0])

    assert "meldet sich, hat" not in section
    assert "einschalten" not in section
    assert "Strom und Netzwerk" in section


@pytest.mark.parametrize(
    "path",
    [
        "/ui/apartments/w-quiet?ansicht=technik",
        "/ui/apartments/w-quiet/desired-state/edit",
        "/ui/inventory/apartments/w-quiet/edit",
        "/ui/rollouts/new",
    ],
)
def test_update_and_pilot_texts_are_plain_and_name_the_place(
    client: TestClient, storage: Storage, admin: None, path: str
) -> None:
    _reporting(storage, "w-quiet")

    text = _visible(client.get(path).text)

    for jargon in ("Fail-closed", "fail-closed", "open_access", "Agent-Befehl", "-API", "Flag"):
        assert jargon not in text
    if "inventory" in path:
        assert "Software aktualisieren" in text
    else:
        assert "Einrichtung → Wohnung bearbeiten" in text


def test_confirm_step_of_the_desired_state_is_plain(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _reporting(storage, "w-quiet")
    edit = client.get("/ui/apartments/w-quiet/desired-state/edit").text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', edit)
    assert csrf

    html = client.post(
        "/ui/apartments/w-quiet/desired-state/edit",
        data={**_valid_form(), "csrf_token": csrf.group(1)},
    ).text

    text = _visible(html)
    assert "Sollzustand bestätigen" in text
    assert "Fail-closed" not in text
    assert "Einrichtung → Wohnung bearbeiten" in text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "pilot_mode is not set for this apartment -- desired-state reconciliation "
            "stays inactive until it is (owner decision 2026-09-28).",
            "Einrichtung → Wohnung bearbeiten",
        ),
        (
            "thermoctl control health could not be confirmed (read: 'unknown') -- x",
            "Heizungssteuerung",
        ),
        ("outdoor temperature could not be read -- fail-closed rejection", "Außentemperatur"),
    ],
)
def test_known_agent_rejections_are_translated(raw: str, expected: str) -> None:
    result = format_technical_reason(raw)

    assert expected in result
    assert "Agent" not in result and "fail" not in result.lower()


def test_unknown_reason_keeps_the_original_wording_without_agent_jargon() -> None:
    assert format_technical_reason("disk full") == "Meldung im Wortlaut: disk full"


def test_fleet_authored_german_reasons_are_shown_as_they_are() -> None:
    for raw in (
        "Kein aktueller Sollzustand mehr vorhanden.",
        "Zeitüberschreitung: keine bestätigte Rückmeldung.",
    ):
        assert format_technical_reason(raw) == raw


# -- Acceptance findings B1-B5 ---------------------------------------------------------

SETUP_ANCHOR = "docs/EINRICHTUNG.md#registrierungsdatei-auf-die-basisstation-bringen"


def _csrf(client: TestClient, path: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match
    return match.group(1)


def test_following_the_prepare_link_after_the_settings_gives_the_finished_file(
    client: TestClient, storage: Storage, admin: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FLEET_PUBLIC_URL", raising=False)
    _register(storage, "sn-1")
    prepare = "/ui/inventory/devices/sn-1/prepare"
    data = {"csrf_token": _csrf(client, prepare)}
    first = client.post(prepare, data=data).text
    old_code = re.search(r'data-copy="([^"]+)"', first)
    assert old_code and f'href="{prepare}"' in first

    monkeypatch.setenv("FLEET_PUBLIC_URL", "https://fleet.example.org")
    form = client.get(prepare).text
    assert "Neuen Registrierungscode erzeugen</button>" in form
    assert "bisherige Code wird dadurch ungültig" in form
    result = client.post(prepare, data=data).text

    assert "https://fleet.example.org" in result
    assert not storage.record_device_report(
        old_code.group(1), "key", "111111", datetime.now(UTC)
    )


def test_prepared_page_needs_no_developer_knowledge(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _register(storage, "sn-1")
    prepare = "/ui/inventory/devices/sn-1/prepare"

    html = client.post(prepare, data={"csrf_token": _csrf(client, prepare)}).text

    text = _visible(html)
    for jargon in ("python", "tools.flash", "main", "Branch", "/boot/"):
        assert not re.search(rf"(?<!\w){re.escape(jargon)}", text), jargon
    assert SETUP_ANCHOR in html
    handbook = (ROOT / "docs/EINRICHTUNG.md").read_text()
    section = handbook.split("## Registrierungsdatei auf die Basisstation bringen")[1]
    assert "python -m tools.flash_tui" in section
    assert "/boot/firmware/agent-registration.json" in section


def _rollout_pages(client: TestClient, storage: Storage) -> dict[str, str]:
    _make_rollout_apartment(storage, "w-pilot", pilot_mode=True)
    token = _csrf(client, "/ui/rollouts/new")
    form = _new_form(["w-pilot"])
    confirm = client.post("/ui/rollouts/new", data={**form, "csrf_token": token}).text
    detail = client.post(
        "/ui/rollouts/confirm", data={**form, "csrf_token": token, "reason": "Test"}
    ).text
    return {
        "list": client.get("/ui/rollouts").text,
        "new": client.get("/ui/rollouts/new").text,
        "confirm": confirm,
        "detail": detail,
    }


def test_every_rollout_page_says_the_same_in_plain_words(
    client: TestClient, storage: Storage, admin: None
) -> None:
    for name, html in _rollout_pages(client, storage).items():
        text = _visible(html)
        for jargon in ("geräteseitig", "Vorprüfung", "-API", "Schnittstelle"):
            assert jargon not in text, (name, jargon)
        assert "Die Basisstation kann noch nicht prüfen" in text, name
        assert "Einrichtung → Wohnung bearbeiten" in text, name


def test_update_notices_use_one_title_and_the_outcome_is_not_said_twice() -> None:
    templates = "".join(
        path.read_text() for path in (ROOT / "fleet/templates/ui").glob("*.html")
    )
    assert "derzeit inaktiv" not in templates
    assert "Nicht ausgeführt" not in format_technical_reason(
        "outdoor temperature could not be read -- x"
    )


def test_rollout_pages_count_and_format_like_a_person(
    client: TestClient, storage: Storage, admin: None
) -> None:
    pages = _rollout_pages(client, storage)

    for name in ("list", "detail"):
        text = _visible(pages[name])
        assert "1 Wohnung " in text and "1 Wohnungen" not in text, name
    assert "48.0" not in _visible(pages["detail"]) and "48&nbsp;h" in _visible(pages["detail"])


# -- Card 5295138B: no "Agent", "Herzschlag", "eMMC" or raw event keys -------------------

# "thermoctl-agent" is the real name of the container image and stays.
# Card 9D351332 adds the technical terms of the radio part, the access keys and the logs.
# Upper-case "Log" only: the console menu entry „View logs“ is quoted by name.
JARGON = r"[Bb]ridge|Brücke\b|Tokens?\b|[Gg]erätetokens?\b|\bLogs?\b"
# Card B30C0C18: the box in the apartment is the "Basisstation", never the "Gateway".
INTERNAL_WORDS = re.compile(
    rf"(?<!-)\b[Aa]gent(en|s)?\b|Herzschl|[Hh]eartbeat|eMMC|Gateway|{JARGON}"
)
# Command names are identifiers; templates use them as keys, so only texts are checked.
COMMAND_NAMES = re.compile("|".join(command.value for command in CommandType))
# Agent-facing API error details, served in English to programs, not rendered.
API_ONLY = {"app.py", "auth.py"}
# Served to AI assistants over MCP, never rendered for a person.
NOT_UI = {"maintenance_mcp.py"}


def _template_text(path: Path) -> str:
    """A template without its Jinja and HTML comments."""

    return re.sub(r"\{#.*?#\}|<!--.*?-->", " ", path.read_text(), flags=re.S)


def _string_literals(path: Path) -> Iterator[str]:
    """Every string literal of a module, docstrings and attribute notes excluded."""

    tree = ast.parse(path.read_text())
    notes = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in notes:
            yield node.value


def test_no_ui_source_names_internal_parts() -> None:
    """Also covers branches no page test reaches."""

    hits = [
        f"{path.name}: {match.group(0)}"
        for path in sorted((ROOT / "fleet/templates").rglob("*.html"))
        # "entry.heartbeat_count" and similar names are code, not page text.
        for match in INTERNAL_WORDS.finditer(
            re.sub(r"\{[{%].*?[%}]\}", " ", _template_text(path), flags=re.S)
            + " ".join(re.findall(r'"([^"{}<>]*)"', _template_text(path)))
        )
    ]
    hits += [
        f"{path.name}: {value!r}"
        for path in sorted((ROOT / "fleet").glob("*.py"))
        if path.name not in NOT_UI
        for value in _string_literals(path)
        # A sentence or label, not an identifier such as "agent_version".
        # The keys match what older agents send; they are never shown.
        if value not in _KNOWN_REASON_PREFIXES
        and (
            re.search(r"\bAgent(en|s)?\b|Herzschl|Heartbeat|eMMC|Gateway", value)
            or (path.name not in API_ONLY and " " in value and re.search(JARGON, value))
            or value == "Bridge-Fehler"
        )
    ]

    assert not hits, "\n".join(hits)


def _person_reads(html: str) -> str:
    """Page text plus the attributes a person gets shown or read out."""

    body = re.sub(r"<(script|style)\b.*?</\1>|<!--.*?-->", " ", html, flags=re.S)
    attributes = re.findall(r'(?:title|aria-label|placeholder|alt)="([^"]*)"', body)
    return " ".join([_visible(body), *attributes])


def _telemetry(apartment: str, *, reachable: bool, minutes_ago: int = 0) -> Heartbeat:
    data = _heartbeat(apartment, 80).model_dump()
    data["thermoctl"]["reachable"] = reachable
    data["storage"] = StorageReport(
        medium=StorageMedium.EMMC,
        life_time_a=4,
        life_time_b=9,
        pre_eol=3,
        written_bytes_since_boot=900_000_000,
        fs_errors=0,
        data_free_percent=71,
        staging_used_bytes=0,
    ).model_dump()
    data["sent_at"] = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return Heartbeat.model_validate(data)


def _lived_in(storage: Storage, apartment: str, *, reachable: bool) -> None:
    """Reported twice, worn storage chip, one past fault of every kind of key."""

    _gateway(storage, apartment)
    now = datetime.now(UTC)
    for minutes in (2, 1):
        storage.save_heartbeat(
            apartment,
            _telemetry(apartment, reachable=reachable, minutes_ago=minutes),
            now - timedelta(minutes=minutes),
        )
    for key in PAST_FAULT_KEYS:
        storage.save_event(
            apartment,
            Event(schluessel=key, schwere="stoerung", titel="t", text="x"),
            now - timedelta(hours=2),
        )


PAST_FAULT_KEYS = (
    "zigbee2mqtt:brücke",
    "sensor:3",
    "fenster:4",
    "schaltbefehl:5",
    "tenant-report:6:heating",
    "mystery:raw",
)


@pytest.mark.parametrize("reachable", [True, False])
def test_pages_use_everyday_words(
    client: TestClient, storage: Storage, admin: None, reachable: bool
) -> None:
    _lived_in(storage, "w-lived", reachable=reachable)
    _register(storage, "sn-1")

    pages = [
        "/ui/",
        "/ui/apartments",
        "/ui/apartments/w-lived",
        "/ui/apartments/w-lived?ansicht=wartung",
        "/ui/apartments/w-lived?ansicht=technik",
        "/ui/apartments/w-lived/desired-state/edit",
        "/ui/inventory/apartments/w-lived/edit",
        "/ui/apartments/w-lived/tenant-change/confirm",
        "/ui/inventory/devices/confirm",
        "/ui/rollouts/new",
        "/ui/settings",
        "/ui/funk",
        "/ui/maintenance",
        "/ui/users",
    ]
    for path in pages:
        response = client.get(path)
        assert response.status_code == 200, path
        found = INTERNAL_WORDS.search(_person_reads(response.text))
        assert not found, (path, found.string[max(found.start() - 60, 0) : found.end() + 60])


def test_past_faults_name_the_place_instead_of_the_event_key(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _lived_in(storage, "w-lived", reachable=True)

    html = client.get("/ui/apartments/w-lived?ansicht=ueberblick").text

    past = _text(html.split('id="past-faults-heading"')[1].split("</section>")[0])
    for key in PAST_FAULT_KEYS:
        assert key not in past
    for place in ("Sensor in Zone 3", "Zone 4", "Gerät Nr. 5", "Zone 6"):
        assert place in past, place


def test_console_menu_numbers_named_in_the_ui_exist() -> None:
    """The confirmation code instructions name menu entries by number."""

    console = (ROOT / "image/common/console/thermoctl-console.sh").read_text()

    assert 'say " 5) View logs"' in console
    assert 'say " 4) Fleet registration (verification code)"' in console
    assert 'say " 1) Agent"' in console


# What an agent that has not been updated yet still sends as a command's result text.
OLD_AGENT_TEXTS = (
    "Herzschlag-Versand ist auf diesem Gerät nicht eingerichtet.",
    "Herzschlag nicht zugestellt; er wird nachgeliefert.",
    "agent_restart abgelehnt: Watchdog-Zustand unbekannt (Zustandsdatei fehlt) -- x",
    "agent_restart abgelehnt: ein Agent-Swap ist noch offen (desired != proven) -- x",
    "agent_restart abgelehnt: die Sperre für Container-/Backup-Operationen ist belegt.",
    "backup_now abgelehnt: keine Backup-Konfiguration (CLI 'python -m agent run').",
    "diagnostic_bundle abgelehnt: keine Backup-Konfiguration ('python -m agent run').",
    "diagnostic_bundle abgelehnt: kein Fleet-Client konfiguriert.",
    "diagnostic_bundle fehlgeschlagen: x",
    "diagnostic_bundle: Upload fehlgeschlagen (x).",
    "fetch_logs abgelehnt: kein Fleet-Client konfiguriert.",
    "fetch_logs: Log konnte nicht gelesen werden (x).",
    "fetch_logs: Hochladen fehlgeschlagen (x).",
    "fetch_logs: Hochladen wurde abgelehnt (500).",
    "Gerätekonfiguration: Upload fehlgeschlagen (Server error '500 Internal Server Error' "
    "for url 'https://fleet.example.org/v1/backups?sha256=abc'\nFor more information "
    "check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/500); "
    "Betriebsdaten: fehlgeschlagen (/etc/thermoctl/recipients.txt does not exist -- x).",
    "Gerätekonfiguration: 2048 Bytes hochgeladen.; Betriebsdaten: 4096 Bytes hochgeladen.",
    "unerwarteter Fehler bei der Ausführung: RuntimeError('socket missing')",
    "malformed command or unknown command type: 1 validation error for Command",
    "command protocol_version 99 is newer than this agent understands (PROTOCOL_VERSION=1)",
    "abgelaufen",
    "3 Zeile(n) übertragen, 1 Zeile(n) entfernt.",
    "Diagnosepaket hochgeladen (5120 Bytes).",
    "agent_restart abgelehnt: ein Agent-Swap ist offen.",
    "Neustart abgelehnt: Der Stand der Basisstation ist unbekannt (Zustandsdatei fehlt "
    "oder ist unvollständig), ein Neustart wäre nicht sicher.",
)
# What no result text may carry: raw errors, addresses, paths, program language.
TECHNICAL = re.compile(
    r"https?:|Error|validation|command|recipients|\bsocket\b|\bBytes\b|\(n\)|Zustandsdatei|^abgelaufen$|/\w"
)


def test_command_history_rewords_what_older_agents_report(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _lived_in(storage, "w-lived", reachable=True)
    now = datetime.now(UTC)
    for text in OLD_AGENT_TEXTS:
        command = storage.create_command(
            "w-lived", CommandType.REPORT_NOW, lines=None, ui_username="landlord", now=now
        )
        storage.record_command_result(
            command.id,
            "w-lived",
            CommandResult(id=command.id, successful=False, duration_s=0.1, error_text=text),
            now,
        )

    html = client.get("/ui/apartments/w-lived?ansicht=wartung").text

    shown = re.findall(r'<p class="log-error">(.*?)</p>', html, flags=re.S)
    assert "Betriebsdaten: nicht gesichert." in " ".join(shown)
    assert len(shown) == len(OLD_AGENT_TEXTS)
    for text in shown:
        assert not INTERNAL_WORDS.search(text), text
        assert not COMMAND_NAMES.search(text), text
        assert not TECHNICAL.search(html_module.unescape(text)), text
        assert "_" not in text, text


def test_agent_result_texts_use_everyday_words() -> None:
    """`error_text` reaches the command history of the apartment page."""

    tree = ast.parse((ROOT / "agent/loop.py").read_text())
    values = [
        keyword.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "error_text"
    ]
    values += [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            getattr(target, "id", "").startswith(("_REPORT_NOW_", "_LOG_", "_COMMAND_"))
            for target in node.targets
        )
    ]
    texts = [
        part.value
        for value in values
        for part in ast.walk(value)
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    ]

    assert len(texts) > 10
    hits = [t for t in texts if INTERNAL_WORDS.search(t) or COMMAND_NAMES.search(t)]
    assert not hits, "\n".join(hits)


@pytest.mark.parametrize("bridge", ["connected", "disconnected"])
def test_bridge_fault_and_command_buttons_use_everyday_words(
    client: TestClient, storage: Storage, admin: None, bridge: str
) -> None:
    _gateway(storage, "w-radio")
    data = _heartbeat("w-radio", 80).model_dump()
    data["devices"]["zigbee_bridge"] = bridge
    data["open_faults"] = [{"kind": "bridge_fault", "since": datetime.now(UTC), "zone": ""}]
    storage.save_heartbeat("w-radio", Heartbeat.model_validate(data), datetime.now(UTC))

    for path in (
        "/ui/",
        "/ui/apartments",
        "/ui/tasks",
        "/ui/apartments/w-radio?ansicht=ueberblick",
        "/ui/apartments/w-radio?ansicht=technik",
        "/ui/apartments/w-radio?ansicht=wartung",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        text = _person_reads(response.text)
        found = INTERNAL_WORDS.search(text) or COMMAND_NAMES.search(text)
        assert not found, (path, text[max(found.start() - 60, 0) : found.end() + 60])


def test_a_successful_command_text_is_not_shown_as_an_error(
    client: TestClient, storage: Storage, admin: None
) -> None:
    _lived_in(storage, "w-lived", reachable=True)
    now = datetime.now(UTC)
    command = storage.create_command(
        "w-lived", CommandType.REPORT_NOW, lines=None, ui_username="landlord", now=now
    )
    result = CommandResult(
        id=command.id, successful=True, duration_s=0.1, error_text="Meldung gesendet."
    )
    storage.record_command_result(command.id, "w-lived", result, now)

    html = client.get("/ui/apartments/w-lived?ansicht=wartung").text

    assert '<p class="tiny muted">Meldung gesendet.</p>' in html
    assert '<p class="log-error">' not in html


def test_agent_result_texts_carry_no_error_details() -> None:
    """Exception texts and rejection reasons stay in the base station's log."""

    tree = ast.parse((ROOT / "agent/loop.py").read_text())
    values = [
        keyword.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") in {"_HandlerResult", "CommandResult"}
        for keyword in node.keywords
        if keyword.arg == "error_text"
    ]
    values += [
        node.args[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "summaries.append"
    ]
    raw = [
        ast.unparse(value)
        for value in values
        for part in ast.walk(value)
        if isinstance(part, ast.FormattedValue)
        and ast.unparse(part.value) in {"error", "error!r", "response.status_code"}
        or isinstance(part, ast.Attribute)
        and ast.unparse(part) == "rejected.reason"
    ]

    assert not raw, "\n".join(raw)


MAINTENANCE_SOURCES = (
    "fleet/templates/ui/maintenance.html",
    "fleet/maintenance.py",
    "fleet/ui_maintenance.py",
    "fleet/ui_users.py",
)


def test_maintenance_access_calls_the_device_basisstation(
    client: TestClient, admin: None
) -> None:
    """Card 69D05838: one word for the device, no internal program names."""

    text = _person_reads(client.get("/ui/maintenance").text)

    for word in ("Gateway", "Wartungs-MCP", "thermoctl-fleet-mcp"):
        assert word not in text
    assert "KI-Assistent" in text
    assert "MCP" not in text
    banned = r"Gateway(?!_)\b|Gateways\b|Wartungs-MCP|MCP-Zugang|MCP-Adresse"
    # Also the branches the empty page does not reach (labels, refusals, the right).
    for source in MAINTENANCE_SOURCES:
        path = ROOT / source
        values = [_template_text(path)] if path.suffix == ".html" else _string_literals(path)
        hits = [v for v in values if re.search(banned, v)]
        assert not hits, f"{source}: {hits[:3]}"


def test_an_open_fault_is_not_followed_by_no_alarms(
    client: TestClient, storage: Storage, admin: None
) -> None:
    """Card 69D05838: "Keine Alarme" next to an open fault read as "all is well"."""

    _gateway(storage, "w-fault")
    now = datetime.now(UTC)
    heartbeat = _heartbeat("w-fault", 80).model_dump()
    heartbeat["open_faults"] = [{"kind": "sensor_fault", "zone": "bad", "since": now}]
    storage.save_heartbeat("w-fault", Heartbeat.model_validate(heartbeat), now)

    text = _visible(client.get("/ui/apartments/w-fault").text)

    assert "Störungen" in text and "Quittieren" in text
    assert "Keine Alarme" not in text


def test_grant_kinds_say_what_they_allow_in_one_word_each(
    client: TestClient, storage: Storage, admin: None
) -> None:
    """Card 69D05838: the kinds with more rights were the ones written in jargon,
    and running commands had two names."""

    _gateway(storage, "w-grant")
    text = _person_reads(client.get("/ui/maintenance").text)

    for word in ("Shell", "Root", "scharfen Betrieb"):
        assert word not in text
    # The same name in the introduction, the choice and the duration hint.
    assert text.count("Befehle ausführen") >= 3
    banned = r"Shell\b|Shell-|ohne Root|scharfen Betrieb|Trockenlauf"
    for source in MAINTENANCE_SOURCES:
        path = ROOT / source
        values = [_template_text(path)] if path.suffix == ".html" else _string_literals(path)
        hits = [v for v in values if re.search(banned, v)]
        assert not hits, f"{source}: {hits[:3]}"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("/ui/apartments/w-lived/commands/fetch_logs/confirm", ""),
        ("/ui/apartments/w-lived/tenant-change/confirm", ""),
        ("/ui/apartments/w-lived/desired-state/confirm", ""),
        ("/ui/inventory/apartments/w-lived/edit", ""),
        ("/ui/inventory/devices/sn-1/state", ""),
        ("/ui/rollouts/any/resume", ""),
        ("/ui/rollouts/any/cancel", "  "),
    ],
)
def test_empty_reason_past_the_browser_gives_a_german_page(
    client: TestClient,
    storage: Storage,
    admin: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    path: str,
    reason: str,
) -> None:
    """Card B30C0C18: the fields are `required`; whoever gets past that must not read JSON."""

    monkeypatch.setenv("FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR", str(tmp_path))
    _lived_in(storage, "w-lived", reachable=True)
    _register(storage, "sn-1")
    data = {
        "csrf_token": _csrf(client, "/ui/rollouts/new"),
        "reason": reason,
        "label": "A",
        "state": "occupied",
        "heating_circuits": "1",
        "target_state": "faulty",
    }

    response = client.post(path, data=data, headers={"accept": "text/html"})

    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert "Ein Grund ist erforderlich." in response.text


def _ended_rollout(client: TestClient, storage: Storage) -> str:
    _make_rollout_apartment(storage, "w-pilot", pilot_mode=True)
    rollout = storage.create_rollout(
        service="thermoctl",
        version="1.1",
        digest="sha256:" + "a" * 64,
        apartment_ids=["w-pilot"],
        stagger_hours=48.0,
        timeout_hours=2.0,
        ui_username="tester",
        reason="test",
        now=datetime.now(UTC),
    )
    storage.cancel_rollout(rollout.id, ui_username="tester", reason="x", now=datetime.now(UTC))
    return rollout.id


@pytest.mark.parametrize(
    ("action", "sentence"),
    [("cancel", "lässt sich nicht mehr abbrechen"), ("resume", "lässt sich nicht fortsetzen")],
)
def test_refused_rollout_action_is_german_and_leads_back(
    client: TestClient, storage: Storage, admin: None, action: str, sentence: str
) -> None:
    rollout_id = _ended_rollout(client, storage)
    data = {"csrf_token": _csrf(client, "/ui/rollouts/new"), "reason": "again"}

    response = client.post(
        f"/ui/rollouts/{rollout_id}/{action}", data=data, headers={"accept": "text/html"}
    )

    assert response.status_code == 400
    box = response.text.split('role="alert"')[1].split("</div></div>")[0]
    assert sentence in box
    assert "cancelled" not in _visible(response.text) and rollout_id not in _visible(response.text)
    assert f'<a class="button primary" href="/ui/rollouts/{rollout_id}">Zurück<' in response.text


@pytest.mark.parametrize(
    ("path", "back"),
    [
        ("/ui/rollouts/x/cancel", "/ui/rollouts/x"),
        ("/ui/apartments/w-1/desired-state/confirm", "/ui/apartments/w-1/desired-state/edit"),
        ("/ui/apartments/w-1/restore", "/ui/apartments/w-1"),
        ("/ui/account/webauthn/register", "/ui/account"),
        ("/ui/inventory/devices", "/ui/inventory"),
        ("/ui/other", "/ui/"),
    ],
)
def test_back_leads_to_the_page_of_the_form(path: str, back: str) -> None:
    assert _page_of(path) == back


def test_text_meant_for_programs_never_reaches_the_refusal_page() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/ui/x")
    def refuse() -> None:
        raise HTTPException(status_code=400, detail="Unknown rollout 'abc'.")

    with TestClient(app) as plain:
        page = plain.post("/ui/x", headers={"accept": "text/html"})
        api = plain.post("/ui/x")

    assert "Unknown" not in page.text and "Laden Sie die Seite neu" in page.text
    assert api.json() == {"detail": "Unknown rollout 'abc'."}
