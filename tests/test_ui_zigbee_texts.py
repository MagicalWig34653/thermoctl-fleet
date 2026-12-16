"""Texte rund um die Zigbee-Netzkarte nach der Abnahme (Karte 1E9E3185, Runde 3):
Leerzustände nennen Grund und nächsten Schritt, Formulierungen sind neutral und ohne
Fachjargon, und jedes Symbol der Seitenleiste existiert in der Svelte-Navigation.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_nav import nav_links
from protocol.zigbee_topology import ZigbeeTopology
from tests.conftest import ensure_admin_role, set_apartment_token
from tests.test_ui_signal import _heartbeat

NOW = datetime(2026, 12, 2, 15, 7, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]


def _topology(at: datetime = NOW, *, extra: int = 0) -> ZigbeeTopology:
    """Coordinator, router (gut), Endgerät (LQI 40), Endgerät (gut), Endgerät ohne Pfad."""

    nodes: list[dict[str, Any]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 180},
        {"role": "end_device", "depth": 2, "lqi": 40},
        {"role": "end_device", "depth": 2, "lqi": 150},
        {"role": "end_device", "depth": None, "lqi": None},
    ]
    links = [
        {"source": 0, "target": 1, "lqi": 180},
        {"source": 1, "target": 2, "lqi": 40},
        {"source": 1, "target": 3, "lqi": 150},
    ]
    for i in range(len(nodes), len(nodes) + extra):
        nodes.append({"role": "end_device", "depth": 2, "lqi": 140})
        links.append({"source": 1, "target": i, "lqi": 140})
    return ZigbeeTopology.model_validate(
        {"taken_at": at.isoformat(), "nodes": nodes, "links": links}
    )


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[Storage]:
    url = f"sqlite:///{tmp_path}/zigbee-view.db"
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


def _gateway(storage: Storage, apartment: str, report: ZigbeeTopology | None = None) -> None:
    set_apartment_token(storage, apartment, secrets.token_urlsafe(32))
    if report is not None:
        storage.save_zigbee_topology(apartment, report)


def _reporting(storage: Storage, apartment: str) -> None:
    """A base station that reports (a heartbeat) but has sent no map."""

    _gateway(storage, apartment)
    storage.save_heartbeat(apartment, _heartbeat(apartment, 80), datetime.now(UTC))


def _zigbee_section(html: str) -> str:
    return html.split('id="zigbee-netz"')[1].split("</section>")[0]


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _chart(html: str) -> str:
    match = re.search(r'<svg class="zigbee-topology".*?</svg>', html, re.S)
    assert match, "Netzdiagramm fehlt"
    return match.group(0)


# -- Punkt 3: Leerzustände nennen Grund und nächsten Schritt --------------------------


def test_overview_explains_missing_values(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Runde 4, Gegenlese Befund 5: Diese Erwartung schrieb bisher den Opt-in-Hinweis
    (Netzkarte einschalten, Variable) für eine Basisstation fest, die sich noch nie
    gemeldet hat -- das war falsch. Hat sich keine aufgeführte Basisstation je gemeldet,
    nennt die Übersicht dieselbe Ursache und Wortwahl wie die Wohnungsseite."""

    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    page = _text(html[html.index("<h1"):])
    section = _text(html[html.index("signal-unknown-heading"):])

    # Runde 5, Nit 6: Ursache und nächster Schritt stehen an der Zeile selbst, ohne
    # vorangestellten Bedingungssatz („Steht … dabei:“), der die Zeile wiederholt.
    assert (
        "w-never · hat sich noch nie gemeldet – Einrichtung der Basisstation prüfen "
        "(Strom, Internet, Registrierung)"
    ) in section
    assert "dabei:" not in section
    assert "nicht eingeschaltet" not in page
    assert "stündliche" not in page
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT" not in page
    assert "Für die Einrichtung:" not in page


