"""A step-up stage with no external diode: the regulator makes the rail itself.

TI SLVA372D, section 1, says its equations hold when a second integrated
switch replaces the diode, but for the diode's dissipation. The numbers are
those of a 3.3 V to 5 V stage built from the TPS61090 datasheet's values (TI
SLVS484C), worked by hand here:

- the rail: 0.51 V times 1 + 1818k/198k (1.8M and 200k, each 1%) is
  5.19273 V at its highest;
- the duty cycle is greatest at 3.135 V in and that output:
  1 - 3.135 * 0.8 / 5.19273 = 0.51702 (equation 1);
- the ripple, taken at 3.465 V in with that duty cycle, 500 kHz and 4.76 uH
  (6.8 uH less 30%): 3.465 * 0.51702 / (500e3 * 4.76e-6) = 0.75272 A
  (equation 2);
- the peak current is 0.5000025 A (the load and 2.5 uA in the divider) over
  1 - 0.51702, plus half the ripple: 1.4116 A (equation 4);
- the most the switch's 2.0 A lets it give is (2.0 - 0.37636) * (1 -
  0.51702) = 0.78418 A (equation 3);
- the output ripple into 80 uF and 80 mohm is 0.5000025 * 0.51702 /
  (500e3 * 80e-6) + 0.080 * 1.4116 = 119.4 mV (equations 12 and 13).
"""

# These tests change plain JSON data, which a strict type checker cannot follow.
# pyright: reportUnknownLambdaType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from minilib import make_index, sync_boost

from kairo.ir import Design
from kairo.library import LibraryIndex
from kairo.library.grounding import ground
from kairo.power import PowerTree, build_tree
from kairo.verify.requirements import RequirementResult, evaluate_requirements


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    return make_index(tmp_path)


def tree_of(index: LibraryIndex, data: dict[str, Any]) -> PowerTree:
    return build_tree(ground(Design.model_validate(data), index))


def run(index: LibraryIndex, change: Any = None) -> dict[str, RequirementResult]:
    data = sync_boost()
    if change is not None:
        change(data)
    _, results = evaluate_requirements(ground(Design.model_validate(data), index))
    return {result.type: result for result in results}


def test_the_tree_finds_a_stage_with_no_diode(index: LibraryIndex) -> None:
    tree = tree_of(index, sync_boost())
    (regulator,) = tree.regulators
    assert regulator.topology == "boost"
    assert (regulator.input_net, regulator.output_net) == ("VIN", "+5V")
    assert (regulator.inductor, regulator.switch_net) == ("L1", "SW")
    assert regulator.rectifier is None
    # The inductor carries the converter's own current, which the load and
    # the input current already count.
    assert not tree.rails["VIN"].unknown and not tree.rails["+5V"].unknown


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
    assert peak.case.maximum == pytest.approx(1.4116, rel=1e-3)
    ripple = results["max_ripple"].results[-1]
    assert ripple.case is not None
    assert ripple.case.maximum == pytest.approx(0.1194, rel=2e-3)
    load = results["regulator_load"].results[-1]
    assert load.case is not None
    assert load.case.minimum == pytest.approx(0.78418, rel=1e-3)


def test_each_check_fails_when_its_limit_is_broken(index: LibraryIndex) -> None:
    def small_coil(d: dict[str, Any]) -> None:
        d["components"]["L1"]["params"]["i_sat"] = "1.3A"

    def weak_switch(d: dict[str, Any]) -> None:
        d["components"]["U1"]["params"]["i_limit"] = "1.2A"

    def tight_ripple(d: dict[str, Any]) -> None:
        d["requirements"][2]["value"] = "100mV"

    assert run(index, small_coil)["max_inductor_current"].status == "fail"
    weak = run(index, weak_switch)
    # 1.2 A less half the ripple, through 1 - D, is 0.398 A: under the load.
    assert weak["switch_current_limit"].status == "fail"
    assert weak["regulator_load"].status == "fail"
    assert run(index, tight_ripple)["max_ripple"].status == "fail"


