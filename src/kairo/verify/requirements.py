"""Layer L5: does the design meet what was asked of it?

Each requirement comes out as one of three things. ``pass`` means the
worst case over every input's tolerance is proven to meet it. ``fail``
means a value that is reached breaks it, and the result says which.
``unverified`` means an input was missing: the result names each one and
the part it belongs to, and is never counted as a pass. A nominal value
that looks fine proves nothing about a part at the edge of its tolerance,
so a requirement with a missing tolerance is ``unverified`` too.

A regulator loaded beyond its rated current is reported whether or not a
requirement asks, and so is every pin a part gives an absolute maximum
rating for (``pin_ratings``), against the range its net can reach.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from kairo.calc import (
    CATALOGUE,
    CalcResult,
    Given,
    calculate,
    check_limit,
    mlcc_effective_capacitance,
    settable,
    worst_case,
)
from kairo.calc.capacitor import (
    BIAS_FREE,
    STABLE_KINDS,
    TEMPERATURE_LOSS,
    least_capacitance,
    within_stable_region,
)
from kairo.defaults import (
    VOLTAGE_STRESS_SHARE,
    ambient,
    collecting,
    net_spread,
    part_spread,
    stated_only,
)
from kairo.ir import (
    Component,
    Design,
    MaxComponentPower,
    MaxInductorCurrent,
    MaxJunctionTemp,
    MaxRailCurrent,
    MaxRipple,
    MinAttenuation,
    MinCapacitance,
    MinHoldupTime,
    PinRating,
    ProgrammedCurrent,
    RailVoltage,
    Setting,
)
from kairo.library.grounding import Grounded, GroundedPin
from kairo.library.kinds import is_terminal, passive_kind
from kairo.parts import PartsError, PartStore
from kairo.power.tree import Draw, PowerTree, Regulator, build_tree, resistance
from kairo.units import Quantity, parse_quantity
from kairo.verify.findings import Finding, Where
from kairo.verify.voltages import (
    Clamp,
    End,
    Reach,
    clamps_of,
    followers,
    net_reach,
)

Status = Literal["pass", "fail", "unverified"]


@dataclass(frozen=True, slots=True)
class RequirementResult:
    """How one requirement came out.

    Attributes:
        index: Its position in the design's list of requirements, or -1
            for a check Kairo makes unasked.
        type: The requirement's type.
        status: ``pass``, ``fail`` or ``unverified``.
        summary: One line saying what was found, with the numbers.
        missing: For ``unverified``, each missing input as a line naming
            the part.
        to_resolve: What to supply, one line each.
        results: The calculations behind it.
        where: The part or net it concerns.
        on_defaults: Each of Kairo's default margins the result rested
            on, a line each, such as ``R1's tolerance: 5%``. Empty if
            every spread it used was stated.
    """

    index: int
    type: str
    status: Status
    summary: str
    missing: tuple[str, ...] = ()
    to_resolve: tuple[str, ...] = ()
    results: tuple[CalcResult, ...] = ()
    where: Where = field(default_factory=Where)
    on_defaults: tuple[str, ...] = ()

    @property
    def basis(self) -> str:
        """What the result's spreads rest on: stated values, or defaults too."""
        return "default margins" if self.on_defaults else "stated values"

    def as_dict(self) -> dict[str, Any]:
        """The result as JSON-ready data, status and what to resolve first."""
        out: dict[str, Any] = {
            "requirement": self.index,
            "type": self.type,
            "status": self.status,
            "to_resolve": list(self.to_resolve),
            "basis": self.basis,
            "summary": self.summary,
            "missing": list(self.missing),
            "calculations": [result.as_dict() for result in self.results],
        }
        if self.on_defaults:
            out["on_default_margins"] = list(self.on_defaults)
        return out

    def finding(self) -> Finding | None:
        """The result as a finding, if it is not a pass."""
        if self.status == "pass":
            return None
        return Finding(
            "L5",
            "E_REQUIREMENT_FAILED"
            if self.status == "fail"
            else "W_REQUIREMENT_UNVERIFIED",
            "error" if self.status == "fail" else "warning",
            f"{self.type}: {self.summary}",
            self.where,
            "; ".join(self.to_resolve),
        )


def evaluate_requirements(
    grounded: Grounded, store: PartStore | None = None
) -> tuple[PowerTree, list[RequirementResult]]:
    """Check every requirement of a design.

    Args:
        grounded: The design with its pins resolved.
        store: Datasheet facts by part number, for DC-bias curves.

    Returns:
        The power tree the checks used, and one result per requirement
        followed by two per regulator: its load against its rating, and
        its output capacitor against the stable region its datasheet
        gives; then one per part that states pin ratings.
    """
    design = grounded.design
    tree = build_tree(grounded)
    results: list[RequirementResult] = []

    def judged(check: Callable[[], RequirementResult], index: int, kind: str) -> None:
        """Run one check, and note which of Kairo's default margins it used."""
        check = _held(check, index, kind)
        with collecting() as used:
            result = check()
        if used and result.status == "fail":
            # A fail that stands with no defaults at all, such as a figure
            # over its limit at nominal, is not theirs to blame: asking for
            # tighter figures would send the user after the wrong cause.
            with stated_only():
                plain = check()
            if plain.status == "fail":
                results.append(plain)
                return
        if used:
            result = _on_defaults(result, tuple(used))
        results.append(result)

    for index, requirement in enumerate(design.requirements):
        if isinstance(requirement, MaxJunctionTemp):
            judged(
                lambda i=index, r=requirement: _junction(i, r, design, tree),
                index,
                requirement.type,
            )
        elif isinstance(requirement, RailVoltage):
            judged(
                lambda i=index, r=requirement: _rail(i, r, grounded, tree),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MaxComponentPower):
            judged(
                lambda i=index, r=requirement: _power(i, r, grounded, tree),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MinAttenuation):
            judged(
                lambda i=index, r=requirement: _attenuation(i, r, grounded),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MaxInductorCurrent):
            judged(
                lambda i=index, r=requirement: _inductor_current(i, r, grounded, tree),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MaxRipple):
            judged(
                lambda i=index, r=requirement: _ripple(i, r, grounded, tree, store),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MinHoldupTime):
            judged(
                lambda i=index, r=requirement: _holdup(i, r, grounded, tree, store),
                index,
                requirement.type,
            )
        elif isinstance(requirement, MaxRailCurrent):
            judged(
                lambda i=index, r=requirement: _rail_budget(i, r, grounded, tree),
                index,
                requirement.type,
            )
        elif isinstance(requirement, ProgrammedCurrent):
            judged(
                lambda i=index, r=requirement: _programmed(i, r, grounded),
                index,
                requirement.type,
            )
        elif isinstance(requirement, Setting):
            judged(
                lambda i=index, r=requirement: _setting(i, r),
                index,
                requirement.type,
            )
        else:
            judged(
                lambda i=index, r=requirement: _capacitance(
                    i, r, grounded, tree, store
                ),
                index,
                requirement.type,
            )
    asked = {r.net for r in design.requirements if isinstance(r, RailVoltage)}
    hot_asked = {
        r.component for r in design.requirements if isinstance(r, MaxJunctionTemp)
    }
    for regulator in tree.regulators:
        if regulator.output_net not in asked:
            unable = _held(
                lambda reg=regulator: (
                    _unasked_headroom(reg, grounded, tree)
                    or RequirementResult(-1, "regulator_headroom", "pass", "")
                ),
                -1,
                "regulator_headroom",
            )()
            if unable.status == "fail":
                results.append(unable)
        mismatch = _output_mismatch(regulator, design, tree)
        if mismatch is not None:
            results.append(mismatch)
        if regulator.ref not in hot_asked and _junction_known(regulator, design):
            # Unasked, at the project's ambient or Kairo's default and the
            # part's own limit: a regulator that cooks is wrong whatever
            # was asked.
            judged(
                lambda reg=regulator: _junction(
                    -1,
                    MaxJunctionTemp(type="max_junction_temp", component=reg.ref),
                    design,
                    tree,
                ),
                -1,
                "max_junction_temp",
            )
        judged(
            lambda reg=regulator: _loading(reg, grounded, tree), -1, "regulator_load"
        )
        if regulator.kind == "switching" and regulator.inductor is not None:
            judged(
                lambda reg=regulator: _current_limit(reg, grounded, tree),
                -1,
                "current_limit",
            )
        judged(
            lambda reg=regulator: _stability(reg, grounded, tree, store),
            -1,
            "regulator_stability",
        )
    results.extend(_ambient_ratings(design))
    rated = [ref for ref, part in design.components.items() if part.pin_ratings]
    has_rwm = any(
        part.quantity("v_rwm") is not None for part in design.components.values()
    )
    clamps: list[Clamp] = []
    follow: dict[str, tuple[str, str]] = {}
    base_ranges: dict[str, Given | None] = {}
    reach: dict[str, Reach] = {}
    used_pin_defaults: tuple[str, ...] = ()
    if rated or has_rwm:
        with collecting() as used:
            base_ranges = _rail_ranges(grounded, tree)
            reach = net_reach(grounded, base_ranges)
        used_pin_defaults = tuple(used)
        clamps = clamps_of(grounded)
        follow = followers(grounded)
    if rated:
        off_cache: dict[str, dict[str, Reach]] = {}
        for ref in rated:
            result = _pin_ratings(ref, grounded, reach, clamps, follow)
            result = _backpower_check(
                ref, grounded, result, base_ranges, clamps, follow, off_cache
            )
            if used_pin_defaults:
                result = _on_defaults(result, used_pin_defaults)
            results.append(result)
    if has_rwm:
        results.extend(_tvs_standoffs(grounded, reach))
    results.extend(_failsafe_states(grounded))
    results.extend(_logic_levels(grounded))
    with collecting() as used:
        stressed = _voltage_ratings(grounded, tree)
    if stressed is not None:
        results.append(_on_defaults(stressed, tuple(used)) if used else stressed)
    return tree, results


def not_checked(design: Design, tree: PowerTree) -> list[str]:
    """The checks Kairo could run on a design that nothing asked for.

    A linear regulator turns its whole drop times its current into heat.
    Kairo checks its junction unasked, at the project's ambient or its own
    default, against the part's ``t_j_max``; it needs the part's
    ``theta_ja`` and ``t_j_max`` for that, which it never fills in. Each
    regulator it could not check is named, with what is missing, so a pass
    does not read as covering it.
    """
    asked = {r.component for r in design.requirements if isinstance(r, MaxJunctionTemp)}
    named: list[str] = []
    for r in tree.regulators:
        if r.kind != "linear" or r.ref in asked or _junction_known(r, design):
            continue
        part = design.components[r.ref]
        missing = [p for p in ("theta_ja", "t_j_max") if part.quantity(p) is None]
        need = (
            f"give {' and '.join(missing)} from its datasheet"
            if missing
            else "state the ambient (policy.ambient)"
        )
        named.append(
            f"{r.ref}'s junction temperature (linear, {r.input_net} to "
            f"{r.output_net}): {need}"
        )
    return named


def _junction_known(regulator: Regulator, design: Design) -> bool:
    """Whether a linear regulator's junction can be checked unasked.

    It needs the part's theta_JA and highest junction temperature, and an
    ambient: the project's, or Kairo's default unless the project uses
    stated figures only.
    """
    part = design.components[regulator.ref]
    return (
        regulator.kind == "linear"
        and part.quantity("theta_ja") is not None
        and part.quantity("t_j_max") is not None
        and (design.policy.ambient is not None or design.policy.margins != "stated")
    )


def _ambient_ratings(design: Design) -> list[RequirementResult]:
    """A failure for each part rated for less than the project's stated ambient.

    A part is specified only up to its rated ambient (``t_a_max``), so a
    board meant to work hotter needs a part of a higher grade. Kairo's own
    default never asks more than the lowest rating (`kairo.defaults.ambient`),
    so only a stated ambient is checked.
    """
    stated = design.policy.ambient
    if stated is None:
        return []
    found: list[RequirementResult] = []
    for ref, part in design.components.items():
        rating = part.quantity("t_a_max")
        if rating is not None and rating.value < stated.value:
            found.append(
                RequirementResult(
                    -1,
                    "ambient_rating",
                    "fail",
                    f"{ref} is rated to {rating.value:g} degC ambient; the board "
                    f"works up to {stated.value:g} degC (policy.ambient)",
                    (f"{ref}: rated below the board's ambient",),
                    (f"Choose a part for {ref} rated to {stated.value:g} degC",),
                    where=Where(ref=ref),
                )
            )
    return found


def _held(
    check: Callable[[], RequirementResult], index: int, kind: str
) -> Callable[[], RequirementResult]:
    """A check that answers unverified where a formula's inputs fall outside it.

    A formula refuses inputs outside the range it holds over (an LDO
    drawing no current, a rail below zero) with a ValueError. Such inputs
    come from the circuit as drawn, most often miswired, so the check is
    neither passed nor allowed to stop every other check: it is
    unverified, with the formula's own reason.
    """

    def run() -> RequirementResult:
        try:
            return check()
        except ValueError as exc:
            return RequirementResult(
                index,
                kind,
                "unverified",
                f"not worked out: {exc}",
                (str(exc),),
                (
                    "Check the wiring of the parts this concerns: a formula was "
                    "given inputs outside the range it holds over",
                ),
            )

    return run


def _rail_span(design: Design, rail: str, given: Given) -> tuple[float, float] | None:
    """The lowest and highest voltage of a rail, or ``None`` if not bounded."""
    net = design.nets[rail]
    if net.min is not None and net.max is not None:
        return net.min.value, net.max.value
    if given.tolerance is not None:
        half = abs(given.number) * (given.tolerance / 100.0)
        return given.number - half, given.number + half
    return None


def _voltage_ratings(grounded: Grounded, tree: PowerTree) -> RequirementResult | None:
    """Each part's stated voltage rating against the rail or rails it sits across.

    Judged for a two-pin part from a rail to ground or between two power
    rails, where Kirchhoff's voltage law fixes the magnitude across it:
    the greatest voltage magnitude in use (from stated ``min``/``max`` or
    the rail's nominal raised by its tolerance) must not pass the
    rating. A part within its rating but over `VOLTAGE_STRESS_SHARE` of
    it passes and is named as running close. A part over the rating at
    nominal fails whatever its tolerance. A part between other nets, or
    on a rail whose bounds are not shown, is named as not checked,
    neither passed nor failed; a surge is the pin ratings' matter, not
    this one's. With no part judged there is no result.
    """
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    ranges = _rail_ranges(grounded, tree)
    failed: list[str] = []
    fine: list[str] = []
    unknown: list[str] = []
    for ref, part in design.components.items():
        rating = part.quantity("v_rating")
        nets = list(dict.fromkeys(pin.net for pin in grounded.pins if pin.ref == ref))
        if rating is None or len(nets) != 2:
            continue
        rails = [net for net in nets if net not in grounds]
        if len(rails) == 1:
            rail = rails[0]
            given = ranges.get(rail)
            if given is None:
                unknown.append(ref)
                continue
            span = _rail_span(design, rail, given)
            nominal = abs(given.number)
            if span is None:
                most: float | None = None
                worst_shown = given.number
            else:
                most = max(abs(span[0]), abs(span[1]))
                worst_shown = span[0] if abs(span[0]) > abs(span[1]) else span[1]
            where_label = f"on {rail}"
            nom_label = f"{given.number:.4g} V"
            worst_label = f"{worst_shown:.4g} V"
        elif len(rails) == 2:
            g0, g1 = ranges.get(rails[0]), ranges.get(rails[1])
            if g0 is None or g1 is None:
                unknown.append(ref)
                continue
            span0 = _rail_span(design, rails[0], g0)
            span1 = _rail_span(design, rails[1], g1)
            nominal = abs(g0.number - g1.number)
            if span0 is None or span1 is None:
                most = None
            else:
                most = max(abs(span0[1] - span1[0]), abs(span1[1] - span0[0]))
            rail = f"{rails[0]} and {rails[1]}"
            where_label = f"across {rail}"
            nom_label = f"{nominal:.4g} V"
            worst_label = f"{most:.4g} V" if most is not None else ""
        else:
            unknown.append(ref)
            continue
        if nominal > rating.value:
            failed.append(
                f"{ref} is rated {rating.value:g} V and sits across {rail}, "
                f"which is {nom_label} at nominal"
            )
        elif most is None:
            unknown.append(ref)
        elif most > rating.value:
            failed.append(
                f"{ref} is rated {rating.value:g} V and sits across {rail}, "
                f"which reaches {worst_label}"
            )
        else:
            # Within its rating, so it passes; one that runs close is
            # named, since how much room a part wants is its maker's to say.
            share = 100 * most / rating.value
            close = (
                f", {share:.0f}% of its rating: check its datasheet's derating"
                if share > VOLTAGE_STRESS_SHARE
                else ""
            )
            fine.append(
                f"{ref} ({rating.value:g} V) {where_label}, at most {most:.4g} V{close}"
            )
    if not failed and not fine:
        return None
    lines = [*failed, *fine]
    if unknown:
        lines.append(
            "not checked, the voltage across them not being shown: "
            + ", ".join(unknown)
        )
    first = (failed or fine)[0].split(" ", 1)[0]
    return RequirementResult(
        -1,
        "voltage_ratings",
        "fail" if failed else "pass",
        "; ".join(lines),
        to_resolve=(
            ("Fit a part rated above its rail's greatest voltage, with margin",)
            if failed
            else ()
        ),
        where=Where(ref=first),
    )


def _rail_ranges(grounded: Grounded, tree: PowerTree) -> dict[str, Given | None]:
    """Each power net's voltage with its tolerance, for the pin checks."""
    design = grounded.design
    made = {regulator.output_net: regulator for regulator in tree.regulators}
    ranges: dict[str, Given | None] = {}
    for net in tree.rails:
        if net in made:
            given, missing, _ = _made_voltage(grounded, tree, made[net])
            ranges[net] = None if missing else given
        else:
            ranges[net] = _rail_voltage(design, tree, net)
    return ranges


