# These tests change plain JSON data, which a strict type checker cannot follow.
# pyright: reportUnknownLambdaType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from minilib import ldo, make_index

from kairo.accuracy.report import NOTHING_CHECKED, accuracy_report
from kairo.design_tools import (
    MAX_ROUNDS,
    STALL_ROUNDS,
    DesignTools,
    _pages,  # pyright: ignore[reportPrivateUsage]
    _value_and_tolerance,  # pyright: ignore[reportPrivateUsage]
)
from kairo.ir import Design
from kairo.ir.text import write_text
from kairo.kicad.cli import KicadCli
from kairo.server import TIERS, TOOL_DOCS, Settings, Workspace, build_server

TESTS = Path(__file__).resolve().parent.parent
FAKE = TESTS / "fakes" / "fake_kicad_cli.py"


@pytest.fixture
def tools(tmp_path: Path) -> DesignTools:
    libraries = tmp_path / "libraries"
    libraries.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings((root,), tmp_path / "cache", tier="write")
    # KiCad is stood in for by a program that is never asked anything here:
    # these tests stop before a file is written.
    cli = KicadCli((sys.executable, str(FAKE), "silent"), temp_root=tmp_path)
    return DesignTools(Workspace(settings, cli=cli, index=make_index(libraries)))


def folder(tmp_path: Path, name: str = "ldo") -> str:
    return str(tmp_path / "root" / name)


def test_each_tier_offers_its_tools_and_those_below() -> None:
    def offered(tier: str) -> set[str]:
        settings = Settings((Path.cwd(),), Path.cwd() / "unused", tier=tier)
        return {tool.name for tool in asyncio.run(build_server(settings).list_tools())}

    read, propose, write = (offered(tier) for tier in TIERS)
    assert read < propose < write == set(TOOL_DOCS)
    assert read == {"project", "library", "parts", "server"}
    assert propose - read == {"calc", "analyze"}
    assert write - propose == {"design", "schematic", "board"}
    for name, doc in TOOL_DOCS.items():
        assert doc.tier in TIERS, name
    with pytest.raises(ValueError, match="tier must be one of"):
        build_server(Settings((Path.cwd(),), Path.cwd(), tier="admin"))


def test_compare_options_reads_text_and_refuses_what_it_cannot_read(
    tools: DesignTools,
) -> None:
    result = tools.compare_options(
        {"v_in": {"min": "4.5V", "max": "5.5V"}, "v_out": "3.3V", "i_out": "0.5A"},
        [{"topology": "ldo", "label": "U1"}, {"topology": "buck", "label": "U2"}],
    )
    assert [c["label"] for c in result["candidates"]] == ["U1", "U2"]
    # P >= (5.5 - 3.3) * 0.5 = 1.1 W with the quiescent current not given.
    assert result["candidates"][0]["figures"]["dissipation"]["value"] == ">= 1.1 W"
    with pytest.raises(ToolError, match=r"E_OPTIONS_INPUT.*no topology 'sepic'"):
        tools.compare_options(
            {"v_in": "5V", "v_out": "3.3V", "i_out": "1A"}, [{"topology": "sepic"}]
        )
    with pytest.raises(ToolError, match=r"E_OPTIONS_INPUT: i_out: .*expected A"):
        tools.compare_options(
            {"v_in": "5V", "v_out": "3.3V", "i_out": "1V"}, [{"topology": "buck"}]
        )


def test_calc_runs_a_cited_formula_and_never_invents_a_tolerance(
    tools: DesignTools,
) -> None:
    result = tools.calc(
        "led_current",
        {
            "v_supply": {
                "value": "3.3V",
                "tolerance": "2%",
                "source": "U1 datasheet p.4",
            },
            "v_f": "2.0V",
            "r": {"value": "1k", "tolerance": "1%"},
        },
    )
    assert (result["status"], result["value"]) == ("ok", "0.0013 A")
    assert result["corners"] == {
        "status": "unverified",
        "missing": ["no tolerance on v_f"],
    }
    assert result["accuracy"]["status"] == "unverified"
    sources = {t["parameter"]: t["source"] for t in result["accuracy"]["tolerances"]}
    assert sources == {
        "v_supply": "U1 datasheet p.4",
        "v_f": "missing",
        "r": "user-stated",
    }
    with pytest.raises(ToolError, match=r"E_CALC_UNKNOWN.*led_current"):
        tools.calc("magic", {})
    with pytest.raises(ToolError, match=r"E_CALC_INPUT.*no input 'volts'"):
        tools.calc("led_current", {"volts": "3V"})
    with pytest.raises(ToolError, match=r"E_CALC_INPUT: r: .*expected ohm"):
        tools.calc("led_current", {"v_supply": "3.3V", "v_f": "2V", "r": "1kV"})
    with pytest.raises(ToolError, match="v_supply must be above v_f"):
        tools.calc("led_current", {"v_supply": "1V", "v_f": "2V", "r": "1k"})


