"""The last pass over routed copper: the fewest, gentlest corners that fit.

The search lays a run cell by cell, and `copper` straightens it only where
one straight line is open, so a finished run can still hold what a person
would never draw: a staircase, a jog a fraction of a millimetre long, a
right angle with room to cut it. Each run between two fixed points (a pad,
a via, a junction) is drawn again here as the cheapest chain of octilinear
pieces, where a corner has a price in millimetres of track.

What a corner costs, and why a longer run never wins by much:

- An acute corner traps etchant, and its copper folds back on itself.
- A right angle is longer than the diagonal that cuts it. Its extra copper
  matters to a signal only at microwave edges, so it stays where nothing
  else fits.
- A 45 degree bend costs a little, so a run is not made of many.

Track length is what sets resistance, heat, loop area and cost, so it is
the unit the corners are priced in. A new shape is taken only where every
clearance holds by exact distance; widths, vias and ends never change.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from itertools import pairwise

from kairo.pcb.autoroute.grid import _distance, _Near, _Shape
from kairo.pcb.board_writer import Track, Via
from kairo.pcb.geometry import point_segment

type Point = tuple[float, float]
type Rect = tuple[float, float, float, float]

#: What a turn of 45, 90, 135 and 180 degrees costs, in mm of track.
_TURN = (0.0, 0.25, 1.5, 10.0, 20.0)
#: What a diagonal way out of a pad or via costs beside a straight one, in mm.
_SLANT = 0.1
#: How many of a run's corners one new piece may replace: enough for any
#: staircase, and it keeps the search linear in a run's length.
_REACH = 14
#: The shortest cut across a right angle worth drawing, in mm.
_LEAST_CUT = 0.2
#: Two points nearer than this are one, in mm.
_SAME = 1e-3


def smooth(
    tracks: Sequence[Track],
    vias: Sequence[Via],
    shapes: Sequence[_Shape],
    gap: Callable[[str, str], float],
    slack: float,
    inside: Rect,
) -> list[Track]:
    """Redraw each run with fewer and gentler corners where there is room.

    Args:
        tracks: The routed tracks.
        vias: The routed vias.
        shapes: The copper that was on the board before.
        gap: The clearance two nets keep, by name.
        slack: Room added to every clearance, in mm.
        inside: Where copper may be: left, top, right, bottom.

    Returns:
        The tracks, those of a run left as they were kept in place.
    """
    near = _Near(
        [
            *shapes,
            *(
                _Shape(v.net, "*", start=v.at, end=v.at, radius=v.size / 2)
                for v in vias
            ),
            *(track_shape(t) for t in tracks),
        ]
    )
    first = len(shapes) + len(vias)
    by_net: dict[str, list[int]] = {}
    for k, track in enumerate(tracks):
        by_net.setdefault(track.net, []).append(k)
    own: dict[str, list[_Shape]] = {}
    for shape in near.shapes[:first]:
        if shape.net in by_net:
            own.setdefault(shape.net, []).append(shape)
    out: dict[int, list[Track]] = {}
    for net, numbers in by_net.items():

        def fits(a: Point, b: Point, width: float, layer: str, net: str = net) -> bool:
            half = width / 2
            if not (
                inside[0] + half <= min(a[0], b[0])
                and inside[1] + half <= min(a[1], b[1])
                and max(a[0], b[0]) <= inside[2] - half
                and max(a[1], b[1]) <= inside[3] - half
            ):
                return False
            line = _Shape(net, layer, start=a, end=b)
            return (
                near.room_for(line, half, lambda other: gap(net, other) + slack)
                >= half - 1e-9
            )

        for layer in sorted({tracks[k].layer for k in numbers}):
            here = [k for k in numbers if tracks[k].layer == layer]
            fixed = [s for s in own.get(net, []) if s.layer in ("*", layer)]
            for run in _runs(tracks, here, fixed):
                corners, widths, used = run
                drawn = _redrawn(corners, widths, layer, fits)
                others = [tracks[k] for k in here if k not in used]
                if drawn is None or not _still_joined(
                    drawn, corners, widths, others, fixed
                ):
                    continue
                fresh = [Track(a, b, w, layer, net) for a, b, w in drawn]
                keep, *rest = sorted(used)
                out[keep] = fresh
                out.update({k: [] for k in rest})
                for k in used:
                    near.drop(first + k)
                for track in fresh:
                    near.add(track_shape(track))
    return [t for k, track in enumerate(tracks) for t in out.get(k, [track])]


def track_shape(track: Track) -> _Shape:
    """A track's copper."""
    return _Shape(
        track.net,
        track.layer,
        start=track.start,
        end=track.end,
        radius=track.width / 2,
    )


