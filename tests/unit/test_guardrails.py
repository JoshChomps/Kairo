"""Faults a designer would catch that no stated requirement asks about.

Each seeded fault here is a circuit that cannot work as drawn and that a
plan once passed without a word (registry item 9).
"""

# These tests change plain JSON data, which a strict type checker cannot follow.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from minilib import ldo, make_index

from kairo import protocol
from kairo.design_tools import DesignTools
from kairo.ir.schema import design_schema
from kairo.kicad.cli import KicadCli
from kairo.server import Settings, Workspace

FAKE = Path(__file__).resolve().parent.parent / "fakes" / "fake_kicad_cli.py"


@pytest.fixture
def tools(tmp_path: Path) -> DesignTools:
    libraries = tmp_path / "libraries"
    libraries.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings((root,), tmp_path / "cache", tier="write")
    cli = KicadCli((sys.executable, str(FAKE), "silent"), temp_root=tmp_path)
    return DesignTools(Workspace(settings, cli=cli, index=make_index(libraries)))


def codes(plan: dict[str, Any]) -> list[str]:
    return [f["code"] for f in plan["verifier"]["findings"]]


def result(plan: dict[str, Any], kind: str) -> dict[str, Any] | None:
    return next((r for r in plan["requirements"] if r["type"] == kind), None)


def test_an_led_facing_against_its_supply_is_refused(tools: DesignTools) -> None:
    assert "E_DIODE_REVERSED" not in codes(tools.plan_design(ldo()))
    reversed_led = ldo()
    reversed_led["connections"]["LED_A"] = ["R1.2", "D1.K"]
    reversed_led["connections"]["GND"][-1] = "D1.A"
    plan = tools.plan_design(reversed_led)
    assert plan["can_apply"] is False
    found = next(
        f for f in plan["verifier"]["findings"] if f["code"] == "E_DIODE_REVERSED"
    )
    assert "never lights" in found["message"]
    assert found["fix_hint"] == "swap D1's pins: A on LED_A, K on GND"


def test_an_led_on_the_supplys_side_is_judged_the_same_way(
    tools: DesignTools,
) -> None:
    # The LED first and the resistor to ground: the anode is on the rail.
    high = ldo()
    high["connections"]["+3V3"][-1] = "D1.A"
    high["connections"]["LED_A"] = ["D1.K", "R1.1"]
    high["connections"]["GND"][-1] = "R1.2"
    assert "E_DIODE_REVERSED" not in codes(tools.plan_design(high))
    high["connections"]["+3V3"][-1] = "D1.K"
    high["connections"]["LED_A"] = ["D1.A", "R1.1"]
    assert "E_DIODE_REVERSED" in codes(tools.plan_design(high))


def test_a_string_with_a_third_pin_on_it_is_not_judged(tools: DesignTools) -> None:
    # Another part on the net between them gives the current another way,
    # so which way the LED must face is no longer one answer.
    tapped = ldo()
    tapped["connections"]["LED_A"] = ["R1.2", "D1.K", "C2.1"]
    tapped["connections"]["+3V3"].remove("C2.1")
    tapped["connections"]["GND"][-1] = "D1.A"
    assert "E_DIODE_REVERSED" not in codes(tools.plan_design(tapped))


def test_a_rating_under_its_rail_fails_and_one_over_it_passes(
    tools: DesignTools,
) -> None:
    # No rating stated: nothing is judged, and nothing is said.
    assert result(tools.plan_design(ldo()), "voltage_ratings") is None
    rated = ldo()
    rated["nets"]["VIN_5V"]["tolerance"] = "5%"
    rated["components"]["C1"]["params"] = {"v_rating": "10V"}
    plan = tools.plan_design(rated)
    passed = result(plan, "voltage_ratings")
    assert passed is not None and passed["status"] == "pass"
    assert "C1 (10 V) on VIN_5V, at most 5.25 V" in passed["summary"]
    # Within its rating but close to it: passed, and named.
    rated["components"]["C1"]["params"] = {"v_rating": "6.3V"}
    close = result(tools.plan_design(rated), "voltage_ratings")
    assert close is not None and close["status"] == "pass"
    assert "83% of its rating" in close["summary"]
    assert "% of its rating" not in passed["summary"]
    # Under the rail's greatest voltage, though over its nominal.
    rated["components"]["C1"]["params"] = {"v_rating": "5.1V"}
    plan = tools.plan_design(rated)
    failed = result(plan, "voltage_ratings")
    assert failed is not None and failed["status"] == "fail"
    assert "reaches 5.25 V" in failed["summary"]
    assert plan["can_apply"] is False
    # Under the nominal, it fails whatever the rail's tolerance.
    nominal = ldo()
    nominal["components"]["C1"]["params"] = {"v_rating": "4V"}
    failed = result(tools.plan_design(nominal), "voltage_ratings")
    assert failed is not None and failed["status"] == "fail"
    assert "5 V at nominal" in failed["summary"]


