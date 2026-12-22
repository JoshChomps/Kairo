"""Layer L2, electrical structure: is the circuit wired in a way that can work?

These checks need no file and no KiCad: they read the grounded design,
where every pin's electrical type is the library's. Each finding names the
part, pin and net at fault and says what would put it right.

A pin the design leaves unconnected is a fault unless the design lists it
under ``no_connect`` or the library types it as a no-connect pin: an open
pin is either a mistake or a decision, and the design has to say which.
"""

from __future__ import annotations

from dataclasses import dataclass

from kairo.ir import split_pin
from kairo.library.grounding import Grounded
from kairo.library.kinds import DIODES, PASSIVES, is_led, passive_kind
from kairo.library.reader import Pin
from kairo.library.resolve import PinError, pin_label, resolve_pin
from kairo.units import QuantityError, parse_quantity
from kairo.verify.connectivity import RAILS, rail_alone
from kairo.verify.findings import Finding, Where

#: Pin types that drive a net hard; two of them on one net fight.
DRIVERS = frozenset({"output", "power_out"})
#: Polarized capacitor symbols whose KiCad pin 1 is positive and pin 2 is negative.
_POLARIZED_CAPACITORS = frozenset(
    {
        "Device:C_Polarized",
        "Device:C_Polarized_Small",
        "Device:C_Polarized_US",
        "Device:C_Polarized_Small_US",
    }
)

_LED_SYMBOLS = frozenset({"Device:LED", "Device:LED_Small"})


@dataclass(frozen=True, slots=True)
class StructureRules:
    """Which optional structure rules are on.

    Attributes:
        decoupling: Whether every supply pin of an integrated circuit
            needs a capacitor from its net to ground.
        ic_prefixes: Reference prefixes that mark an integrated circuit.
        capacitor_prefixes: Reference prefixes that mark a capacitor.
    """

    decoupling: bool = True
    ic_prefixes: tuple[str, ...] = ("U", "IC")
    capacitor_prefixes: tuple[str, ...] = ("C",)


def check_structure(
    grounded: Grounded, rules: StructureRules | None = None
) -> list[Finding]:
    """Check a grounded design's electrical structure.

    Args:
        grounded: The design with its pins resolved.
        rules: Which optional rules are on; the defaults if not given.

    Returns:
        The findings, errors and warnings, in the order of the design's
        parts and then its nets.
    """
    rules = rules or StructureRules()
    design = grounded.design
    findings: list[Finding] = list(grounded.read_as)
    on_net = {(pin.ref, pin.pin.number): pin.net for pin in grounded.pins}
    open_by_design = _no_connects(grounded, findings)

    for ref, part in design.components.items():
        for pin in grounded.symbols[ref].pins:
            if pin.unit not in (0, part.unit) or pin.body_style not in (0, 1):
                continue
            key = (ref, pin.number)
            name = pin_label(pin)
            if key in on_net:
                if key in open_by_design:
                    findings.append(
                        Finding(
                            "L2",
                            "E_NO_CONNECT_CONNECTED",
                            "error",
                            f"{ref} pin {name} is listed under no_connect and "
                            f"is also on net {on_net[key]}",
                            Where(ref, name, on_net[key]),
                            "remove it from no_connect or from the net",
                        )
                    )
                continue
            if pin.electrical_type == "no_connect":
                continue
            if key in open_by_design:
                # Listing a pin as open is the designer's word, but not for
                # a pin the part cannot work without.
                listed = _listed_open(ref, pin, name)
                if listed is not None:
                    findings.append(listed)
                continue
            findings.append(_open_pin(ref, pin, name))

    for net, role in ((name, design.nets[name].role) for name in design.nets):
        pins = grounded.net_pins(net)
        if len(pins) == 1:
            only = pins[0]
            findings.append(
                Finding(
                    "L2",
                    "E_NET_SINGLE_PIN",
                    "error",
                    f"net {net} has only one pin, {only.ref} pin "
                    f"{pin_label(only.pin)}, so it connects nothing",
                    Where(only.ref, pin_label(only.pin), net),
                    rail_alone(net, f"{only.ref}.{pin_label(only.pin)}")
                    if role in RAILS
                    else "connect a second pin to the net, or remove the net "
                    "and list the pin under no_connect",
                )
            )
        if not pins:
            findings.append(
                Finding(
                    "L2",
                    "W_NET_EMPTY",
                    "warning",
                    f"net {net} has no pins",
                    Where(net=net),
                    "remove the net or connect pins to it",
                )
            )
        drivers = [p for p in pins if p.pin.electrical_type in DRIVERS]
        if role == "ground":
            for p in drivers:
                if p.pin.electrical_type != "power_out" or design.components[
                    p.ref
                ].lib_id.startswith("power:"):
                    continue
                name = pin_label(p.pin)
                findings.append(
                    Finding(
                        "L2",
                        "E_OUTPUT_SHORTED_TO_GROUND",
                        "error",
                        f"{p.ref} pin {name} ({p.pin.electrical_type}) is "
                        f"shorted directly to ground net {net}",
                        Where(p.ref, name, net),
                        f"connect {p.ref}.{name} to its signal or output rail, "
                        f"not {net}",
                    )
                )
        if len(drivers) > 1:
            names = ", ".join(f"{p.ref} pin {pin_label(p.pin)}" for p in drivers)
            first = drivers[0]
            findings.append(
                Finding(
                    "L2",
                    "E_OUTPUTS_SHORTED",
                    "error",
                    f"net {net} joins {len(drivers)} outputs: {names}",
                    Where(first.ref, pin_label(first.pin), net),
                    "an output may share a net only with inputs and passive pins",
                )
            )
        if role == "signal":
            for p in pins:
                if p.pin.electrical_type == "power_in":
                    findings.append(
                        Finding(
                            "L2",
                            "E_POWER_PIN_ON_SIGNAL_NET",
                            "error",
                            f"{p.ref} pin {pin_label(p.pin)} is a supply "
                            f"pin, and net {net} has the role signal",
                            Where(p.ref, pin_label(p.pin), net),
                            "connect it to a power or ground net, or give this "
                            "net that role",
                        )
                    )

    findings += _rail_shorts(grounded)
    findings += _reversed_capacitors(grounded)
    findings += _reversed_diodes(grounded)
    findings += _check_pin_roles(grounded)
    if rules.decoupling:
        findings += _decoupling(grounded, rules)
    return findings


