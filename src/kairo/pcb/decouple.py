"""Each decoupling capacitor joined straight to the supply pin it serves.

A local capacitor works through the loop its current runs: the supply
pin, the capacitor and the ground return. So it sits at the pin, joined
by the shortest path (Analog Devices MT-101, "Decoupling Techniques": a
local capacitor at each supply pin, as close to it as can be), and the
rest of the rail reaches the pin through the capacitor. A router left to
itself joins a rail by whatever tree is shortest, which may feed the pin
first and the capacitor by a branch. Kairo lays the pin's track to its
capacitor before routing, as a stage (`kairo.pcb.stages`): the router
then treats pin and capacitor as one piece of copper and joins the rest
of the rail to it. The capacitor's ground pad is dropped to the plane by
the fanout; where the rail is itself a plane, the pin is marked joined,
so the fanout gives its via to the capacitor and not the pin.

A track is laid only where a straight run clears every other net's
copper by the clearance the two nets keep, and stays within `REACH`;
the rest is left to the router.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence

from kairo.library.kinds import PASSIVES
from kairo.pcb.board_writer import Track
from kairo.pcb.geometry import point_segment, segment_box, segment_segment
from kairo.pcb.place import placed_pads
from kairo.pcb.rules import plain
from kairo.pcb.stages import Groundwork, Prelaid, PreRoute, Rect

#: The longest pin-to-capacitor track laid before routing, in mm. Kairo's
#: own choice: the placer seats a decoupler beside its pin, and a longer
#: run is one the router may lay better.
REACH = 5.0
#: How far off an axis or a diagonal a run may be and still be drawn on it,
#: in mm, its end moved that far within the capacitor's pad: a jog this
#: small would only add a bend.
SNAP = 0.05


def _centre(box: Rect) -> tuple[float, float]:
    # Rounded as the pours are, for a tidy board file.
    return (round((box[0] + box[2]) / 2, 4), round((box[1] + box[3]) / 2, 4))


def decouple(work: Groundwork, laid: Prelaid) -> Prelaid:
    """A track from each decoupler's supply pad to the nearest pin it serves.

    Args:
        work: The board's groundwork.
        laid: The copper laid so far, which a new track keeps clear of.

    Returns:
        The tracks, the chips' pins they joined, and a report naming each
        capacitor and its pin.
    """
    design = work.design
    roles = {name: net.role for name, net in design.nets.items()}
    edges: set[str] = set(design.board.edges) if design.board is not None else set()
    pads = {
        ref: placed_pads(outline, *work.places[ref])
        for ref, outline in work.outlines.items()
        if ref in work.places
    }
    caps: list[str] = []
    chips: list[str] = []
    for ref, part in sorted(design.components.items()):
        if ref not in pads:
            continue
        kind = PASSIVES.get(part.lib_id, ("", ""))[0]
        if kind == "C" and len(pads[ref]) == 2:
            caps.append(ref)
        elif not kind and ref not in edges and len(pads[ref]) >= 3:
            chips.append(ref)
    width_of = {net: c.width for c in work.classes for net in c.nets}
    narrowest = min((c.width for c in work.classes), default=0.25)
    tracks: list[Track] = []
    done: set[tuple[str, str]] = set()
    joined: list[str] = []
    for cap in caps:
        nets = work.pad_nets.get(cap, {})
        ends = [(num, box, layer, nets.get(num, "")) for num, box, layer in pads[cap]]
        power = [e for e in ends if roles.get(plain(e[3])) == "power"]
        ground = [e for e in ends if roles.get(plain(e[3])) == "ground"]
        if len(power) != 1 or len(ground) != 1:
            continue
        _, cap_box, layer, net = power[0]
        best: tuple[float, str, str, Rect] | None = None
        for chip in chips:
            for num, box, side in pads[chip]:
                if work.pad_nets.get(chip, {}).get(num) != net:
                    continue
                if side not in (layer, "all"):
                    continue
                gap = math.dist(_centre(box), _centre(cap_box))
                if gap <= REACH and (best is None or gap < best[0]):
                    best = (gap, chip, num, box)
        if best is None:
            continue
        _, chip, pin, pin_box = best
        width = min(
            width_of.get(net, narrowest),
            pin_box[2] - pin_box[0],
            pin_box[3] - pin_box[1],
            cap_box[2] - cap_box[0],
            cap_box[3] - cap_box[1],
        )
        for path in _paths(_centre(pin_box), _centre(cap_box), cap_box):
            run = [Track(p, q, width, layer, net) for p, q in itertools.pairwise(path)]
            if all(_clear(t, work, pads, laid, tracks) for t in run):
                tracks += run
                done.add((chip, pin))
                joined.append(f"{cap} to {chip}.{pin}")
                break
    return Prelaid(tuple(tracks), (), frozenset(done), (), {"joined": joined})


def _paths(
    a: tuple[float, float], b: tuple[float, float], pad: Rect
) -> list[list[tuple[float, float]]]:
    """Octilinear ways from a pin to a pad, fewest bends first.

    One run where the two lie on an axis or a diagonal, within `SNAP` (its
    end moved onto the line, still inside the pad); else a straight run
    from the pin and a diagonal into the pad, or a diagonal first: every
    bend 45 degrees, as the router draws them.
    """
    dx, dy = b[0] - a[0], b[1] - a[1]
    sx, sy = math.copysign(1.0, dx), math.copysign(1.0, dy)
    ends: list[tuple[float, float]] = []
    if abs(dx) < SNAP:
        ends.append((a[0], b[1]))
    if abs(dy) < SNAP:
        ends.append((b[0], a[1]))
    if abs(abs(dx) - abs(dy)) < SNAP:
        d = min(abs(dx), abs(dy))
        ends.append((a[0] + sx * d, a[1] + sy * d))
    for end in ends:
        if (
            pad[0] <= end[0] <= pad[2]
            and pad[1] <= end[1] <= pad[3]
            and math.dist(a, end) > 0
        ):
            return [[a, (round(end[0], 4), round(end[1], 4))]]
    d = min(abs(dx), abs(dy))
    straight_first = (round(b[0] - sx * d, 4), round(b[1] - sy * d, 4))
    diagonal_first = (round(a[0] + sx * d, 4), round(a[1] + sy * d, 4))
    return [[a, straight_first, b], [a, diagonal_first, b]]


def _clear(
    track: Track,
    work: Groundwork,
    pads: dict[str, list[tuple[str, Rect, str]]],
    laid: Prelaid,
    mine: Sequence[Track],
) -> bool:
    """Whether a track keeps every other net's clearance, and every keep-out."""
    half = track.width / 2
    a, b = track.start, track.end
    for ref, placed in pads.items():
        nets = work.pad_nets.get(ref, {})
        for num, box, side in placed:
            other = nets.get(num, "")
            if other == track.net or side not in (track.layer, "all"):
                continue
            if segment_box(a, b, box) < half + work.gap(track.net, other):
                return False
    for t in (*laid.tracks, *mine):
        if t.net == track.net or t.layer != track.layer:
            continue
        reach = half + t.width / 2 + work.gap(track.net, t.net)
        if segment_segment(a, b, t.start, t.end) < reach:
            return False
    for v in laid.vias:
        if v.net == track.net:
            continue
        if point_segment(v.at, a, b) < half + v.size / 2 + work.gap(track.net, v.net):
            return False
    return all(segment_box(a, b, box) >= half for box in work.keepouts)


#: The pins' tracks to their decouplers, before the fanout.
DECOUPLE = PreRoute("decouple", decouple)
