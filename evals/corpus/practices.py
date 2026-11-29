"""Count measurable design practices on one board.

Everything here counts or measures; nothing judges. A count is what people
drew, on boards that may never have been built, and may show only that a
habit is common. Rules cite sources, never these numbers.

A distance is from pad centre to pad centre, in mm, with nothing said of
the copper between them. Parts on opposite sides are measured the same way
and flagged where it matters: a capacitor under a pin is as near as can be.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

from boards import (  # type: ignore[import-not-found]
    Board,
    Pad,
    Part,
    net_tail,
    role_of_part,
    roles_of_nets,
)

from kairo.units import QuantityError, parse_quantity
from kairo.verify.review import _control  # pyright: ignore[reportPrivateUsage]

_EXTERNAL = {
    "usb_data": re.compile(r"(^|[^A-Z])(D[+-]|DP|DM|DN)\d?$"),
    "can": re.compile(r"CAN_?[HL]$"),
    "rs485": re.compile(r"(RS485|485)_?[AB+-]$"),
    "ethernet": re.compile(r"(TX|RX|TD|RD)[+-]$|(TX|RX)[PN]$"),
}
_I2C = re.compile(r"(^|[^A-Z])(I2C\d?_?|TWI\d?_?)?(SDA|SCL)\d?(_\w+)?$")
_BOOT = re.compile(r"^(BOOT\d?|BOOTSEL|BOOT_?\d|STRAP\d?|MODE\d?)$")


def _farads(value: str) -> float | None:
    try:
        return parse_quantity(value.split()[0] if value else "", "F", bare=True).value
    except (QuantityError, IndexError):
        return None


def _ohms(value: str) -> float | None:
    try:
        return parse_quantity(value.split()[0] if value else "", "ohm", bare=True).value
    except (QuantityError, IndexError):
        return None


def _gap(a: Pad, b: Pad) -> float:
    return math.dist((a.x, a.y), (b.x, b.y))


class Reading:
    """A board with its roles and its nets' pads worked out."""

    def __init__(self, board: Board) -> None:
        """Work out the roles and pads of one board."""
        self.board = board
        self.net_role = roles_of_nets(board)
        self.part_role = {id(p): role_of_part(p) for p in board.parts}
        self.on_net: dict[str, list[tuple[Part, Pad]]] = defaultdict(list)
        for part in board.parts:
            for pad in part.pads:
                if pad.net and not pad.net.startswith("unconnected-"):
                    self.on_net[pad.net].append((part, pad))

    def role(self, part: Part) -> str:
        """The part's role."""
        return self.part_role[id(part)]

    def two_nets(self, part: Part) -> list[str]:
        """The distinct nets of a two-terminal part, or nothing."""
        nets = sorted({p.net for p in part.pads if p.net})
        return nets if len(nets) == 2 else []

    def caps_to_ground(self, net: str) -> list[tuple[Part, Pad]]:
        """Capacitors from this net to a ground, each with its pad on the net."""
        found: list[tuple[Part, Pad]] = []
        for part, pad in self.on_net.get(net, []):
            if self.role(part) != "capacitor":
                continue
            nets = self.two_nets(part)
            if nets and any(self.net_role.get(n) == "ground" for n in nets):
                found.append((part, pad))
        return found

    def resistors_on(self, net: str) -> list[tuple[Part, Pad, str]]:
        """Resistors on this net, each with its pad and the net at its far end."""
        found: list[tuple[Part, Pad, str]] = []
        for part, pad in self.on_net.get(net, []):
            if self.role(part) != "resistor":
                continue
            nets = self.two_nets(part)
            if nets:
                found.append((part, pad, next(n for n in nets if n != net)))
        return found


