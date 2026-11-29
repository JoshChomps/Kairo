"""Read a KiCad board file into parts, pads and nets, as the corpus study uses them.

Read with Kairo's own S-expression reader, from KiCad's board format as
KiCad 6 and later save it: a pad's ``at`` is about its footprint's origin,
turned with the footprint; a footprint on the back stores its pads already
mirrored; a pad's net is the last text in its ``net`` list, and its pin's
name and type are its ``pinfunction`` and ``pintype``. Those are the facts
`evals/routing/import_board.py` reads, with the ones the study needs added:
values, footprints, courtyards and pin names.

Also here is how a repository falls in the split, which everything that
draws on the corpus shares, and how the study names a part's role and a
net's. Those names are this study's guesses from references, footprints
and net names. They are good enough to count with and never enter Kairo.
"""

# The board format is walked as loose S-expressions.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from kairo.kicad.sexpr import Atom, SList, parse
from kairo.pcb.geometry import rotate

Rect = tuple[float, float, float, float]


@dataclass(slots=True)
class Pad:
    """One pad, placed on the board.

    Attributes:
        number: Its number.
        net: Its net, empty if none.
        pin: The symbol pin's name.
        kind: The symbol pin's type, such as ``power_in``.
        x: Its centre on the board, in mm.
        y: Its centre on the board, in mm.
        lx: Its centre about its footprint's origin, unturned, in mm.
        ly: Its centre about its footprint's origin, unturned, in mm.
        w: Its width, in its own frame, in mm.
        h: Its height, in its own frame, in mm.
        angle: Its angle on the board, in degrees.
        layer: ``*`` for a through pad, else its copper layer.
    """

    number: str
    net: str
    pin: str
    kind: str
    x: float
    y: float
    lx: float
    ly: float
    w: float
    h: float
    angle: float
    layer: str


@dataclass(slots=True)
class Part:
    """One footprint on the board.

    Attributes:
        ref: Its reference.
        value: Its value.
        footprint: Its library name, such as ``Capacitor_SMD:C_0402``.
        x: Its origin on the board, in mm.
        y: Its origin on the board, in mm.
        turn: Its turn, in degrees.
        back: Whether it stands on the back.
        pads: Its copper pads.
        courtyard: Its courtyard's box about its origin, unturned, or None.
        body: Its fabrication outline's box likewise, or None.
        virtual: Whether KiCad marks it as on the board only.
    """

    ref: str
    value: str
    footprint: str
    x: float
    y: float
    turn: float
    back: bool
    pads: list[Pad] = field(default_factory=list[Pad])
    courtyard: Rect | None = None
    body: Rect | None = None
    virtual: bool = False


@dataclass(slots=True)
class Board:
    """What the study reads of a board file.

    Attributes:
        version: The file's format version.
        parts: Its footprints.
        layers: Its copper layers, top first.
        outline: The box around its Edge.Cuts drawing, or None.
        track_mm: The length of its tracks, in mm.
        vias: Its via count.
        widths: Each track width's length, in mm by mm.
        via_sizes: Each via's diameter and drill, by count.
        zones: Each pour's net and layers.
        track_nets: Each net's track length, in mm.
        via_nets: Each net's via count.
    """

    version: int
    parts: list[Part]
    layers: list[str]
    outline: Rect | None
    track_mm: float
    vias: int
    widths: dict[str, float]
    via_sizes: dict[str, int]
    zones: list[tuple[str, list[str]]]
    track_nets: dict[str, float]
    via_nets: dict[str, int]


def _floats(node: SList) -> list[float]:
    return [float(v) for v in node.values() if _number(v)]


def _number(value: object) -> bool:
    try:
        float(str(value))
    except ValueError:
        return False
    return True


def _word(node: SList, index: int = 0) -> str:
    values = node.values()
    return str(values[index]) if len(values) > index else ""


def _layer_of(node: SList) -> str:
    layer = node.first("layer")
    return _word(layer) if layer is not None else ""


