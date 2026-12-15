"""Zigbee-Netzkarte und Zigbee-Übersicht nach der Abnahme (Karte 1E9E3185, Runde 3).

Echte, migrierte SQLite-Datenbank und echte Test-App wie in `tests/test_ui_signal.py`.
Geprüft wird, was ein Betreiber liest: unterscheidbare und erklärte Beschriftung,
Knoten auf Ringen nach Abstand, Geräte ohne Pfad als schwach, ein Kartenstand in
Ortszeit, erklärte Leerzustände und neutrale Formulierungen.
"""

from __future__ import annotations

import math
import re
import secrets
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fleet.storage import Storage, UiUserRecord, create_storage, get_storage, upgrade
from fleet.ui_overview import build_overview
from fleet.ui_signal import build_signal_view
from fleet.ui_tasks import build_task_overview
from fleet.ui_zigbee import build_topology_view
from protocol.zigbee_topology import ZigbeeTopology
from tests.conftest import ensure_admin_role, set_apartment_token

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


def _chart(html: str) -> str:
    match = re.search(r'<svg class="zigbee-topology".*?</svg>', html, re.S)
    assert match, "Netzdiagramm fehlt"
    return match.group(0)


# -- Punkt 6: Geräte ohne Pfad sind schwach ---------------------------------------


def test_node_without_path_is_weak_in_the_view() -> None:
    view = build_topology_view(_topology(), NOW)

    by_index = {node.index: node for node in view.nodes}
    assert by_index[5].depth is None
    assert by_index[5].weak and by_index[5].no_path
    assert by_index[3].weak and not by_index[3].no_path
    assert not by_index[2].weak and not by_index[4].weak
    assert not by_index[1].weak  # der Koordinator hat keinen eigenen Empfangswert
    assert (view.weak_count, view.device_count) == (2, 4)


def test_signal_overview_counts_the_node_without_path(storage: Storage) -> None:
    _gateway(storage, "w-a", _topology(NOW - timedelta(minutes=5)))

    view = build_signal_view(storage.get_house_overview(include_zigbee=True), NOW)

    (row,) = view.rows
    assert (row.devices_below, row.devices_measured) == (2, 4)
    assert row.no_path == 1


def test_apartment_with_only_a_missing_path_is_weak_everywhere(storage: Storage) -> None:
    report = _topology(NOW - timedelta(minutes=5))
    good_only = report.model_copy(update={"nodes": [
        node if node.lqi is None or node.lqi >= 60 else node.model_copy(update={"lqi": 150})
        for node in report.nodes
    ], "links": [
        link if link.lqi >= 60 else link.model_copy(update={"lqi": 150})
        for link in report.links
    ]})
    _gateway(storage, "w-a", good_only)

    view = build_signal_view(storage.get_house_overview(include_zigbee=True), NOW)
    (row,) = view.rows
    assert row.level == "weak"
    assert row.devices_below == 1
    tasks = build_task_overview(storage, NOW)
    assert [task.apartment_id for task in tasks.weak_signals] == ["w-a"]
    inbox = build_overview(storage, NOW).inbox
    item = next(item for item in inbox if item.kind == "weak_signal")
    assert "Kein Pfad" in item.subtitle
    assert item.action_href.endswith("#zigbee-netz")


