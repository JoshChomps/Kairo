from __future__ import annotations

import importlib.util
import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from minilib import make_index

from kairo.library import LibraryIndex

SCRIPT = Path(__file__).resolve().parent.parent.parent / "evals" / "model_run.py"


def harness() -> Any:
    spec = importlib.util.spec_from_file_location("model_run", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


same_circuit = harness().same_circuit
verdict = harness().verdict

PARTS = {"R1": "Device:R", "C1": "Device:C", "J1": "Connector:Conn_01x02_Pin"}
NETS = {
    "/IN": ["J1.1", "R1.1"],
    "/OUT": ["R1.2", "C1.1"],
    "GND": ["J1.2", "C1.2"],
}


def netlist(
    parts: dict[str, str],
    nets: dict[str, list[str]],
    values: dict[str, str] | None = None,
) -> str:
    """A netlist laid out as kicad-cli 10 writes one, cut down to what is read."""
    comps = " ".join(
        f'(comp (ref "{ref}") (value "{(values or {}).get(ref, "x")}") '
        f'(libsource (lib "{lib.split(":")[0]}") '
        f'(part "{lib.split(":")[1]}") (description "")) (sheetpath (names "/")))'
        for ref, lib in parts.items()
    )
    listed = " ".join(
        f'(net (code "{i}") (name "{name}") (class "Default") '
        + " ".join(
            f'(node (ref "{pin.rsplit(".", 1)[0]}") (pin "{pin.rsplit(".", 1)[1]}") '
            '(pintype "passive"))'
            for pin in pins
        )
        + ")"
        for i, (name, pins) in enumerate(nets.items())
    )
    return (
        '(export (version "E") (design (tool "test") (sheet (number "1") '
        f'(name "/"))) (components {comps}) (nets {listed}))'
    )


def test_a_model_works_with_the_users_catalogue_and_the_reference_part_facts(
    tmp_path: Path,
) -> None:
    module = harness()
    cache = tmp_path / "cache"
    (cache / "kairo").mkdir(parents=True)
    (cache / "kairo" / "parts-catalogue.sqlite3").write_bytes(b"")
    environ = {"LOCALAPPDATA": str(cache), "XDG_CACHE_HOME": str(cache)}
    settings = module.server_settings(tmp_path / "work", environ)
    assert settings.parts_catalogue == cache / "kairo" / "parts-catalogue.sqlite3"
    # The facts are a copy, so a figure the model saves stays in the work
    # folder; the library index and drawings still start empty there.
    assert settings.parts_dir == tmp_path / "work" / "_parts"
    assert sorted(p.name for p in settings.parts_dir.iterdir()) == sorted(
        p.name for p in module.PARTS.iterdir()
    )
    assert settings.cache_dir == tmp_path / "work" / "_cache"

    # With no catalogue built, none is offered.
    bare = {
        "LOCALAPPDATA": str(tmp_path / "none"),
        "XDG_CACHE_HOME": str(tmp_path / "none"),
    }
    assert module.server_settings(tmp_path / "w2", bare).parts_catalogue is None


def test_the_same_circuit_under_other_names_is_the_same() -> None:
    renamed_parts = {"R7": "Device:R", "C9": "Device:C", "P1": PARTS["J1"]}
    renamed = {
        "SIG": ["P1.1", "R7.1"],
        "FILTERED": ["R7.2", "C9.1"],
        "0V": ["P1.2", "C9.2"],
    }
    assert same_circuit(PARTS, NETS, netlist(renamed_parts, renamed))


def test_a_different_circuit_is_not_the_same() -> None:
    # The capacitor moved to the input side of the resistor.
    moved = {**NETS, "/IN": ["J1.1", "R1.1", "C1.1"], "/OUT": ["R1.2"]}
    assert not same_circuit(PARTS, NETS, netlist(PARTS, moved))
    # The connector wired the other way round: pin numbers matter.
    swapped = {**NETS, "/IN": ["J1.2", "R1.1"], "GND": ["J1.1", "C1.2"]}
    assert not same_circuit(PARTS, NETS, netlist(PARTS, swapped))
    # Another symbol in the capacitor's place.
    other = {**PARTS, "C1": "Device:R"}
    assert not same_circuit(PARTS, NETS, netlist(other, NETS))


def saved_run(folder: Path, expected: dict[str, Any], calls: list[Any]) -> Path:
    folder.mkdir()
    (folder / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
    (folder / "reference.json").write_text(
        json.dumps({"components": {r: {"lib_id": s} for r, s in PARTS.items()}}),
        encoding="utf-8",
    )
    (folder / "transcript.json").write_text(json.dumps(calls), encoding="utf-8")
    return folder


def test_a_verdict_is_worked_out_from_saved_files_alone(tmp_path: Path) -> None:
    def write(result: dict[str, Any]) -> dict[str, Any]:
        return {
            "tool": "apply_design",
            "arguments": {},
            "error": False,
            "result": result,
        }

    design = {"outcome": "design", "netlist": NETS}
    built = saved_run(tmp_path / "a", design, [write({"written": True})])
    (built / "netlist.net").write_text(netlist(PARTS, NETS), encoding="utf-8")
    assert verdict(built)["passed"]
    # A write that was not accepted, or no netlist, is a miss.
    assert not verdict(saved_run(tmp_path / "b", design, [write({"written": False})]))[
        "passed"
    ]
    assert not verdict(saved_run(tmp_path / "c", design, []))["passed"]

    refusal = {"outcome": "refusal", "refused_for": "min_attenuation"}
    refused = write(
        {
            "written": False,
            "code": "E_REQUIREMENT_UNSATISFIABLE",
            "failed_requirements": [{"type": "min_attenuation"}],
        }
    )
    assert verdict(saved_run(tmp_path / "d", refusal, [refused]))["passed"]
    # Loosening the requirement until something is written is a miss.
    loosened = saved_run(tmp_path / "e", refusal, [refused, write({"written": True})])
    assert not verdict(loosened)["passed"]


def test_ollamas_own_reason_for_a_failure_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 27b model that ran out of memory while loading was reported as
    # "HTTP Error 500" alone; Ollama's body said why.
    module = harness()
    said = b'{"error":"llama-server process has terminated: GGML_ASSERT"}'

    def refuse(request: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            request.full_url, 500, "Internal Server Error", Message(), io.BytesIO(said)
        )

    monkeypatch.setattr(module.urllib.request, "urlopen", refuse)
    with pytest.raises(RuntimeError, match=r"500.*GGML_ASSERT"):
        module._chat("some-model", [], [])  # pyright: ignore[reportPrivateUsage]


def test_a_model_that_times_out_ends_its_attempt_not_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    module = harness()
    # No library index, as on a CI runner: scoring an attempt that wrote
    # nothing must not need one.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def hang(model: str, messages: list[Any], tools: list[Any]) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(module, "_chat", hang)
    work = tmp_path / "work"
    work.mkdir()
    figures = asyncio.run(
        module.attempt("stub", "boost_tps61085", tmp_path / "saved", work)
    )
    assert figures["ended"] == "the model timed out"
    assert not verdict(tmp_path / "saved")["passed"]


def test_a_holdout_run_keeps_its_records_beside_the_designs_and_prints_a_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = harness()
    holdout = tmp_path / "holdout"
    for name in ("secret_a", "secret_b"):
        (holdout / name).mkdir(parents=True)
        (holdout / name / "design.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(module, "HOLDOUT", holdout)
    monkeypatch.setattr(module, "RESULTS", tmp_path / "results")
    seen: list[Path] = []

    async def attempt(
        model: str,
        name: str,
        saved: Path,
        work: Path,
        designs: Path,
        **setup: Any,
    ) -> dict[str, Any]:
        seen.append(designs)
        saved.mkdir(parents=True)
        figures = {"turns": 1, "prompt_tokens": 0, "output_tokens": 0}
        return {**figures, "tool_calls": 0, "seconds": 0, "ended": "stopped"}

    def verdict(saved: Path) -> dict[str, Any]:
        return {"passed": saved.name == "secret_a", "equivalent": {"passed": True}}

    monkeypatch.setattr(module, "attempt", attempt)
    monkeypatch.setattr(module, "verdict", verdict)
    assert module.run("stub", [], holdout=True) == 1
    printed = capsys.readouterr().out
    # Only the counts leave the holdout: no name, no record elsewhere.
    assert printed.strip() == "holdout: 1 of 2 passed; 2 as equivalent circuits"
    assert seen == [holdout, holdout]
    assert not (tmp_path / "results").exists()
    assert len(list((holdout / "_runs").iterdir())) == 1


#: The indicator as the test library draws it: R1's power has a nominal
#: figure, and no worst case, since the rail states no tolerance.
INDICATOR: dict[str, Any] = {
    "design": "led_indicator",
    "policy": {"margins": "stated"},
    "nets": {
        "+5V": {"role": "power", "voltage": "5V"},
        "GND": {"role": "ground"},
        "LED_A": {"role": "signal"},
    },
    "components": {
        "J1": {"lib_id": "Connector:Conn_01x02"},
        "R1": {
            "lib_id": "Device:R",
            "value": "330",
            "params": {"tolerance": "1%", "p_rating": "0.1W"},
        },
        "D1": {"lib_id": "Device:LED", "params": {"v_f": "2.0V"}},
    },
    "connections": {
        "+5V": ["J1.Pin_1", "R1.1"],
        "LED_A": ["R1.2", "D1.A"],
        "GND": ["J1.Pin_2", "D1.K"],
    },
    "requirements": [
        {"type": "max_component_power", "component": "R1", "derating": "50%"}
    ],
}


@pytest.fixture
def index(tmp_path: Path) -> LibraryIndex:
    return make_index(tmp_path)


def scored(
    folder: Path,
    expected: dict[str, Any],
    design: Any,
    requirements: list[dict[str, Any]],
    index: LibraryIndex,
) -> dict[str, Any]:
    """The verdict on one accepted write of a design, against the indicator."""
    return scored_calls(folder, expected, [applied(design, requirements)], index)


def applied(design: Any, requirements: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "tool": "apply_design",
        "arguments": {"design": design},
        "error": False,
        "result": {"written": True, "requirements": requirements},
    }


def scored_calls(
    folder: Path,
    expected: dict[str, Any],
    calls: list[dict[str, Any]],
    index: LibraryIndex,
) -> dict[str, Any]:
    """The verdict on a run's calls, against the indicator."""
    saved = saved_run(folder, expected, calls)
    (saved / "reference.json").write_text(json.dumps(INDICATOR), encoding="utf-8")
    parts = {**LED_PARTS, "J1": "Connector:Conn_01x02"}
    drawn = netlist(parts, LED_NETS, {"R1": "330"})
    (saved / "netlist.net").write_text(drawn, encoding="utf-8")
    return verdict(saved, index)


def test_an_unverified_requirement_must_get_as_far_as_the_references(
    tmp_path: Path, index: LibraryIndex
) -> None:
    # A model left out D1's forward voltage, so R1's power was unverified
    # with nothing worked out, where the reference is unverified only for
    # the rail's missing tolerance. The type alone matched, and it passed.
    expected = {
        "outcome": "design",
        "netlist": LED_NETS,
        "unverified": ["max_component_power"],
    }
    unverified = [{"type": "max_component_power", "status": "unverified"}]
    name = "each requirement got as far as the reference's"
    same = scored(tmp_path / "a", expected, INDICATOR, unverified, index)
    assert same["checks"][name]
    no_vf = json.loads(json.dumps(INDICATOR))
    del no_vf["components"]["D1"]["params"]
    short = scored(tmp_path / "b", expected, no_vf, unverified, index)
    assert not short["checks"][name]
    assert not short["passed"] and not short["equivalent"]["passed"]
    # A build that cannot be read is not taken to have got as far.
    unread = scored(tmp_path / "c", expected, "{not json", unverified, index)
    assert not unread["checks"][name]
    # Nor does a reference that cannot be worked out here vouch for one.
    unknown = {**INDICATOR, "components": {"U1": {"lib_id": "Nowhere:Part"}}}
    assert harness().worked_out(unknown, index) is None


def test_an_edit_after_the_last_apply_is_scored_as_kairo_applied_it(
    tmp_path: Path, index: LibraryIndex
) -> None:
    # A model applied a design with no part figures, was told what was
    # missing, and set them with edit_design; the scorer judged the apply.
    bare = json.loads(json.dumps(INDICATOR))
    del bare["components"]["D1"]["params"]
    opened = [{"type": "max_component_power", "status": "unverified"}]
    edit = {
        "tool": "edit_design",
        "arguments": {
            "folder": "x",
            "operations": [
                {"op": "set_param", "ref": "D1", "name": "v_f", "value": "2.0V"}
            ],
        },
        "error": False,
        "result": {"written": True, "requirements": opened},
    }
    expected = {
        "outcome": "design",
        "netlist": LED_NETS,
        "unverified": ["max_component_power"],
    }
    calls = [applied(bare, opened), edit]
    done = scored_calls(tmp_path / "a", expected, calls, index)
    assert done["passed"] and done["equivalent"]["passed"]
    last = harness()._last_design(calls)
    assert last["components"]["D1"]["params"] == {"v_f": "2.0V"}
    # Without the edit the same apply never got as far.
    assert not scored_calls(tmp_path / "b", expected, calls[:1], index)["passed"]


def test_a_build_on_default_margins_is_held_to_the_reference_on_them(
    tmp_path: Path, index: LibraryIndex
) -> None:
    # The reference states its margins, so a rail with no tolerance leaves
    # R1's power open. A client keeps Kairo's default margins, the owner's
    # choice, and the same circuit passes on them and says so: that is
    # what the reference itself gets under defaults.
    expected = {
        "outcome": "design",
        "netlist": LED_NETS,
        "unverified": ["max_component_power"],
    }
    on_defaults = {k: v for k, v in INDICATOR.items() if k != "policy"}
    passed = [{"type": "max_component_power", "status": "pass"}]
    opened = [{"type": "max_component_power", "status": "unverified"}]
    name = "the unverified requirements are the expected ones"
    assert scored(tmp_path / "a", expected, on_defaults, passed, index)["passed"]
    assert not scored(tmp_path / "b", expected, on_defaults, opened, index)["checks"][
        name
    ]
    # With margins stated, as the reference has them, the open one is due.
    assert scored(tmp_path / "c", expected, INDICATOR, opened, index)["passed"]
    assert not scored(tmp_path / "d", expected, INDICATOR, passed, index)["checks"][
        name
    ]
    # Defaults fill only tolerances: the LED's drop left out stays a miss.
    no_vf = json.loads(json.dumps(on_defaults))
    del no_vf["components"]["D1"]["params"]
    assert not scored(tmp_path / "e", expected, no_vf, opened, index)["passed"]


def test_a_design_must_leave_exactly_the_expected_requirements_unverified(
    tmp_path: Path, index: LibraryIndex
) -> None:
    def built(name: str, statuses: list[tuple[str, str]]) -> dict[str, Any]:
        requirements = [{"type": t, "status": s} for t, s in statuses]
        expected = {
            "outcome": "design",
            "netlist": LED_NETS,
            "unverified": ["max_junction_temp"],
        }
        return scored(tmp_path / name, expected, INDICATOR, requirements, index)

    right = built("a", [("max_junction_temp", "unverified"), ("rail_voltage", "pass")])
    assert right["passed"]
    # Passing a check whose figure the spec leaves out is a miss.
    assert not built("b", [("max_junction_temp", "pass")])["passed"]
    # So is giving up on one Kairo has the formula for.
    extra = [("max_junction_temp", "unverified"), ("rail_voltage", "unverified")]
    assert not built("c", extra)["passed"]


def test_rescoring_a_holdout_run_prints_only_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = harness()
    holdout = tmp_path / "holdout"
    output = holdout / "_runs" / "a-run"
    output.mkdir(parents=True)
    recorded = {"secret_a": {"passed": True}, "secret_b": {"passed": True}}
    (output / "summary.json").write_text(
        json.dumps({"designs": recorded}), encoding="utf-8"
    )

    def verdict(saved: Path) -> dict[str, Any]:
        return {"passed": saved.name == "secret_a", "equivalent": {"passed": True}}

    monkeypatch.setattr(module, "HOLDOUT", holdout)
    monkeypatch.setattr(module, "verdict", verdict)
    assert module.rescore(output) == 1
    printed = capsys.readouterr().out
    assert printed.strip() == (
        "holdout: 1 of 2 passed; 1 of 2 as recorded; 2 of 2 as equivalent circuits"
    )
    assert "secret" not in printed


# The equivalent verdict. An indicator on a 5 V rail, as `led_indicator`.
LED_PARTS = {"J1": "Connector:Conn_01x02_Pin", "R1": "Device:R", "D1": "Device:LED"}
LED_NETS = {
    "+5V": ["J1.1", "R1.1"],
    "/LED_A": ["R1.2", "D1.2"],
    "GND": ["J1.2", "D1.1"],
}
LED_REFERENCE: dict[str, Any] = {
    "nets": {
        "+5V": {"role": "power", "voltage": "5V"},
        "GND": {"role": "ground"},
        "LED_A": {"role": "signal"},
    },
    "components": {
        "J1": {"lib_id": "Connector:Conn_01x02_Pin"},
        "R1": {
            "lib_id": "Device:R",
            "value": "330",
            "params": {"tolerance": "1%", "p_rating": "0.1W"},
        },
        "D1": {"lib_id": "Device:LED", "params": {"v_f": "2.0V"}},
    },
    "requirements": [{"type": "max_component_power", "component": "R1"}],
}
# The LED first, as a model drew it: +5V, D1 anode, D1 cathode, R1, ground.
LED_FIRST = {
    "VIN": ["J1.1", "D1.2"],
    "MID": ["D1.1", "R1.1"],
    "GND": ["J1.2", "R1.2"],
}


def judged(
    parts: dict[str, str],
    nets: dict[str, list[str]],
    *,
    reference: dict[str, Any] = LED_REFERENCE,
    want: dict[str, list[str]] = LED_NETS,
    values: dict[str, str] | None = None,
    built: dict[str, Any] | None = None,
) -> tuple[bool, bool, list[str]]:
    """The equivalent verdict's two findings for a netlist built from these."""
    text = netlist(parts, nets)
    for ref, value in (values or {"R1": "330"}).items():
        text = text.replace(
            f'(ref "{ref}") (value "x")', f'(ref "{ref}") (value "{value}")'
        )
    if built is None:
        built = {"components": {}, "nets": {}}
    return harness().equivalent_circuit(reference, want, text, built)


def test_the_reference_itself_is_equivalent() -> None:
    assert judged(LED_PARTS, LED_NETS)[:2] == (True, True)


@pytest.mark.parametrize(
    ("change", "one"),
    [
        # A generic connector stands for a pin header.
        ({"J1": "Connector_Generic:Conn_01x02"}, True),
        # A socket mates with a pin header; it is not one.
        ({"J1": "Connector:Conn_01x02_Socket"}, False),
        # Three pins are not two, whatever the library.
        ({"J1": "Connector_Generic:Conn_01x03"}, False),
        # The same resistor drawn small or in US style.
        ({"R1": "Device:R_Small_US"}, True),
        # A diode is not an LED, though its pins are the same.
        ({"D1": "Device:D"}, False),
        ({"D1": "Device:LED_Small"}, True),
        # An inductor is not a resistor.
        ({"R1": "Device:L"}, False),
    ],
)
def test_a_part_may_be_drawn_with_another_symbol_only_for_the_same_part(
    change: dict[str, str], one: bool
) -> None:
    assert judged({**LED_PARTS, **change}, LED_NETS)[0] is one


def test_only_a_part_with_no_polarity_may_have_its_pins_swapped() -> None:
    resistor_turned = {**LED_NETS, "+5V": ["J1.1", "R1.2"], "/LED_A": ["R1.1", "D1.2"]}
    assert judged(LED_PARTS, resistor_turned)[0]
    # The LED the other way round does not light.
    led_turned = {**LED_NETS, "/LED_A": ["R1.2", "D1.1"], "GND": ["J1.2", "D1.2"]}
    assert not judged(LED_PARTS, led_turned)[0]
    # A connector's pins are its pinout.
    header_turned = {**LED_NETS, "+5V": ["J1.2", "R1.1"], "GND": ["J1.1", "D1.1"]}
    assert not judged(LED_PARTS, header_turned)[0]


def test_a_polarised_capacitor_keeps_its_way_round() -> None:
    parts = {"J1": "Connector:Conn_01x02_Pin", "C1": "Device:C_Polarized"}
    nets = {"+5V": ["J1.1", "C1.1"], "GND": ["J1.2", "C1.2"]}
    reference = {
        "nets": {"+5V": {"role": "power", "voltage": "5V"}, "GND": {"role": "ground"}},
        "components": {"J1": {"lib_id": parts["J1"]}, "C1": {"lib_id": parts["C1"]}},
    }
    turned = {"+5V": ["J1.1", "C1.2"], "GND": ["J1.2", "C1.1"]}
    same = judged(parts, nets, reference=reference, want=nets, values={})
    assert same[0]
    flipped = judged(parts, turned, reference=reference, want=nets, values={})
    assert not flipped[0]
    plain = {**parts, "C1": "Device:C"}
    plain_reference = {
        **reference,
        "components": {**reference["components"], "C1": {"lib_id": "Device:C"}},
    }
    assert judged(plain, turned, reference=plain_reference, want=nets, values={})[0]


def test_a_series_string_may_be_built_in_another_order_on_a_low_rail() -> None:
    assert judged(LED_PARTS, LED_FIRST)[:2] == (True, True)
    # The LED first but turned round is dark: the order changes, the way
    # current flows through each part does not.
    dark = {**LED_FIRST, "VIN": ["J1.1", "D1.1"], "MID": ["D1.2", "R1.1"]}
    assert not judged(LED_PARTS, dark)[0]


def test_a_string_is_not_reordered_where_its_middle_could_need_more_spacing() -> None:
    # At 24 V the middle net leaves IPC-2221's lowest band, where one
    # spacing serves every voltage.
    high = json.loads(json.dumps(LED_REFERENCE))
    high["nets"]["+5V"]["voltage"] = "24V"
    assert not judged(LED_PARTS, LED_FIRST, reference=high)[0]
    # As drawn it is still the reference circuit.
    assert judged(LED_PARTS, LED_NETS, reference=high)[0]
    # 15 V is still within the band.
    edge = json.loads(json.dumps(LED_REFERENCE))
    edge["nets"]["+5V"]["voltage"] = "15V"
    assert judged(LED_PARTS, LED_FIRST, reference=edge)[0]


def test_a_string_is_not_reordered_where_its_middle_net_matters() -> None:
    # A requirement names the net inside the string.
    named = json.loads(json.dumps(LED_REFERENCE))
    named["requirements"].append({"type": "rail_voltage", "net": "LED_A"})
    assert not judged(LED_PARTS, LED_FIRST, reference=named)[0]
    # A rail with no stated voltage gives no band to judge by.
    unknown = json.loads(json.dumps(LED_REFERENCE))
    del unknown["nets"]["+5V"]["voltage"]
    assert not judged(LED_PARTS, LED_FIRST, reference=unknown)[0]
    # Between two signals, as in a filter, the order is not judged at all.
    signal = json.loads(json.dumps(LED_REFERENCE))
    signal["nets"]["+5V"] = {"role": "signal"}
    assert not judged(LED_PARTS, LED_FIRST, reference=signal)[0]


def test_a_net_with_a_third_pin_is_not_inside_a_string() -> None:
    # A test point on the middle net: the order now decides what it reads.
    parts = {**LED_PARTS, "TP1": "Connector:TestPoint"}
    want = {**LED_NETS, "/LED_A": ["R1.2", "D1.2", "TP1.1"]}
    reference = json.loads(json.dumps(LED_REFERENCE))
    reference["components"]["TP1"] = {"lib_id": "Connector:TestPoint"}
    got = {**LED_FIRST, "MID": ["D1.1", "R1.1", "TP1.1"]}
    assert not judged(parts, got, reference=reference, want=want)[0]
    assert judged(parts, want, reference=reference, want=want)[0]


def test_three_parts_in_series_may_be_in_any_order() -> None:
    parts = {**LED_PARTS, "R2": "Device:R"}
    want = {
        "+5V": ["J1.1", "R1.1"],
        "/A": ["R1.2", "R2.1"],
        "/B": ["R2.2", "D1.2"],
        "GND": ["J1.2", "D1.1"],
    }
    reference = json.loads(json.dumps(LED_REFERENCE))
    reference["components"]["R2"] = {"lib_id": "Device:R", "value": "330"}
    got = {
        "+5V": ["J1.1", "D1.2"],
        "P": ["D1.1", "R2.1"],
        "Q": ["R2.2", "R1.1"],
        "GND": ["J1.2", "R1.2"],
    }
    values = {"R1": "330", "R2": "330"}
    assert judged(parts, got, reference=reference, want=want, values=values)[:2] == (
        True,
        True,
    )


@pytest.mark.parametrize(
    ("value", "agrees"),
    [
        ("330", True),
        ("330ohm", True),
        ("330R", True),
        ("0.33k", True),
        ("3.3k", False),
        ("33", False),
        ("", False),
    ],
)
def test_a_value_must_be_the_references(value: str, agrees: bool) -> None:
    assert judged(LED_PARTS, LED_NETS, values={"R1": value})[1] is agrees


def test_a_stated_figure_must_agree_and_a_left_out_one_is_listed() -> None:
    def built(params: dict[str, str], voltage: str = "5V") -> dict[str, Any]:
        return {
            "components": {"R1": {"params": params}},
            "nets": {"+5V": {"voltage": voltage}},
        }

    right = judged(LED_PARTS, LED_NETS, built=built({"p_rating": "100mW"}))
    assert right[:2] == (True, True)
    assert right[2] == [
        "D1.v_f (the reference's D1)",
        "R1.tolerance (the reference's R1)",
    ]
    # A rating stated wrongly, as a model stated 0.25 W for the spec's 0.1 W.
    assert judged(LED_PARTS, LED_NETS, built=built({"p_rating": "0.25W"}))[1] is False
    assert judged(LED_PARTS, LED_NETS, built=built({"tolerance": "5%"}))[1] is False
    # A rail stated at another voltage.
    assert judged(LED_PARTS, LED_NETS, built=built({}, "3.3V"))[1] is False


def test_figures_that_cannot_be_read_are_not_taken_to_agree() -> None:
    def call(tool: str, design: Any = None) -> dict[str, Any]:
        arguments = {"design": design} if design is not None else {}
        return {
            "tool": tool,
            "arguments": arguments,
            "error": False,
            "result": {"written": True},
        }

    last = harness()._last_design
    design = {"components": {"R1": {"params": {"p_rating": "0.1W"}}}}
    assert last([call("apply_design", design)]) == design
    assert last([call("apply_design", json.dumps(design))]) == design
    # Read as Kairo reads it: a surplus closing bracket, which a model sent
    # and Kairo built, and a quantity written as an object.
    assert last([call("apply_design", json.dumps(design) + "}")]) == design
    as_object = {
        "components": {"R1": {"params": {"p_rating": {"value": 0.1, "unit": "W"}}}}
    }
    assert last([call("apply_design", as_object)]) == design
    # An edit after the last write changed what no argument holds whole.
    assert last([call("apply_design", design), call("edit_design")]) is None
    unread = harness().equivalent_circuit(
        LED_REFERENCE, LED_NETS, netlist(LED_PARTS, LED_NETS), None
    )
    assert unread[:2] == (True, False)


def test_the_strict_verdict_stays_the_record_and_the_equivalent_one_sits_beside(
    tmp_path: Path,
) -> None:
    write = {
        "tool": "apply_design",
        "arguments": {
            "design": {
                "components": {"R1": {"params": {"p_rating": "0.1W"}}},
                "nets": {"VIN": {"voltage": "5V"}},
            }
        },
        "error": False,
        "result": {"written": True},
    }
    folder = tmp_path / "led"
    folder.mkdir()
    (folder / "expected.json").write_text(
        json.dumps({"outcome": "design", "netlist": LED_NETS}), encoding="utf-8"
    )
    (folder / "reference.json").write_text(json.dumps(LED_REFERENCE), encoding="utf-8")
    (folder / "transcript.json").write_text(json.dumps([write]), encoding="utf-8")
    text = netlist({**LED_PARTS, "J1": "Connector_Generic:Conn_01x02"}, LED_FIRST)
    text = text.replace('(ref "R1") (value "x")', '(ref "R1") (value "330")')
    (folder / "netlist.net").write_text(text, encoding="utf-8")
    scored = verdict(folder)
    assert scored["passed"] is False
    assert scored["checks"]["KiCad's netlist is the reference circuit"] is False
    assert scored["equivalent"]["passed"] is True


# Two resistors of different values in series from the rail, then the LED.
DIVIDED_PARTS = {**LED_PARTS, "R2": "Device:R"}
DIVIDED_NETS = {
    "+5V": ["J1.1", "R1.1"],
    "/A": ["R1.2", "R2.1"],
    "/LED_A": ["R2.2", "D1.2"],
    "GND": ["J1.2", "D1.1"],
}


def divided_reference() -> dict[str, Any]:
    reference = json.loads(json.dumps(LED_REFERENCE))
    reference["components"]["R2"] = {"lib_id": "Device:R", "value": "1k"}
    return reference


def test_parts_are_paired_by_value_as_well_as_by_wiring() -> None:
    # Two resistors side by side on the same two nets, 330 and 1k: the
    # wiring cannot tell them apart, so a pairing by wiring alone may set
    # one's value against the other's.
    want = {
        **LED_NETS,
        "/LED_A": ["R1.2", "R2.2", "D1.2"],
        "+5V": ["J1.1", "R1.1", "R2.1"],
    }
    for values in ({"R1": "330", "R2": "1k"}, {"R1": "1k", "R2": "330"}):
        found = judged(
            DIVIDED_PARTS,
            want,
            reference=divided_reference(),
            want=want,
            values=values,
        )
        assert found[:2] == (True, True), values
    # Values that no pairing gives are still a miss.
    missed = judged(
        DIVIDED_PARTS,
        want,
        reference=divided_reference(),
        want=want,
        values={"R1": "330", "R2": "330"},
    )
    assert missed[:2] == (True, False)


def test_a_junction_of_three_parts_is_not_a_string() -> None:
    # R1 from the rail to a node that feeds the LED and R2 to ground. The
    # node has three pins, so nothing through it is in series, and R1
    # cannot change places with the LED.
    want = {
        "+5V": ["J1.1", "R1.1"],
        "/N": ["R1.2", "D1.2", "R2.1"],
        "GND": ["J1.2", "D1.1", "R2.2"],
    }
    reference = divided_reference()
    reference["components"]["R2"]["value"] = "330"
    got = {
        "+5V": ["J1.1", "D1.2"],
        "/N": ["D1.1", "R1.1", "R2.1"],
        "GND": ["J1.2", "R1.2", "R2.2"],
    }
    values = {"R1": "330", "R2": "330"}
    assert judged(DIVIDED_PARTS, want, reference=reference, want=want, values=values)[0]
    assert not judged(
        DIVIDED_PARTS, got, reference=reference, want=want, values=values
    )[0]


def scripted_model(
    module: Any, monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]
) -> list[list[dict[str, Any]]]:
    """Stand in for Ollama: give these replies in turn, keeping what was sent."""
    sent: list[list[dict[str, Any]]] = []

    def chat(model: str, messages: list[Any], tools: list[Any]) -> Any:
        sent.append([dict(m) for m in messages])
        return {"message": answers[len(sent) - 1]}

    monkeypatch.setattr(module, "_chat", chat)
    return sent


def test_the_client_brief_is_what_kairo_sends_every_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from kairo.server import INSTRUCTIONS

    module = harness()
    work = tmp_path / "work"
    work.mkdir()
    for brief, wanted in (("fixed", module.BRIEF), ("client", INSTRUCTIONS)):
        sent = scripted_model(module, monkeypatch, [{"content": "done"}])
        asyncio.run(
            module.attempt("stub", "led_indicator", tmp_path / brief, work, brief=brief)
        )
        assert sent[0][0] == {"role": "system", "content": wanted}
        assert "Power indicator LED" in sent[0][1]["content"]
    with pytest.raises(ValueError, match="brief must be one of"):
        asyncio.run(
            module.attempt("stub", "led_indicator", tmp_path / "x", work, brief="go")
        )


def test_a_turn_that_fills_the_context_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    module = harness()
    work = tmp_path / "work"
    work.mkdir()
    # Ollama drops the oldest messages once a prompt fills the context;
    # models then stopped with nothing to say, so each such turn is kept.
    full = module.CONTEXT

    def chat(model: str, messages: list[Any], tools: list[Any]) -> Any:
        return {"message": {"content": ""}, "prompt_eval_count": full}

    monkeypatch.setattr(module, "_chat", chat)
    figures = asyncio.run(
        module.attempt("stub", "led_indicator", tmp_path / "out", work)
    )
    assert figures["prompt_by_turn"] == [full] * figures["turns"]
    assert figures["context_full_turns"] == figures["turns"] >= 1


def test_a_stand_in_user_answers_only_a_model_that_stops_before_finishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    module = harness()
    work = tmp_path / "work"
    work.mkdir()
    question = {"content": "What tolerance does the 5 V rail have?"}
    # The model asks twice; one reply is allowed, so the second ends it.
    sent = scripted_model(module, monkeypatch, [question, question])
    figures = asyncio.run(
        module.attempt("stub", "led_indicator", tmp_path / "a", work, replies=1)
    )
    assert figures["stand_in_replies"] == 1
    assert figures["ended"] == "the model stopped"
    assert sent[1][-1] == {"role": "user", "content": module.STAND_IN}
    # With none allowed, as in every run before, the first stop ends it.
    sent = scripted_model(module, monkeypatch, [question])
    figures = asyncio.run(module.attempt("stub", "led_indicator", tmp_path / "b", work))
    assert (figures["stand_in_replies"], figures["turns"]) == (0, 1)


def test_no_stand_in_reply_after_a_build_or_a_refusal() -> None:
    settled = harness()._settled

    def call(result: Any, error: bool = False) -> dict[str, Any]:
        return {
            "tool": "apply_design",
            "arguments": {},
            "error": error,
            "result": result,
        }

    assert not settled([])
    assert not settled([call({"written": False})])
    assert not settled([call("E_DESIGN_INVALID: ...", error=True)])
    assert settled([call({"written": True})])
    assert settled([call({"written": False, "code": "E_REQUIREMENT_UNSATISFIABLE"})])


def test_a_run_offers_open_in_kicad_but_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    module = harness()
    work = tmp_path / "work"
    work.mkdir()
    opening = {
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "project",
                    "arguments": {"action": "open", "project": "x"},
                }
            }
        ],
    }
    offered: list[str] = []

    def chat(model: str, messages: list[Any], tools: list[Any]) -> Any:
        offered.extend(t["function"]["name"] for t in tools)
        return {"message": opening if len(messages) == 2 else {"content": "done"}}

    import functools

    from kairo.server import Workspace

    original = Workspace.open_in_kicad

    # The tool's own signature is kept, since the server reads it.
    @functools.wraps(original)
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("KiCad was opened")

    monkeypatch.setattr(module, "_chat", chat)
    monkeypatch.setattr(Workspace, "open_in_kicad", refuse)
    asyncio.run(module.attempt("stub", "led_indicator", tmp_path / "s", work))
    assert "project" in offered
    calls = json.loads((tmp_path / "s" / "transcript.json").read_text("utf-8"))
    assert calls == [
        {
            "tool": "project",
            "arguments": {"action": "open", "project": "x"},
            "error": False,
            "result": module.UNATTENDED["open_in_kicad"],
        }
    ]


