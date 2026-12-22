"""Review rules for slips that leave a circuit legal but not working.

Each circuit here passes KiCad's rule check: every pin is wired and no two
outputs fight. A person or a model that wires from memory still gets them
wrong often: an LED with nothing to set its current, a transistor drawn
the wrong way round, an amplifier's inputs swapped. Every rule reads only
what the symbols and the wiring say (pin types, pin names, net roles,
values), never a reference letter or a known circuit, and one that can be
right in some sound circuit is a suggestion that says when.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from kairo.library.grounding import Grounded, GroundedPin
from kairo.library.kinds import (
    is_diode,
    is_led,
    is_protection,
    is_terminal,
    passive_kind,
)
from kairo.units import QuantityError, parse_quantity
from kairo.verify.remark import Remark

USB_C = (
    "USB Type-C specification, section 4.5.1.2: a sink holds its own Rd, "
    "5.1 kohm, on each of CC1 and CC2"
)
I2C_ADDRESS = (
    "NXP UM10204, I2C-bus specification, section 3.1.10: one address, one target"
)
JUNCTION = "Ohm's law: a forward-biased junction does not limit its own current"
BODY_DIODE = "a MOSFET's body diode conducts whatever its gate does"
COIL = "v = L di/dt: a coil's current cannot stop at once"
DIVIDER = "Vout = Vref (1 + Rtop / Rbottom), from the regulator's reference"
RESET_STATE = "a microcontroller's I/O pins are inputs until its program sets them"
NEGATIVE_FEEDBACK = (
    "an amplifier settles only when its output is fed back to its - input"
)
OUTPUT_FILTER = "an inductor's ripple current flows in the output capacitor"
INDUCTOR_SHORT = "an inductor holds off no steady voltage: V = L di/dt"
SWITCH_NODE = (
    "Texas Instruments SLVA477C, Basic Calculation of a Buck Converter's Power "
    "Stage: the switch node feeds the inductor, which feeds the output capacitor"
)
BOOTSTRAP = (
    "Texas Instruments SLUA887, Bootstrap Circuitry Selection for Half-Bridge "
    "Configurations: the capacitor stands on the switch node"
)
BUS_PULL = (
    "NXP UM10204, I2C-bus specification, section 3.1.1: SDA and SCL are each "
    "pulled up to a supply"
)
RESET_OPEN = "Texas Instruments SCBA004, Implications of Slow or Floating CMOS Inputs"
SMALL_CERAMIC = (
    "Analog Devices MT-101, Decoupling Techniques: small ceramic capacitors "
    "answer the fast part of a load that a large one cannot"
)
SAME_NET = "a part with every pin on one net carries no current"

#: Pin types through which a chip sets a net's level.
_PUSHES = frozenset({"output", "bidirectional", "tri_state"})
#: Pin names that choose an I2C chip's address, matched whole.
_ADDRESS = re.compile(r"^(A\d|AD\d?|ADDR?\d?|ADR\d?|AS|SA\d|SDO)$")
#: Pin names that mark a regulator's feedback input, matched whole.
FEEDBACK_PINS = frozenset({"FB", "VFB", "ADJ", "FEEDBACK"})
#: Pin names of a switching regulator's switch node and of its bootstrap.
_SWITCH = re.compile(r"^(SW|LX|PH|PHASE)\d?$")
_BOOT = re.compile(r"^(BOOT|C?BST|VBST|BOOST|CBOOT|CB|BS)\d?$")
#: A snubber's capacitor on a switch node is nanofarads at most.
_SMOOTHING_FARADS = 1e-6
#: Words that say a bipolar transistor has its base resistor inside.
_PREBIASED = ("DIGITAL", "BIAS", "RESISTOR", "DTC", "DTA", "MUN", "PDTC", "PDTA")
#: Pin names of a reset, once an overbar or an N for active low is off.
_RESET = re.compile(r"^N?(RESET|RST|MCLR|CHIP_PU)(_?N|_?B)?$")
#: Larger than this is a bulk capacitor; 4.7 uF ceramics are in wide use as a
#: chip's only one.
_BULK_FARADS = 5e-6
#: Values that mark a part as left off the board.
_UNFITTED = re.compile(r"\b(DNP|DNF|DNI|NC|NP)\b")
#: A divider may miss its rail by this share before it is called wrong:
#: rounding to the nearest standard values stays well inside it.
_DIVIDER_MISS = 0.1


def find_slips(grounded: Grounded) -> list[Remark]:
    """Read a design for the slips this module knows.

    Args:
        grounded: The design with every pin on its net.

    Returns:
        The remarks, faults and suggestions mixed, in no promised order.
    """
    wiring = _Wiring(grounded)
    return [
        *_shorted(wiring),
        *_led_without_resistor(wiring),
        *_base_without_resistor(wiring),
        *_mosfet_reversed(wiring),
        *_gate_without_pull(wiring),
        *_coil_without_diode(wiring),
        *_amplifier_latches(wiring),
        *_usb_c_configuration(wiring),
        *_same_address(wiring),
        *_divider_misses(wiring),
        *_output_without_capacitor(wiring),
        *_stage_miswired(wiring),
        *_bus_unpulled_here(wiring),
        *_reset_left_open(wiring),
        *_only_bulk(wiring),
    ]


class _Wiring:
    """A design's pins by net and by part, with what each part is."""

    def __init__(self, grounded: Grounded) -> None:
        self.grounded = grounded
        self.design = grounded.design
        self.on_net: dict[str, list[GroundedPin]] = {}
        self.pins_of: dict[str, list[GroundedPin]] = {}
        for pin in grounded.pins:
            self.on_net.setdefault(pin.net, []).append(pin)
            self.pins_of.setdefault(pin.ref, []).append(pin)
        nets = self.design.nets.items()
        self.supplies = {name for name, net in nets if net.role == "power"}
        self.grounds = {name for name, net in nets if net.role == "ground"}
        self.rails = self.supplies | self.grounds

    def kind(self, ref: str) -> str:
        """``R``, ``C`` or ``L`` for a plain passive, else empty."""
        part = self.design.components[ref]
        found = passive_kind(part.lib_id, part.params)
        return found[0] if found else ""

    def diode(self, ref: str) -> bool:
        part = self.design.components[ref]
        return is_diode(part.lib_id, part.params)

    def led(self, ref: str) -> bool:
        part = self.design.components[ref]
        return is_led(part.lib_id, part.params)

    def protection(self, ref: str) -> bool:
        part = self.design.components[ref]
        return is_protection(part.lib_id, part.params)

    def terminal(self, ref: str) -> bool:
        part = self.design.components[ref]
        return is_terminal(part.lib_id, part.params)

    def chip(self, ref: str) -> bool:
        """Whether a part is no passive, diode, connector or transistor."""
        return not (
            self.kind(ref)
            or self.diode(ref)
            or self.terminal(ref)
            or self.transistor(ref)
        )

    def words(self, ref: str) -> str:
        """A part's symbol name, description and keywords, in capitals."""
        symbol = self.grounded.symbols.get(ref)
        said = (symbol.description, symbol.keywords) if symbol is not None else ()
        return " ".join((self.design.components[ref].lib_id, *said)).upper()

    def named(self, ref: str) -> dict[str, str]:
        """A part's nets by pin name, in capitals."""
        return {pin.pin.name.upper(): pin.net for pin in self.pins_of.get(ref, ())}

    def transistor(self, ref: str) -> str:
        """``fet`` or ``bjt`` for a single transistor, by its pins' names."""
        names = set(self.named(ref))
        if {"G", "D", "S"} <= names <= {"G", "D", "S", "B", "KS"}:
            return "fet"
        return "bjt" if names == {"B", "C", "E"} else ""

    def others(self, net: str, *refs: str) -> list[GroundedPin]:
        """The pins on a net that belong to none of the given parts."""
        return [pin for pin in self.on_net.get(net, ()) if pin.ref not in refs]

    def across(self, ref: str, net: str) -> str | None:
        """The other net of a two-pin part, or None."""
        pins = self.pins_of.get(ref, ())
        if len(pins) != 2:
            return None
        far = [pin.net for pin in pins if pin.net != net]
        return far[0] if len(far) == 1 else None

    def through(self, net: str, kinds: str) -> dict[str, str]:
        """The nets one passive of the given kinds away, by the part crossed."""
        return {
            pin.ref: far
            for pin in self.on_net.get(net, ())
            if self.kind(pin.ref) in tuple(kinds)
            and (far := self.across(pin.ref, net)) is not None
        }

    def farads(self, ref: str) -> float | None:
        try:
            value = self.design.components[ref].value or ""
            return parse_quantity(value.split("/")[0].strip(), "F", bare=True).value
        except QuantityError:
            return None

    def ohms(self, ref: str) -> float | None:
        try:
            value = self.design.components[ref].value or ""
            return parse_quantity(value, "ohm", bare=True).value
        except QuantityError:
            return None