def decoupling(r: Reading) -> dict[str, Any]:
    """Capacitors per supply pin, and each pin's distance to its nearest one."""
    pins = 0
    with_cap = 0
    nearest: list[float] = []
    nearest_same_side: list[float] = []
    per_rail: list[float] = []
    rails: dict[str, int] = defaultdict(int)
    sizes: list[float] = []
    for part in r.board.parts:
        if r.role(part) != "ic" or len(part.pads) < 5:
            continue
        for pad in part.pads:
            if pad.kind != "power_in" or r.net_role.get(pad.net) != "power":
                continue
            pins += 1
            rails[pad.net] += 1
            caps = r.caps_to_ground(pad.net)
            if not caps:
                continue
            with_cap += 1
            nearest.append(min(_gap(pad, c) for _, c in caps))
            same = [_gap(pad, c) for q, c in caps if q.back == part.back]
            if same:
                nearest_same_side.append(min(same))
    for net, count in rails.items():
        caps = r.caps_to_ground(net)
        per_rail.append(len(caps) / count)
        sizes += [f for f in (_farads(p.value) for p, _ in caps) if f]
    return {
        "supply_pins": pins,
        "supply_pins_with_cap": with_cap,
        "nearest_mm": nearest,
        "nearest_same_side_mm": nearest_same_side,
        "caps_per_pin_by_rail": per_rail,
        "cap_farads": sizes,
    }


def i2c(r: Reading) -> dict[str, Any]:
    """I2C lines, and how many have a resistor to a supply drawn."""
    lines = pulled = external = 0
    values: list[float] = []
    parallel = 0
    for net, pads in r.on_net.items():
        chips = [
            p
            for q, p in pads
            if r.role(q) == "ic" and p.pin.upper().split("/")[0] in ("SDA", "SCL")
        ]
        named = bool(_I2C.search(net_tail(net)))
        if not chips and not named:
            continue
        if r.net_role.get(net) != "signal":
            continue
        lines += 1
        ups = [q for q, _, far in r.resistors_on(net) if r.net_role.get(far) == "power"]
        if ups:
            pulled += 1
            parallel += len(ups) > 1
            values += [v for v in (_ohms(q.value) for q in ups) if v]
        elif any(r.role(q) == "connector" for q, _ in pads):
            external += 1
    return {
        "i2c_lines": lines,
        "i2c_pulled": pulled,
        "i2c_unpulled_reaching_connector": external,
        "i2c_two_or_more_pullups": parallel,
        "i2c_pullup_ohms": values,
    }


def _state(r: Reading, part: Part, pad: Pad) -> str:
    """What sets a chip's control pin: tied, pull, driven, offboard, cap or open."""
    role = r.net_role.get(pad.net)
    if role in ("ground", "power"):
        return "tied"
    pads = r.on_net.get(pad.net, [])
    others = [(q, p) for q, p in pads if q is not part or p is not pad]
    if not others:
        return "open"
    if any(
        far and r.net_role.get(far) in ("power", "ground")
        for _, _, far in r.resistors_on(pad.net)
    ):
        return "pull"
    if any(
        r.role(q) in ("ic", "transistor")
        and p.kind
        in (
            "output",
            "open_collector",
            "bidirectional",
            "tri_state",
            "unspecified",
            "open_emitter",
            "power_out",
        )
        for q, p in others
    ):
        return "driven"
    if any(
        r.role(q) in ("connector", "switch", "jumper", "testpoint") for q, _ in others
    ):
        return "offboard"
    if any(r.role(q) == "capacitor" for q, _ in others):
        return "cap_only"
    if any(r.role(q) == "resistor" for q, _ in others):
        return "series_r"
    return "other"


def control(r: Reading) -> dict[str, Any]:
    """Reset, enable and boot pins of chips, by what sets each."""
    states: dict[str, int] = defaultdict(int)
    reset_caps = reset_pins = 0
    boot: dict[str, int] = defaultdict(int)
    for part in r.board.parts:
        if r.role(part) != "ic":
            continue
        for pad in part.pads:
            name = pad.pin
            if (
                name
                and _control(name)
                and pad.kind in ("input", "bidirectional", "passive", "unspecified", "")
            ):
                state = _state(r, part, pad)
                family = (
                    "reset"
                    if "RST" in name.upper()
                    or "RESET" in name.upper()
                    or "MCLR" in name.upper()
                    else "enable"
                )
                states[f"{family}_{state}"] += 1
                if family == "reset":
                    reset_pins += 1
                    reset_caps += bool(r.caps_to_ground(pad.net))
            if name and _BOOT.match(name.upper().replace("~{", "").replace("}", "")):
                boot[_state(r, part, pad)] += 1
    return {
        "control_states": dict(states),
        "reset_pins": reset_pins,
        "reset_pins_with_cap": reset_caps,
        "boot_states": dict(boot),
    }