def _pin_ratings(
    ref: str,
    grounded: Grounded,
    reach: dict[str, Reach],
    clamps: list[Clamp],
    follow: dict[str, tuple[str, str]],
) -> RequirementResult:
    """Check each rated pin of a part against the range its net can reach.

    A pin that goes past its rating at a value its net is shown to reach
    fails. One that might, by what Kairo can show, is unverified, and so
    is one whose net's range is not known: the result names the net and
    what would settle it.
    """
    design = grounded.design
    part = design.components[ref]
    on = [pin for pin in grounded.pins if pin.ref == ref]
    failed: list[str] = []
    unsure: list[str] = []
    fine: list[str] = []
    resolve: list[str] = []
    for name, rating in part.pin_ratings.items():
        nets = sorted({pin.net for pin in on if pin.pin.name == name})
        if not nets:
            unsure.append(f"{name}: no connected pin of {ref} has that name")
            resolve.append(f"Check the pin name {name!r} against {ref}'s pins")
            continue
        if rating.to is None:
            bases: list[str | None] = [None]
        else:
            bases = list[str | None](
                sorted({pin.net for pin in on if pin.pin.name == rating.to})
            )
            if not bases:
                unsure.append(f"{name}: no connected pin of {ref} is named {rating.to}")
                resolve.append(f"Check the pin name {rating.to!r} against {ref}'s pins")
                continue
        source = rating.source or part.source
        for net in nets:
            for base in bases:
                low, high = _relative(net, base, reach, clamps, follow)
                where = f"{name} on {net}" + (f", from {rating.to}" if base else "")
                verdicts = _judge_pin(where, net, low, high, rating, source)
                for kind, line, fix in verdicts:
                    {"fail": failed, "unsure": unsure, "fine": fine}[kind].append(line)
                    if fix:
                        resolve.append(fix)
    if failed:
        status: Status = "fail"
    elif unsure:
        status = "unverified"
    else:
        status = "pass"
    lines = [*failed, *unsure, *fine]
    held = any("held by" in line for line in lines)
    note = (
        ". A clamp holds a net only at the current its datasheet figure is for"
        if held
        else ""
    )
    return RequirementResult(
        -1,
        "pin_ratings",
        status,
        f"{ref}: " + "; ".join(lines) + note,
        tuple(unsure) if status == "unverified" else (),
        tuple(dict.fromkeys(resolve)),
        where=Where(ref=ref),
    )


def _relative(
    net: str,
    base: str | None,
    reach: dict[str, Reach],
    clamps: list[Clamp],
    follow: dict[str, tuple[str, str]],
) -> tuple[End, End]:
    """The lowest and highest a net can be from a base net (ground if None).

    A clamp straight between the two bounds their difference, and so does
    one between the nets they follow through a resistor that carries
    nothing (`followers`).
    """
    own = reach.get(net)
    if own is None:
        gone = End(None, False, f"{net}'s range is not known")
        return gone, gone
    if base is None or base == net:
        if base == net:
            zero = End(0.0, True, "on the same net")
            return zero, zero
        return own.low, own.high
    other = reach.get(base)
    if other is None:
        gone = End(None, False, f"{base}'s range is not known")
        return gone, gone
    grounded_base = (
        other.low.value == 0.0 and other.high.value == 0.0 and other.low.reached
    )
    low = _difference(own.low, other.high, grounded_base, base)
    high = _difference(own.high, other.low, grounded_base, base)
    ups = _followed(net, follow)
    downs = _followed(base, follow)
    for clamp in clamps:
        for near, via_near in ups:
            for far, via_far in downs:
                if {clamp.anode, clamp.cathode} != {near, far}:
                    continue
                via = ", ".join(r for r in (via_near, via_far) if r)
                note = f", through {via} at rest" if via else ""
                rise, why = clamp.above(near)
                if rise is not None and (high.value is None or rise < high.value):
                    high = End(rise, False, f"held by {why}{note}")
                fall, why = clamp.below(near)
                if fall is not None and (low.value is None or -fall > low.value):
                    low = End(-fall, False, f"held by {why}{note}")
    return low, high


def _followed(net: str, follow: dict[str, tuple[str, str]]) -> list[tuple[str, str]]:
    """A net and the nets it follows through resistors, with the resistors."""
    chain = [(net, "")]
    seen = {net}
    resistors: list[str] = []
    while net in follow and len(chain) < 4:
        net, resistor = follow[net]
        if net in seen:
            break
        seen.add(net)
        resistors.append(resistor)
        chain.append((net, " and ".join(resistors)))
    return chain


def _difference(end: End, base: End, grounded_base: bool, name: str) -> End:
    """One end of a net's range less the opposite end of its base's."""
    if end.value is None:
        return end
    if base.value is None:
        return End(None, False, base.basis)
    if grounded_base:
        return end
    # Two nets that move are not shown to reach their far ends together.
    return End(end.value - base.value, False, f"{end.basis}, against {name}")


def _judge_pin(
    where: str, net: str, low: End, high: End, rating: PinRating, source: str
) -> list[tuple[str, str, str]]:
    """Each side of one pin against its rating: fine, unsure or failed."""
    out: list[tuple[str, str, str]] = []
    sides = ((rating.max, high, "highest", True), (rating.min, low, "lowest", False))
    for limit, end, word, upper in sides:
        if limit is None:
            continue
        rated = f"rated {limit.value:g} V ({source})"
        if end.value is None:
            out.append(
                (
                    "unsure",
                    f"{where}: its {word} is not known ({end.basis}); {rated}",
                    f"State {net}'s range, or a clamp's voltage that holds it",
                )
            )
        elif (end.value <= limit.value) if upper else (end.value >= limit.value):
            out.append(
                (
                    "fine",
                    f"{where}: {word} {end.value:.4g} V ({end.basis}); {rated}",
                    "",
                )
            )
        elif end.reached:
            out.append(
                (
                    "fail",
                    f"{where}: reaches {end.value:.4g} V ({end.basis}); {rated}",
                    f"Clamp or divide {net} so it stays within the rating",
                )
            )
        else:
            out.append(
                (
                    "unsure",
                    f"{where}: may reach {end.value:.4g} V ({end.basis}); {rated}",
                    f"State {net}'s range if it stays lower, or clamp it",
                )
            )
    return out


def _setting(index: int, requirement: Setting) -> RequirementResult:
    """Whether a chip can hold the value a design relies on for a setting."""
    found = settable(
        requirement.value.value,
        requirement.step.value,
        0.0 if requirement.offset is None else requirement.offset.value,
        None if requirement.min is None else requirement.min.value,
        None if requirement.max is None else requirement.max.value,
    )
    unit = requirement.value.unit
    name = f"{requirement.component} {requirement.name}"

    def shown(value: float | None) -> str:
        return "none" if value is None else f"{value:.6g} {unit}".rstrip()

    if found.exact and found.in_range:
        return RequirementResult(
            index,
            requirement.type,
            "pass",
            f"{name}: {shown(requirement.value.value)} is step {found.code} "
            f"({requirement.source})",
            where=Where(ref=requirement.component),
        )
    reasons: list[str] = []
    if not found.in_range:
        reasons.append(
            f"{shown(requirement.value.value)} is outside the range the chip "
            f"accepts, {shown(found.low)} to {shown(found.high)}"
        )
    if not found.exact:
        reasons.append(
            f"{shown(requirement.value.value)} is not a whole step of "
            f"{shown(requirement.step.value)}; the nearest the chip holds are "
            f"{shown(found.below)} and {shown(found.above)}"
        )
    return RequirementResult(
        index,
        requirement.type,
        "fail",
        f"{name}: " + "; ".join(reasons) + f" ({requirement.source})",
        to_resolve=(
            f"Choose a value for {name} the chip can hold, and check what "
            "depends on it",
        ),
        where=Where(ref=requirement.component),
    )


def _on_defaults(result: RequirementResult, used: tuple[str, ...]) -> RequirementResult:
    """Mark a result as resting on Kairo's default margins, and say what follows.

    A pass on defaults holds for any ordinary part, since the defaults
    are wide. A fail on defaults may be the default's doing: the real
    figure may be tighter, so the result asks for it.
    """
    summary = f"{result.summary}. On Kairo's default margins: {'; '.join(used)}"
    resolve = result.to_resolve
    if result.status == "fail":
        resolve = (
            *resolve,
            "This fails on Kairo's default margins, which are wide. State the "
            f"real figures ({', '.join(line.split(':')[0] for line in used)}) and "
            "check again",
        )
    return dataclasses.replace(
        result, summary=summary, to_resolve=resolve, on_defaults=used
    )


def _given(
    name: str,
    value: float,
    unit: str,
    *,
    ref: str | None = None,
    origin: str = "",
    tolerance: float | None = None,
    source: str = "missing",
) -> Given:
    return Given(name, Quantity(value, unit), origin, ref, tolerance, source)


def _rail_voltage(design: Design, tree: PowerTree, net: str) -> Given:
    """A rail's voltage, with the tolerance of the regulator that makes it."""
    rail = tree.rails[net]
    tolerance = None
    source = "missing"
    if rail.source is not None:
        part = design.components[rail.source]
        # A regulator set by a reference and a divider has the range
        # those give, which the checks that need it work out.
        fixed = part.quantity("v_ref") is None or part.quantity("v_out") is not None
        stated = (
            part_spread(design, part, "v_out_tolerance")
            if fixed or part.quantity("v_out_tolerance") is not None
            else None
        )
        if stated is not None:
            tolerance, source = stated.value, stated.source
    else:
        given = net_spread(design, net)
        if given is not None:
            tolerance, source = given.value, given.source
    return _given(
        f"V({net})",
        rail.voltage,
        "V",
        ref=rail.source,
        origin=f"net {net}",
        tolerance=tolerance,
        source=source,
    )


@dataclass(frozen=True, slots=True)
class _RailCurrent:
    """A rail's current as an input to a check of a maximum.

    Attributes:
        given: The current. With only stated loads it is their sum; with
            branches as well it is the most the rail can draw.
        is_bound: True if the value is the sum of each branch's own
            greatest current, which need not be reached together with
            the other inputs' worst values.
        missing: What kept the most from being worked out, a line each.
        resolve: What to supply, a line each.
    """

    given: Given
    is_bound: bool = False
    missing: tuple[str, ...] = ()
    resolve: tuple[str, ...] = ()


def _load_current(
    design: Design,
    tree: PowerTree,
    net: str,
    grounded: Grounded | None = None,
    floor: float | None = None,
) -> _RailCurrent:
    """The most a rail draws, for a check that rises with its current.

    Loads the design states are taken as maxima. A resistor to ground
    draws most at the rail's highest voltage and its own lowest
    resistance, and one through a diode at the diode's lowest forward
    voltage as well (``I = (V - Vf) / R``, Ohm's law), each end taken
    from a stated tolerance. A part's supply current or a regulator's
    own current counts as its most only if the design marks the
    stated value as the datasheet's maximum (``limits``): a typical
    figure is not a bound. A linear regulator passes on what its output
    rail draws, so that rail's own most is worked out the same way and
    added. A switching regulator draws most with its output rail at its
    highest voltage and greatest current, its input at its lowest and
    its efficiency at its least (``Iin = Vout * Iout / (efficiency *
    Vin)``, conservation of power), and its efficiency counts as a
    least only if the design marks it ``min`` under ``limits``. With a
    ``floor``, the rail is taken to fall that far, as it does while it
    holds up with no supply, and a switching regulator is taken at the
    floor, where it draws most. A
    branch whose tolerance is missing, or any other kind of
    draw, leaves the most unknown: the current then carries no
    tolerance and what depends on it stays unverified.
    """
    rail = tree.rails[net]
    if not rail.unknown and all(draw.kind == "load" for draw in rail.draws):
        return _RailCurrent(
            _given(
                "Iout",
                rail.current,
                "A",
                origin="power tree",
                tolerance=0.0,
                source="loads as the design states them, taken as maxima",
            )
        )
    volts = _rail_voltage(design, tree, net)
    maker = tree.regulator(tree.rails[net].source or "")
    if grounded is not None and maker is not None and volts.tolerance is None:
        # A rail set by a reference and a divider has the range they give.
        volts, _, _ = _made_voltage(grounded, tree, maker)
    led = CATALOGUE["led_current"]
    most = 0.0
    # A draw the tree could not work out at all (a regulator with no
    # efficiency, a part with no stated current) has no greatest value
    # either, whatever the rest come to.
    missing: list[str] = list(dict.fromkeys(u.why for u in rail.unknown))
    resolve: list[str] = list(dict.fromkeys(u.resolve for u in rail.unknown))
    for draw in rail.draws:
        if draw.kind == "load":
            most += draw.current
            continue
        if draw.kind in ("supply", "quiescent"):
            name = "i_supply" if draw.kind == "supply" else "i_q"
            owner = draw.refs[0]
            if design.components[owner].limit_side(name) == "max":
                most += draw.current
            else:
                missing.append(
                    f"{draw.what}: {owner}'s stated {name} is not marked as "
                    "a maximum, so it may be a typical figure"
                )
                resolve.append(
                    f"If {owner}'s {name} is its datasheet maximum, list it "
                    "under limits as max; if not, give the maximum"
                )
            continue
        if draw.kind == "divider":
            upper, lower = draw.refs
            gaps = len(missing)
            if volts.tolerance is None:
                missing.append(f"{net}: no tolerance on its voltage")
                resolve.append(
                    f"Give the output tolerance of the regulator that makes "
                    f"{net}, or the net's own tolerance if it comes from outside"
                )
            ranges: dict[str, tuple[float, float]] = {}
            values: dict[str, float] = {"v": volts.number}
            for key, resistor in (("r1", upper), ("r2", lower)):
                ohms = resistance(design, resistor)
                spread = part_spread(design, design.components[resistor], "tolerance")
                assert ohms is not None
                values[key] = ohms.value
                if spread is None:
                    missing.append(f"{resistor}: no tolerance")
                    resolve.append(f"Give {resistor}'s tolerance")
                else:
                    ranges[key] = _span(ohms.value, spread.value)
            if len(missing) == gaps:
                assert volts.tolerance is not None
                ranges["v"] = _span(volts.number, volts.tolerance)
                series = CATALOGUE["series_resistors_current"]
                most += worst_case(
                    series.formula, values, ranges, series.directions
                ).maximum
            continue
        if draw.kind == "passed_on":
            fed = _load_current(design, tree, draw.through, grounded)
            if fed.missing:
                missing += [
                    f"{draw.through}, fed through {draw.refs[0]}: {line}"
                    for line in fed.missing
                ]
                resolve += list(fed.resolve)
            else:
                most += fed.given.value.value
            continue
        if draw.kind == "switched":
            found = _switched_most(design, tree, net, draw, volts, grounded, floor)
            if isinstance(found, tuple):
                missing += found[0]
                resolve += found[1]
            else:
                most += found
            continue
        if draw.kind not in ("resistor", "indicator"):
            missing.append(f"{draw.what}: its greatest value is not worked out")
            resolve.append(
                f"Simulate the worst case of {net}'s current, or state it as a load"
            )
            continue
        resistor = draw.refs[0]
        ohms = resistance(design, resistor)
        spread = part_spread(design, design.components[resistor], "tolerance")
        assert ohms is not None
        gaps = len(missing)
        if volts.tolerance is None:
            missing.append(f"{net}: no tolerance on its voltage")
            resolve.append(
                f"Give the output tolerance of the regulator that makes {net}, or "
                "the net's own tolerance if it comes from outside"
            )
        if spread is None:
            missing.append(f"{resistor}: no tolerance")
            resolve.append(f"Give {resistor}'s tolerance")
        forward = 0.0
        forward_spread = 0.0
        if draw.kind == "indicator":
            diode = design.components[draw.refs[1]]
            stated = diode.quantity("v_f")
            assert stated is not None
            forward = stated.value
            given_spread = part_spread(design, diode, "v_f_tolerance")
            if given_spread is None:
                missing.append(f"{draw.refs[1]}: no tolerance on its forward voltage")
                resolve.append(
                    f"Give {draw.refs[1]}'s forward voltage tolerance (v_f_tolerance)"
                )
            else:
                forward_spread = given_spread.value
        if len(missing) > gaps:
            continue
        assert volts.tolerance is not None and spread is not None
        ranges = {
            "v_supply": _span(volts.number, volts.tolerance),
            "v_f": _span(forward, forward_spread),
            "r": _span(ohms.value, spread.value),
        }
        if ranges["v_supply"][0] <= ranges["v_f"][1]:
            missing.append(
                f"{draw.what}: over the tolerances {net} can be below the diode's "
                "forward voltage, where the branch's formula does not hold"
            )
            resolve.append(f"Simulate the worst case of {net}'s current")
            continue
        nominal = {"v_supply": volts.number, "v_f": forward, "r": ohms.value}
        most += worst_case(led.formula, nominal, ranges, led.directions).maximum
    if missing:
        return _RailCurrent(
            _given("Iout", rail.current, "A", origin="power tree"),
            missing=tuple(missing),
            resolve=tuple(resolve),
        )
    return _RailCurrent(
        _given(
            "Iout",
            most,
            "A",
            origin="power tree: the most the rail draws over the stated tolerances",
            tolerance=0.0,
            source="stated loads as maxima, and each branch at its own worst case",
        ),
        is_bound=True,
    )