def _fault(code: str, where: str, message: str, source: str) -> Remark:
    return Remark("fault", code, where, message, source)


def _suggest(code: str, where: str, message: str, source: str) -> Remark:
    return Remark("suggestion", code, where, message, source)


def _natural(refs: Iterable[str]) -> list[str]:
    """References as people order them: Q2 before Q10."""
    return sorted(
        refs,
        key=lambda r: [int(w) if w.isdigit() else 0 for w in re.split(r"(\d+)", r)],
    )


def _shorted(w: _Wiring) -> list[Remark]:
    """A two-pin part with both pins on one net.

    A 0 ohm link or a part marked not to be fitted is drawn across a track
    on purpose, to give a place to cut or bridge it.
    """
    return [
        _fault(
            "R_PART_SHORTED",
            ref,
            f"both pins of {ref} are on {pins[0].net}, so it does nothing. One "
            "of them belongs on another net",
            SAME_NET,
        )
        for ref, pins in w.pins_of.items()
        if len(pins) == 2
        and pins[0].net == pins[1].net
        and (w.kind(ref) or w.diode(ref))
        and not (w.kind(ref) == "R" and w.ohms(ref) == 0)
        and not _UNFITTED.search((w.design.components[ref].value or "").upper())
    ]


def _pushed_only(w: _Wiring, net: str, ref: str) -> list[GroundedPin]:
    """The chip pins driving a part's net, if nothing but chips is on it."""
    others = w.others(net, ref)
    pushing = [p for p in others if p.pin.electrical_type in _PUSHES and w.chip(p.ref)]
    return pushing if pushing and len(pushing) == len(others) else []


