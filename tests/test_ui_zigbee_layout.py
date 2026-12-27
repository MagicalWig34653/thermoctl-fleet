"""Geometrie der Zigbee-Netzkarte (Karte 1E9E3185, Abnahme Runde 4, Punkt 1).

Bei 30 Geräten liefen die Linien vom Router oben zu Geräten unten quer durch das
Koordinator-Symbol und über die Beschriftung „Abstand 1“. Geprüft wird hier am
Python-Layoutmodell, unabhängig von dessen eigener Rechnung:

- keine Verbindung (außer denen des Koordinators selbst) schneidet das
  Koordinator-Symbol samt kleinem Rand,
- keine Verbindung schneidet ein fremdes Knotensymbol,
- keine Verbindung schneidet eine Ringbeschriftung, und die Beschriftung steht
  in einer Lücke zwischen den Symbolen,
- die Kinder eines Routers liegen, vom Router aus gemessen, in höchstens 240°
  (mindestens 60° Abstand zur Richtung Router→Koordinator),

für das kleine Netz und das 30-Geräte-Netz, jeweils mit Verbindungen, die nicht
zum Baum gehören (Router untereinander, Gerät mit zwei Routern).
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fleet.ui_zigbee import (
    PlacedLink,
    PlacedNode,
    TopologyView,
    _Grid,
    _line_crosses,
    build_topology_view,
)
from protocol.zigbee_topology import MAX_LINKS, MAX_NODES, MAX_REPORT_BYTES, ZigbeeTopology

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]

COORDINATOR_SYMBOL = 17  # halbe Diagonale der Raute
RIM = 6  # kleiner Rand um das Koordinator-Symbol
NODE_SYMBOL = 21  # gestrichelter Schwach-Ring (r=20) samt Strich, größtes Knotensymbol
LABEL_CHAR = 7.0  # 12 px Schrift, großzügig je Zeichen
LABEL_HALO = 2


def _small_net() -> ZigbeeTopology:
    """Koordinator, Router 2 (gut), Endgeräte 3 (LQI 40) und 4, Gerät 5 ohne Pfad,
    dazu Router 6 neben Router 2 (Router–Router-Verbindung) und Gerät 4 zusätzlich
    an Router 6 (zweiter Elternteil)."""

    nodes: list[dict[str, Any]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 180},
        {"role": "end_device", "depth": 2, "lqi": 40},
        {"role": "end_device", "depth": 2, "lqi": 150},
        {"role": "end_device", "depth": None, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 160},
    ]
    links = [
        {"source": 0, "target": 1, "lqi": 180},
        {"source": 1, "target": 2, "lqi": 40},
        {"source": 1, "target": 3, "lqi": 150},
        {"source": 0, "target": 5, "lqi": 160},
        {"source": 1, "target": 5, "lqi": 120},  # nicht im Baum
        {"source": 5, "target": 3, "lqi": 90},  # nicht im Baum
    ]
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _browser_net() -> ZigbeeTopology:
    """Genau das 30-Geräte-Netz des Browsertests: ein Router, 28 Endgeräte daran."""

    nodes: list[dict[str, Any]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 180},
        {"role": "end_device", "depth": 2, "lqi": 40},
        {"role": "end_device", "depth": None, "lqi": None},
    ]
    links = [{"source": 0, "target": 1, "lqi": 180}, {"source": 1, "target": 2, "lqi": 40}]
    for i in range(len(nodes), 30):
        nodes.append({"role": "end_device", "depth": 2, "lqi": 60 + i})
        links.append({"source": 1, "target": i, "lqi": 60 + i})
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _many_net() -> ZigbeeTopology:
    """30 Geräte mit zwei Routern auf Abstand 1, die sich hören, Endgeräten an
    beiden und Endgeräten, die zwei Router hören."""

    report = _browser_net().model_dump(mode="json")
    nodes, links = report["nodes"], report["links"]
    # Die letzten sechs Endgeräte gehören zu einem zweiten Router.
    second = len(nodes)
    nodes.append({"role": "router", "depth": 1, "lqi": 170})
    links.append({"source": 0, "target": second, "lqi": 170})
    links.append({"source": 1, "target": second, "lqi": 110})  # nicht im Baum
    for link in links:
        if link["source"] == 1 and link["target"] >= 24 and link["target"] < second:
            link["source"] = second
    links.append({"source": 1, "target": 24, "lqi": 70})  # nicht im Baum
    links.append({"source": second, "target": 23, "lqi": 65})  # nicht im Baum
    return ZigbeeTopology.model_validate(report)


def _band_row_net() -> ZigbeeTopology:
    """Drei Geräte ohne Pfad in einer Reihe des Bands, die äußeren hören sich: die
    gerade Linie zwischen ihnen liefe durch das mittlere Symbol (Gegenlese Befund 1)."""

    nodes: list[dict[str, Any]] = [
        {"role": "coordinator", "depth": 0, "lqi": None},
        {"role": "router", "depth": 1, "lqi": 180},
        {"role": "end_device", "depth": 2, "lqi": 150},
        {"role": "end_device", "depth": None, "lqi": None},
        {"role": "end_device", "depth": None, "lqi": None},
        {"role": "end_device", "depth": None, "lqi": None},
    ]
    links = [
        {"source": 0, "target": 1, "lqi": 180},
        {"source": 1, "target": 2, "lqi": 150},
        {"source": 3, "target": 4, "lqi": 90},
        {"source": 4, "target": 5, "lqi": 90},
        {"source": 3, "target": 5, "lqi": 70},  # läuft gerade durch Gerät 5
    ]
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _dense_net() -> ZigbeeTopology:
    """30 Geräte, 140 Verbindungen: fünf Router auf Abstand 1, 24 Endgeräte auf
    Abstand 2, dazu Querverbindungen in fester Pseudozufallsfolge. Bisher fand
    „Abstand 1“ keine Lücke und fiel auf eine ungeprüfte Stelle zurück, durch die eine
    Linie lief (Gegenlese Befund 2)."""

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    nodes += [{"role": "router", "depth": 1, "lqi": 150 + i} for i in range(5)]
    nodes += [{"role": "end_device", "depth": 2, "lqi": 40 + 7 * i} for i in range(24)]
    pairs = [(0, r) for r in range(1, 6)] + [(1 + i % 5, i) for i in range(6, 30)]
    k = 0
    while len(pairs) < 140:
        a, b = sorted(((7 * k + 3) % 30, (11 * k + 5) % 29))
        k += 1
        if a != b and (a, b) not in pairs:
            pairs.append((a, b))
    links = [{"source": a, "target": b, "lqi": 30 + (a * 31 + b * 17) % 200} for a, b in pairs]
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _nine_routers_net(parent: int = 3, other: int = 6, lqi: int = 40) -> ZigbeeTopology:
    """Kreuzreview Runde 7, Befund 1: Koordinator, neun Router auf Abstand 1, ein
    Endgerät (Nummer 11, LQI `lqi`) am Router mit Nummer `parent`, dazu eine Verbindung
    vom Router mit Nummer `other` zu ihm. In der Reihenfolge der Meldung (so auf `main`)
    läuft keine Linie durch ein fremdes Symbol; „schwache Zweige zuerst“ drehte die Router
    so, dass die Querverbindung durch einen fremden Router lief und `_bend` keine Kurve
    fand -- sie wurde gerade gezeichnet."""

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    nodes += [{"role": "router", "depth": 1, "lqi": 150} for _ in range(9)]
    nodes.append({"role": "end_device", "depth": 2, "lqi": lqi})
    links = [{"source": 0, "target": r, "lqi": 150} for r in range(1, 10)]
    links.append({"source": parent - 1, "target": 10, "lqi": lqi})
    links.append({"source": other - 1, "target": 10, "lqi": 30})
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _random_net(seed: int) -> ZigbeeTopology:
    """Festes Pseudozufallsnetz: 40 Geräte auf Abstand 0 bis 4 und ohne Pfad, Baum plus
    Querverbindungen auch über mehrere Ringe und ins Band. Solche Netze haben schon in der
    Reihenfolge der Meldung Linien durch fremde Symbole (`_bend` findet nicht für jede
    eine Kurve); geprüft wird nur, dass „schwache Zweige zuerst“ keine hinzufügt."""

    state = seed

    def draw(limit: int) -> int:
        nonlocal state
        state = (state * 1103515245 + 12345) % 2**31
        return (state >> 8) % limit

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    for _ in range(39):
        depth = None if draw(8) == 0 else 1 + draw(4)
        role = "router" if depth is not None and depth < 4 and draw(3) == 0 else "end_device"
        nodes.append({"role": role, "depth": depth, "lqi": 20 + draw(220)})
    pairs: set[tuple[int, int]] = set()
    for i, node in enumerate(nodes):
        if node["depth"]:
            inner = [j for j, n in enumerate(nodes) if n["depth"] == node["depth"] - 1]
            if inner:
                j = inner[draw(len(inner))]
                pairs.add((min(i, j), max(i, j)))
    while len(pairs) < 70:
        a, b = draw(40), draw(40)
        if a != b:
            pairs.add((min(a, b), max(a, b)))
    links = [
        {"source": a, "target": b, "lqi": 20 + (a * 7 + b * 13) % 220} for a, b in sorted(pairs)
    ]
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


NETS = {
    "neun-router": _nine_routers_net,
    # Hier hat schon die Reihenfolge der Meldung eine Linie durch Router 5, die
    # Reihenfolge „schwach zuerst“ keine.
    "neun-router-schwach": lambda: _nine_routers_net(parent=5, other=9),
    "klein": _small_net,
    "browser-30": _browser_net,
    "30-zwei-router": _many_net,
    "band-reihe": _band_row_net,
    "dicht-30-140": _dense_net,
}


def _points(link: PlacedLink) -> list[tuple[float, float]]:
    """The drawn line as points: straight, or a quadratic curve sampled finely."""

    a = (link.source.x, link.source.y)
    b = (link.target.x, link.target.y)
    control = getattr(link, "control", None)
    if control is None:
        steps = max(2, int(math.dist(a, b) // 2))
        return [(a[0] + (b[0] - a[0]) * k / steps, a[1] + (b[1] - a[1]) * k / steps)
                for k in range(steps + 1)]
    points = []
    for k in range(201):
        t = k / 200
        points.append((
            (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * control[0] + t * t * b[0],
            (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * control[1] + t * t * b[1],
        ))
    return points


def _distance(points: list[tuple[float, float]], centre: tuple[float, float]) -> float:
    """Smallest distance from `centre` to the polyline through `points`."""

    best = math.inf
    for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False):
        dx, dy = x2 - x1, y2 - y1
        length = dx * dx + dy * dy
        along = (centre[0] - x1) * dx + (centre[1] - y1) * dy
        t = 0.0 if length == 0 else max(0.0, min(1.0, along / length))
        best = min(best, math.hypot(centre[0] - (x1 + t * dx), centre[1] - (y1 + t * dy)))
    return best


def _label_box(text: str, x: float, y: float) -> tuple[float, float, float, float]:
    half = len(text) * LABEL_CHAR / 2 + LABEL_HALO
    return (x - half, y - 12 - LABEL_HALO, x + half, y + 3 + LABEL_HALO)


def _in_box(point: tuple[float, float], box: tuple[float, float, float, float]) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _box_distance(box: tuple[float, float, float, float], centre: tuple[float, float]) -> float:
    dx = max(box[0] - centre[0], 0, centre[0] - box[2])
    dy = max(box[1] - centre[1], 0, centre[1] - box[3])
    return math.hypot(dx, dy)


@pytest.fixture(params=sorted(NETS))
def view(request: pytest.FixtureRequest) -> TopologyView:
    return build_topology_view(NETS[request.param](), NOW)


def test_no_link_crosses_the_coordinator(view: TopologyView) -> None:
    (coordinator,) = [n for n in view.nodes if n.role == "coordinator"]
    centre = (coordinator.x, coordinator.y)
    for link in view.links:
        if coordinator in (link.source, link.target):
            continue
        gap = _distance(_points(link), centre)
        assert gap >= COORDINATOR_SYMBOL + RIM, (link.source.label, link.target.label, gap)


def test_no_link_crosses_a_foreign_node(view: TopologyView) -> None:
    for link in view.links:
        points = _points(link)
        for node in view.nodes:
            if node in (link.source, link.target) or node.role == "coordinator":
                continue
            gap = _distance(points, (node.x, node.y))
            assert gap >= NODE_SYMBOL, (link.source.label, link.target.label, node.label, gap)


def foreign_crossings(view: TopologyView) -> int:
    """How many drawn links of `view` pass through a symbol that is not one of their
    ends (see `_line_crosses`)."""

    position = {node.index: (node.x, node.y) for node in view.nodes}
    coordinators = {node.index for node in view.nodes if node.role == "coordinator"}
    grid = _Grid.of_points({i: (float(x), float(y)) for i, (x, y) in position.items()})
    return sum(
        _line_crosses(
            (link.source.index, link.target.index),
            (link.source.x, link.source.y), (link.target.x, link.target.y),
            link.control, position, grid, coordinators,
        )
        for link in view.links
    )


def _crossing_links(view: TopologyView) -> int:
    """How many drawn links pass through a symbol that is not one of their ends --
    counted here without any index or shortcut, every link against every symbol, as a
    check on `foreign_crossings`, the measure the layout itself uses."""

    count = 0
    for link in view.links:
        points = _points(link)
        for node in view.nodes:
            if node in (link.source, link.target):
                continue
            limit = COORDINATOR_SYMBOL + RIM if node.role == "coordinator" else NODE_SYMBOL
            if _distance(points, (node.x, node.y)) < limit:
                count += 1
                break
    return count


def _random_tree(seed: int, size: int = 307) -> ZigbeeTopology:
    """Festes Pseudozufallsnetz ohne Querverbindungen: jedes Gerät hängt an einem
    zufälligen Router (Abstand 1 bis 4), LQI zufällig, also auch schwache."""

    state = seed

    def draw(limit: int) -> int:
        nonlocal state
        state = (state * 1103515245 + 12345) % 2**31
        return (state >> 8) % limit

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    links: list[dict[str, Any]] = []
    routers = [0]
    for i in range(1, size):
        up = routers[draw(len(routers))]
        depth = nodes[up]["depth"] + 1
        role = "router" if depth < 4 and draw(4) == 0 else "end_device"
        lqi = 20 + draw(220)
        nodes.append({"role": role, "depth": depth, "lqi": lqi})
        links.append({"source": up, "target": i, "lqi": lqi})
        if role == "router":
            routers.append(i)
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


# Kreuzreview Runde 7, Wächter: Seed 22 nahm „schwach zuerst“ mit 15 statt 14 Linien
# durch fremde Symbole (7-39 durch den Koordinator), weil der Wächter anders zählte als
# gemessen; im Baum 72 (307 Geräte, nur Baumkanten) prüfte er die Schwelle nie (1 statt 0).
NO_REGRESSION = {
    **{f"zufall-{seed}": (lambda seed=seed: _random_net(seed)) for seed in range(1, 201)},
    "baum-307": lambda: _random_tree(72),
}


@pytest.mark.parametrize("name", sorted(NO_REGRESSION))
def test_weak_first_adds_no_line_through_a_foreign_symbol(name: str) -> None:
    """Kreuzreview Runde 7, Befund 1: „Schwache Zweige zuerst“ darf keine Linie durch
    ein fremdes Symbol hinzufügen, die es in der Reihenfolge der Meldung nicht gab --
    gemessen an der fertigen Zeichnung. Linien, die schon dort durch ein Symbol laufen
    (`_bend` findet keine freie Kurve), bestehen auch auf `main` und sind nicht
    Gegenstand dieser Prüfung."""

    report = NO_REGRESSION[name]()
    weak_first = foreign_crossings(build_topology_view(report, NOW))
    plain = foreign_crossings(build_topology_view(report, NOW, weak_first=False))
    assert weak_first <= plain, (weak_first, plain)


@pytest.mark.parametrize(
    "name", sorted(NETS) + ["zufall-1", "zufall-2", "zufall-3", "zufall-22", "zufall-37"],
)
def test_crossing_measure_matches_a_plain_count_on_the_drawing(name: str) -> None:
    """Der Wächter und der Test oben zählen mit `foreign_crossings`; hier wird dieses
    Maß gegen eine Zählung ohne Index und Abkürzung geprüft, Linie gegen Symbol, an
    beiden Reihenfolgen."""

    report = {**NETS, **NO_REGRESSION}[name]()
    for weak_first in (True, False):
        view = build_topology_view(report, NOW, weak_first=weak_first)
        assert foreign_crossings(view) == _crossing_links(view), (name, weak_first)


def test_ring_labels_sit_in_a_gap_clear_of_every_link(view: TopologyView) -> None:
    labelled = [ring for ring in view.rings if ring.radius]
    assert labelled
    for ring in labelled:
        box = _label_box(ring.label, ring.label_x, ring.label_y)
        for link in view.links:
            assert not any(_in_box(p, box) for p in _points(link)), (
                ring.label, link.source.label, link.target.label,
            )
        for node in view.nodes:
            assert _box_distance(box, (node.x, node.y)) >= NODE_SYMBOL, (ring.label, node.label)
        assert box[0] >= 0 and box[1] >= 0 and box[2] <= view.width and box[3] <= view.height
    boxes = [_label_box(ring.label, ring.label_x, ring.label_y) for ring in labelled]
    for k, box in enumerate(boxes):
        for other in boxes[k + 1:]:
            overlap = (box[0] < other[2] and other[0] < box[2]
                       and box[1] < other[3] and other[1] < box[3])
            assert not overlap, "Ringbeschriftungen überlappen"


def test_links_stay_in_the_drawing_and_off_the_band_caption(view: TopologyView) -> None:
    """Auch umgeleitete Linien bleiben im Diagramm und laufen nicht über „Ohne Pfad
    zum Koordinator“."""

    caption = None
    if view.no_path_band_y is not None:
        caption = _label_box("Ohne Pfad zum Koordinator", view.center_x, view.no_path_band_y + 18)
    for link in view.links:
        points = _points(link)
        assert all(0 <= x <= view.width and 0 <= y <= view.height for x, y in points), (
            link.source.label, link.target.label,
        )
        if caption is not None:
            assert not any(_in_box(p, caption) for p in points), (
                link.source.label, link.target.label,
            )


# Grad. Gefordert ist, dass keine Linie durch Koordinator, Elternlinie oder
# Ringbeschriftung läuft; das sichern Routing und die Tests oben. 180° hielt das schon
# geometrisch ein, machte das 30-Geräte-Netz aber 1172 px breit (abgeschnitten bei
# 1280 px, unten 500 px leer). 240° lassen ±60° um die Linie zurück zum Koordinator
# frei; Begründung beim Kommentar zu FAN_SLACK in fleet/ui_zigbee.py.
ROUTER_FAN = 240


def _tree_children(view: TopologyView) -> dict[int, list[PlacedNode]]:
    """Kinder je Gerät nach der Regel der Karte: Jedes Gerät hängt an seiner stärksten
    Verbindung einen Ring weiter innen (bei Gleichstand die kleinere Nummer)."""

    best: dict[int, tuple[int, int, PlacedNode]] = {}
    for link in view.links:
        for child, up in ((link.target, link.source), (link.source, link.target)):
            if child.depth is None or up.depth != child.depth - 1:
                continue
            key = (link.lqi, -up.index)
            if child.index not in best or key > best[child.index][:2]:
                best[child.index] = (*key, up)
    children: dict[int, list[PlacedNode]] = {}
    for node in view.nodes:
        if node.index in best:
            children.setdefault(best[node.index][2].index, []).append(node)
    return children


def test_children_fan_out_at_most_240_degrees_seen_from_their_router(
    view: TopologyView,
) -> None:
    """Gemessen am Router, nicht am Koordinator (Gegenlese Befund 3): Vom Koordinator aus
    belegten 28 Kinder höchstens 300°, vom Router aus aber rund 308°, der Fächer lief
    zurück über Koordinator und Elternlinie. Jedes Kind liegt höchstens 120° neben der
    Richtung Koordinator→Router, also mindestens 60° neben der Linie zurück zum
    Koordinator, der Fächer in höchstens 240°."""

    by_index = {node.index: node for node in view.nodes}
    centre = (view.center_x, view.center_y)
    fans = 0
    for parent_index, kids in _tree_children(view).items():
        router = by_index[parent_index]
        if router.role == "coordinator":
            continue
        outward = math.atan2(router.y - centre[1], router.x - centre[0])
        turns = []
        for child in kids:
            angle = math.atan2(child.y - router.y, child.x - router.x)
            turn = math.degrees((angle - outward + math.pi) % (2 * math.pi) - math.pi)
            assert abs(turn) <= ROUTER_FAN / 2 + 0.5, (router.label, child.label, turn)
            turns.append(turn)
        assert max(turns) - min(turns) <= ROUTER_FAN + 1, (router.label, turns)
        fans += 1
    if any(node.depth == 2 for node in view.nodes):
        assert fans, "kein Router mit Kindern geprüft"


def test_wide_fan_is_measured_at_the_router() -> None:
    """Das 30-Geräte-Netz des Browsertests: 27 Kinder an einem Router. Vom Router aus
    gemessen nutzen sie auch Platz unterhalb der Tangente (mehr als 180°, sonst wird das
    Netz unnötig breit), aber nicht mehr als 240°."""

    view = build_topology_view(_browser_net(), NOW)
    (router,) = [n for n in view.nodes if n.role == "router"]
    angles = sorted(
        math.degrees(math.atan2(child.y - router.y, child.x - router.x)) % 360
        for child in _tree_children(view)[router.index]
    )
    assert len(angles) == 27
    gaps = [(b - a) % 360 for a, b in zip(angles, angles[1:] + angles[:1], strict=True)]
    span = 360 - max(gaps)
    assert 180 < span <= ROUTER_FAN + 1, span


def test_ring_labels_are_drawn_above_the_links() -> None:
    template = (ROOT / "fleet/templates/ui/_zigbee_topology.html").read_text()
    chart = template[template.index('<svg class="zigbee-topology"'):]
    chart = chart[:chart.index("</svg>")]
    assert chart.rindex("zigbee-link") < chart.index("zigbee-ring-label"), (
        "Ringbeschriftungen müssen nach den Linien stehen, sonst überdecken Linien sie"
    )
    assert re.search(r"\.zigbee-ring-label\{[^}]*paint-order:stroke",
                     (ROOT / "fleet/static/ui/fleet-ui.css").read_text())


def _limit_net() -> ZigbeeTopology:
    """Ein dichter, zulässiger Bericht am Protokolllimit: `MAX_NODES` Geräte (20 Router
    auf Abstand 1, 100 auf Abstand 2, Endgeräte auf Abstand 3, 30 ohne Pfad) und
    `MAX_LINKS` Verbindungen, über den Baum hinaus quer durchs Netz in fester
    Pseudozufallsfolge."""

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    nodes += [{"role": "router", "depth": 1, "lqi": 120 + i} for i in range(20)]
    nodes += [{"role": "router", "depth": 2, "lqi": 60 + i} for i in range(100)]
    end_devices = MAX_NODES - len(nodes) - 30
    nodes += [{"role": "end_device", "depth": 3, "lqi": 20 + i % 200} for i in range(end_devices)]
    nodes += [{"role": "end_device", "depth": None, "lqi": None} for _ in range(30)]
    pairs: set[tuple[int, int]] = set()
    for i, node in enumerate(nodes):
        if node["depth"] == 1:
            pairs.add((0, i))
        elif node["depth"] == 2:
            pairs.add((1 + i % 20, i))
        elif node["depth"] == 3:
            pairs.add((21 + i % 100, i))
    state = 12345
    while len(pairs) < MAX_LINKS:
        state = (state * 1103515245 + 12345) % 2**31
        a, b = state % MAX_NODES, (state >> 9) % MAX_NODES
        if a != b:
            pairs.add((min(a, b), max(a, b)))
    links = [
        {"source": a, "target": b, "lqi": (a * 7 + b * 13) % 256} for a, b in sorted(pairs)
    ]
    return ZigbeeTopology.model_validate(
        {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
    )


def _python_calls[T](work: Callable[[], T]) -> tuple[T, int]:
    """Runs `work` and counts the Python function calls it makes in this thread."""

    calls = 0

    def count(_frame: object, event: str, _arg: object) -> None:
        nonlocal calls
        if event == "call":
            calls += 1

    previous = sys.getprofile()
    sys.setprofile(count)
    try:
        return work(), calls
    finally:
        sys.setprofile(previous)


def test_dense_report_at_the_protocol_limit_is_laid_out_with_bounded_work() -> None:
    """A permitted report at the protocol limit once took more than eight seconds to lay
    out. The guard counts the work (Python calls) instead of seconds: the same layout
    took 3 to 12 s on CI runners, so any time limit failed without a change in the code.
    The count is the same on every machine: 4.6 million now, 17.8 million before the fix."""

    report = _limit_net()
    assert len(report.nodes) == MAX_NODES and len(report.links) == MAX_LINKS
    assert len(report.model_dump_json().encode()) <= MAX_REPORT_BYTES  # permitted
    view, calls = _python_calls(lambda: build_topology_view(report, NOW))
    assert len(view.nodes) == MAX_NODES
    assert calls < 9_000_000, f"{calls:,} Python calls"


# Höchste leere Waagerechte im Diagramm: zwei Ringabstände (2 × 52 px). Weniger ist
# Abstand zwischen Ringen und Rand, mehr ist eine Leerfläche, die man scrollen muss,
# ohne dass dort etwas steht. Vorher im 30-Geräte-Netz 245 px, ein Viertel der Höhe:
# der untere Teil von Ring 2, in dem kein Gerät liegt (Abnahme Runde 6, Befund 4).
EMPTY_STRIP = 2 * 52


def _largest_empty_strip(view: TopologyView) -> tuple[float, float, float]:
    """Höhe, Ober- und Unterkante des höchsten waagerechten Streifens, in dem weder ein
    Symbol noch eine Beschriftung steht. Ringe zählen nicht: ein Bogen ohne Gerät
    daran ist genau die Leerfläche."""

    taken = []
    for node in view.nodes:
        taken.append((node.y - NODE_SYMBOL, node.y + NODE_SYMBOL))
        if node.weak:
            taken.append((node.y + node.label_dy - 12, node.y + node.label_dy + 3))
    for ring in view.rings:
        if ring.radius:
            box = _label_box(ring.label, ring.label_x, ring.label_y)
            taken.append((box[1], box[3]))
    if view.no_path_band_y is not None:
        taken.append((view.no_path_band_y, view.no_path_band_y + 21))
    gaps = []
    reach = 0.0
    for top, bottom in sorted(taken):
        if top > reach:
            gaps.append((top - reach, reach, top))
        reach = max(reach, bottom)
    gaps.append((view.height - reach, reach, float(view.height)))
    return max(gaps)


def test_no_large_empty_strip_in_the_drawing(view: TopologyView) -> None:
    """Abnahme Runde 6, Befund 4: Hängen alle Geräte an einem Router oben, bleibt der
    untere Teil des äußeren Rings leer; die Zeichnung endet dann unter dem tiefsten
    Gerät, statt den ganzen Kreis zu zeigen. Gilt für jedes Netz, auch die kleinen."""

    height, top, bottom = _largest_empty_strip(view)
    assert height <= EMPTY_STRIP, (height, top, bottom, view.height)


def test_weak_devices_sit_in_the_middle_of_their_routers_fan(view: TopologyView) -> None:
    """Abnahme Runde 6, Befund 4: Gerät 3 (LQI 40) lag als erstes Kind links außen im
    Fächer und auf 390 px außerhalb des sichtbaren Ausschnitts. Schwache Kinder stehen
    jetzt als zusammenhängender Block in der Mitte des Fächers ihres Routers (gleich
    viele andere links wie rechts, höchstens eins Unterschied)."""

    by_index = {node.index: node for node in view.nodes}
    centre = (view.center_x, view.center_y)
    for parent_index, kids in _tree_children(view).items():
        router = by_index[parent_index]
        if router.role == "coordinator" or not any(kid.weak for kid in kids):
            continue
        outward = math.atan2(router.y - centre[1], router.x - centre[0])

        def turn(kid: PlacedNode, router: PlacedNode = router, outward: float = outward) -> float:
            angle = math.atan2(kid.y - router.y, kid.x - router.x)
            return (angle - outward + math.pi) % (2 * math.pi) - math.pi

        row = [kid.weak for kid in sorted(kids, key=turn)]
        first, last = row.index(True), len(row) - 1 - row[::-1].index(True)
        assert all(row[first:last + 1]), (router.label, row)
        assert abs(first - (len(row) - 1 - last)) <= 1, (router.label, row)


def test_weak_device_of_the_browser_net_is_on_top_above_the_coordinator() -> None:
    view = build_topology_view(_browser_net(), NOW)
    (weak,) = [n for n in view.nodes if n.weak and not n.no_path]
    (band,) = [n for n in view.nodes if n.no_path]
    assert weak.y == min(n.y for n in view.nodes)
    assert abs(weak.x - view.center_x) <= 1 and abs(band.x - view.center_x) <= 1


def test_branch_with_the_weak_device_goes_on_top_whatever_its_place_in_the_report() -> None:
    """Kreuzreview Runde 7, Nit 4: Bisher hing das schwache Gerät in jedem Testnetz am
    ersten Router der Meldung, oben stand es also auch ohne Umsortieren der Zweige. Hier
    hängt es am dritten von drei Routern; sein Zweig muss trotzdem oben stehen, und es
    selbst oben in der Mitte über dem Koordinator."""

    nodes: list[dict[str, Any]] = [{"role": "coordinator", "depth": 0, "lqi": None}]
    nodes += [{"role": "router", "depth": 1, "lqi": 180} for _ in range(3)]
    links = [{"source": 0, "target": r, "lqi": 180} for r in (1, 2, 3)]
    for router, lqi in ((1, 150), (1, 160), (2, 150), (2, 160), (3, 40)):
        links.append({"source": router, "target": len(nodes), "lqi": lqi})
        nodes.append({"role": "end_device", "depth": 2, "lqi": lqi})
    view = build_topology_view(
        ZigbeeTopology.model_validate(
            {"taken_at": NOW.isoformat(), "nodes": nodes, "links": links}
        ),
        NOW,
    )
    (weak,) = [n for n in view.nodes if n.weak]
    routers = [n for n in view.nodes if n.role == "router"]
    (top_router,) = [r for r in routers if r.y == min(n.y for n in routers)]
    assert any(
        {link.source.index, link.target.index} == {top_router.index, weak.index}
        for link in view.links
    ), top_router.label
    assert weak.y == min(n.y for n in view.nodes)
    assert abs(weak.x - view.center_x) <= 1
