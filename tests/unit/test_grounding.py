# These tests change plain JSON data with small lambdas, which a strict type
# checker cannot follow; the checks that follow do not help here.
# pyright: reportUnknownLambdaType=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
from minilib import ldo, make_index

from kairo.ir import Design
from kairo.library import LibraryIndex
from kairo.library.grounding import GroundingError, ground
from kairo.library.resolve import PinError, read_as, resolve_pin


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    return make_index(tmp_path)


def test_a_name_resolves_exactly_then_by_case_then_by_alias(
    index: LibraryIndex,
) -> None:
    regulator = index.symbol("Reg:REG-3.3")
    assert regulator is not None
    assert [p.number for p in resolve_pin(regulator, "U1", "VO")] == ["2"]
    assert [p.number for p in resolve_pin(regulator, "U1", "vo")] == ["2"]
    with pytest.raises(PinError, match="E_PIN_UNKNOWN") as caught:
        resolve_pin(regulator, "U1", "VIN")
    assert caught.value.pins == ["GND (1)", "VO (2)", "VI (3)"]
    assert "VI (3)" in str(caught.value)
    aliases = {"VIN": "VI"}
    assert [p.number for p in resolve_pin(regulator, "U1", "VIN", aliases=aliases)] == [
        "3"
    ]


def test_a_number_is_a_pin_only_where_the_name_says_nothing_more(
    index: LibraryIndex,
) -> None:
    resistor, regulator = index.symbol("Device:R"), index.symbol("Reg:REG-3.3")
    connector = index.symbol("Device:Conn")
    assert resistor is not None and regulator is not None and connector is not None
    assert [p.number for p in resolve_pin(resistor, "R1", "2")] == ["2"]
    # A connector's Pin_1 is its number in other words.
    assert [p.name for p in resolve_pin(connector, "J1", "1")] == ["Pin_1"]
    # A regulator's pins have functions, so a number is not accepted for one:
    # a model that recalls "pin 3 is the input" must name the pin instead.
    with pytest.raises(PinError, match="E_PIN_UNKNOWN") as caught:
        resolve_pin(regulator, "U1", "3")
    # The refusal names the pin the number is, so the model need not guess.
    assert "pin 3 is VI, so write U1.VI." in str(caught.value)
    gate = index.symbol("Device:GATE")
    assert gate is not None
    assert [p.number for p in resolve_pin(gate, "U3", "2")] == ["2"]
    assert [p.number for p in resolve_pin(gate, "U3", "VCC")] == ["5"]
    with pytest.raises(PinError, match="E_PIN_UNKNOWN"):
        resolve_pin(gate, "U3", "5")


def test_an_led_written_by_numbers_is_refused_not_drawn_backwards(
    index: LibraryIndex,
) -> None:
    # A model in the 2026-11-08 run put D1.1 on the anode net and D1.2 on
    # ground; KiCad's LED is pin 1 the cathode, so read by number it would
    # have been drawn reversed.
    led = index.symbol("Device:LED")
    assert led is not None
    for number in ("1", "2"):
        with pytest.raises(PinError, match="E_PIN_UNKNOWN"):
            resolve_pin(led, "D1", number)


def test_a_name_resolves_without_its_overbar_or_as_one_of_its_names(
    index: LibraryIndex,
) -> None:
    gate = index.symbol("Device:GATE")
    assert gate is not None
    pins = [
        dataclasses.replace(p, name="~{RESET}/PB5") if p.number == "2" else p
        for p in gate.pins
    ]
    mcu = dataclasses.replace(gate, pins=tuple(pins))
    # How models wrote an ATtiny's reset pin in the 2026-11-08 run.
    for written in ("RESET", "reset", "PB5", "{RESET}/PB5", "~{RESET}/PB5"):
        assert [p.number for p in resolve_pin(mcu, "U1", written)] == ["2"]
    with pytest.raises(PinError, match="E_PIN_UNKNOWN"):
        resolve_pin(mcu, "U1", "PB4")


def test_a_pin_not_named_as_it_is_is_reported_as_what_it_was_read_as(
    index: LibraryIndex,
) -> None:
    regulator = index.symbol("Reg:REG-3.3")
    resistor = index.symbol("Device:R")
    assert regulator is not None and resistor is not None
    vi = next(p for p in regulator.pins if p.name == "VI")
    assert read_as(vi, "VI") is None
    assert read_as(vi, "vi") is None
    assert read_as(vi, "{VI}") == "VI (pin 3)"
    one = next(p for p in resistor.pins if p.number == "1")
    assert read_as(one, "1") is None


