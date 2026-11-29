"""Questions to ask of a drawn sheet, answered by Kairo where it can be.

A review shows the drawing beside a checklist. Kairo answers a question
from the drawing's geometry and the design's connections when those
settle it, and says so; a question only the picture can settle is left
for the model to answer from the image, and says that instead. Each
item names who answered it, so a report never passes off a model's
judgement as Kairo's.

Kairo's answers are of the sheets as its writer draws the design, the
same drawing the build wrote and checked; a design with sheets is
answered sheet by sheet.

Source: Analog Devices MT-101, "Decoupling Techniques": a local
capacitor at each supply pin. On a schematic, drawn beside the chip is
how a reader sees which chip it serves.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

from kairo.kicad.geometry import Box
from kairo.kicad.schematic_writer import WrittenSchematic
from kairo.kicad.sexpr import SList, parse
from kairo.library.grounding import Grounded
from kairo.library.kinds import PASSIVES, TERMINAL_LIBRARIES
from kairo.verify.layout import check_layout

#: Questions only the picture can settle, for the model to answer.
FOR_THE_MODEL = (
    "Does the circuit description read as what was asked for?",
    "Does any wire run through a part, or cross another where it could be "
    "read as a junction?",
    "Can each rail be followed by eye from where it comes in to what it feeds?",
)

Answer = Literal["yes", "no"]


def checklist(
    grounded: Grounded, sheets: Sequence[WrittenSchematic]
) -> list[dict[str, Any]]:
    """The review's questions, each answered by Kairo or left to the model.

    Args:
        grounded: The design with its pins resolved.
        sheets: The writer's drawing of it, one per sheet.

    Returns:
        One item per question: ``question``, ``by`` (``kairo`` or
        ``model``), and, for Kairo's, ``answer`` (``yes`` or ``no``) and
        ``detail``. A model's item has no answer: the model gives it.
    """
    items = [*_decoupling(grounded, sheets), _flow(grounded, sheets)]
    items += [_power_symbols(sheets), _overlaps(sheets)]
    items += [{"question": q, "by": "model"} for q in FOR_THE_MODEL]
    return items


def _kairo(question: str, ok: bool, detail: str) -> dict[str, Any]:
    answer: Answer = "yes" if ok else "no"
    return {"question": question, "by": "kairo", "answer": answer, "detail": detail}


def _decoupling(
    grounded: Grounded, sheets: Sequence[WrittenSchematic]
) -> list[dict[str, Any]]:
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    by_ref: dict[str, list[tuple[str, str]]] = {}
    for pin in grounded.pins:
        by_ref.setdefault(pin.ref, []).append((pin.net, pin.pin.electrical_type))
    capacitors = {
        ref: {net for net, _ in by_ref.get(ref, [])}
        for ref, part in design.components.items()
        if PASSIVES.get(part.lib_id, ("",))[0] == "C"
    }
    items: list[dict[str, Any]] = []
    for ref, part in design.components.items():
        pins = by_ref.get(ref, [])
        library = part.lib_id.split(":", 1)[0]
        # A capacitor on another sheet is not beside the chip, so each chip
        # is judged on its own sheet.
        sheet = next((w for w in sheets if ref in w.drawing.bodies), None)
        if len(pins) <= 2 or library in TERMINAL_LIBRARIES or sheet is None:
            continue
        bodies = sheet.drawing.bodies
        supplies = sorted(
            {net for net, kind in pins if kind == "power_in" and net not in grounds}
        )
        for net in supplies:
            question = f"Is a decoupling capacitor beside {ref}'s supply pin on {net}?"
            found = sorted(
                (_gap(bodies[ref], bodies[cap]), cap)
                for cap, nets in capacitors.items()
                if net in nets and nets & grounds and cap in bodies
            )
            if not found:
                items.append(
                    _kairo(
                        question,
                        False,
                        f"no capacitor joining {net} to ground is on {ref}'s sheet",
                    )
                )
                continue
            # Beside means the chip is the part a reader sees it with: no
            # part but another capacitor is drawn nearer to it. A distance
            # alone cannot say this, since stubs and labels set the room
            # between any two parts.
            others = [
                r
                for r in design.components
                if r in bodies and r != ref and r not in capacitors
            ]
            beside = [
                cap
                for gap, cap in found
                if all(_gap(bodies[cap], bodies[r]) > gap for r in others)
            ]
            gap, cap = found[0]
            if beside:
                detail = f"{beside[0]} is drawn nearer {ref} than any other part"
            else:
                closer = min(others, key=lambda r: _gap(bodies[cap], bodies[r]))
                detail = (
                    f"nearest is {cap}, {gap:.1f} mm from {ref} on the sheet, and "
                    f"{closer} is drawn nearer it, "
                    f"{_gap(bodies[cap], bodies[closer]):.1f} mm"
                )
            items.append(_kairo(question, bool(beside), detail))
    return items


def _flow(grounded: Grounded, sheets: Sequence[WrittenSchematic]) -> dict[str, Any]:
    question = "Does the sheet read left to right in the order of its blocks?"
    design = grounded.design
    back: list[str] = []
    runs: list[str] = []
    for written in sheets:
        bodies = written.drawing.bodies
        order = [
            block
            for block in design.placement.order
            if design.blocks.get(block)
            and all(ref in bodies for ref in design.blocks[block])
        ]
        if len(order) < 2:
            continue
        centres = [
            sum((bodies[r].left + bodies[r].right) / 2 for r in design.blocks[b])
            / len(design.blocks[b])
            for b in order
        ]
        tops = [min(bodies[r].top for r in design.blocks[b]) for b in order]
        bottoms = [max(bodies[r].bottom for r in design.blocks[b]) for b in order]
        back += [
            f"{order[i + 1]} is left of {order[i]}"
            for i in range(len(order) - 1)
            if centres[i + 1] <= centres[i] and tops[i + 1] < bottoms[i]
        ]
        runs.append(" then ".join(order))
    if not runs:
        return {
            "question": question + " (no block order given: judge it from the image)",
            "by": "model",
        }
    return _kairo(
        question,
        not back,
        "; ".join(back) or f"blocks run {'; '.join(runs)} from left to right",
    )


def _power_symbols(sheets: Sequence[WrittenSchematic]) -> dict[str, Any]:
    question = "Are the power and ground symbols upright?"
    turned: list[str] = []
    count = 0
    placed = [s for w in sheets for s in parse(w.text).root.lists("symbol")]
    for symbol in placed:
        lib_id = symbol.first("lib_id")
        if lib_id is None or not lib_id.values()[0].startswith("power:"):
            continue
        count += 1
        at = symbol.first("at")
        values = at.values() if at is not None else []
        angle = float(values[2]) if len(values) > 2 else 0.0
        if angle % 360:
            turned.append(
                f"{_value(symbol)} at ({values[0]}, {values[1]}) turned {angle:g} "
                "degrees"
            )
    detail = (
        f"all {count} upright"
        if not turned
        else f"{len(turned)} of {count} turned: " + "; ".join(turned)
    )
    return _kairo(question, not turned, detail)


def _overlaps(sheets: Sequence[WrittenSchematic]) -> dict[str, Any]:
    over = [
        f.message
        for written in sheets
        for f in check_layout(written.drawing)
        if f.code in ("E_TEXT_OVERLAP", "E_TEXT_AMBIGUOUS")
    ]
    return _kairo(
        "Is every label and value clear of the others, of parts and of wires?",
        not over,
        "; ".join(over[:5]) or "no text lies over another, a part, a wire or a pin",
    )


def _value(symbol: SList) -> str:
    for prop in symbol.lists("property"):
        values = prop.values()
        if len(values) > 1 and values[0] == "Value":
            return values[1]
    return "a power symbol"


def _gap(a: Box, b: Box) -> float:
    dx = max(0.0, b.left - a.right, a.left - b.right)
    dy = max(0.0, b.top - a.bottom, a.top - b.bottom)
    return math.hypot(dx, dy)
