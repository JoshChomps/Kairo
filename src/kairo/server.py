"""The MCP server and its read-tier tools.

Every tool here only reads: nothing in a project is changed. What a tool
says about a schematic comes from KiCad itself, through ``kicad-cli``
(the netlist for parts and connections, ERC for rule checks, SVG export
for drawings), and what it says about a symbol or footprint comes from the
library index. A tool that cannot get a trustworthy answer fails with a
stable error code at the start of its message; it never returns a partial
answer that could be read as a pass.

Projects are reached only under the allowed roots the server was started
with.
"""

from __future__ import annotations

import dataclasses
import difflib
import functools
import inspect
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.prompts import Prompt
from mcp.types import CallToolResult, TextContent
from mcp.types import Tool as ListedTool

from kairo import TIERS, __version__, progress, protocol, provenance
from kairo.calllog import CallLog
from kairo.design_tools import DesignTools
from kairo.guard import CALLS_PER_WINDOW, CallGuard, LoopError
from kairo.kicad import gui
from kairo.kicad.cli import (
    LIBRARY_FINDINGS,
    ErcResult,
    ErcStatus,
    ErcViolation,
    KicadCli,
    KicadVersion,
    NetlistStatus,
    RenderStatus,
)
from kairo.kicad.netlist import Netlist, NetlistFormatError, parse_netlist
from kairo.kicad.portability import check_portability
from kairo.kicad.transaction import BACKUP_FOLDER
from kairo.library import (
    Library,
    LibraryIndex,
    SymbolSummary,
    install_variables,
    read_library_table,
)
from kairo.library.resolve import pin_form
from kairo.library.tables import Kind
from kairo.parts.distributors import Distributors
from kairo.refusal import refusal
from kairo.spice.circuit import Engine
from kairo.spice.engines import find_simulator

#: Most projects, components, nets or pins returned by one call.
PAGE_SIZE = 100
#: Most ERC violations returned by one call.
VIOLATIONS_PER_PAGE = 20
#: Most folder entries one project search looks at. KiCad's own install,
#: with its demos and libraries, is about 30,000.
SEARCH_BUDGET = 200_000
#: Folders a project search does not enter: hidden ones (version control,
#: KiCad's .history), packages, and KiCad's backups and autosaves.
SKIPPED_FOLDERS = re.compile(
    r"^(\..*|node_modules|__pycache__|.*-backups|#auto_saved_files#)$", re.IGNORECASE
)

_POWER_PIN_TYPES = frozenset({"power_in", "power_out"})

# The first KiCad whose ERC JSON report has lengths at their true size. Before
# it the JSON writer used the wrong unit scale (KiCad issue 25582, "Fix ERC
# JSON report using wrong unit scale", in the 10.0.7 release notes). Measured
# on 10.0.6: 61 item positions on four real boards are each exactly one
# hundredth of the schematic's, and a 2.54 mm bus is described as 0.0254 mm,
# while the text report of the same run is right.
_ERC_SCALE_FIXED_IN = (10, 0, 7)


@dataclass(frozen=True, slots=True)
class Settings:
    """How one server is set up.

    Attributes:
        allowed_roots: Folders the tools may read projects under.
        cache_dir: Where the library index and drawings are kept.
        kicad_cli: The kicad-cli to use; found automatically if ``None``.
        tier: The highest tier of tools to offer: ``read``, ``propose``
            (also checks and calculations that write nothing) or
            ``write`` (also building and changing projects).
        parts_dir: A folder of datasheet facts by part number, if any.
        parts_catalogue: A parts catalogue built by
            `kairo.parts.catalogue`; if ``None``, the one in the cache
            folder when there is one.
        ngspice: The ngspice program to use; found automatically if
            ``None``.
        xyce: The Xyce program to use; found automatically if ``None``.
        models_dir: A folder of registered simulation models, if any.
        calls_per_ten_minutes: The most tool calls accepted in any ten
            minutes, after which a caller is taken to be in a loop; 0
            for no limit.
        bundle_dir: The folder of the Claude Desktop extension that
            started this server, if one did; `server_info` compares its
            manifest with the tools this build has.
        tools_dir: The folder holding Freerouting and its Java, for
            make_board; the ``tools`` folder in the cache folder if
            ``None``.
        lazy_tools: Start with only ``kairo_start`` registered and reveal
            the tier's toolset via ``tools/list_changed`` once started.
    """

    allowed_roots: tuple[Path, ...]
    cache_dir: Path
    kicad_cli: Path | None = None
    tier: str = "read"
    parts_dir: Path | None = None
    parts_catalogue: Path | None = None
    ngspice: Path | None = None
    xyce: Path | None = None
    models_dir: Path | None = None
    calls_per_ten_minutes: int = CALLS_PER_WINDOW
    bundle_dir: Path | None = None
    tools_dir: Path | None = None
    lazy_tools: bool = False


def default_cache_dir(environ: Mapping[str, str]) -> Path:
    """Where Kairo keeps its library index and drawings unless told otherwise.

    On Windows this is the ``kairo`` folder in ``%LOCALAPPDATA%``; elsewhere
    ``$XDG_CACHE_HOME/kairo``, or ``~/.cache/kairo``.

    Args:
        environ: The environment to read.

    Returns:
        The folder, which may not exist yet.
    """
    if sys.platform == "win32" and environ.get("LOCALAPPDATA"):
        return Path(environ["LOCALAPPDATA"]) / "kairo"
    if environ.get("XDG_CACHE_HOME"):
        return Path(environ["XDG_CACHE_HOME"]) / "kairo"
    return Path.home() / ".cache" / "kairo"


@dataclass(frozen=True, slots=True)
class ToolDoc:
    """What a tool's description must say, so a model can choose it well.

    Attributes:
        what: What the tool does and returns.
        needs: What must be true before calling it.
        limits: What it does not cover, and how results are bounded.
        not_for: When another tool is the right one, and which.
        tier: The permission tier: ``read``, ``propose`` or ``write``.
    """

    what: str
    needs: str
    limits: str
    not_for: str
    tier: str = "read"

    def text(self) -> str:
        """The description as the client sees it."""
        return (
            f"{self.what}\nNeeds: {self.needs}\nLimits: {self.limits}\n"
            f"Not for: {self.not_for}"
        )


_FIND_FILTERS = frozenset(
    {
        "package",
        "tolerance",
        "dielectric",
        "v_rating",
        "p_rating",
        "i_sat",
        "topology",
        "v_in",
        "i_out",
    }
)

LAZY_START_DOC = ToolDoc(
    what=(
        "Load Kairo's electronics tools and workflow for a circuit, "
        "schematic, or PCB task."
    ),
    needs="Nothing; optional reason summarizing the circuit task.",
    limits="Registers this server's tier tools once and notifies tools/list_changed.",
    not_for="Non-electronics chats.",
)