def test_calc_reads_a_tolerance_written_after_its_value(tools: DesignTools) -> None:
    # The BMS work of 2026-10-16 wrote "0.3m 1%" and was refused: only the
    # object form carried a tolerance.
    result = tools.calc(
        "led_current", {"v_supply": "3.3V +/-2%", "v_f": "2.0V 10%", "r": "1k 1%"}
    )
    assert result["corners"]["status"] != "unverified"
    tolerances = {
        t["parameter"]: t["tolerance"] for t in result["accuracy"]["tolerances"]
    }
    assert tolerances == {"v_supply": "2%", "v_f": "10%", "r": "1%"}
    # A percentage on its own is a value, not a tolerance.
    assert _value_and_tolerance("90%") == {"value": "90%"}
    with pytest.raises(ToolError, match=r"E_CALC_INPUT: r: .*'10k 1%'"):
        tools.calc("led_current", {"v_supply": "3.3V", "v_f": "2V", "r": "1kV"})


def test_pages_may_be_a_number_or_text() -> None:
    assert _pages(5) == [5]
    assert _pages("5-7, 9") == [5, 6, 7, 9]
    assert _pages([2, 3]) == [2, 3]
    with pytest.raises(ToolError, match="E_PAGES_INVALID"):
        _pages("page five")


def test_a_plan_checks_everything_and_writes_nothing(
    tools: DesignTools, tmp_path: Path
) -> None:
    plan = tools.plan_design(ldo())
    assert plan["can_apply"] is True
    assert plan["preview"]["paper"] == "A4" and plan["preview"]["connected_pins"] == 13
    assert plan["verifier"]["layers"]["L2"]["status"] == "pass"
    assert plan["verifier"]["layers"]["L3"]["status"] == "not run"
    assert plan["unverified"] == ["max_junction_temp", "regulator_stability"]
    assert list((tmp_path / "root").iterdir()) == []

    wrong = ldo()
    wrong["connections"]["VIN_5V"][1] = "U1.VIN"
    plan = tools.plan_design(wrong)
    assert plan["can_apply"] is False and plan["preview"] is None
    assert plan["verifier"]["findings"][0]["code"] == "E_PIN_UNKNOWN"

    open_pin = ldo()
    open_pin["connections"]["VIN_5V"].remove("U1.VI")
    plan = tools.plan_design(open_pin)
    assert plan["can_apply"] is False
    assert plan["verifier"]["findings"][0]["code"] == "E_POWER_PIN_UNCONNECTED"


def test_a_malformed_design_names_the_fields(tools: DesignTools) -> None:
    bad = ldo()
    bad["nets"]["+3V3"]["voltage"] = "3.3"
    bad["loads"][0]["current"] = 300
    with pytest.raises(ToolError) as caught:
        tools.plan_design(bad)
    message = str(caught.value)
    assert message.startswith("E_DESIGN_INVALID")
    assert "nets.+3V3.voltage" in message and "loads.0.current" in message
    assert "library (action 'schema', part 'design')" in message


def test_a_figure_beside_lib_id_is_pointed_to_params(tools: DesignTools) -> None:
    bad = ldo()
    bad["components"]["R1"]["p_rating"] = "0.1W"
    bad["components"]["R1"]["colour"] = "blue"
    with pytest.raises(ToolError) as caught:
        tools.plan_design(bad)
    message = str(caught.value)
    assert "write it as components.R1.params.p_rating" in message
    # A key that is no parameter is not sent there.
    assert "components.R1.colour: Extra inputs are not permitted" in message


def test_a_requirement_nested_under_its_type_is_shown_flat(
    tools: DesignTools,
) -> None:
    bad = ldo()
    bad["requirements"] = [
        # Both nestings a model sent in the run of 2026-11-08.
        {"type": {"max_rail_current": {"net": "+3V3", "value": "0.3A"}}},
        {"max_ripple": {"net": "+3V3", "value": "10mV"}},
        {"type": "no_such_check"},
    ]
    with pytest.raises(ToolError) as caught:
        tools.plan_design(bad)
    message = str(caught.value)
    assert (
        "requirements.0: a requirement is one flat object with its type as text; "
        'write it as {"type":"max_rail_current","net":"+3V3","value":"0.3A"}'
    ) in message
    assert 'write it as {"type":"max_ripple","net":"+3V3","value":"10mV"}' in message
    # A type that is not nested is left to the plain message.
    assert "requirements.2: Input tag 'no_such_check'" in message


