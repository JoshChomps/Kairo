"""Recreate real boards: take their netlists, place and route them, compare.

    uv run python -I evals/corpus/recreate.py CORPUS_FOLDER --set dev [--arm NAME ...]

Each board is taken from the corpus as read (`read_all.py`) and made again
three ways, with the router's own settings and its exact audit:

- ``human``: the board's own numbers, for the same nets.
- ``route``: the human's placement, its tracks taken up, routed by Kairo.
- ``place``: Kairo's placement and routing, from the netlist alone.

What the placer is told is what a designer would tell it: the board's box,
the routing classes, and which connectors stand on which edge (read from
where the human put them). It is not told about mounting holes, the shape
of the outline, enclosures or which side a part goes on, so the board it
faces is both freer and more cramped than the human's, and a two-sided
board may not fit. Nets the human poured are not routed by anyone: a
board's own track length and via count are given for the other nets only.

A line goes to ``RUN.jsonl`` under CORPUS_FOLDER/recreate for each board and
arm, and a board already done is not done again.
"""

# import_board lives beside the routing scripts, where pyright does not
# look from here, so what it gives is untyped.
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import argparse
import gzip
import json
import math
import random
import sys
import time
import traceback
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "routing"))

from boards import (  # type: ignore[import-not-found]  # noqa: E402
    Board,
    Part,
    board_from_json,
    role_of_part,
    roles_of_nets,
)
from import_board import (  # type: ignore[import-not-found]  # noqa: E402
    _box,
    classes_of,
)

from kairo.pcb.autoroute import RouteCase, Settings, audit, route_case  # noqa: E402
from kairo.pcb.autoroute.grid import (  # noqa: E402
    _Shape,  # pyright: ignore[reportPrivateUsage]
)
from kairo.pcb.evaluate import measure  # noqa: E402
from kairo.pcb.geometry import rotate  # noqa: E402
from kairo.pcb.place import Item, Outline, PlacementError, place  # noqa: E402

Places = dict[str, tuple[float, float, float]]

#: Roles that are copper to connect; a hole or a logo is not placed.
_SKIP_ROLES = frozenset({"hole", "fiducial", "art"})
#: A connector this near the board's edge stood there on purpose, in mm.
EDGE_REACH = 3.0
#: As `kairo.pcb.layout`: pours and planes count less in the wirelength.
POUR_WEIGHT = 0.3
PLANE_WEIGHT = 0.05
#: The placer's board clearance, from `kairo.pcb.layout`'s default use.
CLEARANCE = 0.5


def poured(board: Board) -> tuple[set[str], set[str]]:
    """The nets the human poured, and the layers that are one net's plane."""
    nets: set[str] = set()
    by_layer: dict[str, set[str]] = defaultdict(set)
    for net, layers in board.zones:
        if not net:
            continue
        nets.add(net)
        for layer in layers:
            by_layer[layer].add(net)
    inner = {
        layer
        for layer, on in by_layer.items()
        if len(on) == 1 and layer.startswith("In")
    }
    return nets, inner


def placeable(board: Board) -> list[Part]:
    """The parts with a net to connect, each under one reference."""
    parts: list[Part] = []
    seen: dict[str, int] = {}
    for part in board.parts:
        if role_of_part(part) in _SKIP_ROLES or not any(p.net for p in part.pads):
            continue
        count = seen.get(part.ref, 0)
        seen[part.ref] = count + 1
        if count:
            part.ref = f"{part.ref}#{count}"
        parts.append(part)
    return parts