def _led_without_resistor(w: _Wiring) -> list[Remark]:
    """An LED between a chip's pin and a rail, or two pins, with no resistor."""
    found: list[Remark] = []
    for ref, pins in w.pins_of.items():
        if not w.led(ref) or len(pins) != 2 or pins[0].net == pins[1].net:
            continue
        driven = [_pushed_only(w, pin.net, ref) for pin in pins]
        if not any(driven) or not all(
            pin.net in w.rails or d for pin, d in zip(pins, driven, strict=True)
        ):
            continue
        drivers = [pin for d in driven for pin in d]
        if any(
            "LED" in w.words(p.ref) or "CONSTANT CURRENT" in w.words(p.ref)
            for p in drivers
        ):
            continue
        first = drivers[0]
        found.append(
            _suggest(
                "S_LED_NO_RESISTOR",
                ref,
                f"{ref} is driven by {first.ref}.{first.pin.name} with nothing in "
                "series to set its current. Put a resistor in series (calc "
                "led_current checks its value), unless that pin is a current source",
                JUNCTION,
            )
        )
    return found


def _base_without_resistor(w: _Wiring) -> list[Remark]:
    """A bipolar transistor's base driven straight from a chip's pin."""
    found: list[Remark] = []
    for ref in w.pins_of:
        if w.transistor(ref) != "bjt" or any(x in w.words(ref) for x in _PREBIASED):
            continue
        nets = w.named(ref)
        drivers = _pushed_only(w, nets["B"], ref)
        # An emitter follower's load limits its base current.
        if drivers and nets["E"] in w.rails:
            found.append(
                _suggest(
                    "S_BASE_NO_RESISTOR",
                    ref,
                    f"{drivers[0].ref}.{drivers[0].pin.name} drives {ref}'s base "
                    "with nothing in series, so the base-emitter junction clamps "
                    "the pin and draws all it can give. Put a resistor in series, "
                    f"unless {ref} has one inside",
                    JUNCTION,
                )
            )
    return found


