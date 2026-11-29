"""Routes on the grid drawn as tracks and vias, then made legal exactly.

Part of Kairo's router; the method is in the package's docstring.
"""

# The package is one module in layers: its private names are shared.
# pyright: reportPrivateUsage=false, reportUnusedFunction=false

from __future__ import annotations

import math
from array import array
from collections.abc import Callable, Mapping, Sequence
from itertools import pairwise

from kairo.pcb.autoroute.grid import _MOVES, Grid, _Near, _Net, _Shape
from kairo.pcb.board_writer import Track, Via
from kairo.pcb.geometry import Point
from kairo.pcb.specctra import NetClass

# -- copper --------------------------------------------------------------------


def _copper(
    grid: Grid,
    nets: Sequence[_Net],
    paths: Mapping[str, list[list[int]]],
    classes: Sequence[NetClass],
    foes: list[list[array[int]]],
    net_id: Mapping[str, int],
    via: tuple[float, float],
    use: array[int],
    claimed: Mapping[str, set[int]],
    steer: array[float] | None = None,
) -> tuple[list[Track], list[Via], list[tuple[str, int]]]:
    """Each run as straightened tracks, with a via at each layer change.

    Args:
        grid: The board's grid.
        nets: The nets.
        paths: Each net's runs.
        classes: Each net's width and clearance.
        foes: Each class's map of other nets' copper.
        net_id: Each net's number.
        via: The via's diameter and drill, in mm.
        use: The claims on every cell.
        claimed: Each net's own claimed cells.
        steer: Each cell's price for a net that follows tracks
            (`_off_corridor`): straightening leaves such a net beside them.

    Returns:
        The tracks, the vias, and for each (tracks first, then vias) the
        net and the index of the run that drew it.
    """
    tracks: list[Track] = []
    vias: list[Via] = []
    track_of: list[tuple[str, int]] = []
    via_of: list[tuple[str, int]] = []
    for net in nets:
        width = classes[net.klass].width
        number = net_id[net.name]
        for index, run in enumerate(paths.get(net.name, [])):
            legs: list[list[int]] = [[run[0]]]
            for a, b in pairwise(run):
                if grid.split(a)[2] != grid.split(b)[2]:
                    i, j, _ = grid.split(b)
                    vias.append(Via(grid.at(i, j), via[0], via[1], net.name))
                    via_of.append((net.name, index))
                    legs.append([b])
                else:
                    legs[-1].append(b)
            own = claimed.get(net.name, set())
            for leg in legs:
                layer = grid.layers[grid.split(leg[0])[2]]
                for chunk in _chunks(leg, net.neck):
                    # A chunk is necked when its own cells are; its first
                    # cell is shared with the chunk before it.
                    narrow = [net.neck[c] for c in chunk if c in net.neck]
                    necked = len(chunk) > 1 and chunk[1] in net.neck
                    drawn = min([width, *narrow]) if necked else width
                    corners = _straightened(
                        grid, chunk, foes[net.klass], number, use, own, steer
                    )
                    poly: list[Point] = []
                    limit = grid.pitch * 1.5
                    for a, b in pairwise(corners):
                        ga = grid.at(*grid.split(a)[:2])
                        gb = grid.at(*grid.split(b)[:2])
                        prefer = b in net.exact and a not in net.exact
                        points = _dogleg(
                            net.exact.get(a) or ga,
                            net.exact.get(b) or gb,
                            (gb[0] - ga[0], gb[1] - ga[1]),
                            jog_first=prefer,
                        )
                        prev = list(poly)
                        tail = points[1:] if prev and prev[-1] == points[0] else points
                        cand = _unfold_acute([*prev, *tail], limit)
                        if (
                            prev
                            and len(points) == 3
                            and _acute_count(cand) > _acute_count(prev)
                        ):
                            alt = _dogleg(
                                net.exact.get(a) or ga,
                                net.exact.get(b) or gb,
                                (gb[0] - ga[0], gb[1] - ga[1]),
                                jog_first=not prefer,
                            )
                            alt_tail = alt[1:] if prev[-1] == alt[0] else alt
                            cand_alt = _unfold_acute([*prev, *alt_tail], limit)
                            if _acute_count(cand_alt) < _acute_count(cand):
                                cand = cand_alt
                        poly = cand
                    for start, end in pairwise(_drop_collinear(poly)):
                        if start != end:
                            tracks.append(Track(start, end, drawn, layer, net.name))
                            track_of.append((net.name, index))
    return tracks, vias, track_of + via_of