TOOL_DOCS: dict[str, ToolDoc] = {
    "project": ToolDoc(
        what=(
            "Work with KiCad projects on disk: list, summary, read "
            "(components/nets), trace_net, erc, render, open."
        ),
        needs="action; project for all actions except list; net for trace_net.",
        limits=(
            f"{PAGE_SIZE}/page ({VIOLATIONS_PER_PAGE} ERC violations); "
            f"{SEARCH_BUDGET:,} entry search budget; read-only."
        ),
        not_for=(
            "Library lookup (library), checks (analyze), edits (design, schematic)."
        ),
    ),
    "library": ToolDoc(
        what=(
            "Search KiCad libraries and schemas: find_symbol, symbol_pins, "
            "find_footprint, schema (design|patch|board|simulate)."
        ),
        needs="action; query for searches; lib_id for symbol_pins; part for schema.",
        limits=(
            "50 search results, 100 pins/page, global libraries only; first "
            "call indexes (~30 s)."
        ),
        not_for="Parts in a schematic (project) or part numbers (parts).",
    ),
    "parts": ToolDoc(
        what=(
            "Real parts: find (catalogue, with KiCad symbol/footprint), lookup "
            "(one part: listing, KiCad match, stock, price, lifecycle), "
            "fetch_datasheet, read_datasheet, owned (parts the user has); "
            "propose+ tier: save, import (the user's CSV parts list)."
        ),
        needs=(
            "action; kind+value or queries for find; part (a number or a "
            "Mouser/DigiKey/LCSC/JLCPCB link) for lookup; "
            "part/url for fetch; "
            "file for read_datasheet, with part (number + footprint) for that "
            "part's params; search for owned; file for import (or record "
            "{forget: list}); record for save."
        ),
        limits=(
            "20 parts/call (25 queries/batch), 40 datasheet rows/call; never "
            "modifies reviewed facts."
        ),
        not_for="KiCad symbols or footprints (library), circuit checks (analyze).",
    ),
    "server": ToolDoc(
        what=(
            "Server build info (version, commit, stale/rebuild status, tools) "
            "or recent_calls."
        ),
        needs="action ('info' or 'recent_calls'); optional limit, tool, failed_only.",
        limits=(
            "Last 200 calls, arguments cut at 300 chars; unknown values say 'unknown'."
        ),
        not_for="Checking designs (analyze) or reading projects (project).",
    ),
    "calc": ToolDoc(
        what=(
            "Sourced formula math (action 'formula' or 'list') and topology "
            "compare_options."
        ),
        needs=(
            "action; name+inputs (e.g. '10k 1%') for formula; "
            "requirements+candidates for compare_options."
        ),
        limits=(
            "No tolerance leaves worst case unverified; compare_options chooses none."
        ),
        not_for="Whole-design checks or simulation (analyze).",
        tier="propose",
    ),
    "analyze": ToolDoc(
        what=(
            "Check or simulate designs/schematics without writing: accuracy, "
            "power_tree, plan, verify, check_schematic, simulate, simulate_schematic."
        ),
        needs=(
            "action; design for accuracy/power_tree/plan/simulate; folder for "
            "verify; project for *_schematic; request for simulate*."
        ),
        limits=(
            "Writes nothing; worst-case passes only; missing models/facts stay "
            "open; 20 plan findings, 60 sim metrics."
        ),
        not_for="Single formulas (calc) or writing files (design, schematic, board).",
        tier="propose",
    ),
    "design": ToolDoc(
        what=(
            "Build, edit, review, or undo a Kairo design project: apply, edit, "
            "review, undo."
        ),
        needs=(
            "action, folder; design for apply; operations for edit (library "
            "schema 'patch'). Ask user before first write."
        ),
        limits=(
            "12 write attempts/project, stops after 3 stalled failures: stop "
            "and tell the user; failed checks write nothing."
        ),
        not_for=(
            "Human-drawn schematics (schematic), PCB layout (board), checks (analyze)."
        ),
        tier="write",
    ),
    "schematic": ToolDoc(
        what=(
            "Byte-preserving edits and kept facts on drawn KiCad 10 "
            "schematics: set_value, edit (add_part/remove_part/reconnect), save_facts."
        ),
        needs=(
            "action, project; ref+value for set_value; operations for edit; "
            "facts for save_facts."
        ),
        limits="KiCad confirms every edit or restores; refuses reused/unsaved sheets.",
        not_for=(
            "Kairo designs (design), PCB layout (board), read-only checks (analyze)."
        ),
        tier="write",
    ),
    "board": ToolDoc(
        what=(
            "Place, pour, route, DRC-check, and export fab/JLCPCB files for a "
            "built PCB."
        ),
        needs=(
            "folder and a design with board (library schema 'board'), passed "
            "or built via design."
        ),
        limits=(
            "Takes minutes (~6 for 250 parts); keeps places unless "
            "replace_places=true; tries=2..4 routes that many ways, keeps the best; "
            "placements=2..4 places afresh that many ways, keeps the best."
        ),
        not_for="Hand-routed boards or designs without board specs.",
        tier="write",
    ),
}