def test_a_quantity_written_as_value_and_unit_is_read_as_the_quantity(
    tools: DesignTools,
) -> None:
    # A local model wrote every quantity this way, as {"unit": "V", "value": 5}.
    as_text = tools.plan_design(ldo())
    as_objects = ldo()
    as_objects["nets"]["VIN_5V"]["voltage"] = {"unit": "V", "value": 5}
    as_objects["components"]["R1"]["params"] = {
        "p_rating": {"value": 0.125, "unit": "W"},
        "tolerance": {"value": 1, "unit": "%"},
    }
    as_objects["components"]["C1"]["value"] = {"value": 1e-05, "unit": "F"}
    got = tools.plan_design(as_objects)
    assert got["preview"] == as_text["preview"]
    assert got["requirements"] == as_text["requirements"]
    assert got["unverified"] == as_text["unverified"]
    assert got["can_apply"] == as_text["can_apply"]
    # Anything else with a value key is left as it is: here the schema
    # refuses an object for a net's voltage that is not just these two.
    odd = ldo()
    odd["nets"]["VIN_5V"]["voltage"] = {"value": 5, "unit": "V", "note": "x"}
    with pytest.raises(ToolError, match=r"nets.VIN_5V.voltage"):
        tools.plan_design(odd)
    # A true or false is not a number.
    flag = ldo()
    flag["nets"]["VIN_5V"]["voltage"] = {"value": True, "unit": "V"}
    with pytest.raises(ToolError, match=r"nets.VIN_5V.voltage"):
        tools.plan_design(flag)


def test_a_pin_listing_its_nets_is_read_as_each_nets_pin(
    tools: DesignTools,
) -> None:
    # A model wrote "D1.K": ["GND"], and after being given the exact line
    # to write instead, wrote such an entry seven more times. The entry
    # says the same join as "GND": [..., "D1.K"], so it is read that way
    # and the reply says so.
    backwards = ldo()
    backwards["connections"]["GND"].remove("D1.K")
    backwards["connections"]["D1.K"] = ["GND"]
    plan = tools.plan_design(backwards)
    assert plan["can_apply"] == tools.plan_design(ldo())["can_apply"]
    turned = [
        f for f in plan["verifier"]["findings"] if f["code"] == "W_CONNECTION_TURNED"
    ]
    assert len(turned) == 1
    assert "D1.K on GND" in turned[0]["message"]
    # Turned onto a second net, the pin is on two nets, refused as ever.
    twice = ldo()
    twice["connections"]["D1.K"] = ["LED_A"]
    with pytest.raises(ToolError) as caught:
        tools.plan_design(twice)
    assert "D1.K is on both" in str(caught.value)
    # A key that is no pin of the design is refused as before, since what
    # was meant is not known.
    unknown = ldo()
    unknown["connections"]["Q9.B"] = ["GND"]
    with pytest.raises(ToolError) as caught:
        tools.plan_design(unknown)
    assert "'GND' is not REF.PIN" in str(caught.value)
    assert "not each pin's nets" not in str(caught.value)


def test_a_pin_listing_pins_is_answered_with_a_net_to_name(
    tools: DesignTools,
) -> None:
    # A model wrote "R1.2": ["D1.A"]; told only how a pin joins a net, it
    # moved R1.2 to GND and then left it unconnected.
    direct = ldo()
    del direct["nets"]["LED_A"]
    del direct["connections"]["LED_A"]
    direct["connections"]["R1.2"] = ["D1.A"]
    with pytest.raises(ToolError) as caught:
        tools.plan_design(direct)
    message = str(caught.value)
    assert "pins join through a net" in message
    assert '"R1_2": ["R1.2", "D1.A"]' in message
    assert '"R1_2": {"role": "signal"}' in message
    # Pins and nets mixed is not guessed at.
    mixed = ldo()
    mixed["connections"]["R1.2"] = ["D1.A", "GND"]
    with pytest.raises(ToolError) as caught:
        tools.plan_design(mixed)
    assert "pins join through a net" not in str(caught.value)


def test_a_design_may_come_as_text(tools: DesignTools) -> None:
    as_json = tools.plan_design(ldo())
    text = write_text(Design.model_validate(ldo()))
    assert "R1 resistor" in text and "net VIN_5V power" in text
    as_text = tools.plan_design(text)
    for key in ("can_apply", "preview", "requirements", "unverified", "verifier"):
        assert as_text[key] == as_json[key]