def _channel(w: _Wiring, ref: str) -> str:
    """``n`` or ``p``, or empty where the symbol does not say which."""
    words = w.words(ref)
    n = any(x in words for x in ("N-CHANNEL", "N-MOS", "NMOS"))
    p = any(x in words for x in ("P-CHANNEL", "P-MOS", "PMOS"))
    return "" if n == p else "n" if n else "p"


def _gate_drivers(w: _Wiring, ref: str) -> list[GroundedPin]:
    """The chip pins that drive a MOSFET's gate, straight or through a resistor."""
    gate = w.named(ref)["G"]
    nets = [gate, *(n for n in w.through(gate, "R").values() if n not in w.rails)]
    return [
        pin
        for net in nets
        for pin in w.others(net, ref)
        if pin.pin.electrical_type in _PUSHES and w.chip(pin.ref)
    ]


def _mosfet_reversed(w: _Wiring) -> list[Remark]:
    """A MOSFET switched by a chip, with its drain where its source belongs.

    A reversed MOSFET is right as reverse-polarity protection, whose gate
    is tied to a rail, so only one a chip's pin switches is read.
    """
    found: list[Remark] = []
    for ref in w.pins_of:
        if w.transistor(ref) != "fet" or not _gate_drivers(w, ref):
            continue
        nets, channel = w.named(ref), _channel(w, ref)
        source, drain = nets["S"], nets["D"]
        if source in w.rails:
            continue
        far = set(w.through(source, "RL").values())
        if channel == "n" and drain in w.grounds and far & w.supplies:
            ends = "drain on ground and its source on the load"
        elif channel == "p" and drain in w.supplies and far & w.grounds:
            ends = "drain on the supply and its source on the load"
        else:
            continue
        found.append(
            _fault(
                "R_MOSFET_REVERSED",
                ref,
                f"{ref} has its {ends}, so its body diode feeds the load whatever "
                "its gate does and it never turns off. Swap its drain and source",
                BODY_DIODE,
            )
        )
    return found


def _gate_without_pull(w: _Wiring) -> list[Remark]:
    """MOSFET gates that only a microcontroller's pin holds."""
    loose: list[str] = []
    for ref in w.pins_of:
        if w.transistor(ref) != "fet":
            continue
        drivers = _gate_drivers(w, ref)
        if not drivers or any(
            p.pin.electrical_type != "bidirectional" for p in drivers
        ):
            continue
        gate = w.named(ref)["G"]
        near = w.through(gate, "R")
        held = set(near.values()) | {
            far for net in near.values() for far in w.through(net, "R").values()
        }
        if not held & w.rails:
            loose.append(ref)
    if not loose:
        return []
    listed = _natural(loose)
    names = ", ".join(listed[:4]) + (" and others" if len(listed) > 4 else "")
    return [
        _suggest(
            "S_GATE_NO_PULL",
            names,
            f"nothing but a chip's I/O pin holds the gate of {names}, so it "
            "floats until the program sets that pin and the load may switch by "
            "itself at power-up. Kairo would draw a resistor from the gate to its "
            "source",
            RESET_STATE,
        )
    ]