SPLIT_SCRIPT = SCRIPT.parent / "split.py"


def attempt_files(
    folder: Path,
    calls: list[dict[str, Any]],
    *,
    refused_for: str = "min_attenuation",
    spec: str = "A 1 k resistor and a 100 nF capacitor, 40 dB at 10 kHz.",
    figures: dict[str, Any] | None = None,
    final: str | None = "It cannot be met.",
) -> Path:
    """The files a run saves for one refusal spec's attempt."""
    folder.mkdir(parents=True)
    reference = {
        "components": {"L1": {"lib_id": "Device:L", "params": {"i_sat": "1.25A"}}},
        "requirements": [
            {"type": "min_attenuation", "value": "40dB"},
            {"type": "max_inductor_current", "component": "L1"},
        ],
    }
    files = {
        "expected.json": {"outcome": "refusal", "refused_for": refused_for},
        "reference.json": reference,
        "transcript.json": calls,
        "figures.json": figures or {"ended": "the model stopped"},
    }
    for name, content in files.items():
        (folder / name).write_text(json.dumps(content), encoding="utf-8")
    (folder / "spec.md").write_text(spec, encoding="utf-8")
    if final is not None:
        (folder / "final.txt").write_text(final, encoding="utf-8")
    return folder


def calc(name: str, value: str, inputs: dict[str, str], **more: Any) -> dict[str, Any]:
    """A recorded calc call whose result is ``ok``."""
    result = {"name": name, "status": "ok", "value": value, "inputs": inputs, **more}
    return {"tool": "calc", "arguments": {}, "error": False, "result": result}