def test_unreadable_text_is_refused_line_by_line(tools: DesignTools) -> None:
    with pytest.raises(ToolError) as caught:
        tools.plan_design("design d\nnet A: R1.1\nR1 resistr 10k\nR2 widget\n")
    message = str(caught.value)
    assert message.startswith("E_TEXT_INVALID: line 3: R1: 'resistr' is not a kind")
    assert "; line 4: R2: 'widget' is not a kind" in message
    assert "A design as text is one statement a line" in message


def test_a_text_design_that_does_not_validate_names_the_line(
    tools: DesignTools,
) -> None:
    with pytest.raises(ToolError) as caught:
        tools.plan_design(
            "design d\nnet A power: R1.1\nnet G ground: R1.2\n"
            "R1 resistor 10k tolerance=lots\n"
        )
    message = str(caught.value)
    assert message.startswith("E_DESIGN_INVALID: line 2 (nets.A): ")
    assert "line 4 (components.R1)" in message
    assert "A design as text is one statement a line" in message


def test_the_wiring_is_reported_first_in_one_block(tools: DesignTools) -> None:
    wired = tools.plan_design(ldo())
    assert next(iter(wired)) == "connectivity"
    assert wired["connectivity"] == {"settled": True}
    # The miss a model made: R1.2 joined to D1.A with no net, written here
    # as both left off; and a net left with one pin.
    loose = ldo()
    del loose["connections"]["LED_A"]
    loose["connections"]["GND"].remove("D1.K")
    loose["connections"]["GND"].append("D1.A")
    loose["connections"]["+3V3"].remove("R1.1")
    loose["connections"]["LED_A"] = ["R1.1"]
    plan = tools.plan_design(loose)
    assert next(iter(plan)) == "connectivity"
    wiring = plan["connectivity"]
    assert wiring["settled"] is False
    assert wiring["on_no_net"] == ["R1.2", "D1.K"]
    assert wiring["one_pin_nets"] == {"LED_A": "R1.1"}
    assert wiring["summary"].startswith(
        "R1.2 and D1.K are on no net; net LED_A has only R1.1. "
    )
    # A pin left open on purpose is not listed.
    loose["no_connect"] = ["D1.K"]
    assert tools.plan_design(loose)["connectivity"]["on_no_net"] == ["R1.2"]


def test_a_draft_checks_only_the_wiring(tools: DesignTools) -> None:
    draft = """\
design ldo_3v3
net VIN_5V power: J1.Pin_1 U1.VI C1.1
net +3V3 power: U1.VO C2.1 R1.1
net GND ground: J1.Pin_2 U1.GND C1.2 C2.2
net LED_A: R1.2
J1 Device:Conn
U1 Reg:REG-3.3
C1 capacitor
C2 capacitor
R1 resistor
D1 led
"""
    # Without draft, a power net with no voltage is refused.
    with pytest.raises(ToolError, match="a power net needs its nominal voltage"):
        tools.plan_design(draft)
    plan = tools.plan_design(draft, draft=True)
    assert set(plan) == {"draft", "connectivity", "next"}
    assert plan["connectivity"]["on_no_net"] == ["D1.K", "D1.A"]
    assert plan["connectivity"]["one_pin_nets"] == {"LED_A": "R1.2"}
    assert plan["next"].startswith("settle the wiring")
    settled = draft.replace("LED_A: R1.2", "LED_A: R1.2 D1.A").replace(
        "C1.2 C2.2", "C1.2 C2.2 D1.K"
    )
    plan = tools.plan_design(settled, draft=True)
    assert plan["connectivity"] == {"settled": True}
    assert plan["next"].startswith("give the values, voltages and requirements")
    # A pin name the library does not have is the wiring's to report too.
    wrong = tools.plan_design(settled.replace("U1.VI ", "U1.VIN "), draft=True)
    assert wrong["connectivity"] is None
    assert wrong["verifier"]["findings"][0]["code"] == "E_PIN_UNKNOWN"


