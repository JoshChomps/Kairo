"""A step-up stage: its inductor's peak current, its switch, its load, its ripple.

The numbers are those of a 3.3 V to 12 V stage built from the TPS61085
datasheet's values (TI SLVS859B), worked by hand here with TI SLVA372D:

- the rail: 1.246 V times 1 + 159.58k/17.82k (158k and 18k, each 1%) is
  12.404 V at its highest;
- the duty cycle is greatest at 3.135 V in and 12.404 V out:
  1 - 3.135 * 0.85 / 12.404 = 0.78517 (equation 1);
- the ripple, taken at 3.465 V in with that duty cycle, 480 kHz and 8 uH
  (10 uH less 20%): 3.465 * 0.78517 / (480e3 * 8e-6) = 0.70850 A
  (equation 2);
- the peak current is 0.30007 A (the load and 70 uA in the divider) over
  1 - 0.78517, plus half the ripple: 1.7510 A (equation 4);
- the most the switch's 2.0 A lets it give is (2.0 - 0.35425) * (1 -
  0.78517) = 0.35356 A (equation 3);
- the output ripple into 37.6 uF and 40 mohm is 0.30007 * 0.78517 /
  (480e3 * 37.6e-6) + 0.040 * 1.7510 = 83.1 mV (equations 12 and 13).
"""

# These tests change plain JSON data, which a strict type checker cannot follow.
# pyright: reportUnknownLambdaType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from minilib import boost, make_index

from kairo.ir import Design
from kairo.library import LibraryIndex
from kairo.library.grounding import ground
from kairo.power import build_tree
from kairo.verify.requirements import RequirementResult, evaluate_requirements


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    return make_index(tmp_path)


def run(index: LibraryIndex, change: Any = None) -> dict[str, RequirementResult]:
    data = boost()
    if change is not None:
        change(data)
    _, results = evaluate_requirements(ground(Design.model_validate(data), index))
    return {result.type: result for result in results}


def test_the_tree_finds_the_rail_beyond_the_diode(index: LibraryIndex) -> None:
    tree = build_tree(ground(Design.model_validate(boost()), index))
    (regulator,) = tree.regulators
    assert regulator.topology == "boost"
    assert (regulator.input_net, regulator.output_net) == ("VIN", "+12V")
    assert (regulator.inductor, regulator.rectifier) == ("L1", "D1")
    # The inductor and the diode carry the converter's own current, which
    # the load and the input current already count.
    assert not tree.rails["VIN"].unknown and not tree.rails["+12V"].unknown


def test_every_check_of_the_stage_passes_with_the_hand_worked_numbers(
    index: LibraryIndex,
) -> None:
    results = run(index)
    for kind in (
        "rail_voltage",
        "max_inductor_current",
        "switch_current_limit",
        "regulator_load",
        "max_ripple",
    ):
        assert results[kind].status == "pass", (kind, results[kind].summary)
    peak = results["max_inductor_current"].results[-1]
    assert peak.case is not None
    assert peak.case.maximum == pytest.approx(1.7510, rel=1e-3)
    ripple = results["max_ripple"].results[-1]
    assert ripple.case is not None
    assert ripple.case.maximum == pytest.approx(0.0831, rel=2e-3)
    load = results["regulator_load"].results[-1]
    assert load.case is not None
    assert load.case.minimum == pytest.approx(0.35356, rel=1e-3)


def test_each_check_fails_when_its_limit_is_broken(index: LibraryIndex) -> None:
    def small_coil(d: dict[str, Any]) -> None:
        d["components"]["L1"]["params"]["i_sat"] = "1.5A"

    def weak_switch(d: dict[str, Any]) -> None:
        d["components"]["U1"]["params"]["i_limit"] = "1.6A"

    def tight_ripple(d: dict[str, Any]) -> None:
        d["requirements"][2]["value"] = "50mV"

    assert run(index, small_coil)["max_inductor_current"].status == "fail"
    weak = run(index, weak_switch)
    # 1.6 A less half the ripple, through 1 - D, is 0.268 A: under the load.
    assert weak["switch_current_limit"].status == "fail"
    assert weak["regulator_load"].status == "fail"
    assert run(index, tight_ripple)["max_ripple"].status == "fail"


def test_a_typical_efficiency_leaves_the_stage_unverified(index: LibraryIndex) -> None:
    def typical(d: dict[str, Any]) -> None:
        d["components"]["U1"]["limits"].pop("efficiency")

    results = run(index, typical)
    for kind in ("max_inductor_current", "max_ripple", "regulator_load"):
        assert results[kind].status == "unverified", kind
        assert any("efficiency" in line for line in results[kind].missing), kind


def test_a_diode_drawn_with_its_own_symbol_is_the_stage_s_rectifier(
    index: LibraryIndex,
) -> None:
    # A diode is known by its pins, A and K, not by the library it is in:
    # KiCad's Diode library draws each part under its own name.
    data = boost()
    data["components"]["D1"]["lib_id"] = "Diode:BAT54W"
    tree = build_tree(ground(Design.model_validate(data), index))
    (regulator,) = tree.regulators
    assert (regulator.topology, regulator.rectifier) == ("boost", "D1")