def test_apartment_page_marks_the_node_without_path_not_only_by_colour(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text
    chart = _chart(html)
    groups = re.split(r'(?=<g transform="translate\([^)]*\)" class="zigbee-node)', chart)[1:]
    weak = [g for g in groups if 'data-weak="true"' in g]
    assert len(weak) == 2
    for group in weak:
        assert "zigbee-weak-mark" in group  # Symbol zusätzlich zur Farbe
    assert any("Kein Pfad" in g for g in weak)
    assert any("LQI 40" in g for g in weak)
    # Legende erklärt Farben, Marke und Kein Pfad
    legend = html[html.index('class="zigbee-legend"'):]
    legend = legend[:legend.index("</ul>")]
    assert "Kein Pfad" in legend
    assert "!" in legend
    assert "Gerätenummer" in legend
    # Liste: Gerät ohne Pfad als schwach
    listing = html[html.index("Geräte und Verbindungen als Liste"):]
    assert re.search(r"Endgerät 5 · Kein Pfad zum Koordinator · schwach", listing)
    assert re.search(r"Endgerät 3 · Abstand 2 Funkstationen · LQI 40 · schwach", listing)


# -- Punkt 1: Beschriftung, Ringe, natürliche Größe ---------------------------------


def test_node_number_sits_in_the_symbol_and_lqi_carries_a_prefix(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    chart = _chart(client.get("/ui/apartments/w-a").text)

    numbers = re.findall(r'<text class="zigbee-number"[^>]*>(\d+)</text>', chart)
    assert sorted(int(n) for n in numbers) == [1, 2, 3, 4, 5]
    labels = re.findall(r'<text class="zigbee-label"[^>]*>([^<]+)</text>', chart)
    # Eine Marke nur dort, wo sie etwas sagt: an den schwachen Geräten.
    assert sorted(labels) == ["Kein Pfad", "LQI 40"]
    # Natürliche Größe: das Diagramm wird nicht herunterskaliert.
    assert re.search(r'<svg class="zigbee-topology"[^>]* width="\d+" height="\d+"', chart)


def test_label_text_has_a_halo_and_never_shrinks_below_eleven_px() -> None:
    css = (ROOT / "fleet/static/ui/fleet-ui.css").read_text()
    rule = re.search(r"\.zigbee-node text\{([^}]*)\}", css)
    assert rule, "Regel für Knotentext fehlt"
    assert "paint-order:stroke" in rule.group(1)
    size = re.search(r"font-size:(\d+)px", rule.group(1))
    assert size and int(size.group(1)) >= 11
    assert re.search(r"\.zigbee-topology\{[^}]*max-width:none", css)
    assert re.search(r"\.zigbee-scroll\{[^}]*overflow-x:auto", css)


@pytest.mark.parametrize("extra", [0, 25])
def test_nodes_sit_on_the_ring_of_their_depth(extra: int) -> None:
    view = build_topology_view(_topology(extra=extra), NOW)

    radius = {ring.depth: ring.radius for ring in view.rings}
    assert list(radius) == sorted(radius)
    assert list(radius.values()) == sorted(radius.values())
    lowest_on_a_ring = max(node.y for node in view.nodes if node.depth is not None)
    for node in view.nodes:
        if node.depth is None:
            # Kein Abstand, also kein Ring: unter allen Geräten auf den Ringen in eigenem
            # Band. Unter dem äußeren Ring nur, wenn dort Geräte liegen: Sein leerer
            # unterer Teil wird abgeschnitten (Abnahme Runde 6, Befund 4).
            assert view.no_path_band_y is not None
            assert node.y > view.no_path_band_y > lowest_on_a_ring + 21
            continue
        distance = math.hypot(node.x - view.center_x, node.y - view.center_y)
        assert abs(distance - radius[node.depth]) <= 1, node
    # Nachbarn auf einem Ring liegen weit genug auseinander, dass die Nummern frei stehen.
    for depth in [*radius, None]:
        members = [n for n in view.nodes if n.depth == depth]
        for a in members:
            for b in members:
                if a is not b:
                    assert math.hypot(a.x - b.x, a.y - b.y) >= 44
    # Alles liegt innerhalb der Zeichenfläche.
    for node in view.nodes:
        assert 30 <= node.x <= view.width - 30 and 30 <= node.y <= view.height - 30


def test_diagram_name_counts_devices_like_the_page(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Abnahme Runde 6, Befund 4: Die Seite zählt „2 von 4 Geräten“ ohne Koordinator,
    der Name des Diagramms zählte ihn mit („5 anonymen Geräten“)."""

    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text

    assert "2 von 4 Geräten schwach" in html
    assert ('aria-label="Netzdiagramm: Koordinator und 4 anonyme Geräte, davon 2 schwach; '
            '3 Verbindungen"') in _chart(html)


def test_rings_end_at_the_band_line(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Ist der leere untere Teil des äußeren Rings abgeschnitten, liefe der Ring sonst
    durch das Band „Ohne Pfad zum Koordinator“: Die Ringe enden an dessen Linie."""

    report = _topology(datetime.now(UTC), extra=25)
    view = build_topology_view(report, datetime.now(UTC))
    outer = max(ring.radius for ring in view.rings)
    assert view.no_path_band_y is not None
    assert view.no_path_band_y < view.center_y + outer  # der Ring ist wirklich gekürzt
    _gateway(storage, "w-a", report)
    login_as(role_id=ensure_admin_role(storage))

    chart = _chart(client.get("/ui/apartments/w-a").text)

    clip = re.search(r'<clipPath id="zigbee-ring-clip"><rect x="0" y="0" width="(\d+)" '
                     r'height="(\d+)" /></clipPath>', chart)
    assert clip, "Ringe ohne Begrenzung"
    assert (int(clip.group(1)), int(clip.group(2))) == (view.width, view.no_path_band_y)
    rings = re.search(r'<g clip-path="url\(#zigbee-ring-clip\)">(.*?)</g>', chart, re.S)
    assert rings and rings.group(1).count('class="zigbee-ring"') == len(view.rings) - 1
    assert chart.count('class="zigbee-ring"') == len(view.rings) - 1


def test_ring_legend_matches_the_drawing(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text

    assert "Jede Reihe" not in html
    assert "Ring" in html[html.index('class="zigbee-legend"'):]
    chart = _chart(html)
    assert len(re.findall(r'<circle class="zigbee-ring', chart)) == 2  # Abstand 1 und 2
    assert "Ohne Pfad zum Koordinator" in chart


# -- Punkt 7: Kartenstand in Ortszeit -------------------------------------------------


def test_map_time_is_local_with_relative_age() -> None:
    view = build_topology_view(_topology(NOW), NOW + timedelta(minutes=12))

    assert view.taken_at_text == "02.12.2026, 16:07 Uhr"
    assert view.age_text == "vor 12 Min."


def test_apartment_page_shows_no_utc(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC) - timedelta(minutes=3)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text.split('id="zigbee-netz"')[1]
    section = re.sub(r"<[^>]+>", "", html.split("</section>")[0])

    assert "UTC" not in section
    assert re.search(r"Stand \d\d\.\d\d\.\d{4}, \d\d:\d\d Uhr \(vor 3 Min\.\)", section)


# -- Runde 4, Punkt 3: Legende, Veraltet, Umrissfarben, Warnzeichen ---------------------


def test_legend_follows_the_diagram_so_the_chart_comes_first(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text

    assert html.index('class="zigbee-topology"') < html.index('class="zigbee-legend"')


def test_stale_map_is_marked_in_warning_colour_with_a_symbol(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC) - timedelta(hours=3)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text
    stale = re.search(r'<span class="zigbee-stale">(.*?)</span>', html, re.S)
    assert stale, "Veraltet steht nicht als eigene Warnmarke da"
    assert "Veraltet" in stale.group(1)
    assert "<polygon" in stale.group(1)  # Warndreieck, nicht nur Farbe
    css = (ROOT / "fleet/static/ui/fleet-ui.css").read_text()
    assert re.search(r"\.zigbee-stale\{[^}]*color:var\(--warning\)", css)


def test_legend_explains_the_outline_colour_of_a_symbol(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text
    legend = html[html.index('class="zigbee-legend"'):]
    legend = legend[:legend.index("</ul>")]

    assert "Umrandung" in legend
    for quality in ("good", "borderline", "weak"):
        assert f'zigbee-key-outline {quality}' in legend


def test_warning_mark_is_a_red_triangle_like_in_thermoctl(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    _gateway(storage, "w-a", _topology(datetime.now(UTC)))
    login_as(role_id=ensure_admin_role(storage))

    html = client.get("/ui/apartments/w-a").text
    marks = re.findall(r'<g class="zigbee-weak-mark"[^>]*>(.*?)</g>', _chart(html), re.S)
    assert len(marks) == 2
    for mark in marks:
        assert "<polygon" in mark and "<circle" not in mark
        assert ">!</text>" in mark
    legend = html[html.index('class="zigbee-legend"'):]
    key = re.search(r'<svg class="zigbee-key-mark".*?</svg>', legend, re.S)
    assert key and "<polygon" in key.group(0)


def test_page_draws_each_link_exactly_as_its_path_curves_included(
    client: TestClient, storage: Storage, login_as: Callable[..., UiUserRecord],
) -> None:
    """Kreuzreview Runde 7, Nachprüfung C: Die Layouttests prüfen `PlacedLink.path`; hier
    wird geprüft, dass die Seite genau diese Pfade zeichnet, auch die Kurven (Q), und
    nicht etwa gerade Linien zwischen den Endpunkten."""

    from tests.test_ui_zigbee_layout import _small_net

    report = _small_net()
    _gateway(storage, "w-curve", report)
    login_as(role_id=ensure_admin_role(storage))

    drawn = re.findall(
        r'<path class="zigbee-link [a-z]+" d="([^"]+)"',
        _chart(client.get("/ui/apartments/w-curve").text),
    )

    expected = [link.path for link in build_topology_view(report, NOW).links]
    assert drawn == expected
    assert any(" Q" in d for d in drawn), drawn
