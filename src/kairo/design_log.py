"""Why a design is as it is, kept with the project and shown beside its drawing.

A design may give a rationale for each part, net and block: the reason in
the designer's words and what it rests on. Kairo keeps it in the project
(`DESIGN_LOG`) and puts it beside the requirements' results and the drawn
sheet in one review, so a person, or the model before it reports, can see
each choice next to what Kairo found. Kairo checks none of it: no number
is read from a rationale, and every result in the review is Kairo's own.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from kairo.ir.models import WHOLE_DESIGN, Design, Rationale, split_pin
from kairo.library.kinds import TERMINAL_LIBRARIES
from kairo.units import format_quantity
from kairo.verify.requirements import RequirementResult

#: The log's file, within the project folder.
DESIGN_LOG = "kairo/design-log.json"
#: The review page's name, written beside the drawing it shows.
REVIEW_FILE = "review.md"
#: The most sentences a circuit's description gives, so a review stays small.
DESCRIBED = 40
#: What to look for in a review before reporting, in the order to look.
LOOK_FOR = (
    "The circuit in words says what was asked for.",
    "Each part's value reads right beside its reason, and the reason names "
    "the calculation, requirement or datasheet it rests on.",
    "Each checklist item Kairo answered no is fixed or explained; each item "
    "for the model is answered from the image, and reported as yours.",
    "A part under without_reason was chosen with no reason given: give one "
    "or say why none is needed.",
    "In the drawing: no text over a part, pin or wire; each block's parts "
    "together; the sheet reads in the order of placement.",
    "Each unverified result goes into the report with its to_resolve lines unchanged.",
)
_NOTE = (
    "Each reason is the designer's own account, kept as given: Kairo "
    "checked none of it and took no number from it. The requirements' "
    "results and the drawing are Kairo's."
)


def log_text(design: Design) -> str:
    """The design log's text: each reason with what it is about.

    Args:
        design: The design, with its rationale.

    Returns:
        JSON text, one entry per part, net, block or the whole design
        that has a reason, a part's entry also giving its symbol and
        value so the reason can be read against them.
    """
    entries = [_entry(design, name, why) for name, why in design.rationale.items()]
    return (
        json.dumps(
            {"design": design.design, "note": _NOTE, "rationale": entries},
            indent=1,
            ensure_ascii=False,
        )
        + "\n"
    )


def review(
    design: Design,
    results: Sequence[RequirementResult],
    images: Sequence[Path],
    checklist: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """One compact review of a design: results, parts and reasons, drawing.

    Args:
        design: The design as built.
        results: Each requirement's result, as Kairo worked it out.
        images: The drawn sheets.
        checklist: Questions to ask of the drawing, as
            `kairo.verify.checklist.checklist` gives them.

    Returns:
        JSON-ready data: each requirement's result; the unverified ones
        with their to_resolve lines; the circuit in words; each part with
        its value and reason; the other reasons; the parts given none;
        the drawing's files; the checklist; what to look for.
    """
    parts: list[dict[str, Any]] = []
    for ref, part in design.components.items():
        row: dict[str, Any] = {"ref": ref, "part": part.lib_id}
        if part.value is not None:
            row["value"] = part.value
        reason = design.rationale.get(ref)
        if reason is not None:
            row["why"] = reason.why
            if reason.rests_on:
                row["rests_on"] = list(reason.rests_on)
        parts.append(row)
    return {
        "design": design.design,
        "requirements": [
            {
                "requirement": result.index,
                "type": result.type,
                "status": result.status,
                "basis": result.basis,
                "summary": result.summary,
            }
            for result in results
        ],
        "unverified": [
            {
                "requirement": result.index,
                "type": result.type,
                "to_resolve": list(result.to_resolve),
            }
            for result in results
            if result.status == "unverified"
        ],
        "circuit": describe(design),
        "parts": parts,
        "reasons": [
            _entry(design, name, reason)
            for name, reason in design.rationale.items()
            if name not in design.components
        ],
        "without_reason": [
            ref for ref in design.components if ref not in design.rationale
        ],
        "images": [str(path) for path in images],
        "checklist": list(checklist),
        "look_for": list(LOOK_FOR),
        "note": _NOTE,
    }


def review_page(data: dict[str, Any], folder: Path) -> str:
    """The review as a Markdown page a person can open.

    Args:
        data: What `review` returned.
        folder: Where the page is written; images inside it are linked
            by name.

    Returns:
        The page's text.
    """
    lines = [f"# Review of {data['design']}", "", f"_{_NOTE}_", "", "## Requirements"]
    lines += ["", "| # | Type | Status | Basis | Summary |", "|---|---|---|---|---|"]
    lines += [
        f"| {r['requirement']} | {r['type']} | {r['status']} | {r['basis']} "
        f"| {_cell(r['summary'])} |"
        for r in data["requirements"]
    ]
    if data["unverified"]:
        lines += ["", "## Unverified", ""]
        for item in data["unverified"]:
            lines.append(f"- {item['requirement']} {item['type']}:")
            lines += [f"  - {line}" for line in item["to_resolve"]]
    lines += ["", "## The circuit in words", ""]
    lines += [f"- {sentence}" for sentence in data["circuit"]]
    lines += ["", "## Parts", "", "| Ref | Part | Value | Why | Rests on |"]
    lines.append("|---|---|---|---|---|")
    lines += [
        f"| {p['ref']} | {p['part']} | {_cell(p.get('value', ''))} "
        f"| {_cell(p.get('why', ''))} | {_cell('; '.join(p.get('rests_on', [])))} |"
        for p in data["parts"]
    ]
    if data["reasons"]:
        lines += ["", "## Other reasons", ""]
        lines += [
            f"- {r['kind']} {r['name']}: {r['why']}"
            + (f" (rests on: {'; '.join(r['rests_on'])})" if r["rests_on"] else "")
            for r in data["reasons"]
        ]
    if data["without_reason"]:
        lines += ["", f"Given no reason: {', '.join(data['without_reason'])}."]
    lines += ["", "## Drawing", ""]
    for image in data["images"]:
        path = Path(image)
        link = path.name if path.parent == folder else path.as_uri()
        lines.append(f"![{path.stem}]({link})")
    if not data["images"]:
        lines.append("No drawing: " + data.get("drawing", "KiCad drew none."))
    if data["checklist"]:
        lines += ["", "## Checklist", ""]
        for item in data["checklist"]:
            if item["by"] == "kairo":
                lines.append(
                    f"- {item['question']} Kairo: {item['answer']}, {item['detail']}."
                )
            else:
                lines.append(f"- {item['question']} For the model, from the image.")
    return "\n".join(lines) + "\n"


def describe(design: Design) -> list[str]:
    """The circuit in plain words, from its connections and stated values.

    Each rail is followed through chains of two-pin parts until the chain
    reaches a rail, ground, or a net where it branches; then each part of
    more pins is given with the net on each of its pins. Nothing is said
    that the design does not state: a part is named by its value, or by
    its symbol where it has none, and a pin by the name the design uses.

    Args:
        design: The design.

    Returns:
        One sentence each, at most `DESCRIBED`, the last saying how many
        more there would be.
    """
    pins_of: dict[str, list[tuple[str, str]]] = {}
    on_net: dict[str, list[str]] = {}
    for net, pins in design.connections.items():
        for text in pins:
            ref, pin = split_pin(text, design.components)
            pins_of.setdefault(ref, []).append((pin, net))
            on_net.setdefault(net, []).append(ref)
    # A connector is where the circuit meets the outside, not a step along
    # a chain, so it is given with its pins like a chip.
    two_pin = {
        ref
        for ref, pins in pins_of.items()
        if len(pins) == 2
        and design.components[ref].lib_id.split(":", 1)[0] not in TERMINAL_LIBRARIES
    }
    ends = {name for name, net in design.nets.items() if net.role != "signal"}
    done: set[str] = set()

    def chain(start: str, ref: str) -> str:
        words = [f"{_net(design, start)} reaches"]
        net = start
        while True:
            done.add(ref)
            (a, first), (b, second) = pins_of[ref]
            entered, left, nxt = (a, b, second) if first == net else (b, a, first)
            words.append(_part(design, ref, entered, left) + ", then")
            followers = [r for r in on_net[nxt] if r in two_pin and r not in done]
            if nxt in ends or len(on_net[nxt]) != 2 or len(followers) != 1:
                return " ".join(words) + f" {_net(design, nxt)}."
            ref, net = followers[0], nxt

    sentences: list[str] = []
    # Rails first, then what is left from its signal end, ground last.
    order = {"power": 0, "signal": 1, "ground": 2}
    for net in sorted(design.nets, key=lambda name: order[design.nets[name].role]):
        for ref in on_net.get(net, []):
            if ref in two_pin and ref not in done:
                sentences.append(chain(net, ref))
    for ref, pins in pins_of.items():
        if ref in two_pin:
            continue
        joined = ", ".join(f"{pin} on {_net(design, net)}" for pin, net in pins)
        open_pins = [
            pin
            for ref_open, pin in (
                split_pin(p, design.components) for p in design.no_connect
            )
            if ref_open == ref
        ]
        if open_pins:
            joined += f"; {', '.join(open_pins)} left open"
        sentences.append(f"{_part(design, ref)} has {joined}.")
    if len(sentences) > DESCRIBED:
        more = len(sentences) - DESCRIBED + 1
        sentences = [*sentences[: DESCRIBED - 1], f"And {more} more."]
    return sentences


def _net(design: Design, name: str) -> str:
    voltage = design.nets[name].voltage
    return f"{name} ({format_quantity(voltage)})" if voltage is not None else name


def _part(design: Design, ref: str, entered: str = "", left: str = "") -> str:
    part = design.components[ref]
    what = part.value or part.lib_id.split(":", 1)[1]
    # Pins by number (a resistor's 1 and 2) say nothing about direction.
    if entered and not (entered.isdigit() and left.isdigit()):
        what += f", {entered} to {left}"
    return f"{ref} ({what})"


def _entry(design: Design, name: str, reason: Rationale) -> dict[str, Any]:
    if name in design.components:
        part = design.components[name]
        kind, about = "part", {"part": part.lib_id, "value": part.value}
    elif name in design.nets:
        kind, about = "net", {}
    elif name in design.blocks:
        kind, about = "block", {"parts": list(design.blocks[name])}
    else:
        kind, about = WHOLE_DESIGN, {}
    return {
        "name": name,
        "kind": kind,
        **about,
        "why": reason.why,
        "rests_on": list(reason.rests_on),
    }


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")
