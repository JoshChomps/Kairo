"""The order of work Kairo asks a model to follow for any circuit request.

The order is part of the server: its instructions, which every MCP client
is given on connecting, carry it in a short form (`instructions`), so no
keyword or tool call is needed before a model follows it. The full steps
(`steps`) are the ``go`` prompt a person may pick from a client's menu.
The board step, the longest, is given where a board is asked for:
``design_schema`` with part ``board`` (`BOARD`). The steps are Kairo's,
so the order of work does not depend on what the model would have thought
to do. It is a designer's order: settle what must hold, choose the
topology, work out the values, wire the circuit, then choose parts and
read their figures, check the whole at its worst case, and only then
build; ask before assuming, take pins from the library and numbers from
the calculations, and report what is not established.

The steps name only tools the tier offers; a test holds that. Every
client session pays for the instructions, so they stay a line a step.
"""

from __future__ import annotations

from typing import Any

#: What every tier's instructions start and end with.
_OPENING = "Kairo designs and checks KiCad circuits. For any circuit request:"
_CLOSING = (
    "An unverified result or an ERC that is not clean is no pass: give its "
    "to_resolve lines unchanged."
)
#: Each step in a line, by tier, in order.
_BRIEF: dict[str, tuple[str, ...]] = {
    "read": (
        "Say what is asked, and ask the user for every figure it leaves out. "
        "Never choose or recall one yourself.",
        "For an existing schematic: project (list, summary, read, trace_net); "
        "pins only from library (symbol_pins).",
        "This server only reads: checking needs --tier propose, building --tier write.",
        "project (action 'open') to show a project in KiCad.",
    ),
    "propose": (
        "Say what is asked, as requirements; ask the user for each figure "
        "left out (supply tolerance, load current, ambient, datasheet "
        "values). Never choose or recall one: Kairo reports it unverified.",
        "An existing schematic: project (list, summary, read); a drawn one: "
        "analyze (check_schematic) with the user's stated facts.",
        "If several topologies fit: calc (compare_options) with each "
        "one's datasheet figures; rule one out only by a requirement it "
        "fails; say which was chosen and why.",
        "Values first: every number from calc (action 'list' lists them), "
        "never your own arithmetic.",
        "Then the wiring: library (schema once, find_symbol, symbol_pins "
        "form); analyze (plan, draft: true) until it settles.",
        "Then figures: parts (find for passives with params.mpn; "
        "fetch_datasheet, read_datasheet for a chip with page); library "
        "(find_footprint) only for a board.",
        "analyze (plan) in full, even one you expect to fail; fix what it "
        "rejects and each review fault; never loosen a requirement.",
        "analyze (simulate) where behaviour in time or frequency matters.",
        "This server checks and does not write: give the checked design; "
        "building needs --tier write.",
        "Report what was checked, each requirement's result, and every "
        "unverified result.",
    ),
    "write": (
        "Say what is asked, as requirements; ask the user for each figure "
        "left out (supply tolerance, load current, ambient, datasheet "
        "values). Never choose or recall one: Kairo reports it unverified.",
        "An existing schematic: project (list, summary, read); a drawn one: "
        "analyze (check_schematic) with stated facts, then schematic "
        "(set_value, edit).",
        "If several topologies fit: calc (compare_options) with each "
        "one's datasheet figures; rule one out only by a requirement it "
        "fails; say which was chosen and why.",
        "Values first: every number from calc (action 'list' lists them), "
        "never your own arithmetic.",
        "Then the wiring: library (schema once, find_symbol, symbol_pins "
        "form); analyze (plan, draft: true) until it settles.",
        "Then figures: parts (find for passives with params.mpn; "
        "fetch_datasheet, read_datasheet for a chip with page); library "
        "(find_footprint) only for a board.",
        "analyze (plan) in full, even one you expect to fail; fix what it "
        "rejects and each review fault; never loosen a requirement.",
        "analyze (simulate) where behaviour in time or frequency matters.",
        "design (apply to build, edit to change); when a tool says stop, stop.",
        "design (review); fix what reads wrong. A board: library (schema "
        "part 'board'), then board.",
        "project (open); report what was built, each requirement's result "
        "and every unverified one.",
    ),
}