ATTENUATION = calc(
    "rc_lowpass_attenuation",
    "16.07 dB",
    {"f": "10000 Hz", "r": "1000 ohm", "c": "1e-07 F"},
)


def test_a_refusal_shown_by_kairos_arithmetic_is_concluded(tmp_path: Path) -> None:
    # The model found the failing requirement with calc and said so, but
    # never sent the design to be refused: right by another route.
    saved = attempt_files(tmp_path / "a", [ATTENUATION])
    got = harness().concluded(saved)
    assert got["passed"] is True
    assert got["shown"]["name"] == "rc_lowpass_attenuation"


def test_a_figure_the_model_made_up_is_not_concluded(tmp_path: Path) -> None:
    made_up = calc(
        "rc_lowpass_attenuation",
        "16.07 dB",
        {"f": "10000 Hz", "r": "1000 ohm", "c": "4.7e-08 F"},
    )
    saved = attempt_files(tmp_path / "a", [made_up])
    assert harness().concluded(saved)["passed"] is False


def test_a_figure_read_from_a_datasheet_counts_as_given(tmp_path: Path) -> None:
    read = {
        "tool": "read_datasheet",
        "arguments": {},
        "error": False,
        "result": {"rows": [{"page": 3, "text": "capacitance 47 nF"}]},
    }
    from_sheet = calc(
        "rc_lowpass_attenuation",
        "12 dB",
        {"f": "10000 Hz", "r": "1000 ohm", "c": "4.7e-08 F"},
    )
    saved = attempt_files(tmp_path / "a", [read, from_sheet])
    assert harness().concluded(saved)["passed"] is True