#: The slope off a leg's heading that still reads as straight: half a degree.
_STRAIGHT = math.tan(math.radians(0.5))


def _dogleg(
    start: tuple[float, float],
    end: tuple[float, float],
    heading: tuple[float, float],
    jog_first: bool,
) -> list[tuple[float, float]]:
    """A leg from ``start`` to ``end`` as octilinear runs: one, or a long and a jog.

    The grid's leg runs along ``heading``, a multiple of 45 degrees; an end
    moved onto a pad's true axis is up to half a cell off it, and a
    straight line to it would run a degree or two off 45, which reads as
    a mistake. Instead the leg keeps ``heading`` and a short run at 45
    degrees to it takes up the offset, solved exactly: ``end - start`` as
    ``s * heading + t * side``, both lengths positive. The jog goes at the
    end that is not on a pad's axis (``jog_first`` when that is the start),
    so the run along the axis stays on it.
    """
    dx, dy = end[0] - start[0], end[1] - start[1]
    hx, hy = heading
    size = math.hypot(hx, hy)
    # Off the heading by less than half a degree reads as straight.
    if size == 0 or abs(dx * hy - dy * hx) / size <= _STRAIGHT * math.hypot(dx, dy):
        return [start, end]
    ux, uy = hx / size, hy / size
    best: tuple[float, float, float, float] | None = None
    for turn in (math.pi / 4, -math.pi / 4):
        cos, sin = math.cos(turn), math.sin(turn)
        vx, vy = ux * cos - uy * sin, ux * sin + uy * cos
        det = ux * vy - uy * vx
        s = (dx * vy - dy * vx) / det
        side = (ux * dy - uy * dx) / det
        if s >= 0 and side >= 0 and (best is None or side < best[1]):
            best = (s, side, vx, vy)
    if best is None:
        return [start, end]
    s, side, vx, vy = best
    if jog_first:
        bend = (start[0] + side * vx, start[1] + side * vy)
    else:
        bend = (start[0] + s * ux, start[1] + s * uy)
    return [start, (round(bend[0], 4), round(bend[1], 4)), end]


def _is_acute(p0: Point, p1: Point, p2: Point) -> bool:
    """Whether turning from ``p0 -> p1`` to ``p1 -> p2`` is sharper than 90 degrees."""
    v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
    v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
    if (v1x == 0 and v1y == 0) or (v2x == 0 and v2y == 0):
        return False
    return v1x * v2x + v1y * v2y < -1e-9


def _acute_count(poly: Sequence[Point]) -> int:
    return sum(
        _is_acute(poly[i - 1], poly[i], poly[i + 1]) for i in range(1, len(poly) - 1)
    )


def _intersect_lines(a0: Point, a1: Point, b0: Point, b1: Point) -> Point | None:
    """Intersection of infinite lines ``a0-a1`` and ``b0-b1``, or ``None``."""
    ax, ay = a1[0] - a0[0], a1[1] - a0[1]
    bx, by = b1[0] - b0[0], b1[1] - b0[1]
    det = ax * by - ay * bx
    if abs(det) < 1e-12:
        return None
    dx, dy = b0[0] - a0[0], b0[1] - a0[1]
    t = (dx * by - dy * bx) / det
    return (round(a0[0] + t * ax, 4), round(a0[1] + t * ay, 4))


def _is_octilinear(a: Point, b: Point) -> bool:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length == 0:
        return True
    off = min(abs(dx), abs(dy), abs(abs(dx) - abs(dy)) / math.sqrt(2.0))
    return off <= _STRAIGHT * length