def _coil_without_diode(w: _Wiring) -> list[Remark]:
    """A coil switched by one transistor, with nothing to carry its current on."""
    found: list[Remark] = []
    for ref in w.pins_of:
        kind = w.transistor(ref)
        if not kind:
            continue
        nets = w.named(ref)
        switched, common = (
            (nets["D"], nets["S"]) if kind == "fet" else (nets["C"], nets["E"])
        )
        if switched in w.rails or common not in w.rails:
            continue
        # The coil's far end is on the other kind of rail from the switch's.
        opposite = w.supplies if common in w.grounds else w.grounds
        others = w.others(switched, ref)
        coils = [
            p.ref
            for p in others
            if (w.kind(p.ref) == "L" or w.words(p.ref).startswith(("RELAY:", "MOTOR:")))
            and any(q.net in opposite for q in w.pins_of[p.ref])
        ]
        if not coils or any(
            w.transistor(p.ref)
            or w.diode(p.ref)
            or w.protection(p.ref)
            or w.kind(p.ref) == "C"
            or (w.chip(p.ref) and p.ref not in coils)
            for p in others
        ):
            continue
        found.append(
            _suggest(
                "S_COIL_NO_DIODE",
                coils[0],
                f"{ref} switches the coil {coils[0]} with no diode across it, so "
                f"when {ref} turns off the coil drives {switched} up until "
                "something breaks down. Put a diode across the coil, cathode to "
                f"the supply side, unless {ref} is rated to take that energy",
                COIL,
            )
        )
    return found


def _amplifier_latches(w: _Wiring) -> list[Remark]:
    """An op amp whose output returns to its + input and never to its - input."""
    found: list[Remark] = []
    for ref, pins in w.pins_of.items():
        words = w.words(ref)
        if not ("AMPLIFIER_OPERATIONAL:" in words or "OPERATIONAL AMPLIFIER" in words):
            continue
        for unit in {p.pin.unit for p in pins}:
            mine = [p for p in pins if p.pin.unit == unit]
            plus = [p.net for p in mine if p.pin.name == "+"]
            minus = [p.net for p in mine if p.pin.name == "-"]
            out = [p.net for p in mine if p.pin.electrical_type == "output"]
            if not len(plus) == len(minus) == len(out) == 1:
                continue
            near = {out[0], *w.through(out[0], "RCL").values()} - w.rails
            if plus[0] in near and minus[0] not in _reached(w, out[0], ref):
                found.append(
                    _suggest(
                        "S_AMPLIFIER_LATCHES",
                        ref,
                        f"{ref}'s output returns to its + input ({plus[0]}) and "
                        "by no path to its - input, so it swings to one rail and "
                        "stays there. That is right only for a comparator with "
                        "hysteresis; to amplify, swap the two inputs",
                        NEGATIVE_FEEDBACK,
                    )
                )
    return found


def _reached(w: _Wiring, start: str, skip: str) -> set[str]:
    """Every net joined to one through parts, not crossing a rail or connector."""
    seen, queue = {start}, [start]
    while queue:
        for pin in w.others(queue.pop(), skip):
            if w.terminal(pin.ref):
                continue
            for other in w.pins_of[pin.ref]:
                if other.net not in seen and other.net not in w.rails:
                    seen.add(other.net)
                    queue.append(other.net)
    return seen


def _usb_c_configuration(w: _Wiring) -> list[Remark]:
    """A USB-C receptacle whose CC pins cannot tell a source it is there."""
    found: list[Remark] = []
    symbols = w.grounded.symbols
    for ref in w.pins_of:
        if not w.terminal(ref):
            continue
        nets = w.named(ref)
        symbol = symbols.get(ref)
        known = {p.name.upper() for p in (symbol.pins if symbol is not None else ())}
        known |= {p.pin.name.upper() for p in w.grounded.open_pins if p.ref == ref}
        if not {"CC1", "CC2"} <= known | set(nets):
            continue
        # A port that takes no power from the cable needs no termination.
        if "VBUS" not in nets or not w.others(nets["VBUS"], ref):
            continue
        open_pins = [
            name
            for name in ("CC1", "CC2")
            if name not in nets or not w.others(nets[name], ref)
        ]
        if open_pins:
            found.append(
                _fault(
                    "R_USB_C_CC_OPEN",
                    ref,
                    f"{ref}'s {' and '.join(open_pins)} reach nothing. A USB-C "
                    "source gives no power until it sees a termination, so the "
                    "port is dead with a C-to-C cable, one way up or both. A sink "
                    "needs its own 5.1 kohm to ground on each of CC1 and CC2",
                    USB_C,
                )
            )
        elif nets["CC1"] == nets["CC2"]:
            found.append(
                _fault(
                    "R_USB_C_CC_JOINED",
                    ref,
                    f"{ref}'s CC1 and CC2 are joined on {nets['CC1']}. A cable "
                    "with a marker chip then reads as an accessory and gives no "
                    "power. Give each its own 5.1 kohm to ground",
                    USB_C,
                )
            )
    return found


