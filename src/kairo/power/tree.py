"""How much current each supply rail carries, and what each regulator does with it.

The tree is read from the grounded design. A regulator is a part with a
supply input pin on one power net and a supply output pin on another. A
rail's current is the sum of:

- the loads the design states for it;
- each resistor from the rail to ground, by Ohm's law;
- each resistor and diode with a stated forward voltage in series from
  the rail to ground (an indicator LED), in either order, when nothing
  else is on the net between them and a diode with pins A and K faces
  the right way;
- each part's stated supply current (``i_supply``);
- the input current of each regulator fed from it: output current plus
  quiescent current for a linear regulator, and output power over
  efficiency and input voltage for a switching one.

What cannot be worked out is never left out silently. A part on the rail
whose current is not known makes the rail's total a lower bound and is
named, with what to supply.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from kairo.calc.catalogue import CATALOGUE
from kairo.ir import Design
from kairo.library.grounding import Grounded
from kairo.library.kinds import is_terminal, passive_kind
from kairo.units import Quantity, QuantityError, parse_quantity


@dataclass(frozen=True, slots=True)
class Draw:
    """One contribution to a rail's current.

    Attributes:
        what: What draws it, such as ``load: MCU budget`` or ``R1 and D1``.
        current: How much, in A.
        refs: The parts involved.
        kind: ``load`` for a stated load, ``resistor`` for a resistor to
            ground, ``indicator`` for a resistor through a diode to
            ground, ``divider`` for two resistors in series to ground
            with only input pins between them, ``supply`` for a part's
            stated supply current,
            ``quiescent`` for a regulator's own current, ``passed_on``
            for what a linear regulator draws to feed its output rail,
            ``switched`` for what a switching regulator draws to feed
            its output rail, and ``other`` for the rest.
        through: For ``passed_on`` and ``switched``, the rail the current
            is passed on to.
    """

    what: str
    current: float
    refs: tuple[str, ...] = ()
    kind: str = "other"
    through: str = ""


@dataclass(frozen=True, slots=True)
class Unknown:
    """A part on a rail whose current could not be worked out.

    Attributes:
        ref: The part.
        why: What is not known.
        resolve: What to supply.
    """

    ref: str
    why: str
    resolve: str


@dataclass(slots=True)
class Rail:
    """A power net and what it carries.

    Attributes:
        net: The net's name.
        voltage: Its nominal voltage, in V.
        draws: Each known contribution.
        unknown: Parts whose current is not known; while there are any,
            the total is a lower bound.
        source: The regulator that makes this rail, if one does.
    """

    net: str
    voltage: float
    draws: list[Draw] = field(default_factory=list[Draw])
    unknown: list[Unknown] = field(default_factory=list[Unknown])
    source: str | None = None

    @property
    def current(self) -> float:
        """The sum of the known contributions, in A."""
        return sum(draw.current for draw in self.draws)

    @property
    def is_bound(self) -> bool:
        """True if the total is a lower bound, because something is unknown."""
        return bool(self.unknown)


@dataclass(frozen=True, slots=True)
class Regulator:
    """A regulator in the tree.

    Attributes:
        ref: Its reference.
        kind: ``linear`` or ``switching``, or ``None`` if the design does
            not say.
        input_net: The rail it is fed from.
        output_net: The rail it makes.
        inductor: For a switching regulator's stage, its inductor.
        switch_net: The net its switch pin is on, in that case.
        topology: ``buck`` when the inductor runs from the switch node to
            the rail it makes, ``boost`` when it runs from the input rail
            to the switch node and either a diode from there or the
            regulator's own output pin makes the rail.
        rectifier: A boost stage's diode; ``None`` when the regulator
            rectifies inside itself and no diode is fitted.
    """

    ref: str
    kind: str | None
    input_net: str
    output_net: str
    inductor: str | None = None
    switch_net: str | None = None
    topology: str | None = None
    rectifier: str | None = None


@dataclass(frozen=True, slots=True)
class PowerTree:
    """Every rail and regulator of a design.

    Attributes:
        rails: Each power net by name.
        regulators: The regulators, in the order their inputs are fed.
    """

    rails: dict[str, Rail]
    regulators: tuple[Regulator, ...]

    def regulator(self, ref: str) -> Regulator | None:
        """The regulator with a reference, if it is one.

        Args:
            ref: The part's reference.

        Returns:
            The regulator, or ``None``.
        """
        return next((r for r in self.regulators if r.ref == ref), None)


def resistance(design: Design, ref: str) -> Quantity | None:
    """A resistor's value from its ``value`` field.

    Args:
        design: The design.
        ref: The part's reference.

    Returns:
        The resistance, or ``None`` if the part's symbol is not a
        resistor's, or the value is absent or is not a resistance such
        as ``1k`` or ``4.7kohm``.
    """
    part = design.components[ref]
    # A value with no unit says nothing of what the part is: "100n" on a
    # capacitor would read as a hundred nanoohms.
    pk = passive_kind(part.lib_id, part.params)
    if pk is None or pk[0] != "R":
        return None
    value = part.value
    if value is None:
        return None
    try:
        return parse_quantity(value, "ohm", bare=True)
    except QuantityError:
        return None


def build_tree(grounded: Grounded) -> PowerTree:
    """Work out every rail's current.

    Args:
        grounded: The design with its pins resolved.

    Returns:
        The tree. Rails whose total is incomplete say what is missing.
    """
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    rails = {
        name: Rail(name, net.voltage.value)
        for name, net in design.nets.items()
        if net.role == "power" and net.voltage is not None
    }
    nets_of: dict[str, dict[str, str]] = {}
    types_of: dict[str, dict[str, str]] = {}
    named: dict[str, dict[str, str]] = {}
    pins_on: dict[str, int] = {}
    for pin in grounded.pins:
        pins_on[pin.net] = pins_on.get(pin.net, 0) + 1
        nets_of.setdefault(pin.ref, {})[pin.pin.number] = pin.net
        types_of.setdefault(pin.ref, {})[pin.pin.number] = pin.pin.electrical_type
        named.setdefault(pin.ref, {})[pin.pin.name] = pin.net

    regulators: list[Regulator] = []
    for ref in design.components:
        inputs = {
            nets_of[ref][n]
            for n, kind in types_of.get(ref, {}).items()
            if kind == "power_in" and nets_of[ref][n] in rails
        }
        outputs = {
            nets_of[ref][n]
            for n, kind in types_of.get(ref, {}).items()
            if kind == "power_out" and nets_of[ref][n] in rails
        }
        kind = design.components[ref].params.get("regulator")
        inductor: str | None = None
        switch_net: str | None = None
        topology: str | None = None
        rectifier: str | None = None
        if kind == "switching" and len(inputs) == 1 and not outputs:
            # A step-down converter drives a switch node, not its rail:
            # the rail is on the far side of one inductor. Libraries type
            # the switch pin either way (KiCad's TPS54202 power output, its
            # TPS54360 output); the inductor is what marks the stage.
            stages = [
                (other, switched, far)
                for n, pin_kind in types_of.get(ref, {}).items()
                if pin_kind in ("power_out", "output")
                for switched in [nets_of[ref][n]]
                for other, joined in nets_of.items()
                if (
                    pk := passive_kind(
                        design.components[other].lib_id, design.components[other].params
                    )
                )
                is not None
                and pk[0] == "L"
                and len(joined) == 2
                and switched in joined.values()
                for far in set(joined.values()) - {switched}
                if far in rails and far not in inputs
            ]
            if len(stages) == 1:
                inductor, switch_net, far = stages[0]
                outputs = {far}
                topology = "buck"
            else:
                boost = _boost_stage(grounded, ref, nets_of, inputs, rails)
                if boost is not None:
                    inductor, switch_net, rectifier, far = boost
                    outputs = {far}
                    topology = "boost"
        elif kind == "switching" and len(inputs) <= 1 and len(outputs) == 1:
            boost = _integrated_boost_stage(
                design, ref, nets_of, named, grounds, inputs, outputs, rails
            )
            if boost is not None:
                inductor, switch_net, rectifier, fed = boost
                inputs = {fed}
                topology = "boost"
        if len(inputs) == 1 and len(outputs) == 1 and inputs != outputs:
            regulators.append(
                Regulator(
                    ref,
                    kind if isinstance(kind, str) else None,
                    next(iter(inputs)),
                    next(iter(outputs)),
                    inductor,
                    switch_net,
                    topology,
                    rectifier,
                )
            )
    regulator_refs = {r.ref for r in regulators}
    for regulator in regulators:
        rails[regulator.output_net].source = regulator.ref

    for load in design.loads:
        if load.net in rails:
            rails[load.net].draws.append(
                Draw(
                    f"load: {load.note or 'stated in the design'}",
                    load.current.value,
                    kind="load",
                )
            )

    # Parts with two pins, by the two nets they join.
    two_pin = {
        ref: tuple(pins.values())
        for ref, pins in nets_of.items()
        if len(pins) == 2
        and ref not in regulator_refs
        # A stage's inductor and diode carry the regulator's own output,
        # which the loads on the rail already account for.
        and ref not in {r.inductor for r in regulators}
        and ref not in {r.rectifier for r in regulators}
    }
    types_on: dict[str, list[tuple[str, str]]] = {}
    for pin in grounded.pins:
        types_on.setdefault(pin.net, []).append((pin.ref, pin.pin.electrical_type))
    counted: set[str] = set()
    # An indicator drawn with its LED on the rail's side: the same series
    # current, found first so the LED is not taken for an unknown load.
    for ref, (first, second) in two_pin.items():
        ohms = resistance(design, ref)
        if ohms is None or ohms.value <= 0:
            continue
        for low, ground in ((first, second), (second, first)):
            if ground not in grounds or low in rails or low in grounds:
                continue
            fed = (
                _series_diode(design, two_pin, named, low, set(rails), ref, False)
                if pins_on[low] == 2
                else None
            )
            if fed is None:
                continue
            diode, rail_net = fed
            rail = rails[rail_net]
            forward = design.components[diode].quantity("v_f")
            if forward is None:
                rail.unknown.append(_no_drop(ref, diode, rail_net))
                counted.update((ref, diode))
            elif rail.voltage > forward.value:
                rail.draws.append(
                    Draw(
                        f"{diode} and {ref}",
                        _through(rail.voltage, forward.value, ohms.value),
                        (ref, diode),
                        "indicator",
                    )
                )
                counted.update((ref, diode))
    for ref, (first, second) in two_pin.items():
        if ref in counted:
            continue
        ohms = resistance(design, ref)
        if ohms is None or ohms.value <= 0:
            _other_two_pin(design, ref, (first, second), types_of[ref], rails, counted)
            continue
        for rail_net, other in ((first, second), (second, first)):
            if rail_net not in rails:
                continue
            rail = rails[rail_net]
            if other in grounds:
                rail.draws.append(
                    Draw(
                        f"{ref} to ground",
                        _through(rail.voltage, 0.0, ohms.value),
                        (ref,),
                        "resistor",
                    )
                )
                counted.add(ref)
            elif other not in rails:
                # Any third pin on the net between them could carry
                # current of its own, so the pair is solved only alone.
                found = (
                    _series_diode(design, two_pin, named, other, grounds, ref, True)
                    if pins_on[other] == 2
                    else None
                )
                if found is not None:
                    diode = found[0]
                    forward = design.components[diode].quantity("v_f")
                    if forward is None:
                        rail.unknown.append(_no_drop(ref, diode, rail_net))
                        counted.update((ref, diode))
                    elif rail.voltage > forward.value:
                        rail.draws.append(
                            Draw(
                                f"{ref} and {diode}",
                                _through(rail.voltage, forward.value, ohms.value),
                                (ref, diode),
                                "indicator",
                            )
                        )
                        counted.update((ref, diode))
                elif (
                    lower := _lower_of_divider(
                        design, two_pin, types_on, other, grounds, ref
                    )
                ) is not None:
                    below = resistance(design, lower)
                    assert below is not None
                    rail.draws.append(
                        Draw(
                            f"{ref} and {lower} to ground",
                            float(
                                CATALOGUE["series_resistors_current"].formula(
                                    {
                                        "v": rail.voltage,
                                        "r1": ohms.value,
                                        "r2": below.value,
                                    }
                                )
                            ),
                            (ref, lower),
                            "divider",
                        )
                    )
                    counted.update((ref, lower))
                else:
                    # A pull-up, a filter, a loaded divider: what flows
                    # depends on what else is on the far net, which this
                    # tree does not solve. Leaving it out silently would
                    # make the rail's total look complete.
                    rail.unknown.append(_unsolved(ref, rail_net, other))
            else:
                rail.unknown.append(_unsolved(ref, rail_net, other))

    for ref, part in design.components.items():
        if ref in regulator_refs or ref in counted:
            continue
        supply = part.quantity("i_supply")
        fed_from = {
            nets_of[ref][n]
            for n, kind in types_of.get(ref, {}).items()
            if kind == "power_in" and nets_of[ref][n] in rails
        }
        for net in sorted(fed_from):
            if supply is not None:
                rails[net].draws.append(
                    Draw(f"{ref} supply", supply.value, (ref,), "supply")
                )
            else:
                rails[net].unknown.append(
                    Unknown(
                        ref,
                        f"{ref} is supplied from {net} and its supply current "
                        "is not given",
                        f"Give {ref}'s supply current (i_supply) from its datasheet",
                    )
                )

    # A regulator's input current depends on its output rail's total, so
    # rails are settled from the loads back toward the source.
    ordered = _from_loads_back(regulators)
    for regulator in ordered:
        out, feed = rails[regulator.output_net], rails[regulator.input_net]
        part = design.components[regulator.ref]
        for item in out.unknown:
            feed.unknown.append(item)
        if regulator.kind == "linear":
            quiescent = part.quantity("i_q")
            feed.draws.append(
                Draw(
                    f"{regulator.ref} output current",
                    out.current,
                    (regulator.ref,),
                    "passed_on",
                    regulator.output_net,
                )
            )
            if quiescent is not None:
                feed.draws.append(
                    Draw(
                        f"{regulator.ref} quiescent",
                        quiescent.value,
                        (regulator.ref,),
                        "quiescent",
                    )
                )
            else:
                feed.unknown.append(
                    Unknown(
                        regulator.ref,
                        f"{regulator.ref}'s quiescent current is not given",
                        f"Give {regulator.ref}'s quiescent current (i_q) from its "
                        "datasheet, with the page",
                    )
                )
        elif regulator.kind == "switching":
            efficiency = part.quantity("efficiency")
            if efficiency is not None and efficiency.value > 0:
                feed.draws.append(
                    Draw(
                        f"{regulator.ref} input current",
                        float(
                            CATALOGUE["switcher_input_current"].formula(
                                {
                                    "v_out": out.voltage,
                                    "i_out": out.current,
                                    "efficiency": efficiency.value / 100.0,
                                    "v_in": feed.voltage,
                                }
                            )
                        ),
                        (regulator.ref,),
                        "switched",
                        regulator.output_net,
                    )
                )
            else:
                feed.unknown.append(
                    Unknown(
                        regulator.ref,
                        f"{regulator.ref}'s efficiency is not given",
                        f"Give {regulator.ref}'s efficiency at this load from "
                        "its datasheet",
                    )
                )
        else:
            feed.unknown.append(
                Unknown(
                    regulator.ref,
                    f"{regulator.ref} is not marked linear or switching",
                    f"Set {regulator.ref}'s regulator parameter to linear or switching",
                )
            )
    return PowerTree(rails, tuple(ordered))


def _lower_of_divider(
    design: Design,
    two_pin: dict[str, tuple[str, ...]],
    types_on: dict[str, list[tuple[str, str]]],
    middle: str,
    grounds: set[str],
    upper: str,
) -> str | None:
    """The resistor that completes a divider to ground, if that is all there is.

    The net between the two resistors may also hold input pins, such as
    a regulator's feedback pin, which are taken to draw nothing: that
    is what makes the pair a divider and not a loaded one. Any other
    pin there leaves the current unknown.
    """
    others = [(ref, kind) for ref, kind in types_on.get(middle, []) if ref != upper]
    lowers = [
        ref
        for ref, _ in others
        if ref in two_pin
        and resistance(design, ref) is not None
        and set(two_pin[ref]) - {middle} <= grounds
        and len(set(two_pin[ref])) == 2
    ]
    if len(lowers) != 1:
        return None
    rest = [kind for ref, kind in others if ref != lowers[0]]
    if any(kind != "input" for kind in rest):
        return None
    return lowers[0]


def _boost_stage(
    grounded: Grounded,
    ref: str,
    nets_of: dict[str, dict[str, str]],
    inputs: set[str],
    rails: dict[str, Rail],
) -> tuple[str, str, str, str] | None:
    """A boost stage of this regulator: its inductor, switch net, diode and rail.

    The inductor runs from the regulator's input rail to a net one of the
    regulator's own pins is on (its switch pin, however the library types
    it), and a diode's anode is on that net with its cathode on another
    rail: the rail the stage makes, as in TI SLVA372D. A diode is any part
    whose connected pins are exactly A and K, whatever library draws it,
    as the pin ratings check knows one. Only one such stage counts;
    anything else is not recognised.
    """
    design = grounded.design
    own = set(nets_of.get(ref, {}).values())
    sides: dict[str, dict[str, str]] = {}
    for pin in grounded.pins:
        sides.setdefault(pin.ref, {})[pin.pin.name] = pin.net
    found = [
        (other, switched, diode, side["K"])
        for other, joined in nets_of.items()
        if (
            pk := passive_kind(
                design.components[other].lib_id, design.components[other].params
            )
        )
        is not None
        and pk[0] == "L"
        and len(joined) == 2
        and set(joined.values()) & inputs
        for switched in set(joined.values()) - inputs
        if switched in own
        for diode, side in sides.items()
        if side.keys() == {"A", "K"}
        and side["A"] == switched
        and side["K"] in rails
        and side["K"] not in inputs
    ]
    return found[0] if len(found) == 1 else None


def _integrated_boost_stage(
    design: Design,
    ref: str,
    nets_of: dict[str, dict[str, str]],
    named: dict[str, dict[str, str]],
    grounds: set[str],
    inputs: set[str],
    outputs: set[str],
    rails: dict[str, Rail],
) -> tuple[str, str, str | None, str] | None:
    """A boost stage that rectifies inside the regulator: no diode is needed.

    Its second switch or built-in diode takes the place of the external
    diode, which TI SLVA372D, section 1, says leaves its equations as they
    are but for the diode's dissipation. Such a part drives its rail from a
    ``power_out`` pin, the one output in ``outputs``, and the inductor runs
    from a lower rail to a net another of its pins is on. That rail must be
    the part's supply when it has one (``inputs``); a part fed only through
    its inductor, such as TI's TPS61322, has none. Libraries type the switch
    pin every way, so its type says nothing and the connections decide.

    The lower rail is what tells this from a step-down stage, whose inductor
    reaches the output from the switch node. An inductor filtering a
    regulator's supply has the part's own inductor beside it on that net,
    so a net with two is not a switch node. A diode from the switch net to
    the rail, fitted beside the part's own rectifier, is returned as the
    stage's, since it carries the stage's current too. More than one stage
    is not recognised.

    Returns:
        The inductor, the switch net, any diode beside the part's rectifier
        and the rail the stage is fed from, or ``None``.
    """
    made = next(iter(outputs))
    coils = {
        other: joined
        for other, joined in nets_of.items()
        if (
            pk := passive_kind(
                design.components[other].lib_id, design.components[other].params
            )
        )
        is not None
        and pk[0] == "L"
        and len(joined) == 2
    }
    found = [
        (other, switched, fed)
        for other, joined in coils.items()
        for fed, switched in (tuple(joined.values()), tuple(joined.values())[::-1])
        if fed in rails
        and (fed in inputs if inputs else fed != made)
        and rails[made].voltage > rails[fed].voltage
        and switched in set(nets_of[ref].values()) - set(rails) - grounds
        and sum(switched in nets.values() for nets in coils.values()) == 1
    ]
    if len(found) != 1:
        return None
    inductor, switched, fed = found[0]
    diodes = [
        diode
        for diode, side in named.items()
        if side.keys() == {"A", "K"} and (side["A"], side["K"]) == (switched, made)
    ]
    return inductor, switched, diodes[0] if len(diodes) == 1 else None, fed


def _other_two_pin(
    design: Design,
    ref: str,
    nets: tuple[str, ...],
    types: dict[str, str],
    rails: dict[str, Rail],
    counted: set[str],
) -> None:
    """Account for a two-pin part on a rail that is not a solvable resistor.

    A capacitor passes no steady current and a connector is where current
    enters or leaves, which the loads state. Anything else (a bead, a
    fuse, a diode, a symbol Kairo does not know) may carry current, so it
    is counted at its stated ``i_supply`` or named as unknown. A part
    with a supply pin is left to the supply-current pass.
    """
    part = design.components[ref]
    pk = passive_kind(part.lib_id, part.params)
    kind = pk[0] if pk is not None else ""
    if (
        kind == "C"
        or is_terminal(part.lib_id, part.params)
        or "power_in" in types.values()
    ):
        return
    first, second = nets
    for rail_net, other in ((first, second), (second, first)):
        if rail_net not in rails or first == second:
            continue
        supply = part.quantity("i_supply")
        if supply is not None:
            rails[rail_net].draws.append(
                Draw(f"{ref} current", supply.value, (ref,), "supply")
            )
        else:
            rails[rail_net].unknown.append(
                Unknown(
                    ref,
                    f"{ref} ({part.lib_id}) joins {rail_net} to {other}, and the "
                    "current through it is not known",
                    f"Give the current {ref} carries from {rail_net} as its "
                    "i_supply (0A if none), or run simulate with an op analysis",
                )
            )
        counted.add(ref)


def _no_drop(resistor: str, diode: str, rail: str) -> Unknown:
    """A resistor and diode in series from a rail, the diode's drop not given.

    The shape is known, so what is missing is one figure of one part, and
    the answer names both rather than sending the user to a simulation.
    """
    return Unknown(
        resistor,
        f"{resistor} and {diode} are in series from {rail} to ground, and "
        f"{diode} states no forward voltage, so their current is not worked out",
        f"Give {diode}'s forward voltage (v_f) from its datasheet",
    )


def _unsolved(ref: str, rail: str, other: str) -> Unknown:
    """A resistor from a rail to a net whose voltage the tree does not solve."""
    return Unknown(
        ref,
        f"{ref} joins {rail} to {other}, and the current through it is not worked out",
        f"Run simulate with an op analysis for the current through {ref}",
    )


def _through(supply: float, drop: float, ohms: float) -> float:
    """The current through a resistor from a supply, after a fixed drop."""
    return float(
        CATALOGUE["led_current"].formula({"v_supply": supply, "v_f": drop, "r": ohms})
    )


def _series_diode(
    design: Design,
    two_pin: dict[str, tuple[str, ...]],
    named: dict[str, dict[str, str]],
    net: str,
    far: set[str],
    resistor: str,
    after: bool,
) -> tuple[str, str] | None:
    """Find the diode in series with a resistor, if the net between has only it.

    The diode is a part that states a forward voltage or has pins named A
    and K; it must have its other pin on one of ``far`` (ground when it
    comes after the resistor, a rail when before) and conduct from the
    rail's side to ground's (`_forward`). Its forward voltage is the
    caller's to read: a string found without one is named as missing that
    figure, not taken for some other load. The one current through both
    is the same in either order (Kirchhoff's current law), so one formula
    serves both.

    Returns:
        The diode and the net its other pin is on, or ``None``.
    """
    on_net = [ref for ref, nets in two_pin.items() if net in nets and ref != resistor]
    if len(on_net) != 1:
        return None
    ref = on_net[0]
    others = [n for n in two_pin[ref] if n != net]
    if len(others) != 1 or others[0] not in far:
        return None
    anode, cathode = (net, others[0]) if after else (others[0], net)
    pins = named.get(ref, {})
    # A diode is known by its stated drop or by pins named as a diode's;
    # one known only by its pins is found, so its missing drop is named.
    if design.components[ref].quantity("v_f") is None and pins.keys() != {"A", "K"}:
        return None
    if not _forward(pins, anode, cathode):
        return None
    return ref, others[0]


def _forward(pins: dict[str, str], anode: str, cathode: str) -> bool:
    """Whether a diode conducts from one net to another.

    A diode whose pins are named A and K is checked: a reversed one passes
    no current. One with other pin names is taken as conducting, since
    its direction cannot be read from them.
    """
    if pins.keys() != {"A", "K"}:
        return True
    return pins["A"] == anode and pins["K"] == cathode


def _from_loads_back(regulators: list[Regulator]) -> list[Regulator]:
    """Regulators ordered so each comes after those it feeds."""
    remaining = list(regulators)
    ordered: list[Regulator] = []
    while remaining:
        ready = [
            r
            for r in remaining
            if not any(other.input_net == r.output_net for other in remaining)
        ]
        if not ready:
            # A loop of regulators feeding each other; take them as given.
            ready = remaining[:1]
        for regulator in ready:
            ordered.append(regulator)
            remaining.remove(regulator)
    return ordered
