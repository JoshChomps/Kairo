"""Take a design from description to a checked KiCad project on disk.

The verifier's layers run in order, and a layer that finds an error stops
the build there, so what comes back is a root cause:

- **L1** ground every symbol, footprint and pin in the installed
  libraries;
- **L2** check the circuit's structure, draw the schematic, and check the
  drawing can be read;
- **L0** write the files and read the schematic back;
- **L3** have KiCad export the written schematic's netlist and compare it
  with the design;
- **L4** have KiCad run its rule check.

L0 comes after L2 only because there is no file to read back until the
drawing exists. A project that fails a check is put back as it was.

The sheet is drawn for a person: a net's pins are joined by wires, and a
net is named instead only where a wire would run too far. Should KiCad not
read that drawing as the design, it is drawn again with a name on every pin,
which no wire can get wrong, and a warning says so.

KiCad is the referee for L3 and L4; if it cannot be run, the build is not
a pass.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from kairo import progress
from kairo.ir import Design
from kairo.kicad.cli import (
    LIBRARY_FINDINGS,
    ErcResult,
    ErcStatus,
    KicadCli,
    NetlistStatus,
    missing_library_tables,
)
from kairo.kicad.formats import SCHEMATIC, check_format
from kairo.kicad.netlist import NetlistFormatError, parse_netlist
from kairo.kicad.project import parse_project
from kairo.kicad.project_writer import write_project
from kairo.kicad.schematic_writer import Style, WriterError, write_schematic
from kairo.kicad.sexpr import parse
from kairo.kicad.transaction import FileChange, Session
from kairo.library.grounding import Grounded, GroundingError, ground
from kairo.library.index import LibraryIndex
from kairo.spice.registry import ModelRegistry
from kairo.verify.equivalence import compare_netlist
from kairo.verify.findings import Finding, Where
from kairo.verify.layout import check_layout
from kairo.verify.report import Report, make_report
from kairo.verify.structure import StructureRules, check_structure

#: Where builds before 2026-12-22 put a second drawing, for a person.
OLD_WIRED_FOLDER = "wired"


@dataclass(frozen=True, slots=True)
class BuildResult:
    """How a build came out.

    Attributes:
        passed: True only if every layer ran and found no error.
        report: What each layer found.
        files: The files written and kept; empty when the build failed.
        erc: KiCad's rule check result, if that layer was reached.
        changes: What the write did to each file.
    """

    passed: bool
    report: Report
    files: tuple[Path, ...] = ()
    erc: ErcResult | None = field(default=None)
    changes: tuple[FileChange, ...] = ()

    @property
    def findings(self) -> tuple[Finding, ...]:
        """Every finding, by layer."""
        return self.report.findings


def build_project(
    design: Design,
    folder: Path,
    index: LibraryIndex,
    cli: KicadCli,
    *,
    session: Session | None = None,
    rules: StructureRules | None = None,
    extra: Mapping[str, str] | None = None,
    models: ModelRegistry | None = None,
) -> BuildResult:
    """Write a KiCad project for a design and check it, layer by layer.

    Args:
        design: The design.
        folder: The folder for the project.
        index: The library index to ground the design in.
        cli: The kicad-cli to check the result with.
        session: The session on the folder to write through; a new one is
            used if none is given, which refuses to replace any file
            already there.
        rules: Which optional structure rules are on.
        extra: Other files to write with the project, by name within the
            folder, kept or put back together with it.
        models: The models folder, for KiCad's simulation fields on each
            part with a registered model.

    Returns:
        Whether it passed, the report, and the files kept.

    Raises:
        TransactionError: If the files cannot be written, for example
            because the project already exists and this session has not
            read it.
    """
    findings: list[Finding] = []
    reached: list[str] = ["L1"]

    def failed(erc: ErcResult | None = None) -> BuildResult:
        return BuildResult(False, make_report(findings, reached), erc=erc)

    progress.stage("checking every part and pin against the libraries")
    try:
        grounded = ground(design, index)
    except GroundingError as exc:
        findings += exc.findings
        return failed()

    reached.append("L2")
    progress.stage("checking the structure and drawing the sheet")
    findings += check_structure(grounded, rules)
    if _has_error(findings):
        return failed()
    share = Path(cli.command[0]).parent.parent / "share" / "kicad"
    template = share / "template" / "kicad.kicad_pro"
    try:
        project = parse_project(template.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as exc:
        reached.append("L0")
        findings.append(
            Finding(
                "L0",
                "E_KICAD_TEMPLATE_UNAVAILABLE",
                "error",
                f"KiCad's new-project file {template} could not be used: {exc}",
            )
        )
        return failed()
    project.data.setdefault("meta", {})["filename"] = f"{design.design}.kicad_pro"

    names = (f"{design.design}.kicad_pro", f"{design.design}.kicad_sch")
    session = session or Session(folder)
    sound, before = list(findings), list(reached)
    styles: tuple[Style, ...] = ("wired",) if design.sheets else ("wired", "labels")
    refused = ""
    erc: ErcResult | None = None
    for style in styles:
        findings[:], reached[:] = sound, before
        try:
            drawn = draw(grounded, index, models, style)
        except WriterError as exc:
            findings.append(Finding("L2", "E_CANNOT_DRAW", "error", str(exc)))
            refused = f"it could not be drawn: {exc}"
            continue
        findings += drawn.findings
        if _has_error(findings):
            refused = next(f.message for f in findings if f.severity == "error")
            continue
        ran: list[ErcResult] = []
        report = session.write(
            {
                names[0]: project.to_text(),
                names[1]: drawn.text,
                **drawn.sheets,
                **(extra or {}),
            },
            partial(_check, grounded, drawn, cli, names[1], reached, ran),
        )
        erc = ran[0] if ran else None
        if report.written:
            if refused:
                findings.append(_labelled_note(refused))
            if (folder / OLD_WIRED_FOLDER / names[1]).is_file():
                findings.append(_old_drawing_note())
            return BuildResult(
                True,
                make_report(findings, reached),
                files=tuple(change.path for change in report.changes),
                erc=erc,
                changes=report.changes,
            )
        problems = [p for p in report.problems if isinstance(p, Finding)]
        findings += problems
        refused = problems[0].message if problems else "KiCad did not pass it"
    return failed(erc)


@dataclass(frozen=True, slots=True)
class Drawn:
    """A design as drawn: its root sheet, any others, and what they hold.

    Attributes:
        text: The root sheet's text.
        sheets: Each other file's text by name; none for a one-sheet design.
        net_names: The name KiCad's netlist gives each of the design's nets.
        findings: What the writer and the layout check found.
    """

    text: str
    sheets: Mapping[str, str]
    net_names: Mapping[str, str]
    findings: tuple[Finding, ...]


def draw(
    grounded: Grounded,
    index: LibraryIndex,
    models: ModelRegistry | None,
    style: Style,
) -> Drawn:
    """Draw a design, on the sheets it names or on one, and check the layout.

    Args:
        grounded: The design, grounded.
        index: The library index it was grounded against.
        models: The models folder, as for `write_schematic`.
        style: How the sheets are drawn.

    Returns:
        The drawing.

    Raises:
        WriterError: If a sheet cannot be drawn.
    """
    if grounded.design.sheets:
        project = write_project(grounded, index, models=models, style=style)
        return Drawn(
            project.files[project.root],
            {n: text for n, text in project.files.items() if n != project.root},
            project.net_names,
            (
                *project.findings,
                *(f for s in project.sheets.values() for f in check_layout(s.drawing)),
            ),
        )
    written = write_schematic(grounded, index, models=models, style=style)
    return Drawn(
        written.text,
        {},
        written.net_names,
        (*written.findings, *check_layout(written.drawing)),
    )


def style_of(schematic: str) -> Style:
    """How Kairo drew a sheet, by its text: only a wired one frames its blocks."""
    return "wired" if re.search(r"^\t\(rectangle", schematic, re.M) else "labels"


def _check(
    grounded: Grounded,
    drawn: Drawn,
    cli: KicadCli,
    name_of_root: str,
    reached: list[str],
    ran: list[ErcResult],
    project_folder: Path,
) -> list[Finding]:
    """Read the files back and have KiCad judge them, stopping at the first fault.

    ``reached`` and ``ran`` are added to: the layers run, and KiCad's rule
    check if it came to that.
    """
    sheet = project_folder / name_of_root
    reached.append("L0")
    # What is on disk must read back as the schematics written.
    for name, expected in {name_of_root: drawn.text, **drawn.sheets}.items():
        path = project_folder / name
        try:
            on_disk = path.read_bytes().decode("utf-8")
            check_format(parse(on_disk), SCHEMATIC)
        except (OSError, ValueError) as exc:
            return [Finding("L0", "E_FILE_UNREADABLE", "error", f"{name}: {exc}")]
        if on_disk != expected:
            return [
                Finding(
                    "L0",
                    "E_FILE_DIFFERS",
                    "error",
                    f"{name} on disk is not what was written",
                )
            ]
    reached.append("L3")
    progress.stage("comparing KiCad's netlist with the design")
    exported = cli.export_netlist(sheet)
    if exported.status is not NetlistStatus.OK or exported.text is None:
        return [
            Finding(
                "L3",
                "E_NETLIST_UNAVAILABLE",
                "error",
                f"KiCad could not export the netlist: {exported.reason}",
            )
        ]
    try:
        netlist = parse_netlist(exported.text)
    except NetlistFormatError as exc:
        return [
            Finding("L3", "E_NETLIST_MALFORMED", "error", f"KiCad's netlist: {exc}")
        ]
    differences = compare_netlist(grounded, drawn.net_names, netlist)
    if differences:
        return differences
    reached.append("L4")
    progress.stage("running KiCad's rule check")
    erc = cli.run_erc(sheet)
    ran.append(erc)
    return [] if erc.status is ErcStatus.CLEAN else _erc_findings(erc)


def _labelled_note(why: str) -> Finding:
    return Finding(
        "L2",
        "W_DRAWN_WITH_LABELS",
        "warning",
        f"the sheet is drawn with a name on every pin, not with wires: {why}",
    )


def _old_drawing_note() -> Finding:
    return Finding(
        "L2",
        "W_OLD_WIRED_DRAWING",
        "warning",
        f"the project's own sheet is drawn with wires now; the {OLD_WIRED_FOLDER} "
        "folder is an earlier build's and is not kept up to date",
    )


def verify_project(
    design: Design,
    folder: Path,
    index: LibraryIndex,
    cli: KicadCli,
    *,
    models: ModelRegistry | None = None,
) -> Report:
    """Check a project on disk against its design, writing nothing.

    The design is grounded and its structure checked; the schematic file
    is read; KiCad's netlist of it is compared with the design; and
    KiCad's rule check is run. A file that differs from what Kairo would
    write (because it was edited in KiCad) is reported as a warning, and
    the checks go on against the file as it is.

    Args:
        design: The design the project was built from.
        folder: The project folder.
        index: The library index.
        cli: The kicad-cli to check with.
        models: The models folder the project was built with.

    Returns:
        The report.
    """
    findings: list[Finding] = []
    reached = ["L1"]
    try:
        grounded = ground(design, index)
    except GroundingError as exc:
        return make_report(list(exc.findings), reached)
    reached.append("L2")
    findings += check_structure(grounded)
    try:
        drawn = draw(grounded, index, models, "wired")
    except WriterError as exc:
        findings.append(Finding("L2", "E_CANNOT_DRAW", "error", str(exc)))
        return make_report(findings, reached)
    if _has_error(findings):
        return make_report(findings, reached)
    sheet = folder / f"{design.design}.kicad_sch"
    reached.append("L0")
    try:
        on_disk = sheet.read_bytes().decode("utf-8")
        check_format(parse(on_disk), SCHEMATIC)
    except (OSError, ValueError) as exc:
        findings.append(
            Finding("L0", "E_FILE_UNREADABLE", "error", f"{sheet.name}: {exc}")
        )
        return make_report(findings, reached)
    if style_of(on_disk) == "labels" and not design.sheets:
        drawn = draw(grounded, index, models, "labels")
    if on_disk != drawn.text:
        findings.append(
            Finding(
                "L0",
                "W_FILE_EDITED",
                "warning",
                f"{sheet.name} is not as Kairo would write it; it has been "
                "edited since. The checks below are on the file as it is.",
            )
        )
    reached.append("L3")
    exported = cli.export_netlist(sheet)
    if exported.status is not NetlistStatus.OK or exported.text is None:
        findings.append(
            Finding(
                "L3",
                "E_NETLIST_UNAVAILABLE",
                "error",
                f"KiCad could not export the netlist: {exported.reason}",
            )
        )
        return make_report(findings, reached)
    try:
        netlist = parse_netlist(exported.text)
    except NetlistFormatError as exc:
        findings.append(
            Finding("L3", "E_NETLIST_MALFORMED", "error", f"KiCad's netlist: {exc}")
        )
        return make_report(findings, reached)
    differences = compare_netlist(grounded, drawn.net_names, netlist)
    findings += differences
    if differences:
        return make_report(findings, reached)
    reached.append("L4")
    erc = cli.run_erc(sheet)
    if erc.status is not ErcStatus.CLEAN:
        findings += _erc_findings(erc)
    return make_report(findings, reached)


def _has_error(findings: list[Finding]) -> bool:
    return any(finding.severity == "error" for finding in findings)


def _erc_findings(erc: ErcResult) -> list[Finding]:
    """KiCad's rule check as findings; a check that did not run is one too.

    Every finding is an error here, warnings included: there is no way
    yet to waive one with a reason, and passing a design with unread
    warnings would waive them silently.
    """
    if erc.status in (ErcStatus.UNAVAILABLE, ErcStatus.MALFORMED):
        return [
            Finding(
                "L4",
                "E_ERC_UNAVAILABLE"
                if erc.status is ErcStatus.UNAVAILABLE
                else "E_ERC_MALFORMED",
                "error",
                f"KiCad's rule check gave no usable result: {erc.reason}",
            )
        ]
    findings: list[Finding] = []
    tables = missing_library_tables(erc.violations)
    if tables:
        findings.append(
            Finding(
                "L4",
                "E_KICAD_LIBRARY_TABLE",
                "error",
                "KiCad's rule check could not find the parts' libraries in "
                "its library tables; this is KiCad's setup, not the design",
                Where(),
                tables,
            )
        )
    for violation in erc.violations:
        if violation.excluded or violation.severity == "ignored":
            continue
        kind = "library" if violation.type in LIBRARY_FINDINGS else "design"
        items = "; ".join(item.description for item in violation.items)
        findings.append(
            Finding(
                "L4",
                f"ERC_{violation.type}",
                "error",
                f"KiCad's rule check ({violation.severity}, a {kind} finding): "
                f"{violation.description}: {items}",
                Where(),
            )
        )
    return findings