def _same_dir(a: Point, b: Point, ref_a: Point, ref_b: Point) -> bool:
    return (b[0] - a[0]) * (ref_b[0] - ref_a[0]) + (b[1] - a[1]) * (
        ref_b[1] - ref_a[1]
    ) > 1e-12


def _unfold_acute(poly: list[Point], limit: float) -> list[Point]:
    """Remove interior acute hairpins introduced by adjacent off-grid doglegs."""
    pts = [p for k, p in enumerate(poly) if k == 0 or p != poly[k - 1]]
    changed = True
    while changed and len(pts) >= 3:
        changed = False
        for i in range(1, len(pts) - 1):
            if not _is_acute(pts[i - 1], pts[i], pts[i + 1]):
                continue
            if i >= 2 and i + 2 < len(pts):
                q = _intersect_lines(pts[i - 2], pts[i - 1], pts[i + 1], pts[i + 2])
                if (
                    q is not None
                    and math.dist(q, pts[i]) <= limit
                    and _same_dir(pts[i - 2], q, pts[i - 2], pts[i - 1])
                    and _same_dir(q, pts[i + 2], pts[i + 1], pts[i + 2])
                    and not _is_acute(pts[i - 2], q, pts[i + 2])
                    and (i < 3 or not _is_acute(pts[i - 3], pts[i - 2], q))
                    and (i + 3 >= len(pts) or not _is_acute(q, pts[i + 2], pts[i + 3]))
                ):
                    mid = [] if q in (pts[i - 2], pts[i + 2]) else [q]
                    pts = pts[: i - 1] + mid + pts[i + 2 :]
                    changed = True
                    break
            if (
                (
                    math.dist(pts[i - 1], pts[i]) <= limit
                    or math.dist(pts[i], pts[i + 1]) <= limit
                )
                and (
                    _is_octilinear(pts[i - 1], pts[i + 1])
                    or math.dist(pts[i - 1], pts[i + 1]) <= limit / 2.0
                )
                and (i < 2 or not _is_acute(pts[i - 2], pts[i - 1], pts[i + 1]))
                and (
                    i + 2 >= len(pts)
                    or not _is_acute(pts[i - 1], pts[i + 1], pts[i + 2])
                )
            ):
                pts = pts[:i] + pts[i + 1 :]
                changed = True
                break
    return pts


def _drop_collinear(poly: Sequence[Point]) -> list[Point]:
    """Drop duplicate and strictly forward-collinear interior points."""
    out: list[Point] = []
    for pt in poly:
        if out and out[-1] == pt:
            continue
        while len(out) >= 2:
            a, b = out[-2], out[-1]
            v1x, v1y = b[0] - a[0], b[1] - a[1]
            v2x, v2y = pt[0] - b[0], pt[1] - b[1]
            n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if (
                v1x * v2x + v1y * v2y > 0
                and abs(v1x * v2y - v1y * v2x) <= 1e-9 * n1 * n2
            ):
                out.pop()
            else:
                break
        out.append(pt)
    return out


def _legalize(
    tracks: list[Track],
    vias: Sequence[Via],
    shapes: Sequence[_Shape],
    gap: Callable[[str, str], float],
    slack: float,
    min_track: float,
) -> tuple[list[Track], int]:
    """Neck each track down to the room its neighbours leave, measured exactly.

    The grid measures clearance at cell centres; a track's true line (a
    jog onto a pad's axis, a diagonal past a corner) may come a little
    nearer. Each track is measured against every other net's copper,
    the pads and the routed tracks and vias, and where it is too near it
    is drawn narrower, as a designer necks a track past an obstacle, but
    never below the maker's least track. What still does not fit is left
    as it is, for the audit to report.

    Returns:
        The tracks, and how many were necked.
    """
    copper = list(shapes)
    copper += [
        _Shape(tr.net, tr.layer, start=tr.start, end=tr.end, radius=tr.width / 2)
        for tr in tracks
    ]
    copper += [
        _Shape(v.net, "*", start=v.at, end=v.at, radius=v.size / 2) for v in vias
    ]
    near = _Near(copper)
    out: list[Track] = []
    necked = 0
    for tr in tracks:
        line = _Shape(tr.net, tr.layer, start=tr.start, end=tr.end, radius=0.0)
        room = near.room_for(
            line,
            tr.width / 2,
            lambda other, me=tr.net: gap(me, other) + slack,
        )
        if room < tr.width / 2 and room * 2 >= min_track:
            width = math.floor(200 * room) / 100
            out.append(Track(tr.start, tr.end, width, tr.layer, tr.net))
            necked += 1
        else:
            out.append(tr)
    return out, necked