def test_a_rating_whose_rail_is_not_shown_is_named_not_passed(
    tools: DesignTools,
) -> None:
    # The rail states no tolerance and the design asks for stated margins,
    # so its greatest voltage is not shown: C1 is neither passed nor failed.
    unknown = ldo()
    unknown["components"]["C1"]["params"] = {"v_rating": "10V"}
    assert result(tools.plan_design(unknown), "voltage_ratings") is None
    unknown["nets"]["VIN_5V"]["tolerance"] = "5%"
    unknown["components"]["C2"]["params"] = {"v_rating": "10V"}
    found = result(tools.plan_design(unknown), "voltage_ratings")
    assert found is not None and found["status"] == "pass"
    assert found["summary"].endswith("not being shown: C2")


def test_negative_rail_and_rail_to_rail_capacitors_are_checked_by_magnitude(
    tools: DesignTools,
) -> None:
    neg = ldo()
    neg["nets"]["VM12"] = {"role": "power", "voltage": "-12V", "tolerance": "10%"}
    neg["components"]["C3"] = {
        "lib_id": "Device:C",
        "value": "10uF",
        "params": {"v_rating": "10V"},
        "footprint": "Pkg:C_0805",
    }
    neg["connections"]["VM12"] = ["C3.1"]
    neg["connections"]["GND"].append("C3.2")
    neg["blocks"]["power_in"].append("C3")
    plan = tools.plan_design(neg)
    failed = result(plan, "voltage_ratings")
    assert failed is not None and failed["status"] == "fail"
    assert "C3 is rated 10 V" in failed["summary"]
    assert plan["can_apply"] is False

    # Passing capacitor on negative rail keeps a non-negative share.
    neg["components"]["C3"]["params"]["v_rating"] = "16V"
    passed = result(tools.plan_design(neg), "voltage_ratings")
    assert passed is not None and passed["status"] == "pass"
    assert "82% of its rating" in passed["summary"]

    # Part bridged between two known power rails checks differential stress.
    diff = ldo()
    diff["nets"]["VIN_5V"]["tolerance"] = "5%"
    diff["nets"]["V12"] = {"role": "power", "voltage": "12V", "tolerance": "5%"}
    diff["components"]["C_DIFF"] = {
        "lib_id": "Device:C",
        "value": "100nF",
        "params": {"v_rating": "6.3V"},
        "footprint": "Pkg:C_0805",
    }
    diff["connections"]["V12"] = ["C_DIFF.1"]
    diff["connections"]["VIN_5V"].append("C_DIFF.2")
    diff["blocks"]["power_in"].append("C_DIFF")
    diff_plan = tools.plan_design(diff)
    diff_res = result(diff_plan, "voltage_ratings")
    assert diff_res is not None and diff_res["status"] == "fail"
    assert "C_DIFF is rated 6.3 V" in diff_res["summary"]
    assert diff_plan["can_apply"] is False


def test_a_clean_plan_does_not_read_as_failed(tools: DesignTools) -> None:
    verifier = tools.plan_design(ldo())["verifier"]
    assert verifier["passed"] is None
    assert "run on design (action 'apply')" in verifier["pending"]
    assert "score" not in verifier
    # With something wrong, the verdict and the score for repair stay.
    wrong = ldo()
    wrong["connections"]["VIN_5V"][1] = "U1.VIN"
    verifier = tools.plan_design(wrong)["verifier"]
    assert verifier["passed"] is False and "score" in verifier


def test_a_power_summary_gives_the_worst_case_that_decided_it(
    tools: DesignTools,
) -> None:
    led = ldo()
    led["components"]["U1"]["params"]["v_out_tolerance"] = "2%"
    led["components"]["D1"]["params"]["v_f_tolerance"] = "10%"
    led["requirements"] = [
        {"type": "max_component_power", "component": "R1", "derating": "50%"}
    ]
    found = result(tools.plan_design(led), "max_component_power")
    assert found is not None and found["status"] == "pass"
    assert "over the tolerances, 1.69 mW at nominal" in found["summary"]
    assert found["summary"].startswith("R1 dissipates at most ")


def test_calc_lists_every_calculation_with_its_inputs(tools: DesignTools) -> None:
    listed = tools.calc("list", {})["calculations"]
    assert listed["rc_cutoff"] == "r (ohm), c (F)"
    assert "led_resistor_power" in listed
    # An input's name in another letter case is the same input.
    upper = tools.calc("rc_cutoff", {"R": "1k", "C": "100nF"})
    lower = tools.calc("rc_cutoff", {"r": "1k", "c": "100nF"})
    assert upper["value"] == lower["value"]


def test_the_schema_says_what_marks_a_regulator() -> None:
    parameters = design_schema()["parameters"]
    assert parameters["regulator"].startswith("linear | switching")
    assert parameters["v_f"] == "V"


@pytest.mark.parametrize("tier", ["propose", "write"])
def test_the_order_of_work_is_a_designers(tier: str) -> None:
    for text in (protocol.instructions(tier), " ".join(protocol.steps(tier))):
        compare_at = text.index("compare_options")
        draft_at = text.index("draft: true")
        order = [
            text.index("requirement"),
            compare_at,
            text.index("calc", compare_at),
            draft_at,
            text.index("parts (", draft_at),
            text.index("even one you expect to fail"),
        ]
        assert order == sorted(order), tier
        assert "only for a board" in text
