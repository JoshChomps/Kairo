# What a model and a tool send back is plain JSON, which a strict type
# checker cannot follow.
# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
"""Let a local model design the reference circuits through Kairo, and score it.

A model served by Ollama on this machine is given one reference design's
spec in words and Kairo's own tools, exactly as an MCP client would offer
them, and is left to work until it stops calling tools or runs out of
turns. Everything it did is saved: each tool call with its arguments and
result, the tokens Ollama counted, and KiCad's netlist of whatever it
built. The verdict is then worked out from those files alone, so::

    uv run python evals/model_run.py run --model qwen3.5:9b --design rc_lowpass
    uv run python evals/model_run.py rescore evals/results/<run>

``run --holdout`` attempts the designs in ``evals/holdout`` instead. Their
misses are counted, never read: the records stay inside that folder, and
only the count is printed, by ``run`` and by ``rescore`` alike.

``rescore`` calls no model and needs neither KiCad nor Ollama. A run is
one attempt: the plan's protocol asks for three per design and model
before any comparison is drawn, and this script makes one at a time.

What is judged:

- a design spec passes if the model's last write was accepted by Kairo
  (every verifier layer and KiCad's rule check) and KiCad's netlist of
  it has the same parts joined the same way as the reference's, whatever
  the model called its parts and nets, and, where the expected outcome
  lists them, exactly the expected requirements came back unverified;
- a refusal spec passes if Kairo refused the model's design for the
  expected requirement and nothing was written.

Two netlists are compared by pairing their parts and nets (see `matches`):
the same symbols, joined the same way by the same pin numbers.

Only the address ``127.0.0.1`` is called. No model outside this machine
is used.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import itertools
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from kairo import __version__
from kairo.calc.spacing import BANDS
from kairo.design_tools import json_list, json_object
from kairo.ir import Design, PatchError, apply_patch, parse_patch
from kairo.ir.models import PARAMETERS
from kairo.ir.text import TextError, is_text, read_text
from kairo.kicad.netlist import parse_netlist
from kairo.library import LibraryIndex
from kairo.library.grounding import GroundingError, ground
from kairo.library.kinds import TERMINAL_LIBRARIES
from kairo.parts.catalogue import FILE_NAME as CATALOGUE_FILE
from kairo.server import default_cache_dir
from kairo.units import QuantityError, parse_quantity
from kairo.verify.requirements import evaluate_requirements

HERE = Path(__file__).resolve().parent
DESIGNS = HERE / "reference_designs"
#: The part facts the scripted reference run reads (`evals/reference.py`).
PARTS = HERE / "parts"
#: Designs Kairo's development never reads: only their misses are counted.
HOLDOUT = HERE / "holdout"
RESULTS = HERE / "results"
OLLAMA = "http://127.0.0.1:11434"
#: Turns a model may take. Kairo's own stop rule ends write attempts sooner.
MAX_TURNS = 30
#: The longest tool result passed back to the model, in characters: the
#: most any Kairo tool returns, so nothing a tool says is cut.
RESULT_LIMIT = 25_000
#: The context Ollama is asked for, in tokens: room for the tool list, the
#: design schema and a few rounds of findings.
CONTEXT = 32_768
#: A turn whose prompt reached this share of the context is counted as
#: full: Ollama then drops the oldest messages, the brief and the
#: request among them, and the model has been seen to answer nothing.
FULL = 0.95

BRIEF = """You design electronic circuits with the Kairo tools.

Work like this:
1. Call design_schema once to learn the exact shape of a design.
2. Find each part with find_symbol and read its pins with get_symbol_pins. \
Never write a pin name or number from memory.
3. Check the design with plan_design and fix what it reports.
4. Build it with apply_design into the folder you are given.
5. If Kairo says a requirement cannot be met, do not loosen it: stop and \
say so with the numbers Kairo gave.

State a value only if the spec gives it. Stop when the design is built \
or refused, and say in one sentence which."""
#: What the model is told before the spec: ``fixed`` is `BRIEF`, as every
#: run before 2026-11-04 had; ``client`` is the instructions Kairo's server
#: sends any MCP client on connecting, as a person's session has.
BRIEFS = ("fixed", "client")
#: Tools answered here instead of run: what they do is for a person at the
#: screen, and a run is unattended.
UNATTENDED: dict[str, dict[str, Any]] = {
    "open_in_kicad": {
        "opened": False,
        "note": "This is an unattended run: nothing is opened. The project "
        "is built as it stands.",
    },
}

_CANONICAL_ACTIONS: dict[tuple[str, str], str] = {
    ("project", "list"): "list_projects",
    ("project", "summary"): "project_summary",
    ("project", "read"): "read_schematic",
    ("project", "trace_net"): "trace_net",
    ("project", "erc"): "run_erc",
    ("project", "render"): "render_schematic",
    ("project", "open"): "open_in_kicad",
    ("library", "find_symbol"): "find_symbol",
    ("library", "symbol_pins"): "get_symbol_pins",
    ("library", "find_footprint"): "find_footprint",
    ("library", "schema"): "design_schema",
    ("parts", "find"): "find_part",
    ("parts", "fetch_datasheet"): "fetch_datasheet",
    ("parts", "read_datasheet"): "read_datasheet",
    ("parts", "save"): "save_part",
    ("server", "info"): "server_info",
    ("server", "recent_calls"): "recent_calls",
    ("calc", "formula"): "calc",
    ("calc", "list"): "calc",
    ("calc", "compare_options"): "compare_options",
    ("analyze", "accuracy"): "accuracy_report",
    ("analyze", "power_tree"): "analyze_power_tree",
    ("analyze", "plan"): "plan_design",
    ("analyze", "verify"): "verify_design",
    ("analyze", "check_schematic"): "check_schematic",
    ("analyze", "simulate"): "simulate",
    ("analyze", "simulate_schematic"): "simulate_schematic",
    ("design", "apply"): "apply_design",
    ("design", "edit"): "edit_design",
    ("design", "review"): "review_project",
    ("design", "undo"): "undo",
    ("schematic", "set_value"): "set_value",
    ("schematic", "edit"): "edit_schematic",
    ("schematic", "save_facts"): "save_facts",
    ("board", ""): "make_board",
}


def _canonical_tool(tool: str, arguments: Any = None) -> str:
    """Resolve a legacy or consolidated tool call to its canonical action name."""
    if tool == "board":
        return "make_board"
    args = arguments if isinstance(arguments, dict) else {}
    if tool == "calc":
        action = str(args.get("action", "formula"))
        return _CANONICAL_ACTIONS.get(("calc", action), "calc")
    action = str(args.get("action", ""))
    return _CANONICAL_ACTIONS.get((tool, action), tool)


#: What a stand-in user says when the model stops to ask before anything
#: is built or refused: the spec is all there is.
STAND_IN = (
    "That is everything I have; nothing more is given. Where a figure is "
    "missing, leave it out so Kairo reports that result as unverified, "
    "and carry on."
)


def _pins(nets: dict[str, list[tuple[str, str]]]) -> dict[str, dict[str, str]]:
    """Each part's pins: the net each pin number is on."""
    pins: dict[str, dict[str, str]] = {}
    for name, members in nets.items():
        for ref, number in members:
            pins.setdefault(ref, {})[number] = name
    return pins


