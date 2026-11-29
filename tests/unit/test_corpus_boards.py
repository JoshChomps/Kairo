from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

FOLDER = Path(__file__).resolve().parent.parent.parent / "evals" / "corpus"


def boards() -> Any:
    sys.path.insert(0, str(FOLDER))
    spec = importlib.util.spec_from_file_location("boards", FOLDER / "boards.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A dataclass looks its module up by name.
    sys.modules["boards"] = module
    spec.loader.exec_module(module)
    return module


def test_a_board_read_back_from_json_keeps_its_boxes_as_tuples() -> None:
    # The placer keys parts on their outlines, and a box read back from
    # JSON as a list could not be hashed: every placed board crashed.
    module = boards()
    pad = module.Pad("1", "GND", "", "passive", 1, 2, 0.5, 0, 0.6, 0.6, 0, "F.Cu")
    part = module.Part(
        "C1", "100n", "C_0402", 1, 2, 0, False, [pad], (-1, -1, 1, 1), (-0.5, 0, 0, 1)
    )
    board = module.Board(
        9, [part], ["F.Cu"], (0, 0, 10, 10), 0, 0, {}, {}, [("GND", ["F.Cu"])], {}, {}
    )
    data = json.loads(json.dumps(module.board_to_json(board)))
    again = module.board_from_json(data)
    assert again == board
    assert hash((again.outline, again.parts[0].courtyard, again.parts[0].body))
