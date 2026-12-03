"""Geometrie der Zigbee-Netzkarte (Karte 1E9E3185, Abnahme Runde 4, Punkt 1).

Bei 30 Geräten liefen die Linien vom Router oben zu Geräten unten quer durch das
Koordinator-Symbol und über die Beschriftung „Abstand 1“. Geprüft wird hier am
Python-Layoutmodell, unabhängig von dessen eigener Rechnung:

- keine Verbindung (außer denen des Koordinators selbst) schneidet das
  Koordinator-Symbol samt kleinem Rand,
- keine Verbindung schneidet ein fremdes Knotensymbol,
- keine Verbindung schneidet eine Ringbeschriftung, und die Beschriftung steht
  in einer Lücke zwischen den Symbolen,

für das kleine Netz und das 30-Geräte-Netz, jeweils mit Verbindungen, die nicht
zum Baum gehören (Router untereinander, Gerät mit zwei Routern).
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fleet.ui_zigbee import PlacedLink, TopologyView, build_topology_view
from protocol.zigbee_topology import ZigbeeTopology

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


NETS = {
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


def test_children_stay_within_300_degrees_around_their_router() -> None:
    view = build_topology_view(_browser_net(), NOW)
    (router,) = [n for n in view.nodes if n.role == "router"]
    centre = (view.center_x, view.center_y)
    own = math.atan2(router.y - centre[1], router.x - centre[0])
    for link in view.links:
        if link.source is router and link.target.depth == 2:
            child = link.target
            angle = math.atan2(child.y - centre[1], child.x - centre[0])
            turn = abs((angle - own + math.pi) % (2 * math.pi) - math.pi)
            assert math.degrees(turn) <= 150 + 1e-6, (child.label, math.degrees(turn))


def test_ring_labels_are_drawn_above_the_links() -> None:
    template = (ROOT / "fleet/templates/ui/_zigbee_topology.html").read_text()
    chart = template[template.index('<svg class="zigbee-topology"'):]
    chart = chart[:chart.index("</svg>")]
    assert chart.rindex("zigbee-link") < chart.index("zigbee-ring-label"), (
        "Ringbeschriftungen müssen nach den Linien stehen, sonst überdecken Linien sie"
    )
    assert re.search(r"\.zigbee-ring-label\{[^}]*paint-order:stroke",
                     (ROOT / "fleet/static/ui/fleet-ui.css").read_text())