class Workspace:
    """The tools, as plain methods that return JSON-ready dictionaries.

    Tools run on worker threads, so the shared state is used under a lock.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        cli: KicadCli | None = None,
        index: LibraryIndex | None = None,
        opener: Callable[[Path], None] | None = None,
    ) -> None:
        """Set up with nothing loaded; KiCad is looked for on first use.

        Args:
            settings: The allowed roots, cache folder and kicad-cli to use.
            cli: A kicad-cli wrapper to use instead of finding one.
            index: A library index to use instead of building one.
            opener: What opens a project file in the KiCad window, instead
                of starting the KiCad installed beside kicad-cli.
        """
        self.settings = settings
        self._opener = opener
        self._roots = tuple(root.resolve() for root in settings.allowed_roots)
        # Tools run on worker threads, and the netlist cache and the index's
        # database connection are shared between them.
        self._lock = threading.RLock()
        self._cli: KicadCli | None = cli
        self._netlists: dict[Path, tuple[object, Netlist]] = {}
        self._erc: dict[Path, tuple[object, ErcResult]] = {}
        self._index: LibraryIndex | None = index
        self._index_notes: list[str] = []
        #: Part numbers searched for in this run that have no symbol here.
        self.without_symbol: list[str] = []

    def close(self) -> None:
        """Close any library index connection opened for this workspace."""
        with self._lock:
            if self._index is not None:
                self._index.close()
                self._index = None

    def list_projects(self, page: int = 1) -> dict[str, Any]:
        """List KiCad projects under the allowed roots.

        Args:
            page: Which page of results, from 1.

        Returns:
            The roots searched, the projects found, and whether the search
            covered everything (`SEARCH_BUDGET`).
        """
        projects, complete = find_projects(self._roots, SEARCH_BUDGET)
        found = [
            {
                "project": str(project),
                "has_root_sheet": project.with_suffix(".kicad_sch").is_file(),
            }
            for project in projects
        ]
        listed: dict[str, Any] = {
            "allowed_roots": [str(root) for root in self._roots],
            "searched_all": complete,
            **_page("projects", found, page, PAGE_SIZE),
        }
        if not complete:
            listed["note"] = (
                f"The search stopped after {SEARCH_BUDGET:,} entries, so projects "
                "further in are not listed. Pass a project's path to "
                "project_summary directly, or ask the user to start Kairo with a "
                "narrower --allowed-root."
            )
        return listed

    def project_summary(self, project: str, run_erc: bool = True) -> dict[str, Any]:
        """Summarise a project from KiCad's netlist and, unless skipped, its ERC.

        Args:
            project: The ``.kicad_pro`` or root ``.kicad_sch`` file, or the
                project's folder.
            run_erc: Whether to run ERC as well.

        Returns:
            Sheets, counts, power nets, whether the project opens the
            same on another computer (its footprint libraries and 3D
            models), and the ERC status.
        """
        schematic = self._schematic(project)
        netlist = self._netlist(schematic)
        power = sorted(
            net.name
            for net in netlist.nets
            if any(node.pin_type in _POWER_PIN_TYPES for node in net.nodes)
        )
        summary: dict[str, Any] = {
            "root_sheet": str(schematic),
            "written_by": netlist.tool,
            "sheets": list(netlist.sheets),
            "component_count": len(netlist.components),
            "net_count": len(netlist.nets),
            "power_net_count": len(power),
            "power_nets": power[:PAGE_SIZE],
            "power_nets_definition": "nets with a power_in or power_out pin",
        }
        share, variables = self._install()
        summary["portability"] = check_portability(
            schematic.parent,
            (c.footprint for c in netlist.components),
            share / "footprints",
            variables,
        ).as_dict()
        if run_erc:
            result = self._erc_result(schematic, fresh=True)
            summary["erc"] = {
                "status": result.status.value,
                "passed": result.status is ErcStatus.CLEAN,
                "reason": result.reason,
            }
        else:
            summary["erc"] = {"status": "not run", "passed": False}
        return summary

    def read_schematic(
        self,
        project: str,
        what: Literal["components", "nets"] = "components",
        page: int = 1,
    ) -> dict[str, Any]:
        """List a schematic's parts or its nets.

        Args:
            project: The project file, root sheet or folder.
            what: Which list to return, ``components`` or ``nets``.
            page: Which page of that list, from 1.

        Returns:
            Both totals and one page of the chosen list.
        """
        schematic = self._schematic(project)
        netlist = self._netlist(schematic)
        # One list per call: a board has more nets than parts or the reverse,
        # so a page number shared by both would leave the longer list's tail
        # out of reach, and a caller after net names would pay for parts.
        if what == "nets":
            items = [{"name": n.name, "pin_count": len(n.nodes)} for n in netlist.nets]
        else:
            items = [
                {
                    "ref": c.ref,
                    "value": c.value,
                    "footprint": c.footprint,
                    "lib_id": c.lib_id,
                    "sheet": c.sheet,
                }
                for c in netlist.components
            ]
        return {
            "root_sheet": str(schematic),
            "written_by": netlist.tool,
            "components_total": len(netlist.components),
            "nets_total": len(netlist.nets),
            **_page(what, items, page, PAGE_SIZE),
        }

    def trace_net(self, project: str, net: str, page: int = 1) -> dict[str, Any]:
        """List the pins on one net.

        Args:
            project: The project file, root sheet or folder.
            net: The net's exact name.
            page: Which page of pins, from 1.

        Returns:
            The pins on the net.
        """
        schematic = self._schematic(project)
        netlist = self._netlist(schematic)
        match = next((n for n in netlist.nets if n.name == net), None)
        if match is None:
            close = difflib.get_close_matches(net, [n.name for n in netlist.nets], n=5)
            raise ToolError(
                f"E_NET_UNKNOWN: no net is called {net!r}. Closest names: "
                f"{close or 'none'}. read_schematic lists every net."
            )
        pins = [
            {
                "ref": node.ref,
                "pin": node.pin,
                "pin_name": node.pin_function,
                "pin_type": node.pin_type,
            }
            for node in match.nodes
        ]
        return {"net": match.name, **_page("pins", pins, page, PAGE_SIZE)}

    def find_symbol(self, query: str, limit: int = 10) -> dict[str, Any]:
        """Search the symbol libraries.

        Args:
            query: Words to look for.
            limit: The most results to return, up to 50.

        Returns:
            The matching symbols, best first.
        """
        with self._lock:
            index = self._library()
            found = index.find_symbols(query, limit=_limit(limit))
            near: list[str] = []
            number = "" if found else _part_number(query)
            if number:
                # Parts that share only the other words of the search are no
                # help, and one of them would be drawn in this one's place.
                near = [_NO_SYMBOL.format(number)]
                for stem in (number, *_shorter(number)):
                    found = index.find_symbols(stem, limit=limit)
                    if not any(_names(s, stem) for s in found):
                        found = []
                        continue
                    near = [
                        f"Nothing has {query!r} in full. These have {stem!r}; a "
                        "number's ending is often its package, so compare the pin "
                        "count and the pins with the datasheet's own."
                    ]
                    break
                else:
                    if number not in self.without_symbol:
                        self.without_symbol.append(number)
            elif not found:
                found, near = _nearest(
                    lambda words: index.find_symbols(words, limit=limit), query
                )
        return {
            "query": query,
            "symbols": [
                {
                    "lib_id": s.lib_id,
                    "description": _brief(s.description),
                    "pin_count": s.pin_count,
                    **({"unit_count": s.unit_count} if s.unit_count > 1 else {}),
                }
                for s in found
            ],
            "notes": [*_vocabulary(query), *near, *self._index_notes],
        }

    def get_symbol_pins(self, lib_id: str, page: int = 1) -> dict[str, Any]:
        """Give a symbol's pins as the installed library has them.

        Args:
            lib_id: The symbol, as ``Library:Name``.
            page: Which page of pins, from 1.

        Returns:
            The symbol's identifying fields and its pins.
        """
        with self._lock:
            index = self._library()
            symbol = index.symbol(lib_id)
            if symbol is None:
                library, _, name = lib_id.partition(":")
                names = index.symbol_names(library)
                if names:
                    close = [
                        f"{library}:{n}"
                        for n in difflib.get_close_matches(name, names, n=5)
                    ]
                    hint = f"Closest names in {library}: {close or 'none'}."
                else:
                    close = difflib.get_close_matches(
                        library, index.symbol_libraries(), n=5
                    )
                    hint = (
                        f"No library is called {library!r}. Closest library "
                        f"names: {close or 'none'}."
                    )
                raise ToolError(
                    f"E_SYMBOL_UNKNOWN: the indexed libraries have no symbol "
                    f"{lib_id!r}. {hint} Use find_symbol to search."
                )
        pins = [
            {
                "number": p.number,
                "name": p.name,
                "type": p.electrical_type,
                "unit": p.unit,
                "hidden": p.hidden,
                "alternates": [a.name for a in p.alternates],
            }
            for p in symbol.pins
        ]
        return {
            "lib_id": lib_id,
            "description": symbol.description,
            "reference": symbol.reference,
            "default_footprint": symbol.footprint,
            "footprint_filters": symbol.footprint_filters,
            "datasheet": symbol.datasheet,
            "extends": symbol.extends,
            "is_power": symbol.is_power,
            "unit_count": symbol.unit_count,
            "unit_note": "unit 0 means the pin is in every unit",
            **_page("pins", pins, page, PAGE_SIZE),
            # The part's pins to fill in, so a model writes nets against the
            # library's names rather than recalling them.
            "form": pin_form(symbol),
            "form_note": (
                "Copy form into the part as pins and give each pin its net, "
                'or "no_connect" to leave it open.'
                + (
                    " It is unit 1's; give unit for another."
                    if symbol.unit_count > 1
                    else ""
                )
            ),
            "notes": list(self._index_notes),
        }

    def find_footprint(self, query: str, limit: int = 10) -> dict[str, Any]:
        """Search the footprint libraries.

        Args:
            query: Words to look for.
            limit: The most results to return, up to 50.

        Returns:
            The matching footprints, best first.
        """
        with self._lock:
            index = self._library()
            found = index.find_footprints(query, limit=_limit(limit))
            near: list[str] = []
            if not found:
                found, near = _nearest(
                    lambda words: index.find_footprints(words, limit=limit), query
                )
        return {
            "query": query,
            "footprints": [
                {
                    "lib_id": f.lib_id,
                    "description": _brief(f.description),
                    "pad_count": f.pad_count,
                }
                for f in found
            ],
            "notes": [*near, *self._index_notes],
        }

    def run_erc(
        self, project: str, page: int = 1, violation_type: str | None = None
    ) -> dict[str, Any]:
        """Run ERC and report it classified.

        A call with page 1 and no type runs KiCad. Any other call reads the
        run already made, unless a project file has changed since.

        Args:
            project: The project file, root sheet or folder.
            page: Which page of violations, from 1.
            violation_type: Show only this type, as ``by_type`` names it.

        Returns:
            The status, counts by type and one page of violations.
        """
        schematic = self._schematic(project)
        fresh = page == 1 and violation_type is None
        result = self._erc_result(schematic, fresh=fresh)
        return erc_report(result, page, violation_type)

    def render_schematic(self, project: str) -> dict[str, Any]:
        """Draw a schematic's sheets as SVG files.

        Args:
            project: The project file, root sheet or folder.

        Returns:
            The files written, one per sheet.
        """
        schematic = self._schematic(project)
        folder = self.settings.cache_dir / "renders" / schematic.stem
        result = self._kicad().export_svg(schematic, folder)
        if result.status is not RenderStatus.OK:
            raise ToolError(f"E_RENDER_UNAVAILABLE: {result.reason}")
        return {
            "files": [str(path) for path in result.files],
            "kicad_version": result.kicad_version,
            "notes": [
                "A drawing is for judging readability only; it is not a check.",
                *result.notes,
            ],
        }

    def open_in_kicad(self, project: str) -> dict[str, Any]:
        """Open a project in the KiCad window, unless it is open already.

        Args:
            project: The project file, root sheet or folder.

        Returns:
            Whether a window was started, whether the project already
            appears to be open and for whom, and what a person must do to
            see a change, since a running KiCad 10 cannot be told to
            reload.

        Raises:
            ToolError: ``E_NO_PROJECT_FILE`` if the schematic has no
                ``.kicad_pro`` beside it; ``E_KICAD_GUI_NOT_FOUND`` if no
                KiCad program is installed beside kicad-cli;
                ``E_KICAD_GUI_FAILED`` if it would not start.
        """
        schematic = self._schematic(project)
        target = schematic.with_suffix(".kicad_pro")
        if not target.is_file():
            raise ToolError(
                f"E_NO_PROJECT_FILE: {schematic.name} has no {target.name} beside "
                "it, and KiCad opens a project by that file"
            )
        who = gui.holder(target)
        if who is not None:
            return {
                "opened": False,
                "already_open": True,
                "notes": [
                    f"{target.name} appears to be open in KiCad already ({who}, "
                    "by KiCad's lock file), so no second window was started.",
                    "KiCad 10 does not reload a schematic that changed on disk "
                    "and cannot be told to: in the Schematic Editor, revert the "
                    "sheet or close and reopen it to see a change.",
                ],
            }
        opener = self._opener
        if opener is None:
            program = gui.find_kicad(Path(self._kicad().command[0]))
            if program is None:
                raise ToolError(
                    "E_KICAD_GUI_NOT_FOUND: no KiCad program is installed beside "
                    f"{self._kicad().command[0]}"
                )

            def start(path: Path, program: Path = program) -> None:
                gui.open_project(program, path)

            opener = start
        try:
            opener(target)
        except OSError as exc:
            raise ToolError(f"E_KICAD_GUI_FAILED: {exc}") from exc
        return {
            "opened": True,
            "already_open": False,
            "notes": [
                f"KiCad was started on {target.name}. Open the Schematic Editor "
                "from its project window.",
                "After a later change by Kairo, revert the sheet in the Schematic "
                "Editor or reopen it: KiCad 10 does not reload a changed file.",
            ],
        }

    def allowed(self, folder: str) -> Path:
        """Resolve a path and check it is under an allowed root.

        Args:
            folder: A path the caller named.

        Returns:
            The resolved path.

        Raises:
            ToolError: ``E_PATH_NOT_ALLOWED`` if it is outside every root.
        """
        if "\x00" in folder:
            raise ToolError("E_PATH_NOT_ALLOWED: path contains a null byte")
        path = Path(folder).resolve()
        if not any(path.is_relative_to(root) for root in self._roots):
            raise ToolError(
                f"E_PATH_NOT_ALLOWED: {path} is not under an allowed root "
                f"({[str(r) for r in self._roots]}). Restart the server with "
                "--allowed-root to add one."
            )
        return path

    def kicad(self) -> KicadCli:
        """The kicad-cli in use, found on first need.

        Raises:
            ToolError: ``E_KICAD_UNAVAILABLE`` if none is found.
        """
        return self._kicad()

    def library(self) -> LibraryIndex:
        """The library index, brought up to date once per server run."""
        with self._lock:
            return self._library()

    def schematic(self, project: str) -> Path:
        """The root sheet of a project a caller named.

        Args:
            project: A ``.kicad_pro`` or root ``.kicad_sch`` file, or a
                folder holding one project, under an allowed root.

        Returns:
            The root ``.kicad_sch`` file.

        Raises:
            ToolError: ``E_PROJECT_NOT_FOUND`` or ``E_NOT_ALLOWED``.
        """
        return self._schematic(project)

    def netlist(self, schematic: Path) -> Netlist:
        """KiCad's netlist of a root sheet, exported again only after a change.

        Args:
            schematic: The root ``.kicad_sch`` file, from `schematic`.

        Returns:
            The parts and nets.

        Raises:
            ToolError: ``E_KICAD_UNAVAILABLE``, ``E_NETLIST_UNAVAILABLE`` or
                ``E_NETLIST_MALFORMED``.
        """
        return self._netlist(schematic)

    def _schematic(self, project: str) -> Path:
        """Turn what the caller named into a root sheet under an allowed root."""
        path = self.allowed(project)
        if path.is_dir():
            projects = sorted(path.glob("*.kicad_pro"))
            if len(projects) != 1:
                raise ToolError(
                    f"E_PROJECT_NOT_FOUND: {path} holds {len(projects)} "
                    ".kicad_pro files; name the one to use."
                )
            path = projects[0]
        schematic = path.with_suffix(".kicad_sch")
        if path.suffix not in (".kicad_pro", ".kicad_sch") or not schematic.is_file():
            raise ToolError(
                f"E_PROJECT_NOT_FOUND: expected a .kicad_pro or root .kicad_sch "
                f"file, or a project folder; {schematic} does not exist. "
                "project (action 'list') shows what is there."
            )
        return schematic

    def _kicad(self) -> KicadCli:
        with self._lock:
            if self._cli is None:
                cli, discovery = KicadCli.find(self.settings.kicad_cli)
                if cli is None:
                    searched = "; ".join(discovery.searched) or "nowhere"
                    raise ToolError(
                        f"E_KICAD_UNAVAILABLE: kicad-cli not found (searched: "
                        f"{searched}). Install KiCad 9 or newer, or set "
                        "KAIRO_KICAD_CLI."
                    )
                self._cli = cli
            return self._cli

    def _kicad_version(self) -> KicadVersion:
        version = self._kicad().version()
        if version is None:
            raise ToolError(
                "E_KICAD_UNAVAILABLE: could not read the version from "
                f"{self._kicad().command[0]}."
            )
        return version

    def _erc_result(self, schematic: Path, *, fresh: bool) -> ErcResult:
        """An ERC run for a project: a new one, or the last if nothing changed.

        Paging through one run must not start KiCad again for every page:
        that costs seconds each time and the pages could come from different
        runs. A run that gave no report is never kept. A new run whose
        counts differ from the last, with no project file changed between
        them, says so in its notes.
        """
        signature = _signature(schematic, (".kicad_sch", ".kicad_pro", ".kicad_sym"))
        if not fresh:
            with self._lock:
                cached = self._erc.get(schematic)
            if cached is not None and cached[0] == signature:
                return cached[1]
        result = self._kicad().run_erc(schematic)
        with self._lock:
            last = self._erc.pop(schematic, None)
            if result.status is not ErcStatus.UNAVAILABLE:
                if last is not None and last[0] == signature:
                    notes = result.notes + _unsteady_note(last[1], result)
                    result = dataclasses.replace(result, notes=notes)
                self._erc[schematic] = (signature, result)
        return result

    def _netlist(self, schematic: Path) -> Netlist:
        """KiCad's netlist for a project, exported again only when a sheet changed."""
        signature = _signature(schematic, (".kicad_sch",))
        with self._lock:
            cached = self._netlists.get(schematic)
            if cached is not None and cached[0] == signature:
                return cached[1]
        result = self._kicad().export_netlist(schematic)
        if result.status is not NetlistStatus.OK or result.text is None:
            raise ToolError(f"E_NETLIST_UNAVAILABLE: {result.reason}")
        try:
            netlist = parse_netlist(result.text)
        except NetlistFormatError as exc:
            raise ToolError(f"E_NETLIST_MALFORMED: {exc}") from exc
        with self._lock:
            self._netlists[schematic] = (signature, netlist)
        return netlist

    def _install(self) -> tuple[Path, dict[str, str]]:
        """KiCad's data folder and the path variables it defines."""
        version = self._kicad_version()
        share = Path(self._kicad().command[0]).parent.parent / "share" / "kicad"
        return share, install_variables(share, version.major, os.environ)

    def _library(self) -> LibraryIndex:
        """The library index, brought up to date once per server run."""
        if self._index is not None:
            return self._index
        version = self._kicad_version()
        share, variables = self._install()
        libraries: list[Library] = []
        notes: list[str] = []
        kinds: tuple[tuple[Kind, str], ...] = (
            ("symbol", "sym-lib-table"),
            ("footprint", "fp-lib-table"),
        )
        for kind, name in kinds:
            table = _user_table(name, version, os.environ)
            if table is None:
                table = share / "template" / name
                notes.append(f"no user {name} found; using KiCad's default {table}")
            found, problems = read_library_table(table, kind, variables)
            libraries += found
            notes += [
                f"library table entry {p.nickname or p.table} not used: {p.reason}"
                for p in problems
            ]
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        index = LibraryIndex(
            self.settings.cache_dir / f"library-kicad{version.major}.db"
        )
        started = time.monotonic()
        progress.stage(
            "indexing the KiCad libraries (about half a minute the first time)"
        )
        report = index.update(libraries)
        if report.read:
            notes.append(
                f"indexed {report.read} library files in "
                f"{time.monotonic() - started:.0f} s"
            )
        notes += [
            f"library file not indexed: {p.path} ({p.reason})"
            for p in report.problems[:10]
        ]
        if len(report.problems) > 10:
            notes.append(f"and {len(report.problems) - 10} more files not indexed")
        self._index, self._index_notes = index, notes
        return index


