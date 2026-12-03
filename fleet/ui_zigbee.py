"""Presentation of the anonymous Zigbee graph shared by overview and detail.

The drawing puts the coordinator in the middle and every other device on the
ring of its distance (`depth`) to it, as a radial tree like thermoctl's map: each
device hangs below its strongest link one ring further in, and the children of a
router fan out in at most 180 degrees seen from the router. The rings grow until no tree link
crosses the coordinator or another symbol; a link outside the tree whose straight
line would, bows round them. Ring labels go where no line crosses them, beside their
ring or, in a net too dense for that, above the rings. Devices
without a path have no distance; they sit in a labelled band below the rings, placed
before any line is routed, so links in and to the band avoid their symbols too.
Like thermoctl, a device counts as weak when its LQI is below `WEAK_BELOW` **or**
when the map shows no path to the coordinator.

The diagram keeps its natural size (the page wraps it in a horizontally
scrollable area), so its text never shrinks on a narrow screen.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import atan2, ceil, cos, hypot, pi, sin

from fleet.ui_format import format_local_datetime
from fleet.ui_house import _relative_duration
from protocol.zigbee_topology import GOOD_FROM, WEAK_BELOW, TopologyNode, ZigbeeTopology

STALE_AFTER = timedelta(hours=2)
ROLE_LABELS = {"coordinator": "Koordinator", "router": "Router", "end_device": "Endgerät"}

# Geometry in CSS px (the SVG is drawn 1:1). RING_GAP between two rings, NODE_SPACING
# along a ring between two neighbours, MARGIN around the outermost ring for labels.
RING_GAP = 52
FIRST_RING = 84  # room for "Abstand 1" between the coordinator and its ring
NODE_SPACING = 56
MARGIN = 50
BAND_PADDING = 24
BAND_ROW = 64
# The children of a router fan out in at most 180 degrees *seen from the router*: every
# child lies in front of the tangent through the router, at least FAN_SLACK beyond it.
# Why 180: within that half-plane every line to a child runs away from the coordinator
# (its distance to the middle only grows), so a fan can never curl back over the
# coordinator or the router's own line to its parent, at any ring radius -- the
# earlier 300 degrees, measured at the coordinator, left about 308 at the router.
# Anything wider points some child line back towards the middle; anything narrower
# only makes the rings larger without keeping a line off anything more.
FAN_SLACK = 4
# Links keep COORDINATOR_CLEARANCE from the coordinator's centre (symbol 17 plus a
# margin) and NODE_CLEARANCE from any other symbol (dashed weak ring 20).
COORDINATOR_CLEARANCE = 30
NODE_CLEARANCE = 24
GROW = 1.06
MAX_GROW_STEPS = 40
LABEL_CHAR = 7.2  # 12 px text, generous per character
LABEL_HALO = 3
# Off the ring when it has no gap, nearest first; 34 keeps clear of the symbols beside it.
LABEL_OFFSETS = (0, 12, -12, 24, -24, 34, -34)
LABEL_STEPS = 360
LABEL_ROW = 22  # a ring label without any free place near its ring: stacked above the rings
BAND_CAPTION = "Ohne Pfad zum Koordinator"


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
    # The "LQI 40"/"Kein Pfad" label goes on the outer side, away from the link inwards.
    label_dy: int = 34


@dataclass(frozen=True)
class PlacedLink:
    source: PlacedNode
    target: PlacedNode
    lqi: int
    quality: str
    # Links outside the tree whose straight line would cross a symbol bow round it.
    control: tuple[int, int] | None = None

    @property
    def path(self) -> str:
        start = f"M{self.source.x} {self.source.y}"
        if self.control is None:
            return f"{start} L{self.target.x} {self.target.y}"
        return f"{start} Q{self.control[0]} {self.control[1]} {self.target.x} {self.target.y}"


@dataclass(frozen=True)
class Ring:
    depth: int
    radius: int  # 0: the coordinator in the middle, no ring is drawn
    label: str
    label_x: int = 0  # on the ring, where no line crosses and no symbol covers it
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


Point = tuple[float, float]
TAU = 2 * pi


def _ring_radii(layers: dict[int, list[int]]) -> dict[int, int]:
    """First estimate per ring from the number of devices; the final radius follows
    from the angles the tree gives them (`_radii`)."""

    radii: dict[int, int] = {}
    previous = 0
    for depth in sorted(layers):
        count = len(layers[depth])
        if depth == 0 and count == 1:
            radii[depth] = 0
            continue
        needed = count * NODE_SPACING / (2 * pi) if count > 1 else 0
        radius = max(previous + RING_GAP if previous else FIRST_RING, round(needed + 0.5))
        radii[depth] = radius
        previous = radius
    return radii


def _parents(report: ZigbeeTopology) -> tuple[dict[int, int | None], set[tuple[int, int]]]:
    """Each device hangs below its strongest linked device one ring further in, like
    thermoctl's map. Returns the parent per device and the tree links (as sorted pairs)."""

    strength: dict[int, dict[int, int]] = defaultdict(dict)
    for link in report.links:
        for a, b in ((link.source, link.target), (link.target, link.source)):
            strength[a][b] = max(strength[a].get(b, 0), link.lqi)
    parent: dict[int, int | None] = {}
    tree: set[tuple[int, int]] = set()
    for i, node in enumerate(report.nodes):
        if not node.depth:
            continue
        inner = [j for j in strength[i] if report.nodes[j].depth == node.depth - 1]
        best = max(inner, key=lambda j: (strength[i][j], -j)) if inner else None
        parent[i] = best
        if best is not None:
            tree.add((min(i, best), max(i, best)))
    return parent, tree