def _rail_shorts(grounded: Grounded) -> list[Finding]:
    """A zero-ohm resistor or forward-biased diode straight from supply to ground."""
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    rails = {
        name: net.voltage.value
        for name, net in design.nets.items()
        if net.role == "power" and net.voltage is not None and net.voltage.value != 0
    }
    by_part: dict[str, dict[str, str]] = {}
    nets_of: dict[str, list[str]] = {}
    for pin in grounded.pins:
        by_part.setdefault(pin.ref, {})[pin.pin.name] = pin.net
        nets_of.setdefault(pin.ref, []).append(pin.net)
    findings: list[Finding] = []
    for ref, part in design.components.items():
        nets = nets_of.get(ref, [])
        if len(nets) != 2:
            continue
        first, second = nets
        if not ({first, second} & grounds and {first, second} & set(rails)):
            continue
        rail = first if first in rails else second
        gnd = second if first in rails else first
        if PASSIVES.get(part.lib_id, ("", ""))[0] == "R":
            try:
                ohms = parse_quantity(part.value or "", "ohm", bare=True)
            except QuantityError:
                ohms = None
            if ohms is not None and ohms.value == 0:
                findings.append(
                    Finding(
                        "L2",
                        "E_RAIL_SHORTED_TO_GROUND",
                        "error",
                        f"{ref} ({part.value}) shorts {rail} directly to {gnd}",
                        Where(ref, net=rail),
                        f"give {ref} a non-zero resistance or remove the short",
                    )
                )
        elif part.lib_id in DIODES or is_led(part.lib_id, part.params):
            # A design names its own symbols, so an LED here is meant to
            # light. A drawn board may use that symbol for a protection
            # diode, so for one of those the review only suggests.
            lit = is_led(part.lib_id, part.params)
            if part.lib_id in _LED_SYMBOLS and not lit:
                continue  # Its stated kind says it is something else.
            if lit and part.quantity("v_f") is not None:
                continue  # The review's own fault, which a design may accept.
            sides = by_part.get(ref, {})
            if sides.keys() != {"A", "K"}:
                continue
            v = rails[rail]
            if (v > 0 and sides["A"] == rail and sides["K"] == gnd) or (
                v < 0 and sides["K"] == rail and sides["A"] == gnd
            ):
                findings.append(
                    Finding(
                        "L2",
                        "E_RAIL_SHORTED_TO_GROUND",
                        "error",
                        f"{ref} is forward-biased directly across {rail} and "
                        f"{gnd}, "
                        + (
                            "with nothing in series to set its current"
                            if lit
                            else "shorting the supply"
                        ),
                        Where(ref, "A", rail),
                        f"wire {rail} to a resistor, the resistor to {ref}.A on a "
                        f"net of their own, and {ref}.K to {gnd}; if {ref} has its "
                        "own resistor, or is a protection diode, state that as its "
                        "kind"
                        if lit
                        else f"reverse {ref} if it is a clamp, or put a current-"
                        "limiting resistance in series",
                    )
                )
    return findings


