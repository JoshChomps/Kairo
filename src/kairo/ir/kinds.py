"""Generic part kinds and each EDA tool's library names for them.

The dictionary itself is data, in ``kinds.json`` beside this module, so a
program that is not Kairo can read it too. Only KiCad is mapped: its names
are tested against KiCad's installed libraries. Other tools are listed as
planned and refused, because no library of theirs has been read.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, cast

_FILE = Path(__file__).with_name("kinds.json")


@dataclass(frozen=True)
class Kind:
    """One generic kind as one tool names it.

    Attributes:
        name: The generic name, such as ``resistor``.
        symbol: The tool's symbol, or ``None`` when the kind has no single
            symbol (a regulator) and a design must name the exact one.
        footprints: Package name, such as ``0603``, to the tool's footprint.
        search: For a kind with no symbol, how to find one.
    """

    name: str
    symbol: str | None
    footprints: dict[str, str]
    search: str = ""


@cache
def dictionary() -> dict[str, Any]:
    """The whole dictionary as stored, for a reader that wants all of it."""
    return cast("dict[str, Any]", json.loads(_FILE.read_text(encoding="utf-8")))


@cache
def kinds(tool: str = "kicad") -> dict[str, Kind]:
    """Every kind one tool has names for.

    Args:
        tool: The EDA tool, as the dictionary names it.

    Returns:
        Each kind by its generic name.

    Raises:
        ValueError: If the tool is not in the dictionary, or is only planned.
    """
    tools = cast("dict[str, dict[str, str]]", dictionary()["tools"])
    if tool not in tools:
        raise ValueError(f"no tool is called {tool!r}; known: {', '.join(tools)}")
    if tools[tool]["status"] != "tested":
        raise ValueError(f"{tool} is not mapped yet: {tools[tool]['note']}")
    out: dict[str, Kind] = {}
    for name, entry in cast("dict[str, dict[str, Any]]", dictionary()["kinds"]).items():
        names = cast("dict[str, Any] | None", entry.get(tool))
        if names is None:
            continue
        out[name] = Kind(
            name,
            names.get("symbol"),
            dict(names.get("footprints", {})),
            names.get("search", ""),
        )
    return out


def kind_of_symbol(symbol: str, tool: str = "kicad") -> Kind | None:
    """The kind whose symbol this is, or ``None`` if no kind has it."""
    for kind in kinds(tool).values():
        if kind.symbol == symbol:
            return kind
    return None