def _fan_wedge(length: float, inner: float) -> float:
    """Angle round the middle for children needing `length` px along their ring below a
    router on radius `inner`: the wedge for which the ring is smallest that both gives
    them that room (radius >= length / wedge) and keeps them in front of the router's
    tangent (radius >= inner / cos(wedge / 2), see `_radii`). Bisection; always < pi."""

    low, high = 0.0, pi
    for _ in range(40):
        wedge = (low + high) / 2
        if length * cos(wedge / 2) > inner * wedge:
            low = wedge
        else:
            high = wedge
    return low


def _tree_angles(
    members: dict[int, list[int]],
    centre: int | None,
    parent: dict[int, int | None],
    estimate: dict[int, int],
) -> dict[int, float]:
    """Radial tree: every device gets an angular slot in proportion to the devices
    hanging below it, and its children share a wedge round the middle inside that slot,
    narrow enough to stay within 180 degrees seen from the router (`_fan_wedge`)."""

    depth_of = {i: depth for depth, ids in members.items() for i in ids}
    children: dict[int, list[int]] = defaultdict(list)
    roots: list[int] = []
    for depth in sorted(members):
        for i in members[depth]:
            if i == centre:
                continue
            up = parent.get(i)
            if up is None or up == centre:
                roots.append(i)
            else:
                children[up].append(i)
    weight: dict[int, int] = {}
    for i in sorted(depth_of, key=lambda i: -depth_of[i]):
        weight[i] = max(1, sum(weight[c] for c in children[i]))
    angle: dict[int, float] = {}
    slot: dict[int, float] = {}

    def share(ids: list[int], middle: float, wedge: float) -> None:
        total = sum(weight[i] for i in ids)
        at = middle - wedge / 2
        for i in ids:
            slot[i] = wedge * weight[i] / total
            angle[i] = at + slot[i] / 2
            at += slot[i]

    if roots:
        first = TAU * weight[roots[0]] / sum(weight[i] for i in roots)
        share(roots, -pi / 2 - first / 2 + pi, TAU)  # the first device sits on top
    queue = list(roots)
    while queue:
        i = queue.pop(0)
        kids = children[i]
        if not kids:
            continue
        ring = estimate.get(depth_of[kids[0]], RING_GAP) or RING_GAP
        needed = weight[i] * NODE_SPACING * 1.25 / ring
        fan = _fan_wedge(weight[i] * NODE_SPACING, estimate.get(depth_of[i], RING_GAP))
        share(kids, angle[i], min(slot[i], needed, fan))
        queue.extend(kids)
    if centre is not None:
        angle[centre] = 0.0
    return angle


