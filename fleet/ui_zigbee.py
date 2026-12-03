"""Presentation of the anonymous Zigbee graph shared by overview and detail.

The drawing puts the coordinator in the middle and every other device on the
ring of its distance (`depth`) to it, turned towards the devices it is linked to
on inner rings. Devices without a path have no distance; they sit in a labelled
band below the rings. Like thermoctl, a device counts as weak when its LQI is below
`WEAK_BELOW` **or** when the map shows no path to the coordinator.

The diagram keeps its natural size (the page wraps it in a horizontally
scrollable area), so its text never shrinks on a narrow screen.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import atan2, cos, pi, sin

from fleet.ui_format import format_local_datetime
from fleet.ui_house import _relative_duration
from protocol.zigbee_topology import GOOD_FROM, WEAK_BELOW, TopologyNode, ZigbeeTopology

STALE_AFTER = timedelta(hours=2)
ROLE_LABELS = {"coordinator": "Koordinator", "router": "Router", "end_device": "Endgerät"}

# Geometry in CSS px (the SVG is drawn 1:1). RING_GAP between two rings, NODE_SPACING
# along a ring between two neighbours, MARGIN around the outermost ring for labels.
RING_GAP = 52
NODE_SPACING = 56
MARGIN = 42
BAND_PADDING = 24
BAND_ROW = 64


def classify_lqi(lqi: int) -> str:
    if lqi < WEAK_BELOW:
        return "weak"
    return "borderline" if lqi < GOOD_FROM else "good"


def node_is_weak(node: TopologyNode) -> bool:
    """thermoctl's rule: weak LQI or no path to the coordinator."""

    if node.role == "coordinator":
        return False
    return node.depth is None or (node.lqi is not None and node.lqi < WEAK_BELOW)


@dataclass(frozen=True)
class WeakSummary:
    weak: int  # devices below the LQI limit or without a path
    devices: int  # every device except the coordinator
    no_path: int


def weak_summary(report: ZigbeeTopology) -> WeakSummary:
    devices = [node for node in report.nodes if node.role != "coordinator"]
    return WeakSummary(
        weak=sum(node_is_weak(node) for node in devices),
        devices=len(devices),
        no_path=sum(node.depth is None for node in devices),
    )


@dataclass(frozen=True)
class PlacedNode:
    index: int
    role: str
    label: str
    depth: int | None
    lqi: int | None
    quality: str
    x: int
    y: int
    weak: bool = False
    no_path: bool = False


@dataclass(frozen=True)
class PlacedLink:
    source: PlacedNode
    target: PlacedNode
    lqi: int
    quality: str


@dataclass(frozen=True)
class Ring:
    depth: int
    radius: int  # 0: the coordinator in the middle, no ring is drawn
    label: str
    label_x: int = 0  # in the widest gap between the ring's devices
    label_y: int = 0


@dataclass(frozen=True)
class TopologyView:
    nodes: list[PlacedNode]
    links: list[PlacedLink]
    width: int
    height: int
    taken_at: datetime
    stale: bool
    repeater_hint: bool
    center_x: int = 0
    center_y: int = 0
    rings: tuple[Ring, ...] = ()
    no_path_band_y: int | None = None  # top of the band for devices without a path
    taken_at_text: str = ""
    age_text: str = ""
    weak_count: int = 0
    device_count: int = 0
    no_path_count: int = 0


def _ring_radii(layers: dict[int, list[int]]) -> dict[int, int]:
    radii: dict[int, int] = {}
    previous = 0
    for depth in sorted(layers):
        count = len(layers[depth])
        if depth == 0 and count == 1:
            radii[depth] = 0
            continue
        needed = count * NODE_SPACING / (2 * pi) if count > 1 else 0
        radius = max(previous + RING_GAP, round(needed + 0.5))
        radii[depth] = radius
        previous = radius
    return radii


def _circular_mean(values: list[float]) -> float:
    return atan2(sum(sin(v) for v in values), sum(cos(v) for v in values))


def _ring_angles(
    ids: list[int],
    neighbours: dict[int, list[int]],
    placed: dict[int, float],
    centered: set[int],
) -> dict[int, float]:
    """Evenly spaced angles on one ring, each device turned towards the devices it
    is linked to on inner rings, so a link does not cut across the drawing."""

    preferred: dict[int, float] = {}
    for i in ids:
        inner = [placed[j] for j in neighbours[i] if j in placed and j not in centered]
        if inner:
            preferred[i] = _circular_mean(inner)
    default = -pi / 2
    order = sorted(ids, key=lambda i: (preferred.get(i, default) - default) % (2 * pi))
    step = 2 * pi / len(order)
    if preferred:
        base = _circular_mean(
            [preferred[i] - k * step for k, i in enumerate(order) if i in preferred]
        )
    else:
        base = default
    return {i: base + k * step for k, i in enumerate(order)}


