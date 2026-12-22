"""Heat copper on a linear regulator's tab.

A linear regulator turns its whole drop times its current into heat, and
most of it leaves through its tab into the board's copper: the larger
the copper on the tab, the lower the junction's rise over ambient (TI
AN-1028, SNVA036, "Maximum Power Enhancement Techniques for Power
Packages", which measures SOT-223 and TO-263 theta_JA against the copper
pad's area; TI's LM340 datasheet, SNOSBT0, "Heat sinking DDPAK/TO-263
and SOT-223 package parts": solder the tab to a copper plane). A designer
floods copper on the tab's net around it. Kairo does the same: a pour of
the tab's net over a box round the tab, on the tab's own layer, filled
solid so the heat is not choked by thermal spokes. KiCad fills it clear
of every other net and drops any piece the tab does not reach.

No number here enters a check: the junction temperature is still worked
out from the part's stated theta_JA (`kairo.verify.requirements`), which
a datasheet gives for its own test board.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from kairo.ir import Design
from kairo.pcb.board_writer import Zone
from kairo.pcb.place import Outline, placed_pads
from kairo.pcb.stages import Rect, plane_layers

#: How far the heat copper reaches past the tab on every side, in mm.
#: Kairo's own choice: on a SOT-223 it gives about 13 by 14 mm of copper
#: less what other nets keep, the order of the pads AN-1028 measures.
HEAT_REACH = 5.0
#: A pad is a tab when its area is at least this many times the next
#: largest pad's on the part: a SOT-223's tab is about four times a pin's.
TAB_RATIO = 2.0


def heat_copper(
    design: Design,
    outlines: Mapping[str, Outline],
    places: Mapping[str, tuple[float, float, float]],
    pad_nets: Mapping[str, Mapping[str, str]],
    zones: Sequence[Zone],
    bounds: Rect,
    clearance: float,
) -> list[Zone]:
    """A local pour on the tab of each linear regulator that has one.

    Args:
        design: The design, for which parts are linear regulators.
        outlines: Each placed part's footprint outline, by reference.
        places: Each part's x, y and turn on the sheet.
        pad_nets: Each part's pads' nets, by reference then pad number, by
            KiCad's names.
        zones: The pours already on the board: a tab whose net is already
            poured on its layer gets nothing more.
        bounds: The board's edge less its edge clearance.
        clearance: The pour's clearance to other nets, in mm.

    Returns:
        One solid local zone per tab, filled before the pours already
        there.
    """
    poured = {(z.net, z.layer) for z in zones}
    planes = plane_layers(zones)
    first = max((z.priority for z in zones), default=0) + 1
    made: list[Zone] = []
    for ref, part in design.components.items():
        if part.params.get("regulator") != "linear" or ref not in places:
            continue
        outline = outlines.get(ref)
        if outline is None:
            continue
        tab = _tab(placed_pads(outline, *places[ref]))
        if tab is None:
            continue
        number, box, layer = tab
        net = pad_nets.get(ref, {}).get(number)
        if not net or (net, layer) in poured or layer in planes:
            continue
        left, top, right, bottom = bounds
        # Rounded as the other pours are, for a tidy board file.
        x0 = round(max(left, box[0] - HEAT_REACH), 4)
        y0 = round(max(top, box[1] - HEAT_REACH), 4)
        x1 = round(min(right, box[2] + HEAT_REACH), 4)
        y1 = round(min(bottom, box[3] + HEAT_REACH), 4)
        made.append(
            Zone(
                net,
                layer,
                ((x0, y0), (x1, y0), (x1, y1), (x0, y1)),
                priority=first,
                clearance=clearance,
                solid=True,
                local=True,
            )
        )
    return made


def _tab(
    pads: Sequence[tuple[str, Rect, str]],
) -> tuple[str, Rect, str] | None:
    """The part's tab: a surface pad far larger than any other, if it has one."""
    surface = [p for p in pads if p[2] != "all"]
    if len(surface) < 2:
        return None

    def area(box: Rect) -> float:
        return (box[2] - box[0]) * (box[3] - box[1])

    ranked = sorted(surface, key=lambda p: area(p[1]), reverse=True)
    if area(ranked[0][1]) < TAB_RATIO * area(ranked[1][1]):
        return None
    return ranked[0]