def outline_of(part: Part) -> Outline:
    """A footprint's room and pads, as the board file holds them."""
    pads = tuple((p.number, p.lx, p.ly) for p in part.pads)
    sizes = tuple((p.w, p.h) for p in part.pads)
    layers = tuple("all" if p.layer == "*" else p.layer for p in part.pads)
    edges: list[tuple[float, float, float, float]] = [
        _box(p.lx, p.ly, p.w, p.h, p.angle - part.turn) for p in part.pads
    ]
    copper = (
        min(e[0] for e in edges),
        min(e[1] for e in edges),
        max(e[2] for e in edges),
        max(e[3] for e in edges),
    )
    yard = part.courtyard or (
        copper[0] - 0.25,
        copper[1] - 0.25,
        copper[2] + 0.25,
        copper[3] + 0.25,
    )
    yard = (
        min(yard[0], copper[0]),
        min(yard[1], copper[1]),
        max(yard[2], copper[2]),
        max(yard[3], copper[3]),
    )
    return Outline(yard, pads, sizes, layers, part.body, copper, ())


def edge_of(part: Part, box: tuple[float, float, float, float]) -> str | None:
    """The edge a connector stands on, if the human stood it on one."""
    if role_of_part(part) != "connector":
        return None
    left, top, right, bottom = box
    gaps = {
        "west": min(p.x for p in part.pads) - left,
        "east": right - max(p.x for p in part.pads),
        "north": min(p.y for p in part.pads) - top,
        "south": bottom - max(p.y for p in part.pads),
    }
    side, gap = min(gaps.items(), key=lambda g: g[1])
    return side if gap <= EDGE_REACH else None


def items_of(board: Board, parts: list[Part]) -> tuple[list[Item], dict[str, float]]:
    """The placer's input for a board, and its nets' weights."""
    assert board.outline is not None
    nets, planes = poured(board)
    alone = {net for net, layers in board.zones if set(layers) <= planes}
    weights = {n: PLANE_WEIGHT if n in alone else POUR_WEIGHT for n in nets}
    items = [
        Item(
            part.ref,
            outline_of(part),
            "",
            "west-east-north-south",
            edge_of(part, board.outline),
            {p.number: p.net for p in part.pads if p.net},
        )
        for part in parts
    ]
    return items, weights


def case_of(
    board: Board,
    parts: list[Part],
    places: Places | None,
    project: dict[str, object] | None,
) -> RouteCase:
    """The routing case of a board with its parts at these places.

    With no places, the parts stand where the human put them. The pads are
    placed as `evals/routing/import_board.py` places them.
    """
    assert board.outline is not None
    shapes: list[_Shape] = []
    left, top, right, bottom = board.outline
    for part in parts:
        for pad in part.pads:
            if places is None:
                cx, cy, angle = pad.x, pad.y, pad.angle
            else:
                x, y, turn = places[part.ref]
                dx, dy = rotate(pad.lx, pad.ly, turn)
                cx, cy = left + x + dx, top + y + dy
                angle = pad.angle - part.turn + turn
            shapes.append(
                _Shape(pad.net, pad.layer, box=_box(cx, cy, pad.w, pad.h, angle))
            )
    nets = sorted({s.net for s in shapes if s.net})
    classes, via = classes_of(project, nets)
    pours, planes = poured(board)
    layers = tuple(n for n in board.layers if n not in planes)
    return RouteCase(
        tuple(shapes),
        ((left, top), (right, top), (right, bottom), (left, bottom)),
        layers,
        classes,
        frozenset(n for n in nets if n in pours),
        via,
    )


def route_numbers(case: RouteCase, rounds: int) -> dict[str, Any]:
    """Route a case and audit it."""
    stats: dict[str, Any] = {}
    start = time.perf_counter()
    tracks, vias = route_case(case, Settings(iterations=rounds), stats)
    seconds = time.perf_counter() - start
    faults = audit(case, tracks, vias)
    copper = measure(
        [(t.net, t.layer, t.start, t.end) for t in tracks], [v.net for v in vias]
    )
    connections = int(stats["connections"])
    routed = int(stats["routed"])
    return {
        "connections": connections,
        "unrouted": connections - routed,
        "completed": round(routed / connections, 4) if connections else 1.0,
        "faults": sum(
            int(faults.get(k, 0)) for k in ("shorts", "clearance", "edge", "holes")
        ),
        "audit": faults,
        "track_mm": round(copper.length, 1),
        "vias": copper.vias,
        "bends_per_m": copper.bends_per_m,
        "route_s": round(seconds, 1),
    }