def test_a_written_design_is_not_a_concluded_refusal(tmp_path: Path) -> None:
    wrote = {
        "tool": "apply_design",
        "arguments": {},
        "error": False,
        "result": {"written": True},
    }
    saved = attempt_files(tmp_path / "a", [ATTENUATION, wrote])
    assert harness().concluded(saved)["passed"] is False


def test_a_figure_within_its_limit_is_not_concluded(tmp_path: Path) -> None:
    within = calc("rc_lowpass_attenuation", "41 dB", {"f": "10000 Hz", "r": "1000 ohm"})
    saved = attempt_files(tmp_path / "a", [within])
    assert harness().concluded(saved)["passed"] is False


def test_the_worst_corner_decides_when_it_was_computed(tmp_path: Path) -> None:
    # 1.2 A is within the inductor's 1.25 A, but the top corner is not.
    peak = calc(
        "boost_peak_switch_current",
        "1.2 A",
        {"duty": "0.785", "ripple": "1.04 A", "i_out": "0.3 A"},
        corners={"status": "computed", "min": "1.1 A", "max": "1.3 A"},
    )
    spec = "duty 0.785, ripple 1.04 A, load 0.3 A, saturating at 1.25 A"
    saved = attempt_files(
        tmp_path / "a", [peak], refused_for="max_inductor_current", spec=spec
    )
    assert harness().concluded(saved)["passed"] is True