def _label_angle(angles: list[float]) -> float:
    """Middle of the widest gap between the devices of a ring, for the ring's label."""

    ordered = sorted(a % (2 * pi) for a in angles)
    gaps = [
        (ordered[(k + 1) % len(ordered)] - a) % (2 * pi) or 2 * pi
        for k, a in enumerate(ordered)
    ]
    widest = max(range(len(gaps)), key=lambda k: gaps[k])
    return ordered[widest] + gaps[widest] / 2


def build_topology_view(report: ZigbeeTopology, now: datetime) -> TopologyView:
    layers: dict[int | None, list[int]] = defaultdict(list)
    for i, node in enumerate(report.nodes):
        layers[node.depth].append(i)
    # Rings only for a known distance; devices without a path sit in a band below.
    ordered = sorted(d for d in layers if d is not None)
    no_path_ids = layers.get(None, [])
    radii = _ring_radii({depth: layers[depth] for depth in ordered})
    outer = max(radii.values(), default=0)
    diameter = 2 * (outer + MARGIN)
    width = max(diameter, min(len(no_path_ids), 6) * NODE_SPACING + 2 * BAND_PADDING)
    center_x, center_y = width // 2, outer + MARGIN
    neighbours: dict[int, list[int]] = defaultdict(list)
    for link in report.links:
        neighbours[link.source].append(link.target)
        neighbours[link.target].append(link.source)
    angles: dict[int, float] = {}
    label_angles: dict[int, float] = {}
    centered = {i for depth in ordered if radii[depth] == 0 for i in layers[depth]}
    for depth in ordered:
        angles.update(_ring_angles(layers[depth], neighbours, angles, centered))
        label_angles[depth] = _label_angle([angles[i] for i in layers[depth]])
    positions = {
        i: (
            round(center_x + radii[depth] * cos(angles[i])),
            round(center_y + radii[depth] * sin(angles[i])),
        )
        for depth in ordered
        for i in layers[depth]
    }
    band_y = None
    height = diameter if ordered else 0
    if no_path_ids:
        band_y = height
        per_row = max(1, (width - 2 * BAND_PADDING) // NODE_SPACING)
        for k, i in enumerate(no_path_ids):
            row, column = divmod(k, per_row)
            in_row = min(per_row, len(no_path_ids) - row * per_row)
            left = center_x - (in_row - 1) * NODE_SPACING / 2
            positions[i] = (round(left + column * NODE_SPACING), band_y + 50 + row * BAND_ROW)
        height = band_y + 50 + (len(no_path_ids) - 1) // per_row * BAND_ROW + 44
    placed: dict[int, PlacedNode] = {}
    for i, node in enumerate(report.nodes):
        weak = node_is_weak(node)
        if node.lqi is not None:
            quality = classify_lqi(node.lqi)
        else:
            quality = "weak" if weak else "unknown"
        placed[i] = PlacedNode(
            index=i + 1,
            role=node.role,
            label=f"{ROLE_LABELS[node.role]} {i + 1}",
            depth=node.depth,
            lqi=node.lqi,
            quality=quality,
            x=positions[i][0],
            y=positions[i][1],
            weak=weak,
            no_path=node.role != "coordinator" and node.depth is None,
        )
    rings = tuple(
        Ring(
            depth,
            radii[depth],
            f"Abstand {depth}",
            round(center_x + radii[depth] * cos(label_angles[depth])),
            round(center_y + radii[depth] * sin(label_angles[depth])) + 4,
        )
        for depth in ordered
    )
    summary = weak_summary(report)
    return TopologyView(
        nodes=[placed[i] for depth in ordered for i in layers[depth]]
        + [placed[i] for i in no_path_ids],
        links=[
            PlacedLink(placed[link.source], placed[link.target], link.lqi, classify_lqi(link.lqi))
            for link in report.links
        ],
        width=width if report.nodes else 0,
        height=height,
        taken_at=report.taken_at.astimezone(UTC),
        stale=now - report.taken_at > STALE_AFTER,
        repeater_hint=any(link.lqi < WEAK_BELOW for link in report.links),
        center_x=center_x,
        center_y=center_y,
        rings=rings,
        no_path_band_y=band_y,
        taken_at_text=format_local_datetime(report.taken_at),
        age_text=f"vor {_relative_duration(now, report.taken_at)}",
        weak_count=summary.weak,
        device_count=summary.devices,
        no_path_count=summary.no_path,
    )