def _radii(
    members: dict[int, list[int]],
    centre: int | None,
    angle: dict[int, float],
    parent: dict[int, int | None],
) -> dict[int, float]:
    """Smallest radius per ring that keeps neighbours `NODE_SPACING` apart and every
    child at least `FAN_SLACK` in front of its router's tangent (radius * cos(turn)
    >= router radius + slack): its fan then spans at most 180 degrees at the router.
    Growing all rings by one factor later keeps that."""

    radii: dict[int, float] = {}
    previous = 0.0
    for depth in sorted(members):
        ids = members[depth]
        if ids == [centre]:
            radii[depth] = 0.0
            continue
        needed = previous + RING_GAP if previous else FIRST_RING
        ordered = sorted(angle[i] % TAU for i in ids)
        if len(ordered) > 1:
            gap = min(
                (ordered[(k + 1) % len(ordered)] - a) % TAU or TAU for k, a in enumerate(ordered)
            )
            if gap < pi:
                needed = max(needed, NODE_SPACING / (2 * sin(max(gap, 1e-3) / 2)))
        for i in ids:
            up = parent.get(i)
            if up is None or up == centre:
                continue
            turn = abs((angle[i] - angle[up] + pi) % TAU - pi)
            needed = max(needed, (previous + FAN_SLACK) / max(cos(turn), 0.05))
        radii[depth] = float(ceil(needed))
        previous = radii[depth]
    return radii


def _distance(points: list[Point], centre: Point) -> float:
    best = float("inf")
    for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False):
        dx, dy = x2 - x1, y2 - y1
        length = dx * dx + dy * dy
        along = (centre[0] - x1) * dx + (centre[1] - y1) * dy
        t = 0.0 if not length else max(0.0, min(1.0, along / length))
        best = min(best, hypot(centre[0] - x1 - t * dx, centre[1] - y1 - t * dy))
    return best