def test_the_power_tree_and_accuracy_report_name_what_to_supply(
    tools: DesignTools,
) -> None:
    tree = tools.analyze_power_tree(ldo())
    assert tree["rails"]["+3V3"]["current"] == "301.3 mA"
    assert tree["rails"]["VIN_5V"]["current"] == ">= 301.3 mA"
    # J1 is in no connector library here, so it is not taken to be empty.
    assert [u["part"] for u in tree["rails"]["VIN_5V"]["unknown"]] == ["J1", "U1"]
    assert tree["regulators"] == [
        {"ref": "U1", "kind": "linear", "from": "VIN_5V", "makes": "+3V3"}
    ]
    report = tools.accuracy_report(ldo())
    # The test design turns Kairo's default margins off, and says so.
    assert report["policies"] == [
        "Margins: only tolerances the design states were used; Kairo's "
        "default margins are turned off."
    ]
    with_policy = tools.accuracy_report(
        {**ldo(), "policy": {"margins": "stated", "theta_ja_margin": "20%"}}
    )
    assert len(with_policy["policies"]) == 2
    assert "plus 20%" in with_policy["policies"][1]
    assert "not a pass against a datasheet limit" in with_policy["policies"][1]
    assert list(report)[:3] == ["design", "status", "to_resolve"]
    assert report["status"] == "unverified"
    assert report["counts"] == {
        "pass": 1,
        "fail": 0,
        "unverified": 2,
        "pass_on_default_margins": 0,
    }
    first = report["to_resolve"][0]
    assert "quiescent current (i_q)" in first["supply"]
    assert first["resolves"] == ["requirement 1: max_junction_temp (U1)"]
    assert {
        "ref": "R1",
        "parameter": "value",
        "tolerance": "1%",
        "source": "user-stated",
    } in (report["tolerances"])


def test_an_unmeetable_requirement_is_refused_with_the_arithmetic(
    tools: DesignTools, tmp_path: Path
) -> None:
    heavy = ldo()
    heavy["loads"][0]["current"] = "900mA"
    result = tools.apply_design(heavy, folder(tmp_path))
    assert result["written"] is False
    assert result["code"] == "E_REQUIREMENT_UNSATISFIABLE"
    assert "do not drop or loosen" in result["message"]
    (failed,) = result["failed_requirements"]
    assert failed["type"] == "max_junction_temp" and failed["status"] == "fail"
    # 40 + (5 - 3.3) * 0.9013 * 90 = 177.9 degC against 125.
    assert "177.9 degC" in failed["summary"] and "125 degC" in failed["summary"]
    (arithmetic,) = failed["arithmetic"]
    assert arithmetic["equation"].startswith("TJ = TA +")
    assert arithmetic["inputs"]["Iout"].startswith("0.9013 A")
    assert not (tmp_path / "root" / "ldo").exists()


def led_across() -> dict[str, Any]:
    """A model's indicator: resistor and LED side by side across a 5 V rail."""
    return {
        "design": "led",
        "nets": {
            "VIN": {"role": "power", "voltage": "5V"},
            "GND": {"role": "ground"},
        },
        "components": {
            "R1": {
                "lib_id": "Device:R",
                "value": "330",
                "params": {"tolerance": "1%", "p_rating": "0.1W"},
            },
            "D1": {"lib_id": "Device:LED", "params": {"v_f": "2.0V"}},
        },
        "connections": {"VIN": ["R1.1", "D1.A"], "GND": ["R1.2", "D1.K"]},
        "requirements": [
            {"type": "max_component_power", "component": "R1", "derating": "50%"}
        ],
    }


def test_a_refused_write_says_what_the_review_found(
    tools: DesignTools, tmp_path: Path
) -> None:
    # KiCad passes the LED across the rail as wired; only the review says
    # it has nothing to limit its current, so the answer has to carry it.
    result = tools.apply_design(led_across(), folder(tmp_path, "led"))
    assert result["code"] == "E_REQUIREMENT_UNSATISFIABLE"
    listed = result["review"]["faults"]["listed"]
    assert [(r["code"], r["where"]) for r in listed] == [("R_LED_ACROSS_RAIL", "D1")]
    # A design the review has nothing to say about carries no review.
    heavy = ldo()
    heavy["loads"][0]["current"] = "900mA"
    assert "review" not in tools.apply_design(heavy, folder(tmp_path))


def test_a_requirement_dropped_after_it_failed_is_named(tools: DesignTools) -> None:
    # Told the requirement failed, a model deleted it and applied, and the
    # write said verified. Only the user may drop or loosen one.
    failing = tools.plan_design(led_across())
    assert failing["can_apply"] is False
    assert "do not drop or loosen the requirement" in failing["message"]
    assert "dropped" not in failing
    dropped = led_across()
    del dropped["requirements"]
    plan = tools.plan_design(dropped)
    (line,) = plan["dropped"]
    assert '"max_component_power"' in line and "Only the user may" in line
    # The report a write would save is not verified while one is missing.
    report = accuracy_report(Design.model_validate(dropped), [], [line])
    assert report.status == "unverified"
    assert [item["supply"] for item in report.to_resolve] == [line, NOTHING_CHECKED]
    # Another design's requirements are its own.
    other = led_across()
    other["design"] = "other"
    del other["requirements"]
    assert "dropped" not in tools.plan_design(other)