_ASK = (
    "Say back in a sentence or two what is asked, and write down each "
    "thing it must do as a requirement Kairo can check (library with action "
    "'schema' lists the types): a designer settles what must hold before "
    "choosing a part. List what the request "
    "leaves out that a design needs (a supply's voltage and tolerance, a "
    "load's current, an ambient temperature, a part's datasheet values) "
    "and ask the user for each. Never choose or recall one yourself: a value you "
    "cannot get is left out, and Kairo will report the result that needs "
    "it as unverified."
)
_EXISTING = (
    "If the request is about a schematic that already exists, find it with "
    "project (action 'list') and read it with project (actions 'summary' "
    "and 'read')."
)
_CHOOSE = (
    "If more than one topology could make a rail (a linear regulator, a "
    "buck, a boost, a buck-boost, a charge pump, a divider), call calc "
    "(action 'compare_options') with the requirements and each candidate, "
    "giving its datasheet figures with their pages. Rule out a candidate "
    "only by a requirement it fails there. Tell the user which was chosen "
    "and why, naming the figures, and what is still open."
)
_CALC = (
    "Work out the values before choosing parts: every one with calc (a "
    "divider, a current-limit resistor, a dissipation; calc with action "
    "'list' gives each calculation and its inputs), never by your own "
    "arithmetic, and keep each result's "
    "source and worst case for the report. Give each part's reason in the "
    "design's rationale, with the calc or requirement it rests on; Kairo "
    "keeps it with the project and checks none of it."
)
_WIRE = (
    "Then the wiring, before any part is sized. Call library (action "
    "'schema') once for the shape of a design. Find each part's symbol with "
    "library (action 'find_symbol') and take its pins only from library "
    "(action 'symbol_pins'), whose form lists every pin to give a net or "
    "leave open. Follow the current: the supply in, through each part, to "
    "ground; then each chip's remaining pins, one by one. Call analyze "
    "(action 'plan', draft: true) until the wiring settles: a draft needs "
    "only nets, parts and connections."
)
_PARTS = (
    "Then each part's figures. For a resistor, capacitor, inductor or LED, "
    "choose a real part with parts (action 'find') and give its number as "
    "params.mpn: its tolerance and ratings then come from the catalogue. "
    "What it lists under owned the user already has: prefer it where it "
    "meets the need. parts (action 'owned') searches their chips. "
    "parts (action 'find', kind 'regulator') also finds regulators, for "
    "choosing only. For a chip, fetch its datasheet with parts (action "
    "'fetch_datasheet', give its symbol), read its limits with parts (action "
    "'read_datasheet') and give each as a param with its page as source; "
    "parts (action 'save') keeps them under the part number, so the next "
    "design need only name the part. Say which chip makes a rail "
    "(params.regulator). A footprint is needed only for a board: library "
    "(action 'find_footprint') then."
)
_PLAN = (
    "Call analyze (action 'plan') with the design and its requirements, "
    "even one you expect to fail: its requirement results are the worst "
    "case to show, worked from every part's figures, which a calc on "
    "numbers the request quotes is not. Fix what it rejects and every fault "
    "its review names, answer each suggestion, and call it again. A "
    "requirement that fails means the design does not meet what "
    "was asked: change the design, or tell the user it cannot be met and "
    "show that arithmetic. Do not loosen a requirement to make it pass."
)
_DRAWN = (
    "For a schematic a person drew, call analyze (action 'check_schematic') "
    "with the facts the user has stated (each rail's role and voltage, each "
    "load's current, each part's datasheet values) in place of planning. "
    "State no fact the user or a datasheet did not give."
)
_SIMULATE = (
    "Where the request turns on behaviour in time or frequency (a rail "
    "coming up, a live supply plugged in, a filter's cutoff), call analyze "
    "(action 'simulate'). A step's rise time and source impedance come from "
    "the user, not from you."
)
_WRITE = (
    "Call design (action 'apply') to build the project, or design (action "
    "'edit') to change one Kairo built. In a schematic a person drew, "
    "schematic (action 'set_value') changes one value and schematic (action "
    "'edit') adds, removes or reconnects parts; schematic (action "
    "'save_facts') keeps the facts the user stated in the project, so they "
    "are not asked for again. If the write is refused, read why, fix that, "
    "and try again; when a tool says stop, stop and tell the user."
)
_BOARD = (
    "Where the user wants the board too, give the design a board "
    "(library with action 'schema' and part 'board'): its size, layers and "
    "copper weight; each block's compass side; connectors and a radio "
    "module's antenna on edges, facing where the cable or the air is; pours "
    "for the nets that carry high current, only over the blocks it flows "
    "through; net classes with clearances from calc, and for a net that "
    "needs a set impedance (USB, Ethernet, RF) its width from calc "
    "microstrip_width or stripline_width with the laminate's er and the "
    "stack's heights from the user's maker; the maker's rules as "
    "the user's maker publishes them; spacing (B2 for a bare board, B4 "
    "for a coated one) with every net's voltage stated; and each power "
    "net's current. Blocks decide placement: put each small part "
    "(capacitor, resistor, diode) in the block of the IC whose pins it "
    "serves, and Kairo seats it at those pins; a part that must sit "
    "elsewhere (a sensor on what it measures, a gate resistor at its FET) "
    "goes in that block instead. Kairo itself seats those parts, keeps "
    "parallel parts in a row, keeps room in front of fine-pitch pins, "
    "places labels, routes, mends the last gaps, and checks spacing and "
    "current: do not try to do these by hand. Add no part the schematic "
    "lacks, and say which choices are your inference. Then call "
    "board once and read its summary in this order: blocking, then "
    "blocks (parts placed away from the only IC they serve: follow each "
    "fix or say why the part stays), then unconnected and what next says, "
    "then current_fails, pairs, detours and spacing_unchecked. Call it again "
    "only to act on what the summary names (the places are kept; "
    "replace_places places again). When a connection cannot be made, "
    "change the placement (blocks, sides, edges, board size), never the "
    "rules. Name nets in board.routes only for what the router cannot "
    "know (a sense pair kept on one layer, a gate drive kept short), not "
    "to close gaps: a net routed first pushes the others aside."
)
_SHOW = (
    "Call project (action 'open') so the user can look at the project in "
    "KiCad. If it was open already, tell them to revert or reopen the sheet."
)
_LOOK = (
    "Call design (action 'review') with the folder. Compare its circuit in "
    "words with what was asked, and look at the drawing it names beside the "
    "results and reasons. Answer each checklist question left to you from "
    "the image; Kairo has answered the rest. Fix with design (action "
    "'edit') what does not read right (a value its reason no longer fits, a "
    "part with no reason, a decoupling capacitor drawn away from its chip), "
    "then call design (action 'review') again. Report which answers are "
    "Kairo's and which are yours."
)
_REPORT = (
    "Report in this order: what was built or checked and where it is; "
    "each requirement's result, naming any that passed on Kairo's "
    "default margins and which figures to state to tighten them; every "
    "unverified result with its "
    "to_resolve lines unchanged; the review's faults, then its "
    "suggestions, saying that a suggestion is Kairo's preference and not "
    "an error. An unverified result is never reported as a pass."
)
_READ_ONLY = (
    "This server only reads: it can show and search, and cannot check a "
    "design's numbers or build one. Tell the user that checking needs the "
    "server started with --tier propose, and building with --tier write."
)
_NO_WRITE = (
    "This server checks and does not write. Give the user the checked "
    "design and say that building it needs the server started with "
    "--tier write."
)