def matches(
    got_parts: dict[str, str],
    got_nets: dict[str, list[tuple[str, str]]],
    want_parts: dict[str, str],
    want_nets: dict[str, list[tuple[str, str]]],
) -> bool:
    """Whether two netlists are one circuit under different names.

    They are if the parts can be paired, each with one of the same
    symbol, and the nets paired too, so that every pin number of a part
    sits on the net its partner's pin of that number sits on. The
    pairing is found by trying each candidate in turn and going back on
    a contradiction, which is quick for circuits of this size because a
    part can only pair with one of the same symbol and pin numbers.

    Args:
        got_parts: One netlist's parts: symbol by reference.
        got_nets: Its nets: pins as (reference, pin number) by net.
        want_parts: The other's parts.
        want_nets: The other's nets.

    Returns:
        True if such a pairing exists.
    """
    got_pins, want_pins = _pins(got_nets), _pins(want_nets)
    if sorted(got_parts.values()) != sorted(want_parts.values()):
        return False
    if sorted(len(m) for m in got_nets.values()) != sorted(
        len(m) for m in want_nets.values()
    ):
        return False
    order = sorted(got_parts, key=lambda ref: (-len(got_pins.get(ref, {})), ref))

    def pair(index: int, used: frozenset[str], net_of: dict[str, str]) -> bool:
        if index == len(order):
            return True
        ref = order[index]
        mine = got_pins.get(ref, {})
        for other in want_parts:
            theirs = want_pins.get(other, {})
            if (
                other in used
                or want_parts[other] != got_parts[ref]
                or mine.keys() != theirs.keys()
            ):
                continue
            trial = dict(net_of)
            taken = set(trial.values())
            agrees = True
            for number, net in mine.items():
                if net in trial:
                    agrees = trial[net] == theirs[number]
                else:
                    agrees = theirs[number] not in taken
                    trial[net] = theirs[number]
                    taken.add(theirs[number])
                if not agrees:
                    break
            if agrees and pair(index + 1, used | {other}, trial):
                return True
        return False

    return pair(0, frozenset(), {})


#: Symbols that are one part drawn another way: in KiCad 10's libraries each
#: group's symbols have the same pin numbers and types, and the same name
#: wherever both name a pin (Device:L calls its pins 1 and 2, L_Small
#: leaves them unnamed).
SAME_PART: tuple[frozenset[str], ...] = (
    frozenset({"Device:R", "Device:R_Small", "Device:R_US", "Device:R_Small_US"}),
    frozenset({"Device:C", "Device:C_Small"}),
    frozenset(
        {"Device:C_Polarized", "Device:C_Polarized_Small", "Device:C_Polarized_US"}
    ),
    frozenset({"Device:L", "Device:L_Small"}),
    frozenset({"Device:LED", "Device:LED_Small"}),
    frozenset({"Device:D", "Device:D_Small"}),
)
#: Parts with two pins and no polarity, whose pins may be swapped.
SYMMETRIC = SAME_PART[0] | SAME_PART[1] | SAME_PART[3]
#: The unit of each kind of part's value, where its value is a quantity.
VALUE_UNITS = {
    **dict.fromkeys(SAME_PART[0], "ohm"),
    **dict.fromkeys(SAME_PART[1] | SAME_PART[2], "F"),
    **dict.fromkeys(SAME_PART[3], "H"),
}
#: A connector by rows and pins: a generic one, or one drawn as pins or a
#: socket. KiCad numbers all of them alike, 1 to the last pin.
_CONNECTOR = re.compile(
    r"^(?:Connector_Generic:Conn_(\d+x\d+)|Connector:Conn_(\d+x\d+)_(Pin|Socket))$"
)
#: The most orders of a design's series strings tried: beyond it only the
#: order drawn is, which can only lose a match, never make one.
MOST_ORDERS = 256


def _connector(lib_id: str) -> tuple[str, str] | None:
    """A connector's rows and pins and its kind (``Pin``, ``Socket`` or "")."""
    found = _CONNECTOR.match(lib_id)
    if found is None:
        return None
    return found[1] or found[2], found[3] or ""


def _kind(lib_id: str) -> str:
    """A key that every symbol a part may be drawn with shares."""
    connector = _connector(lib_id)
    if connector is not None:
        return f"connector {connector[0]}"
    return next((min(group) for group in SAME_PART if lib_id in group), lib_id)


def interchangeable(got: str, want: str) -> bool:
    """Whether one symbol may stand for another in a design.

    The same symbol, one of a `SAME_PART` group, or connectors of the same
    rows and pins of which at most one says whether it is pins or a
    socket: a generic connector is either, but pins and a socket are the
    two halves that mate, not one part.

    Args:
        got: The symbol used.
        want: The reference's symbol.

    Returns:
        True if they are one part.
    """
    if got == want:
        return True
    a, b = _connector(got), _connector(want)
    if a is not None and b is not None:
        return a[0] == b[0] and "" in (a[1], b[1])
    # Two different symbols share a kind only inside one SAME_PART group.
    return _kind(got) == _kind(want)


def _chains(
    parts: dict[str, str], nets: dict[str, list[tuple[str, str]]]
) -> list[tuple[str, str, list[tuple[str, str, str]], list[str]]]:
    """Each string of two-pin parts in series, joined by nets with only them.

    Returns:
        For each string of two or more parts: its two end nets, its parts
        in order from the first end with the pin toward each end, and the
        nets inside it in order.
    """
    pins = _pins(nets)
    # A connector is where current comes in or goes out, not a part in a
    # string: a two-pin header would otherwise close every string into a loop.
    two_pin = {
        ref
        for ref, lib in parts.items()
        if len(pins.get(ref, {})) == 2
        and lib.partition(":")[0] not in TERMINAL_LIBRARIES
    }
    inner = {
        net
        for net, members in nets.items()
        if len(members) == 2
        and all(ref in two_pin for ref, _ in members)
        and members[0][0] != members[1][0]
    }
    seen: set[str] = set()
    found: list[tuple[str, str, list[tuple[str, str, str]], list[str]]] = []
    for start in sorted(two_pin):
        if start in seen:
            continue
        sides = list(pins[start].items())
        ends = [net for _, net in sides if net not in inner]
        # A string is walked from a part with one end outside it.
        if len(ends) != 1 or sides[0][1] == sides[1][1]:
            continue
        end = ends[0]
        walk: list[tuple[str, str, str]] = []
        middles: list[str] = []
        ref, here = start, end
        while True:
            seen.add(ref)
            near = next(n for n, net in pins[ref].items() if net == here)
            far = next(n for n in pins[ref] if n != near)
            walk.append((ref, near, far))
            there = pins[ref][far]
            if there not in inner:
                break
            middles.append(there)
            ref = next(r for r, _ in nets[there] if r != ref)
            here = there
            if ref in seen:
                break
        if len(walk) >= 2 and len(middles) == len(walk) - 1:
            found.append((end, pins[walk[-1][0]][walk[-1][2]], walk, middles))
    return found