def _curve(a: Point, control: Point, b: Point) -> list[Point]:
    return [
        (
            (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * control[0] + t * t * b[0],
            (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * control[1] + t * t * b[1],
        )
        for t in (k / 32 for k in range(33))
    ]


Box = tuple[float, float, float, float]  # left, top, right, bottom


def _clear(
    points: list[Point],
    ends: tuple[int, int],
    position: dict[int, Point],
    centre: int | None,
    boxes: tuple[Box, ...] = (),
) -> bool:
    """A line keeps `COORDINATOR_CLEARANCE` from the coordinator (unless it is one of
    its own), `NODE_CLEARANCE` from every other device's symbol -- on the rings and in
    the band alike -- and stays off the given text boxes."""

    for j, spot in position.items():
        if j in ends:
            continue
        limit = COORDINATOR_CLEARANCE if j == centre else NODE_CLEARANCE
        if _distance(points, spot) < limit:
            return False
    return not any(_hits_box(points, box) for box in boxes)


def _inside(points: list[Point], bounds: Box) -> bool:
    left, top, right, bottom = bounds
    return all(left <= x <= right and top <= y <= bottom for x, y in points)


def _bend(
    a: int,
    b: int,
    position: dict[int, Point],
    centre: int | None,
    outer: float,
    bounds: Box,
    boxes: tuple[Box, ...] = (),
) -> Point | None:
    """Control point of a gentle curve for a link whose straight line would cross a
    symbol: round the middle between the rings, or sideways off the straight line (a
    row of the band), whichever bows least; the curve stays inside `bounds`."""

    (ax, ay), (bx, by) = position[a], position[b]
    mx, my = (ax + bx) / 2, (ay + by) / 2
    middle = atan2(ay + by, ax + bx) if (ax + bx, ay + by) != (0, 0) else atan2(bx - ax, ay - by)
    reach = max(hypot(ax, ay), hypot(bx, by), RING_GAP)
    options = []
    for turn in (middle + k * pi / 6 for k in range(12)):
        for factor in (0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 1.8, 2.2):
            radius = min(reach * factor, outer + MARGIN)
            control = (radius * cos(turn), radius * sin(turn))
            options.append((hypot(control[0] - mx, control[1] - my), control))
    length = hypot(bx - ax, by - ay) or 1.0
    nx, ny = (ay - by) / length, (bx - ax) / length
    for bow in (48, 64, 80, 100, 128, 160, 200):
        for side in (-1, 1):  # -1 first: upwards along a row of the band
            options.append((bow, (mx + side * bow * nx, my + side * bow * ny)))
    for _, control in sorted(options, key=lambda option: option[0]):
        points = _curve(position[a], control, position[b])
        if _inside(points, bounds) and _clear(points, (a, b), position, centre, boxes):
            return control
    return None


def _hits_box(points: list[Point], box: Box) -> bool:
    """Whether the polyline through `points` touches the rectangle (Liang-Barsky)."""

    left, top, right, bottom = box
    for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False):
        if max(x1, x2) < left or min(x1, x2) > right or max(y1, y2) < top or min(y1, y2) > bottom:
            continue
        dx, dy = x2 - x1, y2 - y1
        low, high = 0.0, 1.0
        inside = True
        for p, q in ((-dx, x1 - left), (dx, right - x1), (-dy, y1 - top), (dy, bottom - y1)):
            if p == 0:
                if q < 0:
                    inside = False
                    break
                continue
            r = q / p
            if p < 0:
                low = max(low, r)
            else:
                high = min(high, r)
            if low > high:
                inside = False
                break
        if inside:
            return True
    return False


def _label_box(text: str, x: float, y: float) -> Box:
    half = len(text) * LABEL_CHAR / 2 + LABEL_HALO
    return (x - half, y - 12 - LABEL_HALO, x + half, y + 3 + LABEL_HALO)


def _overlaps(box: Box, other: Box) -> bool:
    return box[0] < other[2] and other[0] < box[2] and box[1] < other[3] and other[1] < box[3]


def _label_spot(
    text: str,
    radius: float,
    lines: list[list[Point]],
    spots: list[Point],
    limit: float,
    taken: list[Box],
) -> Point | None:
    """A place for the ring's label that no line crosses, no symbol covers and no other
    ring label overlaps: on the ring where it has a gap, otherwise as close beside it as
    possible (`LABEL_OFFSETS`); as far from the symbols as the ring allows, preferably at
    the bottom. `limit` bounds the drawing. None if the ring has no such place at all."""

    best: tuple[tuple[float, float, float], Point] | None = None
    for offset in LABEL_OFFSETS:
        if radius + offset <= COORDINATOR_CLEARANCE:
            continue
        for step in range(LABEL_STEPS):
            turn = step * TAU / LABEL_STEPS
            x, y = (radius + offset) * cos(turn), (radius + offset) * sin(turn) + 4
            box = _label_box(text, x, y)
            if max(-box[0], box[2], -box[1], box[3]) > limit:
                continue
            room = min(
                (
                    hypot(max(box[0] - sx, 0, sx - box[2]), max(box[1] - sy, 0, sy - box[3]))
                    for sx, sy in spots
                ),
                default=float("inf"),
            )
            if room < NODE_CLEARANCE or any(_overlaps(box, other) for other in taken):
                continue
            if any(_hits_box(line, box) for line in lines):
                continue
            score = (-abs(offset), min(room, 60.0), -abs((turn - pi / 2 + pi) % TAU - pi))
            if best is None or score > best[0]:
                best = (score, (x, y))
    return None if best is None else best[1]


def _line_points(a: Point, b: Point, control: Point | None) -> list[Point]:
    return [a, b] if control is None else _curve(a, control, b)


def build_topology_view(report: ZigbeeTopology, now: datetime) -> TopologyView:
    layers: dict[int | None, list[int]] = defaultdict(list)
    for i, node in enumerate(report.nodes):
        layers[node.depth].append(i)
    # Rings only for a known distance; devices without a path sit in a band below.
    ordered = sorted(d for d in layers if d is not None)
    members = {depth: layers[depth] for depth in ordered}
    no_path_ids = layers.get(None, [])
    centre = members[0][0] if len(members.get(0, [])) == 1 else None
    depth_of = {i: depth for depth in ordered for i in members[depth]}
    parent, tree = _parents(report)
    angles = _tree_angles(members, centre, parent, _ring_radii(members))
    base = _radii(members, centre, angles, parent)
    tree_lines = [(a, b) for a, b in sorted(tree) if a in depth_of and b in depth_of]
    # Grow every ring together until no link of the tree crosses a symbol: the angles
    # stay, so the distance between a line and a foreign symbol grows with the radius.
    scale = 1.0
    for _ in range(MAX_GROW_STEPS):
        radii = {depth: round(base[depth] * scale) for depth in ordered}
        spot = {
            i: (radii[depth_of[i]] * cos(angles[i]), radii[depth_of[i]] * sin(angles[i]))
            for i in depth_of
        }
        if all(_clear([spot[a], spot[b]], (a, b), spot, centre) for a, b in tree_lines):
            break
        scale *= GROW
    outer = max(radii.values(), default=0)
    diameter = 2 * (outer + MARGIN)
    width = max(diameter, min(len(no_path_ids), 6) * NODE_SPACING + 2 * BAND_PADDING)
    center_x, center_y = width // 2, outer + MARGIN
    height = diameter if ordered else 0
    # The band is placed before any link is routed, in the same frame as the rings
    # (relative to the middle): its devices are symbols the lines must avoid as well.
    band_y = None
    band_caption: tuple[Box, ...] = ()
    if no_path_ids:
        band_y = height
        top = band_y - center_y
        per_row = max(1, (width - 2 * BAND_PADDING) // NODE_SPACING)
        for k, i in enumerate(no_path_ids):
            row, column = divmod(k, per_row)
            in_row = min(per_row, len(no_path_ids) - row * per_row)
            x = column * NODE_SPACING - (in_row - 1) * NODE_SPACING / 2
            spot[i] = (x, top + 50 + row * BAND_ROW)
        height = band_y + 50 + (len(no_path_ids) - 1) // per_row * BAND_ROW + 44
        band_caption = (_label_box(BAND_CAPTION, 0, top + 18),)
    bounds = (-center_x + 4.0, -center_y + 4.0, width - center_x - 4.0, height - center_y - 4.0)
    ring_tree = {(a, b) for a, b in tree_lines}
    controls: dict[tuple[int, int], Point | None] = {}
    for link in report.links:
        a, b = min(link.source, link.target), max(link.source, link.target)
        if (a, b) in controls or (a, b) in ring_tree or a == b:
            continue
        straight = _clear([spot[a], spot[b]], (a, b), spot, centre, band_caption)
        controls[(a, b)] = (
            None if straight else _bend(a, b, spot, centre, outer, bounds, band_caption)
        )
    lines = [
        _line_points(spot[a], spot[b], controls.get((a, b)))
        for a, b in {(min(k.source, k.target), max(k.source, k.target)) for k in report.links}
    ]
    # Ring labels also keep clear of the "LQI 40"/"Kein Pfad" marks of weak devices.
    obstacles = list(spot.values()) + [
        (x, y + (-35 if y < 0 else 30))
        for i, (x, y) in spot.items()
        if node_is_weak(report.nodes[i])
    ]
    # A ring so dense that no place near it is free gets its label above the rings,
    # outside every line; the drawing grows upwards by `lift` for that.
    label_spots: dict[int, Point] = {}
    taken: list[Box] = []
    crowded: list[int] = []
    for depth in ordered:
        if not radii[depth]:
            continue
        text = f"Abstand {depth}"
        found = _label_spot(text, radii[depth], lines, obstacles, outer + MARGIN - 2, taken)
        if found is None:
            crowded.append(depth)
            continue
        label_spots[depth] = found
        taken.append(_label_box(text, *found))
    for k, depth in enumerate(crowded):
        label_spots[depth] = (0.0, -(outer + MARGIN) - LABEL_HALO - 3 - k * LABEL_ROW)
    lift = len(crowded) * LABEL_ROW
    center_y += lift
    height += lift
    if band_y is not None:
        band_y += lift
    positions = {i: (round(center_x + x), round(center_y + y)) for i, (x, y) in spot.items()}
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
            label_dy=-31 if i in depth_of and spot[i][1] < 0 else 34,
        )
    rings = tuple(
        Ring(
            depth,
            radii[depth],
            f"Abstand {depth}",
            round(center_x + label_spots[depth][0]) if depth in label_spots else center_x,
            round(center_y + label_spots[depth][1]) if depth in label_spots else center_y,
        )
        for depth in ordered
    )

    def control(a: int, b: int) -> tuple[int, int] | None:
        point = controls.get((min(a, b), max(a, b)))
        return None if point is None else (round(center_x + point[0]), round(center_y + point[1]))

    summary = weak_summary(report)
    return TopologyView(
        nodes=[placed[i] for depth in ordered for i in layers[depth]]
        + [placed[i] for i in no_path_ids],
        links=[
            PlacedLink(
                placed[link.source], placed[link.target], link.lqi, classify_lqi(link.lqi),
                control(link.source, link.target),
            )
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
