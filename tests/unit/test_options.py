"""Comparing topologies for one supply by the figures that decide them.

Every expected number is worked by hand in the comment above it, from the
equation the figure names.
"""

from __future__ import annotations

from typing import Any

import pytest

from kairo.calc.options import compare_options, read_candidate, read_requirements


def compare(requirements: dict[str, Any], *candidates: dict[str, Any]) -> list[Any]:
    result = compare_options(
        read_requirements(requirements), [read_candidate(c) for c in candidates]
    )
    return result["candidates"]


def number(figure: dict[str, str]) -> float:
    # "<= 68.33 degC" -> 68.33
    return float(figure["value"].split()[-2])


REQUIREMENTS = {
    "v_in": {"min": "4.5V", "max": "5.5V"},
    "v_out": "3.3V",
    "i_out": "500mA",
    "t_ambient": "50degC",
}


def test_a_linear_regulator_is_worst_hot_at_the_highest_input() -> None:
    (sheet,) = compare(
        {**REQUIREMENTS, "min_efficiency": "70%"},
        {
            "topology": "ldo",
            "label": "U1",
            "params": {
                "theta_ja": {"value": "60degC/W", "source": "p. 4"},
                "t_j_max": "110degC",
                "i_q": "5mA",
                "v_dropout": "0.4V",
            },
        },
    )
    figures = sheet["figures"]
    assert sheet["topology"] == "linear"
    # P = (5.5 - 3.3) * 0.5 + 5.5 * 0.005 = 1.1 + 0.0275 = 1.1275 W
    assert number(figures["dissipation"]) == pytest.approx(1.1275, rel=1e-3)
    assert figures["dissipation"]["at"] == "v_in 5.5 V"
    # TJ = 50 + 1.1275 * 60 = 117.65 degC, above the 110 degC allowed
    assert number(figures["junction_temperature"]) == pytest.approx(117.65, rel=1e-3)
    # efficiency = 3.3 * 0.5 / (5.5 * 0.505) = 59.41 %
    assert number(figures["efficiency"]) == pytest.approx(59.41, rel=1e-3)
    # headroom = 4.5 - 3.3 - 0.4 = 0.8 V, at the lowest input
    assert number(figures["headroom"]) == pytest.approx(0.8, rel=1e-6)
    assert figures["headroom"]["at"] == "v_in 4.5 V"
    assert "JESD51" in figures["junction_temperature"]["source"]
    assert any(line.startswith("junction temperature") for line in sheet["fails"])
    assert any(line.startswith("efficiency") for line in sheet["fails"])
    assert any("dropout" in line for line in sheet["meets"])
    assert sheet["to_resolve"] == []
    assert figures["parts"]["value"] == ">= 3"


def test_a_missing_datasheet_figure_is_asked_for_and_never_filled_in() -> None:
    (sheet,) = compare(
        {**REQUIREMENTS, "t_ambient": None},
        {"topology": "linear", "label": "U1", "params": {"t_j_max": "125degC"}},
    )
    figures = sheet["figures"]
    # No quiescent current: P >= (5.5 - 3.3) * 0.5 = 1.1 W, a bound.
    assert figures["dissipation"]["value"] == ">= 1.1 W"
    assert figures["junction_temperature"]["value"] == "unverified"
    # No dropout voltage: headroom <= 4.5 - 3.3 = 1.2 V, which cannot prove
    # the regulator stays out of dropout.
    assert figures["headroom"]["value"] == "<= 1.2 V"
    assert any("dropout" in line for line in sheet["open"])
    resolve = " | ".join(sheet["to_resolve"])
    for asked in ("(i_q)", "(theta_ja)", "(v_dropout)", "(t_ambient)"):
        assert asked in resolve
    assert "from its datasheet, with the page" in resolve
    assert sheet["fails"] == []