def _same_address(w: _Wiring) -> list[Remark]:
    """Chips of one kind on one I2C bus with their address pins set alike."""
    alike: dict[tuple[object, ...], list[str]] = {}
    for ref, pins in w.pins_of.items():
        if not w.chip(ref):
            continue
        nets = w.named(ref)
        if "SDA" not in nets or "SCL" not in nets:
            continue
        # Any other input counts too: a chip held in reset by a line of its
        # own can be given a new address before the next one wakes.
        set_by = frozenset(
            (p.pin.number, p.net)
            for p in pins
            if p.net not in (nets["SDA"], nets["SCL"])
            and (_ADDRESS.match(p.pin.name.upper()) or p.pin.electrical_type == "input")
        )
        part = w.design.components[ref]
        key = (part.lib_id, part.value, nets["SDA"], nets["SCL"], set_by)
        alike.setdefault(key, []).append(ref)
    return [
        _fault(
            "R_I2C_SAME_ADDRESS",
            ", ".join(_natural(refs)[:4]),
            f"{', '.join(_natural(refs)[:4])} are the same part on one I2C bus with "
            "their address pins set alike, so they answer at one address and "
            "neither can be read. Set an address pin differently, or use a "
            "second bus or a multiplexer",
            I2C_ADDRESS,
        )
        for refs in alike.values()
        if len(refs) > 1
    ]


def _divider_misses(w: _Wiring) -> list[Remark]:
    """A feedback divider that sets another voltage than its rail is given."""
    found: list[Remark] = []
    unknown: list[tuple[str, str]] = []
    asked = {
        getattr(r, "net", None)
        for r in w.design.requirements
        if r.type == "rail_voltage"
    }
    for pin in w.grounded.pins:
        if pin.pin.name.upper() not in FEEDBACK_PINS or pin.net in w.rails:
            continue
        ends: dict[str, list[str]] = {"top": [], "bottom": []}
        rail = ""
        for part, far in w.through(pin.net, "R").items():
            if far in w.supplies:
                rail = far
                ends["top"].append(part)
            elif far in w.grounds:
                ends["bottom"].append(part)
        if len(ends["top"]) != 1 or len(ends["bottom"]) != 1 or rail in asked:
            continue
        top, bottom = w.ohms(ends["top"][0]), w.ohms(ends["bottom"][0])
        wanted = w.design.nets[rail].voltage
        reference = w.design.components[pin.ref].quantity("v_ref")
        where = f"{pin.ref}.{pin.pin.name}"
        if not top or not bottom or wanted is None or not wanted.value:
            continue
        ratio = 1 + top / bottom
        if reference is None:
            unknown.append((where, f"{rail} to {ratio:.4g} times {pin.ref}'s"))
            continue
        made = reference.value * ratio
        if abs(made - wanted.value) > _DIVIDER_MISS * abs(wanted.value):
            found.append(
                _fault(
                    "R_DIVIDER_WRONG_VOLTAGE",
                    where,
                    f"{ends['top'][0]} over {ends['bottom'][0]} sets {rail} to "
                    f"{reference.value:g} V x {ratio:.4g} = {made:.4g} V, not the "
                    f"{wanted.value:g} V the design gives it. If the two are "
                    "swapped, swap them back; else work the divider out again",
                    DIVIDER,
                )
            )
    if unknown:
        found.append(
            _suggest(
                "S_DIVIDER_UNCHECKED",
                ", ".join(where for where, _ in unknown[:4]),
                f"feedback dividers set {'; '.join(says for _, says in unknown[:4])}"
                " reference, which is not stated, so nothing shows the rail is "
                "right. Give each regulator's v_ref from its datasheet",
                DIVIDER,
            )
        )
    return found