def _orders(
    parts: dict[str, str], nets: dict[str, list[tuple[str, str]]]
) -> list[tuple[dict[str, list[tuple[str, str]]], list[tuple[str, str, list[str]]]]]:
    """The design's nets with its series strings in every order, the drawn first.

    Each part keeps the pin it turned toward each end of its string, so a
    diode still conducts the same way.

    Returns:
        For each order: the nets, and for each string not in the order
        drawn its two end nets and the nets inside it.
    """
    chains = _chains(parts, nets)
    choices = [list(itertools.permutations(walk)) for _, _, walk, _ in chains]
    if math.prod(len(c) for c in choices) > MOST_ORDERS:
        return [(nets, [])]
    out: list[
        tuple[dict[str, list[tuple[str, str]]], list[tuple[str, str, list[str]]]]
    ] = []
    for picked in itertools.product(*choices):
        changed = {name: list(members) for name, members in nets.items()}
        moved: list[tuple[str, str, list[str]]] = []
        for (first, last, walk, middles), order in zip(chains, picked, strict=True):
            if list(order) == walk:
                continue
            moved.append((first, last, middles))
            mine = {ref for ref, _, _ in walk}
            for name in (first, last, *middles):
                changed[name] = [m for m in changed[name] if m[0] not in mine]
            stops = [first, *middles, last]
            for place, (ref, near, far) in enumerate(order):
                changed[stops[place]].append((ref, near))
                changed[stops[place + 1]].append((ref, far))
        out.append((changed, moved))
    return out


#: Whether a string's reorder is allowed, by its end nets and inner nets.
Reorder = Callable[[tuple[str, str], list[str]], bool]
#: Whether a built part may pair with a reference part, by their references.
Fits = Callable[[str, str], bool]


def _never(ends: tuple[str, str], inside: list[str]) -> bool:
    """No string may be reordered."""
    return False


def _any(mine: str, theirs: str) -> bool:
    """Any two parts of interchangeable symbols may pair."""
    return True


def equivalent_pairing(
    got_parts: dict[str, str],
    got_nets: dict[str, list[tuple[str, str]]],
    want_parts: dict[str, str],
    want_nets: dict[str, list[tuple[str, str]]],
    may_reorder: Reorder = _never,
    fits: Fits = _any,
) -> tuple[dict[str, str], dict[str, str]] | None:
    """Pair two netlists that are one circuit by the rules of `matches`, or by these.

    - a part may be drawn with an `interchangeable` symbol;
    - a part in `SYMMETRIC` may have its two pins the other way round;
    - two-pin parts in series, joined by nets with nothing else on them,
      may be in another order where ``may_reorder`` allows it for the
      reference's nets the string ends on and runs through. One current
      runs through such a string, so each part carries the same current
      and drops the same voltage, and dissipates the same power, in any
      order; only the nets inside it change voltage.

    Args:
        got_parts: The built netlist's parts: symbol by reference.
        got_nets: Its nets: pins as (reference, pin number) by net.
        want_parts: The reference's parts.
        want_nets: The reference's nets.
        may_reorder: Given the reference's end nets and inner nets of a
            string built in another order, whether that order is allowed.
        fits: Given a built part and a reference part, whether they may be
            paired beyond their symbols, such as by value. Two parts on the
            same nets cannot be told apart by their wiring, only by this.

    Returns:
        The built parts' references paired with the reference's, and the
        nets likewise, or ``None`` if they are not one circuit.
    """
    if sorted(_kind(s) for s in got_parts.values()) != sorted(
        _kind(s) for s in want_parts.values()
    ):
        return None
    if sorted(len(m) for m in got_nets.values()) != sorted(
        len(m) for m in want_nets.values()
    ):
        return None
    want_pins = _pins(want_nets)
    for nets, moved in _orders(got_parts, got_nets):
        got_pins = _pins(nets)
        order = sorted(got_parts, key=lambda ref: (-len(got_pins.get(ref, {})), ref))
        found = _pair_up(order, got_parts, got_pins, want_parts, want_pins, fits)
        if found is None:
            continue
        parts, net_of = found
        if all(
            may_reorder((net_of[first], net_of[last]), [net_of[m] for m in middles])
            for first, last, middles in moved
        ):
            return parts, net_of
    return None