def _key(point: Point) -> tuple[int, int]:
    return (round(point[0] / _SAME), round(point[1] / _SAME))


type _Run = tuple[list[Point], list[float], list[int]]


def _runs(
    tracks: Sequence[Track], here: Sequence[int], fixed: Sequence[_Shape]
) -> list[_Run]:
    """One net's tracks on one layer as runs between points that must stay.

    A point stays if other than two tracks end there, if it is on the net's
    own pad, via or earlier copper, or if a track passes through it.

    Returns:
        Each run's corners, the width between each two, and its tracks.
    """
    ends: dict[tuple[int, int], list[int]] = {}
    for k in here:
        for point in (tracks[k].start, tracks[k].end):
            ends.setdefault(_key(point), []).append(k)

    def stays(point: Point) -> bool:
        if len(ends[_key(point)]) != 2:
            return True
        dot = _Shape("", "*", start=point, end=point)
        return any(_distance(dot, s) <= _SAME for s in fixed) or any(
            k not in ends[_key(point)]
            and point_segment(point, tracks[k].start, tracks[k].end) <= _SAME
            for k in here
        )

    held = {_key(p): stays(p) for k in here for p in (tracks[k].start, tracks[k].end)}
    seen: set[int] = set()
    runs: list[_Run] = []
    # From the points that stay first; what is left is closed on itself.
    for k in here:
        for start, end in (
            (tracks[k].start, tracks[k].end),
            (tracks[k].end, tracks[k].start),
        ):
            if k in seen or not held[_key(start)]:
                continue
            seen.add(k)
            corners, widths, used = [start, end], [tracks[k].width], [k]
            while not held[_key(corners[-1])]:
                onward = [n for n in ends[_key(corners[-1])] if n not in seen]
                if not onward:
                    break
                n = onward[0]
                seen.add(n)
                there = _key(tracks[n].start) == _key(corners[-1])
                corners.append(tracks[n].end if there else tracks[n].start)
                widths.append(tracks[n].width)
                used.append(n)
            if len(used) > 1:
                runs.append((corners, widths, used))
    return runs


def _heading(a: Point, b: Point) -> int:
    """Which eighth of a turn a piece runs along, to the nearest."""
    return round(math.atan2(b[1] - a[1], b[0] - a[0]) / (math.pi / 4)) % 8


def _turn(a: int, b: int) -> int:
    """How many eighths of a turn lie between two headings, 0 to 4."""
    apart = (a - b) % 8
    return min(apart, 8 - apart)