def test_a_lower_bound_fails_a_limit_it_exceeds_and_settles_nothing_below() -> None:
    hot = {"theta_ja": "60degC/W"}
    # TJ >= 50 + 1.1 * 60 = 116 degC with the quiescent current left out.
    (over,) = compare(
        REQUIREMENTS, {"topology": "linear", "params": {**hot, "t_j_max": "110degC"}}
    )
    assert over["figures"]["junction_temperature"]["value"] == ">= 116 degC"
    assert any(line.startswith("junction temperature") for line in over["fails"])
    (under,) = compare(
        REQUIREMENTS, {"topology": "linear", "params": {**hot, "t_j_max": "125degC"}}
    )
    assert not any(line.startswith("junction") for line in under["fails"])
    assert any(line.startswith("junction temperature") for line in under["open"])


def test_a_linear_regulator_cannot_step_up() -> None:
    (sheet,) = compare({**REQUIREMENTS, "v_out": "12V"}, {"topology": "linear"})
    assert "steps down only" in sheet["fails"][0]
    assert set(sheet["figures"]) == {"parts"}


BUCK = {
    "efficiency": {"value": "90%", "source": "p. 9, figure 3"},
    "theta_ja": "100degC/W",
    "t_j_max": "125degC",
    "d_max": "95%",
    "f_sw": "500kHz",
    "l": "10uH",
    "c": "22uF",
    "esr": "10m",
    "i_limit": "1.5A",
}


def test_a_buck_gives_its_loss_duty_ripple_and_switch_current() -> None:
    (sheet,) = compare(
        {**REQUIREMENTS, "max_ripple": "20mV", "min_efficiency": "70%"},
        {"topology": "buck", "params": BUCK},
    )
    figures = sheet["figures"]
    # P = 3.3 * 0.5 * (1 / 0.9 - 1) = 0.18333 W
    assert number(figures["dissipation"]) == pytest.approx(0.18333, rel=1e-3)
    # TJ <= 50 + 0.18333 * 100 = 68.33 degC: all the loss put in the chip
    assert figures["junction_temperature"]["value"].startswith("<=")
    assert number(figures["junction_temperature"]) == pytest.approx(68.33, rel=1e-3)
    # D = 3.3 / (4.5 * 0.9) = 81.48 %, at the lowest input
    assert number(figures["duty_cycle"]) == pytest.approx(81.48, rel=1e-3)
    assert "SLVA477C" in figures["duty_cycle"]["source"]
    # dIL = 3.3 * (5.5 - 3.3) / (5.5 * 500e3 * 10e-6) = 0.264 A, at the highest
    assert number(figures["ripple_current"]) == pytest.approx(0.264, rel=1e-3)
    assert figures["ripple_current"]["at"] == "v_in 5.5 V"
    # ISW = 0.264 / 2 + 0.5 = 0.632 A
    assert number(figures["peak_switch_current"]) == pytest.approx(0.632, rel=1e-3)
    # dVout <= 0.264 * (0.01 + 1 / (8 * 500e3 * 22e-6)) = 5.64 mV
    assert number(figures["ripple"]) == pytest.approx(0.00564, rel=1e-3)
    # Iin = 3.3 * 0.5 / (0.9 * 4.5) = 0.4074 A
    assert number(figures["input_current"]) == pytest.approx(0.4074, rel=1e-3)
    assert figures["efficiency"]["source"] == "stated: p. 9, figure 3"
    assert sheet["fails"] == [] and sheet["open"] == []
    assert len(sheet["meets"]) == 5


def test_a_buck_without_its_efficiency_says_what_to_give() -> None:
    params = {k: v for k, v in BUCK.items() if k != "efficiency"}
    (sheet,) = compare(
        {**REQUIREMENTS, "min_efficiency": "80%"},
        {"topology": "buck", "label": "U2", "params": params},
    )
    for name in ("dissipation", "junction_temperature", "efficiency", "duty_cycle"):
        assert sheet["figures"][name]["value"] == "unverified", name
    assert any("efficiency" in line for line in sheet["open"])
    assert any("U2's efficiency" in line for line in sheet["to_resolve"])
    assert sheet["fails"] == []


def test_a_buck_cannot_reach_an_output_above_its_lowest_input() -> None:
    (sheet,) = compare(
        {**REQUIREMENTS, "v_in": {"min": "3.0V", "max": "5.5V"}},
        {"topology": "buck", "params": BUCK},
    )
    assert "steps down only" in sheet["fails"][0]


