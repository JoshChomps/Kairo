"""How well a routed board is drawn, beyond whether KiCad's DRC passes it.

A board can be electrically right and still poorly routed. Designers judge
copper by a few plain measures, and this module counts them from the board
file itself:

- each net's track length and via count: shorter, with fewer vias, is
  better, all else equal;
- every bend where two tracks of a net meet end to end, by the angle the
  track turns through: 45 degrees is how a designer bends a track; 90
  degrees concentrates current and field at the outer corner and is
  avoided where a 45 will do; a turn sharper than 90 (an acute angle)
  traps etchant and is a fault (IPC-2221B section 6.3 recommends avoiding
  sharp corners; it is common board practice for acid traps);
- a bend count per millimetre, so a zig-zag that a straight or diagonal
  run would replace shows up even where each bend is 45 degrees;
- a signal pair's skew, the difference of its two nets' longest runs.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from kairo.kicad.sexpr import SList, parse

Point = tuple[float, float]
#: A track: its net, its layer and its two ends.
Track = tuple[str, str, Point, Point]
#: How near a track's end must be to another to join it, in mm.
ON_TRACK = 0.001


@dataclass(frozen=True, slots=True)
class NetRouting:
    """One net's routed copper.

    Attributes:
        length: Its track length, in mm.
        vias: Its vias.
        bends: Its bends, by the angle turned through: 45, 90, or ``acute``
            for sharper than 90; other angles are counted under their own
            rounded value.
    """

    length: float
    vias: int
    bends: dict[str, int] = field(default_factory=dict[str, int])


@dataclass(frozen=True, slots=True)
class Evaluation:
    """A routed board's measures.

    Attributes:
        nets: Each routed net's measures.
        length: All tracks' length, in mm.
        vias: All vias.
        bends: All bends, by angle.
        bends_per_m: Bends per metre of track: lower reads as cleaner.
    """

    nets: dict[str, NetRouting]
    length: float
    vias: int
    bends: dict[str, int]
    bends_per_m: float


def evaluate(board_text: str) -> Evaluation:
    """Measure a board file's routed copper."""
    root = parse(board_text).root
    vias = [_text(n) for v in root.lists("via") if (n := v.first("net")) is not None]
    return measure(_tracks(root), vias)


def _tracks(root: SList) -> list[Track]:
    """A board file's tracks."""
    tracks: list[Track] = []
    for node in root.lists("segment"):
        start, end = node.first("start"), node.first("end")
        net, layer = node.first("net"), node.first("layer")
        if start is None or end is None or net is None or layer is None:
            continue
        a = (float(start.values()[0]), float(start.values()[1]))
        b = (float(end.values()[0]), float(end.values()[1]))
        tracks.append((_text(net), _text(layer), a, b))
    return tracks


def longest_run(tracks: Sequence[Track]) -> float | None:
    """The longest way along one net's tracks, end to end, in mm.

    For a net between two pads this is the signal's path; with a stub it
    is the longest path, stub included. Via barrels are not counted, since
    their length depends on the stackup and on the layers joined.

    Args:
        tracks: One net's tracks.

    Returns:
        The length, or None when the tracks are not one tree: a net in
        pieces (joined by a pour, say) or with a loop has no one path.
    """
    # Rounded as `measure` rounds: tracks meet to within a board file's
    # precision, not exactly.
    tracks = [(n, s, _rounded(a), _rounded(b)) for n, s, a, b in tracks]
    # A zero-length segment, or one copper drawn twice, is no extra path.
    spans = {
        frozenset((a, b))
        for track in tracks
        for _, _, a, b in _cut_at_junctions(track, tracks)
        if a != b
    }
    joins: dict[Point, list[tuple[Point, float]]] = {}
    for span in spans:
        a, b = tuple(span)
        length = math.dist(a, b)
        joins.setdefault(a, []).append((b, length))
        joins.setdefault(b, []).append((a, length))
    if not joins:
        return None

    def farthest(start: Point) -> tuple[Point, float, set[Point]]:
        best, reach = start, 0.0
        seen = {start}
        stack = [(start, 0.0)]
        while stack:
            here, far = stack.pop()
            if far > reach:
                best, reach = here, far
            for there, length in joins[here]:
                if there not in seen:
                    seen.add(there)
                    stack.append((there, far + length))
        return best, reach, seen

    one_end, _, reached = farthest(next(iter(joins)))
    edges = sum(len(ways) for ways in joins.values()) // 2
    if len(reached) != len(joins) or edges != len(joins) - 1:
        return None
    return round(farthest(one_end)[1], 3)


def _rounded(point: Point) -> Point:
    """A point to a micrometre."""
    return round(point[0], 3), round(point[1], 3)


