"""Prove a whole design's chips against the datasheets Kairo keeps.

Each part that is not a plain passive or a connector is matched with a kept
datasheet, by its symbol's own link or by its part number on the title page,
and its figures and its symbol's pins are looked for in it
(`kairo.parts.evidence`). Nothing is fetched here: a part whose datasheet is
not kept is named as unproven, with the call that fetches it.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from kairo.ir.models import PARAMETERS, USER_STATED, Component
from kairo.library.grounding import Grounded
from kairo.library.kinds import is_terminal, is_testpoint, passive_kind
from kairo.library.reader import Symbol
from kairo.parts.evidence import (
    PROVABLE,
    Proof,
    Sheet,
    check_figures,
    check_pins,
    is_about,
    may_be_about,
    own_figures,
    read_sheet,
)
from kairo.parts.fetch import DATASHEETS
from kairo.parts.fill import NO_SOURCE
from kairo.parts.store import Fact
from kairo.units import Quantity, format_quantity, parse_quantity

#: The most lines of each kind an answer lists.
LISTED = 8
#: Ratings of a chip that hold in any circuit.
_ALWAYS = ("theta_ja", "t_j_max")
#: More that hold for a regulator. The dropout is not one: the safe figure is
#: for the full current, and would fail a design that draws less.
_REGULATORS = ("i_out_max", "i_q")
_NOT_LOOKED_UP = "Kairo cannot look this one up; read its page"


@dataclass
class Specs:
    """What is proven of a design's parts, and what is not.

    Attributes:
        proven: For each part, the names of what was found as stated.
        wrong: A line for each figure or pinout the datasheet contradicts.
        overruled: Those of `wrong` that the design says are the user's word.
        unproven: A line for each that could not be settled, with why.
        filled: A line for each part given figures the design left out.
    """

    proven: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    wrong: list[str] = field(default_factory=list[str])
    overruled: list[str] = field(default_factory=list[str])
    unproven: list[str] = field(default_factory=list[str])
    filled: list[str] = field(default_factory=list[str])

    def as_dict(self) -> dict[str, Any]:
        """The answer a model is given, with nothing in it that is empty."""
        out: dict[str, Any] = {}
        if self.filled:
            out["filled_from_the_datasheet"] = self.filled[:LISTED]
        if self.proven:
            out["proven"] = "; ".join(
                f"{ref}: {', '.join(names)}" for ref, names in self.proven.items()
            )
        for name, lines in (
            ("wrong", self.wrong),
            ("against_the_datasheet_on_the_users_word", self.overruled),
            ("unproven", self.unproven),
        ):
            if lines:
                out[name] = lines[:LISTED]
                if len(lines) > LISTED:
                    out[f"{name}_omitted"] = len(lines) - LISTED
        if self.wrong or self.unproven:
            out["note"] = (
                "Proven is read in the part's datasheet by Kairo. Wrong stops the "
                "build: correct it. Unproven is a guess until its page is read or "
                "the user confirms it: name each one to the user, and no result "
                "that rests on one as certain."
            )
        return out


def fill_from_sheets(
    design: dict[str, Any], symbol_of: Callable[[str], Symbol | None], cache: Path
) -> tuple[dict[str, Any], list[str]]:
    """Give a design's chips the ratings it leaves out, from their datasheets.

    Only figures that `kairo.parts.evidence.own_figures` is sure of, and only
    those that mean the same in every circuit (`_ALWAYS`, and `_REGULATORS`
    for a chip of KiCad's regulator libraries). A figure the design states is
    never replaced.

    Args:
        design: The design as data, before it is validated. It is not changed.
        symbol_of: The installed symbol of a ``lib_id``.
        cache: Kairo's cache folder, which holds the datasheets.

    Returns:
        A copy of the design with the figures in it, and a line for each part
        that took any.
    """
    components = design.get("components")
    shelf = _Shelf(cache / DATASHEETS)
    if not isinstance(components, dict) or not shelf.links:
        return design, []
    lines: list[str] = []
    out = copy.deepcopy(design)
    for ref, part in cast("dict[str, Any]", out["components"]).items():
        try:
            read = Component.model_validate(part)
        except ValidationError:
            continue  # The design is refused for this a step later.
        number = part_number(read)
        if (
            not number
            or passive_kind(read.lib_id, read.params) is not None
            or is_terminal(read.lib_id, read.params)
        ):
            continue
        symbol = symbol_of(read.lib_id)
        if symbol is None or len(symbol.pins) < 3:
            continue
        sheet, _ = shelf.sheet_for(number, symbol)
        if sheet is None:
            continue
        footprint = read.footprint or symbol.footprint
        found = own_figures(sheet, [number, footprint.rpartition(":")[2]])
        wanted = _ALWAYS
        if read.lib_id.startswith(("Regulator_Linear:", "Regulator_Switching:")):
            wanted += _REGULATORS
        params = part.setdefault("params", {})
        limits = part.setdefault("limits", {})
        given: list[str] = []
        for name in wanted:
            figure = found.get(name)
            if figure is None or name in params or name in limits:
                continue
            text = format_quantity(Quantity(figure.value, figure.unit))
            params[name] = text
            if figure.limit:
                limits[name] = figure.limit
            given.append(f"{name} {text} p.{figure.page}")
        if given:
            took = f"{sheet.name}: {', '.join(given)}"
            stated = part.get("source") or params.get("source") or NO_SOURCE
            part["source"] = f"{stated}; read by Kairo in {took}"
            params.pop("source", None)
            lines.append(f"{ref} from {took}")
    return out, lines


def prove(grounded: Grounded, cache: Path) -> Specs:
    """Look up every chip's figures and pins in the kept datasheets.

    Args:
        grounded: The design with its symbols.
        cache: Kairo's cache folder, which holds the datasheets.

    Returns:
        What was proven, contradicted and left open.
    """
    out = Specs()
    shelf = _Shelf(cache / DATASHEETS)
    for ref, part in grounded.design.components.items():
        symbol = grounded.symbols.get(ref)
        if (
            symbol is None
            or passive_kind(part.lib_id, part.params) is not None
            or is_terminal(part.lib_id, part.params)
            or is_testpoint(part.lib_id)
        ):
            continue
        _prove_part(out, shelf, ref, part, symbol)
    return out


def _prove_part(
    out: Specs, shelf: _Shelf, ref: str, part: Component, symbol: Symbol
) -> None:
    figures = {
        name: value.value
        for name, value in part.params.items()
        if isinstance(value, Quantity)
    }
    number = part_number(part)
    pins = [(pin.number, pin.name) for pin in symbol.pins]
    # A two-pin part's ends are told by its symbol, whatever its number.
    wants_pins = len(pins) > 2
    if not figures and not wants_pins:
        return
    names = ", ".join([*sorted(figures), *(["pins"] if wants_pins else [])])
    if not number:
        out.unproven.append(
            f"{ref} {names}: no part number is given (params.mpn), so there is "
            "nothing to check them against"
        )
        return
    sheet, why = shelf.sheet_for(number, symbol)
    if sheet is None:
        out.unproven.append(f"{ref} {names}: {why}")
        return
    hints = [number]
    footprint = part.footprint or symbol.footprint
    if footprint:
        hints.append(footprint.rpartition(":")[2])
    limits = dict(part.limits) if isinstance(part.limits, dict) else {}
    found: dict[str, Proof] = dict(check_figures(sheet, figures, limits, hints))
    for name in figures:
        if name not in PROVABLE:
            found[name] = Proof("unproven", _NOT_LOOKED_UP)
    if wants_pins:
        found["pins"] = check_pins(sheet, pins, hints)
    users_word = (
        "source" in part.model_fields_set
        and part.source.strip().lower().startswith(USER_STATED)
    )
    unsettled: dict[str, list[str]] = {}
    for name, proof in found.items():
        where = f"{sheet.name} p.{proof.page}" if proof.page else sheet.name
        shown = f"{ref} {name}"
        if name in figures:
            shown += f" {part.params[name]}"
        if proof.verdict == "proven":
            out.proven.setdefault(ref, []).append(
                f"{name} (the {proof.limit}: say so in limits)" if proof.limit else name
            )
        elif proof.verdict == "wrong":
            (out.overruled if users_word else out.wrong).append(
                f"{shown}: {proof.detail} ({where})"
            )
        else:
            unsettled.setdefault(f"{proof.detail} ({where})", []).append(name)
    out.unproven += [
        f"{ref} {', '.join(names)}: {why}" for why, names in unsettled.items()
    ]


def prove_facts(
    number: str, facts: Mapping[str, Fact], cache: Path
) -> dict[str, Proof]:
    """Look up figures about to be remembered for a part in its datasheet.

    Args:
        number: The maker's part number.
        facts: The figures by parameter name.
        cache: Kairo's cache folder, which holds the datasheets.

    Returns:
        What the datasheet says of each figure that is a quantity.
    """
    figures: dict[str, float] = {}
    for name, fact in facts.items():
        unit = PARAMETERS.get(name)
        if unit is not None:
            figures[name] = parse_quantity(fact.value, unit).value
    if not figures:
        return {}
    sheet, why = _Shelf(cache / DATASHEETS).sheet_for(number, None)
    if sheet is None:
        return dict.fromkeys(figures, Proof("unproven", why))
    limits = {name: fact.limit for name, fact in facts.items() if fact.limit}
    found = check_figures(sheet, figures, limits, [number])
    return {
        name: found.get(name, Proof("unproven", _NOT_LOOKED_UP)) for name in figures
    }


def part_number(part: Component) -> str:
    """The maker's part number a design gives a part, or empty.

    It is the ``mpn``, else a value or a symbol's name that reads as one: a
    symbol of a library of generic parts (``Device``) names a kind of part.
    """
    given = part.params.get("mpn")
    if isinstance(given, str) and given.strip():
        return given.strip()
    library, _, name = part.lib_id.partition(":")
    if part.value and _reads_as_number(part.value):
        return part.value.strip()
    if library not in ("Device", "") and _reads_as_number(name):
        return name
    return ""


def _reads_as_number(text: str) -> bool:
    bare = text.strip()
    return (
        len(bare) >= 4
        and " " not in bare
        and bare[0].isalnum()
        and any(c.isdigit() for c in bare)
        and sum(c.isalpha() for c in bare) >= 2
    )


class _Shelf:
    """The kept datasheets, found by link or by part number."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.links: dict[str, str] = {}
        try:
            records: object = json.loads(
                (folder / "index.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return
        if not isinstance(records, dict):
            return
        for link, record in cast("dict[str, Any]", records).items():
            if isinstance(record, Mapping):
                file = cast("Mapping[str, Any]", record).get("file")
                if isinstance(file, str):
                    self.links[_bare(link)] = file

    def sheet_for(self, number: str, symbol: Symbol | None) -> tuple[Sheet | None, str]:
        """The datasheet that names a part number, or why there is none.

        The symbol's own link comes first, but only if the sheet is for the
        part number: a symbol borrowed from another chip links that chip's.
        """
        link = symbol.datasheet if symbol is not None else ""
        linked = self.links.get(_bare(link)) if link else None
        own = symbol is not None and symbol.name.casefold() == number.casefold()
        files = [linked] if linked else []
        files += [f for f in dict.fromkeys(self.links.values()) if f != linked]
        near: list[str] = []
        problem = ""
        for file in files:
            path = self.folder / file
            try:
                if file == linked and own:
                    return read_sheet(path), ""
                if may_be_about(read_sheet(path, 2), number):
                    whole = read_sheet(path)
                    if is_about(whole, number):
                        return whole, ""
                    near.append(file)
            except (OSError, ValueError) as exc:
                problem = problem or str(exc)
        if near:
            return None, (
                f"{near[0]} is kept but does not print {number}, which may be "
                "another chip: give the full orderable number or fetch its own "
                "datasheet"
            )
        return None, (
            f"no datasheet titled for {number} is kept"
            + (f" ({problem})" if problem else "")
            + ": parts fetch_datasheet, then plan again"
        )


def _bare(link: str) -> str:
    """A link without its scheme and query, which differ between its copies."""
    return link.split("?")[0].split("://")[-1].removeprefix("www.").casefold()
