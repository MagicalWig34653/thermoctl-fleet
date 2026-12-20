"""Card 002C3792: the named UI texts are plain German and point to the place in the UI,
without variable names, file paths or agent jargon."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_format import format_technical_reason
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
    monkeypatch.delenv("FLEET_CERT_FINGERPRINT", raising=False)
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
    assert "„View logs“, dann „Agent“" in text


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
    monkeypatch.delenv("FLEET_CERT_FINGERPRINT", raising=False)
    _register(storage, "sn-1")
    prepare = "/ui/inventory/devices/sn-1/prepare"
    data = {"csrf_token": _csrf(client, prepare)}
    first = client.post(prepare, data=data).text
    old_code = re.search(r'data-copy="([^"]+)"', first)
    assert old_code and f'href="{prepare}"' in first

    monkeypatch.setenv("FLEET_PUBLIC_URL", "https://fleet.example.org")
    monkeypatch.setenv("FLEET_CERT_FINGERPRINT", "sha256:" + "a" * 64)
    form = client.get(prepare).text
    assert "Neuen Registrierungscode erzeugen</button>" in form
    assert "bisherige Code wird dadurch ungültig" in form
    result = client.post(prepare, data=data).text

    assert "https://fleet.example.org" in result and "a" * 64 in result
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