def _points(node: SList) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for key in ("start", "end", "mid", "center"):
        point = node.first(key)
        if point is not None:
            xy = _floats(point)
            if len(xy) >= 2:
                points.append((xy[0], xy[1]))
    pts = node.first("pts")
    if pts is not None:
        points += [tuple(_floats(p)[:2]) for p in pts.lists("xy")]  # type: ignore[misc]
    if (
        node.items
        and isinstance(node.items[0], Atom)
        and "circle" in str(node.items[0].value)
    ):
        center, end = node.first("center"), node.first("end")
        if center is not None and end is not None:
            cx, cy = _floats(center)[:2]
            r = math.dist((cx, cy), tuple(_floats(end)[:2]))
            points += [(cx - r, cy - r), (cx + r, cy + r)]
    return points


def _box(points: list[tuple[float, float]]) -> Rect | None:
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def _texts(footprint: SList) -> tuple[str, str]:
    """A footprint's reference and value, from KiCad 6's or 8's way of writing them."""
    ref = value = ""
    for text in footprint.lists("fp_text"):
        if _word(text, 0) == "reference":
            ref = _word(text, 1)
        elif _word(text, 0) == "value":
            value = _word(text, 1)
    for prop in footprint.lists("property"):
        if _word(prop, 0) == "Reference":
            ref = _word(prop, 1)
        elif _word(prop, 0) == "Value":
            value = _word(prop, 1)
    return ref, value


def _part(node: SList) -> Part | None:
    at = node.first("at")
    if at is None:
        return None
    place = _floats(at)
    x, y = place[0], place[1]
    turn = place[2] if len(place) > 2 else 0.0
    ref, value = _texts(node)
    attr = node.first("attr")
    words = {str(v) for v in attr.values()} if attr is not None else set()
    part = Part(
        ref,
        value,
        _word(node, 0),
        x,
        y,
        turn,
        _layer_of(node).startswith("B."),
        virtual="board_only" in words,
    )
    yards: list[tuple[float, float]] = []
    fabs: list[tuple[float, float]] = []
    for item in node.lists():
        layer = _layer_of(item)
        if layer.endswith("CrtYd"):
            yards += _points(item)
        elif layer.endswith(".Fab") and not (
            item.items and str(getattr(item.items[0], "value", "")).endswith("text")
        ):
            fabs += _points(item)
    part.courtyard, part.body = _box(yards), _box(fabs)
    for pad in node.lists("pad"):
        kind = str(pad.items[2].value) if isinstance(pad.items[2], Atom) else ""
        where, size = pad.first("at"), pad.first("size")
        if where is None or size is None or kind == "np_thru_hole":
            continue
        p = _floats(where)
        w, h = _floats(size)[:2]
        dx, dy = rotate(p[0], p[1], turn)
        listed = pad.first("layers")
        names = [str(v) for v in listed.values()] if listed is not None else []
        if kind == "thru_hole" or "*.Cu" in names:
            layer = "*"
        else:
            layer = next((n for n in names if n.endswith(".Cu")), "")
        if not layer:
            continue
        net = pad.first("net")
        function, pintype = pad.first("pinfunction"), pad.first("pintype")
        part.pads.append(
            Pad(
                _word(pad, 0),
                str(net.values()[-1]) if net is not None and net.values() else "",
                _word(function) if function is not None else "",
                _word(pintype) if pintype is not None else "",
                round(x + dx, 4),
                round(y + dy, 4),
                p[0],
                p[1],
                w,
                h,
                p[2] if len(p) > 2 else turn,
                layer,
            )
        )
    return part


