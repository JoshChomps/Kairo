"""Read every collected board: its copper, its practices and Kairo's review of it.

    uv run python -I evals/corpus/read_all.py CORPUS_FOLDER [--workers N]

For each board in the corpus's ``repos.jsonl``, this writes under
``CORPUS_FOLDER/derived``: the board as data (``.board.json.gz``, a copy of
someone's design, so it stays out of the repository), its counts, and the
remarks of Kairo's review of its schematic. kicad-cli reads the schematic,
as `check_schematic` has it read one. A drawn schematic states no net roles,
so the study supplies its guesses (`boards.is_ground`, and a net with a
supply pin or a supply's name is a supply): they are the study's, and the
review's counts on the corpus rest on them.

Boards that repeat one another (a fork under another name, a copied
design) are found by a signature of their parts, and only the
first is kept. Files are only read, never run.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from boards import (  # type: ignore[import-not-found]
    Board,
    board_to_json,
    held_back,
    is_ground,
    read_pcb,
)
from practices import measure  # type: ignore[import-not-found]

from kairo.kicad.cli import KicadCli
from kairo.kicad.drawn import read_drawn
from kairo.kicad.netlist import parse_netlist
from kairo.verify.review import review_design

#: A board with more pads than this takes minutes to parse and says little
#: more than a smaller one.
MAX_FILE_BYTES = 30_000_000


def signature(board: Board) -> str:
    """A hash of a board's parts, the same whatever its folder or layout."""
    rows = sorted(
        f"{p.footprint.rsplit(':', 1)[-1]}|{p.value}|{len(p.pads)}" for p in board.parts
    )
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


def _power_name(name: str) -> bool:
    from boards import _SUPPLY, net_tail  # type: ignore[import-not-found]

    return not name.startswith("Net-(") and bool(_SUPPLY.search(net_tail(name)))


def review(cli: KicadCli, sheet: Path) -> dict[str, Any]:
    """Kairo's review of one schematic, as counts of remarks."""
    exported = cli.export_netlist(sheet, timeout_s=120)
    if exported.text is None:
        return {"read": False, "why": exported.reason[:160]}
    netlist = parse_netlist(exported.text)
    first = read_drawn(netlist, "corpus")
    nets = first.grounded.design.nets
    facts: dict[str, dict[str, str]] = {}
    for name in nets:
        if is_ground(name):
            facts[name] = {"role": "ground"}
        elif name in first.unstated or _power_name(name):
            facts[name] = {"role": "power"}
    drawn = read_drawn(netlist, "corpus", {"nets": facts})
    found = review_design(drawn.grounded)
    counts: dict[str, int] = {}
    for remark in found.remarks:
        counts[remark.code] = counts.get(remark.code, 0) + 1
    return {
        "read": True,
        "parts": len(netlist.components),
        "remarks": counts,
        "skipped": found.skipped,
    }


@dataclass(frozen=True, slots=True)
class Job:
    """One board to read."""

    repo: str
    owner: str
    tier: str
    folder: Path
    path: str
    built: str
    out: Path


def work(job: Job) -> dict[str, Any]:
    """Read one board and save what it gave."""
    source = job.folder / job.path
    key = hashlib.sha256(f"{job.repo}/{job.path}".encode()).hexdigest()[:16]
    done = job.out / f"{key}.json"
    if done.exists():
        loaded: dict[str, Any] = json.loads(done.read_text(encoding="utf-8"))
        return loaded
    row: dict[str, Any] = {
        "key": key,
        "repo": job.repo,
        "path": job.path,
        "tier": job.tier,
        "built": job.built,
        "held_back": held_back(job.owner),
    }
    try:
        board = read_pcb(source.read_text(encoding="utf-8", errors="replace"))
    except Exception as exc:  # a board Kairo cannot read is a finding
        row["error"] = f"{type(exc).__name__}: {exc}"[:200]
        done.write_text(json.dumps(row), encoding="utf-8")
        return row
    row["signature"] = signature(board)
    row["practices"] = measure(board)
    with gzip.open(job.out / f"{key}.board.json.gz", "wt", encoding="utf-8") as saved:
        json.dump(board_to_json(board), saved)
    sheet = source.with_suffix(".kicad_sch")
    if sheet.is_file():
        try:
            cli, _ = KicadCli.find(None)
            assert cli is not None
            row["review"] = review(cli, sheet)
        except Exception as exc:  # a schematic Kairo cannot read is a finding
            row["review"] = {
                "read": False,
                "why": f"{type(exc).__name__}: {exc}"[:200],
                "trace": traceback.format_exc(limit=2)[-300:],
            }
    done.write_text(json.dumps(row), encoding="utf-8")
    return row


def main() -> None:
    """Read the corpus and write its index."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else ""
    )
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    corpus: Path = args.corpus.resolve()
    out = corpus / "derived"
    out.mkdir(exist_ok=True)
    jobs: list[Job] = []
    for line in (corpus / "repos.jsonl").read_text(encoding="utf-8").splitlines():
        repo = json.loads(line)
        if "skip" in repo:
            continue
        for board in repo["boards"]:
            source = corpus / repo["tier"] / repo["folder"] / board["path"]
            if source.stat().st_size <= MAX_FILE_BYTES:
                jobs.append(
                    Job(
                        repo["repo"],
                        repo["author"],
                        repo["tier"],
                        corpus / repo["tier"] / repo["folder"],
                        board["path"],
                        repo["built"],
                        out,
                    )
                )
    print(f"{len(jobs)} boards", flush=True)
    rows: list[dict[str, Any]] = []
    with ProcessPoolExecutor(args.workers) as pool:
        futures = [pool.submit(work, job) for job in jobs]
        for count, future in enumerate(as_completed(futures), 1):
            rows.append(future.result())
            if count % 25 == 0:
                print(count, flush=True)
    rows.sort(key=lambda r: (r["repo"], r["path"]))
    seen: dict[str, str] = {}
    for row in rows:
        name = row.get("signature")
        if name is None:
            continue
        if name in seen and row["repo"] != seen[name].split("|")[0]:
            row["duplicate_of"] = seen[name]
        else:
            seen.setdefault(name, f"{row['repo']}|{row['path']}")
    (corpus / "index.json").write_text(json.dumps(rows), encoding="utf-8")
    print(f"{len(rows)} read, {sum('error' in r for r in rows)} failed")


if __name__ == "__main__":
    main()