def _shapes_between(a: Point, b: Point) -> list[list[Point]]:
    """The octilinear ways from one point to another with at most one bend."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    wide, tall = abs(dx), abs(dy)
    if min(wide, tall, abs(wide - tall)) <= _SAME / 10:
        return [[a, b]]
    slant = min(wide, tall)
    sx, sy = math.copysign(slant, dx), math.copysign(slant, dy)
    return [
        [a, (round(a[0] + sx, 4), round(a[1] + sy, 4)), b],
        [a, (round(b[0] - sx, 4), round(b[1] - sy, 4)), b],
    ]


type _Piece = tuple[Point, Point, float]


def _price(pieces: Sequence[_Piece]) -> float:
    """What a run costs: its length, its corners, and slanted ends."""
    ways = [_heading(a, b) for a, b, _ in pieces]
    return (
        sum(math.dist(a, b) for a, b, _ in pieces)
        + sum(_TURN[_turn(p, q)] for p, q in pairwise(ways))
        + _SLANT * (ways[0] % 2 + ways[-1] % 2)
    )


def _redrawn(
    corners: Sequence[Point],
    widths: Sequence[float],
    layer: str,
    fits: Callable[[Point, Point, float, str], bool],
) -> list[_Piece] | None:
    """The cheapest way through a run's corners, or None if it stands already.

    Each new piece runs from one of the run's corners to a later one,
    straight or with one bend, as wide as the widest track it replaces.
    """
    old = [
        (a, b, w)
        for (a, b), w in zip(pairwise(corners), widths, strict=True)
        if math.dist(a, b) > _SAME / 10
    ]
    if not old:
        return None
    last = len(corners) - 1
    open_: dict[tuple[Point, Point, float], bool] = {}

    def clear(piece: _Piece) -> bool:
        if piece not in open_:
            open_[piece] = fits(piece[0], piece[1], piece[2], layer)
        return open_[piece]

    # The cheapest way to each corner, by the heading it is reached with.
    best: list[dict[int, tuple[float, list[_Piece]]]] = [{} for _ in corners]
    best[0] = {-1: (0.0, [])}
    for i in range(last):
        if not best[i]:
            continue
        for j in range(i + 1, min(last, i + _REACH) + 1):
            width = max(widths[i:j])
            ways = [
                [(a, b, width) for a, b in pairwise(way)]
                for way in _shapes_between(corners[i], corners[j])
            ]
            if j == i + 1:
                ways.append([(corners[i], corners[j], widths[i])])
            for number, way in enumerate(ways):
                pieces = [p for p in way if math.dist(p[0], p[1]) > _SAME / 10]
                was = j == i + 1 and number == len(ways) - 1
                if not was and not all(clear(p) for p in pieces):
                    continue
                for came, (cost, before) in best[i].items():
                    if not pieces:
                        total, way_in = cost, came
                    else:
                        way_in = _heading(pieces[-1][0], pieces[-1][1])
                        way_out = _heading(pieces[0][0], pieces[0][1])
                        total = cost + sum(math.dist(p[0], p[1]) for p in pieces)
                        total += sum(
                            _TURN[_turn(_heading(p[0], p[1]), _heading(q[0], q[1]))]
                            for p, q in pairwise(pieces)
                        )
                        total += _SLANT * (way_out % 2) if came < 0 else 0.0
                        total += _TURN[_turn(came, way_out)] if came >= 0 else 0.0
                        total += _SLANT * (way_in % 2) if j == last else 0.0
                    if way_in not in best[j] or total < best[j][way_in][0] - 1e-9:
                        best[j][way_in] = (total, [*before, *pieces])
    _, drawn = min(best[last].values(), key=lambda found: found[0])
    drawn = _joined(_cut_corners(drawn, clear))
    return drawn if _price(drawn) < _price(old) - 1e-6 else None


def _cut_corners(pieces: list[_Piece], clear: Callable[[_Piece], bool]) -> list[_Piece]:
    """Cut each right angle left with the longest diagonal that fits."""
    out = list(pieces[:1])
    for piece in pieces[1:]:
        a, corner, w1 = out[-1]
        _, b, w2 = piece
        if _turn(_heading(a, corner), _heading(corner, b)) == 2:
            before, after = math.dist(a, corner), math.dist(corner, b)
            cut = min(before, after)
            while cut >= _LEAST_CUT:
                p = _toward(corner, a, cut / before)
                q = _toward(corner, b, cut / after)
                slant = (p, q, max(w1, w2))
                if clear(slant):
                    out[-1] = (a, p, w1)
                    if math.dist(a, p) <= _SAME:
                        out.pop()
                        slant = (a, q, slant[2])
                    out.append(slant)
                    piece = (q, b, w2)
                    break
                cut /= 2
        if math.dist(piece[0], piece[1]) > _SAME:
            out.append(piece)
        elif out:
            out[-1] = (out[-1][0], piece[1], out[-1][2])
    return out


def _toward(start: Point, end: Point, part: float) -> Point:
    return (
        round(start[0] + (end[0] - start[0]) * part, 4),
        round(start[1] + (end[1] - start[1]) * part, 4),
    )


def _joined(pieces: Sequence[_Piece]) -> list[_Piece]:
    """Pieces that run straight on at one width made one."""
    out: list[_Piece] = []
    for a, b, w in pieces:
        if out and out[-1][2] == w and _heading(*out[-1][:2]) == _heading(a, b):
            start = out[-1][0]
            if point_segment(a, start, b) <= _SAME / 5:
                out[-1] = (start, b, w)
                continue
        out.append((a, b, w))
    return out


def _still_joined(
    drawn: Sequence[_Piece],
    corners: Sequence[Point],
    widths: Sequence[float],
    others: Sequence[Track],
    fixed: Sequence[_Shape],
) -> bool:
    """Whether all that met a run along its way still meets it.

    Its ends never move, so only what touched its middle is looked at:
    other tracks' ends, and the centres of the net's own pads and vias.
    """
    old = [(a, b, w) for (a, b), w in zip(pairwise(corners), widths, strict=True)]
    points = [p for t in others for p in (t.start, t.end)]
    points += [_middle(s) for s in fixed if s.polygon is None]

    def on(point: Point, pieces: Sequence[_Piece]) -> bool:
        return any(point_segment(point, a, b) <= w / 2 for a, b, w in pieces)

    return all(on(p, drawn) for p in points if on(p, old))


def _middle(shape: _Shape) -> Point:
    if shape.start is not None and shape.end is not None:
        return (
            (shape.start[0] + shape.end[0]) / 2,
            (shape.start[1] + shape.end[1]) / 2,
        )
    assert shape.box is not None
    return ((shape.box[0] + shape.box[2]) / 2, (shape.box[1] + shape.box[3]) / 2)
