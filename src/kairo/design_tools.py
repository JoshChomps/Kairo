"""The tools that propose and write designs.

Read-tier tools look at projects. These go further, in two tiers:

- **propose**: check a design, run a calculation, analyse its power tree
  or accuracy. Nothing is written.
- **write**: build a design into a project folder, change it, undo a
  change. Every write goes through a session, which backs up what it
  replaces and puts everything back if a check fails.

A write is refused, with the arithmetic, when a requirement cannot be
met. And a model cannot loop: each project has a limit on write attempts
per server run, and after three failed attempts in a row that do not
improve the verifier's score, further attempts are refused until the
user is consulted.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from kairo import protocol
from kairo.accuracy.report import REPORT_FILE, accuracy_report
from kairo.calc import CATALOGUE, Given, calculate
from kairo.calc.options import compare_options, read_candidate, read_requirements
from kairo.ir import Design, PatchError, apply_patch, design_schema, parse_patch
from kairo.ir.models import (
    DRAFT,
    PARAMETERS,
    PIN_ROLES,
    USER_STATED,
    PinRole,
    nested_requirement,
)
from kairo.ir.schema import EXAMPLE
from kairo.ir.text import TEXT_SHAPE, ReadText, TextError, is_text, read_text
from kairo.kicad.cli import ErcResult
from kairo.kicad.drawn import DrawnError, design_name, read_drawn, restrict
from kairo.kicad.netlist import parse_netlist
from kairo.kicad.project_facts import (
    FACTS_FILE,
    FactsFileError,
    facts_text,
    laid_over,
    load_facts,
)
from kairo.kicad.project_writer import write_project
from kairo.kicad.schematic_writer import Style, WriterError, write_schematic
from kairo.kicad.transaction import (
    WRITTEN_RECORD,
    Session,
    TransactionError,
    file_change,
)
from kairo.library import LibraryIndex
from kairo.library.grounding import Grounded, GroundingError, ground
from kairo.library.kinds import is_terminal, is_testpoint
from kairo.parts import Fact, Part, PartsError, PartStore, Source
from kairo.parts.catalogue import (
    FILE_NAME,
    Catalogue,
    CatalogueError,
    CataloguePart,
)
from kairo.parts.distributors import Distributors, lifecycle_of, same_number
from kairo.parts.evidence import is_about, own_figures, read_sheet
from kairo.parts.fill import Filled, Remembered, fill, fill_from_store
from kairo.parts.library_match import generic, match, without_symbol
from kairo.parts.links import LinkedPart, LinkError, is_link, read_link
from kairo.parts.owned import FILE_NAME as OWNED_FILE
from kairo.parts.owned import (
    OwnedError,
    OwnedList,
    OwnedParts,
    looked_up,
    read_list,
)
from kairo.parts.proving import Specs, fill_from_sheets, prove, prove_facts
from kairo.units import Quantity, QuantityError, format_quantity, parse_quantity
from kairo.verify.checklist import FOR_THE_MODEL, checklist
from kairo.verify.connectivity import RAILS, connectivity
from kairo.verify.findings import Finding
from kairo.verify.report import make_report
from kairo.verify.requirements import (
    RequirementResult,
    evaluate_requirements,
    not_checked,
)
from kairo.verify.review import Remark, review_design
from kairo.verify.structure import check_structure

if TYPE_CHECKING:
    from kairo.kicad.drawn_edit import Project
    from kairo.server import Workspace
    from kairo.spice.engines import Simulator
    from kairo.spice.registry import ModelRegistry

#: Units a value may leave out, as component values usually do (1k, 100n).
_BARE_UNITS = frozenset({"", "ohm", "F", "H"})
#: The most metrics one simulate call returns.
MAX_METRICS = 60
#: Where saved parts are kept in Kairo's cache folder when no parts
#: folder is set.
PARTS_FOLDER = "parts"
#: Where persisted write sessions are kept in Kairo's cache folder.
SESSIONS_FOLDER = "sessions"
#: The kinds of regulator the catalogue keeps.
TOPOLOGIES = ("ldo", "buck", "boost")
#: The most unreadable lines one refusal of a design's text lists.
MAX_LINES = 20
#: What a search's value looks like, by the kind of part.
_VALUE_LIKE = {
    "resistor": "10k",
    "capacitor": "10uF",
    "inductor": "15uH",
    "led": "2.1V",
    "regulator": "3.3V",
}
#: What a listing says for buying a part, left out for one already owned.
_TO_BUY = frozenset({"stock", "basic_part"})
#: Rows of a person's own parts, and rows to put right, shown in one answer.
OWNED_ROWS = 25
#: Rows of a datasheet shown in one answer.
DATASHEET_ROWS = 40
#: The most faults, and the most suggestions, one review lists.
REMARKS_LISTED = 15
#: The most nets with an unstated role that check_schematic lists.
UNSTATED_LISTED = 30
#: Write attempts allowed on one project in one server run.
MAX_ROUNDS = 12
#: Failed attempts in a row, none scoring better than the best so far,
#: after which further attempts are refused.
STALL_ROUNDS = 3


@dataclass(slots=True)
class DesignSession:
    """One project being designed in this server run.

    Attributes:
        files: The session its files are written through.
        designs: The designs applied, oldest first; the last is current.
        attempts: Write attempts made.
        best_score: The best verifier score any attempt has reached.
        stalled: Failed attempts in a row that did not beat that score.
    """

    files: Session
    designs: list[Design] = field(default_factory=list[Design])
    attempts: int = 0
    best_score: float = -1.0
    stalled: int = 0


class DesignTools:
    """The propose-tier and write-tier tools.

    Args:
        workspace: The server's workspace, for KiCad, the library index
            and the allowed roots.
        parts: Datasheet facts by part number, if a parts folder is set.
        distributors: The distributors asked about stock, price and
            lifecycle; those whose keys the environment holds if ``None``.
    """

    def __init__(
        self,
        workspace: Workspace,
        parts: PartStore | None = None,
        distributors: Distributors | None = None,
    ) -> None:
        """Start with no design sessions."""
        self._workspace = workspace
        settings = workspace.settings
        self._distributors = distributors or Distributors.from_environ(
            os.environ, settings.cache_dir
        )
        self._parts = parts or PartStore(
            settings.parts_dir or settings.cache_dir / PARTS_FOLDER
        )
        self._owned = OwnedParts(settings.cache_dir / OWNED_FILE)
        self._sessions: dict[Path, DesignSession] = {}
        self._edits: dict[Path, Session] = {}
        self._simulations = 0
        self._catalogue_found: Catalogue | None = None
        #: Why the catalogue on this computer could not be used, if it could not.
        self._catalogue_fault: str | None = None
        self._filled: Filled | None = None
        self._remembered: Remembered | None = None
        self._read: list[str] = []
        self._asked: dict[str, list[dict[str, Any]]] = _load_asked(settings.cache_dir)

    # Read tier

    def find_part(
        self,
        kind: str,
        value: str,
        package: str | int | None = None,
        tolerance: str | None = None,
        dielectric: str | None = None,
        v_rating: str | None = None,
        p_rating: str | None = None,
        i_sat: str | None = None,
        topology: str | None = None,
        v_in: str | None = None,
        i_out: str | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        """Find real parts of one value in the parts catalogue.

        Args:
            kind: ``resistor``, ``capacitor``, ``inductor``, ``led`` or
                ``regulator``.
            value: The value as text: ``10k``, ``100nF``, ``15uH``; for
                an LED its forward voltage, ``2V``; for a regulator
                its output voltage, ``3.3V``.
            package: The package, such as ``0603``; a number is read as
                its text, since a model may send ``2010`` unquoted.
            tolerance: The widest tolerance accepted, such as ``1%``.
            dielectric: For a capacitor, the kind wanted, such as ``X7R``.
            v_rating: The least rated voltage accepted.
            p_rating: The least rated power accepted.
            i_sat: The least saturation current accepted.
            topology: For a regulator: ``ldo``, ``buck`` or ``boost``.
            v_in: For a regulator, the input voltage it must take.
            i_out: For a regulator, the least output current accepted.
            limit: The most parts to return, 1 to 20.

        Returns:
            The parts, basic parts first and then by stock, with how many
            matched in all and the day the listings were read. Parts the
            user already has come first, under ``owned``, with how many.

        Raises:
            ToolError: ``E_CATALOGUE_UNAVAILABLE`` if no catalogue is on
                this computer and the user has no such part;
                ``E_PART_QUERY`` if the kind, the value or a figure is not
                understood.
        """
        units = {
            "resistor": "ohm",
            "capacitor": "F",
            "inductor": "H",
            "led": "V",
            "regulator": "V",
        }
        if kind not in units:
            raise ToolError(
                f"E_PART_QUERY: kind is one of {', '.join(units)}; got {kind!r}"
            )
        if topology is not None and topology.lower() not in TOPOLOGIES:
            raise ToolError(
                f"E_PART_QUERY: topology is one of {', '.join(TOPOLOGIES)}; "
                f"got {topology!r}"
            )
        if kind != "regulator" and (topology or v_in or i_out):
            raise ToolError(
                "E_PART_QUERY: topology, v_in and i_out are for a regulator"
            )
        if not 1 <= limit <= 20:
            raise ToolError(f"E_PART_QUERY: limit is 1 to 20; got {limit}")

        def read(text: str, unit: str, what: str) -> float:
            try:
                return parse_quantity(text, unit, bare=unit in ("ohm", "F", "H")).value
            except QuantityError as exc:
                if what == "value":
                    # Models put a part number or a description here.
                    wanted = {"led": "forward voltage", "regulator": "output voltage"}
                    raise ToolError(
                        f"E_PART_QUERY: value is a {kind}'s "
                        f"{wanted.get(kind, 'value')} alone, as "
                        f"{_VALUE_LIKE[kind]!r}; got {text!r}. A part number goes to "
                        "action 'lookup' as part; a package, dielectric or rating "
                        "goes in filters; a colour or a type cannot be searched"
                    ) from exc
                raise ToolError(f"E_PART_QUERY: {what}: {exc}") from exc

        minimums = {
            name: read(text, unit, name)
            for name, text, unit in (
                ("v_rating", v_rating, "V"),
                ("p_rating", p_rating, "W"),
                ("i_sat", i_sat, "A"),
                ("i_out", i_out, "A"),
            )
            if text is not None
        }
        wanted = read(value, units[kind], "value")
        size = None if package is None else str(package)
        widest = read(tolerance, "%", "tolerance") if tolerance else None
        catalogue = self._catalogue()
        owned: list[dict[str, Any]] = []
        owned_notes: list[str] = []
        try:
            held = self._owned.codes()
            if kind in ("resistor", "capacitor", "inductor"):
                owned = self._owned.described(
                    kind,
                    wanted,
                    package=size,
                    tolerance=widest,
                    minimums=minimums,
                    dielectric=dielectric,
                )
        except OwnedError as exc:
            held = {}
            owned_notes.append(f"The user's own parts were not looked at: {exc}")
        if catalogue is None and not owned:
            raise ToolError(
                f"E_CATALOGUE_UNAVAILABLE: {self._no_catalogue()}, "
                "so parts (action 'find') fails the same way for every part. "
                "The design does "
                "not need it: give each part its kind and the value the request "
                "states, and Kairo checks it with its default margins. In the "
                "report, tell the user a catalogue can be built with: python -m "
                "kairo.parts.catalogue fetch FOLDER, then python -m "
                "kairo.parts.catalogue build FOLDER/cache.sqlite3 "
                f"{self._workspace.settings.cache_dir / FILE_NAME}"
            )
        found: list[CataloguePart] = []
        total = 0
        if catalogue is not None:

            def search(among: set[int] | None) -> tuple[list[CataloguePart], int]:
                return catalogue.find(
                    cast("Any", kind),
                    wanted,
                    package=size,
                    tolerance=widest,
                    minimums=minimums,
                    dielectric=dielectric,
                    topology=topology,
                    v_in=read(v_in, "V", "v_in") if v_in else None,
                    among=among,
                    # Enough that parts to buy are still listed when the
                    # first ones found are the user's own.
                    limit=limit * 2,
                )

            try:
                found, total = search(None)
                mine = search(set(held))[0] if held else []
            except CatalogueError as exc:
                raise ToolError(f"E_PART_QUERY: {exc}") from exc
            # What a distributor has in stock says nothing about these.
            owned = [
                {
                    **{k: v for k, v in _listed(p).items() if k not in _TO_BUY},
                    "held": held[p.lcsc],
                }
                for p in mine
            ] + owned
            # By the maker's number: the catalogue lists some parts twice.
            found = [
                p
                for p in found
                if not held
                or all(h["quantity"] == 0 for h in self._owned.holding(p.mpn))
            ][:limit]
        if owned:
            owned_notes.append(
                "The parts under owned are the user's own: use one that meets the "
                "need before a part they would have to buy, and say so. A list "
                "says how many there were when it was read. A figure under "
                "not_stated is not in their list: ask, or check the part."
            )
        return {
            **({"owned": owned[:limit]} if owned else {}),
            "matched": total,
            "listed": len(found),
            "read_on": catalogue.date if catalogue is not None else None,
            "parts": [_listed(part) for part in found],
            "notes": [
                *owned_notes,
                "A distributor's listing, not the datasheet. Stock is as of the "
                "day the listings were read.",
                *(
                    [
                        "A regulator's listed figures are for choosing one and "
                        "are never filled into a design: they do not say which "
                        "are typical and which are limits. Read the chosen "
                        "part's limits from its datasheet (read_datasheet) and "
                        "keep them with save_part."
                    ]
                    if kind == "regulator"
                    else []
                ),
                *(
                    [
                        "Nothing matched: widen the tolerance, drop the package or "
                        "the ratings, or the snapshot may not hold such a part."
                    ]
                    if not found and not owned
                    else []
                ),
            ],
        }

    def import_parts(self, file: str) -> dict[str, Any]:
        """Read the user's own list of parts and keep it.

        Args:
            file: A CSV or tab-separated file under an allowed root. A list
                read before from a file of the same name is replaced.

        Returns:
            How its columns were read, how many rows were understood and
            how far, and the rows to put right, each with the reason.

        Raises:
            ToolError: ``E_PATH_NOT_ALLOWED``; ``E_LIST_UNREADABLE`` if the
                file has no headings that name parts, or is no such file.
        """
        path = self._workspace.allowed(file)
        notes: list[str] = []
        try:
            read = read_list(path)
        except OwnedError as exc:
            raise ToolError(f"E_LIST_UNREADABLE: {exc}") from exc
        catalogue = self._catalogue()
        parts = read.parts
        if catalogue is not None:
            parts = [looked_up(part, catalogue) for part in parts]
        else:
            notes.append(
                f"No row was checked against a catalogue: {self._no_catalogue()}. "
                "Build one with python -m kairo.parts.catalogue, then import the "
                "list again."
            )
        try:
            before = self._owned.put(
                OwnedList(
                    name=path.stem,
                    file=str(path),
                    read_on=datetime.date.today().isoformat(),
                    parts=tuple(parts),
                )
            )
        except OwnedError as exc:
            raise ToolError(f"E_LIST_UNREADABLE: {exc}") from exc
        wrong = [part for part in parts if part.state == "flagged"]
        counts = Counter(part.state for part in parts)
        out: dict[str, Any] = {
            "list": path.stem,
            "columns_read_as": read.columns,
            "columns_not_used": read.ignored[:20],
            "parts": len(parts),
            "in_catalogue": counts["listed"],
            "read_from_the_row": counts["described"],
            "number_only": counts["named"],
            "to_put_right": len(wrong),
        }
        chips = sorted({p.mpn for p in parts if p.state == "named" and not p.kind})
        if chips:
            try:
                index = self._index()
                undrawn = without_symbol(index, chips)
            except ToolError as exc:
                notes.append(f"KiCad's symbols were not looked at: {exc}")
            else:
                out["with_a_kicad_symbol"] = len(chips) - len(undrawn)
                if undrawn:
                    out["no_kicad_symbol"] = undrawn[:OWNED_ROWS]
                    notes.append(
                        f"Parts with no KiCad symbol named like them: {len(undrawn)}. "
                        "A design cannot use one until its maker's symbol "
                        "is added in KiCad's global libraries."
                    )
        if wrong:
            out["rows_to_put_right"] = [
                {"row": part.row, "part": part.name, "why": part.why}
                for part in wrong[:OWNED_ROWS]
            ]
            notes.append(
                "Rows to put right are never offered. Give them to the user as "
                "they are; do not correct one by guessing."
            )
        if counts["named"]:
            notes.append(
                "A number_only part is one the catalogue does not hold, as most "
                "chips are: parts 'owned' finds it, 'lookup' gives its KiCad "
                "symbol, and its figures come from its datasheet."
            )
        if read.passed_over:
            notes.append(f"Rows that name no part, such as totals: {read.passed_over}.")
        if "quantity" not in read.columns:
            notes.append("No quantity column was found, so no amounts are known.")
        if before is not None:
            notes.append(
                f"This replaced the list {path.stem!r} read on {before.read_on} "
                f"({len(before.parts)} parts)."
            )
        out["notes"] = notes
        return out

    def owned_parts(self, search: str | None = None) -> dict[str, Any]:
        """The user's own parts, or those whose row holds some words.

        Args:
            search: Words to look for in a row's number, maker, description,
                package, kind and place; every row if left out.

        Returns:
            The lists kept and the rows found, at most `OWNED_ROWS`.

        Raises:
            ToolError: ``E_LIST_UNREADABLE`` if the kept lists are damaged.
        """
        try:
            lists = self._owned.lists()
            found = self._owned.search(search or "")
        except OwnedError as exc:
            raise ToolError(f"E_LIST_UNREADABLE: {exc}") from exc
        out: dict[str, Any] = {
            "lists": [
                {
                    "list": one.name,
                    "file": one.file,
                    "read_on": one.read_on,
                    "parts": len(one.parts),
                }
                for one in lists
            ],
            "matched": len(found),
            "parts": found[:OWNED_ROWS],
        }
        notes: list[str] = []
        if not lists:
            notes.append(
                "No list of the user's own parts has been read. parts 'import' "
                "reads one: a CSV file with a heading row."
            )
        elif len(found) > OWNED_ROWS:
            notes.append(f"{len(found) - OWNED_ROWS} more: narrow the search.")
        out["notes"] = notes
        return out

    def forget_owned(self, name: str) -> dict[str, Any]:
        """Drop one of the user's lists; the user's own file is not touched.

        Args:
            name: The list's name.

        Returns:
            The name and the lists left.

        Raises:
            ToolError: ``E_LIST_UNKNOWN`` if there is none of that name.
        """
        try:
            gone = self._owned.forget(name)
            left = [one.name for one in self._owned.lists()]
        except OwnedError as exc:
            raise ToolError(f"E_LIST_UNREADABLE: {exc}") from exc
        if not gone:
            raise ToolError(
                f"E_LIST_UNKNOWN: no list is named {name!r}; the lists are "
                f"{', '.join(left) or 'none'}"
            )
        return {"forgotten": name, "lists": left}

    def distributors_set_up(self) -> dict[str, Any]:
        """Which distributors Kairo can ask, and what would set up the rest."""
        return {
            "set_up": [s.name for s in self._distributors.sources],
            "not_set_up": dict(self._distributors.missing),
        }

    def lookup_part(self, part: str) -> dict[str, Any]:
        """Everything Kairo can find about one real part, in one answer.

        The catalogue's listing, the installed KiCad symbol and footprint
        that fit it, each distributor's stock, price and lifecycle, and
        whether its datasheet figures are kept, so a part can be chosen,
        drawn and bought from one call.

        Args:
            part: The maker's part number, Mouser's own (``595-...``), an
                LCSC number as ``C25804``, or a Mouser, DigiKey, LCSC or
                JLCPCB product page's link.

        Returns:
            ``part`` (the maker's number), ``listing``, ``kicad``,
            ``distributors``, ``lifecycle``, ``datasheet``, ``facts_kept``,
            ``in_stock_at`` (the sources holding stock) and ``notes``.

        Raises:
            ToolError: ``E_PART_QUERY`` if the part is blank, a link names
                no part Kairo can read, or an LCSC number has no catalogue
                to read it.
        """
        asked = part.strip()
        if not asked:
            raise ToolError("E_PART_QUERY: part is a part number, such as TLV76733DRVR")
        notes: list[str] = []
        linked: LinkedPart | None = None
        if is_link(asked):
            try:
                linked = read_link(asked)
            except LinkError as exc:
                raise ToolError(f"E_PART_QUERY: {exc}") from exc
            notes.append(f"Read from the {linked.site} link: {linked.number}.")
            asked = linked.number
        catalogue = self._catalogue()
        listed = catalogue.lookup(asked) if catalogue is not None else None
        if catalogue is None:
            notes.append(
                f"There is no JLCPCB listing: {self._no_catalogue()}. Build one "
                "with python -m kairo.parts.catalogue."
            )
        if listed is None and re.fullmatch(r"[Cc]\d+", asked):
            raise ToolError(
                f"E_PART_QUERY: {asked} is an LCSC number the "
                + (
                    "catalogue does not hold"
                    if catalogue
                    else "absent catalogue cannot read"
                )
                + "; give the maker's part number instead"
            )
        mpn = listed.mpn if listed is not None else asked
        answers = self._distributors.ask(mpn)
        if listed is None:
            # Mouser's own number (595-...) is answered with the maker's
            # number in its listing; the rest of the lookup needs that one.
            makers = {
                o.mpn
                for a in answers
                for o in a.offers
                if o.source == "mouser"
                and same_number(o.number, mpn)
                and not same_number(o.mpn, mpn)
            }
            if len(makers) == 1:
                maker = makers.pop()
                notes.append(f"{mpn} is Mouser's number for the maker's {maker}.")
                mpn = maker
                listed = catalogue.lookup(mpn) if catalogue is not None else None
                answers = self._distributors.ask(mpn)
            elif linked is not None and linked.kind == "mouser" and not makers:
                notes.append(
                    f"{mpn} is Mouser's own number. Kairo reads the maker's "
                    "number from it only when Mouser is set up "
                    "(MOUSER_API_KEY); otherwise give the maker's number, "
                    "shown on the Mouser page as 'Mfr. Part #'."
                )
        out: dict[str, Any] = {"part": mpn}
        out["listing"] = None
        if listed is not None and catalogue is not None:
            listing = {"source": "jlcpcb", "read_on": catalogue.date, **_listed(listed)}
            # The full match below replaces the listing's short one.
            listing.pop("kicad", None)
            out["listing"] = listing
        try:
            out["kicad"] = match(
                self._index(),
                mpn,
                package=listed.package if listed is not None else "",
                kind=listed.kind if listed is not None else "",
            )
        except ToolError as exc:
            out["kicad"] = {"unavailable": str(exc)}
        out["distributors"] = [a.as_dict() for a in answers]
        out["lifecycle"] = lifecycle_of(answers)
        links = [listed.datasheet] if listed is not None and listed.datasheet else []
        links += [o.datasheet for a in answers for o in a.offers if o.datasheet]
        out["datasheet"] = links[0] if links else None
        out["facts_kept"] = self._parts.get(mpn) is not None
        try:
            held = self._owned.holding(mpn)
        except OwnedError as exc:
            held = []
            notes.append(f"The user's own parts were not looked at: {exc}")
        if held:
            out["owned"] = held
        stocked = {o.source for a in answers for o in a.offers if (o.stock or 0) > 0}
        if listed is not None and listed.stock > 0:
            stocked.add("jlcpcb")
        out["in_stock_at"] = sorted(stocked)
        asked_sources = (catalogue is not None) + len(self._distributors.sources)
        if asked_sources >= 2 and len(stocked) < 2:
            notes.append(
                f"{mpn} is in stock at {len(stocked)} of the {asked_sources} "
                "sources asked: a single source can run out mid-build, so "
                "name a second source or an alternate part."
            )
        if out["lifecycle"]["status"] in ("nrnd", "last_time_buy", "obsolete"):
            notes.append(
                f"{mpn} is {out['lifecycle']['status']}: choose an active part "
                "for a new design unless the user accepts it."
            )
        notes.append(
            "Stock, price and lifecycle are distributors' listings as of the "
            "day read, never a datasheet figure; a requirement never rests "
            "on them."
        )
        if not out["facts_kept"] and out["datasheet"]:
            notes.append(
                "No datasheet figures are kept for this part: fetch_datasheet "
                "and read_datasheet, then save, before a check relies on it."
            )
        out["notes"] = [*out["kicad"].get("notes", []), *notes]
        out["kicad"].pop("notes", None)
        return out

    def fetch_datasheet(
        self, part: str | None = None, url: str | None = None
    ) -> dict[str, Any]:
        """Fetch a part's datasheet from its maker, once, into Kairo's folder.

        Args:
            part: A KiCad symbol as ``Library:Name``, whose Datasheet field
                gives the link, or a part number, whose link is the parts
                catalogue's or else the installed symbol's of that name.
            url: The link itself, which wins over ``part``.

        Returns:
            The kept file's name, which `read_datasheet` takes, with where
            it came from, its hash and the day it was fetched.

        Raises:
            ToolError: ``E_DATASHEET_NO_LINK`` if no link is found; the
                codes of `kairo.parts.fetch.fetch_datasheet`.
        """
        from kairo.parts.fetch import DATASHEETS, FetchError, fetch_datasheet

        link = url
        found_by = "given"
        if link is None and part:
            if ":" in part:
                symbol = self._index().symbol(part)
                link = symbol.datasheet if symbol is not None else None
                found_by = f"the Datasheet field of {part}"
            else:
                catalogue = self._catalogue()
                listed = catalogue.lookup(part) if catalogue is not None else None
                link = listed.datasheet if listed is not None else None
                found_by = f"the parts catalogue's listing of {part}"
                if not link:
                    link, found_by = self._symbol_datasheet(part)
        if not link or not link.lower().startswith(("http://", "https://")):
            raise ToolError(
                f"E_DATASHEET_NO_LINK: no link to a datasheet for {part or 'that'}"
                + (f" ({found_by} holds {link!r})" if link else "")
                + ". Give the maker's link as url"
            )
        folder = self._workspace.settings.cache_dir / DATASHEETS
        try:
            kept = fetch_datasheet(folder, link)
        except FetchError as exc:
            raise ToolError(str(exc)) from exc
        out = kept.as_dict()
        out["link_from"] = found_by
        out["next"] = (
            f"read_datasheet with file {kept.file!r} and part (the full number and "
            "the footprint): it gives the part's own figures, limits and pages, "
            "ready to be its params"
        )
        return out

    def _symbol_datasheet(self, number: str) -> tuple[str | None, str]:
        """The link on the installed symbol named for a part number."""
        index = self._index()
        for end in range(len(number), max(len(number) - 6, 4), -1):
            if end < len(number) and (number[end - 1] + number[end]).isdigit():
                break  # A digit fewer is another chip, not another package.
            named = number[:end]
            for found in index.find_symbols(named, limit=3):
                if found.lib_id.partition(":")[2].upper() != named.upper():
                    continue
                symbol = index.symbol(found.lib_id)
                if symbol is not None and symbol.datasheet not in ("", "~"):
                    return symbol.datasheet, f"the Datasheet field of {found.lib_id}"
        return None, ""

    def read_datasheet(
        self,
        file: str,
        search: str | None = None,
        pages: list[int] | int | str | None = None,
        part: str | None = None,
    ) -> dict[str, Any]:
        """Read the limit tables of a datasheet PDF.

        Args:
            file: The PDF, under an allowed root or in the ``datasheets``
                folder of Kairo's cache.
            search: Only rows whose text holds every one of these words.
            pages: Only these pages, from 1; every page if ``None``. One
                page may be a number, and text such as ``5``, ``5-7``
                or ``5, 9`` is read too.
            part: The full part number, then its footprint if the maker
                sells several packages (``TPS54331DR SOIC-8``). With no
                search and no pages, the answer is that part's own
                figures, ready to be its params, instead of every row.

        Returns:
            The rows, each with the figures under MIN, TYP and MAX kept
            apart, its unit and its page.

        Raises:
            ToolError: ``E_PATH_NOT_ALLOWED``; ``E_DATASHEET_READER_MISSING``
                or ``E_DATASHEET_UNREADABLE`` from the reader.
        """
        from kairo.parts.datasheet import DatasheetError, matching, read_rows
        from kairo.parts.fetch import DATASHEETS

        path = Path(file)
        kept = self._workspace.settings.cache_dir / DATASHEETS
        if not path.is_absolute() and (kept / path).is_file():
            path = kept / path
        elif not path.resolve().is_relative_to(kept.resolve()):
            path = self._workspace.allowed(file)
        if part and not search and pages is None:
            return _part_figures(path, part)
        try:
            rows = read_rows(path, _pages(pages))
        except DatasheetError as exc:
            raise ToolError(str(exc)) from exc
        found = matching(rows, search) if search else rows
        out: dict[str, Any] = {
            "file": path.name,
            "rows_found": len(found),
            "rows": [row.as_dict() for row in found[:DATASHEET_ROWS]],
            "notes": [
                "Read from the page by position. A figure under typical is not "
                "a limit: only minimum and maximum are. Give a limit to a part "
                "as a param, list it under limits as min or max, and cite the "
                "document and page as its source.",
                "A parameter's name is the words on its line as they lie, so a "
                "subscript is lost and a name on two lines is in two pieces: "
                "check a row against the page before relying on it.",
            ],
        }
        if len(found) > DATASHEET_ROWS:
            out["rows_omitted"] = len(found) - DATASHEET_ROWS
            out["notes"].append("Narrow with search words or pages to see the rest.")
        if not rows:
            out["notes"].append(
                "No table with MIN and MAX headings was found on the pages read."
            )
        elif not found:
            # Models searched for equations and prose, ten times in a row.
            out["notes"].append(
                f"None of the {len(rows)} table rows holds every word of "
                f"{search!r}. Only rows of the limit tables are read (a "
                "figure under MIN, TYP or MAX), never equations or text: "
                "search one word of a row's name, such as current or "
                "voltage, and work values out with calc."
            )
        return out

    def save_part(
        self,
        mpn: str,
        manufacturer: str,
        document: str,
        revision: str,
        facts: dict[str, Any],
        pin_roles: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Remember a part's datasheet figures under its part number.

        Args:
            mpn: The maker's part number.
            manufacturer: Who makes it.
            document: The datasheet's title or number, and its publisher.
            revision: Its revision or date.
            facts: Each figure by its parameter name, as ``{"value":
                "0.611V", "page": "5", "limit": "max"}``; ``limit`` is
                ``min`` or ``max`` for a datasheet limit and left out for
                a typical or nominal figure, and ``condition`` may give
                the conditions.
            pin_roles: Optional datasheet pin roles keyed by pin name or
                number (``enable_high``, ``enable_low``, ``bootstrap``,
                ``polarized_pos``, ``polarized_neg``).

        Returns:
            The part number, the figures now saved for it and the file.

        Raises:
            ToolError: ``E_PART_INVALID`` if a figure or pin role is invalid,
                names no parameter of a design or has the wrong unit;
                ``E_PART_CONTRADICTED`` if the kept datasheet gives another;
                ``E_PART_REVIEWED`` if it would change a figure a person has
                marked reviewed.
        """
        try:
            known = self._parts.get(mpn)
        except PartsError as exc:
            raise ToolError(f"E_PART_INVALID: {exc}") from exc
        saved = dict(known.facts) if known is not None else {}
        saved_roles: dict[str, PinRole] = (
            dict(known.pin_roles) if known is not None else {}
        )
        if not facts and not pin_roles:
            raise ToolError(
                "E_PART_INVALID: facts is empty and no pin_roles were given"
            )
        if pin_roles is not None:
            for pin_key, role in pin_roles.items():
                if not str(pin_key).strip():
                    raise ToolError("E_PART_INVALID: pin_roles key cannot be empty")
                if role not in PIN_ROLES:
                    raise ToolError(
                        f"E_PART_INVALID: pin_roles[{pin_key!r}]={role!r} is not "
                        f"one of {', '.join(PIN_ROLES)}"
                    )
                saved_roles[str(pin_key)] = cast("PinRole", role)
        stated: dict[str, Fact] = {}
        for name, given in facts.items():
            unit = PARAMETERS.get(name, "")
            if name not in PARAMETERS or name == "mpn":
                raise ToolError(
                    f"E_PART_INVALID: {name!r} is not a parameter of a design; "
                    f"they are {', '.join(sorted(set(PARAMETERS) - {'mpn'}))}"
                )
            entry = cast("dict[str, Any]", given) if isinstance(given, dict) else {}
            if not {"value", "page"} <= set(entry):
                raise ToolError(
                    f"E_PART_INVALID: give {name} as "
                    '{"value": "0.611V", "page": "5"}, with "limit": "min" or '
                    '"max" if it is a datasheet limit'
                )
            try:
                if unit is not None:
                    parse_quantity(str(entry["value"]), unit)
                fact = Fact(
                    value=str(entry["value"]),
                    source=Source(
                        document=document, revision=revision, page=str(entry["page"])
                    ),
                    obtained="extracted",
                    limit=entry.get("limit"),
                    condition=str(entry.get("condition", "")),
                )
            except (QuantityError, ValidationError) as exc:
                raise ToolError(f"E_PART_INVALID: {name}: {exc}") from exc
            before = saved.get(name)
            if (
                before is not None
                and before.review == "reviewed"
                and (before.value, before.limit) != (fact.value, fact.limit)
            ):
                raise ToolError(
                    f"E_PART_REVIEWED: {mpn}'s {name} is {before.value}, checked "
                    f"by a person against {before.source.cite()}; it was not "
                    "changed. State another figure in the design itself."
                )
            if before is None or before.review != "reviewed":
                saved[name] = fact
                stated[name] = fact
        read = prove_facts(mpn, stated, self._workspace.settings.cache_dir)
        against = [
            f"{name} {stated[name].value}: {proof.detail} (p.{proof.page})"
            for name, proof in read.items()
            if proof.verdict == "wrong"
        ]
        if against:
            raise ToolError(
                "E_PART_CONTRADICTED: nothing was saved; the kept datasheet says "
                "otherwise. " + "; ".join(against)
            )
        try:
            part = Part(
                mpn=mpn,
                manufacturer=manufacturer,
                facts=saved,
                dc_bias=known.dc_bias if known is not None else None,
                pin_roles=saved_roles,
            )
        except ValidationError as exc:
            raise ToolError(f"E_PART_INVALID: {exc}") from exc
        path = self._parts.put(part)
        out: dict[str, Any] = {
            "mpn": mpn,
            "saved": {
                name: {
                    "value": fact.value,
                    "limit": fact.limit,
                    "source": fact.source.cite(),
                    "review": fact.review,
                    **(
                        {
                            "datasheet": "proven"
                            if read[name].verdict == "proven"
                            else f"unproven: {read[name].detail}"
                        }
                        if name in read
                        else {}
                    ),
                }
                for name, fact in part.facts.items()
            },
            "file": str(path),
            "notes": [
                "A part that gives this number as params.mpn, in a design or "
                "in a drawn schematic's fields, now takes these figures where "
                "it states none.",
                "Each figure is unreviewed until a person checks it against "
                "the page and sets its review to reviewed in the file; results "
                "that rest on one cite it as unreviewed.",
            ],
        }
        if part.pin_roles:
            out["pin_roles"] = dict(part.pin_roles)
        return out

    def _catalogue(self) -> Catalogue | None:
        """The parts catalogue, if one is set or is in the cache folder.

        It is looked for until one opens, so one built while the server runs
        is used at once. One that cannot be read stops nothing, since no
        design needs it, but is said each time (`_no_catalogue`, `_noted`):
        said once, it then passed for a computer with no catalogue at all.
        """
        if self._catalogue_found is None:
            settings = self._workspace.settings
            path = settings.parts_catalogue or settings.cache_dir / FILE_NAME
            self._catalogue_fault = None
            if path.is_file():
                try:
                    self._catalogue_found = Catalogue(path)
                except CatalogueError as exc:
                    self._catalogue_fault = str(exc)
        return self._catalogue_found

    def _no_catalogue(self) -> str:
        """Why there is no catalogue to ask, to open a sentence with."""
        fault = self._catalogue_fault
        if fault is None:
            return "no parts catalogue is on this computer"
        return f"the parts catalogue on this computer cannot be used ({fault})"

    def _noted(self, out: dict[str, Any]) -> dict[str, Any]:
        """Add what the catalogue did for the design just read, if anything."""
        if self._remembered:
            out["parts_store"] = self._remembered.as_dict()
        if self._filled:
            out["catalogue"] = self._filled.as_dict()
        elif self._catalogue_fault is not None:
            out["catalogue"] = {
                "note": f"No figure was filled in: {self._no_catalogue()}."
            }
        return out

    def design_schema(self, part: str = "design") -> dict[str, Any]:
        """Give the exact shape of a design, patch, board, or simulation request.

        Args:
            part: ``design`` for what writing a design needs, ``patch``
                for the operations ``design (action 'edit')`` takes,
                ``board`` for the board layout shape, ``simulate`` for
                the simulation request shape.

        Returns:
            The JSON schemas asked for, and with a design's the parameter
            names with units and the rules a schema cannot state.

        Raises:
            ToolError: ``E_SCHEMA_PART`` if ``part`` is not one of the four.
        """
        if part not in ("design", "patch", "board", "simulate"):
            raise ToolError(
                f"E_SCHEMA_PART: part is design, patch, board or simulate; "
                f"got {part!r}. A new design needs only design, the default."
            )
        schema = design_schema(cast("Any", part))
        if part == "board":
            # The order of work for a board is given here, where a board is
            # asked for, so the instructions every session carries stay short.
            schema["steps"] = protocol.BOARD
        return schema

    def accuracy_report(self, design: dict[str, Any] | str) -> dict[str, Any]:
        """Report what is and is not established about a design.

        Args:
            design: The design, or the JSON text of it.

        Returns:
            The status, what to resolve, counts, results and tolerances.
        """
        from kairo.spice.registry import ModelRegistry, RegistryError
        from kairo.spice.report import simulation_accuracy

        grounded = self._grounded(self._design(design))
        _, results = evaluate_requirements(grounded, self._parts)
        specs = prove(grounded, self._workspace.settings.cache_dir)
        simulators, missing = self._simulators()
        settings = self._workspace.settings
        try:
            registry = (
                ModelRegistry(settings.models_dir)
                if settings.models_dir is not None
                else None
            )
        except RegistryError:
            registry = None
        report = dataclasses.replace(
            accuracy_report(
                grounded.design, results, unproven=[*specs.wrong, *specs.unproven]
            ),
            simulation=simulation_accuracy(
                grounded, simulators, missing, store=self._parts, registry=registry
            ),
        )
        return self._noted(report.as_dict())

    def _models(self) -> ModelRegistry | None:
        """The models folder the server was given, if any."""
        from kairo.spice.registry import ModelRegistry

        folder = self._workspace.settings.models_dir
        return ModelRegistry(folder) if folder is not None else None

    def _simulators(self) -> tuple[list[Simulator], list[str]]:
        """The simulators installed, and a line for each that is not."""
        from kairo.spice.circuit import Engine
        from kairo.spice.engines import find_simulator

        settings = self._workspace.settings
        simulators: list[Simulator] = []
        missing: list[str] = []
        engines: tuple[tuple[Engine, Path | None], ...] = (
            ("ngspice", settings.ngspice),
            ("xyce", settings.xyce),
        )
        for engine, explicit in engines:
            found, searched = find_simulator(engine, explicit)
            if found is None:
                missing.append(f"{engine} (searched {'; '.join(searched)})")
            else:
                simulators.append(found)
        return simulators, missing

    # Propose tier

    def calc(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        """Run one calculation from the catalogue.

        Args:
            name: The calculation's name, or ``list`` for every
                calculation with the inputs it takes.
            inputs: Each input by name: text with its unit and, if it
                has one, its tolerance (``10k 1%`` or ``3.3V +/-2%``),
                or an object with ``value``, and optionally
                ``tolerance`` and ``source``.

        Returns:
            The result with its accuracy block and worst case.
        """
        if name == "list":
            # Every calculation with the inputs it takes, so a name and its
            # inputs are read once rather than learned from refusals.
            return {
                "calculations": {
                    known: ", ".join(
                        f"{k} ({u or 'a number'})"
                        for k, u in CATALOGUE[known].inputs.items()
                    )
                    for known in sorted(CATALOGUE)
                },
                "note": "Give each input as text with its unit and tolerance, "
                "such as '10k 1%'.",
            }
        if name not in CATALOGUE:
            raise ToolError(
                f"E_CALC_UNKNOWN: no calculation is called {name!r}. Available: "
                f"{', '.join(sorted(CATALOGUE))}. calc with name 'list' gives "
                "each one's inputs."
            )
        calculation = CATALOGUE[name]
        given: dict[str, Given] = {}
        # An input's name in another letter case is the same name: C for c.
        folded = {k.lower(): k for k in calculation.inputs}
        for written, raw in inputs.items():
            key = folded.get(written.lower(), written)
            if key not in calculation.inputs:
                takes = ", ".join(
                    f"{k} ({u or 'a number'})" for k, u in calculation.inputs.items()
                )
                raise ToolError(
                    f"E_CALC_INPUT: {name} takes {takes}; it has no input {key!r}."
                )
            unit = calculation.inputs[key]
            item: Mapping[str, Any] = (
                cast("Mapping[str, Any]", raw)
                if isinstance(raw, Mapping)
                else _value_and_tolerance(str(raw))
            )
            try:
                value = parse_quantity(
                    str(item.get("value", "")), unit, bare=unit in _BARE_UNITS
                )
                tolerance = (
                    parse_quantity(str(item["tolerance"]), "%").value
                    if item.get("tolerance") is not None
                    else None
                )
            except QuantityError as exc:
                raise ToolError(
                    f"E_CALC_INPUT: {key}: {exc}. Give an input as text with its "
                    "unit and tolerance, such as '10k 1%', or as "
                    "{value, tolerance, source}"
                ) from exc
            given[key] = Given(
                key,
                value,
                tolerance=tolerance,
                source=str(item.get("source", "user-stated"))
                if tolerance is not None
                else "missing",
            )
        try:
            return calculate(name, given).as_dict()
        except ValueError as exc:
            raise ToolError(f"E_CALC_INPUT: {exc}") from exc

    def compare_options(
        self, requirements: dict[str, Any], candidates: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Lay out the figures that decide between topologies for one supply.

        Args:
            requirements: ``v_in`` (a voltage or ``{min, max}``), ``v_out``,
                ``i_out``, and optionally ``t_ambient``,
                ``v_out_tolerance``, ``max_ripple``, ``max_noise`` and
                ``min_efficiency``, each as text with its unit.
            candidates: Each ``{topology, label, params}``; see
                `kairo.calc.options`.

        Returns:
            Each candidate's figures, the requirements it fails, meets or
            leaves open, and what to supply. No candidate is chosen.
        """
        try:
            return compare_options(
                read_requirements(requirements),
                [read_candidate(raw) for raw in candidates],
            )
        except ValueError as exc:
            raise ToolError(f"E_OPTIONS_INPUT: {exc}") from exc

    def analyze_power_tree(self, design: dict[str, Any] | str) -> dict[str, Any]:
        """Work out each rail's current and check every requirement.

        Args:
            design: The design, or the JSON text of it.

        Returns:
            The rails, the regulators and one result per requirement.
        """
        return self._noted(self._power(self._grounded(self._design(design))))

    def check_schematic(
        self, project: str, facts: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Check a schematic a person drew against the facts the caller states.

        The parts and connections are KiCad's netlist of the drawing. A
        net has no role, and a part no datasheet values, until ``facts``
        states them; see `kairo.kicad.drawn`.

        Args:
            project: The project, as the read tools take it.
            facts: Net roles and voltages, parts' parameters, loads and
                requirements.

        Returns:
            What was read, the nets with supply pins whose role is not
            stated, the rails, the regulators and one result per
            requirement.

        Raises:
            ToolError: ``E_FACTS_INVALID`` or ``E_DRAWN_UNSUPPORTED`` from
                the import; ``E_KICAD_UNAVAILABLE`` or a netlist error if
                KiCad cannot give the netlist.
        """
        root = self._workspace.schematic(project)
        facts, kept = self._stated(root, facts)
        try:
            drawn = read_drawn(
                self._workspace.netlist(root),
                design_name(root.stem),
                facts,
                self._catalogue(),
                self._parts,
            )
        except DrawnError as exc:
            raise ToolError(str(exc)) from exc
        design = drawn.grounded.design
        unstated = sorted(drawn.unstated.items())
        no_connect = set(design.no_connect)
        pins_on_net: dict[str, list[tuple[str, str]]] = {}
        for pin in drawn.grounded.pins:
            pins_on_net.setdefault(pin.net, []).append((pin.ref, pin.pin.name))
        single_pin_nets = [
            {
                "net": net,
                "pin": f"{pins[0][0]}.{pins[0][1]}",
            }
            for net, pins in sorted(pins_on_net.items())
            if len(pins) == 1
            and not net.startswith("unconnected-")
            and f"{pins[0][0]}.{pins[0][1]}" not in no_connect
            and not is_testpoint(
                design.components[pins[0][0]].lib_id,
                design.components[pins[0][0]].params,
            )
        ]
        self._filled, self._remembered = drawn.filled, drawn.remembered
        return self._noted(
            {
                **kept,
                "read": {
                    "parts": len(design.components),
                    "nets": len(design.nets),
                    "pins_left_open_on_purpose": len(design.no_connect),
                    "part_numbers_from_the_drawing": len(drawn.numbered),
                    "values_read_as": dict(
                        list(drawn.values_read.items())[:UNSTATED_LISTED]
                    ),
                },
                "unstated_supply_nets": {
                    "total": len(unstated),
                    "listed": [
                        {"net": net, "supply_pins": list(pins[:6]), "pins": len(pins)}
                        for net, pins in unstated[:UNSTATED_LISTED]
                    ],
                    "to_resolve": (
                        "State each one's role in facts.nets, with its voltage if "
                        "it is a power net; until then it is not a rail"
                        if unstated
                        else None
                    ),
                },
                "single_pin_nets": {
                    "total": len(single_pin_nets),
                    "listed": single_pin_nets[:UNSTATED_LISTED],
                },
                **self._power(drawn.grounded),
            }
        )

    def _power(self, grounded: Grounded) -> dict[str, Any]:
        tree, results = evaluate_requirements(grounded, self._parts)
        return {
            "rails": {
                name: {
                    "voltage": f"{rail.voltage:g} V",
                    "current": f"{'>= ' if rail.is_bound else ''}"
                    f"{rail.current * 1000:.4g} mA",
                    "made_by": rail.source,
                    "draws": [
                        {"what": d.what, "current": f"{d.current * 1000:.4g} mA"}
                        for d in rail.draws
                    ],
                    "unknown": [
                        {"part": u.ref, "why": u.why, "to_resolve": u.resolve}
                        for u in rail.unknown
                    ],
                }
                for name, rail in tree.rails.items()
            },
            "regulators": [
                {
                    "ref": r.ref,
                    "kind": r.kind,
                    "from": r.input_net,
                    "makes": r.output_net,
                }
                for r in tree.regulators
            ],
            "requirements": [_brief(result) for result in results],
            "not_checked": not_checked(grounded.design, tree),
            "review": _review(grounded),
        }

    def plan_design(
        self, design: dict[str, Any] | str, draft: bool = False
    ) -> dict[str, Any]:
        """Check a design fully without writing anything.

        The wiring is reported first, as one block: every pin of a placed
        part on no net and every net with one pin.

        Args:
            design: The design, as data, JSON text or the text form.
            draft: Check only the wiring of a design that has nets, parts
                and connections and nothing else yet: a power net needs no
                voltage, and nothing is sized, drawn or checked beyond the
                pins.

        Returns:
            The wiring first; then whether it could be applied, the
            findings, what the sheet would hold, and each requirement's
            result. A draft returns the wiring and any pin that did not
            resolve.
        """
        from kairo.build import draw

        parsed = self._design(design, draft=draft)
        findings: list[Finding] = []
        reached = ["L1"]
        try:
            grounded = ground(parsed, self._index())
        except GroundingError as exc:
            report = make_report(list(exc.findings), reached).as_dict()
            if draft:
                return {"draft": True, "connectivity": None, "verifier": report}
            return _plan(report, [], None)
        wiring = connectivity(grounded)
        if draft:
            return {
                "draft": True,
                "connectivity": wiring,
                "next": "give the values, voltages and requirements, then "
                "analyze (action 'plan') without draft"
                if wiring["settled"]
                else "settle the wiring, then analyze (action 'plan') with draft again",
            }
        reached.append("L2")
        findings += check_structure(grounded)
        preview: dict[str, Any] | None = None
        try:
            if parsed.sheets:
                # As the build draws it. The build has no second way to draw
                # several sheets, so what is wrong here stops it too.
                sheets = draw(grounded, self._index(), self._models(), "wired")
                findings += sheets.findings
            else:
                # Drawn with labels only, to know the design can be drawn at
                # all: where the texts of this sheet stand says nothing of the
                # wired sheet the build draws.
                written = write_schematic(
                    grounded, self._index(), models=self._models()
                )
                findings += [f for f in written.findings if f.code != "W_TEXT_NO_SPOT"]
        except WriterError as exc:
            findings.append(Finding("L2", "E_CANNOT_DRAW", "error", str(exc)))
        else:
            preview = {
                **({"sheets": list(parsed.sheets)} if parsed.sheets else {}),
                "parts": len(parsed.components),
                "nets": len(parsed.connections),
                "connected_pins": len(grounded.pins),
                "note": "nothing was written; KiCad's netlist and rule check "
                "run when the design is applied",
            }
        tree, results = evaluate_requirements(grounded, self._parts)
        planned = _plan(make_report(findings, reached).as_dict(), results, preview)
        specs = prove(grounded, self._workspace.settings.cache_dir)
        specs.filled = self._read
        if specs.wrong:
            planned["can_apply"] = False
        unasked = not_checked(grounded.design, tree)
        if unasked:
            planned["not_checked"] = unasked
        # The review is what a plan is for: a fault found only on writing
        # comes too late to change the design, and one not accepted stops
        # the write.
        if planned.get("can_apply") and _unaccepted_faults(grounded):
            planned["can_apply"] = False
        dropped = self._dropped(parsed)
        if dropped:
            planned["dropped"] = dropped
        return self._noted(
            {
                "connectivity": wiring,
                **planned,
                **_noticed(grounded),
                **_proven(specs),
                **self._changed_part(grounded),
            }
        )

    def simulate(
        self,
        design: dict[str, Any] | str,
        request: dict[str, Any],
        nets: list[str] | None = None,
    ) -> dict[str, Any]:
        """Simulate a design and compare its response with design practice.

        Args:
            design: The design, or the JSON text of it.
            request: The analysis, sources and limits; see
                `kairo.spice.request.SimRequest`.
            nets: Only report metrics on these nets; all if ``None``.

        Returns:
            The status and what stands behind it first, then the limits,
            the practice remarks, the metrics, and where the graphs, the
            curves and the netlist were saved.

        Raises:
            ToolError: ``E_SIM_REQUEST_INVALID`` for a request that does
                not parse or does not fit the design, and
                ``E_SIMULATOR_UNAVAILABLE`` when ngspice is not found.
        """
        return self._simulate(self._grounded(self._design(design)), request, nets)

    def _simulate(
        self, grounded: Grounded, request: dict[str, Any], nets: list[str] | None
    ) -> dict[str, Any]:
        from kairo.spice.circuit import CircuitError, netlist
        from kairo.spice.engines import ACCURATE, commands
        from kairo.spice.loop import measure_loop
        from kairo.spice.montecarlo import monte_carlo
        from kairo.spice.practice import review
        from kairo.spice.registry import ModelRegistry, RegistryError
        from kairo.spice.report import charts, table
        from kairo.spice.request import SimRequest
        from kairo.spice.simulate import simulate, sweep_source
        from kairo.spice.sweep import worst_case

        parsed = grounded.design
        try:
            asked = SimRequest.model_validate(request)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'request'}: "
                f"{error['msg']}"
                for error in exc.errors()[:10]
            )
            raise ToolError(f"E_SIM_REQUEST_INVALID: {problems}") from exc
        settings = self._workspace.settings
        simulators, missing = self._simulators()
        if not simulators or simulators[0].engine != "ngspice":
            raise ToolError(
                f"E_SIMULATOR_UNAVAILABLE: engine not installed: {missing[0]}. "
                "Install ngspice, or start the server with --ngspice PATH."
            )
        registry = (
            ModelRegistry(settings.models_dir)
            if settings.models_dir is not None
            else None
        )
        if asked.loop is not None:
            try:
                measured = measure_loop(
                    grounded, asked, simulators, store=self._parts, registry=registry
                )
            except CircuitError as exc:
                raise ToolError(f"E_SIM_REQUEST_INVALID: {exc}") from exc
            except RegistryError as exc:
                raise ToolError(str(exc)) from exc
            answer = measured.as_dict()
            if missing:
                answer["unverified_because"].append(
                    f"engine not installed: {missing[0]}"
                )
                if answer["status"] == "checked":
                    answer["status"] = "unverified"
            return answer
        try:
            run = worst_case if asked.sweep else simulate
            result = run(
                grounded, asked, simulators, store=self._parts, registry=registry
            )
        except CircuitError as exc:
            raise ToolError(f"E_SIM_REQUEST_INVALID: {exc}") from exc
        except RegistryError as exc:
            raise ToolError(str(exc)) from exc

        out = result.as_dict()
        if missing:
            out["notes"].append(
                f"engine not installed: {missing[0]}, so one simulator's "
                "numbers stand unchecked by another"
            )
            out["status"] = (
                "unverified" if out["status"] == "checked" else out["status"]
            )
        out["practice"] = [a.as_dict() for a in review(grounded, asked, result)]
        if asked.monte_carlo is not None and result.status != "failed":
            try:
                out["monte_carlo"] = monte_carlo(
                    grounded, asked, simulators, store=self._parts, registry=registry
                ).as_dict()
            except CircuitError as exc:
                raise ToolError(f"E_SIM_REQUEST_INVALID: {exc}") from exc
        wanted = [m for m in out["metrics"] if nets is None or m["where"] in nets]
        if len(wanted) > MAX_METRICS:
            out["metrics_omitted"] = len(wanted) - MAX_METRICS
            wanted = wanted[:MAX_METRICS]
        out["metrics"] = wanted

        number = self._simulations = self._simulations + 1
        folder = (
            settings.cache_dir
            / "simulations"
            / f"{parsed.design}-{asked.analysis.kind}-{number:03d}"
        )
        folder.mkdir(parents=True, exist_ok=True)
        files = dict(charts(result, parsed.design))
        curves = table(result)
        if curves:
            files["curves.csv"] = curves
        files["netlist.cir"] = netlist(
            result.circuit,
            "ngspice",
            commands(
                "ngspice",
                asked.analysis,
                ACCURATE,
                sweep_source(result.circuit, asked),
                asked.stimuli,
                pspice=result.circuit.pspice,
            ),
        )
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")
        out["files"] = {"folder": str(folder), "saved": sorted(files)}
        return out

    def simulate_schematic(
        self,
        project: str,
        parts: list[str],
        request: dict[str, Any],
        facts: dict[str, Any] | None = None,
        nets: list[str] | None = None,
    ) -> dict[str, Any]:
        """Simulate some parts of a schematic a person drew.

        Args:
            project: The project, as the read tools take it.
            parts: The references to simulate together; the rest of the
                board is left out, and what it draws from these parts'
                nets is whatever ``facts.loads`` states.
            request: The analysis, sources and limits, as `simulate` takes.
            facts: Net roles and voltages, parts' parameters and loads,
                as `check_schematic` takes.
            nets: Only report metrics on these nets; all if ``None``.

        Returns:
            What `simulate` returns, with the parts simulated and the
            facts that did not apply to them.

        Raises:
            ToolError: ``E_FACTS_INVALID`` or ``E_DRAWN_UNSUPPORTED`` from
                the import, and what `simulate` raises.
        """
        root = self._workspace.schematic(project)
        facts, saved = self._stated(root, facts)
        try:
            smaller, kept, left_out = restrict(
                self._workspace.netlist(root), parts, facts
            )
            drawn = read_drawn(
                smaller,
                design_name(root.stem),
                kept,
                self._catalogue(),
                self._parts,
            )
        except DrawnError as exc:
            raise ToolError(str(exc)) from exc
        out = self._simulate(drawn.grounded, request, nets)
        self._filled, self._remembered = drawn.filled, drawn.remembered
        out = self._noted(out)
        out.update(saved)
        out["simulated"] = {
            "parts": sorted(drawn.grounded.design.components),
            "nets": sorted(drawn.grounded.design.nets),
            "facts_left_out": left_out,
            "note": "Only these parts are in the circuit. Whatever else the "
            "board draws from their nets is there only if facts.loads states it.",
        }
        return out

    def verify_design(self, folder: str) -> dict[str, Any]:
        """Check a project this server built, against its design.

        Args:
            folder: The project folder.

        Returns:
            The verifier's report: each layer's status and the findings,
            and how KiCad's own SPICE netlist of the project compares
            with the design's resistors, capacitors and inductors.
        """
        from kairo.build import verify_project

        path, session = self._session(folder, must_exist=True)
        design = session.designs[-1]
        cli = self._workspace.kicad()
        report = verify_project(
            design, path, self._index(), cli, models=self._models()
        ).as_dict()
        report["spice_netlist"] = self._spice_cross_check(design, path)
        return report

    def _spice_cross_check(self, design: Design, path: Path) -> dict[str, Any]:
        """Compare the design's passives with KiCad's SPICE netlist of the project."""
        from kairo.spice.crosscheck import cross_check

        try:
            grounded = ground(design, self._index())
            # A net's name in KiCad says which sheet it is on.
            write = write_project if design.sheets else write_schematic
            names = write(
                grounded, self._index(), models=self._models(), style="labels"
            ).net_names
        except (GroundingError, WriterError) as exc:
            return {"status": "unavailable", "why": str(exc)}
        exported = self._workspace.kicad().export_netlist(
            path / f"{design.design}.kicad_sch", fmt="spice"
        )
        if exported.text is None:
            return {
                "status": "unavailable",
                "why": f"KiCad gave no SPICE netlist: {exported.reason}",
            }
        differences = cross_check(grounded, names, exported.text)
        return {
            "status": "differs" if differences else "agrees",
            "compared": "each two-pin resistor, capacitor and inductor: its "
            "two nets and its value, between the design and the SPICE "
            "netlist KiCad writes from the schematic file",
            "differences": differences,
        }

    # Write tier

    def apply_design(self, design: dict[str, Any] | str, folder: str) -> dict[str, Any]:
        """Build a design into a project folder and check it with KiCad.

        Args:
            design: The design, or the JSON text of it.
            folder: The project folder, under an allowed root. It must be
                new, or a project this server built.

        Returns:
            Whether it passed, what was written and each check's result.
            A design that fails a check, or whose requirement cannot be
            met, writes nothing.
        """
        path, session = self._session(folder, must_exist=False)
        return self._noted(self._write(path, session, self._design(design)))

    def edit_design(
        self, folder: str, operations: list[dict[str, Any]] | str
    ) -> dict[str, Any]:
        """Change a project this server built, by patch operations.

        Args:
            folder: The project folder.
            operations: The operations, as ``design_schema`` describes,
                or the JSON text of the list.

        Returns:
            As for ``apply_design``, with the lines changed per file.
        """
        listed = json_list(operations, "operations")
        path, session = self._session(folder, must_exist=True)
        try:
            changed = apply_patch(session.designs[-1], parse_patch(listed))
        except PatchError as exc:
            raise ToolError(str(exc)) from exc
        return self._write(path, session, changed)

    def _stated(
        self, root: Path, given: dict[str, Any] | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The facts kept with a project with a call's laid over them.

        Returns the facts to use, and for the result a line naming the
        kept file when there is one.
        """
        try:
            kept = load_facts(root.parent)
        except FactsFileError as exc:
            raise ToolError(str(exc)) from exc
        note: dict[str, Any] = {}
        if kept:
            note["kept_facts"] = {
                "file": str(root.parent / FACTS_FILE),
                "note": "Facts kept with the project were used, with any given "
                "in this call laid over them",
            }
        cleaned = cast("dict[str, Any]", _unquote_keys(given)) if given else {}
        return laid_over(kept, cleaned), note

    def save_facts(
        self, project: str, facts: dict[str, Any], replace: bool = False
    ) -> dict[str, Any]:
        """Keep facts about a schematic a person drew in the project itself.

        Args:
            project: The project, as the read tools take it.
            facts: The facts, as `check_schematic` takes them.
            replace: Keep only these, dropping what was kept before; by
                default they are laid over what is kept.

        Returns:
            Where they are kept and how much they hold.

        Raises:
            ToolError: ``E_FACTS_INVALID`` if the facts do not fit the
                schematic, so nothing is written; ``E_FACTS_FILE`` if the
                kept file cannot be read; ``E_FILE_CHANGED`` if it changed
                while this ran.
        """
        root = self._workspace.schematic(project)
        folder = root.parent
        try:
            kept = {} if replace else load_facts(folder)
        except FactsFileError as exc:
            raise ToolError(str(exc)) from exc
        merged = laid_over(kept, cast("dict[str, Any]", _unquote_keys(facts)))
        try:
            # The same reading check_schematic makes, so facts that name
            # a net or part the drawing lacks are refused before writing.
            read_drawn(
                self._workspace.netlist(root),
                design_name(root.stem),
                merged,
                self._catalogue(),
                self._parts,
            )
        except DrawnError as exc:
            raise ToolError(str(exc)) from exc
        session = self._edits.setdefault(folder, Session(folder))
        name = FACTS_FILE.as_posix()
        try:
            if (folder / FACTS_FILE).exists():
                session.read(name)
            report = session.write({name: facts_text(merged)})
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "written": report.written,
            "file": str(folder / FACTS_FILE),
            "holds": {
                key: len(cast("dict[str, Any] | list[Any]", value))
                if isinstance(value, (dict, list))
                else 1
                for key, value in sorted(merged.items())
            },
            "note": "check_schematic and simulate_schematic now use these "
            "without being given them; facts given in a call are laid over them",
        }

    def set_value(self, project: str, ref: str, value: str) -> dict[str, Any]:
        """Change one part's value in a schematic a person drew.

        Args:
            project: The project, as the read tools take it.
            ref: The part's reference.
            value: The new value.

        Returns:
            What changed, file by file with the count of changed lines,
            the old value, and what KiCad confirmed.

        Raises:
            ToolError: ``E_REF_NOT_FOUND``, ``E_SHARED_SHEET`` or
                ``E_NOT_A_SCHEMATIC`` from the edit; ``E_KICAD_UNAVAILABLE``
                if KiCad cannot give the netlist to compare with;
                ``E_FILE_CHANGED`` if a file changed while this ran.
        """
        from kairo.kicad.edit import EditError, set_value

        root = self._workspace.schematic(project)
        folder = root.parent
        cli = self._workspace.kicad()
        before = cli.export_netlist(root)
        if before.text is None:
            raise ToolError(
                f"E_KICAD_UNAVAILABLE: KiCad gave no netlist for {root.name} "
                "to compare with, so nothing was changed"
            )
        nets_before = _connections(before.text)
        values_before = _values(before.text)
        if ref not in values_before:
            raise ToolError(f"E_REF_NOT_FOUND: KiCad's netlist has no part {ref}")
        erc_before = _erc_counts(cli.run_erc(root))
        try:
            edit = set_value(root, ref, value)
        except EditError as exc:
            raise ToolError(str(exc)) from exc
        session = self._edits.setdefault(folder, Session(folder))
        try:
            for name in edit.files:
                session.read(name)
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc

        def check(_: Path) -> list[str]:
            after = cli.export_netlist(root)
            if after.text is None:
                return ["KiCad gave no netlist for the changed schematic"]
            problems: list[str] = []
            if _connections(after.text) != nets_before:
                problems.append("the connections changed")
            wanted = {**values_before, ref: value}
            got = _values(after.text)
            differing = sorted(r for r in wanted if got.get(r) != wanted[r])
            if differing or set(got) != set(wanted):
                problems.append(
                    f"parts other than {ref} differ, or {ref} did not take the "
                    f"value: {', '.join(differing[:5]) or 'the set of parts changed'}"
                )
            erc_after = _erc_counts(cli.run_erc(root))
            if erc_after != erc_before:
                problems.append(
                    f"the rule check changed: {erc_before} before, {erc_after} after"
                )
            return problems

        try:
            report = session.write(edit.files, check=check)
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "written": report.written,
            "ref": ref,
            "old_value": list(edit.old),
            "new_value": value,
            "symbols_changed": edit.symbols,
            "files": [
                {
                    "file": str(change.path),
                    "changed_lines": change.changed_lines,
                    "total_lines": change.previous_lines,
                }
                for change in report.changes
            ],
            "problems": [str(problem) for problem in report.problems],
            "confirmed": (
                "KiCad's netlist has the same connections and the same parts, "
                f"with only {ref}'s value different, and its rule check gives "
                "the same counts as before"
                if report.written
                else "nothing was changed: the file was put back"
            ),
            "undo": "undo with this project's folder puts the old value back",
        }

    def edit_schematic(
        self,
        project: str,
        operations: list[dict[str, Any]] | str,
        max_changed_ratio: float | None = None,
    ) -> dict[str, Any]:
        """Add, remove or reconnect parts in a schematic a person drew.

        Args:
            project: The project, as the read tools take it.
            operations: The changes (or the JSON text of the list), applied
                in order and written together or not at all. Each has
                ``op``: ``add_part`` (with ``ref``, ``lib_id``, ``value``,
                ``pins`` and optionally
                ``footprint``, ``no_connect``, ``beside``, ``sheet``),
                ``remove_part`` (with ``ref``) or ``reconnect`` (with
                ``pin`` and ``net``).
            max_changed_ratio: The most of any one file that may change,
                as changed lines over the file's lines; a write beyond it
                is refused. ``None`` for no bound.

        Returns:
            Whether the change was written, what each operation did, what
            changed file by file, and what KiCad confirmed.

        Raises:
            ToolError: ``E_OPERATION`` for an operation that is not shaped
                as above; an edit's own code (see `kairo.kicad.drawn_edit`);
                ``E_KICAD_UNAVAILABLE`` if KiCad cannot give the netlist to
                compare with; ``E_FILE_CHANGED`` if a file changed while
                this ran.
        """
        from kairo.kicad.drawn_edit import Project
        from kairo.kicad.edit import EditError

        operations = json_list(operations, "operations")
        if not operations:
            raise ToolError("E_OPERATION: no operations were given")
        root = self._workspace.schematic(project)
        folder = root.parent
        cli = self._workspace.kicad()
        before = cli.export_netlist(root)
        if before.text is None:
            raise ToolError(
                f"E_KICAD_UNAVAILABLE: KiCad gave no netlist for {root.name} "
                "to compare with, so nothing was changed"
            )
        expected = {name: set(pins) for name, pins in _connections(before.text).items()}
        values = _values(before.text)
        named: dict[tuple[str, str], str] = {}
        done: list[dict[str, Any]] = []
        try:
            drawn = Project(root)
            for number, operation in enumerate(operations, 1):
                done.append(
                    _apply_operation(
                        drawn, self._index, operation, number, expected, values, named
                    )
                )
        except EditError as exc:
            raise ToolError(str(exc)) from exc
        files = drawn.files()
        # The baseline: what KiCad's rule check finds before anything is
        # written. A real board has findings of its own, and only new
        # ones count against an edit.
        erc_before = _erc_counts(cli.run_erc(root))
        session = self._edits.setdefault(folder, Session(folder))
        changes: list[dict[str, Any]] = []
        over: list[str] = []
        try:
            for name in files:
                held = session.read(name)
                sheet = drawn.sheets[(drawn.folder / name).resolve()]
                if held != sheet.original:
                    raise ToolError(
                        f"E_FILE_CHANGED: {name} changed on disk while the edit "
                        "was worked out, so nothing was written. Call again."
                    )
                change = file_change(folder / name, held.encode("utf-8"), files[name])
                changes.append(
                    {
                        "file": name,
                        "changed_lines": change.changed_lines,
                        "total_lines": change.previous_lines,
                        "ratio": round(change.ratio or 0.0, 4),
                    }
                )
                if max_changed_ratio is not None and (change.ratio or 0.0) > (
                    max_changed_ratio
                ):
                    over.append(
                        f"{name}: {change.changed_lines} of {change.previous_lines} "
                        f"lines would change ({change.ratio:.1%}), over the bound "
                        f"of {max_changed_ratio:.1%}"
                    )
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        if over:
            return {
                "written": False,
                "operations": done,
                "files": changes,
                "problems": over,
                "confirmed": "nothing was written: the change is larger than the "
                "bound given. Narrow it, or give a larger bound.",
            }

        def check(_: Path) -> list[str]:
            after = cli.export_netlist(root)
            if after.text is None:
                return ["KiCad gave no netlist for the changed schematic"]
            got = _connections(after.text)
            problems = _connection_problems(expected, got)
            for (ref, pin), net in sorted(named.items()):
                if (ref, pin) not in got.get(net, frozenset()):
                    found = [n for n, pins in got.items() if (ref, pin) in pins]
                    problems.append(
                        f"{ref} pin {pin} is on {found[0] if found else 'no net'}, "
                        f"not on {net}"
                    )
            if _values(after.text) != values:
                now = _values(after.text)
                differing = sorted(
                    r for r in values.keys() | now.keys() if values.get(r) != now.get(r)
                )
                problems.append(
                    f"the parts are not as expected: {', '.join(differing[:8])}"
                )
            erc_after = _erc_counts(cli.run_erc(root))
            worse = [
                f"{kind} ({erc_before.get(kind, 0)} before, {count} after)"
                for kind, count in erc_after.items()
                if count > erc_before.get(kind, 0)
            ]
            if worse:
                problems.append(
                    "the rule check has violations it did not have before: "
                    + ", ".join(worse)
                )
            return problems

        try:
            report = session.write(files, check=check)
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "written": report.written,
            "operations": done,
            "files": changes,
            "problems": [str(problem) for problem in report.problems],
            "confirmed": (
                "KiCad's netlist has exactly the connections these operations "
                "should give, every other part as it was, and its rule check has "
                "no violation it did not have before"
                if report.written
                else "nothing was changed: the files were put back"
            ),
            "to_see_it": "KiCad 10 does not reload a schematic that changed on "
            "disk: revert or reopen the sheet",
            "undo": "undo with this project's folder puts the files back",
        }

    def make_board(
        self,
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
        """Lay out, route, check and save a built project's board.

        Args:
            folder: The built project's folder.
            design: The design, if this server did not build the project
                in this run; else the design it last applied.
            passes: The most router passes.
            effort: A multiplier on the placer's moves.
            replace_places: Place afresh rather than keep the places the
                last call saved.
            export: Write the fab files when nothing blocks fabrication.
            engine: ``kairo`` (the default) or ``freerouting``.
            tries: How many router configurations to try, 1 to 4, each a
                whole layout; the best is kept (`kairo.pcb.make.PORTFOLIO`).
            placements: How many placements to judge by a quick route, 1
                to 4, before routing the best; more than 1 places afresh.

        Returns:
            The summary, the files written and what to do next.
        """
        from kairo.pcb.layout import LayoutError
        from kairo.pcb.make import (
            export_fab,
            kept_places,
            make_board,
            next_step,
            save_board,
            summarize,
        )
        from kairo.pcb.route import RoutingError

        path = self._workspace.allowed(folder)
        session = self._sessions.get(path) or self._load_session(path)
        if design is not None:
            chosen = self._design(design)
        elif session is not None and session.designs:
            chosen = session.designs[-1]
        else:
            raise ToolError(
                "E_NO_DESIGN: give the design, or build the project with "
                "design (action 'apply') first."
            )
        if chosen.board is None:
            raise ToolError(
                "E_NO_BOARD: the design states no board; add board with its "
                "width, height, sides, edges, pours, net_classes and rules."
            )
        files = session.files if session is not None else Session(path)
        settings = self._workspace.settings
        tools = settings.tools_dir or settings.cache_dir / "tools"
        places = None if replace_places or placements > 1 else kept_places(path)
        try:
            made = make_board(
                chosen,
                path,
                self._index(),
                self._workspace.kicad(),
                tools,
                passes=passes,
                effort=effort,
                places=places,
                engine=engine,
                tries=tries,
                placements=placements,
            )
            summary = summarize(made)
            written = save_board(files, chosen, made)
            fab: list[str] = []
            unsourced: list[str] = []
            if export and summary["ready"]:
                catalogue = self._catalogue()

                def lcsc_for(mpn: str) -> str | None:
                    found = catalogue.lookup(mpn) if catalogue else None
                    return f"C{found.lcsc}" if found else None

                _, fab, unsourced = export_fab(
                    files, chosen, self._workspace.kicad(), lcsc_for
                )
        except (LayoutError, RoutingError, TransactionError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        return {
            **summary,
            "kept_places": places is not None,
            "written": [change.path.name for change in written.changes],
            "fab": fab,
            # JLCPCB orders by LCSC number: parts with none are to be sourced.
            **(
                {
                    "jlcpcb_unsourced": unsourced[:5],
                    "jlcpcb_unsourced_count": len(unsourced),
                }
                if unsourced
                else {}
            ),
            "next": next_step(summary, chosen),
        }

    def review_project(self, folder: str) -> dict[str, Any]:
        """Put a built project's results, parts and reasons beside its drawing.

        Args:
            folder: The project folder, built by this server in this run.

        Returns:
            The compact review (see `kairo.design_log.review`), with the
            Markdown page written beside the drawing for a person to open.
            A drawing KiCad could not make leaves ``images`` empty and
            says why; the rest of the review is still given.
        """
        from kairo import design_log
        from kairo.build import style_of
        from kairo.design_log import DESIGN_LOG, REVIEW_FILE

        path, session = self._session(folder, must_exist=True)
        design = session.designs[-1]
        grounded = self._grounded(design)
        _, results = evaluate_requirements(grounded, self._parts)
        sheet = path / f"{design.design}.kicad_sch"
        style: Style = (
            style_of(sheet.read_text(encoding="utf-8"))
            if sheet.is_file() and not design.sheets
            else "wired"
        )
        try:
            # The drawing the build wrote and checked, drawn again for its
            # geometry as the build draws it; the writer gives the same
            # sheets for the same design.
            if design.sheets:
                drawn = write_project(
                    grounded, self._index(), style=style, models=self._models()
                )
                sheets = list(drawn.sheets.values())
            else:
                sheets = [
                    write_schematic(
                        grounded, self._index(), style=style, models=self._models()
                    )
                ]
        except WriterError:
            questions = [{"question": q, "by": "model"} for q in FOR_THE_MODEL]
        else:
            questions = checklist(grounded, sheets)
        images: list[Path] = []
        drawing: str | None = None
        try:
            rendered = self._workspace.render_schematic(str(path))
        except ToolError as exc:
            drawing = str(exc)
        else:
            images = [Path(file) for file in rendered["files"]]
        out = design_log.review(design, results, images, questions)
        if drawing is not None:
            out["drawing"] = drawing
        # The page goes where the drawing does, in Kairo's own folder: it
        # is a view of the project, not part of it.
        pages = self._workspace.settings.cache_dir / "renders" / design.design
        pages.mkdir(parents=True, exist_ok=True)
        page = pages / REVIEW_FILE
        page.write_text(design_log.review_page(out, pages), encoding="utf-8")
        out["page"] = str(page)
        if (path / DESIGN_LOG).is_file():
            out["log"] = str(path / DESIGN_LOG)
        return out

    def undo(self, folder: str) -> dict[str, Any]:
        """Put a project back as it was before the last write.

        Args:
            folder: The project folder.

        Returns:
            The files restored or removed.
        """
        path = self._workspace.allowed(folder)
        edited = self._edits.get(path)
        if edited is not None:
            # A schematic a person drew, changed by set_value.
            try:
                restored = edited.undo()
            except TransactionError as exc:
                raise ToolError(str(exc)) from exc
            return {
                "undone": True,
                "files": [str(item) for item in restored],
                "design": None,
            }
        session = self._sessions.get(path) or self._load_session(path)
        if session is not None and session.designs:
            try:
                restored = session.files.undo()
            except TransactionError as exc:
                raise ToolError(str(exc)) from exc
            session.designs.pop()
            session.stalled = 0
            self._save_session(path, session)
            return {
                "undone": True,
                "files": [str(item) for item in restored],
                "design": session.designs[-1].design if session.designs else None,
            }
        disk = Session(path)
        if disk.can_undo:
            self._edits[path] = disk
            try:
                restored = disk.undo()
            except TransactionError as exc:
                raise ToolError(str(exc)) from exc
            return {
                "undone": True,
                "files": [str(item) for item in restored],
                "design": None,
            }
        _, session = self._session(folder, must_exist=True)
        try:
            restored = session.files.undo()
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        session.designs.pop()
        session.stalled = 0
        self._save_session(path, session)
        return {
            "undone": True,
            "files": [str(item) for item in restored],
            "design": session.designs[-1].design if session.designs else None,
        }

    # Shared

    def _write(
        self, path: Path, session: DesignSession, design: Design
    ) -> dict[str, Any]:
        from kairo.build import build_project
        from kairo.design_log import DESIGN_LOG, log_text

        if session.attempts >= MAX_ROUNDS:
            raise ToolError(
                f"E_ROUND_LIMIT: {MAX_ROUNDS} write attempts have been made on "
                f"{path.name} in this run. Stop and tell the user what is "
                "still failing."
            )
        if session.stalled >= STALL_ROUNDS:
            raise ToolError(
                f"E_NO_PROGRESS: the last {STALL_ROUNDS} attempts on {path.name} "
                "failed without improving. Stop and tell the user what is "
                "failing; do not try again without their answer."
            )
        session.attempts += 1
        try:
            grounded = ground(design, self._index())
        except GroundingError as exc:
            report = make_report(list(exc.findings), ["L1"])
            return self._failed(session, report.as_dict(), report.score)
        _, results = evaluate_requirements(grounded, self._parts)
        broken = [result for result in results if result.status == "fail"]
        if broken:
            # A requirement the design cannot meet: say so with the
            # numbers, and write nothing.
            session.stalled += 1
            self._save_session(path, session)
            return {
                "written": False,
                "code": "E_REQUIREMENT_UNSATISFIABLE",
                "message": "Nothing was written. " + UNMEETABLE,
                "failed_requirements": [_detail(result) for result in broken],
                **_noticed(grounded),
                "attempts": {"made": session.attempts, "limit": MAX_ROUNDS},
            }
        specs = prove(grounded, self._workspace.settings.cache_dir)
        specs.filled = self._read
        if specs.wrong:
            # A figure or a pinout the part's own datasheet contradicts: every
            # result that rests on it is false, so there is nothing to build.
            session.stalled += 1
            self._save_session(path, session)
            return {
                "written": False,
                "code": "E_SPEC_CONTRADICTED",
                "message": "Nothing was written. A part is not what the design "
                "says it is; correct each line under specs.wrong. Only if the user "
                "says the datasheet does not apply, give that part source "
                f"{USER_STATED!r}.",
                **_proven(specs),
                "attempts": {"made": session.attempts, "limit": MAX_ROUNDS},
            }
        faults = _unaccepted_faults(grounded)
        if faults:
            # A fault does not work as drawn, whoever drew it, and the
            # review calls none on a guess: like an unmeetable requirement,
            # it is fixed before anything is written, or accepted by name.
            session.stalled += 1
            self._save_session(path, session)
            return {
                "written": False,
                "code": "E_REVIEW_FAULT",
                "message": (
                    "Nothing was written: the review found faults. Fix each in "
                    "the design, or, only where the circuit is meant so, name "
                    "it in policy.accepted_faults with the reason."
                ),
                "faults": [r.as_dict() for r in faults[:REMARKS_LISTED]],
                "faults_total": len(faults),
                "attempts": {"made": session.attempts, "limit": MAX_ROUNDS},
            }
        accuracy = accuracy_report(
            design,
            results,
            self._dropped(design),
            unproven=[*specs.overruled, *specs.unproven],
        )
        extra = {REPORT_FILE: accuracy.as_markdown()}
        # The log is written once a design gives a reason, and kept up to
        # date after, so a reason dropped by an edit leaves no stale entry.
        if design.rationale or any(d.rationale for d in session.designs):
            extra[DESIGN_LOG] = log_text(design)
        try:
            built = build_project(
                design,
                path,
                self._index(),
                self._workspace.kicad(),
                session=session.files,
                extra=extra,
                models=self._models(),
            )
        except TransactionError as exc:
            raise ToolError(str(exc)) from exc
        if not built.passed:
            return self._failed(session, built.report.as_dict(), built.report.score)
        session.designs.append(design)
        session.best_score, session.stalled = 1.0, 0
        self._save_session(path, session)
        return {
            "written": True,
            "accuracy": {
                "status": accuracy.status,
                "to_resolve": [item["supply"] for item in accuracy.to_resolve],
                "counts": accuracy.counts,
                "report_file": str(path / REPORT_FILE),
            },
            "files": [
                {
                    "file": str(change.path),
                    "created": change.created,
                    "changed_lines": change.changed_lines,
                    "changed_ratio": None
                    if change.ratio is None
                    else round(change.ratio, 4),
                }
                for change in built.changes
            ],
            "verifier": built.report.as_dict(),
            "requirements": [_brief(result) for result in results],
            **_noticed(grounded),
            **_proven(specs),
            **self._changed_part(grounded),
            "attempts": {"made": session.attempts, "limit": MAX_ROUNDS},
        }

    def _changed_part(self, grounded: Grounded) -> dict[str, str]:
        """Say which chips a design has where one with no symbol was wanted.

        Told that a TPS54331 has no symbol, a model built the design with a
        TPS5420D and said nothing. Kairo cannot tell whether the user agreed,
        so it asks for them to be told and refuses nothing.
        """
        parts = grounded.design.components
        numbers = " ".join(
            f"{part.lib_id} {part.value or ''} {part.params.get('mpn', '')}"
            for part in parts.values()
        ).upper()
        wanted = [
            number
            for number in self._workspace.without_symbol
            if number.upper() not in numbers
        ]
        chips = [
            f"{ref} {part.lib_id.partition(':')[2]}"
            for ref, part in parts.items()
            if len(grounded.symbols[ref].pins) > 2
            and not is_terminal(part.lib_id, part.params)
        ]
        if not wanted or not chips:
            return {}
        return {
            "part_changed": f"{', '.join(wanted)} was looked for and has no symbol; "
            f"this design has {', '.join(chips)}. If one of these stands in for it, "
            "the user must be told and agree: it is another part, with its own "
            "datasheet, pins and figures."
        }

    def _dropped(self, design: Design) -> list[str]:
        """Requirements and rails this run saw for a design of this name, gone now.

        A model given a requirement it could not meet deleted it and
        applied; another, told a rail with one pin could be left open,
        deleted both rails. Every requirement and every power or ground
        net planned or written under a design's name is kept for the
        server run, and one missing or changed later is named, since only
        the user may drop or loosen it.
        """
        now = [
            {"requirement": r.model_dump(mode="json", exclude_none=True)}
            for r in design.requirements
        ] + [
            {"rail": {name: net.model_dump(mode="json", exclude_none=True)}}
            for name, net in design.nets.items()
            if net.role in RAILS
        ]
        seen = self._asked.setdefault(design.design, [])
        gone = [r for r in seen if r not in now]
        added = [r for r in now if r not in seen]
        if added:
            seen.extend(added)
            _save_asked(self._workspace.settings.cache_dir, self._asked)
        return [
            f"An earlier attempt at this design had the {kind} "
            f"{json.dumps(value)}, which is gone or changed. Only the user may "
            "drop or loosen it: ask them, and report nothing it covered as met"
            for item in gone
            for kind, value in item.items()
        ]

    def _failed(
        self, session: DesignSession, report: dict[str, Any], score: float
    ) -> dict[str, Any]:
        if score > session.best_score:
            session.best_score, session.stalled = score, 0
        else:
            session.stalled += 1
        self._save_session(session.files.folder, session)
        stop = session.stalled >= STALL_ROUNDS or session.attempts >= MAX_ROUNDS
        return {
            "written": False,
            "stop": stop,
            "message": "Nothing was written. "
            + (
                "This is the last attempt allowed without the user: tell them "
                "what is failing."
                if stop
                else "Fix the first findings and try again."
            ),
            "verifier": report,
            "attempts": {
                "made": session.attempts,
                "limit": MAX_ROUNDS,
                "without_improvement": session.stalled,
            },
        }

    def _design(self, given: dict[str, Any] | str, *, draft: bool = False) -> Design:
        written: ReadText | None = None
        if isinstance(given, str) and is_text(given):
            try:
                written = read_text(given)
            except TextError as exc:
                listed = "; ".join(
                    f"line {n}: {what}" for n, what in exc.problems[:MAX_LINES]
                )
                raise ToolError(f"E_TEXT_INVALID: {listed}. {TEXT_SHAPE}") from exc
            design = written.design
        else:
            design = json_object(given, "design")
        # A part that names its part number takes the figures the
        # catalogue lists for it, where the design states none.
        # What was saved from a datasheet comes before a listing.
        design, self._remembered = fill_from_store(design, self._parts)
        self._read = []
        if not draft:
            design, self._read = fill_from_sheets(
                design,
                lambda lib_id: self._index().symbol(lib_id),
                self._workspace.settings.cache_dir,
            )
        self._filled = None
        catalogue = self._catalogue()
        if catalogue is not None:
            design, self._filled = fill(design, catalogue)
        try:
            return Design.model_validate(
                design, context={DRAFT: True} if draft else None
            )
        except ValidationError as exc:
            problems = "; ".join(
                _problem(error, written) for error in exc.errors()[:10]
            )
            if written is not None:
                raise ToolError(f"E_DESIGN_INVALID: {problems}. {TEXT_SHAPE}") from exc
            if all(e["type"] == "value_error" and not e["loc"] for e in exc.errors()):
                # Its shape is right, so showing the shape would mislead.
                raise ToolError(
                    f"E_DESIGN_INVALID: {problems}. The design's shape is right: "
                    "correct what this names and send it again"
                ) from exc
            raise ToolError(
                f"E_DESIGN_INVALID: {problems}. A design is shaped like "
                f"{json.dumps(EXAMPLE, separators=(',', ':'))}: nets, components "
                "and connections are objects keyed by name, not lists. "
                "library (action 'schema', part 'design') gives the exact shape."
            ) from exc

    def _grounded(self, design: Design) -> Grounded:
        try:
            return ground(design, self._index())
        except GroundingError as exc:
            listed = "; ".join(finding.message for finding in exc.findings[:5])
            raise ToolError(f"{exc.findings[0].code}: {listed}") from exc

    def _index(self) -> Any:
        return self._workspace.library()

    def _session(self, folder: str, *, must_exist: bool) -> tuple[Path, DesignSession]:
        path = self._workspace.allowed(folder)
        session = self._sessions.get(path) or self._load_session(path)
        if session is None or (must_exist and not session.designs):
            if must_exist:
                raise ToolError(
                    f"E_NO_SESSION: {path} was not built by this server, or its "
                    "session is missing. Build it with design (action 'apply') first."
                )
            session = DesignSession(Session(path))
            self._sessions[path] = session
        return path, session

    def _load_session(self, path: Path) -> DesignSession | None:
        """Load a persisted design session from Kairo's cache folder if valid."""
        record = _session_file(self._workspace.settings.cache_dir, path)
        try:
            body: object = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        data = cast("dict[str, Any]", body)
        if data.get("folder") != str(path):
            return None
        raw_designs = data.get("designs")
        if not isinstance(raw_designs, list):
            return None
        if raw_designs and not (path.is_dir() and (path / WRITTEN_RECORD).is_file()):
            return None
        try:
            designs = [
                Design.model_validate(item) for item in cast("list[Any]", raw_designs)
            ]
            attempts = int(data.get("attempts", 0))
            best_score = float(data.get("best_score", -1.0))
            stalled = int(data.get("stalled", 0))
        except (ValidationError, TypeError, ValueError):
            return None
        session = DesignSession(
            files=Session(path),
            designs=designs,
            attempts=attempts,
            best_score=best_score,
            stalled=stalled,
        )
        self._sessions[path] = session
        return session

    def _save_session(self, path: Path, session: DesignSession) -> None:
        """Persist a design session into Kairo's cache folder."""
        record = _session_file(self._workspace.settings.cache_dir, path)
        payload = {
            "version": 1,
            "folder": str(path),
            "designs": [
                d.model_dump(mode="json", exclude_none=True) for d in session.designs
            ],
            "attempts": session.attempts,
            "best_score": session.best_score,
            "stalled": session.stalled,
        }
        _write_json_atomically(record, payload)


def _review(grounded: Grounded) -> dict[str, Any]:
    """Kairo's faults and suggestions for a design, a bounded number of each."""
    found = review_design(grounded)
    out: dict[str, Any] = {
        "faults": {
            "total": len(found.faults),
            "listed": [
                {**r.as_dict(), **({"accepted": why} if why else {})}
                for r in found.faults[:REMARKS_LISTED]
                for why in (_accepted(r, grounded.design),)
            ],
        },
        "suggestions": {
            "total": len(found.suggestions),
            "listed": [r.as_dict() for r in found.suggestions[:REMARKS_LISTED]],
        },
        "note": (
            "A fault does not work as drawn and stops a write unless "
            "policy.accepted_faults names it with the reason; a suggestion is "
            "where a sound design could be done Kairo's way, and never blocks."
        ),
    }
    if found.skipped:
        out["rules_not_run"] = (
            f"{found.skipped} rules need to know which nets are supplies and "
            "were not run: state net roles first"
        )
    return out


def _accepted(remark: Remark, design: Design) -> str | None:
    """The reason a design gives for keeping a fault, by code or code and place."""
    taken = design.policy.accepted_faults
    return taken.get(f"{remark.code}:{remark.where}") or taken.get(remark.code)


def _unaccepted_faults(grounded: Grounded) -> list[Remark]:
    """The review's faults the design has not accepted by name."""
    found = review_design(grounded)
    return [r for r in found.faults if _accepted(r, grounded.design) is None]


def _noticed(grounded: Grounded) -> dict[str, Any]:
    """Kairo's review for a write's answer, or nothing if it found nothing.

    KiCad's checks pass a circuit that is wired as written, even an LED
    straight across its rail; the review is where that is said, so a
    write carries it rather than leaving it to a call the model may not
    make.
    """
    found = _review(grounded)
    if found["faults"]["total"] or found["suggestions"]["total"]:
        return {"review": found}
    return {}


def _part_figures(path: Path, part: str) -> dict[str, Any]:
    """A part's own figures from its datasheet, as a design takes them."""
    number, *package = part.split()
    try:
        sheet = read_sheet(path)
    except (OSError, ValueError) as exc:
        raise ToolError(f"E_DATASHEET_UNREADABLE: {exc}") from exc
    if not is_about(sheet, number):
        raise ToolError(
            f"E_DATASHEET_OTHER_PART: {path.name} is not titled for {number}, or "
            "does not print that number: give the full orderable number, or fetch "
            "the part's own datasheet"
        )
    # A footprint may be written with its library.
    found = own_figures(sheet, [number, *(p.rpartition(":")[2] for p in package)])
    pages = ", ".join(f"p.{n}" for n in sorted({f.page for f in found.values()}))
    return {
        "file": path.name,
        "part": number,
        "params": {
            "mpn": number,
            **{
                # A whole number as a datasheet writes it: 90degC/W, not 90.0.
                name: format_quantity(Quantity(figure.value, figure.unit)).replace(
                    f".0{figure.unit}", figure.unit
                )
                for name, figure in found.items()
            },
        },
        "limits": {name: f.limit for name, f in found.items() if f.limit},
        "source": f"{path.name}, {pages}" if found else path.name,
        "rows": {
            name: f"p.{f.page}: {f.shown}" for name, f in found.items() if f.shown
        },
        "note": "Only figures that are the part's own beyond doubt. Read any other "
        "the design needs with search or pages (a package's figure needs the "
        "footprint in part), and never fill one in from memory."
        + ("" if found else " None could be told here."),
    }


def _proven(specs: Specs) -> dict[str, Any]:
    """What is proven of a design's parts, or nothing if none needed it."""
    shown = specs.as_dict()
    return {"specs": shown} if shown else {}


def _problem(error: Any, written: ReadText | None = None) -> str:
    """One validation error as a line, with where a misplaced figure goes.

    A part's figures, such as its power rating, sit under its ``params``;
    one written beside ``lib_id`` is named with the place it belongs. A
    design sent as text has the error named by the line that wrote it.
    """
    loc = error["loc"]
    where = ".".join(str(part) for part in loc) or "design"
    if written is not None:
        line = written.line_of(tuple(loc))
        return (
            f"line {line} ({where}): {error['msg']}"
            if line
            else (f"{where}: {error['msg']}")
        )
    if (
        error["type"] == "extra_forbidden"
        and len(loc) == 3
        and loc[0] == "components"
        and loc[2] in PARAMETERS
    ):
        return (
            f"{where}: {loc[2]} is one of a part's params, so write it as "
            f"components.{loc[1]}.params.{loc[2]}"
        )
    if (
        error["type"] in ("union_tag_invalid", "union_tag_not_found")
        and len(loc) == 2
        and loc[0] == "requirements"
    ):
        flat = nested_requirement(error["input"])
        if flat is not None:
            return (
                f"{where}: a requirement is one flat object with its type as "
                f"text; write it as {json.dumps(flat, separators=(',', ':'))}"
            )
    return f"{where}: {error['msg']}"


def _brief(result: RequirementResult) -> dict[str, Any]:
    return {
        "requirement": result.index,
        "type": result.type,
        "status": result.status,
        "to_resolve": list(result.to_resolve),
        "summary": result.summary,
    }


def _detail(result: RequirementResult) -> dict[str, Any]:
    return {
        **_brief(result),
        "arithmetic": [
            {
                "equation": calculation.equation,
                "inputs": calculation.as_dict()["inputs"],
                "value": calculation.text(),
                "corners": calculation.as_dict()["corners"],
            }
            for calculation in result.results
        ],
    }


def json_object(value: dict[str, Any] | str, name: str) -> dict[str, Any]:
    """An object argument, read from JSON text if it came as text.

    Small local models often send an object as the JSON string of it,
    which the tool's own argument check would refuse before Kairo saw it.

    Args:
        value: The argument as sent.
        name: Its name, for the message.

    Returns:
        The object.

    Raises:
        ToolError: ``E_JSON_INVALID`` if the text is not JSON, saying where
            it breaks, or holds something other than an object.
    """
    read = _unquote_keys(_quantities_as_text(_read_json(value, name)))
    if not isinstance(read, dict):
        raise ToolError(
            f"E_JSON_INVALID: {name} must be an object; the text held "
            f"{type(read).__name__}"
        )
    return cast("dict[str, Any]", read)


def json_list(value: list[dict[str, Any]] | str, name: str) -> list[dict[str, Any]]:
    """A list argument, read from JSON text if it came as text.

    Args:
        value: The argument as sent.
        name: Its name, for the message.

    Returns:
        The list.

    Raises:
        ToolError: ``E_JSON_INVALID`` as for `json_object`, or if the text
            holds something other than a list.
    """
    read = _quantities_as_text(_read_json(value, name))
    if not isinstance(read, list):
        raise ToolError(
            f"E_JSON_INVALID: {name} must be a list; the text held "
            f"{type(read).__name__}"
        )
    return cast("list[dict[str, Any]]", read)


def _read_json(value: Any, name: str) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        # A whole value followed by nothing but surplus closing brackets
        # means only that: anything meant to follow would be more data.
        if exc.msg == "Extra data" and not value[exc.pos :].strip(" \t\r\n}]"):
            return json.loads(value[: exc.pos])
        # The text either side of the fault is what a model can act on; a
        # character count alone it would have to count out.
        before = value[max(exc.pos - 40, 0) : exc.pos]
        after = value[exc.pos : exc.pos + 20]
        raise ToolError(
            f"E_JSON_INVALID: {name} came as text that is not JSON: {exc.msg} "
            f"at character {exc.pos} (line {exc.lineno}, column {exc.colno}), "
            f"after {before!r} and before {after!r}. Sending {name} as JSON "
            "itself, not a string of it, avoids this."
        ) from exc


def _unquote_keys(value: Any) -> Any:
    """Strip outer double quotes from dict string keys sent by tool callers."""
    if isinstance(value, dict):
        return {
            (
                key[1:-1]
                if isinstance(key, str)
                and len(key) >= 2
                and key[0] == '"'
                and key[-1] == '"'
                else key
            ): _unquote_keys(item)
            for key, item in cast("dict[Any, Any]", value).items()
        }
    if isinstance(value, list):
        return [_unquote_keys(item) for item in cast("list[Any]", value)]
    return value


def _quantities_as_text(value: Any) -> Any:
    """Each quantity written as ``{"value": 5, "unit": "V"}`` read as ``5V``.

    The object says exactly what the text does, and no field of a design or
    an operation is an object with only those two keys. The number is
    written out in full, since Kairo reads no exponent.
    """
    if isinstance(value, dict):
        fields = cast("dict[str, Any]", value)
        number, unit = fields.get("value"), fields.get("unit")
        if (
            fields.keys() == {"value", "unit"}
            and isinstance(number, int | float)
            and not isinstance(number, bool)
            and isinstance(unit, str)
        ):
            return f"{Decimal(str(number)):f}{unit}"
        return {key: _quantities_as_text(item) for key, item in fields.items()}
    if isinstance(value, list):
        return [_quantities_as_text(item) for item in cast("list[Any]", value)]
    return value


#: What a model is told when a requirement fails: the design changes, never
#: the requirement, unless the user says so.
UNMEETABLE = (
    "A requirement cannot be met by this design. Tell the user, with the "
    "arithmetic below; change the design, and do not drop or loosen the "
    "requirement unless the user says to."
)


def _plan(
    verifier: dict[str, Any],
    results: list[RequirementResult],
    preview: dict[str, Any] | None,
) -> dict[str, Any]:
    failed = [r for r in results if r.status == "fail"]
    errors = sum(layer["errors"] for layer in verifier["layers"].values())
    if not errors:
        # A plan runs only Kairo's own layers; KiCad's run on apply. With
        # nothing wrong so far, "passed: false" and a part score read as a
        # failure, so the verdict is left open and says what is still to run.
        verifier = {
            key: value
            for key, value in verifier.items()
            if key not in ("score", "score_note")
        }
        verifier["passed"] = None
        verifier["pending"] = (
            "nothing wrong so far; KiCad's own checks (L0, L3, L4) run on "
            "design (action 'apply')"
        )
    return {
        "can_apply": not errors and not failed and preview is not None,
        **({"message": UNMEETABLE} if failed else {}),
        "unverified": [r.type for r in results if r.status == "unverified"],
        "requirements": [
            _detail(r) if r.status == "fail" else _brief(r) for r in results
        ],
        "verifier": verifier,
        "preview": preview,
    }


def _listed(part: CataloguePart) -> dict[str, Any]:
    """A catalogue part as a tool shows it: only the figures it has."""
    units = {"resistor": "ohm", "capacitor": "F", "inductor": "H"}
    out: dict[str, Any] = {
        "mpn": part.mpn,
        "lcsc": f"C{part.lcsc}",
        "manufacturer": part.manufacturer,
        "package": part.package,
    }
    if part.value is not None and part.kind in units:
        out["value"] = f"{part.value:.6g} {units[part.kind]}"
    figures = (
        ("tolerance", part.tolerance, "%"),
        ("v_rating", part.v_rating, " V"),
        ("p_rating", part.p_rating, " W"),
        ("i_sat", part.i_sat, " A"),
        ("i_rating", part.i_rating, " A"),
        ("dcr", part.dcr, " ohm"),
        ("esr_listed", part.esr, " ohm"),
        ("tempco", part.tempco, " ppm/degC"),
        ("v_f", part.v_f, " V"),
        ("v_f_tolerance", part.v_f_tolerance, "%"),
    )
    for name, figure, unit in figures:
        if figure is not None:
            out[name] = f"{figure:.4g}{unit}"
    if part.dielectric:
        out["dielectric"] = part.dielectric
    if part.kind == "regulator":
        out["topology"] = part.topology
        if part.v_out_min is not None and part.v_out_max is not None:
            out["output"] = (
                f"{part.v_out_max:.4g} V"
                if part.v_out_min == part.v_out_max
                else f"{part.v_out_min:.4g} V to {part.v_out_max:.4g} V, adjustable"
            )
        listed = (
            ("i_out_listed", part.i_out, 1.0, " A"),
            ("v_in_min_listed", part.v_in_min, 1.0, " V"),
            ("v_in_max_listed", part.v_in_max, 1.0, " V"),
            ("dropout_listed", part.v_dropout, 1.0, " V"),
            ("i_q_listed", part.i_q, 1e6, " uA"),
            ("f_sw_listed", part.f_sw, 1e-3, " kHz"),
        )
        for name, figure, scale, unit in listed:
            if figure is not None:
                out[name] = f"{figure * scale:.4g}{unit}"
        if part.datasheet:
            out["datasheet"] = part.datasheet
    out["stock"] = part.stock
    out["basic_part"] = part.basic
    plain = generic(part.kind, part.package)
    out["kicad"] = plain or {
        "search": "parts lookup with this mpn gives the installed symbol and footprint"
    }
    return out


def _connections(netlist_text: str) -> dict[str, frozenset[tuple[str, str]]]:
    """A KiCad netlist's nets, each as the set of pins on it."""
    return {
        net.name: frozenset((node.ref, node.pin) for node in net.nodes)
        for net in parse_netlist(netlist_text).nets
    }


def _apply_operation(
    drawn: Project,
    index: Callable[[], LibraryIndex],
    operation: dict[str, Any],
    number: int,
    expected: dict[str, set[tuple[str, str]]],
    values: dict[str, str],
    named: dict[tuple[str, str], str],
) -> dict[str, Any]:
    """Apply one operation, and bring what KiCad should then report up to date."""
    from kairo.kicad.drawn_edit import add_part, reconnect, remove_part

    def text(key: str, required: bool = True) -> str | None:
        value = operation.get(key)
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value:
            raise ToolError(
                f"E_OPERATION: operation {number} needs {key} as text; got {value!r}"
            )
        return value

    kind = operation.get("op")
    if kind == "remove_part":
        ref = cast("str", text("ref"))
        removed = remove_part(drawn, ref)
        for pins in expected.values():
            pins.difference_update({pin for pin in pins if pin[0] == ref})
        values.pop(ref, None)
        for pin in [pin for pin in named if pin[0] == ref]:
            del named[pin]
        return {"op": kind, **asdict(removed)}
    if kind == "reconnect":
        pin = cast("str", text("pin"))
        net = cast("str", text("net"))
        moved = reconnect(drawn, pin, net)
        ref, _, pin_number = pin.rpartition(".")
        for pins in expected.values():
            pins.discard((ref, pin_number))
        expected.setdefault(net, set()).add((ref, pin_number))
        named[(ref, pin_number)] = net
        return {"op": kind, **asdict(moved)}
    if kind == "add_part":
        ref = cast("str", text("ref"))
        pins_given = operation.get("pins")
        open_given = operation.get("no_connect", [])
        if not isinstance(pins_given, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in cast("dict[object, object]", pins_given).items()
        ):
            raise ToolError(
                f"E_OPERATION: operation {number} needs pins as an object of pin "
                "name or number to net name"
            )
        if not isinstance(open_given, list) or not all(
            isinstance(item, str) for item in cast("list[object]", open_given)
        ):
            raise ToolError(
                f"E_OPERATION: operation {number} needs no_connect as a list of pins"
            )
        added = add_part(
            drawn,
            index(),
            ref=ref,
            lib_id=cast("str", text("lib_id")),
            value=cast("str", text("value")),
            footprint=text("footprint", required=False),
            pins=cast("dict[str, str]", pins_given),
            no_connect=cast("list[str]", open_given),
            beside=text("beside", required=False),
            sheet=text("sheet", required=False),
        )
        for pin_number, (net, _) in added.endings.items():
            expected.setdefault(net, set()).add((ref, pin_number))
            named[(ref, pin_number)] = net
        for pin_number in added.open_pins:
            expected[f"(open) {ref}.{pin_number}"] = {(ref, pin_number)}
        values[ref] = cast("str", operation["value"])
        return {"op": kind, **asdict(added)}
    raise ToolError(
        f"E_OPERATION: operation {number} has op {kind!r}; it is add_part, "
        "remove_part or reconnect"
    )


def _connection_problems(
    expected: Mapping[str, set[tuple[str, str]]],
    got: Mapping[str, frozenset[tuple[str, str]]],
) -> list[str]:
    """How KiCad's nets differ from the ones expected, whatever their names."""
    want = {frozenset(pins) for pins in expected.values() if pins}
    have = {pins for pins in got.values() if pins}
    problems: list[str] = []

    def show(pins: frozenset[tuple[str, str]]) -> str:
        some = sorted(pins)[:6]
        more = f" and {len(pins) - 6} more" if len(pins) > 6 else ""
        return ", ".join(f"{ref}.{pin}" for ref, pin in some) + more

    for pins in sorted(want - have, key=sorted)[:5]:
        problems.append(f"KiCad has no net joining exactly: {show(pins)}")
    for pins in sorted(have - want, key=sorted)[:5]:
        problems.append(f"KiCad has a net that was not expected: {show(pins)}")
    return problems


def _values(netlist_text: str) -> dict[str, str]:
    """Each part's value in a KiCad netlist."""
    return {c.ref: c.value for c in parse_netlist(netlist_text).components}


def _erc_counts(result: ErcResult) -> dict[str, int]:
    """How many violations of each kind a rule check found, waived ones aside."""
    counts: dict[str, int] = {}
    for violation in result.violations:
        if not violation.excluded:
            key = f"{violation.severity}:{violation.type}"
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


# A tolerance follows its value after a space or a plus-minus sign, so a
# percentage on its own (an efficiency of 90%) stays a value.
_WITH_TOLERANCE = re.compile(
    r"^(?P<value>\S.*?)(?:\s+(?:\+/-|\u00b1)?|\s*(?:\+/-|\u00b1))\s*"
    r"(?P<tol>[0-9.]+\s*%)$"
)


def _value_and_tolerance(text: str) -> dict[str, Any]:
    """Split ``10k 1%`` or ``3.3V +/-2%`` into a value and its tolerance.

    Text that is a percentage alone, such as an efficiency of ``90%``, is
    a value with no tolerance.
    """
    found = _WITH_TOLERANCE.match(text.strip())
    if found is None or not re.search(r"[0-9]", found.group("value")):
        return {"value": text}
    return {"value": found.group("value"), "tolerance": found.group("tol")}


def _pages(pages: list[int] | int | str | None) -> list[int] | None:
    """Pages as a list, from a list, one number, or text like ``5-7, 9``.

    Raises:
        ToolError: ``E_PAGES_INVALID`` if the text is not page numbers.
    """
    if pages is None or isinstance(pages, list):
        return pages
    if isinstance(pages, int):
        return [pages]
    out: list[int] = []
    for part in pages.replace(" ", "").split(","):
        first, dash, last = part.partition("-")
        if not first.isdigit() or (dash and not last.isdigit()):
            raise ToolError(
                f"E_PAGES_INVALID: pages {pages!r} are not page numbers; give a "
                "list such as [5, 6], one number, or text such as '5-7'"
            )
        out.extend(range(int(first), int(last or first) + 1))
    return out


def _session_file(cache_dir: Path, project_path: Path) -> Path:
    digest = hashlib.sha256(str(project_path).encode("utf-8")).hexdigest()[:24]
    return cache_dir / SESSIONS_FOLDER / f"{digest}.json"


def _asked_file(cache_dir: Path) -> Path:
    return cache_dir / SESSIONS_FOLDER / "asked.json"


def _load_asked(cache_dir: Path) -> dict[str, list[dict[str, Any]]]:
    try:
        body: object = json.loads(_asked_file(cache_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}
    loaded: dict[str, list[dict[str, Any]]] = {}
    for key, value in cast("dict[object, object]", body).items():
        if isinstance(key, str) and isinstance(value, list):
            items: list[dict[str, Any]] = [
                cast("dict[str, Any]", item)
                for item in cast("list[object]", value)
                if isinstance(item, dict)
            ]
            loaded[key] = items
    return loaded


def _save_asked(cache_dir: Path, asked: dict[str, list[dict[str, Any]]]) -> None:
    _write_json_atomically(_asked_file(cache_dir), asked)


def _write_json_atomically(target: Path, data: Any) -> None:
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(
            dir=target.parent, prefix=f".{target.name}.", suffix=".tmp"
        )
        temporary = Path(name)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(encoded)
                stream.flush()
            os.replace(temporary, target)
        except OSError:
            temporary.unlink(missing_ok=True)
    except OSError:
        return