def _switched_most(
    design: Design,
    tree: PowerTree,
    net: str,
    draw: Draw,
    volts: Given,
    grounded: Grounded | None,
    floor: float | None = None,
) -> float | tuple[list[str], list[str]]:
    """The most a switching regulator draws from its input rail.

    With a ``floor``, the input is taken there, its lowest while the rail
    holds up with no supply, in place of the low end of its tolerance.

    Returns:
        The current in amps, or what is missing and how to supply it.
    """
    ref = draw.refs[0]
    part = design.components[ref]
    missing: list[str] = []
    resolve: list[str] = []
    fed = _load_current(design, tree, draw.through, grounded)
    if fed.missing:
        missing += [
            f"{draw.through}, fed through {ref}: {line}" for line in fed.missing
        ]
        resolve += list(fed.resolve)
    efficiency = part.quantity("efficiency")
    if efficiency is None or part.limit_side("efficiency") != "min":
        missing.append(
            f"{ref}: its stated efficiency is not marked as a least, so it may "
            "be a typical figure"
        )
        resolve.append(
            f"Give the least efficiency {ref} reaches at this load and input, and "
            "list efficiency under limits as min"
        )
    out = _rail_voltage(design, tree, draw.through)
    maker = tree.regulator(ref)
    if grounded is not None and maker is not None and out.tolerance is None:
        out, _, _ = _made_voltage(grounded, tree, maker)
    if out.tolerance is None:
        missing.append(f"{draw.through}: no tolerance on its voltage")
        resolve.append(f"Give {ref}'s output tolerance (v_out_tolerance)")
    if volts.tolerance is None and floor is None:
        missing.append(f"{net}: no tolerance on its voltage")
        resolve.append(
            f"Give the tolerance of {net}: the net's own if it comes from outside, "
            "or the output tolerance of the regulator that makes it"
        )
    if missing:
        return missing, resolve
    assert efficiency is not None and out.tolerance is not None
    if floor is not None:
        lowest = (floor, floor)
    else:
        assert volts.tolerance is not None
        lowest = _span(volts.number, volts.tolerance)
    formula = CATALOGUE["switcher_input_current"]
    share = efficiency.value / 100.0
    most_out = fed.given.value.value
    return worst_case(
        formula.formula,
        {
            "v_out": out.number,
            "i_out": most_out,
            "efficiency": share,
            "v_in": volts.number,
        },
        {
            "v_out": _span(out.number, out.tolerance),
            "i_out": (most_out, most_out),
            "efficiency": (share, share),
            "v_in": lowest,
        },
        formula.directions,
    ).maximum


def greatest_rail_current(grounded: Grounded, net: str) -> float | None:
    """The most a rail draws over the stated tolerances, by the calculations.

    This is the number a requirement on the rail is checked with, given
    to the simulation so the two can be compared at the same corner.

    Args:
        grounded: The design with its pins resolved.
        net: The rail.

    Returns:
        The current in amps, or ``None`` if the net is not a rail, draws
        only stated loads (which no tolerance moves), or has a branch
        whose greatest current the calculations do not work out.
    """
    tree = build_tree(grounded)
    rail = tree.rails.get(net)
    if rail is None or all(draw.kind == "load" for draw in rail.draws):
        return None
    # A regulator's stand-in in simulation does not vary its output, so
    # what passes through one cannot be compared at a corner.
    if any(draw.kind not in ("load", "resistor", "indicator") for draw in rail.draws):
        return None
    found = _load_current(grounded.design, tree, net)
    if found.missing or not found.is_bound:
        return None
    return found.given.value.value


def _span(value: float, percent: float) -> tuple[float, float]:
    """The range a tolerance in percent gives a positive value."""
    return (value * (1.0 - percent / 100.0), value * (1.0 + percent / 100.0))


def _limit_or_plain(
    part: Component, name: str, label: str, value: float, unit: str, ref: str
) -> Given:
    """A part's parameter as an input to a check that needs its maximum.

    It carries no tolerance only if the design states it as the
    datasheet's maximum. A stated minimum, or a limit whose side is not
    stated, is no bound on the side this check needs.
    """
    if part.limit_side(name) == "max":
        return _given(
            label,
            value,
            unit,
            ref=ref,
            tolerance=0.0,
            source=f"{part.source} (a limit, so no further tolerance)",
        )
    return _given(label, value, unit, ref=ref)


def _limit_gaps(
    part: Component, names: dict[str, str], ref: str
) -> tuple[list[str], list[str]]:
    """Why stated limits do not serve a check that needs maxima, and the cure.

    Args:
        part: The part.
        names: Each parameter the check takes a maximum of, with its label.
        ref: The part's reference.

    Returns:
        One reason and one thing to do for each limit that is a minimum
        or does not say which side it is.
    """
    missing: list[str] = []
    resolve: list[str] = []
    for name, label in names.items():
        side = part.limit_side(name)
        if side == "min":
            missing.append(
                f"{ref}: {label} is stated as its minimum; this check needs its maximum"
            )
            resolve.append(f"Give {ref}'s maximum {name} from its datasheet")
        elif side == "unstated":
            missing.append(
                f"{ref}: {label} is marked as a limit, and the design does not say "
                "whether it is the maximum or the minimum"
            )
            resolve.append(
                f'Write {ref}\'s limits as a mapping, for example {{"{name}": "max"}}'
            )
    return missing, resolve


def _unverified(
    index: int,
    kind: str,
    summary: str,
    missing: list[str],
    resolve: list[str],
    where: Where,
) -> RequirementResult:
    return RequirementResult(
        index, kind, "unverified", summary, tuple(missing), tuple(resolve), (), where
    )


def _from_result(result: CalcResult) -> tuple[list[str], list[str]]:
    return list(result.accuracy.unverified_because), list(result.accuracy.to_resolve)


def _junction(
    index: int, requirement: MaxJunctionTemp, design: Design, tree: PowerTree
) -> RequirementResult:
    ref = requirement.component
    where = Where(ref=ref)
    kind = requirement.type
    regulator = tree.regulator(ref)
    part = design.components[ref]
    if regulator is None or regulator.kind != "linear":
        return _unverified(
            index,
            kind,
            f"{ref} is not a linear regulator Kairo can work out the dissipation of",
            [f"{ref}: not marked as a linear regulator between two power nets"],
            [f"Set {ref}'s regulator parameter to linear, or state its dissipation"],
            where,
        )
    out = tree.rails[regulator.output_net]
    theta = part.quantity("theta_ja")
    if theta is None:
        return _unverified(
            index,
            kind,
            f"{ref}'s junction temperature cannot be computed",
            [f"{ref}: no theta_ja"],
            [f"Give {ref}'s theta_ja from its datasheet, with the page"],
            where,
        )
    if requirement.ambient is not None:
        at, at_source = requirement.ambient.value, "the requirement"
    else:
        found = ambient(design)
        if found is None:
            return _unverified(
                index,
                kind,
                f"{ref}'s junction temperature needs an ambient",
                [f"{ref}: the design states no ambient and uses stated figures only"],
                ["State the ambient in the requirement or in policy.ambient"],
                where,
            )
        at, at_source = found.value, found.source
    if requirement.limit is not None:
        limit = requirement.limit.value
    else:
        rating = part.quantity("t_j_max")
        if rating is None:
            return _unverified(
                index,
                kind,
                f"{ref}'s junction temperature has no limit to meet",
                [f"{ref}: no t_j_max"],
                [f"Give {ref}'s t_j_max from its datasheet, with the page"],
                where,
            )
        limit = rating.value
    quiescent = part.quantity("i_q")
    current = _load_current(design, tree, regulator.output_net)
    inputs = {
        "v_in": _rail_voltage(design, tree, regulator.input_net),
        "v_out": _rail_voltage(design, tree, regulator.output_net),
        "i_out": current.given,
        "i_q": _given(
            "Iq",
            0.0,
            "A",
            ref=ref,
            origin="not given; its term is left out, so the result is a lower bound",
        ),
        "theta_ja": _given("theta_JA", theta.value, "degC/W", ref=ref),
        "t_ambient": _given(
            "TA", at, "degC", origin=at_source, tolerance=0.0, source=at_source
        ),
    }
    if quiescent is not None:
        inputs["i_q"] = _limit_or_plain(part, "i_q", "Iq", quiescent.value, "A", ref)
    inputs["theta_ja"] = _limit_or_plain(
        part, "theta_ja", "theta_JA", theta.value, "degC/W", ref
    )
    # A datasheet gives theta_JA as a typical figure on the JEDEC test
    # board, never as a limit. A project may say how far above it to
    # reckon; Kairo chooses no margin of its own.
    margin = design.policy.theta_ja_margin
    by_policy = margin is not None and part.limit_side("theta_ja") != "max"
    policy_note = ""
    if margin is not None and by_policy:
        inputs["theta_ja"] = _given(
            "theta_JA",
            theta.value,
            "degC/W",
            ref=ref,
            tolerance=margin.value,
            source=(
                "the project's thermal policy: the datasheet's theta_JA, a typical "
                f"value, with a margin of {margin.value:g}%"
            ),
        )
        policy_note = (
            f"; theta_JA is the datasheet's typical value plus {margin.value:g}% by "
            "the project's thermal policy, not a limit"
        )
    if inputs["i_out"].number <= 0:
        net = regulator.output_net
        return _unverified(
            index,
            kind,
            f"{ref}'s junction temperature needs what {net} supplies",
            [f"{net}: no load current is stated"],
            [f"State what {net} supplies under loads: its net and current"],
            where,
        )
    result = calculate("ldo_junction_temperature", inputs)
    assert result.value is not None
    value = result.value.value
    if current.is_bound:
        # The value at nominal uses the rail's nominal current, not the
        # most it can draw.
        at_nominal = calculate(
            "ldo_junction_temperature",
            {**inputs, "i_out": _given("Iout", out.current, "A", origin="power tree")},
        )
        assert at_nominal.value is not None
        value = at_nominal.value.value
    lower_bound = quiescent is None or out.is_bound
    shown = f"{'at least ' if lower_bound else ''}{value:.1f} degC"
    if value > limit:
        # Even with the unknown terms left out, the limit is broken; they
        # can only add to it.
        return RequirementResult(
            index,
            kind,
            "fail",
            f"{ref}'s junction is {shown} at {at:g} degC "
            f"ambient; the limit is {limit:g} degC",
            results=(result,),
            where=where,
        )
    missing, resolve = _from_result(result)
    needed = {"i_q": "Iq"} if by_policy else {"i_q": "Iq", "theta_ja": "theta_JA"}
    gaps, cures = _limit_gaps(part, needed, ref)
    missing += gaps
    resolve += cures
    missing += current.missing
    resolve += current.resolve
    if quiescent is None:
        missing.insert(
            0,
            f"{ref}: no Iq; the omitted term Vin*Iq is not negative, so "
            f"{value:.1f} degC is a lower bound",
        )
        resolve.insert(
            0, f"Give {ref}'s quiescent current (i_q) from its datasheet, with the page"
        )
    for unknown in out.unknown:
        missing.append(f"{unknown.ref}: {unknown.why}")
        resolve.append(unknown.resolve)
    if missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{ref}'s junction is {shown}; a lower bound cannot show the "
            f"{limit:g} degC limit is respected"
            if lower_bound
            else f"{ref}'s junction is {shown} at nominal; the worst case is not "
            "established",
            tuple(missing),
            tuple(resolve),
            (result,),
            where,
        )
    status = check_limit(result, limit, "at most")
    assert result.case is not None
    if current.is_bound and status == "fail":
        # The rail's greatest current and the regulator's greatest drop
        # happen at opposite ends of the output voltage, so this figure
        # is above the true worst case and does not show a failure.
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{ref}'s junction is {value:.1f} degC at nominal and no more than "
            f"{result.case.maximum:.1f} degC over the tolerances, a bound that is "
            f"not reached; the limit is {limit:g} degC and lies between",
            (f"{ref}: the worst case is bounded, not found",),
            (f"Simulate {ref}'s dissipation at the worst case",),
            (result,),
            where,
        )
    return RequirementResult(
        index,
        kind,
        status,
        f"{ref}'s junction is {value:.1f} degC at nominal and at most "
        f"{result.case.maximum:.1f} degC over the tolerances; the limit is "
        f"{limit:g} degC{policy_note}",
        results=(result,),
        where=where,
    )


def _regulator_headroom_failure(
    index: int,
    kind: str,
    grounded: Grounded,
    tree: PowerTree,
    ref: str,
    net: str,
    out_nom: float,
    out_low: float | None = None,
    out_high: float | None = None,
) -> RequirementResult | None:
    """A regulator that cannot make its rail from its input, judged at once.

    A switcher must step the right way. A linear regulator must have its
    dropout to spare between its input at its lowest and its output at
    its highest; where its dropout is not given, the headroom is not shown
    and the rail is unverified, unless the input is no higher than the
    output, which no dropout could save.
    """
    regulator = tree.regulator(ref)
    if (
        regulator is None
        or regulator.output_net != net
        or regulator.kind not in ("switching", "linear")
    ):
        return None
    design = grounded.design
    with stated_only():
        in_given = _rail_voltage(design, tree, regulator.input_net)
        in_span = _rail_span(design, regulator.input_net, in_given)
    in_low = in_span[0] if in_span is not None else in_given.number
    in_high = in_span[1] if in_span is not None else in_given.number
    where = Where(ref=ref, net=net)
    if regulator.kind == "switching" and regulator.topology == "buck":
        target_high = out_high if out_high is not None else out_nom
        if in_given.number <= out_nom or in_low <= target_high:
            return RequirementResult(
                index,
                kind,
                "fail",
                f"{ref} is a buck regulator fed from {regulator.input_net} "
                f"({in_low:.4g} V lowest), which cannot step up to {net} "
                f"({target_high:.4g} V)",
                to_resolve=(
                    f"Use a boost stage, or raise {regulator.input_net} above "
                    f"{target_high:.4g} V",
                ),
                where=where,
            )
    elif regulator.kind == "switching" and regulator.topology == "boost":
        target_low = out_low if out_low is not None else out_nom
        if out_nom <= in_given.number or target_low <= in_high:
            return RequirementResult(
                index,
                kind,
                "fail",
                f"{ref} is a boost regulator fed from {regulator.input_net} "
                f"({in_high:.4g} V highest), which cannot step down to {net} "
                f"({target_low:.4g} V)",
                to_resolve=(
                    f"Use a buck stage, or lower {regulator.input_net} below "
                    f"{target_low:.4g} V",
                ),
                where=where,
            )
    elif regulator.kind == "linear":
        return _dropout_failure(
            index, kind, design, regulator, net, in_low, out_nom, out_high, where
        )
    return None


def _output_mismatch(
    regulator: Regulator, design: Design, tree: PowerTree
) -> RequirementResult | None:
    """A fixed regulator whose stated output cannot be its net's voltage.

    The rail's voltage comes from the net, and every check of the rail
    reads it there; a regulator stating another output (a 5 V part on a
    net declared 3.3 V) makes a rail no check sees. The regulator's range
    is its `v_out` over its `v_out_tolerance` (or Kairo's default); the
    net's is its stated `min` and `max`, or its voltage over its own
    tolerance, or the voltage alone. Only ranges that do not meet fail:
    a failure, not a doubt, is reported unasked.
    """
    part = design.components[regulator.ref]
    stated = part.quantity("v_out")
    net = regulator.output_net
    if stated is None or net not in tree.rails:
        return None
    spread = part_spread(design, part, "v_out_tolerance")
    share = (spread.value if spread is not None else 0.0) / 100.0
    v_out = stated.value
    low, high = sorted((v_out * (1 - share), v_out * (1 + share)))
    nominal = tree.rails[net].voltage
    declared = design.nets[net]
    if declared.min is not None and declared.max is not None:
        net_low, net_high = declared.min.value, declared.max.value
    else:
        given = net_spread(design, net)
        half = abs(nominal) * (given.value / 100.0) if given is not None else 0.0
        net_low, net_high = nominal - half, nominal + half
    if high < net_low - 1e-9 or low > net_high + 1e-9:
        return RequirementResult(
            -1,
            "regulator_output",
            "fail",
            f"{regulator.ref} states an output of {v_out:g} V ({low:.4g} to "
            f"{high:.4g} V) but its net {net} is {nominal:g} V ({net_low:.4g} to "
            f"{net_high:.4g} V); every check of {net} reads the net's voltage",
            (f"{regulator.ref}: v_out {v_out:g} V against {net} at {nominal:g} V",),
            (
                f"Choose the regulator that makes {net}'s voltage, or correct "
                f"{net}'s voltage or {regulator.ref}'s v_out",
            ),
            where=Where(ref=regulator.ref),
        )
    return None


def _unasked_headroom(
    regulator: Regulator, grounded: Grounded, tree: PowerTree
) -> RequirementResult | None:
    """A regulator that cannot make its rail at all, asked about or not.

    A buck fed from below its output, a boost from above it, a linear
    regulator with less than its dropout to spare (`_regulator_headroom_failure`,
    on the rails' stated voltages): such a rail is wrong whatever was
    asked, most often from a regulator wired backwards. Only a failure is
    returned, so a design that asks nothing about its rails gains no
    unverified result from it.
    """
    design = grounded.design
    net = regulator.output_net
    if net not in tree.rails or regulator.input_net not in tree.rails:
        return None
    with stated_only():
        out = _rail_voltage(design, tree, net)
        span = _rail_span(design, net, out)
    found = _regulator_headroom_failure(
        -1,
        "regulator_headroom",
        grounded,
        tree,
        regulator.ref,
        net,
        out.number,
        span[0] if span is not None else None,
        span[1] if span is not None else None,
    )
    return found if found is not None and found.status == "fail" else None