def test_apartment_page_explains_the_missing_map(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    # Runde 4: der Opt-in-Hinweis gilt nur, wenn sich die Basisstation meldet.
    _reporting(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    section = client.get("/ui/apartments/w-never").text.split('id="zigbee-netz"')[1]

    assert "noch keine Netzkarte geschickt" in section
    assert "Nächster Schritt" in section
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section
    assert "/var/lib/thermoctl" in section


def test_gateway_handbook_names_the_same_step() -> None:
    readme = (ROOT / "image/common/README.md").read_text()
    section = readme[readme.index("Zigbee-Netzkarte"):]

    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in section
    assert "Ohne Netzkarte" in section
    assert "noch keine Netzkarte geschickt" in section
    assert "up to an hour" in section
    # „Keine Angabe“ steht für nie gemeldete Basisstationen, nicht für die Netzkarte.
    never = section[section.index("Keine Angabe") - 200:section.index("Keine Angabe") + 300]
    assert "never reported" in never and "setup" in never


# -- Punkt 8: neutrale, verständliche Begriffe ----------------------------------------


def test_texts_are_neutral_and_free_of_jargon(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    _gateway(storage, "w-b")
    login_as(role_id=ensure_admin_role(storage))

    pages = [client.get(path).text for path in (
        "/ui/apartments/w-a", "/ui/apartments/w-b", "/ui/funk", "/ui/",
    )]
    templates = "".join(
        (ROOT / "fleet/templates/ui" / name).read_text()
        for name in ("apartment.html", "signal.html", "_zigbee_topology.html")
    )
    for text in (*pages, templates):
        assert "Prüfe " not in text
        assert "Heartbeats" not in text
        assert "Altwert" not in text


# -- Punkt 5: Symbol der Seitenleiste -----------------------------------------------


def test_every_sidebar_icon_exists_in_the_lucide_set() -> None:
    """An icon name the set does not know falls back to the grid glyph, so a
    missing entry would be invisible except as the wrong symbol."""

    source = (ROOT / "fleet/templates/ui/_lucide.html").read_text()
    known = set(re.findall(r'^    "([a-z]+)":', source, flags=re.MULTILINE))
    from fleet.permissions import Permission

    names = {link.icon for link in nav_links(frozenset(Permission), None)}
    assert names <= known, names - known


# -- Runde 4, Punkt 2: nie gemeldet vs. meldet sich ohne Karte, ein Gerätebegriff ----


def test_never_reported_base_station_names_exactly_that_cause(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-never").text
    section = _text(_zigbee_section(html))

    assert "Die Basisstation hat sich noch nie gemeldet" in section
    assert "erst danach kann eine Netzkarte ankommen" in section
    assert "Einrichtung" in section
    # Keine zweite Ursache und kein Verweis auf die Variable.
    assert "nicht eingeschaltet" not in section
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT" not in section
    # Die Meldung darunter nennt dieselbe Ursache mit demselben Begriff.
    page = _text(html)
    assert "Noch nie gemeldet" in page
    assert "Einrichtung der Basisstation prüfen" in page


def test_reporting_base_station_without_map_gets_the_opt_in_hint(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _reporting(storage, "w-quiet")
    login_as(role_id=ensure_admin_role(storage))

    raw = _zigbee_section(client.get("/ui/apartments/w-quiet").text)
    section = _text(raw)

    assert "noch nie gemeldet" not in section
    assert "Diese Basisstation meldet sich, hat aber noch keine Netzkarte geschickt" in section
    # Der Haupttext kommt ohne Fachwissen aus; Variable und Pfad stehen abgesetzt darunter.
    setup = re.search(r'<p class="[^"]*zigbee-setup[^"]*">(.*?)</p>', raw, re.S)
    assert setup, "abgesetzter Zusatz „Für die Einrichtung“ fehlt"
    assert _text(setup.group(1)).strip().startswith("Für die Einrichtung:")
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in setup.group(1)
    main = _text(raw.split('class="subtitle zigbee-setup')[0])
    assert "THERMOCTL" not in main and "/data" not in main and "Container" not in main


def test_overview_marks_never_reported_base_stations(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    section = _text(html[html.index("signal-unknown-heading"):])

    assert "w-never · hat sich noch nie gemeldet" in section
    assert "Für die Einrichtung:" not in section


def test_overview_gives_the_opt_in_hint_only_for_a_reporting_base_station_without_map(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Gegenlese Befund 5: Der Hinweis zum Einschalten gehört an „mindestens eine
    Basisstation meldet sich, hat aber keine Netzkarte geschickt“. Eine solche
    Basisstation steht unter „Ohne Netzkarte“ (seit Runde 5 nicht mehr eingestuft in
    der Tabelle), nicht unter „Keine Angabe“; der Hinweis steht deshalb getrennt davon."""

    _gateway(storage, "w-never")
    _reporting(storage, "w-quiet")
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    unknown = _text(html[html.index("signal-unknown-heading"):])
    match = re.search(r'<section[^>]*class="signal-no-map".*?</section>', html, re.S)
    assert match, "Hinweis für Basisstationen ohne Netzkarte fehlt"
    no_map = _text(match.group(0))

    assert "1 Basisstation meldet sich, hat aber noch keine Netzkarte geschickt" in no_map
    assert "nicht eingeschaltet" in no_map
    assert "Nächster Schritt" in no_map
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT=/data/zigbee-topology.json" in no_map
    assert "Für die Einrichtung:" in no_map
    # Unter „Keine Angabe“ bleibt es bei der Ursache der nie gemeldeten Basisstation.
    assert "w-quiet" not in unknown
    assert "nicht eingeschaltet" not in unknown
    assert "THERMOCTL_FLEET_ZIGBEE_SNAPSHOT" not in unknown


def test_opt_in_block_names_the_base_stations_without_map(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Bildsichtung Hauptsession: „1 Basisstation meldet sich …“ allein sagt nicht, wo die
    Netzkarte einzuschalten ist. Der Block listet die betroffenen Basisstationen wie
    „Keine Angabe“: Link zur Wohnung, Name (sonst Kennung), Liegenschaft."""

    prop = storage.create_property(name="Haus Linde", address="Lindenweg 1")
    storage.create_apartment(
        "w-quiet", property_id=prop.id, label="Wohnung Linde 3", floor=None,
        orientation=None, state="occupied", heating_circuits=2, pilot_mode=False,
    )
    _reporting(storage, "w-quiet")
    _reporting(storage, "w-plain")
    _gateway(storage, "w-never")
    _gateway(storage, "w-mapped", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    match = re.search(r'<section[^>]*class="signal-no-map".*?</section>', html, re.S)
    assert match, "Hinweis für Basisstationen ohne Netzkarte fehlt"
    block = match.group(0)
    assert "2 Basisstationen melden sich, haben aber noch keine Netzkarte geschickt" in _text(
        block
    )
    links = re.findall(r'<a class="row-link" href="([^"]+)"[^>]*>([^<]+)</a>', block)
    assert links == [
        ("/ui/apartments/w-plain", "w-plain"),
        ("/ui/apartments/w-quiet", "Wohnung Linde 3"),
    ]
    assert "· Haus Linde" in _text(block)
    assert "w-never" not in block
    assert "w-mapped" not in block


def test_overview_without_reporting_base_station_has_no_opt_in_block(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    assert 'class="signal-no-map"' not in client.get("/ui/funk").text


def test_zigbee_texts_use_one_term_for_the_device(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Fleet-Oberfläche und Spezifikation sagen überwiegend „Basisstation“ (base
    station); die Zigbee-Texte sagten teils „Gateway“ oder „Zentrale“ für dasselbe Gerät."""

    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    _gateway(storage, "w-never")
    _gateway(storage, "w-empty", ZigbeeTopology(taken_at=datetime.now(UTC), nodes=[], links=[]))
    _reporting(storage, "w-quiet")
    login_as(role_id=ensure_admin_role(storage))

    texts = [_text(_zigbee_section(client.get(f"/ui/apartments/{a}").text))
             for a in ("w-a", "w-never", "w-empty", "w-quiet")]
    funk = client.get("/ui/funk").text
    texts.append(_text(funk[funk.index("<h1"):]))
    texts.append(_text(client.get("/ui/").text))  # Posteingang
    for name in ("_zigbee_topology.html", "signal.html"):
        texts.append((ROOT / "fleet/templates/ui" / name).read_text())
    # Gegenlese Befund 6: Der Repeater-Hinweis sagte noch „Zentrale“; er wird hier
    # gerendert mitgeprüft, „Zentrale“ ist wie „Gateway“ in der Zigbee-Oberfläche verboten.
    assert "Repeater nötig?" in texts[0]
    assert "zwischen Basisstation und betroffenem Bereich" in texts[0]
    for text in texts:
        assert "Gateway" not in text
        assert "Zentrale" not in text
    assert any("Basisstation" in text for text in texts)


def test_overview_names_a_map_without_values_as_its_own_cause(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Unter „Keine Angabe“ steht außer nie gemeldeten Basisstationen nur eine, deren
    Netzkarte keinen Empfangswert enthält -- auch dort ist der Hinweis zum Einschalten
    falsch, die Karte kommt ja an."""

    empty = ZigbeeTopology(taken_at=datetime.now(UTC), nodes=[], links=[])
    _gateway(storage, "w-empty", empty)
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    alone = _text(html[html.index("signal-unknown-heading"):])
    assert (
        "w-empty · Netzkarte ohne Empfangswerte – bei angelernten Geräten den "
        "Zigbee-Dienst der Basisstation prüfen"
    ) in alone
    assert "noch nie gemeldet" not in alone
    assert "nicht eingeschaltet" not in alone

    _gateway(storage, "w-never")
    html = client.get("/ui/funk").text
    mixed = _text(html[html.index("signal-unknown-heading"):])
    assert "w-empty · Netzkarte ohne Empfangswerte" in mixed
    assert "w-never · hat sich noch nie gemeldet – Einrichtung der Basisstation prüfen" in mixed
    assert "Ohne diesen Zusatz" not in mixed


def test_no_value_section_starts_with_one_short_sentence(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Runde 5, Nit 6: „Keine Angabe“ begann mit „Steht ‚hat sich noch nie gemeldet‘
    dabei: Die Basisstation hat sich noch nie gemeldet; …“ -- ein Bedingungssatz, der
    die Zeile darunter wiederholte. Davor steht jetzt ein einziger kurzer Satz."""

    _gateway(storage, "w-never")
    _gateway(storage, "w-empty", ZigbeeTopology(taken_at=datetime.now(UTC), nodes=[], links=[]))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/funk").text
    hint = re.search(r'<p class="[^"]*signal-unknown-hint[^"]*">(.*?)</p>', html, re.S)
    assert hint
    assert _text(hint.group(1)).strip() == (
        "Von diesen Basisstationen liegt keine Netzkarte mit Empfangswerten vor."
    )


def test_scroll_hint_is_hidden_until_the_diagram_is_wider_than_its_frame(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Runde 5, Nit 6: Der Verschiebe-Hinweis stand auch über einem Diagramm, an dem
    nichts zu verschieben ist. Er wird verborgen ausgeliefert; `shell.js` blendet ihn
    nur ein, solange der Rahmen waagerecht überläuft (Browsertest prüft beides)."""

    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text
    hint = re.search(r'<p class="[^"]*zigbee-scroll-hint[^"]*"([^>]*)>(.*?)</p>', html, re.S)
    assert hint, "Verschiebe-Hinweis fehlt"
    assert "hidden" in hint.group(1)
    assert "Originalgröße" not in hint.group(2)
    # Abnahme Runde 5: Maßstab ist der Rahmen, nicht der Bildschirm. Bei 1024 px ist das
    # 30-Geräte-Netz schmaler als der Bildschirm, aber breiter als der Rahmen daneben.
    assert _text(hint.group(2)).strip() == (
        "Das Diagramm ist breiter als der Platz hier und lässt sich waagerecht verschieben."
    )
    script = (ROOT / "fleet/static/ui/shell.js").read_text()
    assert "zigbee-scroll-hint" in script


def test_reachability_empty_state_refers_to_the_base_station_grammatically(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Mit dem Wechsel von „das Gateway“ zu „die Basisstation“ blieb im leeren
    Erreichbarkeitsverlauf „Fehlt sie, ist es ausgeschaltet“ stehen -- „es“ zeigt auf
    nichts mehr. Das Gerät wird beim Namen genannt."""

    _gateway(storage, "w-never")
    login_as(role_id=ensure_admin_role(storage))

    text = _text(client.get("/ui/apartments/w-never").text)
    assert "Keine Statusmeldung (Herzschlag) der Basisstation" in text
    assert "ist die Basisstation ausgeschaltet, ohne Internet" in text
    assert "ist es ausgeschaltet" not in text