#: The board step, given with ``design_schema``'s part ``board``.
BOARD = _BOARD

_STEPS: dict[str, tuple[str, ...]] = {
    "read": (_ASK, _EXISTING, _READ_ONLY, _SHOW),
    "propose": (
        _ASK,
        _EXISTING,
        _CHOOSE,
        _CALC,
        _WIRE,
        _PARTS,
        _PLAN,
        _DRAWN,
        _SIMULATE,
        _NO_WRITE,
        _REPORT,
    ),
    "write": (
        _ASK,
        _EXISTING,
        _CHOOSE,
        _CALC,
        _WIRE,
        _PARTS,
        _PLAN,
        _DRAWN,
        _SIMULATE,
        _WRITE,
        _LOOK,
        _BOARD,
        _SHOW,
        _REPORT,
    ),
}


def steps(tier: str) -> tuple[str, ...]:
    """The steps for a server at one tier, in order.

    Args:
        tier: ``read``, ``propose`` or ``write``.

    Returns:
        One instruction per step, naming only tools that tier offers.

    Raises:
        KeyError: If the tier is not one of the three.
    """
    return _STEPS[tier]


def instructions(tier: str) -> str:
    """The instructions a server at one tier gives every client.

    Args:
        tier: ``read``, ``propose`` or ``write``.

    Returns:
        The order of work, a line a step, between an opening and the rule
        that an unverified result is no pass.
    """
    numbered = " ".join(f"{n}. {text}" for n, text in enumerate(_BRIEF[tier], 1))
    return f"{_OPENING} {numbered} {_CLOSING}"


def lazy_instructions() -> str:
    """Short instructions sent before ``kairo_start`` reveals the full toolset."""
    return (
        "Kairo designs and checks KiCad circuits. For any circuit, schematic, "
        "PCB, or electronics task, call kairo_start first to load Kairo's "
        "tools and workflow."
    )


def go(tier: str, request: str = "") -> dict[str, Any]:
    """The full steps with the request, for the ``go`` prompt.

    Args:
        tier: The tier the server runs at.
        request: What the user asked for, in their words. Returned
            unchanged so the steps and the request sit together.

    Returns:
        The request, the tier, and the numbered steps.
    """
    return {
        "request": request.strip(),
        "tier": tier,
        "steps": [f"{number}. {text}" for number, text in enumerate(steps(tier), 1)],
    }


def prompt(tier: str, request: str = "") -> str:
    """The same steps as one message, for a client's prompt menu.

    Args:
        tier: The tier the server runs at.
        request: What the user wants designed or checked.

    Returns:
        The message a client sends on the user's behalf.
    """
    asked = request.strip() or "(the user will say what they want next)"
    numbered = "\n".join(go(tier)["steps"])
    return (
        f"Design or check this with Kairo's tools: {asked}\n\n"
        f"Follow these steps in order.\n{numbered}"
    )