def test_a_boost_fails_on_its_peak_switch_current() -> None:
    (sheet,) = compare(
        {"v_in": {"min": "3.0V", "max": "4.2V"}, "v_out": "5V", "i_out": "1A",
         "t_ambient": "40degC"},
        {
            "topology": "boost",
            "params": {
                "efficiency": "90%",
                "theta_ja": "70degC/W",
                "f_sw": "1MHz",
                "l": "2.2uH",
                "i_limit": "2A",
            },
        },
    )  # fmt: skip
    figures = sheet["figures"]
    # P = 5 * 1 * (1 / 0.9 - 1) = 0.5556 W; TJ <= 40 + 0.5556 * 70 = 78.89 degC
    assert number(figures["dissipation"]) == pytest.approx(0.5556, rel=1e-3)
    assert number(figures["junction_temperature"]) == pytest.approx(78.89, rel=1e-3)
    # D = 1 - 3.0 * 0.9 / 5 = 46 %, at the lowest input (SLVA372D)
    assert number(figures["duty_cycle"]) == pytest.approx(46.0, rel=1e-6)
    assert "SLVA372D" in figures["duty_cycle"]["source"]
    # dIL = 3.0 * 0.46 / (1e6 * 2.2e-6) = 0.6273 A
    assert number(figures["ripple_current"]) == pytest.approx(0.6273, rel=1e-3)
    # ISW = 0.6273 / 2 + 1 / (1 - 0.46) = 0.3136 + 1.8519 = 2.1655 A > 2 A
    assert number(figures["peak_switch_current"]) == pytest.approx(2.1655, rel=1e-3)
    assert any(line.startswith("switch current") for line in sheet["fails"])
    # Iin = 5 * 1 / (0.9 * 3.0) = 1.8519 A
    assert number(figures["input_current"]) == pytest.approx(1.8519, rel=1e-3)
    assert any("(t_j_max)" in line for line in sheet["to_resolve"])
    assert any("(d_max)" in line for line in sheet["to_resolve"])


def test_a_boost_cannot_hold_an_output_below_its_highest_input() -> None:
    (sheet,) = compare(REQUIREMENTS, {"topology": "boost"})
    assert "steps up only" in sheet["fails"][0]


def test_a_buck_boost_takes_its_ripple_from_the_datasheet() -> None:
    (sheet,) = compare(
        {**REQUIREMENTS, "v_in": {"min": "2.7V", "max": "5.5V"}, "max_ripple": "10mV"},
        {"topology": "buck-boost", "params": {"efficiency": "85%", "ripple": "15mV"}},
    )
    figures = sheet["figures"]
    assert sheet["topology"] == "buck_boost"
    # P = 3.3 * 0.5 * (1 / 0.85 - 1) = 0.29118 W
    assert number(figures["dissipation"]) == pytest.approx(0.29118, rel=1e-3)
    # Iin = 3.3 * 0.5 / (0.85 * 2.7) = 0.71895 A
    assert number(figures["input_current"]) == pytest.approx(0.71895, rel=1e-3)
    assert figures["ripple"]["source"] == "stated, with no source"
    assert any(line.startswith("ripple") for line in sheet["fails"])


CHARGE_PUMP_REQUIREMENTS = {
    "v_in": {"min": "3.0V", "max": "3.6V"},
    "v_out": "5V",
    "i_out": "50mA",
    "t_ambient": "25degC",
}


def test_a_charge_pump_draws_its_gain_times_the_output_current() -> None:
    (sheet,) = compare(
        CHARGE_PUMP_REQUIREMENTS,
        {
            "topology": "charge_pump",
            "params": {
                "gain": "2",
                "i_q": "1mA",
                "r_out": "10",
                "theta_ja": "150degC/W",
                "t_j_max": "125degC",
            },
        },
    )
    figures = sheet["figures"]
    # P = 3.6 * (2 * 0.05 + 0.001) - 5 * 0.05 = 0.3636 - 0.25 = 0.1136 W
    assert number(figures["dissipation"]) == pytest.approx(0.1136, rel=1e-3)
    # TJ <= 25 + 0.1136 * 150 = 42.04 degC
    assert number(figures["junction_temperature"]) == pytest.approx(42.04, rel=1e-3)
    # efficiency = 0.25 / 0.3636 = 68.76 %
    assert number(figures["efficiency"]) == pytest.approx(68.76, rel=1e-3)
    # headroom = 2 * 3.0 - 0.05 * 10 - 5 = 0.5 V
    assert number(figures["headroom"]) == pytest.approx(0.5, rel=1e-6)
    assert "conservation of charge" in figures["dissipation"]["source"]
    assert sheet["fails"] == []
    # Its output resistance drops too much at three times the figure:
    # 6 - 0.05 * 30 - 5 = -0.5 V.
    (weak,) = compare(
        CHARGE_PUMP_REQUIREMENTS,
        {"topology": "charge_pump", "params": {"gain": "2", "r_out": "30"}},
    )
    assert number(weak["figures"]["headroom"]) == pytest.approx(-0.5, rel=1e-6)
    assert any(line.startswith("reaches v_out") for line in weak["fails"])


