"""The seams of board layout: what each step is given and gives back.

Layout runs in steps: place, pour, lay fixed copper before routing, route,
then judge with KiCad. A step is written against the types here, not
against `kairo.pcb.layout`, which runs them; so the router, a new rule
for fixed copper, or a placer can be changed or added without touching
the steps around it, and without importing the module that drives them.

Copper laid before routing comes from a list of `PreRoute` stages run in
order. Each is given the board's `Groundwork` and the copper laid so far
(`Prelaid`): it lays its own pieces clear of that copper, marks the pads
it has joined so later stages leave them, and reports what it did under
its name. A ball grid array's escape and a plane's fanout are stages
today; a rule a designer follows (a decoupler's pad, capacitor and via in
that order, a ground pad dropped straight to its plane) is added as one
more stage, with its own tests and report, and the router takes the rest.

Layouts are compared by one `Score`, whatever made them: a portfolio of
router configurations (`kairo.pcb.make`), a placement tried against
another, or settings tuned over the corpus all keep the lower one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from kairo.ir import Design
from kairo.pcb.board_writer import PlacedPart, Stackup, Track, Via, Zone
from kairo.pcb.place import Outline
from kairo.pcb.specctra import NetClass

Rect = tuple[float, float, float, float]
Place = tuple[float, float, float]

#: A router: from the placed parts, the board's outline, its pours and its
#: layers, the copper already fixed and the classes, the tracks and vias
#: that join the rest.
Router = Callable[
    [
        Sequence[PlacedPart],
        Sequence[tuple[float, float]],
        Sequence[Zone],
        Stackup,
        Sequence[Via],
        Sequence[Track],
        Sequence[NetClass],
    ],
    tuple[list[Track], list[Via]],
]


def plane_layers(zones: Sequence[Zone]) -> dict[str, str]:
    """The layers given wholly to one net, with that net.

    A layer is a plane when every pour on it that is not local
    (``Zone.local``) is one net's; a local pour, such as a regulator's
    heat copper, neither makes a layer a plane nor stops it being one.
    """
    nets: dict[str, set[str]] = {}
    for zone in zones:
        if not zone.local:
            nets.setdefault(zone.layer, set()).add(zone.net)
    return {layer: next(iter(n)) for layer, n in nets.items() if len(n) == 1}


@dataclass(frozen=True, slots=True)
class Groundwork:
    """What every stage before routing reads about the board.

    Attributes:
        design: The design, for what its nets carry (current, voltage, role).
        outlines: Each placed part's footprint outline, by reference.
        places: Each part's x, y and turn on the sheet.
        pad_nets: Each part's pads' nets, by reference then pad number.
        planes: The nets carried by a whole layer's pour, in the pours'
            order, which a stage that visits them keeps.
        plane_layers: The layers given wholly to one net.
        bounds: The board's edge less its edge clearance, as left, top,
            right and bottom.
        stackup: The layers.
        classes: The routing classes, each with its width and clearance.
        gap: The clearance between two nets by KiCad's names.
        via: The board's via, diameter and drill.
        clearance: The board's clearance, for arithmetic that takes one.
        keepouts: Boxes no copper may touch.
    """

    design: Design
    outlines: Mapping[str, Outline]
    places: Mapping[str, Place]
    pad_nets: Mapping[str, Mapping[str, str]]
    planes: tuple[str, ...]
    plane_layers: frozenset[str]
    bounds: Rect
    stackup: Stackup
    classes: Sequence[NetClass]
    gap: Callable[[str, str], float]
    via: tuple[float, float]
    clearance: float
    keepouts: Sequence[Rect]


@dataclass(frozen=True, slots=True)
class Prelaid:
    """Copper laid before routing, by one stage or by all of them so far.

    Attributes:
        tracks: The tracks.
        vias: The vias.
        done: The pads joined, as reference and pad number; a later stage
            leaves them as they are.
        left: The pads a stage meant to join and could not, as `REF.PAD`.
        report: What a stage says about its work, for the board's summary.
    """

    tracks: tuple[Track, ...] = ()
    vias: tuple[Via, ...] = ()
    done: frozenset[tuple[str, str]] = frozenset()
    left: tuple[str, ...] = ()
    report: Mapping[str, Any] = field(default_factory=dict[str, Any])

    def joined(self, other: Prelaid) -> Prelaid:
        """This copper and another stage's, as the next stage sees them."""
        return Prelaid(
            (*self.tracks, *other.tracks),
            (*self.vias, *other.vias),
            self.done | other.done,
            (*self.left, *other.left),
        )


@dataclass(frozen=True, slots=True)
class PreRoute:
    """A stage that lays fixed copper before the router runs.

    Attributes:
        name: The stage's name, under which its report is kept.
        run: Given the groundwork and the copper laid so far, the stage's
            own copper. It must keep every clearance to what is laid, as
            the router's audit reads it; a piece it cannot lay cleanly is
            left to the router and named in `left`.
    """

    name: str
    run: Callable[[Groundwork, Prelaid], Prelaid]


@dataclass(frozen=True, slots=True, order=True)
class Score:
    """A layout's standing against others: the lower wins, field by field.

    The order is PLAN's portfolio rule (Phase 5): every connection made,
    then the fewest DRC errors, then the fewest vias, then the shortest
    copper, then the configuration tried first, so the choice is the same
    on every run.

    Attributes:
        unconnected: The connections KiCad found not made.
        errors: KiCad's DRC findings that block fabrication.
        vias: The vias.
        copper: The tracks' length, in mm.
        index: The configuration's place in the order tried.
    """

    unconnected: int
    errors: int
    vias: int
    copper: float
    index: int


def prelay(
    stages: Sequence[PreRoute], work: Groundwork, fixed: Prelaid
) -> tuple[Prelaid, dict[str, Prelaid]]:
    """Run the stages in order, each seeing the copper of those before it.

    Args:
        stages: The stages.
        work: The board's groundwork.
        fixed: Copper on the board before any stage, such as a pour's
            stitching vias.

    Returns:
        All the copper laid, the fixed copper included, and each stage's
        own, by name.

    Raises:
        ValueError: If two stages share a name.
    """
    names = [stage.name for stage in stages]
    if len(set(names)) != len(names):
        raise ValueError(f"stage names must differ: {names}")
    laid = fixed
    each: dict[str, Prelaid] = {}
    for stage in stages:
        own = stage.run(work, laid)
        each[stage.name] = own
        laid = laid.joined(own)
    return laid, each