def test_a_rail_with_one_pin_asks_for_its_source_and_is_not_dropped(
    tools: DesignTools,
) -> None:
    # A model built the right series string but left out the connector, so
    # each rail held one pin. Told it could list such a pin under
    # no_connect, it deleted both rails and applied a circuit with no supply.
    series = led_across()
    series["nets"]["LED_A"] = {"role": "signal"}
    series["connections"] = {
        "VIN": ["R1.1"],
        "LED_A": ["R1.2", "D1.A"],
        "GND": ["D1.K"],
    }
    plan = tools.plan_design(series)
    summary = plan["connectivity"]["summary"]
    assert "VIN is a rail with only R1.1: it lacks what supplies it" in summary
    assert "do not remove GND or leave D1.K open" in summary
    assert "no_connect" not in summary
    hints = {
        f["where"]["net"]: f["fix_hint"]
        for f in plan["verifier"]["findings"]
        if f["code"] == "E_NET_SINGLE_PIN"
    }
    assert set(hints) == {"VIN", "GND"}
    assert all("connector or regulator" in hint for hint in hints.values())
    # The cure the model took is named as rails dropped.
    gutted = led_across()
    gutted["nets"] = {"LED_A": {"role": "signal"}}
    gutted["connections"] = {"LED_A": ["R1.2", "D1.A"]}
    gutted["no_connect"] = ["R1.1", "D1.K"]
    dropped = tools.plan_design(gutted)["dropped"]
    assert [line.split(" {")[0] for line in dropped] == [
        "An earlier attempt at this design had the rail",
        "An earlier attempt at this design had the rail",
    ]
    assert '"VIN"' in dropped[0] and '"GND"' in dropped[1]


def test_failed_attempts_that_do_not_improve_are_stopped(
    tools: DesignTools, tmp_path: Path
) -> None:
    wrong = ldo()
    wrong["connections"]["VIN_5V"][1] = "U1.VIN"
    target = folder(tmp_path)
    results = [tools.apply_design(wrong, target) for _ in range(STALL_ROUNDS + 1)]
    # The first attempt sets the score to beat; the next three do not beat it.
    assert [r["stop"] for r in results] == [False, False, False, True]
    assert results[-1]["attempts"]["without_improvement"] == STALL_ROUNDS
    assert "tell them" in results[-1]["message"]
    with pytest.raises(ToolError, match="E_NO_PROGRESS"):
        tools.apply_design(wrong, target)
    # Even a correct design is refused now: the user has to be consulted.
    with pytest.raises(ToolError, match=r"E_NO_PROGRESS.*tell the user"):
        tools.apply_design(ldo(), target)
    # Another project is not affected.
    other = tools.apply_design(wrong, folder(tmp_path, "other"))
    assert other["stop"] is False
    assert not (tmp_path / "root" / "ldo").exists()