def test_a_charge_pump_with_no_gain_is_unverified() -> None:
    (sheet,) = compare(CHARGE_PUMP_REQUIREMENTS, {"topology": "charge_pump"})
    assert sheet["figures"]["dissipation"]["value"] == "unverified"
    assert any("(gain)" in line for line in sheet["to_resolve"])


def test_a_divider_follows_its_input_and_its_load() -> None:
    fixed = {"v_in": "5V", "v_out": "2.5V", "i_out": "1mA", "v_out_tolerance": "5%"}
    (sheet,) = compare(
        fixed, {"topology": "divider", "params": {"r_top": "2k", "r_bottom": "10k"}}
    )
    figures = sheet["figures"]
    # The load is 2.5 / 1e-3 = 2500 ohm; 10k || 2500 = 2000 ohm, so
    # Vout = 5 * 2000 / (2000 + 2000) = 2.5 V.
    assert number(figures["output_low"]) == pytest.approx(2.5, rel=1e-9)
    # Iin = (5 - 2.5) / 2000 = 1.25 mA: 6.25 mW in, 2.5 mW out.
    assert number(figures["dissipation"]) == pytest.approx(3.75e-3, rel=1e-6)
    assert number(figures["efficiency"]) == pytest.approx(40.0, rel=1e-6)
    assert figures["output_spread"]["value"] == ">= 0 %"
    assert sheet["fails"] == []
    assert figures["parts"]["value"] == "2"
    # Across 4.5 to 5.5 V no choice of resistors holds 5 %: the output
    # spans at least (5.5 - 4.5) / (5.5 + 4.5) = 10 % either side.
    (ranged,) = compare(
        {**fixed, "v_in": {"min": "4.5V", "max": "5.5V"}}, {"topology": "divider"}
    )
    assert ranged["figures"]["output_spread"]["value"] == ">= 10 %"
    assert any(line.startswith("v_out tolerance") for line in ranged["fails"])


def test_no_candidate_is_chosen() -> None:
    result = compare_options(
        read_requirements(REQUIREMENTS),
        [read_candidate({"topology": t}) for t in ("linear", "buck", "boost")],
    )
    assert "No candidate is chosen" in result["basis"]
    assert [c["topology"] for c in result["candidates"]] == ["linear", "buck", "boost"]
    assert all("chosen" not in c and "winner" not in c for c in result["candidates"])


@pytest.mark.parametrize(
    ("requirements", "candidate", "message"),
    [
        (REQUIREMENTS, {"topology": "flyback"}, "no topology 'flyback'"),
        (REQUIREMENTS, {"topology": "linear", "params": {"l": "1uH"}}, "takes"),
        (REQUIREMENTS, {"topology": "buck", "params": {"wobble": "1"}}, "wobble"),
        (REQUIREMENTS, {"topology": "buck", "params": {"f_sw": "500"}}, "f_sw"),
        ({**REQUIREMENTS, "v_out": "-5V"}, {"topology": "linear"}, "negative rail"),
        ({"v_out": "3.3V", "i_out": "1A"}, {"topology": "linear"}, "need v_in"),
    ],
)
def test_input_that_is_not_a_supply_is_refused(
    requirements: dict[str, Any], candidate: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        compare(requirements, candidate)


def test_no_candidates_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one"):
        compare_options(read_requirements(REQUIREMENTS), [])
