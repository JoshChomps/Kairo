"""A design written as lines of text, read and written back."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kairo.ir import Design
from kairo.ir.kinds import dictionary, kind_of_symbol, kinds
from kairo.ir.schema import EXAMPLE
from kairo.ir.text import TextError, is_text, read_text, write_text

REFERENCE = Path(__file__).resolve().parents[2] / "evals" / "reference_designs"
DESIGNS = sorted(REFERENCE.glob("*/design.json"))

LED = """\
# The LED indicator, as a model would write it.
design led_indicator
policy margins=stated

net +5V power 5V: J1.Pin_1 R1.1
net GND ground: J1.Pin_2 D1.K
net LED_A: R1.2 D1.A

J1 Connector:Conn_01x02_Pin fp={HEADER}
R1 resistor 330 0603 tolerance=1% p_rating=0.1W
D1 led 0603 v_f=2.0V v_f_tolerance=10%

req max_component_power component=R1 derating=50%
block input: J1
block indicator: R1 D1
placement order=input,indicator
""".format(HEADER="Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical")


def as_json(design: Design) -> dict[str, Any]:
    return design.model_dump(mode="json")


def read(text: str) -> Design:
    return Design.model_validate(read_text(text).design)


def problems(text: str) -> list[tuple[int, str]]:
    with pytest.raises(TextError) as caught:
        read_text(text)
    return caught.value.problems


def test_there_are_reference_designs_to_round_trip() -> None:
    assert len(DESIGNS) >= 20


@pytest.mark.parametrize("path", DESIGNS, ids=lambda p: p.parent.name)
def test_every_reference_design_round_trips(path: Path) -> None:
    design = Design.model_validate(json.loads(path.read_text(encoding="utf-8")))
    text = write_text(design)
    back = read(text)
    assert as_json(back) == as_json(design)
    # Text to design to text gives the same text.
    assert write_text(back) == text
    # Nets come before parts.
    lines = text.splitlines()
    first_part = next(i for i, line in enumerate(lines) if line.startswith(("J", "U")))
    assert all(i < first_part for i, line in enumerate(lines) if line[:4] == "net ")


def test_the_schemas_example_round_trips() -> None:
    design = Design.model_validate(EXAMPLE)
    assert write_text(design) == (
        "design example\n\nnet VIN power 5.0V: R1.1\nnet GND ground: R1.2\n\n"
        "R1 resistor 10k 0603\n"
    )
    assert as_json(read(write_text(design))) == as_json(design)


def test_a_hand_written_design_reads_as_its_json() -> None:
    reference = json.loads(
        (REFERENCE / "led_indicator" / "design.json").read_text(encoding="utf-8")
    )
    assert as_json(read(LED)) == as_json(Design.model_validate(reference))


def test_text_is_told_from_json() -> None:
    assert is_text("design x\n")
    assert not is_text('  {"design": "x"}')
    assert not is_text("[]")


def test_every_field_the_line_forms_cover_survives() -> None:
    design = Design.model_validate(
        {
            "design": "odd",
            "kicad_version": "9",
            "nets": {
                "VBAT": {"role": "power", "min": "3V", "max": "4.2V"},
                "GND": {"role": "ground"},
                "net with space": {"role": "signal", "voltage": "1V"},
                "UNUSED": {"role": "signal"},
            },
            "components": {
                "U1": {
                    "lib_id": "Reg:X",
                    "value": 'a "quoted" value',
                    "unit": 2,
                    "params": {"i_q": "50uA", "v_out": "3.3V", "mpn": "AB/max"},
                    "limits": {"i_q": "max"},
                    "source": "datasheet p.5: table 3",
                    "pin_ratings": {"VIN": {"max": "6V", "min": "-0.3V"}},
                },
                "U2": {
                    "lib_id": "Reg:X",
                    "params": {"i_q": "1uA", "v_out": "5V"},
                    "limits": ["i_q", "v_out"],
                },
                "U3": {"lib_id": "Reg:X", "limits": []},
                "net": {"lib_id": "Device:R", "value": "0603"},
                "R2": {"lib_id": "Device:R", "value": "x=y"},
            },
            "connections": {
                "VBAT": ["U1.VIN", "net.1"],
                "GND": ["U1.GND", "net.2"],
                "net with space": ["U2.VIN"],
            },
            "no_connect": ["U1.NC"],
            "loads": [{"net": "VBAT", "current": "20mA", "note": "radio: peak"}],
            "requirements": [
                {"type": "min_capacitance", "between": ["VBAT", "GND"], "value": "1uF"},
                {
                    "type": "setting",
                    "component": "U1",
                    "name": "COV",
                    "value": "4.2V",
                    "step": "5mV",
                    "min": "3V",
                    "max": "4.5V",
                },
            ],
            "blocks": {"a": ["U1", "net"], "b": ["U2", "U3", "R2"]},
            "policy": {
                "margins": "stated",
                "default_margins": {"resistor": "2%"},
                "prototype": True,
            },
            "sheets": {
                "one": {"title": "Power in", "blocks": ["a"]},
                "two": {"title": "Rest", "blocks": ["b"]},
            },
            "title_block": {"company": "Acme", "comments": ["first, note", "two"]},
            "board": {
                "width": "50mm",
                "height": "30mm",
                "copper_layers": 2,
                "outer_oz": 2.0,
                "pours": [{"net": "GND"}],
                "sides": {"a": "west"},
            },
        }
    )
    text = write_text(design)
    assert "part net resistor value=0603" in text
    assert "i_q=0.00005A/max" in text
    assert "i_q=0.000001A/limit v_out=5.0V/limit" in text
    assert 'mpn="AB/max"' in text
    assert "limits=[]" in text
    back = read(text)
    assert as_json(back) == as_json(design)
    assert write_text(back) == text


def test_kinds_name_kicad_symbols_and_footprints() -> None:
    design = read(
        "design k\n"
        "net A: C1.1 L1.1 D1.A FB1.1\n"
        "net B: C1.2 L1.2 D1.K FB1.2\n"
        "C1 capacitor 100nF 0402\n"
        "L1 inductor 4.7uH fp=Inductor_SMD:L_Bourns_SRN6045TA\n"
        "D1 schottky SMA\n"
        "FB1 ferrite_bead 0603\n"
    )
    parts = design.components
    assert parts["C1"].lib_id == "Device:C"
    assert parts["C1"].footprint == "Capacitor_SMD:C_0402_1005Metric"
    assert parts["L1"].footprint == "Inductor_SMD:L_Bourns_SRN6045TA"
    assert parts["D1"].footprint == "Diode_SMD:D_SMA" and parts["D1"].value is None
    assert parts["FB1"].lib_id == "Device:FerriteBead"


def test_a_kind_with_no_one_symbol_takes_a_library_id() -> None:
    design = read(
        "design r\nnet A: U1.VI\n"
        "U1 ldo lib=Regulator_Linear:AMS1117-3.3 "
        "fp=Package_TO_SOT_SMD:SOT-223-3_TabPin2\n"
    )
    assert design.components["U1"].lib_id == "Regulator_Linear:AMS1117-3.3"
    # The kind is a word for the reader; what is written back is the symbol.
    assert "U1 Regulator_Linear:AMS1117-3.3 fp=" in write_text(design)


def test_the_dictionary_says_what_is_tested_and_what_is_only_planned() -> None:
    tools = dictionary()["tools"]
    assert tools["kicad"]["status"] == "tested"
    assert tools["altium"]["status"] == "planned"
    assert tools["easyeda"]["status"] == "planned"
    with pytest.raises(ValueError, match="altium is not mapped yet"):
        kinds("altium")
    with pytest.raises(ValueError, match="no tool is called"):
        kinds("orcad")
    # One symbol is one kind, so a design is written back by its kind.
    symbols = [k.symbol for k in kinds().values() if k.symbol is not None]
    assert len(symbols) == len(set(symbols))
    assert kind_of_symbol("Device:R") == kinds()["resistor"]
    assert kind_of_symbol("Device:R_Small") is None
    # Each kind's packages map to different footprints, so a footprint
    # gives back one package.
    for kind in kinds().values():
        assert len(set(kind.footprints.values())) == len(kind.footprints)


# Errors, each with its line


def test_every_unreadable_line_is_reported_at_once() -> None:
    found = problems(
        "design bad\n"
        "net A: R1.1\n"
        "R1 resistr 10k\n"
        "R2 resistor 10k 0603 0805\n"
        "R3 resistor 10k 0603 colour=red\n"
        "U1 ldo\n"
        "net A: R2.1\n"
    )
    assert [n for n, _ in found] == [3, 4, 5, 6, 7]
    text = dict(found)
    assert "'resistr' is not a kind Kairo knows (resistor, capacitor" in text[3]
    assert "'0805' is a third bare word" in text[4]
    assert "Packages for resistor" in text[4]
    assert "R3 has no 'colour'" in text[5]
    assert "a ldo has no one KiCad symbol; give it as lib=" in text[6]
    assert "find_symbol" in text[6]
    assert "net A is written twice (first on line 2)" in text[7]


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('R1 resistor value="10k', "a quote is not closed"),
        ("R1 resistor pin_ratings={nope}", "pin_ratings: the value is not JSON"),
        ("R1 resistor 10k 0612", "'0612' is a third bare word"),
        ("R1 resistor 10k pkg=0612", "no package '0612'; resistor packages are 0402"),
        ("R1 resistor Resistor_SMD:R_0603", "write a library id as lib="),
        ("R1 Device:R pkg=0603", "a part named by library id takes fp="),
        ("R1 resistor 0603 fp=X:Y", "give a package or a footprint, not both"),
        ("R1 resistor tolerance=1%/limit p_rating=1W/max", "mark every limit"),
        ("R1 resistor tolerance=1%/max limits=[]", "not both"),
        ("R1", "after the reference comes a kind"),
        ("load A", "write a load as: load NET CURRENT"),
        ("load A: 1mA", "a colon ends only a net's or a block's name"),
        ("req rail_volts net=A", "no requirement is called 'rail_volts'"),
        ("req rail_voltage nett=A", "req rail_voltage has no 'nett'"),
        ("R1 resistor resistance=10k", "inductance is its value, written bare"),
        ("R1 resistor Tolerance=1%", "R1 has no 'Tolerance'; write it as tolerance="),
        ("block a R1", "write a block as: block NAME: R1 D1"),
        ("net B power 5V wobbly: R1.1", "'wobbly' is neither"),
        ("net B: R1.1 x=1", "lists only REF.PIN after its colon"),
        ("policy margins", "policy takes only key=value"),
        ("policy margins=stated margins=default", "policy gives margins twice"),
        ("design again", "the design is named twice"),
    ],
)
def test_a_wrong_line_says_what_to_write(line: str, message: str) -> None:
    found = problems(f"design d\nnet A: R9.1\n{line}\n")
    assert found[0][0] == 3
    assert message in found[0][1]


def test_a_design_with_no_name_is_refused() -> None:
    assert problems("net A: R1.1\n")[0] == (1, "name the design first: design NAME")


def test_a_validation_error_is_traced_to_its_line() -> None:
    written = read_text(
        "design d\nnet A power: R1.1\nR1 resistor 10k tolerance=lots\n"
        "req rail_voltage net=A nominal=3V tolerance=5\n"
    )
    assert written.line_of(("nets", "A")) == 2
    assert written.line_of(("components", "R1", "params")) == 3
    assert written.line_of(("requirements", 0, "rail_voltage", "tolerance")) == 4
    assert written.line_of(("loads", 0)) is None
