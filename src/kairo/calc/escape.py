"""How many rows of a ball grid array escape on each layer, by the BGA arithmetic.

The arithmetic is Wayne Pulliam's, "Designing with BGAs" (Jefferson Lab
EECAD, slides 17 to 28, "BGA Math"):

1. Subtract the pad from the ball pitch: the gap between two pads.
2. Count the traces that fit through that gap.
3. Add one for the outside row: that many rows escape on the component
   layer, the outer row straight out and each further row through the
   gaps of the rows outside it.
4. Do the same with the via in place of the pad: that many rows escape
   on the second layer, from the vias of the rows the first layer could
   not take.
5. Each further layer takes as many rows as traces fit between two vias.

Step 2 is the plain geometry behind the slides' drawings (slide 20: a
25 mil pad, 8.5 mil space, an 8 mil trace and 8.5 mil space make the
50 mil pitch): `n` traces of width `w` with space `s` on both sides
of each need `n * w + (n + 1) * s` of gap. The slides' worked cases
(1.27 mm and 1 mm pitch, plastic and ceramic) are the tests.

A dog-bone via sits at the centre of four balls; it fits there when the
diagonal between two balls leaves room for it and a space to each:
plain geometry again, for round pads.
"""

from __future__ import annotations

import math

#: Slack for a gap that holds exactly a whole number of traces, so a
#: rounding error in the millimetres does not lose one.
_SLACK = 1e-9


def traces_between(gap: float, width: float, space: float) -> int:
    """How many traces pass through a gap between two pads or two vias.

    Args:
        gap: The copper-free gap, edge to edge, in mm.
        width: The trace's width, in mm.
        space: The least copper-to-copper spacing, in mm.

    Returns:
        The most traces `n` with `n * width + (n + 1) * space` no more
        than the gap (Pulliam, slides 18 and 20); 0 where none fits.

    Raises:
        ValueError: If the width or the space is not positive.
    """
    if width <= 0 or space <= 0:
        raise ValueError("a trace's width and spacing must be positive")
    return max(0, math.floor((gap - space) / (width + space) + _SLACK))


def escape_rows(
    pitch: float, pad: float, via: float, width: float, space: float, layers: int
) -> tuple[int, ...]:
    """The rows of balls each signal layer escapes, the component layer first.

    Args:
        pitch: The ball pitch, in mm.
        pad: The ball's land diameter, in mm.
        via: The via's pad diameter, in mm.
        width: The trace's width, in mm.
        space: The least copper-to-copper spacing, in mm.
        layers: How many layers carry signals.

    Returns:
        One count per layer (Pulliam, slide 18): the traces between pads
        plus one on the first; the traces between vias plus one on the
        second; the traces between vias on each further layer.
    """
    if layers <= 0:
        return ()
    rows = [traces_between(pitch - pad, width, space) + 1]
    between_vias = traces_between(pitch - via, width, space)
    if layers >= 2:
        rows.append(between_vias + 1)
    rows += [between_vias] * (layers - 2)
    return tuple(rows)


def layers_needed(
    rings: int, pitch: float, pad: float, via: float, width: float, space: float
) -> int | None:
    """The fewest signal layers that escape every ring of an array.

    Args:
        rings: How many rings of balls deep the array's signals go.
        pitch: The ball pitch, in mm.
        pad: The ball's land diameter, in mm.
        via: The via's pad diameter, in mm.
        width: The trace's width, in mm.
        space: The least copper-to-copper spacing, in mm.

    Returns:
        The count (`escape_rows`), or None where no number of layers
        will do: no trace fits between two vias, so layers past the
        second add no rows.
    """
    if rings <= 0:
        return 0
    first, second = escape_rows(pitch, pad, via, width, space, 2)
    if rings <= first:
        return 1
    if rings <= first + second:
        return 2
    further = traces_between(pitch - via, width, space)
    if further == 0:
        return None
    return 2 + math.ceil((rings - first - second) / further)


def dog_bone_via(pitch_x: float, pitch_y: float, pad: float, space: float) -> float:
    """The widest via that fits at the centre of four round balls.

    Args:
        pitch_x: The ball pitch across, in mm.
        pitch_y: The ball pitch down, in mm.
        pad: The ball's land diameter, in mm.
        space: The least copper-to-copper spacing, in mm.

    Returns:
        The via's largest pad diameter, in mm: the diagonal between two
        balls, less a land and a spacing at each end. Not positive where
        no via fits.
    """
    return math.hypot(pitch_x, pitch_y) - pad - 2 * space
