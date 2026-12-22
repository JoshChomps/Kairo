"""Escape from a ball grid array, as a designer fans one out before routing.

Under a ball grid array a router meets a lattice of pads with narrow
gaps between them; a grid router whose own lattice does not line up with
the balls' finds few of those gaps. Designers do not leave this to the
router: they fan the array out first, by the BGA arithmetic
(`kairo.calc.escape`), and route from the fanout. This module does the
same, deterministically:

- an area array is a part whose like pads stand on a regular lattice,
  at least four by four, with balls inside its outer ring;
- each ball's ring is how many rows in from the array's edge it stands,
  and its side is the edge it is nearest;
- the rings the component layer can take (`escape_rows`'s first count)
  leave on it: the outer ring straight out, and each ring further in by
  a short 45 degree jog into the gap between two balls of the ring
  outside it, then straight out along that gap in its own lane, the
  deeper rings in the lanes further along, so no two cross;
- every other ball of a signal, and every ball of a plane's net, takes
  a dog-bone: a short stub to a via at the centre of four balls, on the
  diagonal facing away from the array's centre where that is clear,
  else the next diagonal;
- every piece is checked exactly against everything of another net on
  its layer (round pads as discs, other pads as boxes, vias, the pieces
  already laid) with the clearance the two nets' classes ask, against
  the board's edge and against keep-outs. A piece that would break any
  of these is not laid: its ball is left to the router, and counted.

The signals go first, outer rings first, so the lanes they need are
not taken by a plane's via; the planes' vias then take what room is left.
The router joins each escape's far end, or the via on any layer.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from kairo.calc.escape import dog_bone_via, escape_rows, layers_needed, traces_between
from kairo.pcb.board_writer import Track, Via
from kairo.pcb.geometry import point_box, point_segment, segment_box, segment_segment
from kairo.pcb.maker import HOLE_GAP
from kairo.pcb.place import Outline, placed_pads, round_pads
from kairo.pcb.stages import Groundwork, Prelaid, PreRoute

Rect = tuple[float, float, float, float]
Point = tuple[float, float]

#: The fewest balls along each side of an area array.
MIN_SIDE = 4
#: The share of balls that must have a neighbour one pitch away along a
#: row or a column: a staggered array has none and is not a lattice.
MIN_NEIGHBOURED = 0.5
#: How far off the lattice a ball's centre may stand, as a share of the
#: pitch, and still be on it: footprints round their coordinates.
LATTICE_SLACK = 0.02
#: The side of the spatial index's square cells, in mm.
CELL = 1.0
#: The sides of an array, each as its outward direction; a ball nearest
#: two sides alike takes the first.
SIDES: tuple[tuple[str, Point], ...] = (
    ("north", (0.0, -1.0)),
    ("south", (0.0, 1.0)),
    ("west", (-1.0, 0.0)),
    ("east", (1.0, 0.0)),
)


@dataclass(frozen=True, slots=True)
class Ball:
    """One ball of an area array, placed on the board.

    Attributes:
        number: Its pad number.
        net: Its net, empty if none.
        at: Its centre on the board, in mm.
        row: Its row in the array, from the top.
        column: Its column, from the left.
        ring: How many rows in from the array's nearest edge it stands.
        side: The edge it is nearest: north, south, west or east.
    """

    number: str
    net: str
    at: Point
    row: int
    column: int
    ring: int
    side: str


@dataclass(frozen=True, slots=True)
class Array:
    """A part's ball grid, as placed.

    Attributes:
        ref: The part's reference.
        pitch: The pitch across and down, on the board, in mm.
        pad: The balls' land, as the larger of its width and height, in mm.
        layer: The copper layer the balls are on.
        rows: How many rows the lattice has.
        columns: How many columns.
        centre: The lattice's centre on the board, in mm.
        balls: Its balls.
    """

    ref: str
    pitch: Point
    pad: float
    layer: str
    rows: int
    columns: int
    centre: Point
    balls: tuple[Ball, ...]


@dataclass(slots=True)
class Escape:
    """The fanout of a board's ball grid arrays.

    Attributes:
        tracks: The escape runs and dog-bone stubs.
        vias: The dog-bone vias.
        done: The pads given an escape or a via, as reference and number.
        left: The balls given neither, as `REF.PAD`.
        arrays: For each array, what the arithmetic says and what was
            laid: its pitch, rings, the rows each layer escapes, the
            layers it needs, the widest via a dog-bone allows, and the
            counts escaped on the surface, given vias and left.
    """

    tracks: list[Track] = field(default_factory=list[Track])
    vias: list[Via] = field(default_factory=list[Via])
    done: set[tuple[str, str]] = field(default_factory=set[tuple[str, str]])
    left: list[str] = field(default_factory=list[str])
    arrays: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


def find_array(
    ref: str,
    outline: Outline,
    place: tuple[float, float, float],
    nets: Mapping[str, str],
) -> Array | None:
    """A placed part's ball grid, or None where its pads are no area array.

    The balls are the part's most common pad size on one copper layer;
    they must stand on a regular lattice at least `MIN_SIDE` on a side,
    most with a neighbour one pitch away, and some inside the outer ring.
    A part turned off the right angles is not read as an array.
    """
    if round(place[2]) % 90 != 0:
        return None
    placed = placed_pads(outline, *place)
    sizes: dict[tuple[float, float, str], int] = defaultdict(int)
    for _, box, layer in placed:
        if layer != "all":
            sizes[_size_key(box, layer)] += 1
    if not sizes:
        return None
    key, count = max(sizes.items(), key=lambda kv: kv[1])
    if count < MIN_SIDE * MIN_SIDE:
        return None
    pads = [
        (number, ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2))
        for number, box, layer in placed
        if layer != "all" and _size_key(box, layer) == key
    ]
    xs = sorted({round(p[0], 3) for _, p in pads})
    ys = sorted({round(p[1], 3) for _, p in pads})
    px, py = _pitch(xs), _pitch(ys)
    if px is None or py is None:
        return None
    cells: dict[tuple[int, int], tuple[str, Point]] = {}
    for number, (x, y) in pads:
        fj, fi = (x - xs[0]) / px, (y - ys[0]) / py
        j, i = round(fj), round(fi)
        if abs(fj - j) > LATTICE_SLACK or abs(fi - i) > LATTICE_SLACK:
            return None
        cells[(i, j)] = (number, (x, y))
    rows = max(i for i, _ in cells) + 1
    columns = max(j for _, j in cells) + 1
    if rows < MIN_SIDE or columns < MIN_SIDE:
        return None
    neighboured = sum(
        1
        for i, j in cells
        if any(c in cells for c in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1)))
    )
    if neighboured < MIN_NEIGHBOURED * len(cells):
        return None
    balls: list[Ball] = []
    for (i, j), (number, at) in sorted(cells.items()):
        depths = (i, rows - 1 - i, j, columns - 1 - j)
        ring = min(depths)
        side = SIDES[depths.index(ring)][0]
        balls.append(Ball(number, nets.get(number, ""), at, i, j, ring, side))
    if max(b.ring for b in balls) < 1:
        return None
    centre = (xs[0] + px * (columns - 1) / 2, ys[0] + py * (rows - 1) / 2)
    pad = max(key[0], key[1])
    return Array(ref, (px, py), pad, key[2], rows, columns, centre, tuple(balls))


def escape(
    outlines: Mapping[str, Outline],
    places: Mapping[str, tuple[float, float, float]],
    pad_nets: Mapping[str, Mapping[str, str]],
    planes: Collection[str],
    bounds: Rect,
    *,
    layers: int,
    via: tuple[float, float],
    width: float,
    clearance: float,
    gap: Callable[[str, str], float] | None = None,
    fixed: Sequence[Via] = (),
    fixed_tracks: Sequence[Track] = (),
    keepouts: Sequence[Rect] = (),
    hole_gap: float = HOLE_GAP,
) -> Escape:
    """Escapes and dog-bones for every ball grid array on a board.

    Args:
        outlines: Each part's footprint outline, by reference.
        places: Each part's x, y and turn on the board.
        pad_nets: Each part's pads' nets, by reference then pad number.
        planes: The nets carried by whole-layer planes, by KiCad's names.
        bounds: The board's edge, as left, top, right and bottom, in mm.
        layers: How many copper layers carry signals, for the report.
        via: The via's diameter and drill, in mm.
        width: The escape's track width, in mm: the narrowest class's,
            as a designer necks down under an array.
        clearance: The board's clearance, in mm, for the arithmetic.
        gap: The clearance between two nets by KiCad's names, for the
            exact checks; `clearance` for every pair where not given.
        fixed: Vias already on the board.
        fixed_tracks: Tracks already on the board.
        keepouts: Boxes no copper may touch.
        hole_gap: The least distance between two drill holes, whatever
            their nets, in mm; a through pad's hole is taken as its
            copper, as the router's audit takes it.

    Returns:
        The escape, with a report for each array.
    """

    def same(a: str, b: str) -> float:
        return clearance

    between = gap or same
    room = _Room(between)
    arrays: list[Array] = []
    for ref, outline in outlines.items():
        if ref not in places:
            continue
        found = find_array(ref, outline, places[ref], pad_nets.get(ref, {}))
        if found is not None:
            arrays.append(found)
        discs = round_pads(outline)
        for number, box, layer in placed_pads(outline, *places[ref]):
            net = pad_nets.get(ref, {}).get(number, "")
            if number in discs:
                c = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
                r = max(box[2] - box[0], box[3] - box[1]) / 2
                room.add(net, layer, (c, c, r), owner=(ref, number))
                if layer == "all":
                    room.add_hole((c, c, r))
            else:
                room.add(net, layer, box, owner=(ref, number))
                if layer == "all":
                    room.add_hole(box)
    for v in fixed:
        room.add(v.net, "all", (v.at, v.at, v.size / 2))
        room.add_hole((v.at, v.at, v.drill / 2))
    for t in fixed_tracks:
        room.add(t.net, t.layer, (t.start, t.end, t.width / 2))
    out = Escape()
    if not arrays:
        return out
    pads_of = Counter(net for nets in pad_nets.values() for net in nets.values())
    radius = via[0] / 2
    drill = via[1] / 2
    half = width / 2
    # The vias laid here, by centre, with their nets: a ball with no free
    # diagonal of its own may share a neighbour's via of its own net.
    laid: dict[Point, str] = {}

    def fits(
        net: str, layer: str, shape: tuple[Point, Point, float], owner: tuple[str, str]
    ) -> bool:
        (ax, ay), (bx, by), r = shape
        lo, hi = min(ax, bx) - r, max(ax, bx) + r
        top, bottom = min(ay, by) - r, max(ay, by) + r
        if lo < bounds[0] or top < bounds[1] or hi > bounds[2] or bottom > bounds[3]:
            return False
        if any(segment_box(shape[0], shape[1], k) < r for k in keepouts):
            return False
        return room.clear(net, layer, shape, owner)

    for array in arrays:
        px, py = array.pitch
        pitch = min(px, py)
        n = traces_between(pitch - array.pad, width, clearance)
        surface = n + 1
        # A ball whose net reaches no other pad (KiCad's unconnected-…)
        # has nothing to join, so it takes no escape.
        signals = [
            b
            for b in array.balls
            if b.net and b.net not in planes and pads_of[b.net] > 1
        ]
        report: dict[str, Any] = {
            "ref": array.ref,
            "pitch": [round(px, 3), round(py, 3)],
            "balls": len(array.balls),
            "rings": max((b.ring for b in signals), default=-1) + 1,
            "rows_per_layer": list(
                escape_rows(pitch, array.pad, via[0], width, clearance, layers)
            ),
            "dog_bone_via_max": round(dog_bone_via(px, py, array.pad, clearance), 3),
            "via": via[0],
            "via_fits": via[0] <= dog_bone_via(px, py, array.pad, clearance),
        }
        rings = report["rings"]
        report["layers_needed"] = layers_needed(
            rings, pitch, array.pad, via[0], width, clearance
        )
        surfaced = vias = shared = 0
        left: list[str] = []
        # Signals on the surface, outer rings first.
        for ball in sorted(signals, key=lambda b: (b.ring, b.side, b.row, b.column)):
            if ball.ring >= surface:
                continue
            pieces = _surface_route(ball, array, n, width, clearance)
            owner = (array.ref, ball.number)
            if pieces and all(
                fits(ball.net, array.layer, (a, b, half), owner) for a, b in pieces
            ):
                for a, b in pieces:
                    room.add(ball.net, array.layer, (a, b, half), owner=owner)
                    out.tracks.append(Track(_r(a), _r(b), width, array.layer, ball.net))
                out.done.add(owner)
                surfaced += 1
        # Then dog-bones: the deeper signals, outer first, then the planes.
        deep = [b for b in signals if b.ring >= surface]
        plane = [b for b in array.balls if b.net in planes]
        for ball in sorted(deep, key=lambda b: (b.ring, b.row, b.column)) + plane:
            owner = (array.ref, ball.number)
            spots = _diagonals(ball, array)
            # A via of its own first. Copper of one net may touch, so a
            # free diagonal is one with no via on it and room for a hole.
            for spot in spots:
                stub = (ball.at, spot, half)
                if (
                    _r(spot) not in laid
                    and room.hole_clear(spot, drill, hole_gap)
                    and fits(ball.net, "all", (spot, spot, radius), owner)
                    and fits(ball.net, array.layer, stub, owner)
                ):
                    room.add(ball.net, "all", (spot, spot, radius), owner=owner)
                    room.add_hole((spot, spot, drill))
                    room.add(ball.net, array.layer, stub, owner=owner)
                    laid[_r(spot)] = ball.net
                    out.vias.append(Via(_r(spot), via[0], via[1], ball.net))
                    out.tracks.append(
                        Track(_r(ball.at), _r(spot), width, array.layer, ball.net)
                    )
                    out.done.add(owner)
                    vias += 1
                    break
            else:
                # Else a neighbour's via of its own net, by a stub alone.
                for spot in spots:
                    stub = (ball.at, spot, half)
                    if laid.get(_r(spot)) == ball.net and fits(
                        ball.net, array.layer, stub, owner
                    ):
                        room.add(ball.net, array.layer, stub, owner=owner)
                        out.tracks.append(
                            Track(_r(ball.at), _r(spot), width, array.layer, ball.net)
                        )
                        out.done.add(owner)
                        shared += 1
                        break
        for ball in signals + plane:
            if (array.ref, ball.number) not in out.done:
                left.append(f"{array.ref}.{ball.number}")
        report["surfaced"] = surfaced
        report["vias"] = vias
        report["shared"] = shared
        report["left"] = len(left)
        out.left += left
        out.arrays.append(report)
    return out


def _surface_route(
    ball: Ball, array: Array, lanes: int, width: float, space: float
) -> list[tuple[Point, Point]]:
    """A ball's way out on the component layer: a jog into its lane, then out.

    The outer ring goes straight out. A ball `k` rings in jogs at 45
    degrees into lane `k - 1` of the gap beside it, counted from its own
    column, then runs out along the gap past the rings outside it. The
    run ends one pitch past the outer ring, where the router takes it up.
    """
    ox, oy = dict(SIDES)[ball.side]
    ax, ay = -oy, ox
    px, py = array.pitch
    along, out = (px, py) if ball.side in ("north", "south") else (py, px)
    x, y = ball.at
    reach = (ball.ring + 1) * out
    if ball.ring == 0:
        return [((x, y), (x + ox * reach, y + oy * reach))]
    step = width + space
    offset = along / 2 - (lanes - 1) / 2 * step + (ball.ring - 1) * step
    if not 0 < offset < min(along, out):
        return []
    bend = (x + ax * offset + ox * offset, y + ay * offset + oy * offset)
    end = (x + ax * offset + ox * reach, y + ay * offset + oy * reach)
    return [((x, y), bend), (bend, end)]


def _diagonals(ball: Ball, array: Array) -> list[Point]:
    """The four centres of four balls round a ball, facing out from the array first."""
    px, py = array.pitch
    x, y = ball.at
    sx = 1.0 if x >= array.centre[0] else -1.0
    sy = 1.0 if y >= array.centre[1] else -1.0
    order = [(sx, sy), (sx, -sy), (-sx, sy), (-sx, -sy)]
    return [(x + dx * px / 2, y + dy * py / 2) for dx, dy in order]


def _pitch(values: Sequence[float]) -> float | None:
    """The lattice step of sorted coordinates, or None where they have none."""
    steps = [b - a for a, b in itertools.pairwise(values) if b - a > 1e-6]
    if not steps:
        return None
    return min(steps)


def _size_key(box: Rect, layer: str) -> tuple[float, float, str]:
    return (round(box[2] - box[0], 3), round(box[3] - box[1], 3), layer)


def _r(p: Point) -> Point:
    return (round(p[0], 4), round(p[1], 4))


Shape = Rect | tuple[Point, Point, float]


class _Room:
    """The copper already on the board, in square cells, for exact clearance checks."""

    def __init__(self, between: Callable[[str, str], float]) -> None:
        self.between = between
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        self.items: list[tuple[str, str, Shape, tuple[str, str] | None]] = []
        self.nets: set[str] = set()
        self.widest: dict[str, float] = {}
        self.holes: dict[tuple[int, int], list[Shape]] = defaultdict(list)

    def add_hole(self, shape: Shape) -> None:
        """Record a drill hole, a via's as a disc and a through pad's as its copper."""
        for key in _keys(_bounds(shape)):
            self.holes[key].append(shape)

    def hole_clear(self, at: Point, radius: float, gap: float) -> bool:
        """Whether a hole of this radius here keeps the gap from every other hole."""
        seen: set[int] = set()
        for key in _keys((at[0], at[1], at[0], at[1]), grow=radius + gap):
            for shape in self.holes.get(key, ()):
                if id(shape) in seen:
                    continue
                seen.add(id(shape))
                if _distance(at, at, shape) - radius < gap - 1e-9:
                    return False
        return True

    def add(
        self, net: str, layer: str, shape: Shape, owner: tuple[str, str] | None = None
    ) -> None:
        k = len(self.items)
        self.items.append((net, layer, shape, owner))
        if net not in self.nets:
            self.nets.add(net)
            self.widest.clear()
        for key in _keys(_bounds(shape)):
            self.cells[key].append(k)

    def clear(
        self,
        net: str,
        layer: str,
        shape: tuple[Point, Point, float],
        owner: tuple[str, str],
    ) -> bool:
        a, b, r = shape
        if net not in self.widest:
            # The widest clearance any net on the board asks of this one,
            # so the cells searched reach every shape that could be too near.
            self.widest[net] = max(
                (self.between(net, other) for other in self.nets), default=0.0
            )
        box = _bounds(shape)
        seen: set[int] = set()
        for key in _keys(box, grow=self.widest[net] + 1e-6):
            for k in self.cells.get(key, ()):
                if k in seen:
                    continue
                seen.add(k)
                other, on, theirs, whose = self.items[k]
                if other == net and net:
                    continue
                if whose == owner:
                    continue
                if not (layer == "all" or on == "all" or on == layer):
                    continue
                gap = self.between(net, other)
                if _distance(a, b, theirs) - r < gap - 1e-9:
                    return False
        return True


def _distance(a: Point, b: Point, shape: Shape) -> float:
    """From a segment's axis to a shape's copper, in mm."""
    if len(shape) == 4:
        box: Rect = shape  # type: ignore[assignment]
        return point_box(a, box) if a == b else segment_box(a, b, box)
    c, d, r = shape  # type: ignore[misc]
    if c == d:
        return point_segment(c, a, b) - r
    return segment_segment(a, b, c, d) - r


def _bounds(shape: Shape) -> Rect:
    if len(shape) == 4:
        return shape  # type: ignore[return-value]
    (ax, ay), (bx, by), r = shape  # type: ignore[misc]
    return (min(ax, bx) - r, min(ay, by) - r, max(ax, bx) + r, max(ay, by) + r)


def _keys(box: Rect, grow: float = 0.0) -> list[tuple[int, int]]:
    left, top, right, bottom = box
    return [
        (i, j)
        for i in range(
            math.floor((left - grow) / CELL), math.floor((right + grow) / CELL) + 1
        )
        for j in range(
            math.floor((top - grow) / CELL), math.floor((bottom + grow) / CELL) + 1
        )
    ]


def _escape_stage(work: Groundwork, laid: Prelaid) -> Prelaid:
    """The escape as a stage before routing (`kairo.pcb.stages`).

    The escapes neck to the narrowest class's width, as a designer necks
    down under an array; the via is the board's own. Signal layers are the
    copper layers no plane takes.
    """
    found = escape(
        work.outlines,
        work.places,
        work.pad_nets,
        work.planes,
        work.bounds,
        layers=len([c for c in work.stackup.copper if c not in work.plane_layers]),
        via=work.via,
        width=min((c.width for c in work.classes), default=0.25),
        clearance=work.clearance,
        gap=work.gap,
        fixed=laid.vias,
        fixed_tracks=laid.tracks,
        keepouts=work.keepouts,
    )
    return Prelaid(
        tuple(found.tracks),
        tuple(found.vias),
        frozenset(found.done),
        tuple(found.left),
        {"arrays": found.arrays},
    )


#: Every ball grid array's escape and dog-bones, before any other stage.
ESCAPE = PreRoute("escape", _escape_stage)