def _dropout_failure(
    index: int,
    kind: str,
    design: Design,
    regulator: Regulator,
    net: str,
    in_low: float,
    out_nom: float,
    out_high: float | None,
    where: Where,
) -> RequirementResult | None:
    """A linear regulator's headroom: its input at its lowest less its dropout.

    The output can be no higher than the input less the dropout (the
    dropout voltage's definition, as in the LM317 datasheet SLVS044Z's
    electrical characteristics), so the rail's highest must lie below it.
    """
    ref = regulator.ref
    if out_nom <= 0:
        # A negative regulator's headroom runs the other way; not judged here.
        return None
    target = out_high if out_high is not None else out_nom
    dropout = design.components[ref].quantity("v_dropout")
    if dropout is None:
        if in_low <= target:
            return RequirementResult(
                index,
                kind,
                "fail",
                f"{ref} is a linear regulator fed from {regulator.input_net} "
                f"({in_low:.4g} V lowest), no higher than {net} ({target:.4g} V)",
                to_resolve=(f"Feed {ref} from a rail above {target:.4g} V",),
                where=where,
            )
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{ref}'s dropout is not given, so whether {regulator.input_net} "
            f"({in_low:.4g} V lowest) leaves it room to make {net} "
            f"({target:.4g} V) is not shown",
            (f"{ref}: no dropout voltage (v_dropout)",),
            (f"Give {ref}'s largest dropout voltage (v_dropout) from its datasheet",),
            where=where,
        )
    if in_low - dropout.value < target:
        return RequirementResult(
            index,
            kind,
            "fail",
            f"{ref} needs {dropout.value:.4g} V above {net} ({target:.4g} V "
            f"highest) and {regulator.input_net} gives {in_low - target:.4g} V "
            f"at its lowest ({in_low:.4g} V)",
            to_resolve=(
                f"Raise {regulator.input_net} above {target + dropout.value:.4g} V, "
                f"or use a regulator with less dropout",
            ),
            where=where,
        )
    return None


def _rail(
    index: int, requirement: RailVoltage, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    design = grounded.design
    net = requirement.net
    where = Where(net=net)
    kind = requirement.type
    rail = tree.rails.get(net)
    if rail is None or rail.source is None:
        return _unverified(
            index,
            kind,
            f"nothing in the design sets {net}'s voltage",
            [f"{net}: no regulator makes this rail"],
            [f"Say what sets {net}, with its output voltage and tolerance"],
            where,
        )
    ref = rail.source
    part = design.components[ref]
    if part.quantity("v_out") is None and part.quantity("v_ref") is not None:
        if part.params.get("regulator") == "switching":
            return _switched_rail(index, requirement, grounded, tree, ref)
        return _adjustable(index, requirement, grounded, tree, ref)
    output, spread = (
        part.quantity("v_out"),
        part_spread(design, part, "v_out_tolerance"),
    )
    if output is not None:
        out_high = (
            output.value * (1 + spread.value / 100) if spread is not None else None
        )
        out_low = (
            output.value * (1 - spread.value / 100) if spread is not None else None
        )
        impossible = _regulator_headroom_failure(
            index,
            kind,
            grounded,
            tree,
            ref,
            net,
            output.value,
            out_low,
            out_high,
        )
        if impossible is not None:
            return impossible
    else:
        impossible = _regulator_headroom_failure(
            index, kind, grounded, tree, ref, net, requirement.nominal.value
        )
        if impossible is not None:
            return impossible
    missing: list[str] = []
    resolve: list[str] = []
    if output is None:
        missing.append(f"{ref}: no Vout")
        resolve.append(f"Give {ref}'s output voltage (v_out) from its datasheet")
    if spread is None:
        missing.append(f"{ref}: no tolerance on Vout")
        resolve.append(
            f"Give {ref}'s output voltage tolerance (v_out_tolerance) from its "
            "datasheet, with the page"
        )
    if output is None or spread is None:
        return _unverified(
            index, kind, f"{net}'s range is not known", missing, resolve, where
        )
    low = output.value * (1 - spread.value / 100)
    high = output.value * (1 + spread.value / 100)
    allowed_low = requirement.nominal.value * (1 - requirement.tolerance.value / 100)
    allowed_high = requirement.nominal.value * (1 + requirement.tolerance.value / 100)
    ok = allowed_low <= low and high <= allowed_high
    return RequirementResult(
        index,
        kind,
        "pass" if ok else "fail",
        f"{net} is {low:.4g} V to {high:.4g} V ({ref}: {output.value:g} V "
        f"+/-{spread.value:g}%); allowed is {allowed_low:.4g} V to "
        f"{allowed_high:.4g} V",
        where=where,
    )


def _attenuation(
    index: int, requirement: MinAttenuation, grounded: Grounded
) -> RequirementResult:
    """Judge the loss of a first-order RC low-pass at a frequency.

    The filter is one resistor from the input net to the output net and
    one capacitor from the output net to ground, with nothing else on
    the output but connectors. The loss is least with the resistor and
    the capacitor at the bottom of their tolerances, so those decide.
    The output is taken as unloaded: a resistance or capacitance hung on
    it only adds loss (with a load RL the gain is a/sqrt(1 + (a x)^2),
    a = RL/(R + RL) < 1 and x = 2 pi f R C, which is never above
    1/sqrt(1 + x^2)).

    A ceramic capacitor that loses capacitance with bias and temperature
    (any class II dielectric) would lose attenuation with it, by an
    amount this check does not work out, so it is ``unverified``.
    """
    design = grounded.design
    kind = requirement.type
    where = Where(net=requirement.output)
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    nets_of: dict[str, list[str]] = {}
    for pin in grounded.pins:
        nets_of.setdefault(pin.ref, []).append(pin.net)

    def passive(ref: str) -> str:
        part = design.components[ref]
        return (passive_kind(part.lib_id, part.params) or ("", ""))[0]

    on_output = sorted({pin.ref for pin in grounded.net_pins(requirement.output)})
    resistors = [
        ref
        for ref in on_output
        if passive(ref) == "R"
        and sorted(nets_of[ref]) == sorted((requirement.input, requirement.output))
    ]
    capacitors = [
        ref
        for ref in on_output
        if passive(ref) == "C"
        and len(nets_of[ref]) == 2
        and any(net in grounds for net in nets_of[ref])
    ]
    others = [
        ref
        for ref in on_output
        if ref not in resistors
        and ref not in capacitors
        and not is_terminal(
            design.components[ref].lib_id, design.components[ref].params
        )
    ]
    if len(resistors) != 1 or len(capacitors) != 1 or others:
        found = (
            f"{len(resistors)} resistor(s) from {requirement.input} to "
            f"{requirement.output}, {len(capacitors)} capacitor(s) from "
            f"{requirement.output} to ground"
            + (f", and {', '.join(others)} also on the output" if others else "")
        )
        return _unverified(
            index,
            kind,
            f"{requirement.output} is not the output of a first-order RC low-pass "
            "Kairo can work out",
            [f"{requirement.output}: found {found}"],
            ["Simulate the filter with an ac analysis for its loss"],
            where,
        )
    resistor, capacitor = resistors[0], capacitors[0]
    ohms = resistance(design, resistor)
    part = design.components[capacitor]
    missing: list[str] = []
    resolve: list[str] = []
    try:
        farads = parse_quantity(part.value or "", "F", bare=True)
    except ValueError:
        farads = None
    if ohms is None:
        missing.append(f"{resistor}: no resistance in its value")
        resolve.append(f"Give {resistor} a value such as 1k")
    if farads is None:
        missing.append(f"{capacitor}: no capacitance in its value")
        resolve.append(f"Give {capacitor} a value such as 100nF")
    dielectric = str(part.params.get("dielectric", "")).upper()
    if dielectric not in BIAS_FREE and dielectric not in STABLE_KINDS:
        missing.append(
            f"{capacitor}: its dielectric is "
            f"{dielectric or 'not given'}, and how much capacitance it keeps in "
            "use is not worked out for this check"
        )
        resolve.append(
            f"Use a C0G capacitor for {capacitor} and say so, or simulate the "
            "filter with the capacitance it keeps"
        )
    if ohms is None or farads is None or missing:
        return _unverified(
            index,
            kind,
            f"the loss at {requirement.frequency.value:g} Hz cannot be established",
            missing,
            resolve,
            where,
        )
    r_tolerance = part_spread(design, design.components[resistor], "tolerance")
    c_tolerance = part_spread(design, part, "tolerance")
    result = calculate(
        "rc_lowpass_attenuation",
        {
            "f": _given(
                "f",
                requirement.frequency.value,
                "Hz",
                origin="the requirement",
                tolerance=0.0,
                source="the requirement",
            ),
            "r": _given(
                "R",
                ohms.value,
                "ohm",
                ref=resistor,
                tolerance=None if r_tolerance is None else r_tolerance.value,
                source=r_tolerance.source if r_tolerance else "missing",
            ),
            "c": _given(
                "C",
                farads.value,
                "F",
                ref=capacitor,
                tolerance=None if c_tolerance is None else c_tolerance.value,
                source=c_tolerance.source if c_tolerance else "missing",
            ),
        },
    )
    assert result.value is not None
    wanted = requirement.value.value
    status = check_limit(result, wanted, "at least")
    at_nominal = f"{result.value.value:.2f} dB at nominal"
    shown = (
        f"the loss from {requirement.input} to {requirement.output} at "
        f"{requirement.frequency.value:g} Hz is {at_nominal}"
    )
    if status == "unverified":
        gaps, cures = _from_result(result)
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{shown}; the worst case is not established",
            tuple(gaps),
            tuple(cures),
            (result,),
            where,
        )
    least = result.case.minimum if result.case is not None else result.value.value
    return RequirementResult(
        index,
        kind,
        status,
        f"{shown} and at least {least:.2f} dB over the tolerances; "
        f"{wanted:g} dB is wanted",
        results=(result,),
        where=where,
    )


def _power(
    index: int, requirement: MaxComponentPower, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    design = grounded.design
    ref = requirement.component
    where = Where(ref=ref)
    kind = requirement.type
    part = design.components[ref]
    rating = part.quantity("p_rating")
    ohms = resistance(design, ref)
    draw = next(
        (
            (rail, d)
            for rail in tree.rails.values()
            for d in rail.draws
            if ref in d.refs and d.refs[0] == ref
        ),
        None,
    )
    missing: list[str] = []
    resolve: list[str] = []
    if rating is None:
        missing.append(f"{ref}: no power rating")
        resolve.append(f"Give {ref}'s power rating (p_rating)")
    if ohms is None or draw is None:
        # The tree names what it lacked for this part when it knows; a
        # check of its own words here would say less than the tree does.
        known = [
            u for rail in tree.rails.values() for u in rail.unknown if u.ref == ref
        ]
        if ohms is None:
            missing.append(f"{ref}: no resistance")
            resolve.append(f"Give {ref}'s resistance as its value")
        elif known:
            # A rail fed by a regulator inherits its output's unknowns, so
            # one part's line can be met on more than one rail.
            missing += dict.fromkeys(u.why for u in known)
            resolve += dict.fromkeys(u.resolve for u in known)
        else:
            missing.append(
                f"{ref}: its current could not be worked out from the design"
            )
            resolve.append(
                f"Kairo works out a resistor's power when it runs from a rail to "
                f"ground, alone or in series with a diode; state {ref}'s "
                "dissipation otherwise"
            )
    if rating is None or ohms is None or draw is None:
        return _unverified(
            index,
            kind,
            f"{ref}'s dissipation is not established",
            missing,
            resolve,
            where,
        )
    rail, found = draw
    tolerance = part_spread(design, part, "tolerance")
    resistor = _given(
        "R",
        ohms.value,
        "ohm",
        ref=ref,
        tolerance=tolerance.value if tolerance else None,
        source=tolerance.source if tolerance else "missing",
    )
    supply = _rail_voltage(design, tree, rail.net)
    if len(found.refs) == 2:
        diode = design.components[found.refs[1]]
        forward = diode.quantity("v_f")
        spread = part_spread(design, diode, "v_f_tolerance")
        assert forward is not None
        result = calculate(
            "led_resistor_power",
            {
                "v_supply": supply,
                "v_f": _given(
                    "Vf",
                    forward.value,
                    "V",
                    ref=found.refs[1],
                    tolerance=spread.value if spread else None,
                    source=spread.source if spread else "missing",
                ),
                "r": resistor,
            },
        )
    else:
        # A resistor straight to ground: the same formula with no drop.
        result = calculate(
            "resistor_power",
            {
                "i": _given("I", found.current, "A", origin="power tree"),
                "r": resistor,
            },
        )
    assert result.value is not None
    limit = rating.value * requirement.derating.value / 100
    power = result.value.value
    # The worst case decides, so the summary gives it where it was worked out.
    corners = result.corners
    most = (
        f"at most {corners.maximum.value * 1000:.3g} mW over the tolerances, "
        if corners is not None
        and corners.status == "computed"
        and corners.maximum is not None
        else ""
    )
    summary = (
        f"{ref} dissipates {most}{power * 1000:.3g} mW at nominal; the limit is "
        f"{limit * 1000:.3g} mW ({requirement.derating.value:g}% of "
        f"{rating.value * 1000:g} mW)"
    )
    status = check_limit(result, limit, "at most")
    if status == "unverified":
        missing, resolve = _from_result(result)
        return RequirementResult(
            index,
            kind,
            "unverified",
            summary,
            tuple(missing),
            tuple(resolve),
            (result,),
            where,
        )
    if status == "fail" and result.case is not None and power <= limit:
        summary += (
            f"; at the worst corner of the tolerances it is "
            f"{result.case.maximum * 1000:.3g} mW"
        )
    return RequirementResult(
        index, kind, status, summary, results=(result,), where=where
    )


def _bank(
    grounded: Grounded,
    tree: PowerTree,
    store: PartStore | None,
    capacitors: list[str],
    between: tuple[str, str],
    basis: str,
) -> tuple[float, list[str], list[str], list[CalcResult], list[str]]:
    """The least capacitance some capacitors between two nets give together.

    Returns:
        The total in farads, what is missing and how to supply it, the
        calculations behind it, and notes on them.
    """
    design = grounded.design
    first, second = between
    total = 0.0
    missing: list[str] = []
    resolve: list[str] = []
    results: list[CalcResult] = []
    notes: list[str] = []
    for ref in capacitors:
        part = design.components[ref]
        try:
            marked = parse_quantity(part.value or "", "F", bare=True)
        except ValueError:
            missing.append(f"{ref}: no capacitance in its value field")
            resolve.append(f"Give {ref}'s value, for example 22uF")
            continue
        if basis == "nominal":
            total += marked.value
            continue
        tolerance = part_spread(design, part, "tolerance")
        mpn = part.params.get("mpn")
        mpn = mpn if isinstance(mpn, str) else None
        curve = None
        if mpn and store is not None:
            try:
                found = store.get(mpn)
            except PartsError as exc:
                missing.append(f"{ref}: the part file for {mpn} cannot be used: {exc}")
                resolve.append(f"Correct the part file for {mpn}")
                continue
            curve = found.dc_bias if found else None
        rail = first if first in tree.rails else second
        if rail not in tree.rails:
            missing.append(f"{ref}: neither net is a power net with a voltage")
            resolve.append(f"Give {first} or {second} a voltage")
            continue
        dielectric = part.params.get("dielectric")
        if isinstance(dielectric, str) and dielectric.upper() in STABLE_KINDS:
            # Not a class II ceramic: it gives its marked value less its
            # tolerance, whatever the voltage across it.
            low = least_capacitance(
                _given(
                    "Cnom",
                    marked.value,
                    "F",
                    ref=ref,
                    tolerance=tolerance.value if tolerance else None,
                    source=tolerance.source if tolerance else "missing",
                )
            )
            if low is None:
                missing.append(f"{ref}: no tolerance on its capacitance")
                resolve.append(f"Give {ref}'s tolerance")
            else:
                total += low
            continue
        result = mlcc_effective_capacitance(
            _given(
                "Cnom",
                marked.value,
                "F",
                ref=ref,
                tolerance=tolerance.value if tolerance else None,
                source=tolerance.source if tolerance else "missing",
            ),
            _rail_voltage(design, tree, rail),
            dielectric=dielectric if isinstance(dielectric, str) else None,
            curve=curve,
            ref=ref,
            mpn=mpn,
        )
        results.append(result)
        if result.value is None or result.accuracy.status != "verified":
            missing += list(result.accuracy.unverified_because)
            resolve += list(result.accuracy.to_resolve)
        if result.value is not None:
            total += result.value.value
            notes += [w for w in result.warnings if "typical" in w]
    return total, missing, resolve, results, notes


def _rail_budget(
    index: int, requirement: MaxRailCurrent, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    """A rail's greatest current against a budget.

    It fails if the rail's current at nominal values is over the budget,
    or its greatest over the tolerances is; it passes only if that
    greatest is worked out and within it.
    """
    net = requirement.net
    where = Where(net=net)
    kind = requirement.type
    budget = requirement.value.value
    asked = f"at most {budget * 1000:.4g} mA is allowed"
    rail = tree.rails.get(net)
    if rail is None:
        return _unverified(
            index,
            kind,
            f"{net} is not a power net; {asked}",
            [f"{net}: not a rail of the power tree"],
            [f"Give {net} the role power and its voltage"],
            where,
        )
    nominal = rail.current
    unknown = [u.why for u in rail.unknown]
    summary = (
        f"{net} draws {nominal * 1000:.4g} mA at nominal"
        + (" (a lower bound: some draws are not known)" if unknown else "")
        + f"; {asked}"
    )
    if nominal > budget:
        return RequirementResult(index, kind, "fail", summary, where=where)
    drawn = _load_current(grounded.design, tree, net, grounded)
    missing = list(dict.fromkeys([*unknown, *drawn.missing]))
    resolve = list(dict.fromkeys([*(u.resolve for u in rail.unknown), *drawn.resolve]))
    if missing:
        return _unverified(index, kind, summary, missing, resolve, where)
    most = drawn.given.value.value
    summary += f"; over the tolerances it draws at most {most * 1000:.4g} mA"
    return RequirementResult(
        index, kind, "pass" if most <= budget else "fail", summary, where=where
    )


def _programmed(
    index: int, requirement: ProgrammedCurrent, grounded: Grounded
) -> RequirementResult:
    """A current a chip sets from one resistor between a pin and ground.

    The resistor must be the only thing on the pin's net besides the
    pin: a second path would carry part of the pin's current, which the
    datasheet's formula does not allow for.
    """
    design = grounded.design
    ref, name, factor = requirement.component, requirement.pin, requirement.factor
    where = Where(ref=ref)
    kind = requirement.type
    low, high = requirement.min, requirement.max
    asked = "; ".join(
        text
        for text in (
            f"at least {low.value * 1000:.4g} mA" if low is not None else "",
            f"at most {high.value * 1000:.4g} mA" if high is not None else "",
        )
        if text
    )
    asked = f"{asked} is required"
    part = design.components.get(ref)
    if part is None:
        return _unverified(
            index,
            kind,
            f"the design has no part {ref}; {asked}",
            [f"{ref}: not in the design"],
            [f"Name the chip that sets the current, not {ref}"],
            where,
        )
    nets = {p.net for p in grounded.pins if p.ref == ref and p.pin.name == name}
    if len(nets) != 1:
        return _unverified(
            index,
            kind,
            f"{ref}'s pin {name} is not on one net; {asked}",
            [f"{ref}: pin {name} is connected to {len(nets)} nets"],
            [f"Connect {ref}.{name} to its programming resistor"],
            where,
        )
    net = next(iter(nets))
    grounds = {n for n, item in design.nets.items() if item.role == "ground"}
    on_net = [p for p in grounded.pins if p.net == net and p.ref != ref]
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, set()).add(pin.net)
    resistors = [
        p.ref
        for p in on_net
        if (
            passive_kind(
                design.components[p.ref].lib_id, design.components[p.ref].params
            )
            or ("", "")
        )[0]
        == "R"
        and len(joined[p.ref]) == 2
        and (joined[p.ref] - {net}) <= grounds
    ]
    others = sorted({p.ref for p in on_net} - set(resistors))
    if len(resistors) != 1 or others:
        found = ", ".join(sorted({p.ref for p in on_net})) or "nothing"
        return _unverified(
            index,
            kind,
            f"{ref}.{name} is not set by one resistor to ground; {asked}",
            [f"{net}: {found} besides {ref}.{name}"],
            [f"Connect one resistor from {ref}.{name} to ground and nothing else"],
            where,
        )
    resistor = resistors[0]
    ohms = resistance(design, resistor)
    if ohms is None:
        return _unverified(
            index,
            kind,
            f"{resistor}'s value is not a resistance; {asked}",
            [f"{resistor}: no resistance in its value field"],
            [f"Give {resistor}'s value, for example 1.78k"],
            where,
        )
    r_spread = part_spread(design, design.components[resistor], "tolerance")
    k = part.quantity(factor)
    k_spread = part.quantity(f"{factor}_tolerance")
    missing: list[str] = []
    resolve: list[str] = []
    if k is None:
        return _unverified(
            index,
            kind,
            f"{ref} states no {factor}; {asked}",
            [f"{ref}: no {factor}, the datasheet's factor for {name}"],
            [
                f"Give {ref}'s {factor} from its datasheet, in A*ohm written in "
                f"volts, with {factor}_tolerance covering its minimum and maximum"
            ],
            where,
        )
    result = calculate(
        "programmed_current",
        {
            "k": _given(
                "K",
                k.value,
                "V",
                ref=ref,
                tolerance=k_spread.value if k_spread is not None else None,
                source=part.source if k_spread is not None else "missing",
            ),
            "r": _given(
                resistor,
                ohms.value,
                "ohm",
                ref=resistor,
                tolerance=r_spread.value if r_spread else None,
                source=r_spread.source if r_spread else "missing",
            ),
        },
    )
    lacks, supply = _from_result(result)
    missing += lacks
    resolve += supply
    assert result.value is not None
    nominal = result.value.value
    if result.case is None or missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{ref}.{name} with {resistor} sets {nominal * 1000:.4g} mA at nominal; "
            f"its range is not established; {asked}",
            tuple(missing),
            tuple(resolve),
            (result,),
            where,
        )
    least, most = result.case.minimum, result.case.maximum
    ok = (low is None or least >= low.value) and (high is None or most <= high.value)
    return RequirementResult(
        index,
        kind,
        "pass" if ok else "fail",
        f"{ref}.{name} with {resistor} sets {least * 1000:.4g} mA to "
        f"{most * 1000:.4g} mA over the tolerances; {asked}",
        results=(result,),
        where=where,
    )


