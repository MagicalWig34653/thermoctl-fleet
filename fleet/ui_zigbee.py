"""Presentation of the anonymous Zigbee graph shared by overview and detail.

The drawing puts the coordinator in the middle and every other device on the
ring of its distance (`depth`) to it, as a radial tree like thermoctl's map: each
device hangs below its strongest link one ring further in, and the children of a
router fan out in at most 240 degrees seen from the router. Weak devices (and the
routers they hang from) go first round the middle and into the middle of their
router's fan, so they sit near the top centre, where a narrow screen shows the
drawing first. The rings grow until no tree link
crosses the coordinator or another symbol; a link outside the tree whose straight
line would, bows round them. Ring labels go where no line crosses them, beside their
ring or, in a net too dense for that, above the rings. The drawing ends a margin
below its lowest device instead of below the outermost ring, so a ring whose lower
part holds no device does not leave an empty strip (`_bottom_edge`). Devices
without a path have no distance; they sit in a labelled band below the rings, placed
before any line is routed, so links in and to the band avoid their symbols too.
Like thermoctl, a device counts as weak when its LQI is below `WEAK_BELOW` **or**
when the map shows no path to the coordinator.

The diagram keeps its natural size (the page wraps it in a horizontally
scrollable area), so its text never shrinks on a narrow screen.
"""

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import atan2, ceil, cos, floor, hypot, log, pi, sin

from fleet.ui_format import format_local_datetime, relative_duration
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
# The children of a router fan out in at most 2 * FAN_HALF = 240 degrees *seen from the
# router*: every child line keeps at least 60 degrees from the router's line back to
# the coordinator (the earlier 300 degrees, measured at the coordinator, left about 308
# at the router, so the fan curled back over coordinator and parent line). FAN_SLACK
# is a few px of room in front of that limit.
# Why 240 and not 180: what counts is that no line runs through the coordinator, the
# parent line or a ring label. Routing and the layout tests make sure of that, and the
# 60 degrees keep the outermost child lines well off the coordinator symbol already
# (from a router at least FIRST_RING out, the symbol lies within about +-12 degrees,
# with COORDINATOR_CLEARANCE within +-21).
# 180 degrees kept every child line running away from the middle, but forced a single
# router with 27 children onto a ring of 536 px: 1172 px wide, cut off at 1280 px, with
# 500 px of nothing below the coordinator. 240 degrees let the fan use part of that
# room and bring the same net down to a width that fits.
FAN_HALF = 2 * pi / 3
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
LABEL_ROOM = 60.0  # a ring label prefers this much room to the nearest symbol
# Collision checks look only at a spatial grid's cells near a line (`_Grid`), so a
# report at the protocol limit (500 devices, 5,000 links) is laid out in well under
# a second instead of comparing every line with every symbol. Curves are checked as
# CURVE_STEPS straight pieces (off the true curve by well under a pixel).
MIN_CELL = 64.0
CURVE_STEPS = 12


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


Box = tuple[float, float, float, float]  # left, top, right, bottom


def _ring_estimate(layers: dict[int, list[int]]) -> dict[int, int]:
    """First estimate per ring from the number of devices; the final radius follows
    from the angles the tree gives them (`_tree_layout`)."""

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