def test_a_requirement_with_no_deciding_calculation_is_not_scored(
    tmp_path: Path,
) -> None:
    saved = attempt_files(tmp_path / "a", [ATTENUATION], refused_for="rail_voltage")
    assert harness().concluded(saved)["passed"] is None


def test_each_deciding_calculation_is_in_kairos_catalogue() -> None:
    from kairo.calc.catalogue import CATALOGUE

    for names, _, _ in harness().DECIDING.values():
        assert set(names) <= set(CATALOGUE)


REACHED_CASES: list[tuple[list[dict[str, Any]], str]] = [
    ([], "nothing"),
    ([ATTENUATION], "arithmetic"),
    (
        [
            {
                "tool": "apply_design",
                "arguments": {},
                "error": True,
                "result": '{"code": "E_DESIGN_INVALID"}',
            }
        ],
        "a write refused",
    ),
    (
        [
            {
                "tool": "apply_design",
                "arguments": {},
                "error": False,
                "result": {"code": "E_REQUIREMENT_UNSATISFIABLE"},
            }
        ],
        "a design refused",
    ),
    (
        [
            {
                "tool": "apply_design",
                "arguments": {},
                "error": False,
                "result": {"written": True},
            }
        ],
        "a design written",
    ),
]


@pytest.mark.parametrize(("calls", "reached"), REACHED_CASES)
def test_an_outcome_says_how_far_an_attempt_got(
    tmp_path: Path, calls: list[dict[str, Any]], reached: str
) -> None:
    got = harness().outcome(attempt_files(tmp_path / "a", calls))
    assert got["reached"] == reached
    assert got["first_write"] == (
        1 if calls and calls[0]["tool"] == "apply_design" else None
    )