def _holdup(
    index: int,
    requirement: MinHoldupTime,
    grounded: Grounded,
    tree: PowerTree,
    store: PartStore | None,
) -> RequirementResult:
    design = grounded.design
    net = requirement.net
    where = Where(net=net)
    kind = requirement.type
    wanted = requirement.time.value
    floor = requirement.floor.value
    asked = f"{wanted * 1000:g} ms above {floor:g} V is required"
    if net not in tree.rails:
        return _unverified(
            index,
            kind,
            f"{net} is not a power net with a voltage; {asked}",
            [f"{net}: no voltage to start from"],
            [f"Give {net} the role power and its voltage"],
            where,
        )
    grounds = {name for name, item in design.nets.items() if item.role == "ground"}
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, set()).add(pin.net)
    banks: dict[str, list[str]] = {}
    for ref, nets in joined.items():
        if (
            (
                passive_kind(
                    design.components[ref].lib_id, design.components[ref].params
                )
                or ("", "")
            )[0]
            == "C"
            and net in nets
            and len(nets) == 2
            and (nets - {net}) <= grounds
        ):
            banks.setdefault(next(iter(nets - {net})), []).append(ref)
    capacitors = [ref for refs in banks.values() for ref in refs]
    if not capacitors:
        return RequirementResult(
            index,
            kind,
            "fail",
            f"no capacitor joins {net} and ground; {asked}",
            where=where,
        )
    total = 0.0
    missing: list[str] = []
    resolve: list[str] = []
    results: list[CalcResult] = []
    for ground, refs in banks.items():
        part, lacks, supply, behind, _ = _bank(
            grounded, tree, store, refs, (net, ground), "effective"
        )
        total += part
        missing += lacks
        resolve += supply
        results += behind
    drawn = _load_current(design, tree, net, grounded, floor)
    missing += list(drawn.missing)
    resolve += list(drawn.resolve)
    if not missing and drawn.given.value.value <= 0:
        missing.append(f"{net}: nothing is stated to draw from it")
        resolve.append(f"State what {net} must supply while it holds, as a load")
    if missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"how long {net} holds is not established; {asked}",
            tuple(missing),
            tuple(resolve),
            tuple(results),
            where,
        )
    start = _rail_voltage(design, tree, net)
    lowest = start.value.value * (1.0 - (start.tolerance or 0.0) / 100.0)
    if lowest <= floor:
        return RequirementResult(
            index,
            kind,
            "fail",
            f"{net} can be as low as {lowest:.4g} V before its supply goes, which "
            f"is not above the floor; {asked}",
            results=tuple(results),
            where=where,
        )
    result = calculate(
        "holdup_time",
        {
            "c": _given(
                "C",
                total,
                "F",
                origin=f"{', '.join(capacitors)}, at their least in use",
                tolerance=0.0,
                source="the capacitors' least capacitance under tolerance and bias",
            ),
            "v_start": start,
            "v_floor": _given(
                "Vfloor",
                floor,
                "V",
                origin="the requirement",
                tolerance=0.0,
                source="the requirement",
            ),
            "i": drawn.given,
        },
    )
    results.append(result)
    if result.case is None or result.accuracy.status != "verified":
        lacks, supply = _from_result(result)
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"how long {net} holds is not established; {asked}",
            tuple(lacks),
            tuple(supply),
            tuple(results),
            where,
        )
    least = result.case.minimum
    return RequirementResult(
        index,
        kind,
        "pass" if least >= wanted else "fail",
        f"{', '.join(capacitors)} ({total * 1e6:.4g} uF at their least) hold {net} "
        f"above {floor:g} V for at least {least * 1000:.4g} ms at "
        f"{drawn.given.value.value * 1000:.4g} mA; {wanted * 1000:g} ms is required. "
        "The step across the capacitors' ESR is not counted",
        results=tuple(results),
        where=where,
    )


def _capacitance(
    index: int,
    requirement: MinCapacitance,
    grounded: Grounded,
    tree: PowerTree,
    store: PartStore | None,
) -> RequirementResult:
    design = grounded.design
    first, second = requirement.between
    where = Where(net=first)
    kind = requirement.type
    nets: dict[str, set[str]] = {}
    for pin in grounded.pins:
        nets.setdefault(pin.ref, set()).add(pin.net)
    capacitors = [
        ref
        for ref, joined in nets.items()
        if joined == {first, second}
        and (
            passive_kind(design.components[ref].lib_id, design.components[ref].params)
            or ("", "")
        )[0]
        == "C"
    ]
    wanted = requirement.value.value
    if not capacitors:
        return RequirementResult(
            index,
            kind,
            "fail",
            f"no capacitor joins {first} and {second}; {wanted * 1e6:g} uF is required",
            where=where,
        )
    total, missing, resolve, results, notes = _bank(
        grounded, tree, store, capacitors, (first, second), requirement.basis
    )

    basis = (
        "nominal (marked values, as asked)"
        if requirement.basis == "nominal"
        else "effective"
    )
    summary = (
        f"{', '.join(capacitors)} give {total * 1e6:.3g} uF {basis} between "
        f"{first} and {second}; {wanted * 1e6:g} uF is required"
    )
    if missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"the effective capacitance between {first} and {second} is not "
            "established",
            tuple(missing),
            tuple(resolve),
            tuple(results),
            where,
        )
    if notes:
        summary += "; " + notes[0]
    return RequirementResult(
        index,
        kind,
        "pass" if total >= wanted else "fail",
        summary,
        results=tuple(results),
        where=where,
    )


