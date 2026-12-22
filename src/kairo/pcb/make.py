"""A board from a built project in one call: laid out, routed, judged, saved, exported.

Every step a person had to drive by hand on the first boards is here, in
the order that worked, so a caller makes one call and reads one short
summary instead of a DRC report thousands of lines long:

1. Place, pour, stitch and fan out (`kairo.pcb.layout`), with the
   design's net classes reaching every step.
2. Route with the newest Freerouting found, under a Java new enough for
   it (`kairo.pcb.route.find_freerouting`). No router found is said, not
   worked around: the board is still placed and judged.
3. KiCad fills the zones and runs its DRC with the schematic parity check
   and the board's classes and maker's rules.
4. `summarize` folds the verdict into what blocks fabrication (copper,
   holes, unrouted, parity) and what does not (silkscreen), with the
   unrouted connections grouped by net and the bends counted.
5. `save_board` writes the board, its project rules and its places through
   the transaction module; a later call keeps the places, so a re-route
   does not re-place.
6. `export_fab` has KiCad write the Gerbers, drill files, placement and
   BOM, and saves them in the project's ``fab`` folder the same way.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from kairo.ir import Design
from kairo.kicad.cli import KicadCli
from kairo.kicad.transaction import Session, WriteReport
from kairo.library.index import LibraryIndex
from kairo.pcb.autoroute import Settings, kairo_router
from kairo.pcb.evaluate import Evaluation, evaluate, pair_skews
from kairo.pcb.jlcpcb import bill, placement
from kairo.pcb.layout import Laid, lay_out_board
from kairo.pcb.route import find_freerouting, router_for
from kairo.pcb.stages import Score
from kairo.process import run_process

#: DRC findings that stop a board being made, or made to work. Everything
#: else KiCad reports (silkscreen overlaps, text sizes) is cosmetic.
BLOCKING = frozenset(
    {
        "clearance",
        "shorting_items",
        "tracks_crossing",
        "hole_clearance",
        "hole_to_hole",
        "copper_edge_clearance",
        "drill_out_of_range",
        "annular_width",
        "via_diameter",
        "track_width",
        "connection_width",
        "starved_thermal",
        "zones_intersect",
        "malformed_courtyard",
        "invalid_outline",
        "padstack",
        "items_not_allowed",
    }
)
#: Where the places of the last layout are kept, inside the project.
PLACES = "kairo/board_places.json"
#: Where the fabrication files go, inside the project.
FAB = "fab"
#: A DRC item that belongs to a footprint: ``Pad A1 [GND] of J5``.
_OWNER = re.compile(r"\bpad\b.* of ([A-Z]+[0-9]+)\b", re.IGNORECASE)
#: The most passes the second routing stage runs.
REJOIN_PASSES = 2
#: Router passes in the quick route that judges a placement: enough to
#: show which places route and which do not, at a fraction of a full
#: routing's time. Kairo's own choice.
QUICK_PASSES = 5
#: The most placements judged before routing.
PLACEMENTS = 4
#: Unrouted nets listed in a summary; the rest are counted.
LISTED = 12
#: The router configurations a portfolio tries, in this order: the
#: router's defaults, a layer change at half and at twice its price (cheap
#: where one side is crowded, dear where vias take the room), and no
#: preferred direction on any layer. The first ``tries`` of them run, all
#: on the first one's places, and `Score` picks the winner. On the 112 dev
#: boards (2026-12-11, `compare.py --best`) this is the order that helps
#: most at each step, unmade connections 845, 773, 739, 721; a fifth and
#: sixth (`present_growth=2`, `greed=1.6`) took them only to 705.
PORTFOLIO: tuple[Settings, ...] = (
    Settings(),
    Settings(via_cost=4.0),
    Settings(via_cost=16.0),
    Settings(wrong_way=1.0),
)


@dataclass(frozen=True, slots=True)
class Made:
    """A board made and judged.

    Attributes:
        laid: The board and KiCad's verdict.
        evaluation: Its copper's length, vias and bends.
        router: The router used, or why none was.
        log: The router's output, if it ran.
        pairs: Each signal pair's measured skew (`pair_skews`).
        tried: Each configuration a portfolio tried, as its `Score`, in
            the order tried; empty when only one ran.
        placed: Each placement tried, as its quick route's `Score` (the
            index is the placement's salt); empty when only one was made.
    """

    laid: Laid
    evaluation: Evaluation
    router: str
    log: str = ""
    pairs: dict[str, dict[str, object]] = field(
        default_factory=dict[str, dict[str, object]]
    )
    tried: list[dict[str, float]] = field(default_factory=list[dict[str, float]])
    placed: list[dict[str, float]] = field(default_factory=list[dict[str, float]])


def make_board(
    design: Design,
    project: Path,
    index: LibraryIndex,
    cli: KicadCli,
    tools: Path | None,
    *,
    passes: int = 30,
    effort: float = 1.0,
    places: Mapping[str, tuple[float, float, float]] | None = None,
    engine: str = "kairo",
    tries: int = 1,
    placements: int = 1,
) -> Made:
    """Lay out, route and judge a built project's board.

    Args:
        design: The design, with its ``board``.
        project: The built project's folder.
        index: The library index.
        cli: kicad-cli.
        tools: The folder holding Freerouting and its Java, if any.
        passes: The most router passes.
        effort: A multiplier on the placer's moves.
        places: Places to keep from an earlier layout.
        engine: ``kairo`` (Kairo's own router, `kairo.pcb.autoroute`,
            which needs no tools folder) or ``freerouting``. Kairo's
            measured better on the BMS (docs/router-log.md): judged
            with its classes, no blocking DRC finding and 3 connections
            unmade; at the Default clearance, against Freerouting's 14
            clearance faults and 24 unmade.
        tries: How many of the `PORTFOLIO` configurations Kairo's router
            tries, each a whole layout judged by KiCad; the best by
            `Score` is kept. Freerouting runs once whatever this is.
        placements: How many placements Kairo's router judges first, each
            by a quick route of `QUICK_PASSES` passes and its `Score`;
            the full routing then runs on the best. Needs ``places``
            unset.

    Returns:
        The board, its verdict and its measures.

    Raises:
        ValueError: If ``tries`` is not between 1 and the portfolio's size,
            or ``placements`` not between 1 and `PLACEMENTS` or given
            with ``places``.
    """
    if engine == "kairo":
        if not 1 <= tries <= len(PORTFOLIO):
            raise ValueError(f"tries must be 1 to {len(PORTFOLIO)}, not {tries}")
        if not 1 <= placements <= PLACEMENTS:
            raise ValueError(f"placements must be 1 to {PLACEMENTS}, not {placements}")
        if placements > 1 and places is not None:
            raise ValueError("placements makes places afresh: leave places unset")
        placed: list[Score] = []
        if placements > 1:
            quick = replace(PORTFOLIO[0], iterations=min(passes, QUICK_PASSES))
            trials = [
                _made(
                    design,
                    _lay_out_with(
                        design,
                        project,
                        index,
                        cli,
                        quick,
                        effort=effort,
                        places=None,
                        salt=salt,
                    ),
                )
                for salt in range(placements)
            ]
            placed = [score(m, salt) for salt, m in enumerate(trials)]
            places = trials[min(placed).index].laid.places
        made: list[Made] = []
        for base in PORTFOLIO[:tries]:
            laid = _lay_out_with(
                design,
                project,
                index,
                cli,
                replace(base, iterations=passes),
                effort=effort,
                # Every try routes the first one's places: the routers are
                # compared on one board, and placing again costs time.
                places=made[0].laid.places if made else places,
            )
            made.append(_made(design, laid))
        quicks = [asdict(s) for s in placed]
        if len(made) == 1:
            return replace(made[0], placed=quicks)
        scores = [score(m, k) for k, m in enumerate(made)]
        return replace(
            made[min(scores).index], tried=[asdict(s) for s in scores], placed=quicks
        )
    tool = find_freerouting(tools, passes=passes) if tools is not None else None
    # The second stage only joins what the fill and stitching left apart;
    # on the BMS 20 passes of it took an hour for 9 of 45 connections, and
    # given the islands as copper its first pass did all five passes did.
    again = (
        find_freerouting(tools, passes=min(passes, REJOIN_PASSES))
        if tools is not None
        else None
    )
    router = rejoin = None
    used = "none: no Freerouting jar with Java 25 or newer in the tools folder"
    with tempfile.TemporaryDirectory(prefix="kairo-make-") as scratch:
        log = Path(scratch) / "freerouting.log"
        if tool is not None:
            router = router_for(tool, index, design.design, log=log)
            used = f"{tool.jar.name} on {Path(tool.java).parent.parent.name}"
        if again is not None:
            rejoin = router_for(
                again,
                index,
                design.design,
                log=log.with_name("rejoin.log"),
                areas=True,
            )
        laid = lay_out_board(
            design,
            project,
            index,
            cli,
            effort=effort,
            places=places,
            router=router,
            rejoin=rejoin,
        )
        text = "".join(
            path.read_text(encoding="utf-8")
            for path in (log, log.with_name("rejoin.log"))
            if path.is_file()
        )
    return Made(laid, evaluate(laid.text), used, text, pairs=_pair_skews(design, laid))


def _made(design: Design, laid: Laid) -> Made:
    """A layout by Kairo's router, measured."""
    return Made(
        laid, evaluate(laid.text), "Kairo's own router", pairs=_pair_skews(design, laid)
    )