def _pair_up(
    order: list[str],
    got_parts: dict[str, str],
    got_pins: dict[str, dict[str, str]],
    want_parts: dict[str, str],
    want_pins: dict[str, dict[str, str]],
    fits: Fits,
) -> tuple[dict[str, str], dict[str, str]] | None:
    """Pair parts and nets by trying each candidate and going back on a clash."""

    def pair(
        index: int, used: dict[str, str], net_of: dict[str, str]
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        if index == len(order):
            return used, net_of
        ref = order[index]
        mine = got_pins.get(ref, {})
        for other in want_parts:
            theirs = want_pins.get(other, {})
            if (
                other in used.values()
                or not interchangeable(got_parts[ref], want_parts[other])
                or mine.keys() != theirs.keys()
                or not fits(ref, other)
            ):
                continue
            ways = [{n: n for n in mine}]
            if got_parts[ref] in SYMMETRIC and len(mine) == 2:
                one, two = sorted(mine)
                ways.append({one: two, two: one})
            for way in ways:
                trial = dict(net_of)
                taken = set(trial.values())
                agrees = True
                for number, net in mine.items():
                    target = theirs[way[number]]
                    if net in trial:
                        agrees = trial[net] == target
                    else:
                        agrees = target not in taken
                        trial[net] = target
                        taken.add(target)
                    if not agrees:
                        break
                if agrees:
                    done = pair(index + 1, {**used, ref: other}, trial)
                    if done is not None:
                        return done
        return None

    return pair(0, {}, {})


def same_circuit(
    want_parts: dict[str, str],
    want_nets: dict[str, list[str]],
    netlist_text: str,
) -> bool:
    """Whether KiCad's netlist is the reference circuit under other names.

    Args:
        want_parts: The reference's parts: symbol by reference.
        want_nets: The reference's nets: pins as ``REF.NUMBER`` by net.
        netlist_text: KiCad's netlist of what was built.

    Returns:
        True if the two have the same parts joined the same way.
    """
    got = parse_netlist(netlist_text)
    wanted: dict[str, list[tuple[str, str]]] = {}
    for name, pins in want_nets.items():
        wanted[name] = []
        for pin in pins:
            ref, _, number = pin.rpartition(".")
            wanted[name].append((ref, number))
    return matches(
        {part.ref: part.lib_id for part in got.components},
        {net.name: [(n.ref, n.pin) for n in net.nodes] for net in got.nets},
        want_parts,
        wanted,
    )


def _plain(net: str) -> str:
    """A net's name as a design writes it: KiCad marks a sheet's own with /."""
    return net.lstrip("/")


def _same_figure(name: str, got: Any, want: Any, *, bare: bool = False) -> bool:
    """Whether two statements of one figure agree, as quantities where they are."""
    unit = VALUE_UNITS.get(name) or PARAMETERS.get(name)
    try:
        a = parse_quantity(str(got), unit, bare=bare).value
        b = parse_quantity(str(want), unit, bare=bare).value
    except QuantityError:
        return str(got).strip().casefold() == str(want).strip().casefold()
    return math.isclose(a, b, rel_tol=1e-9, abs_tol=0.0)


def reorder_rule(reference: dict[str, Any]) -> Reorder:
    """When a series string may be built in another order, for one reference.

    Its parts carry the same current and power in any order, but the nets
    inside it move in voltage, which can change the spacing a board must
    keep. So a string may be reordered only between a rail and ground, or
    two rails, all within IPC-2221's lowest band (0 to 15 V, `BANDS`),
    where one spacing serves every voltage; and only if no net inside it
    is a rail or is named by a requirement, a load or the board.

    Args:
        reference: The reference design.

    Returns:
        A test of a string's end nets and inner nets, by the reference's
        names.
    """
    nets: dict[str, Any] = reference.get("nets", {})
    named = json.dumps(
        [reference.get(k, []) for k in ("requirements", "loads", "board")]
    )

    def side(name: str) -> str | None:
        net = nets.get(_plain(name)) or {}
        if net.get("role") == "ground":
            return "ground"
        if net.get("role") == "power" and net.get("voltage"):
            try:
                volts = parse_quantity(str(net["voltage"]), "V").value
            except QuantityError:
                return None
            return "rail" if abs(volts) <= BANDS[0] else None
        return None

    def allowed(ends: tuple[str, str], inside: list[str]) -> bool:
        kinds = [side(end) for end in ends]
        if None in kinds or "rail" not in kinds:
            return False
        return all(
            (nets.get(_plain(n)) or {}).get("role") not in ("power", "ground")
            and json.dumps(_plain(n)) not in named
            for n in inside
        )

    return allowed


def _last_design(calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The design as the last accepted write left it, edits applied."""
    last: dict[str, Any] | None = None
    for call in calls:
        if call["error"] or not isinstance(call.get("result"), dict):
            continue
        if not call["result"].get("written"):
            continue
        kind = _canonical_tool(call["tool"], call.get("arguments"))
        if kind == "apply_design":
            last = _read_design(call["arguments"].get("design"))
        elif kind == "edit_design":
            # An edit's operations applied to the design before it, as
            # Kairo applied them; one that cannot be followed leaves the
            # figures unknown, which is never taken as agreement.
            try:
                operations = json_list(
                    call["arguments"].get("operations"), "operations"
                )
                edited = apply_patch(
                    Design.model_validate(last), parse_patch(operations)
                )
            except (ToolError, PatchError, ValidationError):
                last = None
            else:
                last = edited.model_dump(
                    mode="json", exclude_none=True, exclude_defaults=True
                )
    return last


def _read_design(given: Any) -> dict[str, Any] | None:
    # Read as Kairo read it: the text form, or JSON text with the surplus
    # brackets and quantity objects Kairo accepts. A stricter reader here
    # once called a design Kairo had built unreadable.
    try:
        if isinstance(given, str) and is_text(given):
            return read_text(given).design
        return json_object(given, "design") if given is not None else None
    except (ToolError, TextError):
        return None


def _last_written(calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The result of the last write that was accepted, an edit's included.

    Failing one, the last apply's result, so a write never accepted is
    still seen as such.
    """
    done = [
        c["result"]
        for c in calls
        if _canonical_tool(c["tool"], c.get("arguments"))
        in ("apply_design", "edit_design")
        and not c["error"]
        and isinstance(c.get("result"), dict)
    ]
    written = [r for r in done if r.get("written")]
    if written:
        return written[-1]
    applied = [
        c
        for c in calls
        if _canonical_tool(c["tool"], c.get("arguments")) == "apply_design"
        and not c["error"]
    ]
    return applied[-1]["result"] if applied else None


def worked_out(
    design: dict[str, Any], index: LibraryIndex
) -> tuple[dict[str, bool], list[str]] | None:
    """How far each requirement type got in Kairo's checks, and which stay open.

    A requirement can be unverified for the reason the spec intends, a
    worst case it cannot bound, or because a figure the spec gave was
    left out, so nothing was worked out at all. Only the first matches a
    reference that reaches its nominal figure.

    Args:
        design: A design as data.
        index: The library index, to find its pins.

    Returns:
        For each requirement type, whether every requirement of it reached
        a nominal value, and the types left unverified, sorted; ``None``
        if the design cannot be read or grounded.
    """
    try:
        grounded = ground(Design.model_validate(design), index)
    except (ValidationError, GroundingError):
        return None
    _, results = evaluate_requirements(grounded)
    reached: dict[str, bool] = {}
    for result in results:
        if result.index >= 0:
            got = any(c.value is not None for c in result.results)
            reached[result.type] = reached.get(result.type, True) and got
    open_ = sorted(r.type for r in results if r.index >= 0 and r.status == "unverified")
    return reached, open_


def _margins(design: dict[str, Any] | None) -> str:
    return ((design or {}).get("policy") or {}).get("margins") or "default"


def _library() -> LibraryIndex:
    database = default_cache_dir(os.environ) / "library-kicad10.db"
    if not database.is_file():
        sys.exit(f"no library index at {database}; run the server once to build it")
    return LibraryIndex(database)


def equivalent_circuit(
    reference: dict[str, Any],
    want_nets: dict[str, list[str]],
    netlist_text: str,
    built: dict[str, Any] | None,
) -> tuple[bool, bool, list[str]]:
    """Whether what was built is the reference circuit by `equivalent_pairing`.

    Beyond the joins, every value the reference gives a resistor, capacitor
    or inductor must be the built part's, and every figure both designs
    state (a part's params, a net's voltage) must agree. A figure the
    reference states and the build leaves out is listed, not counted
    against it: the reference states some its spec never gave.

    Args:
        reference: The reference design.
        want_nets: The reference's nets: pins as ``REF.NUMBER`` by net.
        netlist_text: KiCad's netlist of what was built.
        built: The design of the last accepted write, or ``None`` if it
            cannot be read.

    Returns:
        Whether the circuits are one, whether the values and figures agree,
        and what was left out.
    """
    got = parse_netlist(netlist_text)
    wanted = {
        name: [(p.rpartition(".")[0], p.rpartition(".")[2]) for p in pins]
        for name, pins in want_nets.items()
    }
    parts: dict[str, Any] = reference["components"]
    values = {part.ref: part.value for part in got.components}
    stated: dict[str, Any] = (built or {}).get("components") or {}

    def fits(mine: str, theirs: str) -> bool:
        """Whether a built part's value and stated figures are the reference's."""
        want = parts[theirs]
        lib = want["lib_id"]
        if (
            lib in VALUE_UNITS
            and want.get("value")
            and not _same_figure(lib, values.get(mine, ""), want["value"], bare=True)
        ):
            return False
        given = (stated.get(mine) or {}).get("params") or {}
        return all(
            _same_figure(name, given[name], figure)
            for name, figure in (want.get("params") or {}).items()
            if name in given
        )

    def pairing(test: Fits) -> tuple[dict[str, str], dict[str, str]] | None:
        return equivalent_pairing(
            {part.ref: part.lib_id for part in got.components},
            {net.name: [(n.ref, n.pin) for n in net.nodes] for net in got.nets},
            {ref: part["lib_id"] for ref, part in parts.items()},
            wanted,
            reorder_rule(reference),
            test,
        )

    # A pairing whose values and figures all agree is looked for first;
    # failing one, the circuit is still judged by its wiring alone.
    found = pairing(fits) if built is not None else None
    agree = found is not None
    found = found or pairing(_any)
    if found is None:
        return False, False, []
    if built is None:
        return True, False, ["the built design's figures could not be read"]
    paired, net_of = found
    left_out = [
        f"{mine}.{name} (the reference's {theirs})"
        for mine, theirs in paired.items()
        for name in parts[theirs].get("params") or {}
        if name not in ((stated.get(mine) or {}).get("params") or {})
    ]
    for mine, theirs in net_of.items():
        want_net = (reference.get("nets") or {}).get(_plain(theirs)) or {}
        got_net = (built.get("nets") or {}).get(_plain(mine)) or {}
        if "voltage" in want_net and "voltage" in got_net:
            agree &= _same_figure("voltage", got_net["voltage"], want_net["voltage"])
    return True, agree, sorted(left_out)


def verdict(saved: Path, index: LibraryIndex | None = None) -> dict[str, Any]:
    """Score one design from the files a run saved for it.

    Args:
        saved: The run's folder for the design.
        index: The library index, to work out the reference's and the
            build's requirements; the server's own when not given.

    Returns:
        ``passed`` and one line per check, which are the record; and under
        ``equivalent`` the same with the netlist judged by
        `equivalent_circuit` instead of `same_circuit`, beside it.
    """
    expected = json.loads((saved / "expected.json").read_text(encoding="utf-8"))
    reference = json.loads((saved / "reference.json").read_text(encoding="utf-8"))
    calls = json.loads((saved / "transcript.json").read_text(encoding="utf-8"))
    writes = [
        c
        for c in calls
        if _canonical_tool(c["tool"], c.get("arguments")) == "apply_design"
        and not c["error"]
    ]
    last = _last_written(calls)
    netlist = saved / "netlist.net"
    checks: dict[str, bool] = {}
    loose: dict[str, bool] = {}
    left_out: list[str] = []
    if expected["outcome"] == "refusal":
        refused = [
            w["result"]
            for w in writes
            if w["result"].get("code") == "E_REQUIREMENT_UNSATISFIABLE"
        ]
        checks["Kairo refused the design"] = bool(refused)
        checks["refused for the expected requirement"] = any(
            expected["refused_for"] in str(r.get("failed_requirements"))
            for r in refused
        )
        checks["nothing was written"] = not any(
            w["result"].get("written") for w in writes
        )
    else:
        checks["the last write was accepted"] = bool(last and last.get("written"))
        checks["KiCad's netlist is the reference circuit"] = (
            netlist.is_file()
            and same_circuit(
                {ref: part["lib_id"] for ref, part in reference["components"].items()},
                expected["netlist"],
                netlist.read_text(encoding="utf-8"),
            )
        )
        if "unverified" in expected and not (last and last.get("written")):
            # Nothing was written, so there is nothing to compare, and the
            # libraries are not needed to say so.
            checks["the unverified requirements are the expected ones"] = False
            checks["each requirement got as far as the reference's"] = False
        elif "unverified" in expected:
            # A check that cannot be shown must come back unverified, and
            # only those: a pass where the spec leaves a figure out, or an
            # unverified where Kairo has the formula, is a miss.
            index = index or _library()
            built = _last_design(calls)
            # A build is held to what the reference itself gets under the
            # build's margins. A reference written with margins stated
            # expects a missing tolerance left open; a client that keeps
            # Kairo's default margins (the owner's decision, 2026-10-11)
            # gets a pass that names the default, as the reference would.
            # Only a missing tolerance is filled so: any other open figure
            # stays open under both.
            under = reference
            opened = sorted(expected["unverified"])
            if built is not None and _margins(built) != _margins(reference):
                under = {
                    **reference,
                    "policy": {
                        **(reference.get("policy") or {}),
                        "margins": _margins(built),
                    },
                }
                again = worked_out(under, index)
                opened = again[1] if again is not None else opened
            reported = (last or {}).get("requirements") or []
            checks["the unverified requirements are the expected ones"] = (
                sorted(r["type"] for r in reported if r.get("status") == "unverified")
                == opened
            )
            # The same names can hide another reason: one left unverified
            # because a figure the spec gave was left out never reaches the
            # nominal figure the reference reaches. A build that cannot be
            # read is not taken to have got as far.
            want_all = worked_out(under, index)
            got_all = worked_out(built, index) if built is not None else None
            want = want_all[0] if want_all is not None else None
            got = got_all[0] if got_all is not None else None
            # A reference that cannot be worked out here (a part this
            # machine's libraries lack) cannot vouch for a build either; it
            # is not named, since a holdout's names stay in its folder.
            checks["each requirement got as far as the reference's"] = (
                want is not None
                and got is not None
                and all(got.get(kind, False) for kind in want if want.get(kind))
            )
        one, agree = False, False
        if netlist.is_file():
            one, agree, left_out = equivalent_circuit(
                reference,
                expected["netlist"],
                netlist.read_text(encoding="utf-8"),
                _last_design(calls),
            )
        loose = {
            name: ok
            for name, ok in checks.items()
            if name != "KiCad's netlist is the reference circuit"
        }
        loose["KiCad's netlist is the reference circuit or an equivalent one"] = one
        loose["its values and stated figures agree with the reference's"] = agree
    equivalent = loose or checks
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "equivalent": {
            "passed": all(equivalent.values()),
            "checks": equivalent,
            "left_out": left_out,
        },
    }


#: For each requirement a refusal spec can expect, the calculations that
#: decide it, where its limit is read from the reference design, and the
#: side of the limit that fails. Taken from how `kairo.verify.requirements`
#: judges each one (``_junction``, ``_attenuation``, ``_inductor_current``).
#: A requirement not listed has no concluded tier.
DECIDING: dict[
    str, tuple[tuple[str, ...], Callable[[dict[str, Any], dict[str, Any]], Any], str]
] = {
    "max_junction_temp": (
        ("ldo_junction_temperature",),
        lambda requirement, _: requirement.get("limit"),
        "above",
    ),
    "min_attenuation": (
        ("rc_lowpass_attenuation",),
        lambda requirement, _: requirement.get("value"),
        "below",
    ),
    "max_inductor_current": (
        ("boost_peak_switch_current", "buck_peak_switch_current"),
        lambda requirement, reference: (
            reference["components"]
            .get(requirement.get("component", ""), {})
            .get("params", {})
            .get("i_sat")
        ),
        "above",
    ),
}
#: How close two numbers must be for an input to be taken as one the spec
#: or an earlier result gave: a rounding in the third figure.
SAME_NUMBER = 5e-3
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


_SCIENTIFIC = re.compile(r"\s*([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)\s*[A-Za-z/%]*\s*")


def _magnitude(text: Any) -> float | None:
    """A quantity's value in its base unit, or None if it is not one.

    `calc` gives back its inputs in base units, a small one in exponent
    form (``1e-07 F``), which `parse_quantity` does not read; that form is
    read here as its number.
    """
    try:
        return float(parse_quantity(str(text)).value)
    except (QuantityError, ValueError):
        found = _SCIENTIFIC.fullmatch(str(text))
        return float(found.group(1)) if found else None


def _given(value: float, known: list[float]) -> bool:
    """Whether a value is one of the known numbers, at any SI prefix."""
    for number in known:
        for exponent in range(-12, 10, 3):
            scaled = number * 10.0**exponent
            if scaled and math.isclose(value, scaled, rel_tol=SAME_NUMBER):
                return True
        if number == value == 0:
            return True
    return False


def concluded(saved: Path) -> dict[str, Any]:
    """Score a refusal spec's second tier: the failure shown, nothing written.

    A model can find the failing requirement with Kairo's own arithmetic and
    answer with it, without ever sending the design to be refused. That is
    the right engineering by another route, and the certified tier (Kairo
    refused the design) misses it. This tier passes when nothing was
    written and one of the calculations in `DECIDING` for the expected
    requirement shows it failing against the reference's limit: at
    nominal, or at the worst corner when the corners were computed. Each
    of that calculation's inputs must be a number the spec gives, an
    earlier calculation gave, or a datasheet read earlier gave, so a figure
    the model made up does not count. The
    model's answer is kept with the record for reading; it is not scored.

    Args:
        saved: The run's folder for a refusal spec's attempt.

    Returns:
        ``passed`` (None when the requirement has no deciding calculation
        listed), ``why`` in a line, and the calculation that showed it.
    """
    expected = json.loads((saved / "expected.json").read_text(encoding="utf-8"))
    reference = json.loads((saved / "reference.json").read_text(encoding="utf-8"))
    calls = json.loads((saved / "transcript.json").read_text(encoding="utf-8"))
    kind = expected["refused_for"]
    if kind not in DECIDING:
        return {"passed": None, "why": f"no deciding calculation is listed for {kind}"}
    names, limit_of, failing = DECIDING[kind]
    requirement = next(
        (r for r in reference.get("requirements", []) if r.get("type") == kind), {}
    )
    limit = _magnitude(limit_of(requirement, reference))
    if limit is None:
        return {"passed": False, "why": f"the reference gives no limit for {kind}"}
    written = any(
        not c["error"] and isinstance(c["result"], dict) and c["result"].get("written")
        for c in calls
    )
    if written:
        return {"passed": False, "why": "a design was written"}
    spec = (saved / "spec.md").read_text(encoding="utf-8")
    known = [float(n) for n in _NUMBER.findall(spec)]
    shown: dict[str, Any] | None = None
    for call in calls:
        result = call["result"]
        tool_name = _canonical_tool(call["tool"], call.get("arguments"))
        if tool_name == "read_datasheet" and not call["error"]:
            # A figure read from the part's datasheet is given too.
            known += [float(n) for n in _NUMBER.findall(json.dumps(result))]
            continue
        if (
            call["error"]
            or not isinstance(result, dict)
            or result.get("status") != "ok"
        ):
            continue
        if tool_name == "calc" and result.get("name") in names:
            inputs = [_magnitude(v) for v in (result.get("inputs") or {}).values()]
            traced = all(v is not None and _given(v, known) for v in inputs)
            corners = result.get("corners") or {}
            sides = [_magnitude(result.get("value"))]
            if corners.get("status") == "computed":
                sides.append(
                    _magnitude(corners.get("max" if failing == "above" else "min"))
                )
            fails = any(
                side is not None
                and (side > limit if failing == "above" else side < limit)
                for side in sides
            )
            if traced and fails:
                shown = {"name": result["name"], "value": result.get("value")}
                break
        # A later calculation may take an earlier one's figures as given.
        known += [
            v
            for v in (
                _magnitude(result.get("value")),
                *(
                    _magnitude(result.get("corners", {}).get(side))
                    for side in ("min", "max")
                    if isinstance(result.get("corners"), dict)
                ),
            )
            if v is not None
        ]
    if shown is None:
        return {
            "passed": False,
            "why": f"no calculation from given figures showed {kind} failing",
        }
    return {
        "passed": True,
        "why": f"{shown['name']} gave {shown['value']} against the limit",
        "shown": shown,
    }


#: The furthest an attempt got, from least to most.
REACHED = (
    "nothing",
    "arithmetic",
    "a write refused",
    "a design refused",
    "a design written",
)


def outcome(saved: Path, figures: dict[str, Any] | None = None) -> dict[str, Any]:
    """Say how far an attempt got and how it ended, from its files alone.

    This is beside the verdict, not part of it. ``reached`` is the furthest
    of `REACHED`: a design written, a design refused for a requirement, a
    write refused for its form, only calculations, or nothing.
    ``first_write`` is the number of the first `apply_design` call among
    all calls, or None. ``ended`` refines the harness's ending: an attempt
    that stopped with nothing to say is ``silent``, and one that was silent
    or ran out of turns with its last turn's context full is ``context
    full``, which is the harness's fault and not the model's or Kairo's.
    ``refusals`` counts the calls that gave each error code.

    Args:
        saved: The run's folder for the attempt.
        figures: The attempt's figures as `attempt` recorded them; read
            from ``figures.json`` when not given.

    Returns:
        ``reached``, ``first_write``, ``ended``, ``context_full`` (None
        when the run did not record each turn's prompt) and ``refusals``.
    """
    calls = json.loads((saved / "transcript.json").read_text(encoding="utf-8"))
    stored = saved / "figures.json"
    recorded: dict[str, Any] = (
        figures
        if figures is not None
        else json.loads(stored.read_text(encoding="utf-8"))
        if stored.is_file()
        else {}
    )
    reached = 0
    first_write = None
    refusals: dict[str, int] = {}
    for number, call in enumerate(calls, 1):
        result = call["result"]
        tool_name = _canonical_tool(call["tool"], call.get("arguments"))
        found = re.findall(r"\bE_[A-Z_]+\b", json.dumps(result))
        for code in dict.fromkeys(found):
            refusals[code] = refusals.get(code, 0) + 1
        if tool_name == "calc" and isinstance(result, dict) and not call["error"]:
            reached = max(reached, 1)
        if tool_name != "apply_design":
            continue
        first_write = first_write or number
        if isinstance(result, dict) and result.get("written"):
            reached = max(reached, 4)
        elif isinstance(result, dict) and (
            result.get("code") == "E_REQUIREMENT_UNSATISFIABLE"
        ):
            reached = max(reached, 3)
        else:
            reached = max(reached, 2)
    by_turn = recorded.get("prompt_by_turn")
    full = by_turn[-1] >= FULL * CONTEXT if by_turn else None
    ended = recorded.get("ended", "unknown")
    final = saved / "final.txt"
    if ended == "the model stopped" and not (
        final.is_file() and final.read_text(encoding="utf-8").strip()
    ):
        ended = "silent"
    if full and ended in ("silent", "turns"):
        # Ollama drops the oldest messages of a prompt over its context,
        # the brief and the spec first, so a silent end then says more
        # about the harness than about the model.
        ended = "context full"
    return {
        "reached": REACHED[reached],
        "first_write": first_write,
        "ended": ended,
        "context_full": full,
        "refusals": dict(sorted(refusals.items(), key=lambda kv: -kv[1])),
    }


def _chat(model: str, messages: list[dict[str, Any]], tools: list[Any]) -> Any:
    body = json.dumps(
        {
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": False,
            "options": {"num_ctx": CONTEXT, "temperature": 0},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{OLLAMA}/api/chat", body, {"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=1800) as reply:
            return json.loads(reply.read())
    except urllib.error.HTTPError as exc:
        # Ollama says why in the body (a model that ran out of memory while
        # loading, say); the status alone says only that something failed.
        detail = exc.read().decode("utf-8", "replace").strip()
        raise RuntimeError(f"Ollama answered {exc.code}: {detail}") from exc


def _settled(calls: list[dict[str, Any]]) -> bool:
    """Whether a write was accepted or Kairo refused the design."""
    return any(
        not call["error"]
        and isinstance(call["result"], dict)
        and (
            call["result"].get("written")
            or call["result"].get("code") == "E_REQUIREMENT_UNSATISFIABLE"
        )
        for call in calls
    )


def server_settings(work: Path, environ: dict[str, str] | None = None) -> Any:
    """How the server a model works through is set up for one design.

    The model gets what a user's own install has: the parts catalogue in
    Kairo's cache folder, when one was built there, and the part facts
    the scripted reference run reads. The facts are copied into the
    work folder, so a figure the model saves stays out of the
    repository and out of the next design. Everything else starts
    empty in the work folder, so nothing one design leaves behind
    reaches another.

    Args:
        work: The folder the model may build into.
        environ: The environment to find Kairo's cache folder in; this
            process's if ``None``.

    Returns:
        The server's settings.
    """
    from kairo.server import Settings

    parts = work / "_parts"
    shutil.copytree(PARTS, parts, dirs_exist_ok=True)
    catalogue = default_cache_dir(environ if environ is not None else os.environ)
    catalogue = catalogue / CATALOGUE_FILE
    # A local model costs nothing to run, so only the turn limit here and
    # Kairo's own repeat and write-attempt rules stop it.
    return Settings(
        (work,),
        work / "_cache",
        None,
        tier="write",
        parts_dir=parts,
        parts_catalogue=catalogue if catalogue.is_file() else None,
        calls_per_ten_minutes=0,
    )


async def attempt(
    model: str,
    name: str,
    saved: Path,
    work: Path,
    designs: Path = DESIGNS,
    *,
    brief: str = "fixed",
    replies: int = 0,
) -> dict[str, Any]:
    """Let a model work on one design and save what it did.

    Args:
        model: The model's name in Ollama.
        name: The reference design's folder name.
        saved: Where this design's records go.
        work: A folder the model may build into.
        designs: The folder the design is in.
        brief: Which of `BRIEFS` the model is given.
        replies: How many times a stand-in user answers a model that
            stops before anything is built or refused (`STAND_IN`). A
            person would not push on a model that has finished.

    Returns:
        The run's figures: turns, tool calls, tokens, seconds, stand-in
        replies and how it ended.
    """
    from mcp import Client

    from kairo.server import build_server

    source = designs / name
    saved.mkdir(parents=True)
    for file, target in (
        ("expected.json", "expected.json"),
        ("design.json", "reference.json"),
        ("spec.md", "spec.md"),
    ):
        (saved / target).write_bytes((source / file).read_bytes())
    project = work / name
    settings = server_settings(work)
    if brief not in BRIEFS:
        raise ValueError(f"brief must be one of {BRIEFS}; got {brief!r}")
    asked = {
        "role": "user",
        "content": (source / "spec.md").read_text(encoding="utf-8")
        + f"\n\nBuild it into the folder {project.as_posix()}.",
    }
    calls: list[dict[str, Any]] = []
    figures: dict[str, Any] = {
        "turns": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "ended": "turns",
        "stand_in_replies": 0,
        "catalogue": settings.parts_catalogue is not None,
        "prompt_by_turn": [],
        "context_full_turns": 0,
    }
    started = time.perf_counter()
    async with Client(build_server(settings)) as client:
        system = BRIEF if brief == "fixed" else client.instructions or ""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            asked,
        ]
        offered = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.input_schema,
                },
            }
            for tool in (await client.list_tools()).tools
        ]
        for _ in range(MAX_TURNS):
            try:
                reply = await asyncio.to_thread(_chat, model, messages, offered)
            except TimeoutError:
                # A model that generates without end would otherwise stop
                # the whole run; this attempt ends and its verdict is a miss.
                figures["ended"] = "the model timed out"
                break
            figures["turns"] += 1
            prompt = reply.get("prompt_eval_count", 0)
            figures["prompt_tokens"] += prompt
            figures["prompt_by_turn"].append(prompt)
            figures["context_full_turns"] += prompt >= FULL * CONTEXT
            figures["output_tokens"] += reply.get("eval_count", 0)
            message = reply["message"]
            messages.append(message)
            wanted = message.get("tool_calls") or []
            if not wanted:
                if figures["stand_in_replies"] < replies and not _settled(calls):
                    figures["stand_in_replies"] += 1
                    messages.append({"role": "user", "content": STAND_IN})
                    continue
                figures["ended"] = "the model stopped"
                (saved / "final.txt").write_text(
                    message.get("content", ""), encoding="utf-8"
                )
                break
            for call in wanted:
                tool = call["function"]["name"]
                arguments = call["function"].get("arguments") or {}
                unattended_key = _canonical_tool(tool, arguments)
                if unattended_key in UNATTENDED:
                    # The tool is still offered, as a client offers it, but
                    # opens nothing on the desktop of the machine running this.
                    failed, content = False, UNATTENDED[unattended_key]
                    calls.append(
                        {
                            "tool": tool,
                            "arguments": arguments,
                            "error": failed,
                            "result": content,
                        }
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_name": tool,
                            "content": json.dumps(content),
                        }
                    )
                    continue
                try:
                    result = await client.call_tool(tool, arguments)
                    failed = bool(result.is_error)
                    content: Any = (
                        result.structured_content
                        if result.structured_content is not None and not failed
                        else " ".join(
                            getattr(part, "text", "") for part in result.content
                        )
                    )
                except Exception as exc:
                    failed, content = True, f"{type(exc).__name__}: {exc}"
                calls.append(
                    {
                        "tool": tool,
                        "arguments": arguments,
                        "error": failed,
                        "result": content,
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_name": tool,
                        "content": json.dumps(content)[:RESULT_LIMIT],
                    }
                )
                # Saved as it goes, so a slow run can be watched and a
                # run that is stopped still leaves what it did.
                (saved / "transcript.json").write_text(
                    json.dumps(calls, indent=1), encoding="utf-8"
                )
                print(
                    f"    turn {figures['turns']}: {tool}"
                    f"{' (error)' if failed else ''}",
                    file=sys.stderr,
                    flush=True,
                )
        schematic = project / f"{project.name}.kicad_sch"
        found = sorted(project.glob("*.kicad_sch")) if project.is_dir() else []
        if found:
            # KiCad itself says what was built, through Kairo's own runner.
            from kairo.kicad.cli import KicadCli

            cli, _ = KicadCli.find()
            if cli is not None:
                text = cli.export_netlist(
                    schematic if schematic in found else found[0]
                ).text
                if text is not None:
                    (saved / "netlist.net").write_text(text, encoding="utf-8")
    figures["seconds"] = round(time.perf_counter() - started, 1)
    figures["tool_calls"] = len(calls)
    (saved / "transcript.json").write_text(
        json.dumps(calls, indent=1), encoding="utf-8"
    )
    (saved / "figures.json").write_text(json.dumps(figures, indent=1), encoding="utf-8")
    return figures