def _loading(
    regulator: Regulator, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    """A regulator's load against its rated output current.

    A boost has no fixed rating: the most it gives is what its least
    switch current limit leaves after the ripple, through one less its
    duty cycle (SLVA372D, equation 3), worked out when no rating is given.
    """
    design = grounded.design
    ref = regulator.ref
    where = Where(ref=ref, net=regulator.output_net)
    kind = "regulator_load"
    rated = design.components[ref].quantity("i_out_max")
    out = tree.rails[regulator.output_net]
    if rated is None and regulator.topology == "boost":
        return _boost_loading(regulator, grounded, tree)
    if rated is None:
        return _unverified(
            -1,
            kind,
            f"{ref}'s load cannot be compared with its rating",
            [f"{ref}: no rated output current"],
            [f"Give {ref}'s rated output current (i_out_max) from its datasheet"],
            where,
        )
    shown = f"{'at least ' if out.is_bound else ''}{out.current * 1000:.4g} mA"
    summary = (
        f"{ref} supplies {shown} on {regulator.output_net}; it is rated for "
        f"{rated.value * 1000:g} mA"
    )
    if out.current > rated.value:
        return RequirementResult(-1, kind, "fail", summary, where=where)
    if out.is_bound:
        return RequirementResult(
            -1,
            kind,
            "unverified",
            summary,
            tuple(f"{u.ref}: {u.why}" for u in out.unknown),
            tuple(u.resolve for u in out.unknown),
            where=where,
        )
    return RequirementResult(-1, kind, "pass", summary, where=where)


def _boost_loading(
    regulator: Regulator, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    """A boost's load against the most its switch current limit lets it give."""
    ref = regulator.ref
    where = Where(ref=ref, net=regulator.output_net)
    kind = "regulator_load"
    part = grounded.design.components[ref]
    out = tree.rails[regulator.output_net]
    limit = part.quantity("i_limit")
    stage = _stage(grounded, tree, regulator)
    missing = list(stage.missing)
    resolve = list(stage.resolve)
    if limit is None or part.limit_side("i_limit") != "min":
        missing.append(f"{ref}: no least switch current limit")
        resolve.append(
            f"Give {ref}'s least switch current limit (i_limit) from its "
            "datasheet, listed under limits as min"
        )
    if (
        missing
        or stage.impossible is not None
        or limit is None
        or stage.greatest is None
        or stage.most_duty is None
    ):
        if stage.impossible is not None:
            return RequirementResult(
                -1,
                kind,
                "fail",
                stage.impossible,
                to_resolve=(f"Check {ref}'s input rail, output target and topology",),
                results=tuple(r for r in (stage.duty, stage.result) if r is not None),
                where=where,
            )
        return RequirementResult(
            -1,
            kind,
            "unverified",
            f"{ref}'s load cannot be compared with the most it can give",
            tuple(missing),
            tuple(resolve),
            tuple(r for r in (stage.duty, stage.result) if r is not None),
            where,
        )
    result = calculate(
        "boost_max_output_current",
        {
            "i_limit": _given(
                "ILIM",
                limit.value,
                "A",
                ref=ref,
                tolerance=0.0,
                source=f"{part.source} (a least, so no further tolerance)",
            ),
            "ripple": _given(
                "dIL",
                stage.greatest,
                "A",
                origin="the stage's ripple current, at its greatest",
                tolerance=0.0,
                source="the greatest ripple current over the stated tolerances",
            ),
            "duty": _given(
                "D",
                stage.most_duty,
                "",
                origin="boost_duty_cycle, at its greatest",
                tolerance=0.0,
                source="the greatest duty cycle over the stated tolerances",
            ),
        },
    )
    results = tuple(r for r in (stage.duty, stage.result, result) if r is not None)
    assert result.case is not None
    most = result.case.minimum
    shown = f"{'at least ' if out.is_bound else ''}{out.current * 1000:.4g} mA"
    summary = (
        f"{ref} supplies {shown} on {regulator.output_net}; its switch limit "
        f"lets it give at least {most * 1000:.4g} mA there"
    )
    if out.current > most:
        return RequirementResult(
            -1, kind, "fail", summary, results=results, where=where
        )
    if out.is_bound:
        return RequirementResult(
            -1,
            kind,
            "unverified",
            summary,
            tuple(f"{u.ref}: {u.why}" for u in out.unknown),
            tuple(u.resolve for u in out.unknown),
            results,
            where,
        )
    return RequirementResult(-1, kind, "pass", summary, results=results, where=where)


def _cap_stability_inputs(
    cap: str,
    grounded: Grounded,
    tree: PowerTree,
    net: str,
    store: PartStore | None,
) -> tuple[
    float | None, float | None, float | None, float | None, list[str], list[str]
]:
    """Collect worst-case capacitance and ESR bounds for one output capacitor."""
    design = grounded.design
    item = design.components[cap]
    missing: list[str] = []
    resolve: list[str] = []
    c_low: float | None = None
    c_high: float | None = None
    try:
        marked = parse_quantity(item.value or "", "F", bare=True)
    except ValueError:
        marked = None
        missing.append(f"{cap}: no capacitance in its value field")
        resolve.append(f"Give {cap}'s value, for example 22uF")
    dielectric = item.params.get("dielectric")
    tolerance = part_spread(design, item, "tolerance")
    if marked is not None:
        nominal = _given(
            "Cnom",
            marked.value,
            "F",
            ref=cap,
            tolerance=tolerance.value if tolerance else None,
            source=tolerance.source if tolerance else "missing",
        )
        if not isinstance(dielectric, str):
            missing.append(f"{cap}: its kind (dielectric) is not given")
            resolve.append(
                f"Say what {cap} is (dielectric: X7R, C0G, tantalum, "
                "electrolytic, polymer)"
            )
        elif dielectric.upper() in TEMPERATURE_LOSS:
            mpn = item.params.get("mpn")
            curve = None
            if isinstance(mpn, str) and store is not None:
                try:
                    found = store.get(mpn)
                    curve = found.dc_bias if found else None
                except PartsError as exc:
                    missing.append(
                        f"{cap}: the part file for {mpn} cannot be used: {exc}"
                    )
            effective = mlcc_effective_capacitance(
                nominal,
                _rail_voltage(design, tree, net),
                dielectric=dielectric,
                curve=curve,
                ref=cap,
                mpn=mpn if isinstance(mpn, str) else None,
            )
            if effective.value is None or effective.accuracy.status != "verified":
                missing += list(effective.accuracy.unverified_because)
                resolve += list(effective.accuracy.to_resolve)
            else:
                c_low = effective.value.value
                tol_frac = (tolerance.value if tolerance else 0.0) / 100.0
                c_high = max(c_low, marked.value * (1.0 + tol_frac))
        elif dielectric.upper() in STABLE_KINDS | BIAS_FREE:
            c_low = least_capacitance(nominal)
            if c_low is None:
                missing.append(f"{cap}: no tolerance on its capacitance")
                resolve.append(f"Give {cap}'s tolerance")
            else:
                tol_frac = (tolerance.value if tolerance else 0.0) / 100.0
                c_high = marked.value * (1.0 + tol_frac)
        else:
            missing.append(f"{cap}: Kairo does not know the dielectric {dielectric}")
            resolve.append(
                f"Give {cap}'s dielectric as a class II code (X7R, X5R), C0G, or "
                "its kind (tantalum, electrolytic, polymer, film)"
            )
    esr_low, esr_high = item.quantity("esr_min"), item.quantity("esr_max")
    if esr_low is None or esr_high is None:
        missing.append(
            f"{cap}: its ESR range is not given"
            + (" (one value is not a range)" if item.quantity("esr") else "")
        )
        resolve.append(
            f"Give the lowest and highest ESR {cap} can have (esr_min, esr_max) "
            "from its datasheet"
        )
    return (
        c_low,
        c_high,
        esr_low.value if esr_low is not None else None,
        esr_high.value if esr_high is not None else None,
        missing,
        resolve,
    )


def _parallel_esr(freq_hz: float, caps: list[float], esrs: list[float]) -> float:
    """Real part of parallel RC branches ``Re(Z_eq(j * 2 * pi * f))``."""
    w = 2.0 * math.pi * freq_hz
    g = 0.0
    b = 0.0
    for c, r in zip(caps, esrs, strict=True):
        wc = w * c
        denom = 1.0 + (wc * r) ** 2
        g += (wc * wc * r) / denom
        b += wc / denom
    if g == 0.0 and b == 0.0:
        return 0.0
    return g / (g * g + b * b)


def _parallel_esr_dc(caps: list[float], esrs: list[float]) -> float:
    """Low-frequency limit of ``Re(Z_eq)`` as ``f -> 0``."""
    total_c = sum(caps)
    if total_c <= 0.0:
        return 0.0
    return sum(c * c * r for c, r in zip(caps, esrs, strict=True)) / (total_c * total_c)


def _parallel_esr_inf(esrs: list[float]) -> float:
    """High-frequency limit of ``Re(Z_eq)`` as ``f -> inf``: parallel of all ESRs."""
    if any(r <= 0.0 for r in esrs):
        return 0.0
    return 1.0 / sum(1.0 / r for r in esrs)


def _fmt_hz(freq_hz: float) -> str:
    if freq_hz >= 1e6:
        return f"{freq_hz / 1e6:.3g} MHz"
    if freq_hz >= 1e3:
        return f"{freq_hz / 1e3:.3g} kHz"
    return f"{freq_hz:.3g} Hz"


def _crossing_frequency(
    caps: list[float], esrs: list[float], bound: float, *, low_side: bool
) -> float | None:
    """Locate a frequency where ``Re(Z_eq(f))`` crosses ``bound`` over 1 Hz..1 GHz."""
    freqs = [10.0 ** (9.0 * k / 36.0) for k in range(37)]
    vals = [_parallel_esr(f, caps, esrs) for f in freqs]
    for f0, f1, v0, v1 in zip(freqs, freqs[1:], vals, vals[1:], strict=False):
        crossed = (low_side and v0 >= bound > v1) or (not low_side and v0 <= bound < v1)
        if not crossed:
            continue
        lo, hi, vlo = f0, f1, v0
        for _ in range(32):
            mid = math.sqrt(lo * hi)
            vmid = _parallel_esr(mid, caps, esrs)
            if (vlo - bound) * (vmid - bound) <= 0.0:
                hi = mid
            else:
                lo, vlo = mid, vmid
        return math.sqrt(lo * hi)
    return None


def _multi_cap_stability(
    ref: str,
    where: Where,
    capacitors: list[str],
    grounded: Grounded,
    tree: PowerTree,
    net: str,
    store: PartStore | None,
    region: dict[str, Quantity | None],
) -> RequirementResult:
    """Evaluate linear regulator stability across parallel output capacitors."""
    kind = "regulator_stability"
    part = grounded.design.components[ref]
    c_min, need_low, need_high = (
        _given(name, value.value, value.unit, ref=ref, source=part.source)
        for name, value in region.items()
        if value is not None
    )
    asked = (
        f"{ref}'s datasheet requires at least {c_min.number * 1e6:g} uF with an "
        f"ESR from {need_low.number:g} to {need_high.number:g} ohm"
    )
    c_lows: list[float] = []
    c_highs: list[float] = []
    esr_lows: list[float] = []
    esr_highs: list[float] = []
    all_missing: list[str] = []
    all_resolve: list[str] = []
    for cap in capacitors:
        c_lo, c_hi, r_lo, r_hi, missing, resolve = _cap_stability_inputs(
            cap, grounded, tree, net, store
        )
        all_missing.extend(missing)
        all_resolve.extend(resolve)
        if c_lo is not None and c_hi is not None:
            c_lows.append(c_lo)
            c_highs.append(c_hi)
        if r_lo is not None and r_hi is not None:
            esr_lows.append(r_lo)
            esr_highs.append(r_hi)
    if all_missing:
        return _unverified(
            -1,
            kind,
            f"{ref} has {len(capacitors)} output capacitors ({', '.join(capacitors)}) "
            f"and cannot be shown inside {ref}'s stable region. {asked}",
            all_missing,
            all_resolve,
            where,
        )
    c_tot_low = sum(c_lows)
    if c_tot_low < c_min.number:
        return RequirementResult(
            -1,
            kind,
            "fail",
            f"{', '.join(capacitors)}: total least capacitance is "
            f"{c_tot_low * 1e6:.3g} uF, below the {c_min.number * 1e6:g} uF "
            f"{ref}'s datasheet requires. {asked}",
            where=where,
        )
    esr_inf_min = _parallel_esr_inf(esr_lows)
    esr_inf_max = _parallel_esr_inf(esr_highs)
    if len(capacitors) <= 6:
        c_corners = list(itertools.product(*zip(c_lows, c_highs, strict=True)))
        dc_lows = [_parallel_esr_dc(list(cs), esr_lows) for cs in c_corners]
        dc_highs = [_parallel_esr_dc(list(cs), esr_highs) for cs in c_corners]
        esr_dc_min = min(dc_lows)
        esr_dc_max = max(dc_highs)
        max_dc_corner = list(c_corners[dc_highs.index(esr_dc_max)])
        min_dc_corner = list(c_corners[dc_lows.index(esr_dc_min)])
        sample_freqs = [10.0 ** (9.0 * k / 36.0) for k in range(37)]
        sampled_low = [
            _parallel_esr(f, list(cs), esr_lows)
            for cs in c_corners
            for f in sample_freqs
        ]
        sampled_high = [
            _parallel_esr(f, list(cs), esr_highs)
            for cs in c_corners
            for f in sample_freqs
        ]
        esr_min_all = min(esr_inf_min, esr_dc_min, *sampled_low)
        esr_max_all = max(esr_inf_max, esr_dc_max, *sampled_high)
    else:
        esr_dc_max = max(esr_highs)
        esr_min_all = esr_inf_min
        esr_max_all = esr_dc_max
        max_dc_corner = c_highs
        min_dc_corner = c_lows

    if esr_dc_max < need_low.number:
        return RequirementResult(
            -1,
            kind,
            "fail",
            f"{', '.join(capacitors)}: combined ESR is at most "
            f"{esr_dc_max:.3g} ohm across all frequencies, below the "
            f"{need_low.number:g} ohm {ref}'s datasheet requires. {asked}",
            where=where,
        )
    if esr_inf_min > need_high.number:
        return RequirementResult(
            -1,
            kind,
            "fail",
            f"{', '.join(capacitors)}: combined ESR is at least "
            f"{esr_inf_min:.3g} ohm across all frequencies, above the "
            f"{need_high.number:g} ohm {ref}'s datasheet allows. {asked}",
            where=where,
        )
    if esr_min_all >= need_low.number and esr_max_all <= need_high.number:
        return RequirementResult(
            -1,
            kind,
            "pass",
            f"{', '.join(capacitors)} together give at least {c_tot_low * 1e6:.3g} uF "
            f"with a combined ESR from {esr_min_all:.3g} to {esr_max_all:.3g} ohm "
            f"across all frequencies. {asked}",
            where=where,
        )

    notes: list[str] = []
    if esr_min_all < need_low.number:
        f_cross = _crossing_frequency(
            min_dc_corner, esr_lows, need_low.number, low_side=True
        )
        if f_cross is not None:
            notes.append(
                f"drops below {need_low.number:g} ohm above {_fmt_hz(f_cross)}"
            )
        else:
            notes.append(f"dips to {esr_min_all:.3g} ohm at high frequency")
    if esr_max_all > need_high.number:
        f_cross = _crossing_frequency(
            max_dc_corner, esr_highs, need_high.number, low_side=False
        )
        if f_cross is not None:
            notes.append(f"exceeds {need_high.number:g} ohm below {_fmt_hz(f_cross)}")
        else:
            notes.append(f"reaches {esr_max_all:.3g} ohm at low frequency")
    crossing = "; ".join(notes) or "crosses the ESR boundary with frequency"
    return _unverified(
        -1,
        kind,
        f"{ref} has {len(capacitors)} output capacitors ({', '.join(capacitors)}); "
        f"their combined ESR spans {esr_min_all:.3g} to {esr_max_all:.3g} ohm "
        f"({crossing}), and {ref}'s crossover frequency is not stated. {asked}",
        [f"{ref}: combined ESR crosses the stable band with frequency"],
        [
            "Simulate the loop with the regulator's own model, or leave one "
            "output capacitor inside the ESR window"
        ],
        where,
    )


def _stability(
    regulator: Regulator,
    grounded: Grounded,
    tree: PowerTree,
    store: PartStore | None,
) -> RequirementResult:
    """A regulator's output capacitor against its datasheet's stable region."""
    design = grounded.design
    ref = regulator.ref
    net = regulator.output_net
    where = Where(ref=ref, net=net)
    kind = "regulator_stability"
    part = design.components[ref]
    region = {
        name: part.quantity(name)
        for name in ("c_out_min", "c_out_esr_min", "c_out_esr_max")
    }
    if regulator.kind == "switching":
        return _unverified(
            -1,
            kind,
            f"{ref} is a switching regulator, whose stability is a matter of "
            "its control loop and not of a capacitor's ESR range",
            [f"{ref}: its loop's phase margin is not established"],
            [
                f"Measure {ref}'s loop gain with its maker's model (simulate "
                "with loop), or follow the compensation its datasheet gives"
            ],
            where,
        )
    if any(value is None for value in region.values()):
        absent = ", ".join(name for name, value in region.items() if value is None)
        return _unverified(
            -1,
            kind,
            f"{ref}'s stable region is not given, so its output capacitor "
            "cannot be checked against it",
            [f"{ref}: no {absent}"],
            [
                f"Give {ref}'s least output capacitance (c_out_min) and the "
                "lowest and highest ESR it is stable with (c_out_esr_min, "
                "c_out_esr_max) from its datasheet"
            ],
            where,
        )
    grounds = {name for name, item in design.nets.items() if item.role == "ground"}
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, set()).add(pin.net)
    capacitors = [
        c
        for c, nets in joined.items()
        if (
            passive_kind(design.components[c].lib_id, design.components[c].params)
            or ("", "")
        )[0]
        == "C"
        and net in nets
        and len(nets) == 2
        and nets - {net} <= grounds
    ]
    if not capacitors:
        return RequirementResult(
            -1,
            kind,
            "fail",
            f"{ref} has no capacitor from {net} to ground, and its datasheet "
            "requires one",
            where=where,
        )
    if len(capacitors) > 1:
        return _multi_cap_stability(
            ref, where, capacitors, grounded, tree, net, store, region
        )
    cap = capacitors[0]
    c_low, _, esr_low_val, esr_high_val, missing, resolve = _cap_stability_inputs(
        cap, grounded, tree, net, store
    )
    c_min, need_low, need_high = (
        _given(name, value.value, value.unit, ref=ref, source=part.source)
        for name, value in region.items()
        if value is not None
    )
    asked = (
        f"{ref}'s datasheet requires at least {c_min.number * 1e6:g} uF with an "
        f"ESR from {need_low.number:g} to {need_high.number:g} ohm"
    )
    # What is known is judged even when something else is missing: one
    # value outside the region is a failure whatever the rest turns out to be.
    reasons = within_stable_region(
        c_low if c_low is not None else c_min.number,
        esr_low_val if esr_low_val is not None else need_low.number,
        esr_high_val if esr_high_val is not None else need_high.number,
        c_min=c_min,
        esr_min=need_low,
        esr_max=need_high,
        ref=ref,
    )
    if reasons:
        return RequirementResult(
            -1, kind, "fail", f"{cap}: {'; '.join(reasons)}. {asked}", where=where
        )
    if missing:
        return _unverified(
            -1,
            kind,
            f"{cap} cannot be shown to be inside {ref}'s stable region. {asked}",
            missing,
            resolve,
            where,
        )
    assert c_low is not None and esr_low_val is not None and esr_high_val is not None
    return RequirementResult(
        -1,
        kind,
        "pass",
        f"{cap} gives at least {c_low * 1e6:.3g} uF with an ESR from "
        f"{esr_low_val:g} to {esr_high_val:g} ohm. {asked}",
        where=where,
    )


def _switched_rail(
    index: int,
    requirement: RailVoltage,
    grounded: Grounded,
    tree: PowerTree,
    ref: str,
) -> RequirementResult:
    """A rail a switching regulator sets by its reference and feedback divider."""
    net = requirement.net
    where = Where(ref=ref, net=net)
    kind = requirement.type
    result, missing, resolve, divider = _switcher_output(grounded, ref, net)
    allowed_low = requirement.nominal.value * (1 - requirement.tolerance.value / 100)
    allowed_high = requirement.nominal.value * (1 + requirement.tolerance.value / 100)
    band = f"allowed is {allowed_low:.4g} V to {allowed_high:.4g} V"
    if result is None or result.value is None:
        impossible = _regulator_headroom_failure(
            index, kind, grounded, tree, ref, net, requirement.nominal.value
        )
        if impossible is not None:
            return impossible
        return _unverified(
            index,
            kind,
            f"{net}'s voltage cannot be worked out from {ref}'s feedback divider",
            missing,
            resolve,
            where,
        )
    impossible = _regulator_headroom_failure(
        index,
        kind,
        grounded,
        tree,
        ref,
        net,
        result.value.value,
        result.case.minimum if result.case is not None else None,
        result.case.maximum if result.case is not None else None,
    )
    if impossible is not None:
        return impossible
    if result.case is None or missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{net} is {result.value.value:.4g} V at nominal from {ref}'s divider "
            f"({divider}); its range is not established; {band}",
            tuple(missing),
            tuple(resolve),
            (result,),
            where,
        )
    low, high = result.case.minimum, result.case.maximum
    ok = allowed_low <= low and high <= allowed_high
    return RequirementResult(
        index,
        kind,
        "pass" if ok else "fail",
        f"{net} is {low:.4g} V to {high:.4g} V from {ref}'s reference and its "
        f"divider ({divider}), with the feedback pin's own current taken as "
        f"nothing, as the datasheet's formula takes it; {band}",
        results=(result,),
        where=where,
    )


def _adjustable(
    index: int,
    requirement: RailVoltage,
    grounded: Grounded,
    tree: PowerTree,
    ref: str,
) -> RequirementResult:
    """A rail set by an adjustable regulator's feedback divider.

    The divider is found from the connections: one resistor from the
    output net to a net that one of the regulator's other pins is on, and
    one resistor from that net to ground.
    """
    net = requirement.net
    where = Where(ref=ref, net=net)
    kind = requirement.type
    made = _adjustable_output(grounded, ref, net)
    if made.result is None or made.divider is None:
        return _unverified(
            index, kind, made.headline, list(made.missing), list(made.resolve), where
        )
    result = made.result
    missing, resolve = list(made.missing), list(made.resolve)
    upper_ref, lower_ref = made.divider
    allowed_low = requirement.nominal.value * (1 - requirement.tolerance.value / 100)
    allowed_high = requirement.nominal.value * (1 + requirement.tolerance.value / 100)
    band = f"allowed is {allowed_low:.4g} V to {allowed_high:.4g} V"
    assert result.value is not None
    impossible = _regulator_headroom_failure(
        index,
        kind,
        grounded,
        tree,
        ref,
        net,
        result.value.value,
        result.case.minimum if result.case is not None else None,
        result.case.maximum if result.case is not None else None,
    )
    if impossible is not None:
        return impossible
    if result.case is None or missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{net} is {result.value.value:.4g} V at nominal from {ref}'s divider "
            f"({upper_ref}, {lower_ref}); its range is not established; {band}",
            tuple(missing),
            tuple(resolve),
            (result,),
            where,
        )
    low, high = result.case.minimum, result.case.maximum
    ok = allowed_low <= low and high <= allowed_high
    return RequirementResult(
        index,
        kind,
        "pass" if ok else "fail",
        f"{net} is {low:.4g} V to {high:.4g} V from {ref}'s reference and its "
        f"divider ({upper_ref}, {lower_ref}); {band}",
        results=(result,),
        where=where,
    )