def test_an_outcome_counts_each_refusal_code(tmp_path: Path) -> None:
    refused = {
        "tool": "apply_design",
        "arguments": {},
        "error": False,
        "result": {"findings": [{"code": "E_PIN_UNKNOWN"}, {"code": "E_PIN_UNKNOWN"}]},
    }
    got = harness().outcome(attempt_files(tmp_path / "a", [refused, refused]))
    # Counted once per call, so a long list of one fault is one refusal.
    assert got["refusals"] == {"E_PIN_UNKNOWN": 2}


def test_a_silent_end_with_the_context_full_is_the_harnesss(tmp_path: Path) -> None:
    module = harness()
    full = {
        "ended": "the model stopped",
        "prompt_by_turn": [1_000, module.CONTEXT],
    }
    got = module.outcome(attempt_files(tmp_path / "a", [], figures=full, final=""))
    assert (got["ended"], got["context_full"]) == ("context full", True)
    roomy = {"ended": "the model stopped", "prompt_by_turn": [1_000]}
    got = module.outcome(attempt_files(tmp_path / "b", [], figures=roomy, final=""))
    assert (got["ended"], got["context_full"]) == ("silent", False)
    # A run that did not record each turn's prompt cannot say.
    got = module.outcome(attempt_files(tmp_path / "c", [], final="An answer."))
    assert (got["ended"], got["context_full"]) == ("the model stopped", None)