def erc_report(
    result: ErcResult, page: int = 1, violation_type: str | None = None
) -> dict[str, Any]:
    """Lay an ERC result out for a tool response.

    Args:
        result: The classified ERC result.
        page: Which page of violations, from 1.
        violation_type: Show only violations of this type.

    Returns:
        Status, counts and one page of the violations that count, errors
        first.
    """
    active = _active(result)
    by_type = Counter(v.type for v in active)
    library = sum(n for kind, n in by_type.items() if kind in LIBRARY_FINDINGS)
    # Errors first, so the first page holds what matters most however many
    # warnings a board has. The sort is stable: KiCad's order is kept within
    # each group.
    active.sort(key=lambda v: v.severity != "error")
    if violation_type is not None:
        if violation_type not in by_type:
            raise ToolError(
                f"E_VIOLATION_TYPE_UNKNOWN: this run has no violation of type "
                f"{violation_type!r}. Types present: {sorted(by_type) or 'none'}."
            )
        active = [v for v in active if v.type == violation_type]
    if not active and page > 1:
        raise ToolError(
            f"E_PAGE_OUT_OF_RANGE: this run is {result.status.value} "
            f"({result.reason}) and has no violations to page; call project "
            "(action 'erc') with page 1."
        )
    violations = [
        {
            "type": v.type,
            "severity": v.severity,
            "sheet": v.sheet,
            "description": v.description,
            "items": [item.description for item in v.items],
        }
        for v in active
    ]
    return {
        "status": result.status.value,
        "passed": result.status is ErcStatus.CLEAN,
        "reason": result.reason,
        "kicad_version": result.kicad_version,
        "errors": result.error_count,
        "warnings": result.warning_count,
        "excluded": result.excluded_count,
        "design_findings": len(active) - library,
        "library_findings": library,
        "library_findings_note": (
            "footprint_link_issues, lib_symbol_issues and lib_symbol_mismatch "
            "say a library was not found on this machine; they are still "
            "findings and are never waived"
        ),
        "by_type": dict(sorted(by_type.items())),
        "ignored_checks": list(result.ignored_checks),
        "violation_type": violation_type,
        **_page("violations", violations, page, VIOLATIONS_PER_PAGE),
        "notes": [*result.notes, *_scale_note(result.kicad_version)],
    }


def _active(result: ErcResult) -> list[ErcViolation]:
    """The violations that count.

    Left out: violations a person waived, and violations of checks the
    project has switched off, neither of which KiCad counts.
    """
    return [v for v in result.violations if not v.excluded and v.severity != "ignored"]