def _resolve_role_pin(grounded: Grounded, ref: str, key: str) -> Pin | None:
    """Resolve a pin key from ``pin_roles`` against the part's symbol."""
    symbol = grounded.symbols[ref]
    unit = grounded.design.components[ref].unit
    try:
        pins = resolve_pin(symbol, ref, key, unit=unit)
    except PinError:
        return next(
            (p for p in symbol.pins if key in (p.name, p.number)),
            None,
        )
    return pins[0] if len(pins) == 1 else None


def _reversed_capacitors(grounded: Grounded) -> list[Finding]:
    """A polarized capacitor wired backwards across nets of known voltage."""
    design = grounded.design
    net_volts = {name: 0.0 for name, net in design.nets.items() if net.role == "ground"}
    for name, net in design.nets.items():
        if net.role == "power" and net.voltage is not None:
            net_volts[name] = net.voltage.value
    by_num: dict[str, dict[str, tuple[str, str]]] = {}
    for pin in grounded.pins:
        by_num.setdefault(pin.ref, {})[pin.pin.number] = (
            pin.net,
            pin_label(pin.pin),
        )
    findings: list[Finding] = []
    for ref, part in design.components.items():
        pos_keys = [k for k, r in part.pin_roles.items() if r == "polarized_pos"]
        neg_keys = [k for k, r in part.pin_roles.items() if r == "polarized_neg"]
        if len(pos_keys) == 1 and len(neg_keys) == 1:
            pos_pin = _resolve_role_pin(grounded, ref, pos_keys[0])
            neg_pin = _resolve_role_pin(grounded, ref, neg_keys[0])
            if pos_pin is None or neg_pin is None:
                continue
            pos_num, neg_num = pos_pin.number, neg_pin.number
        elif part.lib_id in _POLARIZED_CAPACITORS:
            pos_num, neg_num = "1", "2"
        else:
            continue
        pins = by_num.get(ref, {})
        if pos_num not in pins or neg_num not in pins:
            continue
        pos_net, pos_label = pins[pos_num]
        neg_net, neg_label = pins[neg_num]
        if pos_net not in net_volts or neg_net not in net_volts:
            continue
        if net_volts[neg_net] > net_volts[pos_net]:
            findings.append(
                Finding(
                    "L2",
                    "E_CAPACITOR_REVERSED",
                    "error",
                    f"{ref} is reverse-polarized: negative pin {neg_label} is on "
                    f"{neg_net} ({net_volts[neg_net]:g} V) and positive pin "
                    f"{pos_label} is on {pos_net} ({net_volts[pos_net]:g} V)",
                    Where(ref, neg_label, neg_net),
                    f"swap {ref}'s pins: pin {pos_label} on {neg_net}, pin "
                    f"{neg_label} on {pos_net}",
                )
            )
    return findings