def _lay_out_with(
    design: Design,
    project: Path,
    index: LibraryIndex,
    cli: KicadCli,
    tune: Settings,
    *,
    effort: float,
    places: Mapping[str, tuple[float, float, float]] | None,
    salt: int = 0,
) -> Laid:
    """One whole layout with Kairo's router at these settings."""
    return lay_out_board(
        design,
        project,
        index,
        cli,
        effort=effort,
        places=places,
        salt=salt,
        router=kairo_router(index, settings=tune),
        rejoin=kairo_router(index, settings=tune, stage="join"),
        guide=lambda net, layers, along, roomy: kairo_router(
            index, settings=tune, only={net}, layers=layers, along=along, roomy=roomy
        ),
        # A mend routes a few nets: they settle in a few rounds.
        mend=lambda nets: kairo_router(
            index,
            settings=replace(tune, iterations=min(tune.iterations, MEND_PASSES)),
            stage="join",
            only=nets,
        ),
    )


def score(made: Made, index: int) -> Score:
    """A made board's standing in a portfolio (`kairo.pcb.stages.Score`).

    Args:
        made: The board.
        index: Its configuration's place in the order tried.

    Returns:
        Its score: the errors are KiCad's findings of a blocking kind.
    """
    laid = made.laid
    return Score(
        laid.unconnected,
        sum(n for kind, n in laid.violations.items() if kind in BLOCKING),
        made.evaluation.vias,
        round(made.evaluation.length, 3),
        index,
    )