def _chunks(leg: list[int], neck: Mapping[int, float]) -> list[list[int]]:
    """A leg cut where it enters or leaves a necked stretch, sharing the cut cell."""
    if not neck:
        return [leg]
    chunks: list[list[int]] = [[leg[0]]]
    for a, b in pairwise(leg):
        if (a in neck) != (b in neck):
            chunks.append([a])
        chunks[-1].append(b)
    return [c for c in chunks if len(c) > 1] or [leg]


def _straightened(
    grid: Grid,
    leg: list[int],
    foes: list[array[int]],
    number: int,
    use: array[int],
    own: set[int],
    steer: array[float] | None = None,
) -> list[int]:
    """The fewest corners along a run whose straight octilinear shortcuts are open.

    With ``steer``, a shortcut must also leave the run beside what it
    follows: it may not cross more dear cells than the stretch it replaces.
    """
    if len(leg) < 3:
        return leg
    layer = grid.split(leg[0])[2]
    plane = grid.nx * grid.ny
    corners = [leg[0]]
    k = 0
    while k < len(leg) - 1:
        reach = k + 1
        for m in range(len(leg) - 1, k + 1, -1):
            if _open_line(
                grid, leg[k], leg[m], foes[layer], number, layer * plane, use, own
            ) and (steer is None or _stays_beside(grid, leg[k : m + 1], steer)):
                reach = m
                break
        corners.append(leg[reach])
        k = reach
    return corners


def _stays_beside(grid: Grid, stretch: list[int], steer: array[float]) -> bool:
    """Whether a straight line over a stretch of a run is no dearer than it."""
    ia, ja, layer = grid.split(stretch[0])
    ib, jb, _ = grid.split(stretch[-1])
    steps = max(abs(ib - ia), abs(jb - ja), 1)
    line = [
        grid.index(ia + (ib - ia) * s // steps, ja + (jb - ja) * s // steps, layer)
        for s in range(steps + 1)
    ]
    dear = sum(steer[cell] > 0 for cell in line)
    return dear <= sum(steer[cell] > 0 for cell in stretch)


def _open_line(
    grid: Grid,
    a: int,
    b: int,
    foe: array[int],
    number: int,
    offset: int,
    use: array[int],
    own: set[int],
) -> bool:
    ia, ja, _ = grid.split(a)
    ib, jb, _ = grid.split(b)
    di, dj = ib - ia, jb - ja
    if not (di == 0 or dj == 0 or abs(di) == abs(dj)):
        return False
    steps = max(abs(di), abs(dj))
    si, sj = (di > 0) - (di < 0), (dj > 0) - (dj < 0)
    move = _MOVES.index((si, sj)) if si or sj else 0
    graze = grid.grazes.get(number, {})
    for s in range(steps + 1):
        cell = (ja + s * sj) * grid.nx + ia + s * si
        if foe[cell] not in (0, number) and s not in (0, steps):
            return False
        node = offset + cell
        if use[node] - (1 if node in own else 0) > 0:
            return False
        # The corner rule the search keeps: no diagonal between two
        # blocked cells (read only where the step exists).
        if (
            si
            and sj
            and s < steps
            and foe[cell + si] not in (0, number)
            and foe[cell + sj * grid.nx] not in (0, number)
        ):
            return False
        if si and sj and s < steps:
            near = graze.get(node * 8 + move)
            if near is not None and any(n != number for n in near):
                return False
    return True
