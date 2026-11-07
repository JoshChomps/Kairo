"""The reasons a design gives, kept with the project and shown in a review."""

# These tests change plain JSON data, which a strict type checker cannot follow.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from minilib import ldo, make_index
from pydantic import ValidationError

import kairo.design_tools
from kairo.build import BuildResult
from kairo.design_log import DESCRIBED, DESIGN_LOG, REVIEW_FILE, describe
from kairo.design_tools import DesignTools
from kairo.ir import Design, apply_patch, parse_patch
from kairo.kicad.cli import KicadCli
from kairo.server import Settings, Workspace
from kairo.verify.checklist import FOR_THE_MODEL
from kairo.verify.report import make_report

FAKE = Path(__file__).resolve().parent.parent / "fakes" / "fake_kicad_cli.py"

#: Reasons full of numbers that disagree with the design, so a result
#: that read any of them would change.
REASONS: dict[str, Any] = {
    "R1": {
        "why": "470 ohm sets the LED at 2.8 mA from 3.3 V",
        "rests_on": ["calc led_current: 2.8 mA", "user: LED at 20mA"],
    },
    "U1": {"why": "A 3.3 V LDO with 5 V in; theta_ja 40 degC/W"},
    "+3V3": {"why": "The MCU wants 3.3V +/- 1%", "rests_on": ["user"]},
    "indicator": {"why": "Shows the rail is up"},
    "design": {"why": "Smallest parts count for a 300mA rail"},
}


def reasoned() -> dict[str, Any]:
    return {**ldo(), "rationale": json.loads(json.dumps(REASONS))}


def tools_on(tmp_path: Path, mode: str) -> DesignTools:
    libraries = tmp_path / "libraries"
    libraries.mkdir(exist_ok=True)
    (tmp_path / "root").mkdir(exist_ok=True)
    settings = Settings((tmp_path / "root",), tmp_path / "cache", tier="write")
    cli = KicadCli((sys.executable, str(FAKE), mode), temp_root=tmp_path)
    return DesignTools(Workspace(settings, cli=cli, index=make_index(libraries)))


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """Stand in for KiCad's build: write the files through the session, pass."""
    written: list[dict[str, str]] = []

    def build(design: Design, folder: Path, *_: Any, **kw: Any) -> BuildResult:
        files = {
            f"{design.design}.kicad_pro": "{}\n",
            f"{design.design}.kicad_sch": "(kicad_sch)\n",
            **kw["extra"],
        }
        written.append(files)
        report = kw["session"].write(files)
        return BuildResult(
            True,
            make_report([], ["L0", "L1", "L2", "L3", "L4"]),
            (),
            None,
            report.changes,
        )

    monkeypatch.setattr(kairo.design_tools, "build_project", build)
    return written


def test_a_rationale_round_trips_and_names_only_what_the_design_has() -> None:
    design = Design.model_validate(reasoned())
    assert design.rationale["R1"].rests_on[0] == "calc led_current: 2.8 mA"
    again = Design.model_validate(design.model_dump(mode="json"))
    assert again == design
    # A design without reasons is written as before.
    assert "rationale" not in Design.model_validate(ldo()).model_dump(
        mode="json", exclude_defaults=True
    )

    for bad, message in (
        ({"R9": {"why": "x"}}, "rationale names 'R9'"),
        ({"R1": {"why": ""}}, "at least 1 character"),
        ({"R1": {"why": "x" * 301}}, "at most 300 characters"),
        ({"R1": {"why": "x", "value": "470"}}, "Extra inputs"),
        ({"R1": {"why": 470}}, "valid string"),
    ):
        with pytest.raises(ValidationError, match=message):
            Design.model_validate({**ldo(), "rationale": bad})


def test_a_patch_sets_and_drops_a_reason_and_a_removed_part_takes_its_own() -> None:
    design = Design.model_validate(reasoned())
    changed = apply_patch(
        design,
        parse_patch(
            [
                {"op": "set_rationale", "name": "C2", "rationale": {"why": "Output"}},
                {"op": "set_rationale", "name": "U1", "rationale": None},
                {"op": "remove", "ref": "R1"},
                {"op": "remove", "ref": "D1"},
            ]
        ),
    )
    assert set(changed.rationale) == {"C2", "+3V3", "indicator", "design"}
    assert changed.rationale["C2"].why == "Output"


def test_no_result_takes_a_number_from_a_reason(tmp_path: Path) -> None:
    tools = tools_on(tmp_path, "silent")
    for check in (tools.plan_design, tools.analyze_power_tree, tools.accuracy_report):
        assert check(reasoned()) == check(ldo()), check.__name__


