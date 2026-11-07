# What a model and a tool send back is plain JSON, which a strict type
# checker cannot follow.
# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false
"""Measure how much of a design's outcome rests on the model, with no model.

Local model runs are slow, so this measures what can be measured from their
records and from Kairo alone::

    uv run python evals/model_gap.py sort      # sort the recorded calls by cause
    uv run python evals/model_gap.py replay    # send the recorded calls again
    uv run python evals/model_gap.py route     # the calls each public design needs

``sort`` reads the recorded runs and calls nothing. ``replay`` sends every
recorded design and footprint search to this build's tools and counts what is
accepted now, so a change to Kairo shows on the very inputs models produced.
``route`` counts the fewest tool calls a model needs for each public reference
design looked up one thing at a time, and the characters of the tool list it
pays for on every turn.

Only runs under ``evals/results`` are read. The holdout's run records are not,
and nothing here opens ``evals/holdout``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
DESIGNS = HERE / "reference_designs"
#: The turns `evals/model_run.py` gives a model.
MAX_TURNS = 30


def recorded_runs() -> list[Path]:
    """The folders of the recorded public runs, one per design attempted."""
    return [
        folder.parent
        for folder in sorted(RESULTS.glob("*-model-*/*/transcript.json"))
        if "holdout" not in folder.parts
    ]


def cause(call: dict[str, Any], seen: set[str]) -> str:
    """Sort one recorded call by what it did for the design.

    Args:
        call: The call as `evals/model_run.py` recorded it.
        seen: The search queries made so far in the run; updated.

    Returns:
        The class of the call.
    """
    tool, text = call["tool"], str(call["result"])
    if "E_REPEATED_CALL" in text or "E_REPEATED_FAILURE" in text:
        return "ignored a stop refusal"
    if tool in ("plan_design", "apply_design", "edit_design"):
        if call["error"]:
            return "malformed design"
        return "design accepted by the checks"
    if tool in ("find_footprint", "find_symbol"):
        query = f"{tool}:{str(call['arguments'].get('query', '')).lower()}"
        repeated = query in seen
        seen.add(query)
        if repeated:
            return "search repeated"
        if '"lib_id"' not in json.dumps(call["result"]):
            return "search found nothing"
        return "mechanical lookup"
    if tool in ("get_symbol_pins", "design_schema"):
        return "mechanical lookup"
    return "other"


def ending(figures: dict[str, Any], calls: list[dict[str, Any]]) -> str:
    """Why one recorded attempt ended without a build."""
    design_calls = [c for c in calls if c["tool"].endswith("_design")]
    malformed = sum(1 for c in design_calls if c["error"])
    guarded = sum(1 for c in calls if "E_REPEATED" in str(c["result"]))
    if figures["ended"] == "turns":
        if malformed > len(calls) / 3:
            return "ran out of turns on malformed designs"
        return (
            "ran out of turns searching, through a stop refusal"
            if guarded
            else "ran out of turns searching"
        )
    if design_calls and design_calls[-1]["error"]:
        return "stopped with nothing, after malformed designs"
    return "stopped with nothing, its last design accepted"


def sort_runs() -> int:
    """Print each recorded attempt's calls by cause, and the totals.

    Returns:
        0 always.
    """
    totals: Counter[str] = Counter()
    endings: Counter[str] = Counter()
    for folder in recorded_runs():
        calls = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
        figures = json.loads((folder / "figures.json").read_text(encoding="utf-8"))
        seen: set[str] = set()
        counts = Counter(cause(call, seen) for call in calls)
        totals.update(counts)
        how = ending(figures, calls)
        endings[how] += 1
        print(f"{folder.parent.name[:18]} {folder.name}: {how}")
        for name, number in counts.most_common():
            print(f"    {number:3d}  {name}")
    print(f"\nall {sum(totals.values())} calls in {sum(endings.values())} attempts")
    for name, number in totals.most_common():
        print(f"    {number:3d}  {name}")
    print("endings")
    for name, number in endings.most_common():
        print(f"    {number:3d}  {name}")
    return 0


def _replay() -> Counter[str]:
    """Each recorded input through the tools themselves.

    The tools are called directly, not through the server, whose loop guard
    would refuse a repeated input and be counted as Kairo refusing its shape.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    from kairo.design_tools import DesignTools
    from kairo.server import Settings, Workspace

    tally: Counter[str] = Counter()
    work = Path(tempfile.mkdtemp(prefix="kairo-replay-"))
    workspace = Workspace(Settings((work,), work / "_cache", None, tier="write"))
    tools = DesignTools(workspace)
    for folder in recorded_runs():
        calls = json.loads((folder / "transcript.json").read_text(encoding="utf-8"))
        for call in calls:
            arguments = call["arguments"]
            if call["tool"] in ("plan_design", "apply_design"):
                try:
                    planned = tools.plan_design(arguments.get("design", {}))
                except ToolError:
                    tally["design refused"] += 1
                    continue
                tally["design parsed"] += 1
                tally["design can be applied"] += bool(planned["can_apply"])
            elif call["tool"] == "find_footprint":
                found = workspace.find_footprint(**arguments)["footprints"]
                tally[f"search {'found' if found else 'empty'}"] += 1
    return tally


def replay() -> int:
    """Send the recorded designs and searches to this build, and count.

    Returns:
        0 always.
    """
    tally = _replay()
    for name, number in sorted(tally.items()):
        print(f"{number:4d}  {name}")
    return 0


def route_calls(design: dict[str, Any]) -> int:
    """The fewest calls a design takes by looking each thing up in turn.

    One schema, a symbol search and a pin read for each different symbol, a
    footprint search for each different footprint, a plan and a build.
    """
    parts = list(design["components"].values())
    symbols = {part["lib_id"] for part in parts}
    footprints = {part.get("footprint") for part in parts} - {None}
    return 1 + 2 * len(symbols) + len(footprints) + 2


async def _listing_size() -> dict[str, int]:
    from mcp import Client

    from kairo.server import Settings, build_server

    work = Path(tempfile.mkdtemp(prefix="kairo-route-"))
    settings = Settings((work,), work / "_cache", None, tier="write")
    async with Client(build_server(settings)) as client:
        tools = (await client.list_tools()).tools
    offered = [
        {"name": t.name, "description": t.description, "parameters": t.input_schema}
        for t in tools
    ]
    return {"tools": len(offered), "characters": len(json.dumps(offered))}


def route() -> int:
    """Print the calls each public design needs, and the tool list's size.

    Returns:
        0 always.
    """
    over = 0
    names = sorted(p for p in DESIGNS.iterdir() if (p / "design.json").is_file())
    for folder in names:
        design = json.loads((folder / "design.json").read_text(encoding="utf-8"))
        calls = route_calls(design)
        over += calls > MAX_TURNS
        print(f"{calls:4d}  {folder.name}  ({len(design['components'])} parts)")
    print(f"{over} of {len(names)} need more than the {MAX_TURNS} turns a run has")
    print(asyncio.run(_listing_size()))
    return 0


def main() -> int:
    """Run one measurement from the command line."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("measurement", choices=("sort", "replay", "route"))
    args = parser.parse_args()
    measurements = {
        "sort": sort_runs,
        "replay": replay,
        "route": route,
    }
    return measurements[args.measurement]()


if __name__ == "__main__":
    sys.exit(main())
