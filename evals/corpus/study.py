"""Add up the corpus's counts, repository by repository.

    uv run python -I evals/corpus/study.py CORPUS_FOLDER [--held] [--out FILE]

A rate here is the mean over repositories of each repository's own rate, so
a project with six boards counts once, and a median is the median of the
repositories' medians. Boards seen to repeat another are left out. Without
``--held`` only the development repositories are read; held-back ones are
read once, after the rules and the placer's statistic are fixed.

Each figure is given for all repositories and for those with strong signs
of having been built (`collect.strength`), since a drawn board that was
never made is weak evidence. The output holds counts and medians only: no
reference, net name or position from anyone's board.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

Row = dict[str, Any]


def _rate(
    rows: list[Row], top: Callable[[Row], float], bottom: Callable[[Row], float]
) -> Row:
    """The mean of each repository's rate, and how many repositories it rests on."""
    by_repo: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for row in rows:
        p = row["practices"]
        by_repo[row["repo"]][0] += top(p)
        by_repo[row["repo"]][1] += bottom(p)
    rates = [a / b for a, b in by_repo.values() if b]
    return {
        "repos": len(rates),
        "items": sum(b for _, b in by_repo.values()),
        "rate": round(statistics.fmean(rates), 3) if rates else None,
    }


def _median(rows: list[Row], values: Callable[[Row], list[float]]) -> Row:
    """The median over repositories of each repository's median."""
    by_repo: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        by_repo[row["repo"]] += values(row["practices"])
    medians = sorted(statistics.median(v) for v in by_repo.values() if v)
    if not medians:
        return {"repos": 0}
    q = statistics.quantiles(medians, n=4) if len(medians) > 1 else [medians[0]] * 3
    return {
        "repos": len(medians),
        "items": sum(len(v) for v in by_repo.values()),
        "p25": round(q[0], 3),
        "median": round(q[1], 3),
        "p75": round(q[2], 3),
    }


def _key(path: str) -> Callable[[Row], float]:
    return lambda p: float(p.get(path) or 0)


def _state(field: str, *names: str) -> Callable[[Row], float]:
    return lambda p: float(sum(p[field].get(n, 0) for n in names))


def _family(name: str, index: int) -> Callable[[Row], float]:
    return lambda p: float(p["interface_lines"].get(name, [0, 0])[index])


def summary(rows: list[Row]) -> Row:
    """Every figure for one set of boards."""
    rates = {
        "supply_pin_has_a_cap_on_its_rail": ("supply_pins_with_cap", "supply_pins"),
        "i2c_line_has_pullup": ("i2c_pulled", "i2c_lines"),
        "crystal_has_load_caps": ("crystals_with_load_caps", "crystals"),
        "connector_line_has_esd": ("connector_lines_protected", "connector_lines"),
        "reset_has_cap": ("reset_pins_with_cap", "reset_pins"),
        "can_terminated": ("can_terminated", "can_buses"),
        "led_has_resistor": ("leds_with_resistor", "leds"),
        "usb_c_each_cc_own_rd": ("cc_each_own_rd", "usb_c"),
        "usb_c_cc_shared": ("cc_shared_rd", "usb_c"),
        "usb_c_cc_to_chip": ("cc_to_chip", "usb_c"),
        "usb_c_cc_open": ("cc_open", "usb_c"),
        "rails_with_test_point": ("rails_with_test_point", "rails"),
    }
    out: Row = {"boards": len(rows), "repos": len({r["repo"] for r in rows})}
    out["rates"] = {k: _rate(rows, _key(a), _key(b)) for k, (a, b) in rates.items()}
    for family in ("usb_data", "can", "rs485", "ethernet"):
        out["rates"][f"{family}_line_has_esd"] = _rate(
            rows, _family(family, 1), _family(family, 0)
        )
    for family, base in (("reset", "reset"), ("enable", "enable")):
        states = (
            "tied",
            "pull",
            "driven",
            "offboard",
            "cap_only",
            "series_r",
            "other",
            "open",
        )
        names = [f"{base}_{s}" for s in states]
        everything = _state("control_states", *names)
        out["rates"].update(
            {
                f"{family}_{s}": _rate(
                    rows, _state("control_states", f"{base}_{s}"), everything
                )
                for s in states
            }
        )
    boot = (
        "tied",
        "pull",
        "driven",
        "offboard",
        "cap_only",
        "series_r",
        "other",
        "open",
    )
    out["rates"].update(
        {
            f"boot_{s}": _rate(
                rows, _state("boot_states", s), _state("boot_states", *boot)
            )
            for s in boot
        }
    )
    out["rates"]["boards_with_test_point"] = _rate(
        rows, lambda p: float(p["test_points"] > 0), lambda _: 1.0
    )
    out["rates"]["boards_with_mounting_hole"] = _rate(
        rows, lambda p: float(p["holes"] > 0), lambda _: 1.0
    )
    out["rates"]["boards_with_parts_on_back"] = _rate(
        rows, lambda p: float(p["back_parts"] > 0), lambda _: 1.0
    )
    out["medians"] = {
        "nearest_cap_to_pin_mm": _median(rows, lambda p: p["nearest_mm"]),
        "nearest_cap_same_side_mm": _median(rows, lambda p: p["nearest_same_side_mm"]),
        "caps_per_supply_pin": _median(rows, lambda p: p["caps_per_pin_by_rail"]),
        "esd_to_connector_mm": _median(rows, lambda p: p["esd_to_connector_mm"]),
        "connector_to_edge_mm": _median(rows, lambda p: p["connector_to_edge_mm"]),
        "i2c_pullup_ohms": _median(rows, lambda p: p["i2c_pullup_ohms"]),
        "usb_rd_ohms": _median(rows, lambda p: p["rd_ohms"]),
        "vbus_uf": _median(rows, lambda p: [1e6 * v for v in p["vbus_farads"]]),
        "copper_layers": _median(rows, lambda p: [p["copper_layers"]]),
        "parts": _median(rows, lambda p: [p["parts"]]),
    }
    roles = sorted({k for r in rows for k in r["practices"]["part_to_pin"]})
    out["part_to_pin_mm"] = {
        k: _median(rows, lambda p, key=k: p["part_to_pin"].get(key, [])) for k in roles
    }
    remarks: dict[str, dict[str, int]] = defaultdict(lambda: {"boards": 0, "repos": 0})
    read = [r for r in rows if r.get("review", {}).get("read")]
    seen: dict[str, set[str]] = defaultdict(set)
    for row in read:
        for code in row["review"]["remarks"]:
            remarks[code]["boards"] += 1
            seen[code].add(row["repo"])
    for code, count in remarks.items():
        count["repos"] = len(seen[code])
    out["review"] = {
        "boards_read": len(read),
        "repos_read": len({r["repo"] for r in read}),
        "remarks": dict(sorted(remarks.items())),
    }
    return out


def main() -> None:
    """Print the summary, and save it if asked."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else ""
    )
    parser.add_argument("corpus", type=Path)
    parser.add_argument(
        "--held", action="store_true", help="read the held-back repositories"
    )
    parser.add_argument("--tier", default="permissive")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    index = json.loads((args.corpus / "index.json").read_text(encoding="utf-8"))
    rows = [
        r
        for r in index
        if "practices" in r
        and "duplicate_of" not in r
        and r["tier"] == args.tier
        and r["held_back"] == args.held
    ]
    result = {
        "all": summary(rows),
        "built_strong": summary([r for r in rows if r["built"] == "strong"]),
    }
    text = json.dumps(result, indent=1)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