def connectors(r: Reading) -> dict[str, Any]:
    """Signal lines at connectors, and how many have a protection part."""
    lines = protected = 0
    by_family: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    gaps: list[float] = []
    for net, pads in r.on_net.items():
        if r.net_role.get(net) != "signal":
            continue
        ports = [(q, p) for q, p in pads if r.role(q) == "connector"]
        if not ports:
            continue
        tail = net_tail(net)
        pins = {p.pin.upper() for _, p in ports}
        families = [
            name
            for name, pattern in _EXTERNAL.items()
            if pattern.search(tail) or any(pattern.search(x) for x in pins)
        ]
        guards = [(q, p) for q, p in pads if r.role(q) == "esd"]
        lines += 1
        protected += bool(guards)
        if guards:
            gaps.append(min(_gap(a, b) for _, a in guards for _, b in ports))
        for family in families:
            by_family[family][0] += 1
            by_family[family][1] += bool(guards)
    return {
        "connector_lines": lines,
        "connector_lines_protected": protected,
        "interface_lines": dict(by_family),
        "esd_to_connector_mm": gaps,
    }


def test_points(r: Reading) -> dict[str, Any]:
    """Test points, and which rails carry one."""
    points = [p for p in r.board.parts if r.role(p) == "testpoint"]
    rails = [n for n, role in r.net_role.items() if role in ("power", "ground")]
    probed = {pad.net for p in points for pad in p.pads}
    return {
        "test_points": len(points),
        "rails": len(rails),
        "rails_with_test_point": sum(n in probed for n in rails),
        "parts": len(r.board.parts),
    }


def crystals(r: Reading) -> dict[str, Any]:
    """Two-terminal crystals, and how many have a capacitor to ground on each side."""
    seen = both = 0
    for part in r.board.parts:
        if r.role(part) != "crystal":
            continue
        ends = sorted(
            {p.net for p in part.pads if p.net and r.net_role.get(p.net) == "signal"}
        )
        # A four-pad oscillator has one signal line; only a two-ended crystal
        # has load capacitors to count.
        if len(ends) != 2:
            continue
        seen += 1
        both += all(r.caps_to_ground(n) for n in ends)
    return {"crystals": seen, "crystals_with_load_caps": both}


def usb_c(r: Reading) -> dict[str, Any]:
    """USB-C receptacles: their CC pins, VBUS capacitance and data protection."""
    out: dict[str, Any] = {
        "usb_c": 0,
        "cc_each_own_rd": 0,
        "cc_shared_rd": 0,
        "cc_to_chip": 0,
        "cc_open": 0,
        "rd_ohms": [],
    }
    for part in r.board.parts:
        cc = sorted({p.net for p in part.pads if p.pin.upper() in ("CC1", "CC2")})
        names = {p.pin.upper() for p in part.pads}
        if not {"CC1", "CC2"} <= names or r.role(part) != "connector":
            continue
        out["usb_c"] += 1
        if len(cc) == 1 and cc[0]:
            out["cc_shared_rd"] += 1
            continue
        downs = 0
        chip = False
        for net in cc:
            rd = [
                q
                for q, _, far in r.resistors_on(net)
                if r.net_role.get(far) == "ground"
            ]
            downs += bool(rd)
            out["rd_ohms"] += [v for v in (_ohms(q.value) for q in rd) if v]
            chip = chip or any(r.role(q) == "ic" for q, _ in r.on_net.get(net, []))
        if downs == 2:
            out["cc_each_own_rd"] += 1
        elif chip:
            out["cc_to_chip"] += 1
        else:
            out["cc_open"] += 1
    return out


def vbus(r: Reading) -> dict[str, Any]:
    """USB receptacles' VBUS nets and the capacitance straight on each."""
    totals: list[float] = []
    for part in r.board.parts:
        if r.role(part) != "connector" or "USB" not in part.footprint.upper():
            continue
        for net in sorted({p.net for p in part.pads if p.pin.upper() == "VBUS"}):
            caps = r.caps_to_ground(net)
            sizes = [_farads(q.value) for q, _ in caps]
            if caps and None not in sizes:
                totals.append(sum(s for s in sizes if s))
    return {"vbus_farads": totals}


