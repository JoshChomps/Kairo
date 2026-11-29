"""Split the public reference designs into a diagnosis set and a check set.

The split is made by a fixed seed, not by choice, so no one picks which
designs are read::

    uv run python evals/split.py

Each design is ordered by the SHA-256 of the seed and its name, within its
outcome (a design or a refusal), and the first three fifths of each go to
the diagnosis set. Attempts on the diagnosis set may be read to find
causes; attempts on the check set are only counted (eval protocol,
revision R9). The result is written to ``evals/split.json``, which is
the record: rerunning this gives the same file. A design added later
changes the groups, so it comes with a new seed, said in the file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
DESIGNS = HERE / "reference_designs"
SPLIT = HERE / "split.json"
#: Changed only when the set of designs changes, and then said in the file.
SEED = "kairo-split-2026-11-09"
#: The share of each outcome group that goes to the diagnosis set.
DIAGNOSIS = 3 / 5


def split(designs: dict[str, str], seed: str = SEED) -> dict[str, list[str]]:
    """Split designs into the two sets, each outcome group in proportion.

    Args:
        designs: Each design's name and its expected outcome.
        seed: The text hashed before each name.

    Returns:
        ``diagnosis`` and ``check``, each a sorted list of names.
    """
    sets: dict[str, list[str]] = {"diagnosis": [], "check": []}
    for outcome in sorted(set(designs.values())):
        group = sorted(
            (name for name, kind in designs.items() if kind == outcome),
            key=lambda name: hashlib.sha256(f"{seed}:{name}".encode()).hexdigest(),
        )
        cut = round(len(group) * DIAGNOSIS)
        sets["diagnosis"] += group[:cut]
        sets["check"] += group[cut:]
    return {name: sorted(names) for name, names in sets.items()}


def main() -> None:
    """Write the split of the public reference designs."""
    designs = {
        path.parent.name: json.loads(path.read_text(encoding="utf-8"))["outcome"]
        for path in sorted(DESIGNS.glob("*/expected.json"))
    }
    made = split(designs)
    record = {
        "seed": SEED,
        "made": "2026-11-09",
        "note": (
            "Made after every public attempt of 2026-11-08 had been read, so "
            "the check set's first numbers are not unseen."
        ),
        **made,
    }
    SPLIT.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    for name, names in made.items():
        print(f"{name}: {len(names)}: {', '.join(names)}")


if __name__ == "__main__":
    main()