def _pair_skews(design: Design, laid: Laid) -> dict[str, dict[str, object]]:
    """The design's signal pairs as the board's copper has them."""
    if design.board is None:
        return {}
    return pair_skews(
        laid.text,
        {
            f"{p.positive}/{p.negative}": (
                p.positive,
                p.negative,
                p.max_skew.value if p.max_skew is not None else None,
            )
            for p in design.board.pairs
        },
    )


def summarize(made: Made) -> dict[str, Any]:
    """What a person needs from a made board, in a few lines.

    Args:
        made: The board made.

    Returns:
        ``ready`` (nothing blocks fabrication), the blocking findings by
        kind with up to three examples each, the cosmetic ones counted,
        findings inside one footprint's own land pattern (kept as the
        maker drew it), the unrouted connections by net, the wide nets
        drawn narrower than their class (for a current check), signal
        pairs with their verdicts, the router's own last word, and the
        copper's measures, and each configuration a portfolio tried with
        its score. A pair over its limit keeps the board from ready, and
        so does one that could not be measured.
    """
    laid = made.laid
    report: dict[str, Any] = dict(laid.report)
    blocking: dict[str, dict[str, Any]] = {}
    own: dict[str, dict[str, Any]] = {}
    cosmetic: Counter[str] = Counter()
    for v in report.get("violations", []):
        kind = str(v["type"])
        if kind not in BLOCKING:
            cosmetic[kind] += 1
            continue
        # Between two pads of one footprint: the maker's land pattern as
        # drawn, which the board keeps; listed, not blocking.
        refs = {
            m.group(1)
            for i in v.get("items", [])
            if (m := _OWNER.search(str(i["description"])))
        }
        whole = all(_OWNER.search(str(i["description"])) for i in v.get("items", []))
        sort = own if whole and len(refs) == 1 else blocking
        entry = sort.setdefault(kind, {"count": 0, "examples": []})
        entry["count"] += 1
        if len(entry["examples"]) < 3:
            entry["examples"].append(
                " | ".join(str(i["description"]) for i in v.get("items", []))
            )
    by_net: Counter[str] = Counter()
    for v in report.get("unconnected_items", []):
        found = re.search(r"\[([^\]]+)\]", str(v["items"][0]["description"]))
        by_net[found.group(1) if found else "?"] += 1
    ev = made.evaluation
    router_said = [
        line.split("INFO", 1)[-1].strip()
        for line in made.log.splitlines()
        if "stage completed" in line or "Skipping optimization" in line
    ]
    open_pairs = [
        name
        for name, pair in made.pairs.items()
        if pair["verdict"] == "fail" or pair["skew"] is None
    ]
    return {
        "ready": (
            not blocking
            and laid.unconnected == 0
            and not laid.parity
            and not open_pairs
        ),
        "blocking": blocking,
        "land_pattern": own,
        "unconnected": {
            "total": laid.unconnected,
            "by_net": dict(by_net.most_common(LISTED)),
        },
        "parity": laid.parity,
        "cosmetic": dict(cosmetic.most_common()),
        "fanout_left": laid.fanned_out[:LISTED],
        **({"escape": laid.escaped} if laid.escaped else {}),
        "placement": laid.placement,
        "spacing_unchecked": {
            "count": len(laid.unstated),
            "nets": laid.unstated[:LISTED],
        },
        "narrowed": {
            net: {**entry, **laid.current.get(net, {})}
            for net, entry in sorted(
                laid.narrowed.items(), key=lambda kv: -kv[1]["longest"]
            )[:LISTED]
        },
        "detours": dict(list(laid.detours.items())[:LISTED]),
        "blocks": laid.blocks[:LISTED],
        "mended": laid.mended,
        "current_fails": sorted(
            net for net, c in laid.current.items() if c.get("verdict") == "fail"
        ),
        "pairs": made.pairs,
        "router": made.router,
        "router_said": router_said[-2:],
        "copper": {
            "track_mm": ev.length,
            "vias": ev.vias,
            "bends": ev.bends,
            "bends_per_m": ev.bends_per_m,
        },
        **({"heat_copper": laid.heat} if laid.heat else {}),
        **(
            {"decouplers": laid.prelaid["decouple"]["joined"]}
            if laid.prelaid.get("decouple", {}).get("joined")
            else {}
        ),
        **({"board_fill": laid.fill} if laid.fill else {}),
        **({"portfolio": made.tried} if made.tried else {}),
        **({"placements": made.placed} if made.placed else {}),
    }