def _unsteady_note(before: ErcResult, after: ErcResult) -> tuple[str, ...]:
    """A warning that two runs on the same files disagree, when they do.

    KiCad's ERC is not always repeatable. Measured on KiCad 10.0.6 with
    Antmicro's PolarFire SoM: six runs on untouched copies gave 15, 16, 17,
    15, 16 and 16 ``multiple_net_names`` warnings. A caller comparing two
    runs must not read such a difference as the result of a change.
    """
    was = Counter(v.type for v in _active(before))
    now = Counter(v.type for v in _active(after))
    moved = [
        f"{kind} ({was[kind]} then {now[kind]})"
        for kind in sorted(was.keys() | now.keys())
        if was[kind] != now[kind]
    ]
    if not moved:
        return ()
    return (
        "No project file has changed since the previous run, yet KiCad's "
        f"counts differ: {', '.join(moved)}. KiCad's ERC is not always "
        "repeatable, so this difference does not come from the design.",
    )


def _scale_note(kicad_version: str | None) -> list[str]:
    """A warning about lengths in ERC descriptions, where this KiCad needs one."""
    version = KicadVersion.parse(kicad_version or "")
    if version is None:
        return [
            "The KiCad version is not known, so lengths quoted in the "
            "descriptions cannot be trusted: before 10.0.7 KiCad wrote them "
            "at one hundredth of their size."
        ]
    if (version.major, version.minor, version.patch) < _ERC_SCALE_FIXED_IN:
        return [
            f"KiCad {version.raw} writes lengths in these descriptions at one "
            "hundredth of their size (KiCad issue 25582, fixed in 10.0.7): "
            "'length 0.0254 mm' means 2.54 mm."
        ]
    return []


#: What every session that loads Kairo carries (`build_server`).
#: What a write-tier server tells every client; other tiers have their own.
INSTRUCTIONS = protocol.instructions("write")


def _require[T](value: T | None, param: str, action: str) -> T:
    """Return ``value`` or raise ``E_ARG_MISSING`` naming ``action`` and ``param``."""
    if value is None:
        raise ToolError(f"E_ARG_MISSING: action {action!r} requires {param}.")
    return value