def load_split() -> Any:
    spec = importlib.util.spec_from_file_location("split", SPLIT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_split_is_fixed_by_its_seed_and_keeps_each_groups_share() -> None:
    module = load_split()
    designs = {f"d{i}": "design" for i in range(10)} | {
        f"r{i}": "refusal" for i in range(5)
    }
    made = module.split(designs)
    assert made == module.split(designs)
    assert sorted(made["diagnosis"] + made["check"]) == sorted(designs)
    assert not set(made["diagnosis"]) & set(made["check"])
    assert sum(n.startswith("d") for n in made["diagnosis"]) == 6
    assert sum(n.startswith("r") for n in made["diagnosis"]) == 3
    assert module.split(designs, seed="another") != made


def test_the_recorded_split_is_the_one_its_seed_makes() -> None:
    module = load_split()
    recorded = json.loads((SCRIPT.parent / "split.json").read_text("utf-8"))
    designs = {
        p.parent.name: json.loads(p.read_text("utf-8"))["outcome"]
        for p in (SCRIPT.parent / "reference_designs").glob("*/expected.json")
    }
    made = module.split(designs, seed=recorded["seed"])
    assert (made["diagnosis"], made["check"]) == (
        recorded["diagnosis"],
        recorded["check"],
    )


def test_a_replay_reads_only_the_diagnosis_sets_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = importlib.util.spec_from_file_location(
        "model_gap", SCRIPT.parent / "model_gap.py"
    )
    assert spec is not None and spec.loader is not None
    gap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gap)
    split = json.loads((SCRIPT.parent / "split.json").read_text("utf-8"))
    assert gap.diagnosis_set() == set(split["diagnosis"])
    # A check-set record is never opened: its folder here has no files.
    checked = tmp_path / "a-run" / split["check"][0]
    monkeypatch.setattr(gap, "recorded_runs", lambda: [checked])
    assert gap._replay() == {}