def test_a_typical_efficiency_leaves_the_stage_unverified(index: LibraryIndex) -> None:
    def typical(d: dict[str, Any]) -> None:
        d["components"]["U1"]["limits"].pop("efficiency")

    results = run(index, typical)
    for kind in ("max_inductor_current", "max_ripple", "regulator_load"):
        assert results[kind].status == "unverified", kind
        assert any(
            "U1" in line and "efficiency" in line for line in results[kind].missing
        )


def test_a_typical_switch_limit_leaves_the_load_unverified(index: LibraryIndex) -> None:
    def typical(d: dict[str, Any]) -> None:
        d["components"]["U1"]["limits"].pop("i_limit")

    results = run(index, typical)
    for kind in ("switch_current_limit", "regulator_load"):
        assert results[kind].status == "unverified", kind
        assert any("U1" in line for line in results[kind].missing)


def test_a_part_with_no_supply_pin_is_fed_through_its_inductor(
    index: LibraryIndex,
) -> None:
    data = sync_boost()
    data["components"]["U1"]["lib_id"] = "Sw:INDUCTORFED"
    data["connections"]["VIN"] = ["C1.1", "L1.1"]
    data["connections"]["FB"] = ["R1.2", "R2.1"]
    tree = tree_of(index, data)
    (regulator,) = tree.regulators
    assert regulator.topology == "boost"
    assert (regulator.input_net, regulator.output_net) == ("VIN", "+5V")


def test_a_diode_beside_the_part_s_own_rectifier_belongs_to_the_stage(
    index: LibraryIndex,
) -> None:
    data = sync_boost()
    data["components"]["D1"] = {"lib_id": "Device:D_Schottky"}
    data["connections"]["SW"].append("D1.A")
    data["connections"]["+5V"].append("D1.K")
    tree = tree_of(index, data)
    (regulator,) = tree.regulators
    assert (regulator.topology, regulator.rectifier) == ("boost", "D1")
    assert not tree.rails["+5V"].unknown


def test_a_rail_below_the_inductor_s_is_not_a_boost(index: LibraryIndex) -> None:
    # An inductor on the supply with the output below it is a filter or
    # something else: Kairo does not read it as a stage it would check wrongly.
    def lower(d: dict[str, Any]) -> None:
        d["nets"]["+5V"]["voltage"] = "2.5V"
        d["requirements"] = d["requirements"][1:]

    results = run(index, lower)
    inductor = results["max_inductor_current"]
    assert inductor.status == "unverified"
    assert any("Simulate" in line for line in inductor.to_resolve)


def test_a_coil_from_a_rail_other_than_the_part_s_supply_is_not_recognised(
    index: LibraryIndex,
) -> None:
    data = sync_boost()
    data["nets"]["VBIAS"] = {"role": "power", "voltage": "3.3V", "tolerance": "5%"}
    data["connections"]["VIN"].remove("U1.VBAT")
    data["connections"]["VBIAS"] = ["U1.VBAT"]
    (regulator,) = tree_of(index, data).regulators
    assert regulator.topology is None and regulator.inductor is None


def test_an_inductor_filtering_the_supply_is_not_a_switch_node(
    index: LibraryIndex,
) -> None:
    # L2 feeds the part's supply pin through a net that is not a rail, with
    # the stage's own inductor on the same net: neither is a stage.
    data = sync_boost()
    data["nets"]["FILTERED"] = {"role": "signal"}
    data["components"]["L2"] = {"lib_id": "Device:L", "value": "1uH"}
    data["connections"]["VIN"] = ["L2.1"]
    data["connections"]["FILTERED"] = ["L2.2", "U1.VBAT", "U1.EN", "C1.1", "L1.1"]
    assert tree_of(index, data).regulators == ()


def test_two_stages_from_one_part_are_not_recognised(index: LibraryIndex) -> None:
    data = sync_boost()
    data["components"]["L2"] = {"lib_id": "Device:L", "value": "6.8uH"}
    data["nets"]["SW2"] = {"role": "signal"}
    data["connections"]["VIN"].append("L2.1")
    data["connections"]["SW2"] = ["L2.2", "U1.FB"]
    data["connections"]["FB"].remove("U1.FB")
    (regulator,) = tree_of(index, data).regulators
    assert regulator.topology is None