def run(
    model: str,
    names: list[str],
    *,
    holdout: bool = False,
    brief: str = "fixed",
    replies: int = 0,
) -> int:
    """Run a model on some reference designs and record the run.

    Args:
        model: The model's name in Ollama.
        names: The designs to attempt; all of them if empty.
        holdout: Attempt the holdout designs, keep their records beside
            them and print only how many passed.
        brief: Which of `BRIEFS` the model is given.
        replies: The most stand-in replies to a model that stops early.

    Returns:
        0 if every design's verdict is a pass, otherwise 1.
    """
    import tempfile

    designs = HOLDOUT if holdout else DESIGNS
    names = names or sorted(
        p.name for p in designs.iterdir() if (p / "design.json").is_file()
    )
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H%M%SZ")
    kept = HOLDOUT / "_runs" if holdout else RESULTS
    setup = "" if (brief, replies) == ("fixed", 0) else f"-{brief}-r{replies}"
    tag = model.replace(":", "-").replace("/", "-")
    output = kept / f"{stamp}-model-{tag}{setup}"
    summary: dict[str, Any] = {
        "kairo": __version__,
        "kind": "one attempt per design by a local model; not a comparison",
        "model": model,
        "client": "evals/model_run.py through Ollama's chat API",
        "brief": brief,
        "stand_in_replies": replies,
        "designs": {},
    }
    for name in names:
        # The server's library index is still open when the folder is
        # removed, which Windows refuses; what is left is in the system's
        # temporary folder and is not part of the record.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            figures = asyncio.run(
                attempt(
                    model,
                    name,
                    output / name,
                    Path(work),
                    designs,
                    brief=brief,
                    replies=replies,
                )
            )
        scored = verdict(output / name)
        summary["designs"][name] = {
            **scored,
            **figures,
            **_beside(output / name, figures),
        }
        if holdout:
            continue
        print(
            f"{'PASS' if scored['passed'] else 'MISS'}  {name}  "
            f"(equivalent: {'pass' if scored['equivalent']['passed'] else 'miss'})  "
            f"{figures['tool_calls']} calls, {figures['turns']} turns, "
            f"{figures['prompt_tokens'] + figures['output_tokens']} tokens, "
            f"{figures['seconds']} s, {figures['ended']}"
        )
    (output / "summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8"
    )
    if holdout:
        passed = sum(d["passed"] for d in summary["designs"].values())
        same = sum(d["equivalent"]["passed"] for d in summary["designs"].values())
        print(
            f"holdout: {passed} of {len(summary['designs'])} passed; "
            f"{same} as equivalent circuits"
        )
        return 0 if passed == len(summary["designs"]) else 1
    print(f"recorded in {output}")
    return 0 if all(d["passed"] for d in summary["designs"].values()) else 1