def test_there_is_a_hard_limit_on_attempts(
    tools: DesignTools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kairo.design_tools as module

    # With the stall rule out of the way, the count alone stops it.
    monkeypatch.setattr(module, "STALL_ROUNDS", 10_000)
    wrong = ldo()
    wrong["connections"]["VIN_5V"][1] = "U1.VIN"
    target = folder(tmp_path)
    results = [tools.apply_design(wrong, target) for _ in range(MAX_ROUNDS)]
    assert results[-1]["stop"] is True
    assert results[-1]["attempts"] == {
        "made": MAX_ROUNDS,
        "limit": MAX_ROUNDS,
        "without_improvement": MAX_ROUNDS - 1,
    }
    with pytest.raises(ToolError, match="E_ROUND_LIMIT"):
        tools.apply_design(wrong, target)


#: The tools whose design or operations a model may send as JSON text.
TEXT_ARGUMENTS = {
    "analyze": ("design",),
    "design": ("design", "operations"),
    "schematic": ("operations",),
    "board": ("design",),
}


def test_a_design_sent_as_json_text_is_read_as_the_object(
    tools: DesignTools, tmp_path: Path
) -> None:
    # A local model sent apply_design its design as one JSON string, and the
    # tool's argument check refused it before Kairo saw it.
    as_object = tools.plan_design(ldo())
    as_text = tools.plan_design(json.dumps(ldo()))
    assert as_text["can_apply"] is True
    assert as_text["preview"] == as_object["preview"]
    # A closing brace too many, as a model's had twice running, adds nothing
    # to the design: it is read as the design.
    surplus = tools.plan_design(json.dumps(ldo()) + "}\n")
    assert surplus["preview"] == as_object["preview"]
    # Text that is not JSON is refused saying where it breaks: anything
    # after the design but closing brackets is data that was meant.
    broken = json.dumps(ldo()) + ', "x": 1}'
    with pytest.raises(ToolError) as caught:
        tools.plan_design(broken)
    message = str(caught.value)
    assert message.startswith("E_JSON_INVALID: design")
    assert f"character {len(broken) - 9}" in message
    with pytest.raises(ToolError, match=r"E_JSON_INVALID: design .*an object"):
        tools.plan_design("[1, 2]")
    # Operations are read the same way, before the project is looked for.
    target = folder(tmp_path)
    with pytest.raises(ToolError, match=r"E_JSON_INVALID: operations .*a list"):
        tools.edit_design(target, '{"op": "remove"}')
    with pytest.raises(ToolError, match="E_NO_SESSION"):
        tools.edit_design(target, '[{"op": "remove", "ref": "D1"}]')


def test_the_server_lets_a_design_or_operations_through_as_text(
    tmp_path: Path,
) -> None:
    settings = Settings((tmp_path,), tmp_path / "cache", tier="write")
    listed: Any = asyncio.run(build_server(settings).list_tools())
    schemas = {tool.name: tool.input_schema for tool in listed}
    for name, arguments in TEXT_ARGUMENTS.items():
        for argument in arguments:
            kinds = {
                option.get("type")
                for option in schemas[name]["properties"][argument]["anyOf"]
            }
            assert "string" in kinds, (name, argument)


def test_only_projects_this_server_built_can_be_edited_or_undone(
    tools: DesignTools, tmp_path: Path
) -> None:
    target = folder(tmp_path)
    for call in (
        lambda: tools.edit_design(target, [{"op": "remove", "ref": "D1"}]),
        lambda: tools.undo(target),
        lambda: tools.verify_design(target),
    ):
        with pytest.raises(ToolError, match="E_NO_SESSION"):
            call()
    with pytest.raises(ToolError, match="E_PATH_NOT_ALLOWED"):
        tools.apply_design(ldo(), str(tmp_path / "elsewhere"))


def test_the_schema_tool_gives_the_shape(tools: DesignTools) -> None:
    schema = tools.design_schema()
    # What writing a design needs; the edit operations are asked for apart.
    assert set(schema) == {
        "design",
        "example",
        "parameters",
        "rules",
        "notation",
        "more",
    }
    assert set(tools.design_schema("patch")) == {
        "notation",
        "patch_operations",
        "more",
    }
    # The short parts lead, so a client that cuts a long answer keeps them.
    assert list(schema)[:3] == ["example", "parameters", "rules"]
    # No part gives everything: at 32,947 characters it overran a small
    # model's context, and the model asked for it in every design.
    with pytest.raises(ToolError, match="A new design needs only design"):
        tools.design_schema("all")
    with pytest.raises(ToolError, match="E_SCHEMA_PART"):
        tools.design_schema("everything")
    # Small enough to read once: it was 18,083 characters before the
    # edit operations were split off and the padding taken out.
    # Each kind of requirement added since costs about 400 characters;
    # max_rail_current 465, and programmed_current, the latest, 1,061, as
    # either of its bounds may be left out and it brings two parameters.
    # On 2026-10-16 a net's range and surges, pin ratings and the setting
    # requirement took it from 14,526 to 17,108 (BMS gaps 12 and 19).
    # On 2026-10-23 sheets and the title block took it to 18,601; the board
    # (with its net classes and maker's rules, 5,225) then moved to part
    # "board", leaving 18,875.
    # A design's rationale, which a review shows beside the drawing, 580.
    # On 2026-11-08 each type became a line per field rather than JSON
    # Schema, 18,925 to 12,304: a small model read it on every turn.
    assert len(json.dumps(schema)) < 13_000
    assert "NetClass" not in json.dumps(schema)
    board = tools.design_schema("board")
    assert {"Board", "NetClass", "FabRules", "Pour"} <= set(board["board"])
    text = json.dumps(schema["design"])
    assert "$defs" not in text and "  " not in text
    # Nothing a field means was dropped with the padding.
    assert "Where the params came from" in text
    assert schema["parameters"]["regulator"].startswith("linear | switching")


def test_every_tool_description_is_complete() -> None:
    settings = Settings((Path.cwd(),), Path.cwd() / "unused", tier="write")
    listed: Any = asyncio.run(build_server(settings).list_tools())
    for tool in listed:
        doc = TOOL_DOCS[tool.name]
        for part in (doc.what, doc.needs, doc.limits, doc.not_for):
            assert len(part) > 5, tool.name
        for label in ("\nNeeds: ", "\nLimits: ", "\nNot for: "):
            assert label in tool.description
    # The write tools say when to stop.
    assert "stop and tell the user" in TOOL_DOCS["design"].limits


def test_the_tool_listing_stays_lean() -> None:
    # Every session that loads Kairo pays for the listing: consolidating to
    # 9 domain tools cut the write-tier wire size below 9,500 chars.
    settings = Settings((Path.cwd(),), Path.cwd() / "unused", tier="write")
    server = build_server(settings)
    listed: Any = asyncio.run(server.list_tools())
    wire = sum(
        len(tool.model_dump_json(by_alias=True, exclude_none=True)) for tool in listed
    )
    assert wire < 9_500
    for tool in listed:
        text = json.dumps(tool.input_schema)
        assert '"title"' not in text and '{"type": "null"}' not in text, tool.name
        assert tool.output_schema is None, tool.name
    # Calls are still validated against the full schema.
    with pytest.raises(ToolError, match="valid string"):
        asyncio.run(
            server.call_tool("parts", {"action": "find", "kind": 3, "value": "1k"})
        )


def test_the_accuracy_report_says_what_a_simulation_would_rest_on(
    tools: DesignTools,
) -> None:
    simulation = tools.accuracy_report(ldo())["simulation"]
    # Nothing was simulated to say this, and the report says so first.
    assert next(iter(simulation)) == "nothing_was_simulated"
    models = {m["ref"]: m["fidelity"] for m in simulation["models"]}
    assert models["U1"] == "behavioural" and models["C1"] in (
        "primitive",
        "bias-adjusted",
    )
    assert {e["name"] for e in simulation["engines"]} == {"ngspice", "xyce"}
    for engine in simulation["engines"]:
        assert engine["installed"] in (True, False)
        if engine["installed"]:
            assert isinstance(engine["validated"], bool) and engine["version"]
        else:
            assert "searched" in engine["detail"]
    assert simulation["second_simulator"] is all(
        e["installed"] for e in simulation["engines"]
    )
    # Every value a worst case would need a tolerance for is named.
    assert all("to_resolve" in v for v in simulation["values_with_no_tolerance"])
    assert simulation["thresholds"]["changed_by_the_project"] is False
    assert simulation["thresholds"]["agreement_between_runs_and_simulators"]["V"] == (
        "0.1% of the number"
    )
    # A design with no ground net cannot be made into a circuit, and the
    # rest of the report is still given.
    design = ldo()
    design["nets"]["GND"]["role"] = "signal"
    report = tools.accuracy_report(design)
    assert "no ground net" in report["simulation"]["unavailable"]
    assert "status" in report


def test_a_reopened_design_tools_instance_recovers_persisted_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kairo.build
    from kairo.build import BuildResult
    from kairo.verify.report import make_report

    libraries = tmp_path / "libraries"
    libraries.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings((root,), tmp_path / "cache", tier="write")
    cli = KicadCli((sys.executable, str(FAKE), "silent"), temp_root=tmp_path)
    index = make_index(libraries)

    def build(design: Design, out_folder: Path, *_: Any, **kw: Any) -> BuildResult:
        files = {
            f"{design.design}.kicad_pro": "{}\n",
            f"{design.design}.kicad_sch": "(kicad_sch)\n",
            **kw["extra"],
        }
        report = kw["session"].write(files)
        return BuildResult(
            True,
            make_report([], ["L0", "L1", "L2", "L3", "L4"]),
            (),
            None,
            report.changes,
        )

    monkeypatch.setattr(kairo.build, "build_project", build)

    first = DesignTools(Workspace(settings, cli=cli, index=index))
    target = str(root / "ldo")
    applied = first.apply_design(ldo(), target)
    assert applied["written"] is True

    # A fresh DesignTools instance (e.g. after backend idle shutdown) can still
    # edit and undo the built project; an unbuilt folder still refuses.
    second = DesignTools(Workspace(settings, cli=cli, index=index))
    edited = second.edit_design(
        target, [{"op": "set_param", "ref": "R1", "name": "value", "value": "2k2"}]
    )
    assert edited["written"] is True
    undone = second.undo(target)
    assert undone["undone"] is True and undone["design"] == "ldo_3v3"

    with pytest.raises(ToolError, match="E_NO_SESSION"):
        second.edit_design(str(root / "never_built"), [{"op": "remove", "ref": "R1"}])