def test_a_name_on_several_pins_needs_a_star(index: LibraryIndex) -> None:
    quad = index.symbol("Device:QUAD")
    assert quad is not None
    with pytest.raises(PinError, match=r"E_PIN_AMBIGUOUS.*U2\.GND\*"):
        resolve_pin(quad, "U2", "GND")
    assert [p.number for p in resolve_pin(quad, "U2", "GND*")] == ["1", "2"]


def test_the_plans_example_grounds(index: LibraryIndex) -> None:
    grounded = ground(Design.model_validate(ldo()), index)
    assert [(p.ref, p.pin.number) for p in grounded.net_pins("VIN_5V")] == [
        ("J1", "1"),
        ("U1", "3"),
        ("C1", "1"),
    ]
    assert len(grounded.pins) == 13
    assert grounded.symbols["U1"].name == "REG-3.3"


def changed(change: Any) -> Design:
    data = ldo()
    change(data)
    return Design.model_validate(data)


@pytest.mark.parametrize(
    ("change", "code", "says"),
    [
        (
            lambda d: d["components"]["U1"].update(lib_id="Reg:REG-3.4"),
            "E_SYMBOL_UNKNOWN",
            "Reg:REG-3.3",
        ),
        (
            lambda d: d["components"]["R1"].update(footprint="Pkg:R_0602"),
            "E_FOOTPRINT_UNKNOWN",
            "Pkg:R_0602",
        ),
        (
            lambda d: d["connections"]["VIN_5V"].__setitem__(1, "U1.VIN"),
            "E_PIN_UNKNOWN",
            "VI (3)",
        ),
        (
            lambda d: d["connections"]["LED_A"].append("D1.k"),
            "E_PIN_ON_TWO_NETS",
            "LED_A and GND",
        ),
        (lambda d: d["components"]["R1"].update(unit=2), "E_UNIT_UNKNOWN", "unit 2"),
        (
            # A three-pin regulator on a two-pad footprint.
            lambda d: d["components"]["U1"].update(footprint="Pkg:R_0603"),
            "E_PIN_PAD_MISMATCH",
            "pin(s) 3 with no pad of that number on Pkg:R_0603 (its pads: 1, 2)",
        ),
    ],
)
def test_every_seeded_wrong_name_is_refused_with_what_exists(
    index: LibraryIndex, change: Any, code: str, says: str
) -> None:
    with pytest.raises(GroundingError) as caught:
        ground(changed(change), index)
    (finding,) = caught.value.findings
    assert (finding.layer, finding.code, finding.severity) == ("L1", code, "error")
    assert says in finding.message


def test_a_footprint_name_given_as_a_symbol_is_pointed_to_device(
    index: LibraryIndex,
) -> None:
    # A model wrote footprint-like names such as Capacitor_SMD:C_10uF.
    with pytest.raises(GroundingError) as caught:
        ground(
            changed(lambda d: d["components"]["C1"].update(lib_id="Pkg:C_10uF")),
            index,
        )
    (finding,) = caught.value.findings
    assert "Pkg is a footprint library" in finding.message
    assert "Device:C" in finding.message


def test_an_unknown_footprint_is_pointed_to_the_symbols_own(
    index: LibraryIndex,
) -> None:
    # A model wrote Package_QFN:QFN-16-EP-4x4mm for a chip whose symbol
    # names its package.
    with pytest.raises(GroundingError) as caught:
        ground(
            changed(lambda d: d["components"]["U1"].update(footprint="Pkg:SOT223")),
            index,
        )
    (finding,) = caught.value.findings
    assert "Reg:REG-3.3 names its own, Pkg:SOT-223" in finding.message


def test_every_problem_is_reported_not_only_the_first(index: LibraryIndex) -> None:
    def change(d: dict[str, Any]) -> None:
        d["components"]["C1"]["lib_id"] = "Device:Cap"
        d["connections"]["+3V3"][0] = "U1.VOUT"
        d["connections"]["LED_A"][1] = "D1.ANODE"

    with pytest.raises(GroundingError) as caught:
        ground(changed(change), index)
    assert sorted(f.code for f in caught.value.findings) == [
        "E_PIN_UNKNOWN",
        "E_PIN_UNKNOWN",
        "E_SYMBOL_UNKNOWN",
    ]
    assert {f.where.ref for f in caught.value.findings} == {"C1", "U1", "D1"}