def human_numbers(board: Board) -> dict[str, Any]:
    """The human's own copper on the nets anyone routes."""
    pours, _ = poured(board)
    return {
        "track_mm": round(
            sum(v for n, v in board.track_nets.items() if n not in pours), 1
        ),
        "vias": sum(v for n, v in board.via_nets.items() if n not in pours),
        "all_track_mm": board.track_mm,
        "all_vias": board.vias,
        "pours": len(board.zones),
    }


def wirelength(board: Board, parts: list[Part], places: Places | None) -> float:
    """The half-perimeter of the unpoured nets, with the parts at these places."""
    assert board.outline is not None
    points: dict[str, list[tuple[float, float]]] = defaultdict(list)
    pours, _ = poured(board)
    for part in parts:
        for pad in part.pads:
            if not pad.net or pad.net in pours:
                continue
            if places is None:
                points[pad.net].append((pad.x, pad.y))
            else:
                x, y, turn = places[part.ref]
                dx, dy = rotate(pad.lx, pad.ly, turn)
                points[pad.net].append(
                    (board.outline[0] + x + dx, board.outline[1] + y + dy)
                )
    total = 0.0
    for pts in points.values():
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        total += max(xs) - min(xs) + max(ys) - min(ys)
    return round(total, 1)


def role_gaps(
    board: Board, parts: list[Part], places: Places | None
) -> dict[str, float]:
    """The mean distance from each local two-pad part to its nearest chip pin."""
    assert board.outline is not None
    roles = roles_of_nets(board)

    def at(part: Part, pad: Any) -> tuple[float, float]:
        if places is None:
            return (pad.x, pad.y)
        x, y, turn = places[part.ref]
        dx, dy = rotate(pad.lx, pad.ly, turn)
        return (board.outline[0] + x + dx, board.outline[1] + y + dy)  # type: ignore[index]

    chips: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for part in parts:
        if role_of_part(part) == "ic" and len(part.pads) >= 5:
            for pad in part.pads:
                if pad.net and roles.get(pad.net) != "ground":
                    chips[pad.net].append(at(part, pad))
    gaps: dict[str, list[float]] = defaultdict(list)
    for part in parts:
        role = role_of_part(part)
        if role not in ("capacitor", "resistor") or len(part.pads) != 2:
            continue
        for pad in part.pads:
            pins = chips.get(pad.net)
            if not pins:
                continue
            spot = at(part, pad)
            name = f"{role}_{roles.get(pad.net, 'signal')}"
            gaps[name].append(min(math.dist(spot, q) for q in pins))
    return {k: round(sum(v) / len(v), 2) for k, v in gaps.items()}


def recreate(
    path: Path, project_path: Path | None, arm: str, rounds: int, effort: float
) -> dict[str, Any]:
    """One board, one arm."""
    with gzip.open(path, "rt", encoding="utf-8") as saved:
        board = board_from_json(json.load(saved))
    project: dict[str, object] | None = None
    if project_path is not None and project_path.is_file():
        project = json.loads(project_path.read_text(encoding="utf-8"))
    parts = placeable(board)
    row: dict[str, Any] = {"pads": sum(len(p.pads) for p in parts), "parts": len(parts)}
    if arm == "human":
        return {
            **row,
            **human_numbers(board),
            "wirelength": wirelength(board, parts, None),
            "gaps": role_gaps(board, parts, None),
        }
    if arm == "route":
        return {**row, **route_numbers(case_of(board, parts, None, project), rounds)}
    items, weights = items_of(board, parts)
    assert board.outline is not None
    width = board.outline[2] - board.outline[0]
    height = board.outline[3] - board.outline[1]
    start = time.perf_counter()
    try:
        places = place(
            items,
            width,
            height,
            clearance=CLEARANCE,
            weights=weights,
            effort=effort,
        )
    except PlacementError as exc:
        return {**row, "did_not_fit": str(exc)[:120]}
    row["place_s"] = round(time.perf_counter() - start, 1)
    row["wirelength"] = wirelength(board, parts, places)
    row["gaps"] = role_gaps(board, parts, places)
    return {**row, **route_numbers(case_of(board, parts, places, project), rounds)}