def read_pcb(text: str) -> Board:
    """Read a board file.

    Args:
        text: The file's text.

    Returns:
        Its parts and copper, in mm.

    Raises:
        ValueError: If it is not a board file or has no format version.
    """
    root = parse(text).root
    version = root.first("version")
    if version is None:
        raise ValueError("no format version")
    table = root.first("layers")
    copper = [
        _word(entry, 0)
        for entry in (table.lists() if table is not None else [])
        if _word(entry, 0).endswith(".Cu")
    ]
    parts = [p for p in (_part(f) for f in root.lists("footprint")) if p is not None]
    edge: list[tuple[float, float]] = []
    for item in root.lists():
        if _layer_of(item) == "Edge.Cuts":
            edge += _points(item)
    names = {}
    for net in root.lists("net"):
        values = net.values()
        if len(values) >= 2:
            names[str(values[0])] = str(values[1])
    length = 0.0
    widths: dict[str, float] = {}
    by_net: dict[str, float] = {}
    for segment in (*root.lists("segment"), *root.lists("arc")):
        start, end, width = (segment.first(k) for k in ("start", "end", "width"))
        if start is None or end is None or width is None:
            continue
        a = _floats(start)[:2]
        b = _floats(end)[:2]
        run = math.dist(a, b)
        length += run
        key = f"{_floats(width)[0]:g}"
        widths[key] = widths.get(key, 0.0) + run
        net = segment.first("net")
        name = names.get(_word(net), _word(net)) if net is not None else ""
        by_net[name] = by_net.get(name, 0.0) + run
    via_sizes: dict[str, int] = {}
    vias = root.lists("via")
    via_nets: dict[str, int] = {}
    for via in vias:
        net = via.first("net")
        name = names.get(_word(net), _word(net)) if net is not None else ""
        via_nets[name] = via_nets.get(name, 0) + 1
        size, drill = via.first("size"), via.first("drill")
        if size is not None and drill is not None:
            key = f"{_floats(size)[0]:g}/{_floats(drill)[0]:g}"
            via_sizes[key] = via_sizes.get(key, 0) + 1
    zones: list[tuple[str, list[str]]] = []
    for zone in root.lists("zone"):
        name = zone.first("net_name")
        one = zone.first("layer")
        many = zone.first("layers")
        layers = [_word(one)] if one is not None else []
        if many is not None:
            layers = [str(v) for v in many.values()]
        zones.append((_word(name) if name is not None else "", layers))
    return Board(
        int(_word(version)),
        parts,
        copper,
        _box(edge),
        round(length, 1),
        len(vias),
        {k: round(v, 1) for k, v in widths.items()},
        via_sizes,
        zones,
        {k: round(v, 1) for k, v in by_net.items()},
        via_nets,
    )


def board_from_json(data: dict[str, Any]) -> Board:
    """A board as `asdict` left it."""
    parts: list[Part] = []
    for p in data["parts"]:
        fields: dict[str, Any] = {**p, "pads": [Pad(**pad) for pad in p["pads"]]}
        # JSON keeps a box as a list; the placer keys on outlines, so a
        # box must be a tuple again.
        for name in ("courtyard", "body"):
            fields[name] = _rect(fields.get(name))
        parts.append(Part(**fields))
    board: dict[str, Any] = {
        **data,
        "parts": parts,
        "outline": _rect(data.get("outline")),
        "zones": [(net, list(layers)) for net, layers in data["zones"]],
    }
    return Board(**board)


def _rect(box: list[float] | None) -> Rect | None:
    return None if box is None else (box[0], box[1], box[2], box[3])


def board_to_json(board: Board) -> dict[str, Any]:
    """A board as plain data."""
    return asdict(board)


def held_back(owner: str) -> bool:
    """Whether a repository's owner falls in the quarter kept from all tuning.

    The split goes by a hash of the owner, so it cannot be steered, and an
    owner's repositories all fall on one side: boards by one designer share
    habits, and often parts of one drawing.
    """
    return hashlib.sha256(owner.lower().encode()).digest()[0] < 64


_GROUND = re.compile(r"(^|[^A-Z])[ADPSCEIO]?(GND|VSS|VEE|EARTH|GROUND)[A-Z0-9]*$")
_SUPPLY = re.compile(
    r"(^|/)(\+|-)?(\d+V\d*|\d+[.,]\d+V|V?(CC|DD|BAT|BUS|IN|SYS|SUPPLY|MAIN)\w*|"
    r"VDD\w*|VCC\w*|VIO|AVDD|DVDD|VREF|\d+V\d*_?\w*)$"
)
_VOLTS = re.compile(r"(?:^|[+/_])(\d+)V(\d*)|(\d+)[.,](\d+)V")