def _divider(grounded: Grounded, ref: str, net: str) -> tuple[str, str] | None:
    """The feedback divider of an adjustable regulator, upper resistor first.

    One resistor from the output net to a net that one of the regulator's
    other pins is on, and one resistor from that net to ground.
    """
    design = grounded.design
    grounds = {name for name, item in design.nets.items() if item.role == "ground"}
    joined: dict[str, list[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, []).append(pin.net)
    sense = {n for n in joined.get(ref, []) if n != net and n not in grounds}
    resistors = {
        r: nets
        for r, nets in joined.items()
        if (
            passive_kind(design.components[r].lib_id, design.components[r].params)
            or ("", "")
        )[0]
        == "R"
        and len(nets) == 2
    }
    for middle in sorted(sense):
        upper = [r for r, nets in resistors.items() if set(nets) == {net, middle}]
        lower = [
            r
            for r, nets in resistors.items()
            if middle in nets
            and (set(nets) - {middle}) <= grounds
            and len(set(nets)) == 2
        ]
        if len(upper) == 1 and len(lower) == 1:
            return (upper[0], lower[0])
    return None


@dataclass(frozen=True, slots=True)
class _Adjusted:
    """An adjustable linear regulator's output, or why it is not known.

    Attributes:
        result: The calculation, if the divider was found and valued.
        missing: What kept it from being established, a line each.
        resolve: What to supply, a line each.
        headline: Why there is no result, when there is none.
        divider: The resistor from the output to the adjust pin, then the
            one from there to ground.
    """

    result: CalcResult | None
    missing: tuple[str, ...]
    resolve: tuple[str, ...]
    headline: str = ""
    divider: tuple[str, str] | None = None


def _adjustable_output(grounded: Grounded, ref: str, net: str) -> _Adjusted:
    """An adjustable linear regulator's output from its reference and divider.

    The reference stands between the output and the adjust pin, across
    the upper resistor (``Vout = Vref (1 + R2/R1) + Iadj R2``, LM317
    datasheet SLVS044Z equation 2): not a switcher's, whose reference
    stands across the lower resistor (`_switcher_output`).
    """
    design = grounded.design
    part = design.components[ref]
    found = _divider(grounded, ref, net)
    if found is None:
        return _Adjusted(
            None,
            (
                f"{ref}: no single resistor from {net} to its adjust pin with a "
                "single resistor from there to ground",
            ),
            (f"Connect {ref}'s divider, or state its output voltage (v_out)",),
            f"{ref} is adjustable and its feedback divider was not found",
        )
    upper_ref, lower_ref = found
    reference = part.quantity("v_ref")
    assert reference is not None
    spread = part_spread(design, part, "v_ref_tolerance")
    adjust = part.quantity("i_adj")
    missing: list[str] = []
    resolve: list[str] = []
    inputs: dict[str, Given] = {
        "v_ref": _given(
            "Vref",
            reference.value,
            "V",
            ref=ref,
            tolerance=spread.value if spread else None,
            source=spread.source if spread else "missing",
        )
    }
    for key, resistor in (("r1", upper_ref), ("r2", lower_ref)):
        ohms = resistance(design, resistor)
        item = design.components[resistor]
        tolerance = part_spread(design, item, "tolerance")
        if ohms is None:
            return _Adjusted(
                None,
                (f"{resistor}: no resistance in its value field",),
                (f"Give {resistor}'s value, for example 240",),
                f"{resistor}'s value is not a resistance",
            )
        inputs[key] = _given(
            resistor,
            ohms.value,
            "ohm",
            ref=resistor,
            tolerance=tolerance.value if tolerance else None,
            source=tolerance.source if tolerance else "missing",
        )
    if adjust is None:
        missing.append(
            f"{ref}: no adjust-pin current; its term Iadj * {lower_ref} is left "
            "out, so the output is higher than worked out"
        )
        resolve.append(
            f"Give {ref}'s largest adjust-pin current (i_adj) from its datasheet"
        )
        inputs["i_adj"] = _given(
            "Iadj", 0.0, "A", ref=ref, tolerance=0.0, source="left out"
        )
    else:
        # The datasheet gives a largest adjust-pin current and no smallest.
        # The current flows out of the pin through the lower resistor, so
        # it is taken to lie between zero and the stated value: half the
        # value, give or take all of it.
        inputs["i_adj"] = _given(
            "Iadj",
            adjust.value / 2.0,
            "A",
            ref=ref,
            tolerance=100.0,
            source=f"{part.source} (zero to the stated {adjust.value * 1e6:g} uA)",
        )
    result = calculate("adjustable_regulator_output", inputs)
    more_missing, more_resolve = _from_result(result)
    return _Adjusted(
        result,
        (*missing, *more_missing),
        (*resolve, *more_resolve),
        divider=(upper_ref, lower_ref),
    )


def _switcher_output(
    grounded: Grounded, ref: str, net: str
) -> tuple[CalcResult | None, list[str], list[str], str]:
    """A switching regulator's output from its reference and feedback divider.

    The feedback pin's own current is taken as nothing, as these parts'
    datasheets do in the formula they give (``Vout = Vref (1 + R2/R3)``,
    TPS54202 datasheet SLVSD26C equation 3, for one), and the result
    says so.

    Returns:
        The calculation, what is missing, what to supply, and the
        divider in words. The calculation is ``None`` if there is no
        divider or a resistor has no value.
    """
    design = grounded.design
    part = design.components[ref]
    found = _divider(grounded, ref, net)
    reference = part.quantity("v_ref")
    if found is None or reference is None:
        return (
            None,
            [f"{ref}: no feedback divider from {net} with a stated reference (v_ref)"],
            [f"Connect {ref}'s divider and give its reference voltage (v_ref)"],
            "",
        )
    spread = part_spread(design, part, "v_ref_tolerance")
    inputs: dict[str, Given] = {
        "v_ref": _given(
            "Vref",
            reference.value,
            "V",
            ref=ref,
            tolerance=spread.value if spread else None,
            source=spread.source if spread else "missing",
        )
    }
    for key, resistor in (("r_top", found[0]), ("r_bottom", found[1])):
        ohms = resistance(design, resistor)
        item = design.components[resistor]
        tolerance = part_spread(design, item, "tolerance")
        if ohms is None:
            return (
                None,
                [f"{resistor}: no resistance in its value field"],
                [f"Give {resistor}'s value, for example 100k"],
                "",
            )
        inputs[key] = _given(
            resistor,
            ohms.value,
            "ohm",
            ref=resistor,
            tolerance=tolerance.value if tolerance else None,
            source=tolerance.source if tolerance else "missing",
        )
    result = calculate("feedback_divider_output", inputs)
    missing, resolve = _from_result(result)
    return result, missing, resolve, f"{found[0]}, {found[1]}"


def _made_voltage(
    grounded: Grounded, tree: PowerTree, regulator: Regulator
) -> tuple[Given, list[str], list[str]]:
    """The voltage a regulator makes, with how far it may be from nominal.

    A stated output tolerance is used as it stands. Without one, an
    adjustable regulator's range is worked out from its reference and
    divider, a switcher's (`_switcher_output`) and a linear one's
    (`_adjustable_output`) each by its own formula, and given as the
    wider of its two sides.
    """
    design = grounded.design
    net = regulator.output_net
    stated = _rail_voltage(design, tree, net)
    part = design.components[regulator.ref]
    if stated.tolerance is not None or part.quantity("v_ref") is None:
        return stated, [], []
    if part.params.get("regulator") == "switching":
        result, missing, resolve, _ = _switcher_output(grounded, regulator.ref, net)
    else:
        made = _adjustable_output(grounded, regulator.ref, net)
        result, missing, resolve = made.result, list(made.missing), list(made.resolve)
    if result is None or result.value is None or result.case is None or missing:
        return stated, missing, resolve
    middle = result.value.value
    wider = max(result.case.maximum - middle, middle - result.case.minimum)
    return (
        _given(
            f"V({net})",
            middle,
            "V",
            ref=regulator.ref,
            origin=f"net {net}",
            tolerance=wider / middle * 100.0,
            source=f"worked out from {regulator.ref}'s reference and divider",
        ),
        [],
        [],
    )


@dataclass(frozen=True, slots=True)
class _Stage:
    """A switching stage's inductor ripple current, or why it is not known.

    Attributes:
        result: The ripple calculation, if every input was given.
        frequency: The switching frequency used, the datasheet's least.
        missing: What kept it from being established, a line each.
        resolve: What to supply, a line each.
        duty: A boost stage's duty cycle calculation.
        impossible: Reason the stage cannot operate as wired, if already
            shown at nominal or worst-case voltages.
    """

    result: CalcResult | None
    frequency: Given | None
    missing: tuple[str, ...]
    resolve: tuple[str, ...]
    duty: CalcResult | None = None
    impossible: str | None = None

    @property
    def most_duty(self) -> float | None:
        """A boost stage's greatest duty cycle, if established."""
        if self.duty is None or self.duty.case is None:
            return None
        return self.duty.case.maximum

    @property
    def greatest(self) -> float | None:
        """The greatest ripple current over the tolerances, if established."""
        if self.result is None or self.result.case is None or self.missing:
            return None
        return self.result.case.maximum


def _stage(grounded: Grounded, tree: PowerTree, regulator: Regulator) -> _Stage:
    """Work out a stage's inductor ripple current at its worst.

    A buck's ripple is greatest at the highest input voltage, the lowest
    switching frequency and the lowest inductance, so the frequency must
    be the datasheet's minimum and the inductor must state a tolerance. A
    boost's (SLVA372D, equations 1 and 2) also needs the regulator's
    least efficiency, which raises its duty cycle; its greatest duty and
    its highest input are taken together, which is no less than the ripple
    at any one input.
    """
    design = grounded.design
    ref = regulator.ref
    assert regulator.inductor is not None
    part = design.components[ref]
    coil = design.components[regulator.inductor]
    missing: list[str] = []
    resolve: list[str] = []
    try:
        henries = parse_quantity(coil.value or "", "H", bare=True)
    except ValueError:
        return _Stage(
            None,
            None,
            (f"{regulator.inductor}: no inductance in its value field",),
            (f"Give {regulator.inductor}'s value, for example 15uH",),
        )
    spread = part_spread(design, coil, "tolerance")
    rate = part.quantity("f_sw")
    if rate is None:
        return _Stage(
            None,
            None,
            (f"{ref}: no switching frequency",),
            (
                f"Give {ref}'s least switching frequency (f_sw) from its datasheet, "
                "and list it under limits as min",
            ),
        )
    is_least = part.limit_side("f_sw") == "min"
    if not is_least:
        missing.append(
            f"{ref}: its stated f_sw is not marked as a minimum, and the ripple is "
            "greatest at the lowest frequency"
        )
        resolve.append(
            f"Give {ref}'s least switching frequency from its datasheet as f_sw, "
            "listed under limits as min"
        )
    frequency = _given(
        "fsw",
        rate.value,
        "Hz",
        ref=ref,
        tolerance=0.0 if is_least else None,
        source=f"{part.source} (a limit, so no further tolerance)"
        if is_least
        else "missing",
    )
    made, more_missing, more_resolve = _made_voltage(grounded, tree, regulator)
    missing += more_missing
    resolve += more_resolve
    v_in = _rail_voltage(design, tree, regulator.input_net)
    in_span = _rail_span(design, regulator.input_net, v_in)
    out_span = _rail_span(design, regulator.output_net, made)
    if regulator.topology != "boost":
        if v_in.number <= made.number:
            return _Stage(
                None,
                frequency,
                (),
                (),
                impossible=(
                    f"{ref} is a buck stage from {regulator.input_net} "
                    f"({v_in.number:.4g} V) to {regulator.output_net} "
                    f"({made.number:.4g} V), which cannot step a voltage up"
                ),
            )
        if in_span is not None and out_span is not None and in_span[0] <= out_span[1]:
            return _Stage(
                None,
                frequency,
                (),
                (),
                impossible=(
                    f"{ref} is a buck stage whose lowest input ({in_span[0]:.4g} V) "
                    f"falls to or below its highest output ({out_span[1]:.4g} V)"
                ),
            )
    else:
        if made.number <= v_in.number:
            return _Stage(
                None,
                frequency,
                (),
                (),
                impossible=(
                    f"{ref} is a boost stage from {regulator.input_net} "
                    f"({v_in.number:.4g} V) to {regulator.output_net} "
                    f"({made.number:.4g} V), which cannot step a voltage down"
                ),
            )
        if in_span is not None and out_span is not None and out_span[0] <= in_span[1]:
            return _Stage(
                None,
                frequency,
                (),
                (),
                impossible=(
                    f"{ref} is a boost stage whose lowest output ({out_span[0]:.4g} V) "
                    f"falls to or below its highest input ({in_span[1]:.4g} V)"
                ),
            )
    inputs = {
        "v_out": made,
        "v_in": v_in,
        "f_sw": frequency,
        "l": _given(
            regulator.inductor,
            henries.value,
            "H",
            ref=regulator.inductor,
            tolerance=spread.value if spread else None,
            source=spread.source if spread else "missing",
        ),
    }
    if regulator.topology == "boost":
        return _boost_ripple(part, ref, inputs, frequency, missing, resolve)
    try:
        result = calculate("buck_ripple_current", inputs)
    except ValueError as exc:
        return _Stage(None, frequency, (), (), impossible=str(exc))
    for line, cure in zip(*_from_result(result), strict=False):
        if line not in missing:
            missing.append(line)
            resolve.append(cure)
    return _Stage(result, frequency, tuple(missing), tuple(resolve))


def _boost_ripple(
    part: Component,
    ref: str,
    inputs: dict[str, Given],
    frequency: Given,
    missing: list[str],
    resolve: list[str],
) -> _Stage:
    """A boost stage's duty cycle and inductor ripple current at their worst."""
    efficiency = part.quantity("efficiency")
    if efficiency is None or part.limit_side("efficiency") != "min":
        missing.append(
            f"{ref}: its stated efficiency is not marked as a least, so it may "
            "be a typical figure, and a boost's duty cycle rises as it falls"
        )
        resolve.append(
            f"Give the least efficiency {ref} reaches at this load and input, and "
            "list efficiency under limits as min"
        )
        return _Stage(None, frequency, tuple(missing), tuple(resolve))
    duty = calculate(
        "boost_duty_cycle",
        {
            "v_in": inputs["v_in"],
            "efficiency": _given(
                "efficiency",
                efficiency.value / 100.0,
                "",
                ref=ref,
                tolerance=0.0,
                source=f"{part.source} (a least, so no further tolerance)",
            ),
            "v_out": inputs["v_out"],
        },
    )
    for line, cure in zip(*_from_result(duty), strict=False):
        if line not in missing:
            missing.append(line)
            resolve.append(cure)
    if duty.case is None or missing:
        return _Stage(None, frequency, tuple(missing), tuple(resolve), duty)
    result = calculate(
        "boost_inductor_ripple",
        {
            "v_in": inputs["v_in"],
            "duty": _given(
                "D",
                duty.case.maximum,
                "",
                origin="boost_duty_cycle, at its greatest",
                tolerance=0.0,
                source="the greatest duty cycle over the stated tolerances",
            ),
            "f_sw": frequency,
            "l": inputs["l"],
        },
    )
    for line, cure in zip(*_from_result(result), strict=False):
        if line not in missing:
            missing.append(line)
            resolve.append(cure)
    return _Stage(result, frequency, tuple(missing), tuple(resolve), duty)


def _stage_of(
    tree: PowerTree, *, inductor: str | None = None, net: str | None = None
) -> Regulator | None:
    """The switching regulator whose stage has this inductor or makes this net."""
    for regulator in tree.regulators:
        if regulator.kind != "switching" or regulator.inductor is None:
            continue
        if regulator.inductor == inductor or regulator.output_net == net:
            return regulator
    return None


def _peak_current(
    grounded: Grounded, tree: PowerTree, regulator: Regulator
) -> tuple[CalcResult | None, _Stage, list[str], list[str]]:
    """The inductor's greatest peak current, which its switch carries too.

    A buck's is the load's most plus half the ripple; a boost's is the
    load's most over one less the duty cycle, plus half the ripple
    (SLVA372D, equation 4).
    """
    stage = _stage(grounded, tree, regulator)
    current = _load_current(grounded.design, tree, regulator.output_net, grounded)
    missing = [*stage.missing, *current.missing]
    resolve = [*stage.resolve, *current.resolve]
    if stage.greatest is None:
        return None, stage, missing, resolve
    inputs = {
        "ripple": _given(
            "dIL",
            stage.greatest,
            "A",
            origin="the stage's ripple current, at its greatest",
            tolerance=0.0,
            source="the greatest ripple current over the stated tolerances",
        ),
        "i_out": current.given,
    }
    if regulator.topology == "boost":
        assert stage.most_duty is not None
        inputs["duty"] = _given(
            "D",
            stage.most_duty,
            "",
            origin="boost_duty_cycle, at its greatest",
            tolerance=0.0,
            source="the greatest duty cycle over the stated tolerances",
        )
        result = calculate("boost_peak_switch_current", inputs)
    else:
        result = calculate("buck_peak_switch_current", inputs)
    for line, cure in zip(*_from_result(result), strict=False):
        if line not in missing:
            missing.append(line)
            resolve.append(cure)
    return result, stage, missing, resolve


def _inductor_current(
    index: int, requirement: MaxInductorCurrent, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    design = grounded.design
    ref = requirement.component
    where = Where(ref=ref)
    kind = requirement.type
    regulator = _stage_of(tree, inductor=ref)
    if regulator is None:
        return _unverified(
            index,
            kind,
            f"{ref} is not the inductor of a buck or boost stage Kairo recognises",
            [
                f"{ref}: not an inductor from a switching regulator's switch pin "
                "to the rail it makes (a buck), nor from its input rail to its "
                "switch pin with a diode on to the rail it makes or the "
                "regulator's own power output pin making it (a boost)"
            ],
            # Kairo's formulas cover these two stages only; another circuit
            # is checked some other way, never redrawn to fit them.
            [
                f"Simulate {ref}'s current with the regulator's own model, or "
                "take its peak from the regulator's datasheet; if the regulator "
                "is a buck or boost, set its regulator parameter to switching"
            ],
            where,
        )
    rated = design.components[ref].quantity("i_sat")
    if rated is None:
        return _unverified(
            index,
            kind,
            f"{ref}'s peak current cannot be compared with a rating",
            [f"{ref}: no saturation current"],
            [f"Give {ref}'s saturation current (i_sat) from its datasheet"],
            where,
        )
    result, stage, missing, resolve = _peak_current(grounded, tree, regulator)
    results = tuple(r for r in (stage.result, result) if r is not None)
    if stage.impossible is not None:
        return RequirementResult(
            index,
            kind,
            "fail",
            stage.impossible,
            to_resolve=(
                f"Check {regulator.ref}'s input rail, output target and topology",
            ),
            results=results,
            where=where,
        )
    if result is None or result.case is None or missing:
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{ref}'s greatest peak current is not established; it is rated to "
            f"{rated.value:g} A before it saturates",
            tuple(missing),
            tuple(resolve),
            results,
            where,
        )
    peak = result.case.maximum
    share = (
        "the load's most over one less the duty cycle"
        if regulator.topology == "boost"
        else "the load's most"
    )
    return RequirementResult(
        index,
        kind,
        "pass" if peak <= rated.value else "fail",
        f"{ref} carries at most {peak:.4g} A at its peak ({share} plus "
        f"half of {stage.greatest:.4g} A of ripple); it saturates at "
        f"{rated.value:g} A",
        results=results,
        where=where,
    )


def _current_limit(
    regulator: Regulator, grounded: Grounded, tree: PowerTree
) -> RequirementResult:
    """A stage's peak current against the regulator's least current limit.

    A converter whose inductor current reaches its switch's current limit
    cannot deliver the load: the most it gives is its least limit less
    half the ripple (SLVA477C, equation 3).
    """
    ref = regulator.ref
    where = Where(ref=ref, net=regulator.output_net)
    kind = "switch_current_limit"
    part = grounded.design.components[ref]
    limit = part.quantity("i_limit")
    if limit is None or part.limit_side("i_limit") != "min":
        return _unverified(
            -1,
            kind,
            f"{ref}'s peak current cannot be compared with its current limit",
            [
                f"{ref}: no least current limit"
                if limit is None
                else f"{ref}: its stated i_limit is not marked as a minimum"
            ],
            [
                f"Give {ref}'s least switch current limit (i_limit) from its "
                "datasheet, listed under limits as min"
            ],
            where,
        )
    result, stage, missing, resolve = _peak_current(grounded, tree, regulator)
    results = tuple(r for r in (stage.result, result) if r is not None)
    if stage.impossible is not None:
        return RequirementResult(
            -1,
            kind,
            "fail",
            stage.impossible,
            to_resolve=(f"Check {ref}'s input rail, output target and topology",),
            results=results,
            where=where,
        )
    if result is None or result.case is None or missing:
        return RequirementResult(
            -1,
            kind,
            "unverified",
            f"{ref}'s greatest peak current is not established; its current "
            f"limit is at least {limit.value:g} A",
            tuple(missing),
            tuple(resolve),
            results,
            where,
        )
    peak = result.case.maximum
    return RequirementResult(
        -1,
        kind,
        "pass" if peak <= limit.value else "fail",
        f"{ref}'s switch carries at most {peak:.4g} A at its peak; its current "
        f"limit is at least {limit.value:g} A",
        results=results,
        where=where,
    )


def _ripple(
    index: int,
    requirement: MaxRipple,
    grounded: Grounded,
    tree: PowerTree,
    store: PartStore | None,
) -> RequirementResult:
    design = grounded.design
    net = requirement.net
    where = Where(net=net)
    kind = requirement.type
    allowed = requirement.value.value
    regulator = _stage_of(tree, net=net)
    if regulator is None:
        return _unverified(
            index,
            kind,
            f"{net} is not made by a buck or boost stage Kairo recognises",
            [f"{net}: no switching regulator reaches it through an inductor"],
            [
                f"Simulate {net}'s ripple with the regulator's own model, or set "
                "the regulator's regulator parameter to switching"
            ],
            where,
        )
    grounds = {name for name, item in design.nets.items() if item.role == "ground"}
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, set()).add(pin.net)
    capacitors = [
        ref
        for ref, nets in joined.items()
        if (
            passive_kind(design.components[ref].lib_id, design.components[ref].params)
            or ("", "")
        )[0]
        == "C"
        and net in nets
        and len(nets) == 2
        and (nets - {net}) <= grounds
    ]
    if len(capacitors) != 1:
        return _unverified(
            index,
            kind,
            f"{net}'s ripple is worked out only for one output capacitor; it has "
            f"{len(capacitors)}",
            [
                f"{net}: {len(capacitors)} capacitors to ground, where the formula "
                "is for one capacitance with one ESR"
            ],
            [f"Simulate {net}'s ripple, or use one output capacitor"],
            where,
        )
    ref = capacitors[0]
    part = design.components[ref]
    stage = _stage(grounded, tree, regulator)
    if stage.impossible is not None:
        return RequirementResult(
            index,
            kind,
            "fail",
            stage.impossible,
            to_resolve=(
                f"Check {regulator.ref}'s input rail, output target and topology",
            ),
            where=where,
        )
    missing = list(stage.missing)
    resolve = list(stage.resolve)
    current = None
    if regulator.topology == "boost":
        # A boost's capacitor carries the whole load while the switch is
        # on, so its ripple follows the load as well as the inductor.
        current = _load_current(design, tree, net, grounded)
        missing += [line for line in current.missing if line not in missing]
        resolve += [line for line in current.resolve if line not in resolve]
    highest = part.quantity("esr_max")
    if highest is None and part.limit_side("esr") == "max":
        highest = part.quantity("esr")
    if highest is None:
        missing.append(f"{ref}: no greatest ESR")
        resolve.append(f"Give {ref}'s greatest ESR (esr_max) from its datasheet")
    least: float | None = None
    try:
        marked = parse_quantity(part.value or "", "F", bare=True)
    except ValueError:
        marked = None
        missing.append(f"{ref}: no capacitance in its value field")
        resolve.append(f"Give {ref}'s value, for example 47uF")
    extra: list[CalcResult] = []
    if marked is not None:
        tolerance = part_spread(design, part, "tolerance")
        nominal = _given(
            "Cnom",
            marked.value,
            "F",
            ref=ref,
            tolerance=tolerance.value if tolerance else None,
            source=tolerance.source if tolerance else "missing",
        )
        dielectric = part.params.get("dielectric")
        if isinstance(dielectric, str) and dielectric.upper() in STABLE_KINDS:
            least = least_capacitance(nominal)
            if least is None:
                missing.append(f"{ref}: no tolerance on its capacitance")
                resolve.append(f"Give {ref}'s tolerance")
        else:
            mpn = part.params.get("mpn")
            mpn = mpn if isinstance(mpn, str) else None
            curve = None
            if mpn and store is not None:
                try:
                    known = store.get(mpn)
                    curve = known.dc_bias if known else None
                except PartsError as exc:
                    missing.append(
                        f"{ref}: the part file for {mpn} cannot be used: {exc}"
                    )
                    resolve.append(f"Correct the part file for {mpn}")
            effective = mlcc_effective_capacitance(
                nominal,
                _rail_voltage(design, tree, net),
                dielectric=dielectric if isinstance(dielectric, str) else None,
                curve=curve,
                ref=ref,
                mpn=mpn,
            )
            extra.append(effective)
            if effective.value is None or effective.accuracy.status != "verified":
                missing += list(effective.accuracy.unverified_because)
                resolve += list(effective.accuracy.to_resolve)
            else:
                least = effective.value.value
    results = [r for r in (stage.result, *extra) if r is not None]
    if (
        missing
        or stage.greatest is None
        or stage.frequency is None
        or highest is None
        or least is None
    ):
        return RequirementResult(
            index,
            kind,
            "unverified",
            f"{net}'s ripple is not established; {allowed * 1000:g} mV is allowed",
            tuple(missing),
            tuple(resolve),
            tuple(results),
            where,
        )
    inputs = {
        "ripple": _given(
            "dIL",
            stage.greatest,
            "A",
            origin="the stage's ripple current, at its greatest",
            tolerance=0.0,
            source="the greatest ripple current over the stated tolerances",
        ),
        "esr": _given(
            "ESR",
            highest.value,
            "ohm",
            ref=ref,
            tolerance=0.0,
            source=f"{part.source} (a limit, so no further tolerance)",
        ),
        "f_sw": stage.frequency,
        "c": _given(
            "Cout",
            least,
            "F",
            ref=ref,
            tolerance=0.0,
            source=f"{ref}'s least capacitance in use",
        ),
    }
    if regulator.topology == "boost":
        assert current is not None and stage.most_duty is not None
        inputs["i_out"] = current.given
        inputs["duty"] = _given(
            "D",
            stage.most_duty,
            "",
            origin="boost_duty_cycle, at its greatest",
            tolerance=0.0,
            source="the greatest duty cycle over the stated tolerances",
        )
        result = calculate("boost_output_ripple", inputs)
    else:
        result = calculate("buck_output_ripple", inputs)
    results.append(result)
    assert result.case is not None
    most = result.case.maximum
    return RequirementResult(
        index,
        kind,
        "pass" if most <= allowed else "fail",
        f"{net} ripples by at most {most * 1000:.3g} mV peak to peak "
        f"({stage.greatest:.4g} A of inductor ripple into {ref}'s "
        f"{least * 1e6:.3g} uF and {highest.value * 1000:g} mohm); "
        f"{allowed * 1000:g} mV is allowed. Spikes from the capacitor's and the "
        "layout's inductance are not in this figure",
        results=tuple(results),
        where=where,
    )


