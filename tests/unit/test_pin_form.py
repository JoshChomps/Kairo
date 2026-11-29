"""A part's pins given as a form: each pin of the symbol, with its net."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from minilib import ldo, make_index
from pydantic import ValidationError

from kairo.ir import Design
from kairo.library import LibraryIndex
from kairo.library.grounding import ground
from kairo.library.resolve import pin_form


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    return make_index(tmp_path)


def by_forms() -> dict[str, Any]:
    """The plan's example with every part's pins given on the part."""
    data = ldo()
    data["connections"] = {}
    pins = {
        "J1": {"Pin_1": "VIN_5V", "Pin_2": "GND"},
        "U1": {"VI": "VIN_5V", "VO": "+3V3", "GND": "GND"},
        "C1": {"1": "VIN_5V", "2": "GND"},
        "C2": {"1": "+3V3", "2": "GND"},
        "R1": {"1": "+3V3", "2": "LED_A"},
        "D1": {"A": "LED_A", "K": "GND"},
    }
    for ref, given in pins.items():
        data["components"][ref]["pins"] = given
    return data


def test_a_parts_pins_are_read_into_its_nets(index: LibraryIndex) -> None:
    design = Design.model_validate(by_forms())
    plain = Design.model_validate(ldo())
    assert {n: sorted(p) for n, p in design.connections.items()} == {
        n: sorted(p) for n, p in plain.connections.items()
    }
    # The pins are read once, into the nets; the part keeps none.
    assert all(part.pins == {} for part in design.components.values())
    grounded = ground(design, index)
    assert len(grounded.pins) == len(ground(plain, index).pins)


def test_a_part_may_give_its_pins_beside_the_nets(index: LibraryIndex) -> None:
    data = ldo()
    data["connections"]["LED_A"].remove("D1.A")
    data["connections"]["GND"].remove("D1.K")
    data["components"]["D1"]["pins"] = {"A": "LED_A", "K": "GND"}
    design = Design.model_validate(data)
    assert "D1.A" in design.connections["LED_A"]
    assert "D1.K" in design.connections["GND"]
    ground(design, index)


def test_a_blank_pin_is_refused_not_left_open() -> None:
    # The form comes with every net blank; one left so is a pin not yet
    # thought about, and must not pass as meant to be open.
    data = by_forms()
    data["components"]["U1"]["pins"]["VO"] = ""
    with pytest.raises(ValidationError, match=r'U1\.VO has no net: .*"no_connect"'):
        Design.model_validate(data)


def test_no_connect_in_a_form_leaves_the_pin_open() -> None:
    data = by_forms()
    data["components"]["U1"]["pins"]["EN"] = "no_connect"
    assert "U1.EN" in Design.model_validate(data).no_connect


def test_a_form_has_every_pin_once_by_the_name_resolve_takes(
    index: LibraryIndex,
) -> None:
    regulator, quad, gate = (
        index.symbol("Reg:REG-3.3"),
        index.symbol("Device:QUAD"),
        index.symbol("Device:GATE"),
    )
    assert regulator is not None and quad is not None and gate is not None
    assert pin_form(regulator) == {"GND": "", "VO": "", "VI": ""}
    # Two pins share GND, so the form names them once, as GND*.
    assert pin_form(quad) == {"GND*": "", "EN": ""}
    # An unnamed pin is given by its number; a no_connect pin comes open.
    assert pin_form(gate) == {
        "NC": "no_connect",
        "2": "",
        "GND": "",
        "4": "",
        "VCC": "",
    }


def test_get_symbol_pins_gives_the_form(tmp_path: Path) -> None:
    from kairo.server import Settings, Workspace

    workspace = Workspace(
        Settings((tmp_path,), tmp_path / "cache", None, tier="write"),
        index=make_index(tmp_path),
    )
    result = workspace.get_symbol_pins("Reg:REG-3.3")
    assert result["form"] == {"GND": "", "VO": "", "VI": ""}
    assert "no_connect" in result["form_note"]