def _cut_at_junctions(track: Track, tracks: Sequence[Track]) -> list[Track]:
    """A track cut wherever another track of its layer ends on it."""
    net, layer, a, b = track
    span = math.dist(a, b)
    cuts: set[Point] = set()
    for _, other_layer, start, end in tracks:
        if other_layer != layer:
            continue
        for point in (start, end):
            along = math.dist(a, point)
            if (
                ON_TRACK < along < span - ON_TRACK
                and abs(along + math.dist(point, b) - span) < ON_TRACK
            ):
                cuts.add(point)
    points = [a, *sorted(cuts, key=lambda p: math.dist(a, p)), b]
    return [(net, layer, p, q) for p, q in pairwise(points)]


def pair_skews(
    board_text: str, pairs: Mapping[str, tuple[str, str, float | None]]
) -> dict[str, dict[str, object]]:
    """Each signal pair's routed lengths and skew, against its limit.

    The skew is the difference of the two nets' longest runs (`longest_run`).

    Args:
        board_text: The board file.
        pairs: For each pair's name, its two nets and its limit in mm, or
            None if none was stated. A board file may name a net with its
            sheet path; a net matches by its last part.

    Returns:
        For each pair, ``lengths`` and ``skew`` in mm and a ``verdict``:
        ``pass``, ``fail``, or ``unverified`` with ``to_resolve`` when
        there is no limit or a net has no one path.
    """
    by_net: dict[str, list[Track]] = {}
    for track in _tracks(parse(board_text).root):
        by_net.setdefault(track[0].rsplit("/", 1)[-1], []).append(track)
    found: dict[str, dict[str, object]] = {}
    for name, (positive, negative, limit) in pairs.items():
        lengths = {n: longest_run(by_net.get(n, [])) for n in (positive, negative)}
        entry: dict[str, object] = {"lengths": lengths, "skew": None}
        one, other = lengths[positive], lengths[negative]
        if one is None or other is None:
            pieces = sorted(n for n, length in lengths.items() if length is None)
            entry["verdict"] = "unverified"
            entry["to_resolve"] = (
                f"{' and '.join(pieces)}: not one run of tracks, so no length"
            )
        else:
            skew = round(abs(one - other), 3)
            entry["skew"] = skew
            if limit is None:
                entry["verdict"] = "unverified"
                entry["to_resolve"] = f"{name} has no max_skew in board.pairs"
            else:
                entry["max_skew"] = limit
                entry["verdict"] = "pass" if skew <= limit else "fail"
        found[name] = entry
    return found


def measure(
    tracks: Sequence[tuple[str, str, tuple[float, float], tuple[float, float]]],
    vias: Sequence[str],
) -> Evaluation:
    """Measure routed copper given as tracks (net, layer, start, end) and vias' nets.

    The measure a board file gets from `evaluate`, for copper not yet
    written (a router's output in a benchmark).
    """
    segments: dict[str, list[tuple[tuple[float, float], tuple[float, float], str]]] = {}
    for net, layer, start, end in tracks:
        a = (round(start[0], 3), round(start[1], 3))
        b = (round(end[0], 3), round(end[1], 3))
        segments.setdefault(net, []).append((a, b, layer))
    vias_by: Counter[str] = Counter(vias)
    nets: dict[str, NetRouting] = {}
    for net, runs in segments.items():
        length = sum(math.dist(a, b) for a, b, _ in runs)
        nets[net] = NetRouting(round(length, 3), vias_by.get(net, 0), _bends(runs))
    for net, count in vias_by.items():
        if net not in nets:
            nets[net] = NetRouting(0.0, count)
    total = sum(n.length for n in nets.values())
    bends: Counter[str] = Counter()
    for n in nets.values():
        bends.update(n.bends)
    count = sum(bends.values())
    return Evaluation(
        nets,
        round(total, 1),
        sum(vias_by.values()),
        dict(bends),
        round(count / (total / 1000), 1) if total else 0.0,
    )


def _bends(
    runs: list[tuple[tuple[float, float], tuple[float, float], str]],
) -> dict[str, int]:
    """Each point where exactly two tracks of a net meet on one layer, by turn."""
    meeting: dict[tuple[tuple[float, float], str], list[tuple[float, float]]] = {}
    for a, b, layer in runs:
        meeting.setdefault((a, layer), []).append((b[0] - a[0], b[1] - a[1]))
        meeting.setdefault((b, layer), []).append((a[0] - b[0], a[1] - b[1]))
    found: Counter[str] = Counter()
    for directions in meeting.values():
        if len(directions) != 2:
            continue
        (x1, y1), (x2, y2) = directions
        # The angle between the two tracks leaving the point: 180 is straight
        # on; the turn is what is left of 180.
        between = math.degrees(
            math.acos(
                max(
                    -1.0,
                    min(
                        1.0,
                        (x1 * x2 + y1 * y2) / (math.hypot(x1, y1) * math.hypot(x2, y2)),
                    ),
                )
            )
        )
        turn = round(180 - between)
        if turn <= 1:
            continue
        if abs(turn - 45) <= 2:
            found["45"] += 1
        elif abs(turn - 90) <= 2:
            found["90"] += 1
        elif turn > 92:
            found["acute"] += 1
        else:
            found[str(turn)] += 1
    return dict(found)


def _text(node: SList) -> str:
    return str(node.values()[0])