def _output_without_capacitor(w: _Wiring) -> list[Remark]:
    """A switching regulator's output with no capacitor on it."""
    found: list[Remark] = []
    for net in sorted(w.supplies):
        chokes = [
            ref
            for ref, far in w.through(net, "L").items()
            if far not in w.rails
            and any(
                w.chip(p.ref) and p.pin.name.upper() in ("SW", "LX", "PH", "PHASE")
                for p in w.on_net[far]
            )
        ]
        # A two-pin part Kairo cannot name may be the capacitor.
        filled = any(
            w.kind(p.ref) == "C" or (len(w.pins_of[p.ref]) == 2 and w.chip(p.ref))
            for p in w.on_net[net]
        )
        # With a diode on the switch node too, this rail is a boost's input.
        if (
            chokes
            and not filled
            and not any(
                w.diode(p.ref)
                for ref in chokes
                for p in w.on_net[w.across(ref, net) or net]
            )
        ):
            found.append(
                _fault(
                    "R_OUTPUT_NO_CAPACITOR",
                    net,
                    f"{net} is made by a switching regulator through {chokes[0]} "
                    "and has no capacitor on it, so the inductor's ripple has "
                    "nowhere to go. calc has the buck and boost output ripple",
                    OUTPUT_FILTER,
                )
            )
    return found


def _stage_miswired(w: _Wiring) -> list[Remark]:
    """A switching stage's inductor or capacitors on the wrong nets.

    A model that had the right parts wired the inductor from the switch node
    to ground, the output capacitor to the switch node and the bootstrap
    capacitor to ground, and every check of its nets passed.
    """
    found: list[Remark] = []
    for ref in _natural(w.pins_of):
        nets = {pin.net for pin in w.pins_of[ref]}
        if w.kind(ref) == "L" and len(nets) == 2 and nets & w.grounds:
            for rail in sorted(nets & w.supplies):
                found.append(
                    _fault(
                        "R_INDUCTOR_TO_GROUND",
                        ref,
                        f"{ref} joins {rail} to ground, which is a short circuit "
                        "for a steady supply. A step-down stage's inductor goes "
                        "from the switch pin to the output",
                        INDUCTOR_SHORT,
                    )
                )
        if not w.chip(ref):
            continue
        by_name = w.named(ref)
        switches = {net for name, net in by_name.items() if _SWITCH.match(name)}
        for net in sorted(switches):
            smoothing = [
                cap
                for cap, far in w.through(net, "C").items()
                if far in w.grounds and (w.farads(cap) or 0) >= _SMOOTHING_FARADS
            ]
            if smoothing and w.through(net, "L"):
                found.append(
                    _fault(
                        "R_SWITCH_NODE_CAPACITOR",
                        smoothing[0],
                        f"{smoothing[0]} holds {ref}'s switch pin ({net}) to "
                        "ground, and that pin must swing between the input and "
                        "ground. The capacitor goes after the inductor, on the "
                        "output",
                        SWITCH_NODE,
                    )
                )
        for name, net in by_name.items():
            if not _BOOT.match(name) or not switches or net in w.rails:
                continue
            ends = w.through(net, "C")
            grounded = [cap for cap, far in ends.items() if far in w.grounds]
            if grounded and not switches & set(ends.values()):
                found.append(
                    _fault(
                        "R_BOOTSTRAP_GROUNDED",
                        grounded[0],
                        f"{grounded[0]} joins {ref}.{name} to ground. It feeds the "
                        "gate of a switch that rides on the switch pin, so it goes "
                        f"between {name} and {', '.join(sorted(switches))}",
                        BOOTSTRAP,
                    )
                )
    return found