def test_the_reasons_are_kept_in_the_project_through_the_transaction(
    tmp_path: Path, built: list[dict[str, str]]
) -> None:
    tools = tools_on(tmp_path, "silent")
    folder = tmp_path / "root" / "ldo"
    plain = tools.apply_design(ldo(), str(folder))
    assert plain["written"] is True
    # A design that gives no reason writes no log.
    assert DESIGN_LOG not in built[-1] and not (folder / DESIGN_LOG).exists()

    tools.edit_design(
        str(folder),
        [
            {"op": "set_rationale", "name": k, "rationale": v}
            for k, v in REASONS.items()
        ],
    )
    log = json.loads((folder / DESIGN_LOG).read_text(encoding="utf-8"))
    entries = {entry["name"]: entry for entry in log["rationale"]}
    assert entries["R1"] == {
        "name": "R1",
        "kind": "part",
        "part": "Device:R",
        "value": "1k",
        "why": REASONS["R1"]["why"],
        "rests_on": REASONS["R1"]["rests_on"],
    }
    assert entries["indicator"]["parts"] == ["R1", "D1"]
    assert entries["design"]["kind"] == "design"
    assert "checked none of it" in log["note"]

    # Dropping every reason rewrites the log rather than leaving it stale,
    # and undo puts the last one back from the session's backup.
    tools.edit_design(
        str(folder),
        [{"op": "set_rationale", "name": k, "rationale": None} for k in REASONS],
    )
    assert (
        json.loads((folder / DESIGN_LOG).read_text(encoding="utf-8"))["rationale"] == []
    )
    tools.undo(str(folder))
    assert len(json.loads((folder / DESIGN_LOG).read_text("utf-8"))["rationale"]) == 5


def test_a_review_puts_results_parts_reasons_and_drawing_together(
    tmp_path: Path, built: list[dict[str, str]]
) -> None:
    tools = tools_on(tmp_path, "svg")
    folder = tmp_path / "root" / "ldo"
    tools.apply_design(reasoned(), str(folder))
    out = tools.review_project(str(folder))

    first = out["requirements"][0]
    assert (first["type"], first["status"]) == ("max_junction_temp", "unverified")
    # Each unverified result keeps its to_resolve lines as Kairo gave them.
    applied = tools.plan_design(reasoned())["unverified"]
    assert [u["type"] for u in out["unverified"]] == applied
    assert any("i_q" in line for line in out["unverified"][0]["to_resolve"])
    parts = {p["ref"]: p for p in out["parts"]}
    assert parts["R1"]["value"] == "1k"
    assert parts["R1"]["why"] == REASONS["R1"]["why"]
    assert parts["R1"]["rests_on"] == REASONS["R1"]["rests_on"]
    assert "why" not in parts["C1"]
    assert out["without_reason"] == ["J1", "C1", "C2", "D1"]
    assert {r["name"] for r in out["reasons"]} == {"+3V3", "indicator", "design"}
    assert [Path(i).suffix for i in out["images"]] == [".svg", ".svg"]
    assert out["log"] == str(folder / DESIGN_LOG)
    # Small enough for a model to read in one call.
    assert len(json.dumps(out)) < 6_000

    page = Path(out["page"])
    assert page.name == REVIEW_FILE and page.parent == Path(out["images"][0]).parent
    text = page.read_text(encoding="utf-8")
    assert "| R1 | Device:R | 1k | 470 ohm sets the LED" in text
    assert "](demo.svg)" in text and "## Unverified" in text
    # The page is Kairo's view; the project holds only what the build wrote.
    assert not (folder / REVIEW_FILE).exists()


def test_a_review_without_a_drawing_still_gives_the_rest(
    tmp_path: Path, built: list[dict[str, str]]
) -> None:
    tools = tools_on(tmp_path, "silent")
    folder = tmp_path / "root" / "ldo"
    tools.apply_design(reasoned(), str(folder))
    out = tools.review_project(str(folder))
    assert out["images"] == [] and out["drawing"].startswith("E_RENDER_UNAVAILABLE")
    assert out["parts"] and "No drawing: E_RENDER_UNAVAILABLE" in Path(
        out["page"]
    ).read_text(encoding="utf-8")