def net_tail(net: str) -> str:
    """A net's last name, in capitals, without its sheet path."""
    return net.rsplit("/", 1)[-1].upper().lstrip("~{").rstrip("}")


def is_ground(net: str) -> bool:
    """Whether a net's name reads as a ground or negative return."""
    return (
        bool(net)
        and not net.startswith("Net-(")
        and bool(_GROUND.search(net_tail(net)))
    )


def net_volts(net: str) -> float | None:
    """The voltage a supply's name says, if it says one: +3V3, 5V, 1.8V."""
    found = _VOLTS.search(net_tail(net))
    if not found:
        return None
    if found.group(1) is not None:
        return float(f"{found.group(1)}.{found.group(2) or 0}")
    return float(f"{found.group(3)}.{found.group(4)}")


def roles_of_nets(board: Board) -> dict[str, str]:
    """Each net's role as the study guesses it: ``ground``, ``power`` or ``signal``."""
    kinds: dict[str, set[str]] = {}
    for part in board.parts:
        for pad in part.pads:
            if pad.net:
                kinds.setdefault(pad.net, set()).add(pad.kind)
    roles: dict[str, str] = {}
    for net, seen in kinds.items():
        if is_ground(net):
            roles[net] = "ground"
        elif (
            "power_in" in seen
            or "power_out" in seen
            or (not net.startswith("Net-(") and _SUPPLY.search(net_tail(net)))
        ):
            roles[net] = "power"
        else:
            roles[net] = "signal"
    return roles


_ESD = re.compile(
    r"TVS|ESD|USBLC|PRTR|SRV0|TPD\d|SP05|PESD|RCLAMP|CDSOT|SMBJ|SMAJ|SMF\d|P6KE|"
    r"SMCJ|D_TVS|LXES|SP32|SP72|NUP\d|IP4\d|EMI\d",
    re.IGNORECASE,
)
_ROLE_BY_LETTER = {
    "C": "capacitor",
    "R": "resistor",
    "L": "inductor",
    "FB": "inductor",
    "D": "diode",
    "Q": "transistor",
    "U": "ic",
    "IC": "ic",
    "J": "connector",
    "P": "connector",
    "CN": "connector",
    "CON": "connector",
    "USB": "connector",
    "X": "crystal",
    "Y": "crystal",
    "TP": "testpoint",
    "H": "hole",
    "MH": "hole",
    "FID": "fiducial",
    "SW": "switch",
    "S": "switch",
    "JP": "jumper",
    "SJ": "jumper",
    "F": "fuse",
    "RN": "resistor_array",
    "T": "transformer",
    "BT": "battery",
}


def role_of_part(part: Part) -> str:
    """A part's role as the study guesses it, from its footprint and reference."""
    name = part.footprint.upper()
    library = name.partition(":")[0]
    letter = part.ref.rstrip("0123456789").upper().rstrip("_")
    text = f"{part.footprint} {part.value}"
    if "TESTPOINT" in name:
        return "testpoint"
    if "FIDUCIAL" in name:
        return "fiducial"
    if "MOUNTINGHOLE" in name:
        return "hole"
    if "SYMBOL" in library or "LOGO" in name or not part.pads:
        return "art"
    if _ESD.search(text) and letter in ("D", "U", "TVS", "ESD", "IC", "F", "Z"):
        return "esd"
    if "LED" in name.partition(":")[2].split("_")[0:2] or library == "LED_SMD":
        return "led"
    if library in ("LED_THT",):
        return "led"
    if library.startswith("CAPACITOR"):
        return "capacitor"
    if library.startswith("RESISTOR"):
        return "resistor"
    if library.startswith(("CONNECTOR", "TERMINALBLOCK")):
        return "connector"
    if library.startswith("CRYSTAL"):
        return "crystal"
    if library.startswith(("BUTTON", "SWITCH")):
        return "switch"
    if library.startswith(("PACKAGE_", "MODULE", "RF_MODULE")) and letter in (
        "U",
        "IC",
    ):
        return "ic"
    return _ROLE_BY_LETTER.get(letter, "other")