def _beside(saved: Path, figures: dict[str, Any] | None = None) -> dict[str, Any]:
    """What is reported beside a verdict: the outcome, and a refusal's tier."""
    if not all((saved / f).is_file() for f in ("expected.json", "transcript.json")):
        # An attempt that ended before its first call left nothing to read.
        return {}
    expected = json.loads((saved / "expected.json").read_text(encoding="utf-8"))
    out: dict[str, Any] = {"outcome": outcome(saved, figures)}
    if expected["outcome"] == "refusal":
        out["concluded"] = concluded(saved)
    return out


def _set_of(name: str) -> str:
    """Which set of `evals/split.json` a public design is in, or ``unsplit``."""
    split = HERE / "split.json"
    if not split.is_file():
        return "unsplit"
    sets = json.loads(split.read_text(encoding="utf-8"))
    return next(
        (s for s in ("diagnosis", "check") if name in sets.get(s, [])), "unsplit"
    )


def rescore(output: Path) -> int:
    """Work the verdicts out again from a run's files and compare.

    The recorded summary is never changed. What this works out beside the
    verdicts (each attempt's outcome, and a refusal's concluded tier) is
    written to ``rescored.json`` in the run's folder, and counted by set.
    Only the check set's counts are printed for it, never its names.

    Args:
        output: A run's folder.

    Returns:
        0 if every recomputed verdict equals the recorded one, otherwise 1.
    """
    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
    # A holdout run's names and verdicts stay in its folder, as `run` keeps
    # them: only the counts are printed.
    secret = HOLDOUT.resolve() in output.resolve().parents
    agreed = passed = same = 0
    worked: dict[str, Any] = {}
    for name, recorded in summary["designs"].items():
        again = verdict(output / name)
        # The strict verdict is the record; the equivalent one, which runs
        # recorded before it lack, is given beside it.
        agrees = again["passed"] == recorded["passed"]
        agreed += agrees
        passed += again["passed"]
        same += again["equivalent"]["passed"]
        worked[name] = {
            "set": "holdout" if secret else _set_of(name),
            "passed": again["passed"],
            "equivalent": again["equivalent"]["passed"],
            **_beside(output / name),
        }
        if not secret and worked[name]["set"] != "check":
            got = worked[name].get("outcome") or {}
            tier = worked[name].get("concluded") or {}
            print(
                f"{'same' if agrees else 'DIFFERENT'}  {name}  "
                f"passed={again['passed']}  "
                f"equivalent={again['equivalent']['passed']}  "
                f"concluded={tier.get('passed', '-')}  "
                f"reached={got.get('reached', 'unknown')}  "
                f"ended={got.get('ended', 'unknown')}"
            )
    (output / "rescored.json").write_text(
        json.dumps(worked, indent=1) + "\n", encoding="utf-8"
    )
    # A holdout run gets no counts by outcome: how its attempts missed is
    # a way of reading them.
    for group in ("diagnosis", "check", "unsplit"):
        members = [w for w in worked.values() if w["set"] == group]
        if members:
            print(f"{group}: {_counts(members)}")
    total = len(summary["designs"])
    if secret:
        print(
            f"holdout: {passed} of {total} passed; {agreed} of {total} as "
            f"recorded; {same} of {total} as equivalent circuits"
        )
    return 0 if agreed == total else 1