def _check_pin_roles(grounded: Grounded) -> list[Finding]:
    """Check datasheet-stated control and bootstrap pin roles."""
    design = grounded.design
    on_net = {(pin.ref, pin.pin.number): pin.net for pin in grounded.pins}
    by_net: dict[str, list[str]] = {}
    for pin in grounded.pins:
        by_net.setdefault(pin.net, []).append(pin.ref)
    cap_refs = {
        ref
        for ref, part in design.components.items()
        if PASSIVES.get(part.lib_id, ("", ""))[0] == "C"
        or part.lib_id in _POLARIZED_CAPACITORS
        or "polarized_pos" in part.pin_roles.values()
        or "polarized_neg" in part.pin_roles.values()
    }
    findings: list[Finding] = []
    for ref, part in design.components.items():
        for pin_key, role in part.pin_roles.items():
            if role not in ("enable_high", "enable_low", "bootstrap"):
                continue
            pin = _resolve_role_pin(grounded, ref, pin_key)
            if pin is None:
                continue
            name = pin_label(pin)
            net = on_net.get((ref, pin.number))
            if net is None:
                findings.append(
                    Finding(
                        "L2",
                        "E_PIN_ROLE_VIOLATION",
                        "error",
                        f"{ref} pin {name} ({role}) is left unconnected",
                        Where(ref, name),
                        f"wire {ref}.{name} according to its datasheet role ({role})",
                    )
                )
                continue
            net_obj = design.nets[net]
            if role == "enable_high" and net_obj.role == "ground":
                findings.append(
                    Finding(
                        "L2",
                        "E_PIN_ROLE_VIOLATION",
                        "error",
                        f"{ref} pin {name} (enable_high) is tied to ground {net}, "
                        "keeping the part disabled",
                        Where(ref, name, net),
                        f"tie {ref}.{name} to a supply or pull-up per its datasheet",
                    )
                )
            elif (
                role == "enable_low"
                and net_obj.role == "power"
                and net_obj.voltage is not None
                and net_obj.voltage.value > 0
            ):
                findings.append(
                    Finding(
                        "L2",
                        "E_PIN_ROLE_VIOLATION",
                        "error",
                        f"{ref} pin {name} (enable_low) is tied to positive rail "
                        f"{net} ({net_obj.voltage.value:g} V), "
                        "keeping the part disabled",
                        Where(ref, name, net),
                        f"tie {ref}.{name} low or to a pull-down per its datasheet",
                    )
                )
            elif role == "bootstrap":
                if net_obj.role in ("ground", "power"):
                    findings.append(
                        Finding(
                            "L2",
                            "E_PIN_ROLE_VIOLATION",
                            "error",
                            f"{ref} pin {name} (bootstrap) is tied directly to "
                            f"{net_obj.role} net {net} instead of a capacitor",
                            Where(ref, name, net),
                            f"connect {ref}.{name} via a bootstrap capacitor "
                            "to the switch node",
                        )
                    )
                elif not any(other in cap_refs for other in by_net.get(net, [])):
                    findings.append(
                        Finding(
                            "L2",
                            "E_PIN_ROLE_VIOLATION",
                            "error",
                            f"{ref} pin {name} (bootstrap) on net {net} has no "
                            "bootstrap capacitor connected",
                            Where(ref, name, net),
                            f"connect a bootstrap capacitor between {net} "
                            "and the switch node",
                        )
                    )
    return findings


def _reversed_diodes(grounded: Grounded) -> list[Finding]:
    """An LED in a series string from a supply to ground, facing against it.

    Only the one shape whose current has a single path is judged: the LED
    and one resistor share a net with nothing else on it, and their other
    pins are on a positive supply and on ground. Current then flows from
    the supply to ground (Kirchhoff's current law leaves it no other
    way), so the anode must be on the supply's side. A plain diode is left
    alone, since one facing against its rail is often meant (a clamp, a
    reverse-polarity guard); a part is taken as an LED by its symbol or by
    a stated forward voltage, which only a part meant to conduct states.
    """
    design = grounded.design
    sides: dict[str, dict[str, str]] = {}
    nets_of: dict[str, list[str]] = {}
    on_net: dict[str, list[str]] = {}
    for pin in grounded.pins:
        sides.setdefault(pin.ref, {})[pin.pin.name] = pin.net
        nets_of.setdefault(pin.ref, []).append(pin.net)
        on_net.setdefault(pin.net, []).append(pin.ref)
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    supplies = {
        name
        for name, net in design.nets.items()
        if net.role == "power"
        and not (net.voltage is not None and net.voltage.value < 0)
        and not (net.max is not None and net.max.value <= 0)
    }
    findings: list[Finding] = []
    for ref, side in sides.items():
        part = design.components[ref]
        if side.keys() != {"A", "K"} or len(nets_of[ref]) != 2:
            continue
        if "LED" not in part.lib_id and part.quantity("v_f") is None:
            continue
        anode, cathode = side["A"], side["K"]
        for between, end in ((anode, cathode), (cathode, anode)):
            if between in supplies | grounds or len(on_net[between]) != 2:
                continue
            resistor = next(r for r in on_net[between] if r != ref)
            if PASSIVES.get(design.components[resistor].lib_id, ("", ""))[0] != "R":
                continue
            far = [n for n in nets_of[resistor] if n != between]
            if len(nets_of[resistor]) != 2 or len(far) != 1:
                continue
            ends = {end, far[0]}
            if len(ends & supplies) != 1 or len(ends & grounds) != 1:
                continue
            rail = next(iter(ends & supplies))
            # Facing with the current, the pin on an end net is the anode
            # at the supply or the cathode at ground.
            if (end == rail) == (end == anode):
                continue
            findings.append(
                Finding(
                    "L2",
                    "E_DIODE_REVERSED",
                    "error",
                    f"{ref} is the wrong way round: its anode is on {anode} and "
                    f"its cathode on {cathode}, so no current can flow from "
                    f"{rail} through {resistor} and {ref} to ground, and it "
                    "never lights",
                    Where(ref, "A", anode),
                    f"swap {ref}'s pins: A on {cathode}, K on {anode}",
                )
            )
    return findings