def _backpower_check(
    ref: str,
    grounded: Grounded,
    result: RequirementResult,
    base_ranges: Mapping[str, Given | None],
    clamps: list[Clamp],
    follow: dict[str, tuple[str, str]],
    off_cache: dict[str, dict[str, Reach]],
) -> RequirementResult:
    """Check relative pin ratings when an attached supply rail is off (0 V)."""
    if len(base_ranges) < 2:
        return result
    design = grounded.design
    part = design.components[ref]
    i_off = part.params.get("i_off")
    if isinstance(i_off, str) and i_off.strip().lower() == "true":
        return result
    on = [pin for pin in grounded.pins if pin.ref == ref]
    power_rails = {
        pin.net
        for pin in on
        if pin.net in base_ranges
        and (
            pin.pin.electrical_type == "power_in"
            or (
                (net_obj := design.nets.get(pin.net)) is not None
                and net_obj.role == "power"
            )
        )
    }
    if not power_rails:
        return result
    extra_fails: list[str] = []
    for name, rating in part.pin_ratings.items():
        if rating.to is None or rating.max is None:
            continue
        base_nets = [
            pin.net
            for pin in on
            if pin.pin.name == rating.to and pin.net in power_rails
        ]
        if not base_nets:
            continue
        pin_nets = sorted({pin.net for pin in on if pin.pin.name == name})
        for rail in sorted(set(base_nets)):
            if rail not in off_cache:
                off_ranges = dict(base_ranges)
                off_ranges[rail] = Given(
                    name=rail,
                    value=Quantity(0.0, "V"),
                    origin=f"{rail} unpowered (0 V)",
                    tolerance=0.0,
                    source="single-rail-off corner",
                )
                off_cache[rail] = net_reach(grounded, off_ranges)
            off_reach = off_cache[rail]
            for net in pin_nets:
                if net == rail:
                    continue
                _, high = _relative(net, rail, off_reach, clamps, follow)
                if high.value is not None and high.value > rating.max.value:
                    extra_fails.append(
                        f"when {rail} is off (0 V), {name} on {net} reaches "
                        f"{high.value:g} V ({high.basis}), above "
                        f"{rating.max.value:g} V from {rating.to}"
                    )
    if not extra_fails:
        return result
    joined_summary = result.summary + "; " + "; ".join(extra_fails)
    resolve = tuple(
        dict.fromkeys(
            (
                *result.to_resolve,
                f"Prevent back-powering into {ref} when a supply is 0 V, or mark "
                "i_off: 'true' if the part isolates pins when unpowered",
            )
        )
    )
    return RequirementResult(
        result.index,
        result.type,
        "fail",
        joined_summary,
        (),
        resolve,
        result.results,
        result.where,
        result.on_defaults,
    )


def _failsafe_states(grounded: Grounded) -> list[RequirementResult]:
    """Verify explicit Net.failsafe ('high'/'low') declarations have pull resistors."""
    design = grounded.design
    supplies = {name for name, net in design.nets.items() if net.role == "power"}
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    joined: dict[str, set[str]] = {}
    for pin in grounded.pins:
        joined.setdefault(pin.ref, set()).add(pin.net)
    out: list[RequirementResult] = []
    for name, net in sorted(design.nets.items()):
        if net.failsafe is None:
            continue
        targets = supplies if net.failsafe == "high" else grounds
        expected_word = "a supply rail" if net.failsafe == "high" else "ground"
        pull = [
            ref
            for ref, nets in joined.items()
            if name in nets
            and len(nets) == 2
            and (
                pk := passive_kind(
                    design.components[ref].lib_id, design.components[ref].params
                )
            )
            is not None
            and pk[0] == "R"
            and (nets - {name}) <= targets
        ]
        if pull:
            out.append(
                RequirementResult(
                    -1,
                    "failsafe_state",
                    "pass",
                    f"{name} rests {net.failsafe} via {', '.join(sorted(pull))}",
                    where=Where(net=name),
                )
            )
        else:
            out.append(
                RequirementResult(
                    -1,
                    "failsafe_state",
                    "fail",
                    f"{name} requires failsafe={net.failsafe}, but no resistor pulls "
                    f"it to {expected_word}",
                    to_resolve=(
                        f"Add a pull-{'up' if net.failsafe == 'high' else 'down'} "
                        f"resistor from {name} to {expected_word}",
                    ),
                    where=Where(net=name),
                )
            )
    return out


def _tvs_standoffs(
    grounded: Grounded, reach: Mapping[str, Reach]
) -> list[RequirementResult]:
    """Verify stated TVS/ESD standoff voltages (v_rwm) exceed protected net maxima."""
    design = grounded.design
    grounds = {name for name, net in design.nets.items() if net.role == "ground"}
    nets_of: dict[str, set[str]] = {}
    for pin in grounded.pins:
        nets_of.setdefault(pin.ref, set()).add(pin.net)
    out: list[RequirementResult] = []
    for ref, part in sorted(design.components.items()):
        vrwm = part.quantity("v_rwm")
        if vrwm is None:
            continue
        checked = sorted(n for n in nets_of.get(ref, set()) if n not in grounds)
        failed: list[str] = []
        unsure: list[str] = []
        passed: list[str] = []
        for net in checked:
            r = reach.get(net)
            if r is None or r.high.value is None:
                unsure.append(f"{net}: upper voltage bound is not known")
            elif r.high.value > vrwm.value:
                failed.append(
                    f"{net} reaches {r.high.value:g} V ({r.high.basis}) above {ref} "
                    f"VRWM {vrwm.value:g} V"
                )
            else:
                passed.append(f"{net} <= {r.high.value:g} V (VRWM {vrwm.value:g} V)")
        if not checked:
            continue
        if failed:
            out.append(
                RequirementResult(
                    -1,
                    "tvs_standoff",
                    "fail",
                    f"{ref}: " + "; ".join(failed),
                    to_resolve=(
                        f"Choose protection with v_rwm above max voltage on {ref}",
                    ),
                    where=Where(ref=ref),
                )
            )
        elif unsure:
            out.append(
                RequirementResult(
                    -1,
                    "tvs_standoff",
                    "unverified",
                    f"{ref}: " + "; ".join(unsure),
                    missing=tuple(unsure),
                    to_resolve=(
                        f"State nominal/max voltages for {', '.join(checked)} "
                        f"to verify {ref} VRWM",
                    ),
                    where=Where(ref=ref),
                )
            )
        else:
            out.append(
                RequirementResult(
                    -1,
                    "tvs_standoff",
                    "pass",
                    f"{ref}: " + "; ".join(passed),
                    where=Where(ref=ref),
                )
            )
    return out


def _logic_levels(grounded: Grounded) -> list[RequirementResult]:
    """Check stated VOL/VOH and VIL/VIH thresholds on shared signal nets."""
    design = grounded.design
    on_net: dict[str, list[GroundedPin]] = {}
    for pin in grounded.pins:
        on_net.setdefault(pin.net, []).append(pin)
    out: list[RequirementResult] = []
    for net_name, pins in sorted(on_net.items()):
        net_obj = design.nets.get(net_name)
        if net_obj is None or net_obj.role != "signal":
            continue
        drivers = [
            p
            for p in pins
            if not is_terminal(
                design.components[p.ref].lib_id, design.components[p.ref].params
            )
            and p.pin.electrical_type
            in ("output", "bidirectional", "tri_state", "open_collector")
        ]
        receivers = [
            p
            for p in pins
            if not is_terminal(
                design.components[p.ref].lib_id, design.components[p.ref].params
            )
            and p.pin.electrical_type in ("input", "bidirectional")
        ]
        if not drivers or not receivers:
            continue
        failed: list[str] = []
        ok_pairs = 0
        for d in drivers:
            dp = design.components[d.ref]
            vol = dp.quantity("v_ol_max")
            voh = dp.quantity("v_oh_min")
            for r in receivers:
                if r.ref == d.ref:
                    continue
                rp = design.components[r.ref]
                vil = rp.quantity("v_il_max")
                vih = rp.quantity("v_ih_min")
                if vol is not None and vil is not None:
                    if vol.value > vil.value:
                        failed.append(
                            f"{d.ref} v_ol_max {vol.value:g} V > "
                            f"{r.ref} v_il_max {vil.value:g} V"
                        )
                    else:
                        ok_pairs += 1
                if (
                    d.pin.electrical_type != "open_collector"
                    and voh is not None
                    and vih is not None
                ):
                    if voh.value < vih.value:
                        failed.append(
                            f"{d.ref} v_oh_min {voh.value:g} V < "
                            f"{r.ref} v_ih_min {vih.value:g} V"
                        )
                    else:
                        ok_pairs += 1
        if failed:
            out.append(
                RequirementResult(
                    -1,
                    "logic_levels",
                    "fail",
                    f"{net_name}: " + "; ".join(failed),
                    to_resolve=(
                        f"Check logic voltage compatibility or swap buffer "
                        f"on {net_name}",
                    ),
                    where=Where(net=net_name),
                )
            )
        elif ok_pairs:
            out.append(
                RequirementResult(
                    -1,
                    "logic_levels",
                    "pass",
                    f"{net_name}: {ok_pairs} logic threshold check(s) satisfied",
                    where=Where(net=net_name),
                )
            )
    return out