#: The summary's findings a model is to act on, in the order the go steps
#: give (`kairo.protocol`); a test holds the steps to naming each.
ACTED_ON = (
    "blocking",
    "blocks",
    "unconnected",
    "next",
    "current_fails",
    "pairs",
    "detours",
    "spacing_unchecked",
)

#: The most router passes for mending one missing connection.
MEND_PASSES = 10

#: Few enough unrouted connections to name each net to route first.
FEW = 10
#: At or under this share of the board's area spanned by its parts, in
#: percent, a ready board's next step suggests a smaller one. Kairo's own
#: line: half the board empty is room a designer would not pay for.
SPARSE = 50.0


def next_step(summary: Mapping[str, Any], design: Design) -> str:
    """What to do about a made board, from its summary and its design.

    Args:
        summary: What `summarize` gave.
        design: The design the board was made from.

    Returns:
        One instruction, naming the design field to change where one is to
        blame.
    """
    if summary["ready"]:
        fill = summary.get("board_fill", {})
        if fill and fill["span_share"] <= SPARSE:
            w, h = fill["smallest_mm"]
            return (
                "Nothing blocks fabrication; the fab folder holds the files. The "
                f"parts span {fill['span_share']:g}% of the board: one about {w} by "
                f"{h} mm would hold them (board.width and board.height, then "
                "replace_places), if the enclosure allows."
            )
        return "Nothing blocks fabrication; the fab folder holds the files."
    if summary["blocking"]:
        return (
            "Fix the blocking kinds first: a clearance or hole finding near "
            "one part usually means a side or edge to change in the design; "
            "then call again (the places are kept)."
        )
    by_net: Mapping[str, int] = summary["unconnected"]["by_net"]
    strays: Sequence[Mapping[str, str]] = summary.get("blocks", [])
    if by_net and strays:
        return (
            f"{len(strays)} part(s) serve only an IC of another block, so they "
            "are placed away from its pins and their tracks cross the board "
            f"({', '.join(s['part'] for s in strays)}): follow each one's fix "
            "in blocks (move it into its IC's block in the design's blocks, "
            "unless it must sit where it is), then call again with "
            "replace_places."
        )
    if by_net:
        board = design.board
        poured: set[str] = {p.net for p in board.pours} if board is not None else set()
        on_pours = sum(
            n for net, n in by_net.items() if net.rsplit("/", 1)[-1] in poured
        )
        if on_pours * 2 >= sum(by_net.values()):
            return (
                "Most unrouted connections are on poured nets: the pours are "
                "split into pieces no track can reach. Pour each net only "
                "over the blocks its current flows through (board.pours "
                "blocks), let its small pads take tracks, and call again "
                "with replace_places."
            )
        if sum(by_net.values()) <= FEW:
            return (
                f"A few connections are left ({', '.join(sorted(by_net))}): "
                "name their nets in board.routes, hardest first, with a layer "
                "where one is clear, so they are routed before the rest as "
                "by hand, and call again keeping the places; if they still "
                "fail, give the crowded blocks more room (board.sides)."
            )
        return (
            "Connections are left unrouted: give the crowded blocks more "
            "room (board.sides, or a larger board) and call again with "
            "replace_places; more passes rarely help once a run levels off."
        )
    if summary.get("parity"):
        return "Schematic parity differs: rebuild the project, then call again."
    return (
        "A signal pair is over its limit or could not be measured (see "
        "pairs): place the pair's parts so both nets run the same way, name "
        "both nets in board.routes, and call again with replace_places."
    )