def _listed_open(ref: str, pin: Pin, name: str) -> Finding | None:
    """A pin listed under no_connect that the part needs: its supply, or an input.

    A power input left open leaves the part unpowered or unreferenced, so
    it is an error. An input left open floats unless the part pulls it
    inside, which only its datasheet says, so it is a warning.
    """
    kind = pin.electrical_type
    if kind == "power_in":
        return Finding(
            "L2",
            "E_POWER_PIN_NO_CONNECT",
            "error",
            f"{ref} pin {name} (power_in) is listed under no_connect; a supply "
            "or ground pin cannot be left open",
            Where(ref, name),
            f"connect {ref}.{name} to its power or ground net, and remove it "
            "from no_connect",
        )
    if kind == "input":
        return Finding(
            "L2",
            "W_INPUT_NO_CONNECT",
            "warning",
            f"{ref} pin {name} (input) is listed under no_connect, so it floats "
            "unless the part pulls it inside",
            Where(ref, name),
            f"tie {ref}.{name} to a defined level, or confirm from the datasheet "
            "that it may be left open",
        )
    return None


def _open_pin(ref: str, pin: Pin, name: str) -> Finding:
    kind = pin.electrical_type
    if kind == "power_in":
        return Finding(
            "L2",
            "E_POWER_PIN_UNCONNECTED",
            "error",
            f"{ref} pin {name} (power_in) is not on any net",
            Where(ref, name),
            f"connect {ref}.{name} to a power or ground net",
        )
    if kind == "input":
        return Finding(
            "L2",
            "E_INPUT_FLOATING",
            "error",
            f"{ref} pin {name} (input) is not on any net, so it floats",
            Where(ref, name),
            f"connect {ref}.{name}, for example through a pull-up or pull-down",
        )
    return Finding(
        "L2",
        "E_PIN_UNCONNECTED",
        "error",
        f"{ref} pin {name} ({kind}) is not on any net",
        Where(ref, name),
        f"connect {ref}.{name}, or list it under no_connect if it is meant "
        "to be left open",
    )


def _no_connects(grounded: Grounded, findings: list[Finding]) -> set[tuple[str, str]]:
    """The pins the design says are left open, resolved to pin numbers."""
    design = grounded.design
    found: set[tuple[str, str]] = set()
    for written in design.no_connect:
        ref, name = split_pin(written, design.components)
        try:
            pins = resolve_pin(
                grounded.symbols[ref], ref, name, unit=design.components[ref].unit
            )
        except PinError as exc:
            findings.append(
                Finding(
                    "L1",
                    exc.code,
                    "error",
                    str(exc).split(": ", 1)[1],
                    Where(ref, name),
                    "use library (action 'symbol_pins') for the exact pin names",
                )
            )
            continue
        found |= {(ref, pin.number) for pin in pins}
    return found


def _decoupling(grounded: Grounded, rules: StructureRules) -> list[Finding]:
    """Every supply pin of an integrated circuit needs a capacitor to ground."""
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    # The nets each capacitor joins.
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        # By its symbol as well: a model names them CIN and COUT.
        part = design.components[pin.ref]
        kind = passive_kind(part.lib_id, part.params)
        if (kind is not None and kind[0] == "C") or pin.ref.rstrip(
            "0123456789"
        ).upper() in rules.capacitor_prefixes:
            joined.setdefault(pin.ref, set()).add(pin.net)
    decoupled = {
        net for nets in joined.values() if nets & grounds for net in nets - grounds
    }
    findings: list[Finding] = []
    reported: set[tuple[str, str]] = set()
    for pin in grounded.pins:
        if pin.ref.rstrip("0123456789").upper() not in rules.ic_prefixes:
            continue
        if pin.pin.electrical_type != "power_in" or pin.net in grounds:
            continue
        if design.nets[pin.net].role != "power" or pin.net in decoupled:
            continue
        if (pin.ref, pin.net) in reported:
            continue
        reported.add((pin.ref, pin.net))
        name = pin_label(pin.pin)
        findings.append(
            Finding(
                "L2",
                "W_DECOUPLING_MISSING",
                "warning",
                f"{pin.ref} pin {name} is supplied from {pin.net}, which has no "
                "capacitor to ground",
                Where(pin.ref, name, pin.net),
                f"add a capacitor between {pin.net} and ground, close to {pin.ref}",
            )
        )
    return findings