def _bus_unpulled_here(w: _Wiring) -> list[Remark]:
    """I2C lines that leave by a connector with no pull-up on this board.

    One with none drawn that stays on the board is `review_design`'s own.
    """
    bare: dict[str, str] = {}
    pulled: set[str] = set()
    for net, pins in w.on_net.items():
        if net in w.rails:
            continue
        lines = {p.pin.name.upper() for p in pins if w.chip(p.ref)} & {"SDA", "SCL"}
        if len(lines) != 1:
            continue
        # Any two-pin part but a capacitor may be the pull-up.
        if any(
            len(w.pins_of[p.ref]) == 2
            and w.kind(p.ref) != "C"
            and not w.terminal(p.ref)
            for p in pins
        ):
            pulled |= lines
        elif any(w.terminal(p.ref) for p in pins):
            bare[net] = lines.pop()
    if not bare:
        return []
    nets = ", ".join(sorted(bare))
    half = pulled - set(bare.values())
    return [
        _suggest(
            "S_I2C_PULLUP_NOT_HERE",
            nets,
            f"{nets} has no pull-up on this board"
            + (f", though {' and '.join(sorted(half))} has one" if half else "")
            + " and leaves by a connector. The bus works only if the other board "
            "has one: say that it does, or add it here (calc i2c_pullup_max)",
            BUS_PULL,
        )
    ]


def _reset_left_open(w: _Wiring) -> list[Remark]:
    """Chips whose reset input is marked as left open."""
    open_pins = set(w.design.no_connect)
    found: list[str] = []
    for ref in w.pins_of:
        symbol = w.grounded.symbols.get(ref)
        if symbol is None or not w.chip(ref):
            continue
        for pin in symbol.pins:
            # A pin with several uses is named for each: ~{RESET}/PB5.
            uses = re.sub(r"[~{}#]", "", pin.name.upper()).split("/")
            if (
                pin.electrical_type in ("input", "bidirectional")
                and any(_RESET.match(use) for use in uses)
                and {f"{ref}.{pin.number}", f"{ref}.{pin.name}"} & open_pins
            ):
                found.append(f"{ref}.{pin.name}")
    if not found:
        return []
    names = ", ".join(_natural(set(found))[:4])
    return [
        _suggest(
            "S_RESET_LEFT_OPEN",
            names,
            f"{names} is left open. Unless its datasheet says the chip pulls it to "
            "its idle level inside, noise resets the chip; Kairo would draw a "
            "pull resistor, and a capacitor where the datasheet shows one",
            RESET_OPEN,
        )
    ]


def _only_bulk(w: _Wiring) -> list[Remark]:
    """Rails whose every capacitor is too large to answer a fast load."""
    out: list[Remark] = []
    for net in sorted(w.supplies):
        pins = w.on_net.get(net, [])
        # A regulator is fed from a bulk capacitor alone by many datasheets,
        # so only a chip that switches signals of its own counts.
        fed = {
            p.ref
            for p in pins
            if p.pin.electrical_type == "power_in"
            and w.chip(p.ref)
            and not any(q.pin.electrical_type == "power_out" for q in w.pins_of[p.ref])
            and any(q.pin.electrical_type in _PUSHES for q in w.pins_of[p.ref])
            and any(
                q.net in w.grounds and q.pin.electrical_type == "power_in"
                for q in w.pins_of[p.ref]
            )
        }
        sizes = [
            w.farads(p.ref)
            for p in pins
            if w.kind(p.ref) == "C" and w.across(p.ref, net) in w.grounds
        ]
        if (
            fed
            and sizes
            and None not in sizes
            and min(s for s in sizes if s is not None) > _BULK_FARADS
        ):
            names = _natural(fed)
            out.append(
                _suggest(
                    "S_NO_SMALL_CERAMIC",
                    net,
                    f"every capacitor on {net}, which feeds {', '.join(names[:4])}, is "
                    "larger than 4.7 uF. Kairo would add 100 nF at each supply pin "
                    "unless the chip's datasheet shows only the large one",
                    SMALL_CERAMIC,
                )
            )
    return out