def job(
    key: str,
    corpus: str,
    tier: str,
    folder: str,
    rel: str,
    arm: str,
    rounds: int,
    effort: float,
) -> dict[str, Any]:
    """Run one arm in a worker, keeping a crash as a result."""
    random.seed(0)
    base = Path(corpus)
    try:
        pro = (base / tier / folder / rel).with_suffix(".kicad_pro")
        result = recreate(
            base / "derived" / f"{key}.board.json.gz", pro, arm, rounds, effort
        )
    except Exception as exc:  # a crash is the finding
        result = {
            "crashed": f"{type(exc).__name__}: {exc}"[:300],
            "trace": traceback.format_exc(limit=3)[-500:],
        }
    return {"key": key, "arm": arm, **result}


def main() -> None:
    """Run the arms on the chosen boards."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else ""
    )
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--set", choices=("dev", "held"), required=True, dest="which")
    parser.add_argument("--arm", action="append", default=[])
    parser.add_argument("--run", default="run")
    parser.add_argument("--min-pads", type=int, default=30)
    parser.add_argument("--max-pads", type=int, default=500)
    parser.add_argument(
        "--max-back", type=float, default=0.1, help="share of parts on the back"
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--effort", type=float, default=0.3)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    corpus: Path = args.corpus.resolve()
    index = json.loads((corpus / "index.json").read_text(encoding="utf-8"))
    repos = {
        json.loads(line)["repo"]: json.loads(line)
        for line in (corpus / "repos.jsonl").read_text(encoding="utf-8").splitlines()
    }
    chosen: list[dict[str, Any]] = []
    per_repo: dict[str, int] = defaultdict(int)
    for row in sorted(index, key=lambda r: r["key"]):
        p = row.get("practices")
        if (
            p is None
            or "duplicate_of" in row
            or row["tier"] != "permissive"
            or row["held_back"] != (args.which == "held")
            or p["width_mm"] is None
            or not args.min_pads <= p["pads"] <= args.max_pads
            or p["back_parts"] > args.max_back * max(1, p["parts"])
            or p["track_mm"] < 10
            or per_repo[row["repo"]] >= 2
        ):
            continue
        per_repo[row["repo"]] += 1
        chosen.append(row)
    if args.limit:
        chosen = chosen[: args.limit]
    arms = args.arm or ["human", "route", "place"]
    folder = corpus / "recreate"
    folder.mkdir(exist_ok=True)
    out = folder / f"{args.run}.jsonl"
    done: set[tuple[str, str]] = set()
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            done.add((row["key"], row["arm"]))
    print(f"{len(chosen)} boards, arms {arms}", flush=True)
    with (
        ProcessPoolExecutor(args.workers) as pool,
        out.open("a", encoding="utf-8") as log,
    ):
        futures = [
            pool.submit(
                job,
                row["key"],
                str(corpus),
                row["tier"],
                repos[row["repo"]]["folder"],
                row["path"],
                arm,
                args.rounds,
                args.effort,
            )
            for row in chosen
            for arm in arms
            if (row["key"], arm) not in done
        ]
        for count, future in enumerate(as_completed(futures), 1):
            log.write(json.dumps(future.result()) + "\n")
            log.flush()
            if count % 10 == 0:
                print(f"{count} of {len(futures)}", flush=True)


if __name__ == "__main__":
    main()