def build_server(settings: Settings) -> MCPServer:
    """Build the MCP server with the tier's consolidated domain tools registered.

    Args:
        settings: The allowed roots, cache folder and kicad-cli to use.

    Returns:
        The server, ready to run.
    """
    if settings.tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}; got {settings.tier!r}")
    workspace = Workspace(settings)
    design_tools = DesignTools(workspace)
    started = provenance.capture()
    calls = CallLog(settings.cache_dir)
    server = _LeanServer(
        "kairo",
        version=__version__,
        # Every session that loads Kairo carries these, so they hold only
        # the rules every call needs; go's steps and each result say the
        # rest (default margins, refusals, when to stop) where they apply.
        instructions=(
            protocol.lazy_instructions()
            if settings.lazy_tools
            else protocol.instructions(settings.tier)
        ),
    )
    # One design tool runs at a time: they share sessions and the index.
    design_lock = threading.Lock()

    def one_at_a_time(
        function: Callable[..., dict[str, Any]],
    ) -> Callable[..., dict[str, Any]]:
        @functools.wraps(function)
        def call(*args: Any, **kwargs: Any) -> dict[str, Any]:
            with design_lock:
                return function(*args, **kwargs)

        return call

    def own_listing() -> dict[str, Any] | None:
        # Tools run in a worker thread; the listing is async, so it is
        # fetched back on the event loop. Outside one, it is not observed.
        try:
            listed = anyio.from_thread.run(server.list_tools)
        except RuntimeError:
            return None
        return {
            tool.name: tool.model_dump(by_alias=True, exclude_none=True)
            for tool in listed
            if tool.name != "kairo_start"
        }

    def server_info() -> dict[str, Any]:
        bundle = settings.bundle_dir
        return {
            "version": __version__,
            **provenance.describe(started),
            "extension": provenance.bundle_check(
                bundle,
                {name: doc.what for name, doc in TOOL_DOCS.items()},
                __version__,
                environment=Distributors.KEYS,
                tier=settings.tier,
                listing=own_listing() if bundle is not None else None,
            ),
            "tier": settings.tier,
            "allowed_roots": [str(r) for r in settings.allowed_roots],
            "cache_dir": str(settings.cache_dir),
            "programs": _programs(settings),
            "distributors": design_tools.distributors_set_up(),
        }

    def recent_calls(
        limit: int = 20, tool: str | None = None, failed_only: bool = False
    ) -> dict[str, Any]:
        return calls.recent(limit, tool, failed_only)

    def project_tool(
        action: Literal[
            "list", "summary", "read", "trace_net", "erc", "render", "open"
        ],
        project: str | None = None,
        what: Literal["components", "nets"] = "components",
        net: str | None = None,
        run_erc: bool = True,
        violation_type: str | None = None,
        page: int = 1,
    ) -> dict[str, Any]:
        if action == "list":
            return workspace.list_projects(page=page)
        target = _require(project, "project", action)
        if action == "summary":
            return workspace.project_summary(target, run_erc=run_erc)
        if action == "read":
            return workspace.read_schematic(target, what=what, page=page)
        if action == "trace_net":
            return workspace.trace_net(target, _require(net, "net", action), page=page)
        if action == "erc":
            return workspace.run_erc(target, page=page, violation_type=violation_type)
        if action == "render":
            return workspace.render_schematic(target)
        return workspace.open_in_kicad(target)

    def library_tool(
        action: Literal["find_symbol", "symbol_pins", "find_footprint", "schema"],
        query: str | None = None,
        lib_id: str | None = None,
        part: str = "design",
        limit: int = 10,
        page: int = 1,
    ) -> dict[str, Any]:
        if action == "find_symbol":
            return workspace.find_symbol(_require(query, "query", action), limit=limit)
        if action == "symbol_pins":
            return workspace.get_symbol_pins(
                _require(lib_id, "lib_id", action), page=page
            )
        if action == "find_footprint":
            return workspace.find_footprint(
                _require(query, "query", action), limit=limit
            )
        with design_lock:
            return design_tools.design_schema(part=part)

    def _find_filters(given: dict[str, Any] | None) -> dict[str, Any]:
        if given is None:
            return {}
        unknown = sorted(set(given) - _FIND_FILTERS)
        if unknown:
            raise ToolError(
                "E_PART_QUERY: unknown filter(s): "
                f"{', '.join(unknown)}. Allowed: "
                f"{', '.join(sorted(_FIND_FILTERS))}"
            )
        return dict(given)

    def _run_parts(
        action: str,
        kind: str | None,
        value: str | None,
        filters: dict[str, Any] | None,
        queries: list[dict[str, Any]] | None,
        part: str | None,
        url: str | None,
        file: str | None,
        search: str | None,
        pages: list[int] | int | str | None,
        record: dict[str, Any] | None,
        limit: int,
    ) -> dict[str, Any]:
        if action == "find":
            if queries is not None:
                if not 1 <= len(queries) <= 25:
                    raise ToolError(
                        "E_PART_QUERY_INVALID: queries must contain 1 to 25 items."
                    )
                results: list[dict[str, Any]] = []
                for idx, item in enumerate(queries):
                    q_kind = item.get("kind")
                    q_value = item.get("value")
                    if not isinstance(q_kind, str) or not q_kind.strip():
                        raise ToolError(
                            f"E_PART_QUERY_INVALID: queries[{idx}] requires 'kind'."
                        )
                    if not isinstance(q_value, str) or not q_value.strip():
                        raise ToolError(
                            f"E_PART_QUERY_INVALID: queries[{idx}] requires 'value'."
                        )
                    raw_filters = item.get("filters")
                    if raw_filters is not None and not isinstance(raw_filters, dict):
                        raise ToolError(
                            f"E_PART_QUERY_INVALID: queries[{idx}].filters "
                            "must be an object."
                        )
                    inline_filters = {
                        k: v for k, v in item.items() if k in _FIND_FILTERS
                    }
                    unknown_keys = sorted(
                        set(item)
                        - {"ref", "kind", "value", "filters", "limit"}
                        - _FIND_FILTERS
                    )
                    if unknown_keys:
                        raise ToolError(
                            f"E_PART_QUERY_INVALID: queries[{idx}] has unknown key(s): "
                            f"{', '.join(unknown_keys)}."
                        )
                    merged_filters = {
                        **_find_filters(inline_filters or None),
                        **_find_filters(cast("dict[str, Any] | None", raw_filters)),
                    }
                    q_limit = item.get("limit", 3)
                    if isinstance(q_limit, bool) or not isinstance(q_limit, int):
                        raise ToolError(
                            f"E_PART_QUERY_INVALID: queries[{idx}].limit "
                            "must be an integer."
                        )
                    res = design_tools.find_part(
                        q_kind, q_value, **merged_filters, limit=q_limit
                    )
                    if item.get("ref") is not None:
                        res = {"ref": str(item["ref"]), **res}
                    results.append(res)
                return {"count": len(results), "results": results}
            number = _part_number(value or "") or _part_number(part or "")
            if number:
                # Told that a number belongs to lookup, a small model put the
                # next number here too. What it wants is plain, so it is given.
                found = design_tools.lookup_part(number)
                return {
                    **found,
                    "notes": [
                        f"{number} is a part number, so this is lookup's answer: "
                        "find searches by kind and value.",
                        *found["notes"],
                    ],
                }
            return design_tools.find_part(
                _require(kind, "kind", action),
                _require(value, "value", action),
                **_find_filters(filters),
                limit=limit,
            )
        if action == "lookup":
            return design_tools.lookup_part(_require(part, "part", action))
        if action == "fetch_datasheet":
            return design_tools.fetch_datasheet(part=part, url=url)
        if action == "read_datasheet":
            return design_tools.read_datasheet(
                _require(file, "file", action), search=search, pages=pages, part=part
            )
        if action == "owned":
            return design_tools.owned_parts(search)
        if settings.tier == "read":
            raise ToolError(
                f"E_TIER_DENIED: parts action {action!r} requires --tier propose or "
                "write."
            )
        if action == "import":
            if file is None and record is not None and set(record) == {"forget"}:
                return design_tools.forget_owned(str(record["forget"]))
            return design_tools.import_parts(_require(file, "file", action))
        raw = _require(record, "record", action)
        needed = ("mpn", "manufacturer", "document", "revision")
        missing = [k for k in needed if k not in raw]
        facts = raw.get("facts", {})
        pin_roles = raw.get("pin_roles")
        if missing or not isinstance(facts, dict):
            raise ToolError(
                "E_PART_INVALID: record needs mpn, manufacturer, document, "
                "revision and facts (as an object) or pin_roles."
            )
        if not facts and not (isinstance(pin_roles, dict) and pin_roles):
            raise ToolError(
                "E_PART_INVALID: record needs non-empty facts or pin_roles."
            )
        return design_tools.save_part(
            mpn=str(raw["mpn"]),
            manufacturer=str(raw["manufacturer"]),
            document=str(raw["document"]),
            revision=str(raw["revision"]),
            facts=cast("dict[str, Any]", facts),
            pin_roles=cast("dict[str, str] | None", pin_roles),
        )

    def parts_read_tool(
        action: Literal["find", "lookup", "fetch_datasheet", "read_datasheet", "owned"],
        kind: str | None = None,
        value: str | None = None,
        filters: dict[str, Any] | None = None,
        queries: list[dict[str, Any]] | None = None,
        part: str | None = None,
        url: str | None = None,
        file: str | None = None,
        search: str | None = None,
        pages: list[int] | int | str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        return _run_parts(
            action,
            kind,
            value,
            filters,
            queries,
            part,
            url,
            file,
            search,
            pages,
            None,
            limit,
        )

    def parts_propose_tool(
        action: Literal[
            "find",
            "lookup",
            "fetch_datasheet",
            "read_datasheet",
            "owned",
            "save",
            "import",
        ],
        kind: str | None = None,
        value: str | None = None,
        filters: dict[str, Any] | None = None,
        queries: list[dict[str, Any]] | None = None,
        part: str | None = None,
        url: str | None = None,
        file: str | None = None,
        search: str | None = None,
        pages: list[int] | int | str | None = None,
        record: dict[str, Any] | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        return _run_parts(
            action,
            kind,
            value,
            filters,
            queries,
            part,
            url,
            file,
            search,
            pages,
            record,
            limit,
        )

    def server_tool(
        action: Literal["info", "recent_calls"] = "info",
        limit: int = 20,
        tool: str | None = None,
        failed_only: bool = False,
    ) -> dict[str, Any]:
        if action == "info":
            return server_info()
        return recent_calls(limit=limit, tool=tool, failed_only=failed_only)

    def calc_tool(
        action: Literal["formula", "list", "compare_options"] = "formula",
        name: str | None = None,
        inputs: dict[str, Any] | None = None,
        requirements: dict[str, Any] | None = None,
        candidates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if action == "list":
            return design_tools.calc("list", {})
        if action == "compare_options":
            return design_tools.compare_options(
                _require(requirements, "requirements", action),
                _require(candidates, "candidates", action),
            )
        calc_name = _require(name, "name", action)
        if calc_name == "list":
            return design_tools.calc("list", inputs or {})
        return design_tools.calc(calc_name, _require(inputs, "inputs", action))

    def analyze_tool(
        action: Literal[
            "accuracy",
            "power_tree",
            "plan",
            "verify",
            "check_schematic",
            "simulate",
            "simulate_schematic",
        ],
        design: dict[str, Any] | str | None = None,
        folder: str | None = None,
        project: str | None = None,
        draft: bool = False,
        request: dict[str, Any] | None = None,
        parts: list[str] | None = None,
        facts: dict[str, Any] | None = None,
        nets: list[str] | None = None,
    ) -> dict[str, Any]:
        if action == "accuracy":
            return design_tools.accuracy_report(_require(design, "design", action))
        if action == "power_tree":
            return design_tools.analyze_power_tree(_require(design, "design", action))
        if action == "plan":
            return design_tools.plan_design(
                _require(design, "design", action), draft=draft
            )
        if action == "verify":
            return design_tools.verify_design(_require(folder, "folder", action))
        if action == "check_schematic":
            return design_tools.check_schematic(
                _require(project, "project", action), facts=facts
            )
        if action == "simulate":
            return design_tools.simulate(
                _require(design, "design", action),
                _require(request, "request", action),
                nets=nets,
            )
        return design_tools.simulate_schematic(
            _require(project, "project", action),
            _require(parts, "parts", action),
            _require(request, "request", action),
            facts=facts,
            nets=nets,
        )

    def design_tool(
        action: Literal["apply", "edit", "review", "undo"],
        folder: str,
        design: dict[str, Any] | str | None = None,
        operations: list[dict[str, Any]] | str | None = None,
    ) -> dict[str, Any]:
        if action == "apply":
            return design_tools.apply_design(_require(design, "design", action), folder)
        if action == "edit":
            return design_tools.edit_design(
                folder, _require(operations, "operations", action)
            )
        if action == "review":
            return design_tools.review_project(folder)
        return design_tools.undo(folder)

    def schematic_tool(
        action: Literal["set_value", "edit", "save_facts"],
        project: str,
        ref: str | None = None,
        value: str | None = None,
        operations: list[dict[str, Any]] | str | None = None,
        max_changed_ratio: float | None = None,
        facts: dict[str, Any] | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        if action == "set_value":
            return design_tools.set_value(
                project,
                _require(ref, "ref", action),
                _require(value, "value", action),
            )
        if action == "edit":
            return design_tools.edit_schematic(
                project,
                _require(operations, "operations", action),
                max_changed_ratio=max_changed_ratio,
            )
        return design_tools.save_facts(
            project, _require(facts, "facts", action), replace=replace
        )

    def board_tool(
        folder: str,
        design: dict[str, Any] | str | None = None,
        passes: int = 30,
        effort: float = 1.0,
        replace_places: bool = False,
        export: bool = True,
        engine: str = "kairo",
        tries: int = 1,
        placements: int = 1,
    ) -> dict[str, Any]:
        return design_tools.make_board(
            folder,
            design=design,
            passes=passes,
            effort=effort,
            replace_places=replace_places,
            export=export,
            engine=engine,
            tries=tries,
            placements=placements,
        )

    tools: dict[str, Callable[..., dict[str, Any]]] = {
        "project": project_tool,
        "library": library_tool,
        "parts": one_at_a_time(
            parts_read_tool if settings.tier == "read" else parts_propose_tool
        ),
        "server": server_tool,
        "calc": one_at_a_time(calc_tool),
        "analyze": one_at_a_time(analyze_tool),
        "design": one_at_a_time(design_tool),
        "schematic": one_at_a_time(schematic_tool),
        "board": one_at_a_time(board_tool),
    }
    offered = TIERS[: TIERS.index(settings.tier) + 1]
    offered_names = [name for name in tools if TOOL_DOCS[name].tier in offered]
    guard = CallGuard(calls_per_window=settings.calls_per_ten_minutes)

    def register_all() -> None:
        for name in offered_names:
            server.add_tool(
                _compact(tools[name], name, guard, calls),
                name=name,
                description=TOOL_DOCS[name].text(),
            )

    if settings.lazy_tools:
        start_lock = threading.Lock()
        revealed = False

        async def kairo_start(ctx: Context, reason: str = "") -> CallToolResult:
            nonlocal revealed
            with start_lock:
                if not revealed:
                    register_all()
                    revealed = True
            await ctx.session.send_tool_list_changed()
            data: dict[str, Any] = {
                "started": True,
                "tier": settings.tier,
                "reason": reason,
                "tools": offered_names,
                "workflow": protocol.instructions(settings.tier),
            }
            return CallToolResult(
                content=[TextContent(type="text", text=response_text(data))],
                structured_content=data,
            )

        server.add_tool(
            kairo_start,
            name="kairo_start",
            description=LAZY_START_DOC.text(),
        )
    else:
        register_all()

    def go(request: str = "") -> str:
        return protocol.prompt(settings.tier, request)

    server.add_prompt(
        Prompt.from_function(
            go,
            name="go",
            title="Kairo, go",
            description=(
                "Design or check a circuit with Kairo, by Kairo's own "
                "order of work. Say what you want in request."
            ),
        )
    )
    return server


class _LeanServer(MCPServer):
    """An MCP server whose tool listing carries only what a model reads.

    The listing is paid for in every session that loads Kairo, so it is
    trimmed: the library's generated titles (each an argument's name again),
    the ``null`` alternative and ``default: null`` of optional arguments
    (an argument left out of ``required`` already says it), and the output
    schema, which for every tool said only "an object". Calls are validated
    against the full schemas as before, and results still carry their
    structured content.
    """

    async def list_tools(self) -> list[ListedTool]:
        """The tools, with lean input schemas and no output schemas."""
        listed = await super().list_tools()
        return [
            tool.model_copy(
                update={
                    "input_schema": _lean_schema(tool.input_schema),
                    "output_schema": None,
                }
            )
            for tool in listed
        ]


def _lean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """A JSON schema without titles, and optional arguments without null."""
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key == "properties" and isinstance(value, dict):
            properties = cast("dict[str, dict[str, Any]]", value)
            out[key] = {name: _lean_property(prop) for name, prop in properties.items()}
        else:
            out[key] = value
    return out


def _lean_property(prop: dict[str, Any]) -> dict[str, Any]:
    """One argument's schema, its title dropped and an optional ``X | None`` as X."""
    lean = {k: v for k, v in prop.items() if k != "title"}
    options = lean.get("anyOf")
    if isinstance(options, list) and lean.get("default", "") is None:
        kept = [o for o in cast("list[Any]", options) if o != {"type": "null"}]
        del lean["default"]
        del lean["anyOf"]
        if len(kept) == 1:
            lean.update(cast("dict[str, Any]", kept[0]))
        else:
            lean["anyOf"] = kept
    return lean


def response_text(data: dict[str, Any]) -> str:
    """The text a client is sent for a tool's result.

    JSON with no spaces or line breaks. Left alone, the MCP library sends
    it indented, which on real boards is about two fifths more characters
    for the same content. A list of records that share their fields is
    sent as a table (`_tabled`); the structured result keeps the records.

    Args:
        data: The tool's result.

    Returns:
        The result as compact JSON.
    """
    return json.dumps(_tabled(data), separators=(",", ":"), ensure_ascii=False)


#: A list of at least this many records sharing their fields is a table.
_TABLE_ROWS = 3


def _tabled(value: Any) -> Any:
    """A result with each list of like records as ``{columns, rows}``.

    Each record of a long list repeats its field names: on a 75-pin net
    they were two fifths of ``trace_net``'s text. A list whose records
    all have the same fields, in the same order, is sent as the fields
    once and each record's values as a row.
    """
    if isinstance(value, dict):
        mapping = cast("dict[str, Any]", value)
        return {key: _tabled(item) for key, item in mapping.items()}
    if not isinstance(value, list):
        return value
    items = [_tabled(item) for item in cast("list[Any]", value)]
    if len(items) < _TABLE_ROWS or not all(isinstance(i, dict) for i in items):
        return items
    records = cast("list[dict[str, Any]]", items)
    columns = list(records[0])
    if not columns or any(list(r) != columns for r in records[1:]):
        return items
    return {"columns": columns, "rows": [list(r.values()) for r in records]}


def _compact(
    function: Callable[..., dict[str, Any]],
    name: str,
    guard: CallGuard,
    calls: CallLog,
) -> Callable[..., Any]:
    """Wrap a tool for the client: compact text, refusals, progress, the log.

    The tool runs on a worker thread while this sends progress (see
    `kairo.progress`). Its answer goes back as compact JSON. An error it
    raises on purpose, with a stable code, goes back as a refusal (see
    `kairo.refusal`); any other is left to the MCP library, which keeps
    a crash's text on the server. A looping caller is stopped. Every
    call, refused or not, goes into the call log (`kairo.calllog`).
    """

    def refused(
        exc: BaseException, began: float, call_name: str, arguments: str
    ) -> CallToolResult:
        result = _refused(exc)
        data: dict[str, Any] = result.structured_content or {}
        calls.record(
            call_name,
            time.monotonic() - began,
            "refused",
            code=str(data.get("code", "")),
            arguments=arguments,
            message=str(data.get("error", "")),
        )
        return result

    def work(call_name: str, kwargs: dict[str, Any]) -> CallToolResult:
        began = time.monotonic()
        arguments = json.dumps([[], kwargs], sort_keys=True, default=str)
        shown = json.dumps(kwargs, sort_keys=True, default=str, ensure_ascii=False)
        try:
            guard.before(call_name, arguments)
        except LoopError as exc:
            return refused(exc, began, call_name, shown)
        try:
            data = function(**kwargs)
        except Exception as exc:
            # A call that fails the same way each time is a loop too.
            guard.after(
                call_name,
                arguments,
                f"{type(exc).__name__}: {exc}",
                error=str(exc).partition(":")[0][:60] or type(exc).__name__,
            )
            if isinstance(exc, ToolError):
                return refused(exc, began, call_name, shown)
            calls.record(
                call_name,
                time.monotonic() - began,
                "error",
                code=type(exc).__name__,
                arguments=shown,
                message=str(exc),
            )
            raise
        text = response_text(data)
        guard.after(call_name, arguments, text)
        calls.record(call_name, time.monotonic() - began, "ok", arguments=shown)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=data,
        )

    @functools.wraps(function)
    async def call(ctx: Context, **kwargs: Any) -> CallToolResult:
        latest = [""]
        action = kwargs.get("action")
        call_name = f"{name}.{action}" if isinstance(action, str) and action else name

        def named(stage: str) -> None:
            latest[0] = stage

        async def send(seconds: float, message: str) -> None:
            await ctx.report_progress(seconds, None, message)

        # The tool's own error is kept and raised after the task group,
        # which would otherwise wrap it in an exception group.
        outcome: list[CallToolResult | Exception] = []

        def run() -> None:
            try:
                outcome.append(work(call_name, kwargs))
            except Exception as exc:
                outcome.append(exc)

        async with anyio.create_task_group() as group:
            group.start_soon(progress.heartbeat, send, call_name, lambda: latest[0])
            with progress.listening(named):
                # Not abandoned on cancel: a write half done is worse than
                # one finished that nobody reads.
                await anyio.to_thread.run_sync(run)
            group.cancel_scope.cancel()
        (result,) = outcome
        if isinstance(result, Exception):
            raise result
        return result

    # The client sees the tool's own arguments; the library fills in ctx,
    # found by its type, and leaves it out of the arguments it describes.
    own = inspect.signature(function, eval_str=True)
    context = inspect.Parameter(
        "ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context
    )
    call.__signature__ = own.replace(  # pyright: ignore[reportAttributeAccessIssue]
        parameters=[*own.parameters.values(), context]
    )
    call.__annotations__ = {**function.__annotations__, "ctx": Context}
    return call


def _programs(settings: Settings) -> dict[str, Any]:
    """Where each outside program was found, and its version, for server_info."""
    cli, discovery = KicadCli.find(settings.kicad_cli)
    kicad_version = cli.version() if cli is not None else None
    found: dict[str, Any] = {
        "kicad_cli": {
            "path": str(discovery.path) if discovery.path else None,
            "version": kicad_version.raw if kicad_version else None,
            "searched": list(discovery.searched),
        }
    }
    engines: tuple[tuple[Engine, Path | None], ...] = (
        ("ngspice", settings.ngspice),
        ("xyce", settings.xyce),
    )
    for engine, explicit in engines:
        simulator, searched = find_simulator(engine, explicit)
        found[engine] = {
            "path": str(simulator.path) if simulator else None,
            "version": simulator.version if simulator else None,
            "searched": list(searched),
        }
    return found


def _refused(exc: BaseException) -> CallToolResult:
    """A refusal as the client is sent it: the same data as text and object."""
    data = refusal(exc)
    return CallToolResult(
        content=[TextContent(type="text", text=response_text(data))],
        structured_content=data,
        is_error=True,
    )


def find_projects(roots: Sequence[Path], budget: int) -> tuple[list[Path], bool]:
    """Find the .kicad_pro files under some folders, looking at a bounded number.

    Folders matching `SKIPPED_FOLDERS` are not entered, nor are links to
    folders, which could lead outside a root or round in a loop, nor the
    backups Kairo's own writes keep in a project (`BACKUP_FOLDER`), which
    hold earlier copies of it.

    Args:
        roots: The folders to search.
        budget: Most folder entries to look at, across all roots.

    Returns:
        The projects found, sorted, and whether every folder was searched.
    """
    found: list[Path] = []
    seen = 0
    waiting = list(reversed(roots))
    while waiting:
        folder = waiting.pop()
        try:
            with os.scandir(folder) as entries:
                listed = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in listed:
            seen += 1
            if seen > budget:
                return sorted(found), False
            if entry.is_dir(follow_symlinks=False):
                path = Path(entry.path)
                kept = path.parts[-2:] == BACKUP_FOLDER.parts
                if not SKIPPED_FOLDERS.match(entry.name) and not kept:
                    waiting.append(path)
            elif entry.name.endswith(".kicad_pro") and entry.is_file():
                found.append(Path(entry.path))
    return sorted(found), True


def _signature(schematic: Path, suffixes: tuple[str, ...]) -> object:
    """What identifies the state of a project's files with these suffixes."""
    return tuple(
        (str(p), p.stat().st_mtime_ns, p.stat().st_size)
        for p in sorted(schematic.parent.rglob("*"))
        if p.suffix in suffixes and p.is_file()
    )


def _page(
    key: str, items: list[dict[str, Any]], page: int, size: int
) -> dict[str, Any]:
    """One page of a list, with enough to ask for the rest."""
    pages = max((len(items) + size - 1) // size, 1)
    if page < 1 or page > pages:
        raise ToolError(
            f"E_PAGE_OUT_OF_RANGE: {key} has pages 1 to {pages}; got page {page}."
        )
    return {
        f"{key}_total": len(items),
        f"{key}_page": page,
        f"{key}_pages": pages,
        key: items[(page - 1) * size : page * size],
    }


#: A part number: TPS54331DR, or a type that starts with a digit or two, such
#: as 2N3904 or 74HC595, which no quantity (100nF) is written like.
_NUMBER = re.compile(
    r"(?=(?:.*\d){3})(?:[A-Z][A-Z0-9./-]{4,}|\d{1,2}[A-Z]{1,3}\d{3,}[A-Z0-9./-]*)",
    re.I,
)
#: The endings of a part number that name its package, grade or reel.
_ENDINGS = (re.compile(r"[-/]?[A-Z]+\d?$", re.I), re.compile(r"[-/][^-/]*$"))
#: What looks like a part number and is a package or a chip size.
_PACKAGE_WORD = re.compile(
    r"(?:TO|SOT|SOD|SC|DO|DIP|SOP?|SOIC|T?SSOP|MSOP|V?QFN|DFN|[TL]QFP|BGA)-?\d.*"
    r"|(?:R|C|L|D|LED)?(?:0201|0402|0603|0805|1206|1210|1812|2010|2512)",
    re.I,
)
_NO_SYMBOL = (
    "KiCad's libraries here have no symbol for {0}. "
    "Never draw {0} with another part's symbol, and never change the part "
    "yourself: its pins and figures differ. Tell the user. They can add the "
    "maker's symbol in KiCad (Preferences, Manage Symbol Libraries) and restart "
    "Kairo, or choose a part that has one."
)


def _part_number(query: str) -> str:
    """The one word of a search that is a part number, or nothing."""
    words = [
        w
        for w in query.rpartition(":")[2].split()
        if _NUMBER.fullmatch(w) and not _PACKAGE_WORD.fullmatch(w)
    ]
    return words[0] if len(words) == 1 else ""


def _shorter(number: str) -> Iterator[str]:
    """A part number with its endings taken off one by one, the longest first."""
    logic = re.sub(r"^[A-Z]{2,3}(?=74[A-Z])", "", number, flags=re.I)
    if logic != number:  # KiCad has SN74LVC1G08 as 74LVC1G08.
        yield logic
        number = logic
    while True:
        for ending in _ENDINGS:
            number, cut = ending.subn("", number, count=1)
            if cut:
                break
        else:
            return
        if not _NUMBER.fullmatch(number):
            return
        yield number


def _names(symbol: SymbolSummary, number: str) -> bool:
    """Whether a symbol's own name or description has the number."""
    return number.upper() in f"{symbol.lib_id} {symbol.description}".upper()


def _nearest[T](
    search: Callable[[str], list[T]], query: str
) -> tuple[list[T], list[str]]:
    """What a search finds with one word left out, when it found nothing whole.

    A caller that asks for ``C_Ceramic 0603`` when the library says
    ``C_0603_1608Metric`` is one word from an answer, and an empty list
    does not tell it which word. A word joined by ``_``, ``-`` or ``:``
    (``LED_SMD_0603``, where the library has ``LED_SMD:LED_0603_1608Metric``)
    is first searched as its parts. Then each word is left out in turn, and
    the first search that finds anything is returned with a note saying so.

    Returns:
        The matches and the note, or nothing and a note that no word
        left out helps.
    """
    words = query.split()
    parts = [part for part in re.split(r"[\s_:-]+", query) if part]
    if len(parts) > len(words):
        found = search(" ".join(parts))
        if found:
            return found, [
                f"Nothing has {query!r} as written. These have each of its "
                f"parts ({', '.join(repr(p) for p in parts)}): use a lib_id "
                "given here as it is."
            ]
        words = parts
    if len(words) < 2:
        return [], []
    for index, word in enumerate(words):
        found = search(" ".join(words[:index] + words[index + 1 :]))
        if found:
            return found, [
                f"Nothing has every word of {query!r}. These have every word "
                f"but {word!r}: search with other words, not the same again."
            ]
    return [], [
        f"Nothing has every word of {query!r}, nor all but one of them: "
        "search with one plain word, such as a size or a package name."
    ]


#: Words people use for a part that KiCad's symbol libraries do not, each
#: with what the libraries call it. A pin header's symbol is described only
#: as a "Generic connector", so a search for "header" finds boards and
#: modules that have one instead.
VOCABULARY = {
    "header": (
        "KiCad names headers by rows and pins, and only the name tells them "
        "apart: Connector:Conn_01x02_Pin is one row of 2 male pins (a pin "
        "header), Connector:Conn_01x02_Socket a socket for them, and "
        "Connector_Generic:Conn_01x02 a connector of either kind; Conn_02x05 "
        "is two rows of 5. The header itself is its footprint, found with "
        "find_footprint, for example 'PinHeader 1x02'."
    ),
}


def _vocabulary(query: str) -> list[str]:
    """Notes for words in a query that KiCad's libraries name otherwise."""
    words = query.lower().replace("_", " ").split()
    return [note for word, note in VOCABULARY.items() if any(word in w for w in words)]


#: A web address in a library description.
_URL = re.compile(r"\s*\(?https?://\S+?(?=[,)\s]|$)\)?,?")

#: Words KiCad's generated footprints all end with, which tell a model nothing.
_GENERATED = re.compile(r",?\s*generated with kicad-footprint-generator\S*", re.I)

#: Where a generated footprint's body size came from, in parentheses.
_BODY_SOURCE = re.compile(r"[,.]?\s*\(Body size[^)]*\)", re.I)

#: The longest description a search row keeps.
BRIEF = 160


def _brief(description: str) -> str:
    """A library description as a search row shows it.

    A search returns up to 50 rows and a model reads every one, so each
    keeps its description without the web addresses, body-size sources and
    generator's note KiCad's own footprints carry, cut at a word to
    `BRIEF` characters.
    The keywords and tags are left out of the row: they decide what
    matches, and mostly repeat the description. get_symbol_pins gives a
    symbol's whole description.
    """
    text = _URL.sub(" ", _BODY_SOURCE.sub("", description))
    text = _GENERATED.sub("", text)
    text = re.sub(r"\(\s*[,:]?\s*\)", "", text)
    text = re.sub(r"\s+([,)])", r"\1", re.sub(r"\s+", " ", text)).strip(" ,")
    if len(text) <= BRIEF:
        return text
    return text[:BRIEF].rsplit(" ", 1)[0].rstrip(",;: ") + "..."


def _limit(limit: int) -> int:
    if not 1 <= limit <= 50:
        raise ToolError(f"E_LIMIT_OUT_OF_RANGE: limit must be 1 to 50; got {limit}.")
    return limit


def _user_table(
    name: str, version: KicadVersion, environ: Mapping[str, str]
) -> Path | None:
    """The user's own library table, where Kairo knows KiCad keeps it."""
    candidates: list[Path] = []
    if environ.get("KICAD_CONFIG_HOME"):
        candidates.append(Path(environ["KICAD_CONFIG_HOME"]) / name)
    if sys.platform == "win32" and environ.get("APPDATA"):
        folder = f"{version.major}.{version.minor}"
        candidates.append(Path(environ["APPDATA"]) / "kicad" / folder / name)
    return next((path for path in candidates if path.is_file()), None)