def can_bus(r: Reading) -> dict[str, Any]:
    """CAN transceivers, and how many have 120 ohm or so across the bus."""
    buses = terminated = 0
    for part in r.board.parts:
        high = next((p.net for p in part.pads if p.pin.upper() == "CANH"), "")
        low = next((p.net for p in part.pads if p.pin.upper() == "CANL"), "")
        if not high or not low:
            continue
        buses += 1
        across = [q for q, _, far in r.resistors_on(high) if far == low]
        terminated += bool(across)
    return {"can_buses": buses, "can_terminated": terminated}


def leds(r: Reading) -> dict[str, Any]:
    """LEDs, and how many have a resistor in series or a driver chip."""
    count = limited = 0
    for part in r.board.parts:
        if r.role(part) != "led" or len(part.pads) != 2:
            continue
        count += 1
        limited += any(r.resistors_on(p.net) for p in part.pads if p.net)
    return {"leds": count, "leds_with_resistor": limited}


def mechanics(r: Reading) -> dict[str, Any]:
    """Board-level facts: size, layers, holes, marks, sides and copper."""
    b = r.board
    roles = [r.role(p) for p in b.parts]
    edge: list[float] = []
    if b.outline is not None:
        left, top, right, bottom = b.outline
        for part in b.parts:
            if r.role(part) == "connector":
                edge.append(
                    min(part.x - left, right - part.x, part.y - top, bottom - part.y)
                )
    return {
        "width_mm": b.outline[2] - b.outline[0] if b.outline else None,
        "height_mm": b.outline[3] - b.outline[1] if b.outline else None,
        "copper_layers": len(b.layers),
        "holes": roles.count("hole"),
        "fiducials": roles.count("fiducial"),
        "back_parts": sum(p.back for p in b.parts),
        "pads": sum(len(p.pads) for p in b.parts),
        "pours": len(b.zones),
        "track_mm": b.track_mm,
        "vias": b.vias,
        "connector_to_edge_mm": edge,
        "role_counts": {x: roles.count(x) for x in sorted(set(roles))},
    }


def part_to_pin(r: Reading) -> dict[str, list[float]]:
    """How far each local part sits from the chip pin it serves, by the part's role.

    The role here is what the part does, read from the nets: ``decoupler``
    (a capacitor from a chip's supply pin's net to ground), ``pull`` (a
    resistor from a chip's signal pin to a rail), ``series`` (a resistor
    from a chip's signal pin to anything else), ``crystal`` and
    ``crystal_cap`` (a crystal and the capacitors at its ends), ``filter``
    (a capacitor from a chip's signal pin to ground) and ``led_resistor``.
    A part's distance is to the nearest pin of the nearest chip on the net.
    """
    out: dict[str, list[float]] = defaultdict(list)
    for net, pads in r.on_net.items():
        role = r.net_role.get(net)
        chips = [p for q, p in pads if r.role(q) == "ic" and len(q.pads) >= 5]
        if not chips or role == "ground":
            continue
        for q, pad in pads:
            kind = r.role(q)
            if kind == "crystal":
                out["crystal"].append(min(_gap(pad, c) for c in chips))
            elif kind == "esd":
                out["esd_to_chip"].append(min(_gap(pad, c) for c in chips))
            nets = r.two_nets(q)
            if not nets:
                continue
            far = next(n for n in nets if n != net)
            gap = min(_gap(pad, c) for c in chips)
            if kind == "capacitor":
                if r.net_role.get(far) == "ground":
                    out["decoupler" if role == "power" else "filter"].append(gap)
                else:
                    out["coupling"].append(gap)
            elif kind == "resistor":
                if role == "signal" and r.net_role.get(far) in ("power", "ground"):
                    out["pull"].append(gap)
                elif role == "signal":
                    out["series"].append(gap)
                elif role == "power":
                    out["rail_resistor"].append(gap)
            elif kind == "inductor":
                out["inductor"].append(gap)
    return dict(out)


def measure(board: Board) -> dict[str, Any]:
    """Every count for one board.

    Args:
        board: The board as read.

    Returns:
        A flat record of counts and lists of measures. It carries no
        reference, net name or position from the board.
    """
    r = Reading(board)
    out: dict[str, Any] = {}
    for count in (
        decoupling,
        i2c,
        control,
        connectors,
        test_points,
        crystals,
        usb_c,
        vbus,
        can_bus,
        leds,
        mechanics,
    ):
        out.update(count(r))
    out["part_to_pin"] = part_to_pin(r)
    return out