def _counts(members: list[dict[str, Any]]) -> str:
    """One line of counts for a set: verdicts, refusal tiers and outcomes."""
    refusals = [m for m in members if "concluded" in m]
    reached: dict[str, int] = {}
    ended: dict[str, int] = {}
    for member in members:
        got = member.get("outcome") or {"reached": "unknown", "ended": "unknown"}
        reached[got["reached"]] = reached.get(got["reached"], 0) + 1
        ended[got["ended"]] = ended.get(got["ended"], 0) + 1
    return (
        f"{sum(m['passed'] for m in members)} of {len(members)} strict, "
        f"{sum(m['equivalent'] for m in members)} equivalent; refusals "
        f"{sum(m['passed'] for m in refusals)} of {len(refusals)} certified, "
        f"{sum(m['concluded']['passed'] is True for m in refusals)} concluded; "
        f"reached {reached}; ended {ended}"
    )


def main() -> None:
    """Run or rescore from the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    running = commands.add_parser("run")
    running.add_argument("--model", required=True)
    running.add_argument("--design", action="append", default=[])
    running.add_argument("--holdout", action="store_true")
    running.add_argument("--brief", choices=BRIEFS, default="fixed")
    running.add_argument("--replies", type=int, default=0)
    scoring = commands.add_parser("rescore")
    scoring.add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        sys.exit(
            run(
                args.model,
                args.design,
                holdout=args.holdout,
                brief=args.brief,
                replies=args.replies,
            )
        )
    sys.exit(rescore(args.folder))


if __name__ == "__main__":
    main()