def save_board(session: Session, design: Design, made: Made) -> WriteReport:
    """Write the board, its project rules and its places into the project.

    Args:
        session: The project's transaction session.
        design: The design.
        made: The board made.

    Returns:
        The transaction's report.
    """
    files = {
        f"{design.design}.kicad_pcb": made.laid.text,
        PLACES: json.dumps(made.laid.places, indent=1) + "\n",
    }
    if made.laid.project:
        files[f"{design.design}.kicad_pro"] = made.laid.project
    if made.laid.pair_rules:
        files[f"{design.design}.kicad_dru"] = made.laid.pair_rules
    for name in files:
        if (session.folder / name).is_file():
            session.read(name)
    return session.write(files)


def kept_places(project: Path) -> dict[str, tuple[float, float, float]] | None:
    """The places a previous `save_board` kept, if any."""
    path = project / PLACES
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return {ref: (float(x), float(y), float(t)) for ref, (x, y, t) in data.items()}


def export_fab(
    session: Session,
    design: Design,
    cli: KicadCli,
    lcsc_for: Callable[[str], str | None] = lambda _: None,
) -> tuple[WriteReport, list[str], list[str]]:
    """Have KiCad write the fabrication files, and save them in ``fab``.

    Gerbers with the X2 attributes and a netlist, Excellon drill files in
    mm with plated and unplated holes apart, a placement file in mm (CSV)
    and the schematic's BOM (CSV), and the same placement and BOM in
    JLCPCB's columns (`kairo.pcb.jlcpcb`). KiCad writes them in a scratch
    copy of the project; they reach the project through the transaction
    like every other file.

    Args:
        session: The project's transaction session.
        design: The design.
        cli: kicad-cli.
        lcsc_for: The LCSC number for a maker's part number, or ``None``.

    Returns:
        The transaction's report, the names of the files written, and the
        parts JLCPCB's BOM has no LCSC number for, a line each.
    """
    project = session.folder
    with tempfile.TemporaryDirectory(prefix="kairo-fab-") as scratch:
        copy = Path(scratch) / "p"
        shutil.copytree(project, copy, ignore=shutil.ignore_patterns("kairo", "*.lck"))
        out = Path(scratch) / "out"
        out.mkdir()
        board = str(copy / f"{design.design}.kicad_pcb")
        sheet = str(copy / f"{design.design}.kicad_sch")
        steps = [
            ["pcb", "export", "gerbers", "-o", f"{out}/", board],
            ["pcb", "export", "drill", "-o", f"{out}/", "--excellon-separate-th",
             "-u", "mm", board],
            ["pcb", "export", "pos", "--format", "csv", "--units", "mm",
             "-o", str(out / f"{design.design}-pos.csv"), board],
            ["sch", "export", "bom", "-o", str(out / f"{design.design}-bom.csv"),
             sheet],
        ]  # fmt: skip
        for step in steps:
            run_process([*cli.command, *step], timeout_s=300)
        files = {
            f"{FAB}/{path.name}": path.read_bytes().decode("utf-8")
            for path in sorted(out.iterdir())
            if path.is_file()
        }
    mpn_of = {
        ref: str(part.params["mpn"])
        for ref, part in design.components.items()
        if isinstance(part.params.get("mpn"), str)
    }
    jlc_bom, unsourced = bill(files[f"{FAB}/{design.design}-bom.csv"], mpn_of, lcsc_for)
    files[f"{FAB}/{design.design}-jlcpcb-bom.csv"] = jlc_bom
    files[f"{FAB}/{design.design}-jlcpcb-cpl.csv"] = placement(
        files[f"{FAB}/{design.design}-pos.csv"]
    )
    for name in files:
        if (project / name).is_file():
            session.read(name)
    return session.write(files), sorted(files), unsourced
