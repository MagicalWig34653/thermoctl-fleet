"""Presentation of the anonymous Zigbee graph shared by overview and detail."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from protocol.zigbee_topology import GOOD_FROM, WEAK_BELOW, ZigbeeTopology

STALE_AFTER = timedelta(hours=2)
ROLE_LABELS = {"coordinator": "Koordinator", "router": "Router", "end_device": "Endgerät"}


def classify_lqi(lqi: int) -> str:
    if lqi < WEAK_BELOW:
        return "weak"
    return "borderline" if lqi < GOOD_FROM else "good"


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


@dataclass(frozen=True)
class PlacedLink:
    source: PlacedNode
    target: PlacedNode
    lqi: int
    quality: str


@dataclass(frozen=True)
class TopologyView:
    nodes: list[PlacedNode]
    links: list[PlacedLink]
    width: int
    height: int
    taken_at: datetime
    stale: bool
    repeater_hint: bool


def build_topology_view(report: ZigbeeTopology, now: datetime) -> TopologyView:
    layers: dict[int | None, list[int]] = defaultdict(list)
    for i, node in enumerate(report.nodes):
        layers[node.depth].append(i)
    ordered = sorted(layers, key=lambda depth: (depth is None, depth or 0))
    width = 480
    y = 35
    placed = {}
    per_row = 8
    for depth in ordered:
        ids = layers[depth]
        for offset in range(0, len(ids), per_row):
            row = ids[offset : offset + per_row]
            for col, i in enumerate(row):
                node = report.nodes[i]
                label = f"{ROLE_LABELS[node.role]} {i + 1}"
                placed[i] = PlacedNode(
                    i + 1,
                    node.role,
                    label,
                    node.depth,
                    node.lqi,
                    classify_lqi(node.lqi) if node.lqi is not None else "unknown",
                    (col + 1) * width // (len(row) + 1),
                    y,
                )
            y += 72
    return TopologyView(
        nodes=[placed[i] for depth in ordered for i in layers[depth]],
        links=[
            PlacedLink(placed[link.source], placed[link.target], link.lqi, classify_lqi(link.lqi))
            for link in report.links
        ],
        width=width,
        height=y - 24 if placed else 0,
        taken_at=report.taken_at.astimezone(UTC),
        stale=now - report.taken_at > STALE_AFTER,
        repeater_hint=any(link.lqi < WEAK_BELOW for link in report.links),
    )
