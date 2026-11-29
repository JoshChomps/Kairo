"""The compiled router loops find exactly what the Python ones find."""

# The router's copper shapes are built directly here.
# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
from typing import Any

import pytest

from kairo.pcb.autoroute import Settings, route_board
from kairo.pcb.autoroute import board as board_module
from kairo.pcb.autoroute import grid as grid_module
from kairo.pcb.autoroute.grid import _Shape
from kairo.pcb.specctra import NetClass

pytest.importorskip("kairo._fast", reason="the compiled search is not built here")

BOARD = [(0.0, 0.0), (24.0, 0.0), (24.0, 24.0), (0.0, 24.0)]
TUNE = Settings(pitch=0.25, iterations=6, margin=4.0)


def board(seed: int) -> tuple[list[_Shape], list[NetClass]]:
    """Random pads on two layers, with every branch of the search in use.

    A wide class (its own ring of cells), a pair that must keep a voltage's
    spacing (the far claims), through pads (vias' hole spacing) and a row
    of fine-pitch pads (grazing diagonals).
    """
    rng = random.Random(seed)
    shapes: list[_Shape] = []
    names = [f"N{k}" for k in range(10)]
    for name in names:
        for _ in range(rng.choice((2, 2, 3))):
            x, y = rng.uniform(2, 22), rng.uniform(2, 22)
            layer = rng.choice(("F.Cu", "B.Cu", "*"))
            h = rng.choice((0.3, 0.5))
            shapes.append(_Shape(name, layer, box=(x - h, y - h, x + h, y + h)))
    for k in range(6):
        x = 8.0 + 0.5 * k
        net = names[k % len(names)]
        shapes.append(_Shape(net, "F.Cu", box=(x - 0.12, 11.6, x + 0.12, 12.4)))
    classes = [
        NetClass("power", 0.6, 0.3, tuple(names[:2]), (("signal", 0.64),)),
        NetClass("signal", 0.25, 0.2, tuple(names[2:7])),
        NetClass("default", 0.25, 0.2, tuple(names[7:])),
    ]
    return shapes, classes


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_compiled_search_routes_a_board_as_the_python_search_does(
    seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes, classes = board(seed)
    layers = ["F.Cu", "B.Cu"]
    # The grazing steps barred are compared too: a step barred wrongly
    # need not change a route on a small board.
    tables: list[list[dict[int, tuple[int, ...]]]] = []
    real = board_module._grazes_all

    def kept(*args: Any) -> list[dict[int, tuple[int, ...]]]:
        found = real(*args)
        tables.append(found)
        return found

    monkeypatch.setattr(board_module, "_grazes_all", kept)
    fast_stats: dict[str, object] = {}
    fast = route_board(shapes, BOARD, layers, classes, TUNE, stats=fast_stats)
    monkeypatch.setattr(grid_module, "_FAST", None)
    slow_stats: dict[str, object] = {}
    slow = route_board(shapes, BOARD, layers, classes, TUNE, stats=slow_stats)
    assert fast_stats["routed"], "the board must route something to compare"
    assert sum(len(t) for t in tables[0]) > 1000, "the board must graze to compare"
    assert tables[0] == tables[1]
    assert fast == slow
    times = {"setup_s", "negotiate_s", "legalize_s"}
    assert {k: v for k, v in fast_stats.items() if k not in times} == {
        k: v for k, v in slow_stats.items() if k not in times
    }


def test_compiled_ffi_rejects_bad_dimensions_and_bounds_with_value_error() -> None:
    from array import array

    from kairo import _fast

    search = _fast.Search(8)
    foes = [array("i", [0] * 4), array("i", [0] * 4), array("i", [0] * 4)]
    use = array("i", [0] * 8)
    history = array("d", [0.0] * 8)
    moves = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
    turn = [0.0, 0.2, 0.5]

    bad_cases: tuple[dict[str, Any], ...] = (
        {"nx": 0, "ny": 2},
        {"sources": [999]},
        {"foes": []},
        {"use_": array("i", [0] * 2)},
        {"history": array("d", [0.0] * 2)},
        {"turn": [0.0]},
    )
    for kwargs in bad_cases:
        args: dict[str, Any] = {
            "nx": 2,
            "ny": 2,
            "layers": 2,
            "sources": [0],
            "goal": {3},
            "bbox": (0, 0, 1, 1),
            "window": (0, 0, 1, 1),
            "foes": foes,
            "number": 1,
            "use_": use,
            "history": history,
            "present": 1.0,
            "weight": 1.0,
            "via_cost": 4.0,
            "wrong": 1.0,
            "moves": moves,
            "steps": (1.0, 1.4),
            "turn": turn,
            "own": set(),
            "hard": False,
            "grazes": None,
            "pad_of": {},
            "wide": None,
            "far": [],
            "ring": [(0, 0)],
            "drilled": set(),
            "hole_ring": [(0, 0)],
            **kwargs,
        }
        with pytest.raises(ValueError):
            search.find(**args)

    # Window extending beyond the grid is clamped instead of indexing out of bounds.
    found = search.find(
        2,
        2,
        2,
        [0],
        {3},
        (0, 0, 1, 1),
        (-5, -5, 50, 50),
        foes,
        1,
        use,
        history,
        1.0,
        1.0,
        4.0,
        1.0,
        moves,
        (1.0, 1.4),
        turn,
        set(),
        False,
        None,
        {},
        None,
        [],
        [(0, 0)],
        set(),
        [(0, 0)],
    )
    assert found is not None and found[-1] == 3

    grazer = _fast.Grazer([(1, 0, 0, (0.0, 0.0, 1.0, 1.0), None, None)])
    with pytest.raises(ValueError):
        grazer.grazes(
            [array("i", [0] * 4)],
            -1,
            2,
            [0.0, 1.0],
            [0.0, 1.0],
            set(),
            [0.2],
            0.2,
            0.1,
            1.0,
        )
    with pytest.raises(ValueError):
        grazer.grazes(
            [array("i", [0] * 4)], 2, 2, [0.0], [0.0, 1.0], set(), [0.2], 0.2, 0.1, 1.0
        )

    arr = _fast.Arrangement(
        [[((0, 0, 1, 1), [])]],
        [[]],
        [[]],
        array("q", [0]),
        array("q", [0]),
        array("q", [0]),
        array("b", [1]),
        0,
        1.0,
        1.0,
        1.0,
        1.0,
        0.1,
        0.1,
    )
    with pytest.raises(ValueError):
        arr.fits(5, 0, 0, 0)
    with pytest.raises(ValueError):
        arr.take(5)
    with pytest.raises(ValueError):
        arr.free(5)
    with pytest.raises(ValueError):
        arr.local(5)
    with pytest.raises(ValueError):
        arr.recount([5])