def test_the_circuit_is_described_in_words_from_its_connections_alone() -> None:
    assert describe(Design.model_validate(reasoned())) == [
        "VIN_5V (5.0V) reaches J1 (Conn, Pin_1 to Pin_2), then GND.",
        "VIN_5V (5.0V) reaches C1 (10uF), then GND.",
        "+3V3 (3.3V) reaches C2 (22uF), then GND.",
        "+3V3 (3.3V) reaches R1 (1k), then D1 (LED, A to K), then GND.",
        "U1 (REG-3.3) has VI on VIN_5V (5.0V), VO on +3V3 (3.3V), GND on GND.",
    ]
    # A reason's words never reach the description: only stated values do.
    assert "470" not in " ".join(describe(Design.model_validate(reasoned())))
    # A long circuit is cut short, and says how much was left out.
    wide = ldo()
    many = {f"R{n}": {"lib_id": "Device:R", "value": "1k"} for n in range(10, 60)}
    wide["components"].update(many)
    wide["connections"]["LED_A"] += [f"R{n}.1" for n in range(10, 60)]
    wide["connections"]["GND"] += [f"R{n}.2" for n in range(10, 60)]
    said = describe(Design.model_validate(wide))
    assert len(said) == DESCRIBED and said[-1].startswith("And ")


def test_the_checklist_says_who_answered_each_question(
    tmp_path: Path, built: list[dict[str, str]]
) -> None:
    tools = tools_on(tmp_path, "svg")
    folder = tmp_path / "root" / "ldo"
    tools.apply_design(reasoned(), str(folder))
    out = tools.review_project(str(folder))
    assert out["circuit"] == describe(Design.model_validate(reasoned()))
    items = {item["question"]: item for item in out["checklist"]}
    decoupled = items["Is a decoupling capacitor beside U1's supply pin on VIN_5V?"]
    # C1 is drawn with the connector, in another block, far from U1.
    assert (decoupled["by"], decoupled["answer"]) == ("kairo", "no")
    assert decoupled["detail"].startswith("nearest is C1, ")
    assert "J1 is drawn nearer it" in decoupled["detail"]
    flow = items["Does the sheet read left to right in the order of its blocks?"]
    assert flow["answer"] == "yes"
    power = items["Are the power and ground symbols upright?"]
    # The writer turns a ground that would face a supply (A179); Kairo says so.
    assert power["answer"] == "no" and "GND at" in power["detail"]
    assert (
        items["Is every label and value clear of the others, of parts and of wires?"][
            "answer"
        ]
        == "yes"
    )
    for question in FOR_THE_MODEL:
        assert items[question] == {"question": question, "by": "model"}
    text = Path(out["page"]).read_text(encoding="utf-8")
    assert "## The circuit in words" in text and "## Checklist" in text
    assert (
        "Kairo: no, nearest is C1" in text and "For the model, from the image" in text
    )

    # Drawn with the regulator, and the connector moved off to the right,
    # the same capacitor is answered yes. With the connector still at the
    # left, C1 would sit midway between it and U1, and the answer is no.
    near = reasoned()
    near["blocks"]["power_in"].remove("C1")
    near["blocks"]["regulator"].insert(1, "C1")
    near["placement"]["order"] = ["regulator", "indicator", "power_in"]
    tools.apply_design(near, str(folder))
    items = {i["question"]: i for i in tools.review_project(str(folder))["checklist"]}
    decoupled = items["Is a decoupling capacitor beside U1's supply pin on VIN_5V?"]
    assert decoupled["answer"] == "yes", decoupled["detail"]
    assert decoupled["detail"] == "C1 is drawn nearer U1 than any other part"


def test_a_design_on_sheets_is_answered_sheet_by_sheet(
    tmp_path: Path, built: list[dict[str, str]]
) -> None:
    tools = tools_on(tmp_path, "svg")
    folder = tmp_path / "root" / "ldo"
    question = "Is a decoupling capacitor beside U1's supply pin on VIN_5V?"

    def answers(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        tools.apply_design(data, str(folder))
        out = tools.review_project(str(folder))
        return {item["question"]: item for item in out["checklist"]}

    split: dict[str, Any] = {
        **reasoned(),
        "placement": {"order": []},
        "sheets": {
            "supply": {"title": "Supply", "blocks": ["power_in", "regulator"]},
            "light": {"title": "Indicator", "blocks": ["indicator"]},
        },
    }
    assert answers(split)[question]["by"] == "kairo"
    # C1 drawn on the other sheet is not beside U1.
    split["blocks"]["power_in"].remove("C1")
    split["blocks"]["indicator"].append("C1")
    away = answers(split)[question]
    assert away["answer"] == "no"
    assert away["detail"] == "no capacitor joining VIN_5V to ground is on U1's sheet"