def _bottom_edge(lowest: float, radii: Iterable[int]) -> float:
    """Lower edge of the drawing below the middle: a margin below the lowest device and
    its label, not below the outermost ring, when the rings' lower part holds no device
    (all of them hang from a router on top, say). A ring is either cut well above its
    bottom -- by more than a ring gap -- or shown whole with room for its label, never
    clipped just short of it, which would look like a drawing error."""

    edge = lowest + MARGIN
    outer = 0
    for radius in sorted(radii):
        outer = max(outer, radius)
        if radius and radius - RING_GAP < edge < radius + MARGIN:
            edge = radius + MARGIN
    return min(edge, outer + MARGIN)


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
    them that room (radius >= length / wedge) and keeps them within `FAN_HALF` of the
    outward direction at the router (radius >= inner * sin(FAN_HALF) /
    sin(FAN_HALF - wedge / 2), see `_ring_radius`). Bisection; < 2 * FAN_HALF."""

    low, high = 0.0, 2 * FAN_HALF
    for _ in range(40):
        wedge = (low + high) / 2
        if length * sin(FAN_HALF - wedge / 2) > inner * sin(FAN_HALF) * wedge:
            low = wedge
        else:
            high = wedge
    return low


def _ring_radius(
    ids: list[int],
    angle: dict[int, float],
    parent: dict[int, int | None],
    centre: int | None,
    previous: float,
) -> float:
    """Smallest radius for a ring that keeps neighbours `NODE_SPACING` apart and every
    child within `FAN_HALF` of the outward direction at its router: a child `turn`
    round the middle from its router lies on the right side of the router's ray at
    FAN_HALF when radius * sin(FAN_HALF - turn) >= (router radius + slack) *
    sin(FAN_HALF). Its fan then spans at most 240 degrees at the router. Growing all
    rings by one factor later keeps that."""

    needed = previous + RING_GAP if previous else FIRST_RING
    ordered = sorted(angle[i] % TAU for i in ids)
    if len(ordered) > 1:
        gap = min((ordered[(k + 1) % len(ordered)] - a) % TAU or TAU for k, a in enumerate(ordered))
        if gap < pi:
            needed = max(needed, NODE_SPACING / (2 * sin(max(gap, 1e-3) / 2)))
    for i in ids:
        up = parent.get(i)
        if up is None or up == centre:
            continue
        turn = abs((angle[i] - angle[up] + pi) % TAU - pi)
        reach = max(sin(FAN_HALF - turn), 0.05) if turn < FAN_HALF else 0.05
        needed = max(needed, (previous + FAN_SLACK) * sin(FAN_HALF) / reach)
    return float(ceil(needed))


def _middle_first(ids: list[int], flagged: dict[int, bool]) -> list[int]:
    """The flagged ones in the middle of the row, the others either side of them, each
    group in its own order."""

    rest = [i for i in ids if not flagged[i]]
    half = len(rest) // 2
    return rest[:half] + [i for i in ids if flagged[i]] + rest[half:]


def _tree_layout(
    members: dict[int, list[int]],
    centre: int | None,
    parent: dict[int, int | None],
    weak: set[int],
) -> tuple[dict[int, float], dict[int, float]]:
    """Radial tree, ring by ring from the middle: every device gets an angular slot in
    proportion to the devices hanging below it, and its children share a wedge round
    the middle inside that slot, narrow enough to stay within 240 degrees seen from the
    router (`_fan_wedge`, from the router ring's actual radius). A branch holding a weak
    device goes first round the middle (the first sits on top) and into the middle of
    its router's fan: the page shows the drawing's top centre first, also on a narrow
    screen where the rest needs scrolling. Angles and radii."""

    estimate = _ring_estimate(members)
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
    flagged: dict[int, bool] = {}
    for i in sorted(depth_of, key=lambda i: -depth_of[i]):
        weight[i] = max(1, sum(weight[c] for c in children[i]))
        flagged[i] = i in weak or any(flagged[c] for c in children[i])
    roots.sort(key=lambda i: not flagged[i])
    for up, kids in children.items():
        children[up] = _middle_first(kids, flagged)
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
    if centre is not None:
        angle[centre] = 0.0
    radii: dict[int, float] = {}
    previous = 0.0
    for depth in sorted(members):
        ids = members[depth]
        if ids == [centre]:
            radii[depth] = 0.0
            continue
        # Every angle on this ring is known: roots from the start, children from their
        # router one ring further in.
        radii[depth] = previous = _ring_radius(ids, angle, parent, centre, previous)
        for i in ids:
            kids = children[i]
            if not kids:
                continue
            ring = estimate.get(depth + 1, RING_GAP) or RING_GAP
            needed = weight[i] * NODE_SPACING * 1.25 / ring
            fan = _fan_wedge(weight[i] * NODE_SPACING, radii[depth])
            share(kids, angle[i], min(slot[i], needed, fan))
    return angle, radii


def _segment_distance(a: Point, b: Point, point: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    along = (point[0] - a[0]) * dx + (point[1] - a[1]) * dy
    t = 0.0 if not length else max(0.0, min(1.0, along / length))
    return hypot(point[0] - a[0] - t * dx, point[1] - a[1] - t * dy)


def _segment_cells(a: Point, b: Point, margin: float, cell: float) -> Iterator[tuple[int, int]]:
    """Grid cells holding every point within `margin` of the segment: column by
    column, the stretch of the segment above that column, widened by `margin`."""

    (x1, y1), (x2, y2) = sorted((a, b))
    for column in range(floor((x1 - margin) / cell), floor((x2 + margin) / cell) + 1):
        if x1 == x2:
            low_y, high_y = min(y1, y2), max(y1, y2)
        else:
            left = max(x1, column * cell - margin)
            right = min(x2, (column + 1) * cell + margin)
            ya = y1 + (y2 - y1) * (left - x1) / (x2 - x1)
            yb = y1 + (y2 - y1) * (right - x1) / (x2 - x1)
            low_y, high_y = min(ya, yb), max(ya, yb)
        for row in range(floor((low_y - margin) / cell), floor((high_y + margin) / cell) + 1):
            yield column, row


class _Grid:
    """Spatial index: which symbols (or lines) lie near a segment or a box, so a check
    looks at the few around it instead of every one in the net. The cell size follows
    the density, about one symbol per cell, but at least `MIN_CELL`."""

    def __init__(self, cell: float) -> None:
        self.cell = cell
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)

    @staticmethod
    def size_for(points: dict[int, Point]) -> float:
        if not points:
            return MIN_CELL
        xs, ys = [x for x, _ in points.values()], [y for _, y in points.values()]
        area = (max(xs) - min(xs) + MIN_CELL) * (max(ys) - min(ys) + MIN_CELL)
        return max(MIN_CELL, float((area / len(points)) ** 0.5))

    @classmethod
    def of_points(cls, points: dict[int, Point], cell: float | None = None) -> "_Grid":
        grid = cls(cell or cls.size_for(points))
        for key, (x, y) in points.items():
            grid.cells[(floor(x / grid.cell), floor(y / grid.cell))].append(key)
        return grid

    @classmethod
    def of_lines(cls, lines: list[list[Point]], cell: float) -> "_Grid":
        grid = cls(cell)
        for key, points in enumerate(lines):
            cells: set[tuple[int, int]] = set()
            for p, q in zip(points, points[1:], strict=False):
                cells.update(_segment_cells(p, q, 0.0, cell))
            for spot in cells:
                grid.cells[spot].append(key)
        return grid

    def near_segment(self, a: Point, b: Point, margin: float) -> set[int]:
        found: set[int] = set()
        for spot in _segment_cells(a, b, margin, self.cell):
            found.update(self.cells.get(spot, ()))
        return found

    def near_box(self, box: Box, margin: float) -> set[int]:
        found: set[int] = set()
        cell = self.cell
        for column in range(floor((box[0] - margin) / cell), floor((box[2] + margin) / cell) + 1):
            for row in range(floor((box[1] - margin) / cell), floor((box[3] + margin) / cell) + 1):
                found.update(self.cells.get((column, row), ()))
        return found


def _curve(a: Point, control: Point, b: Point) -> list[Point]:
    return [
        (
            (1 - t) ** 2 * a[0] + 2 * (1 - t) * t * control[0] + t * t * b[0],
            (1 - t) ** 2 * a[1] + 2 * (1 - t) * t * control[1] + t * t * b[1],
        )
        for t in (k / CURVE_STEPS for k in range(CURVE_STEPS + 1))
    ]


def _clearance(j: int, centre: int | None) -> float:
    return COORDINATOR_CLEARANCE if j == centre else NODE_CLEARANCE


def _blocker(
    points: list[Point],
    ends: tuple[int, int],
    position: dict[int, Point],
    centre: int | None,
    candidates: Iterable[int],
) -> int | None:
    """The first of `candidates` whose symbol the line through `points` crosses."""

    pieces = [
        (p, q, min(p[0], q[0]), max(p[0], q[0]), min(p[1], q[1]), max(p[1], q[1]))
        for p, q in zip(points, points[1:], strict=False)
    ]
    for j in candidates:
        if j in ends:
            continue
        limit = _clearance(j, centre)
        x, y = spot = position[j]
        for p, q, left, right, top, bottom in pieces:
            if left - limit < x < right + limit and top - limit < y < bottom + limit:
                if _segment_distance(p, q, spot) < limit:
                    return j
    return None


def _clear(
    points: list[Point],
    ends: tuple[int, int],
    position: dict[int, Point],
    grid: _Grid,
    centre: int | None,
    boxes: tuple[Box, ...] = (),
    blockers: list[int] | None = None,
) -> bool:
    """A line keeps `COORDINATOR_CLEARANCE` from the coordinator (unless it is one of
    its own), `NODE_CLEARANCE` from every other device's symbol -- on the rings and in
    the band alike -- and stays off the given text boxes. `grid` indexes `position`.
    `blockers` (symbols that blocked earlier tries of the same link) are checked
    first, and a newly found one is added to it."""

    if blockers and _blocker(points, ends, position, centre, blockers) is not None:
        return False
    for p, q in zip(points, points[1:], strict=False):
        near = grid.near_segment(p, q, COORDINATOR_CLEARANCE)
        found = _blocker([p, q], ends, position, centre, near)
        if found is not None:
            if blockers is not None:
                blockers.append(found)
            return False
    return not any(_hits_box(points, box) for box in boxes)


def _worst_crossing(
    lines: list[tuple[int, int]],
    position: dict[int, Point],
    centre: int | None,
) -> float:
    """By how much the drawing must grow so that no line of `lines` crosses a symbol:
    the largest clearance / distance over all crossings (1.0 if none)."""

    grid = _Grid.of_points(position)
    worst = 1.0
    for a, b in lines:
        p, q = position[a], position[b]
        for j in grid.near_segment(p, q, COORDINATOR_CLEARANCE):
            if j in (a, b):
                continue
            limit = _clearance(j, centre)
            gap = _segment_distance(p, q, position[j])
            if gap < limit:
                worst = max(worst, limit / max(gap, 1e-6))
    return worst


def _inside(points: list[Point], bounds: Box) -> bool:
    left, top, right, bottom = bounds
    return all(left <= x <= right and top <= y <= bottom for x, y in points)


def _bend(
    a: int,
    b: int,
    position: dict[int, Point],
    grid: _Grid,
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
    blockers: list[int] = []
    for _, control in sorted(options, key=lambda option: option[0]):
        points = _curve(position[a], control, position[b])
        if _inside(points, bounds) and _clear(
            points,
            (a, b),
            position,
            grid,
            centre,
            boxes,
            blockers,
        ):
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
    line_grid: _Grid,
    spots: dict[int, Point],
    spot_grid: _Grid,
    area: Box,
    taken: list[Box],
) -> Point | None:
    """A place for the ring's label that no line crosses, no symbol covers and no other
    ring label overlaps: on the ring where it has a gap, otherwise as close beside it as
    possible (`LABEL_OFFSETS`); as far from the symbols as the ring allows, preferably at
    the bottom. The label stays inside `area`. None if the ring has no such place at all."""

    best: tuple[tuple[float, float, float], Point] | None = None
    for offset in LABEL_OFFSETS:
        if radius + offset <= COORDINATOR_CLEARANCE:
            continue
        for step in range(LABEL_STEPS):
            turn = step * TAU / LABEL_STEPS
            x, y = (radius + offset) * cos(turn), (radius + offset) * sin(turn) + 4
            box = _label_box(text, x, y)
            if box[0] < area[0] or box[1] < area[1] or box[2] > area[2] or box[3] > area[3]:
                continue
            room = min(
                (
                    hypot(max(box[0] - sx, 0, sx - box[2]), max(box[1] - sy, 0, sy - box[3]))
                    for sx, sy in (spots[k] for k in spot_grid.near_box(box, LABEL_ROOM))
                ),
                default=LABEL_ROOM,
            )
            if room < NODE_CLEARANCE or any(_overlaps(box, other) for other in taken):
                continue
            if any(_hits_box(lines[k], box) for k in line_grid.near_box(box, 0.0)):
                continue
            score = (-abs(offset), min(room, LABEL_ROOM), -abs((turn - pi / 2 + pi) % TAU - pi))
            if best is None or score > best[0]:
                best = (score, (x, y))
    return None if best is None else best[1]


def _line_points(a: Point, b: Point, control: Point | None) -> list[Point]:
    return [a, b] if control is None else _curve(a, control, b)


# How far a drawn line must stay from a symbol it does not end at, measured on the
# drawing (integer positions, curves as drawn): the dashed weak ring (r=20) with its
# stroke, and the coordinator's diamond (half diagonal 17) with a small rim.
SYMBOL_REACH = 21
COORDINATOR_REACH = 17 + 6
DRAWN_CURVE_STEPS = 200
DRAWN_CHUNK = 20  # curve pieces checked against a symbol together, by their box first

IntPoint = tuple[int, int]


def _drawn_line(a: IntPoint, b: IntPoint, control: IntPoint | None) -> list[Point]:
    """The line as drawn from `a` to `b`, relative to `a` (integer differences only, so
    the result does not depend on where the drawing is shifted to): straight, or the
    quadratic curve through `control` in DRAWN_CURVE_STEPS pieces."""

    bx, by = b[0] - a[0], b[1] - a[1]
    if control is None:
        return [(0.0, 0.0), (float(bx), float(by))]
    cx, cy = control[0] - a[0], control[1] - a[1]
    return [
        (2 * (1 - t) * t * cx + t * t * bx, 2 * (1 - t) * t * cy + t * t * by)
        for t in (k / DRAWN_CURVE_STEPS for k in range(DRAWN_CURVE_STEPS + 1))
    ]


def _line_crosses(
    ends: tuple[int, int],
    a: IntPoint,
    b: IntPoint,
    control: IntPoint | None,
    position: dict[int, IntPoint],
    grid: _Grid,
    coordinators: set[int],
) -> bool:
    """Whether the drawn line from `a` to `b` passes through a symbol other than its
    ends: closer than SYMBOL_REACH to a device, COORDINATOR_REACH to a coordinator.
    `grid` indexes `position`. The one measure for the guard in `build_topology_view`
    and for the layout tests."""

    if control is None:
        near = grid.near_segment(a, b, COORDINATOR_REACH)
        hull = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
    else:
        xs, ys = (a[0], b[0], control[0]), (a[1], b[1], control[1])
        hull = (min(xs), min(ys), max(xs), max(ys))
        near = grid.near_box(hull, COORDINATOR_REACH)
    # The line lies inside `hull` (a curve inside the triangle of its three points):
    # a symbol at least its reach away from that box cannot be crossed.
    candidates = []
    for j in near:
        if j in ends:
            continue
        limit = COORDINATOR_REACH if j in coordinators else SYMBOL_REACH
        x, y = position[j]
        if hypot(max(hull[0] - x, 0, x - hull[2]), max(hull[1] - y, 0, y - hull[3])) < limit:
            candidates.append((x - a[0], y - a[1], limit))
    if not candidates:
        return False
    points = _drawn_line(a, b, control)
    chunks = []
    for k in range(0, len(points) - 1, DRAWN_CHUNK):
        piece = points[k : k + DRAWN_CHUNK + 1]
        px, py = [x for x, _ in piece], [y for _, y in piece]
        chunks.append((min(px), min(py), max(px), max(py), piece))
    for x, y, limit in candidates:
        for left, top, right, bottom, piece in chunks:
            if hypot(max(left - x, 0, x - right), max(top - y, 0, y - bottom)) >= limit:
                continue  # the whole piece lies at least this far away
            if any(
                _segment_distance(p, q, (x, y)) < limit
                for p, q in zip(piece, piece[1:], strict=False)
            ):
                return True
    return False


def foreign_crossings(view: "TopologyView") -> int:
    """How many drawn links of `view` pass through a symbol that is not one of their
    ends (see `_line_crosses`)."""

    position = {node.index: (node.x, node.y) for node in view.nodes}
    coordinators = {node.index for node in view.nodes if node.role == "coordinator"}
    grid = _Grid.of_points({i: (float(x), float(y)) for i, (x, y) in position.items()})
    return sum(
        _line_crosses(
            (link.source.index, link.target.index),
            (link.source.x, link.source.y),
            (link.target.x, link.target.y),
            link.control,
            position,
            grid,
            coordinators,
        )
        for link in view.links
    )


@dataclass(frozen=True)
class _Arrangement:
    """One placement of the devices and their lines, before the ring labels."""

    radii: dict[int, int]
    spot: dict[int, Point]
    outer: int
    width: int
    center_x: int
    center_y: int
    bottom: int
    height: int
    band_y: int | None
    controls: dict[tuple[int, int], Point | None]
    lines: list[list[Point]]
    cell: float
    crossings: int  # lines drawn through a foreign symbol


def build_topology_view(
    report: ZigbeeTopology,
    now: datetime,
    *,
    weak_first: bool = True,
) -> TopologyView:
    """`weak_first=False` keeps the order of the report (for comparison in tests)."""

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
    weak_on_rings = {i for i in depth_of if node_is_weak(report.nodes[i])}
    coordinators = {i for i, node in enumerate(report.nodes) if node.role == "coordinator"}

    def arrange(weak: set[int], give_up: int | None = None) -> _Arrangement | None:
        """The placement with `weak` first; None once it has `give_up` crossings."""

        angles, base = _tree_layout(members, centre, parent, weak)
        tree_lines = [(a, b) for a, b in sorted(tree) if a in depth_of and b in depth_of]
        # Grow every ring together until no link of the tree crosses a symbol: the angles
        # stay, so the distance between a line and a foreign symbol grows with the radius.
        # Each round jumps by as many `GROW` steps as the worst crossing needs.
        steps = 0
        while True:
            radii = {depth: round(base[depth] * GROW**steps) for depth in ordered}
            spot = {
                i: (radii[depth_of[i]] * cos(angles[i]), radii[depth_of[i]] * sin(angles[i]))
                for i in depth_of
            }
            worst = _worst_crossing(tree_lines, spot, centre)
            if worst <= 1.0 or steps >= MAX_GROW_STEPS:
                break
            steps += min(MAX_GROW_STEPS - steps, max(1, ceil(log(worst) / log(GROW))))
        outer = max(radii.values(), default=0)
        diameter = 2 * (outer + MARGIN)
        width = max(diameter, min(len(no_path_ids), 6) * NODE_SPACING + 2 * BAND_PADDING)
        center_x, center_y = width // 2, outer + MARGIN
        # A weak device below the middle carries its "LQI 40" 34 px below its centre.
        lowest = max(
            (
                y + (37 if y >= 0 and node_is_weak(report.nodes[i]) else NODE_CLEARANCE)
                for i, (_, y) in spot.items()
            ),
            default=0.0,
        )
        bottom = ceil(_bottom_edge(lowest, radii.values()))
        height = center_y + bottom if ordered else 0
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
        grid = _Grid.of_points(spot)
        controls: dict[tuple[int, int], Point | None] = {}
        # Lines drawn through a foreign symbol, measured as drawn (`_line_crosses`) at
        # the integer positions the page uses; the labels shift the drawing later only
        # by whole rows (see `positions` below), which the measure does not depend on.
        drawn = {i: (round(center_x + x), round(center_y + y)) for i, (x, y) in spot.items()}
        drawn_grid = _Grid.of_points({i: (float(x), float(y)) for i, (x, y) in drawn.items()})
        crossings = 0
        # A line `_clear` let through keeps NODE_CLEARANCE (24) from every symbol,
        # COORDINATOR_CLEARANCE (30) from the coordinator in the middle. Drawn, it may
        # come closer only by rounding to whole pixels (line and symbol 0.71 px each)
        # and, for a curve, by the difference between the CURVE_STEPS pieces `_bend`
        # checked and the DRAWN_CURVE_STEPS pieces drawn: a quadratic curve leaves the
        # chord of a piece of parameter length h by at most |a - 2c + b| h^2 / 4. Within
        # 24 - SYMBOL_REACH = 3 px in all it still keeps clear and need not be measured
        # again -- unless a coordinator is not the middle one (then kept only 24 px).
        trusted = coordinators <= {centre}
        clear_straight: set[tuple[int, int]] = set()
        for link in report.links:
            a, b = min(link.source, link.target), max(link.source, link.target)
            if (a, b) not in controls and (a, b) not in ring_tree and a != b:
                straight = _clear([spot[a], spot[b]], (a, b), spot, grid, centre, band_caption)
                controls[(a, b)] = (
                    None
                    if straight
                    else _bend(
                        a,
                        b,
                        spot,
                        grid,
                        centre,
                        outer,
                        bounds,
                        band_caption,
                    )
                )
                bend = controls[(a, b)]
                if trusted and straight:
                    clear_straight.add((a, b))
                elif trusted and bend is not None:
                    (ax, ay), (bx, by) = spot[a], spot[b]
                    sag = (
                        hypot(ax - 2 * bend[0] + bx, ay - 2 * bend[1] + by)
                        / 4
                        * (1 / CURVE_STEPS**2 + 1 / DRAWN_CURVE_STEPS**2)
                    )
                    if sag + 2 * 0.71 <= NODE_CLEARANCE - SYMBOL_REACH:
                        clear_straight.add((a, b))
            if (a, b) in clear_straight:
                continue
            bend = controls.get((a, b))
            crossings += _line_crosses(
                (link.source, link.target),
                drawn[link.source],
                drawn[link.target],
                None if bend is None else (round(center_x + bend[0]), round(center_y + bend[1])),
                drawn,
                drawn_grid,
                coordinators,
            )
            # After every link, tree links included: a net of only tree links must not
            # slip past the limit (Kreuzreview Runde 7, Wächter Befund 2).
            if give_up is not None and crossings >= give_up:
                return None
        lines = [
            _line_points(spot[a], spot[b], controls.get((a, b)))
            for a, b in {(min(k.source, k.target), max(k.source, k.target)) for k in report.links}
        ]
        return _Arrangement(
            radii,
            spot,
            outer,
            width,
            center_x,
            center_y,
            bottom,
            height,
            band_y,
            controls,
            lines,
            grid.cell,
            crossings,
        )

    # Weak branches first (on top, weak children mid-fan) -- unless that order makes
    # more lines cross a foreign symbol than the order of the report does: a line that
    # `_bend` cannot route round a symbol is drawn straight through it, and putting the
    # weak devices on top must never cost that (Kreuzreview Runde 7, Befund 1).
    # The order of the report first: the weak-first order is given up as soon as it has
    # more crossings, which in a dense net happens long before it is fully routed.
    plain = arrange(set())
    assert plain is not None
    chosen = plain
    if weak_first and weak_on_rings:
        chosen = arrange(weak_on_rings, give_up=plain.crossings + 1) or plain
    radii, spot, outer, width = chosen.radii, chosen.spot, chosen.outer, chosen.width
    center_x, center_y, bottom, height = (
        chosen.center_x,
        chosen.center_y,
        chosen.bottom,
        chosen.height,
    )
    band_y, controls, lines, cell = chosen.band_y, chosen.controls, chosen.lines, chosen.cell
    # Ring labels also keep clear of the "LQI 40"/"Kein Pfad" marks of weak devices.
    obstacles = dict(
        enumerate(
            [*spot.values()]
            + [
                (x, y + (-35 if y < 0 else 30))
                for i, (x, y) in spot.items()
                if node_is_weak(report.nodes[i])
            ]
        )
    )
    line_grid = _Grid.of_lines(lines, cell)
    obstacle_grid = _Grid.of_points(obstacles, cell)
    # A ring so dense that no place near it is free gets its label above the rings,
    # outside every line; the drawing grows upwards by `lift` for that.
    label_spots: dict[int, Point] = {}
    taken: list[Box] = []
    crowded: list[int] = []
    for depth in ordered:
        if not radii[depth]:
            continue
        text = f"Abstand {depth}"
        found = _label_spot(
            text,
            radii[depth],
            lines,
            line_grid,
            obstacles,
            obstacle_grid,
            (-(outer + MARGIN) + 2, -(outer + MARGIN) + 2, outer + MARGIN - 2, bottom - 2),
            taken,
        )
        if found is None:
            crowded.append(depth)
            continue
        label_spots[depth] = found
        taken.append(_label_box(text, *found))
    for k, depth in enumerate(crowded):
        label_spots[depth] = (0.0, -(outer + MARGIN) - LABEL_HALO - 3 - k * LABEL_ROW)
    lift = len(crowded) * LABEL_ROW
    drawn_y = center_y  # the frame the guard measured in; shifted by whole rows below
    center_y += lift
    height += lift
    if band_y is not None:
        band_y += lift
    positions = {i: (round(center_x + x), round(drawn_y + y) + lift) for i, (x, y) in spot.items()}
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
        if point is None:
            return None
        return round(center_x + point[0]), round(drawn_y + point[1]) + lift

    summary = weak_summary(report)
    return TopologyView(
        nodes=[placed[i] for depth in ordered for i in layers[depth]]
        + [placed[i] for i in no_path_ids],
        links=[
            PlacedLink(
                placed[link.source],
                placed[link.target],
                link.lqi,
                classify_lqi(link.lqi),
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
        age_text=f"vor {relative_duration(now, report.taken_at)}",
        weak_count=summary.weak,
        device_count=summary.devices,
        no_path_count=summary.no_path,
    )
