"""Lay out the numbers that decide between topologies for one supply.

A model choosing how to make a rail (a linear regulator, a buck, a boost,
a buck-boost, a charge pump, a resistor divider) is given, for each
candidate it names, the figures that decide the choice: dissipation and
junction temperature, efficiency, headroom, ripple, noise and part
count, each with its equation and source, at the end of the input range
where it is worst. Each requirement the candidate is proven to fail is
named; one the figures cannot settle is listed as open, with what to
supply. Nothing here picks a winner, and nothing is matched against a
known design: the comparison is the arithmetic alone.

Figures are nominal, at the ends of the stated input range. A figure
that needs a datasheet value not given is ``unverified`` with that value
named, never filled in; where the missing term can move the result only
one way, the figure is a bound and says which way. Tolerances are judged
later, by ``plan_design`` on the design that is built.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from kairo.calc.catalogue import CATALOGUE
from kairo.calc.engine import calculate
from kairo.calc.ldo import ldo_thermal
from kairo.calc.result import CalcResult, Given
from kairo.defaults import DEFAULT_AMBIENT, DEFAULT_SOURCE
from kairo.units import Quantity, QuantityError, parse_quantity

#: The topologies compared, each with the parameters a candidate may state.
TOPOLOGIES: dict[str, tuple[str, ...]] = {
    "linear": ("theta_ja", "t_j_max", "i_q", "v_dropout", "noise", "parts"),
    "buck": (
        "efficiency",
        "theta_ja",
        "t_j_max",
        "d_max",
        "f_sw",
        "l",
        "c",
        "esr",
        "i_limit",
        "ripple",
        "noise",
        "parts",
    ),
    "boost": (
        "efficiency",
        "theta_ja",
        "t_j_max",
        "d_max",
        "f_sw",
        "l",
        "i_limit",
        "ripple",
        "noise",
        "parts",
    ),
    "buck_boost": (
        "efficiency",
        "theta_ja",
        "t_j_max",
        "ripple",
        "noise",
        "parts",
    ),
    "charge_pump": (
        "gain",
        "r_out",
        "i_q",
        "theta_ja",
        "t_j_max",
        "ripple",
        "noise",
        "parts",
    ),
    "divider": ("r_top", "r_bottom"),
}
#: Other names a model may use for a topology.
ALIASES = {
    "ldo": "linear",
    "linear_regulator": "linear",
    "buck-boost": "buck_boost",
    "buckboost": "buck_boost",
    "resistor_divider": "divider",
    "charge-pump": "charge_pump",
}
#: The most candidates one comparison takes.
MAX_CANDIDATES = 8

# Each parameter's unit, and how to ask for it: what it is, and whether it
# comes from the part's datasheet or is the designer's choice.
_PARAMS: dict[str, tuple[str, str, bool]] = {
    "theta_ja": ("degC/W", "junction-to-ambient thermal resistance (theta_ja)", True),
    "t_j_max": ("degC", "highest allowed junction temperature (t_j_max)", True),
    "i_q": ("A", "quiescent current (i_q)", True),
    "v_dropout": ("V", "dropout voltage at this load (v_dropout)", True),
    "efficiency": (
        "%",
        "efficiency at this load and input (efficiency), from its efficiency graph",
        True,
    ),
    "d_max": ("%", "maximum duty cycle (d_max)", True),
    "f_sw": ("Hz", "least switching frequency (f_sw)", True),
    "i_limit": ("A", "least switch current limit (i_limit)", True),
    "gain": ("", "voltage gain (gain), such as 2 for a doubler", True),
    "r_out": ("ohm", "output resistance (r_out)", True),
    "noise": ("V", "output noise in V rms (noise), over the band asked for", True),
    "ripple": ("V", "output ripple, peak to peak (ripple)", True),
    "l": ("H", "inductor value (l)", False),
    "c": ("F", "output capacitance after DC bias (c)", False),
    "esr": ("ohm", "output capacitors' ESR (esr)", False),
    "r_top": ("ohm", "top resistor (r_top)", False),
    "r_bottom": ("ohm", "bottom resistor (r_bottom)", False),
    "parts": ("", "part count (parts)", True),
}
_BARE = frozenset({"", "ohm", "F", "H"})

_POWER = "conservation of power: input power is output power plus what is lost"
_KVL = "Kirchhoff's voltage law across the regulator"
_THETA = (
    "definition of the junction-to-ambient thermal resistance, "
    "theta_JA = (T_J - T_A) / P_D (JEDEC JESD51-2A)"
)
_CHARGE = (
    "conservation of charge: a charge pump of voltage gain n takes n times "
    "its output current from its input, plus its quiescent current"
)
_DIVIDER_SPREAD = (
    "Ohm's law: an unloaded divider's output is a fixed fraction of its "
    "input, so it spans the input's ratio; centred, the least half-spread "
    "is (Vin_max - Vin_min) / (Vin_max + Vin_min)"
)
_SWITCHER_TJ_NOTE = (
    "an upper limit: all of the converter's loss is put in the chip, while "
    "part of it is in the inductor, the capacitors and any diode"
)


@dataclass(frozen=True, slots=True)
class Requirements:
    """What the supply must do.

    Attributes:
        v_in_min: The lowest input voltage, in V.
        v_in_max: The highest input voltage, in V.
        v_out: The output voltage, in V, above zero.
        i_out: The most load current, in A.
        t_ambient: The highest ambient temperature, in degC; Kairo's default
            (`kairo.defaults.DEFAULT_AMBIENT`) where none is stated.
        v_out_tolerance: How far the output may stray, in percent.
        max_ripple: The most output ripple, peak to peak, in V.
        max_noise: The most output noise, in V rms.
        min_efficiency: The least efficiency, in percent.
    """

    v_in_min: Given
    v_in_max: Given
    v_out: Given
    i_out: Given
    t_ambient: Given | None = None
    v_out_tolerance: float | None = None
    max_ripple: Given | None = None
    max_noise: Given | None = None
    min_efficiency: float | None = None


@dataclass(frozen=True, slots=True)
class Candidate:
    """One way of making the supply.

    Attributes:
        topology: A key of `TOPOLOGIES`.
        label: What the caller calls it, such as a part number.
        params: The figures stated for it, each a `Given` whose origin
            says where it came from.
    """

    topology: str
    label: str
    params: Mapping[str, Given] = field(default_factory=dict[str, Given])


@dataclass(frozen=True, slots=True)
class Figure:
    """One number that decides a candidate.

    Attributes:
        status: ``ok``, ``bound`` (the value is a limit, ``bound`` says
            which way), ``unverified`` (no value) or ``not applicable``.
        value: The value, or ``None``.
        equation: The formula.
        source: Where the formula comes from.
        at: The conditions it was taken at, such as ``v_in 5.5 V``.
        bound: ``>=`` or ``<=`` for a bound.
        note: What a reader should know about it.
    """

    status: Literal["ok", "bound", "unverified", "not applicable"]
    value: Quantity | None = None
    equation: str = ""
    source: str = ""
    at: str = ""
    bound: Literal[">=", "<="] | None = None
    note: str = ""

    def text(self) -> str:
        """The value as a reader should see it, such as ``<= 92.1 degC``."""
        if self.value is None:
            return self.status
        shown = _show(self.value)
        return f"{self.bound} {shown}" if self.bound else shown

    def as_dict(self) -> dict[str, str]:
        """The figure as JSON-ready data, leaving out empty fields."""
        data = {
            "value": self.text(),
            "at": self.at,
            "equation": self.equation,
            "source": self.source,
            "note": self.note,
        }
        return {key: value for key, value in data.items() if value}


@dataclass(slots=True)
class _Sheet:
    req: Requirements
    candidate: Candidate
    figures: dict[str, Figure] = field(default_factory=dict[str, Figure])
    fails: list[str] = field(default_factory=list[str])
    meets: list[str] = field(default_factory=list[str])
    open: list[str] = field(default_factory=list[str])
    resolve: list[str] = field(default_factory=list[str])

    def param(self, name: str) -> Given | None:
        return self.candidate.params.get(name)

    def need(self, *names: str, ask: bool = True) -> bool:
        """Whether every named figure is given; asks for each one that is not."""
        absent = [n for n in names if self._value(n) is None]
        if ask:
            for name in absent:
                self.ask(name)
        return not absent

    def ask(self, name: str) -> None:
        if name == "t_ambient":
            line = "State the highest ambient temperature (t_ambient)"
        else:
            _, what, datasheet = _PARAMS[name]
            owner = self.candidate.label
            line = (
                f"Give {owner}'s {what} from its datasheet, with the page"
                if datasheet
                else f"State {owner}'s {what}"
            )
        if line not in self.resolve:
            self.resolve.append(line)

    def _value(self, name: str) -> Given | None:
        return self.req.t_ambient if name == "t_ambient" else self.param(name)

    def at_most(self, name: str, limit: Quantity | None, what: str) -> None:
        self._judge(name, limit, what, most=True)

    def at_least(self, name: str, limit: Quantity | None, what: str) -> None:
        self._judge(name, limit, what, most=False)

    def _judge(self, name: str, limit: Quantity | None, what: str, most: bool) -> None:
        if limit is None:
            return
        figure = self.figures[name]
        word = "at most" if most else "at least"
        wanted = f"{what} ({word} {_show(limit)})"
        if figure.value is None:
            self.open.append(f"{wanted}: {name} is not known")
            return
        value = figure.value.value
        beyond = value > limit.value if most else value < limit.value
        # A bound proves the true value lies on one side of it, so it
        # settles a limit only from that side.
        proves_beyond = figure.bound in (None, ">=" if most else "<=")
        proves_within = figure.bound in (None, "<=" if most else ">=")
        if beyond and proves_beyond:
            self.fails.append(f"{wanted}: {name} is {figure.text()}")
        elif not beyond and proves_within:
            self.meets.append(f"{wanted}: {name} is {figure.text()}")
        else:
            self.open.append(
                f"{wanted}: {name} is {figure.text()}, which does not settle it"
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.candidate.label,
            "topology": self.candidate.topology,
            "fails": self.fails,
            "open": self.open,
            "meets": self.meets,
            "to_resolve": self.resolve,
            "figures": {name: f.as_dict() for name, f in self.figures.items()},
        }


def compare_options(
    requirements: Requirements, candidates: Sequence[Candidate]
) -> dict[str, Any]:
    """Compute, for each candidate topology, the figures that decide it.

    For each candidate: its dissipation and junction temperature, its
    efficiency, its headroom or duty cycle, its ripple and noise where a
    figure is given, and its part count; each requirement it is proven to
    fail (``fails``), proven to meet (``meets``), or that its figures
    cannot settle (``open``); and what to supply (``to_resolve``). No
    candidate is chosen.

    Sources: each figure names its own. The linear regulator's come from
    `kairo.calc.ldo.ldo_thermal`; the buck's and boost's duty cycle,
    ripple and switch current from the catalogue's entries for Texas
    Instruments SLVA477C and SLVA372D; a switcher's loss from conservation
    of power; a charge pump's input current from conservation of charge.

    Args:
        requirements: What the supply must do.
        candidates: The topologies to compare, as the caller names them.

    Returns:
        The requirements as read, how the figures were taken, and one
        entry per candidate in the order given.

    Raises:
        ValueError: If a topology is unknown, a parameter does not belong
            to its topology, there are no candidates or too many, or the
            requirements are not those of a supply (output at or below
            zero, a negative load, an input range upside down).
    """
    if not candidates:
        raise ValueError("name at least one candidate topology")
    if len(candidates) > MAX_CANDIDATES:
        raise ValueError(f"compare at most {MAX_CANDIDATES} candidates at a time")
    req = requirements
    if req.v_out.number <= 0:
        raise ValueError("v_out must be above zero; a negative rail is not covered")
    if req.i_out.number < 0:
        raise ValueError("i_out is negative")
    if req.v_in_min.number <= 0 or req.v_in_min.number > req.v_in_max.number:
        raise ValueError("v_in must be above zero, with its min no higher than its max")
    sheets: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.topology not in TOPOLOGIES:
            raise ValueError(
                f"{candidate.label}: no topology {candidate.topology!r}; the "
                f"topologies are {', '.join(TOPOLOGIES)}"
            )
        allowed = TOPOLOGIES[candidate.topology]
        extra = sorted(set(candidate.params) - set(allowed))
        if extra:
            raise ValueError(
                f"{candidate.label}: a {candidate.topology} takes "
                f"{', '.join(allowed)}; it was also given {', '.join(extra)}"
            )
        sheet = _Sheet(req, candidate)
        _WORK[candidate.topology](sheet)
        sheets.append(sheet.as_dict())
    return {
        "requirements": _requirements_text(req),
        "basis": (
            "Nominal figures at the end of the input range where each is "
            "worst; tolerances are judged later by analyze (action 'plan'). No "
            "candidate "
            "is chosen here: choose from the fails and the figures, and say "
            "which was chosen and why."
        ),
        "candidates": sheets,
    }


def read_requirements(raw: Mapping[str, Any]) -> Requirements:
    """Read requirements written as text with units.

    Args:
        raw: ``v_in`` (one voltage, or ``{min, max}``), ``v_out``,
            ``i_out``, and optionally ``t_ambient``, ``v_out_tolerance``
            (percent), ``max_ripple``, ``max_noise`` and
            ``min_efficiency`` (percent).

    Returns:
        The requirements.

    Raises:
        ValueError: If a value is missing, unknown or not a quantity.
    """
    known = {
        "v_in",
        "v_out",
        "i_out",
        "t_ambient",
        "v_out_tolerance",
        "max_ripple",
        "max_noise",
        "min_efficiency",
    }
    extra = sorted(set(raw) - known)
    if extra:
        raise ValueError(
            f"requirements take {', '.join(sorted(known))}; not {', '.join(extra)}"
        )
    for key in ("v_in", "v_out", "i_out"):
        if raw.get(key) in (None, ""):
            raise ValueError(f"requirements need {key}")
    v_in = raw["v_in"]
    if isinstance(v_in, Mapping):
        ends = cast("Mapping[str, Any]", v_in)
        low, high = ends.get("min"), ends.get("max")
        if low is None or high is None:
            raise ValueError("v_in as a range needs both min and max")
    else:
        low = high = v_in

    def stated(key: str, text: Any, unit: str) -> Given:
        return Given(key, _quantity(key, text, unit), origin="requirement")

    def optional(key: str, unit: str) -> Given | None:
        return None if raw.get(key) is None else stated(key, raw[key], unit)

    def percent(key: str) -> float | None:
        given = optional(key, "%")
        return None if given is None else given.number

    return Requirements(
        v_in_min=stated("v_in_min", low, "V"),
        v_in_max=stated("v_in_max", high, "V"),
        v_out=stated("v_out", raw["v_out"], "V"),
        i_out=stated("i_out", raw["i_out"], "A"),
        t_ambient=optional("t_ambient", "degC")
        or Given(
            "t_ambient",
            Quantity(DEFAULT_AMBIENT, "degC"),
            origin=f"{DEFAULT_SOURCE}: the top of the industrial range",
        ),
        v_out_tolerance=percent("v_out_tolerance"),
        max_ripple=optional("max_ripple", "V"),
        max_noise=optional("max_noise", "V"),
        min_efficiency=percent("min_efficiency"),
    )


def read_candidate(raw: Mapping[str, Any]) -> Candidate:
    """Read one candidate written as text with units.

    Args:
        raw: ``topology``, optionally ``label``, and ``params``: each a
            value as text, or ``{value, source}`` with the datasheet page.

    Returns:
        The candidate.

    Raises:
        ValueError: If the topology or a parameter is unknown, or a value
            is not a quantity in the parameter's unit.
    """
    name = str(raw.get("topology", "")).strip().lower().replace(" ", "_")
    topology = ALIASES.get(name, name)
    label = str(raw.get("label") or topology)
    if topology not in TOPOLOGIES:
        raise ValueError(
            f"{label}: no topology {name!r}; the topologies are {', '.join(TOPOLOGIES)}"
        )
    params: dict[str, Given] = {}
    raw_params = cast("Mapping[str, Any]", raw.get("params") or {})
    for key, value in raw_params.items():
        if key not in _PARAMS:
            raise ValueError(
                f"{label}: no parameter {key!r}; a {topology} takes "
                f"{', '.join(TOPOLOGIES[topology])}"
            )
        item = (
            cast("Mapping[str, Any]", value)
            if isinstance(value, Mapping)
            else {"value": value}
        )
        unit = _PARAMS[key][0]
        params[key] = Given(
            key,
            _quantity(f"{label} {key}", item.get("value", ""), unit),
            origin=str(item.get("source", "")),
            ref=label,
        )
    return Candidate(topology, label, params)


def _quantity(key: str, text: Any, unit: str) -> Quantity:
    try:
        return parse_quantity(str(text), unit, bare=unit in _BARE)
    except QuantityError as exc:
        raise ValueError(f"{key}: {exc}") from exc


# The topologies.


def _linear(s: _Sheet) -> None:
    req = s.req
    if req.v_out.number > req.v_in_max.number:
        s.fails.append(
            "a linear regulator steps down only: v_out is above v_in_max; "
            "nothing else is computed"
        )
        _parts(s, 3, "the regulator and its input and output capacitors")
        return
    hot = ldo_thermal(
        req.v_in_max,
        req.v_out,
        req.i_out,
        theta_ja=s.param("theta_ja"),
        t_ambient=req.t_ambient,
        i_q=s.param("i_q"),
        ref=s.candidate.label,
    )
    at_max = f"v_in {_show(req.v_in_max.value)}"
    if s.param("i_q") is None:
        s.ask("i_q")
    s.figures["dissipation"] = _figure(hot["ldo_dissipation"], at_max)
    junction = _figure(hot["ldo_junction_temperature"], at_max)
    s.figures["junction_temperature"] = junction
    if junction.value is None:
        s.need("theta_ja", "t_ambient")
    _junction_limit(s)
    if "ldo_efficiency" in hot:
        s.figures["efficiency"] = _figure(hot["ldo_efficiency"], at_max)
        _efficiency_limit(s)

    # Headroom is least at the lowest input. With no dropout voltage the
    # term left out only lowers it, so Vin - Vout is an upper limit.
    dropout = s.param("v_dropout")
    room = req.v_in_min.number - req.v_out.number
    if dropout is None:
        s.ask("v_dropout")
    s.figures["headroom"] = Figure(
        "ok" if dropout else "bound",
        Quantity(room - (dropout.number if dropout else 0.0), "V"),
        "headroom = Vin_min - Vout - Vdropout",
        _KVL,
        f"v_in {_show(req.v_in_min.value)}",
        None if dropout else "<=",
    )
    s.at_least("headroom", Quantity(0.0, "V"), "stays out of dropout")
    s.figures["ripple"] = Figure(
        "not applicable",
        note=(
            "it does not switch, so it adds no ripple of its own; ripple on "
            "its input reaches the output reduced by its PSRR, not computed here"
        ),
    )
    _noise(s)
    _parts(s, 3, "the regulator and its input and output capacitors")


def _buck(s: _Sheet) -> None:
    req = s.req
    parts = "the converter, its inductor and its input and output capacitors"
    if req.v_out.number >= req.v_in_min.number:
        s.fails.append(
            "a buck steps down only: v_out is not below v_in_min; nothing "
            "else is computed"
        )
        _parts(s, 4, parts)
        return
    efficiency = _switcher_power(s)
    low, high = req.v_in_min, req.v_in_max
    if efficiency is not None:
        s.figures["duty_cycle"] = _catalogue(
            "buck_duty_cycle",
            {"v_out": req.v_out, "v_in": low, "efficiency": efficiency},
            f"v_in {_show(low.value)}",
        )
        _duty_limit(s)
    else:
        s.figures["duty_cycle"] = _unverified("buck_duty_cycle")
    # The ripple current is greatest at the highest input. Its figures are
    # asked for only where a limit on ripple or switch current needs them.
    wanted = req.max_ripple is not None or s.param("i_limit") is not None
    if s.need("f_sw", "l", ask=wanted):
        ripple = _catalogue(
            "buck_ripple_current",
            {"v_out": req.v_out, "v_in": high, **_given(s, "f_sw", "l")},
            f"v_in {_show(high.value)}",
        )
        s.figures["ripple_current"] = ripple
        s.figures["peak_switch_current"] = _catalogue(
            "buck_peak_switch_current",
            {"ripple": _as_given("ripple", ripple), "i_out": req.i_out},
            f"v_in {_show(high.value)}",
        )
        _current_limit(s)
        stated = s.param("ripple")
        if stated is None and s.need("esr", "c", ask=req.max_ripple is not None):
            output = _catalogue(
                "buck_output_ripple",
                {
                    "ripple": _as_given("ripple", ripple),
                    **_given(s, "esr", "f_sw", "c"),
                },
                f"v_in {_show(high.value)}",
            )
            # The note's two terms peak at different moments, so their sum
            # is no less than the ripple itself.
            s.figures["ripple"] = Figure(
                "bound",
                output.value,
                output.equation,
                output.source,
                output.at,
                "<=",
            )
        else:
            s.figures["ripple"] = _stated_ripple(s)
    else:
        s.figures["ripple_current"] = _unverified("buck_ripple_current")
        s.figures["ripple"] = _stated_ripple(s)
    s.at_most("ripple", _limit(req.max_ripple), "ripple")
    _noise(s)
    _parts(s, 4, parts)


def _boost_peak_over_input(s: _Sheet, efficiency: Given) -> tuple[Figure, Figure]:
    """A boost's inductor ripple and peak switch current where the peak is greatest.

    SLVA372D (equations 1, 2 and 4) takes them at the lowest input, where
    the output current's share, Iout / (1 - D), is greatest. The ripple,
    Vin * D / (fsw * L) with D = 1 - Vin * efficiency / Vout, is greatest
    at Vin = Vout / (2 * efficiency) instead, so with a light load the
    peak can be greatest there or at the highest input. Each of those
    inputs within the range is worked out and the greatest peak kept.
    """
    req = s.req
    low, high = req.v_in_min, req.v_in_max
    points = [low]
    if high.number > low.number:
        points.append(high)
    crest = req.v_out.number / (2.0 * efficiency.number)
    if low.number < crest < high.number:
        points.append(Given("v_in", Quantity(crest, "V"), "where the ripple peaks"))
    best: tuple[Figure, Figure] | None = None
    for v_in in points:
        at = f"v_in {_show(v_in.value)}"
        duty = _catalogue(
            "boost_duty_cycle",
            {"v_in": v_in, "efficiency": efficiency, "v_out": req.v_out},
            at,
        )
        if duty.value is None:
            continue
        ripple = _catalogue(
            "boost_inductor_ripple",
            {"v_in": v_in, "duty": _as_given("duty", duty), **_given(s, "f_sw", "l")},
            at,
        )
        if ripple.value is None:
            continue
        peak = _catalogue(
            "boost_peak_switch_current",
            {
                "ripple": _as_given("ripple", ripple),
                "i_out": req.i_out,
                "duty": _as_given("duty", duty),
            },
            at,
        )
        if peak.value is None:
            continue
        if (
            best is None
            or best[1].value is None
            or peak.value.value > best[1].value.value
        ):
            best = (ripple, peak)
    if best is None:
        return (
            _unverified("boost_inductor_ripple"),
            _unverified("boost_peak_switch_current"),
        )
    return best


def _boost(s: _Sheet) -> None:
    req = s.req
    parts = (
        "the converter, its inductor and its input and output capacitors, "
        "and a diode where it has no synchronous rectifier"
    )
    if req.v_out.number <= req.v_in_max.number:
        s.fails.append(
            "a boost steps up only: v_out is not above v_in_max, and above "
            "v_out its input passes straight through; nothing else is computed"
        )
        _parts(s, 4, parts)
        return
    efficiency = _switcher_power(s)
    # SLVA372D takes the duty cycle and switch current at the lowest input.
    low = req.v_in_min
    at_low = f"v_in {_show(low.value)}"
    if efficiency is None:
        s.figures["duty_cycle"] = _unverified("boost_duty_cycle")
        s.figures["peak_switch_current"] = _unverified("boost_peak_switch_current")
    else:
        duty = _catalogue(
            "boost_duty_cycle",
            {"v_in": low, "efficiency": efficiency, "v_out": req.v_out},
            at_low,
        )
        s.figures["duty_cycle"] = duty
        _duty_limit(s)
        if s.need("f_sw", "l", ask=s.param("i_limit") is not None):
            ripple, peak = _boost_peak_over_input(s, efficiency)
            s.figures["ripple_current"] = ripple
            s.figures["peak_switch_current"] = peak
            _current_limit(s)
        else:
            s.figures["peak_switch_current"] = _unverified("boost_peak_switch_current")
    s.figures["ripple"] = _stated_ripple(s)
    s.at_most("ripple", _limit(req.max_ripple), "ripple")
    _noise(s)
    _parts(s, 4, parts)


def _buck_boost(s: _Sheet) -> None:
    _switcher_power(s)
    s.figures["ripple"] = _stated_ripple(s)
    s.at_most("ripple", _limit(s.req.max_ripple), "ripple")
    _noise(s)
    _parts(
        s,
        4,
        "a converter with its switches inside, its inductor and its input "
        "and output capacitors",
    )


def _charge_pump(s: _Sheet) -> None:
    req = s.req
    parts = (
        "the chip, at least one flying capacitor, and its input and output capacitors"
    )
    gain = s.param("gain")
    if gain is None or gain.number <= 0:
        s.ask("gain")
        for name in ("dissipation", "junction_temperature", "efficiency", "headroom"):
            s.figures[name] = Figure("unverified", note="needs the pump's gain")
        _parts(s, 4, parts)
        return
    n = gain.number
    i_q = s.param("i_q")
    if i_q is None:
        s.ask("i_q")
    q = i_q.number if i_q else 0.0
    v_out, i_out = req.v_out.number, req.i_out.number
    high, low = req.v_in_max.number, req.v_in_min.number
    at_max = f"v_in {_show(req.v_in_max.value)}"
    # Loss and efficiency are worst at the highest input: the pump takes
    # the same multiple of the current whatever the input.
    loss = high * (n * i_out + q) - v_out * i_out
    s.figures["dissipation"] = Figure(
        "ok" if i_q else "bound",
        Quantity(loss, "W"),
        "P = Vin * (n * Iout + Iq) - Vout * Iout",
        _CHARGE,
        at_max,
        None if i_q else ">=",
    )
    if i_q and s.need("theta_ja", "t_ambient"):
        theta, ambient = s.param("theta_ja"), req.t_ambient
        assert theta is not None and ambient is not None
        s.figures["junction_temperature"] = Figure(
            "bound",
            Quantity(ambient.number + loss * theta.number, "degC"),
            "TJ = TA + P * theta_JA",
            _THETA,
            at_max,
            "<=",
            "an upper limit: part of the loss is in the flying capacitor's resistance",
        )
    else:
        s.need("theta_ja", "t_ambient")
        s.figures["junction_temperature"] = Figure(
            "unverified", note="needs the quiescent current, theta_ja and t_ambient"
        )
    _junction_limit(s)
    if high > 0 and (i_out > 0 or q > 0):
        s.figures["efficiency"] = Figure(
            "ok" if i_q else "bound",
            Quantity(100.0 * v_out * i_out / (high * (n * i_out + q)), "%"),
            "efficiency = Vout * Iout / (Vin * (n * Iout + Iq))",
            _CHARGE,
            at_max,
            None if i_q else "<=",
        )
        _efficiency_limit(s)
    # Headroom is least at the lowest input; the drop across the output
    # resistance only lowers it.
    r_out = s.param("r_out")
    if r_out is None:
        s.ask("r_out")
    s.figures["headroom"] = Figure(
        "ok" if r_out else "bound",
        Quantity(n * low - v_out - (i_out * r_out.number if r_out else 0.0), "V"),
        "headroom = n * Vin_min - Iout * Rout - Vout",
        "the pump's ideal output n * Vin less the drop across its output resistance",
        f"v_in {_show(req.v_in_min.value)}",
        None if r_out else "<=",
    )
    s.at_least("headroom", Quantity(0.0, "V"), "reaches v_out")
    s.figures["ripple"] = _stated_ripple(s)
    s.at_most("ripple", _limit(req.max_ripple), "ripple")
    _noise(s)
    _parts(s, 4, parts)


def _divider(s: _Sheet) -> None:
    req = s.req
    low, high = req.v_in_min.number, req.v_in_max.number
    s.figures["output_spread"] = Figure(
        "bound",
        Quantity(100.0 * (high - low) / (high + low), "%"),
        "spread = (Vin_max - Vin_min) / (Vin_max + Vin_min)",
        _DIVIDER_SPREAD,
        bound=">=",
        note="the least it can be, whatever the resistors; a load only adds to it",
    )
    if req.v_out_tolerance is None:
        s.open.append(
            "v_out_tolerance is not stated, so the divider's spread is not judged"
        )
    else:
        s.at_most(
            "output_spread", Quantity(req.v_out_tolerance, "%"), "v_out tolerance"
        )
    if req.i_out.number > 0 and s.need("r_top", "r_bottom"):
        load = Given(
            "r_load",
            Quantity(req.v_out.number / req.i_out.number, "ohm"),
            "v_out / i_out",
        )
        resistors = _given(s, "r_top", "r_bottom")
        for name, end in (("output_low", req.v_in_min), ("output_high", req.v_in_max)):
            s.figures[name] = _catalogue(
                "divider_output_loaded",
                {"vin": end, **resistors, "r_load": load},
                f"v_in {_show(end.value)}",
            )
        tolerance = req.v_out_tolerance
        if tolerance is not None:
            share = tolerance / 100.0
            s.at_least(
                "output_low", Quantity(req.v_out.number * (1 - share), "V"), "v_out"
            )
            s.at_most(
                "output_high", Quantity(req.v_out.number * (1 + share), "V"), "v_out"
            )
        top = resistors["r_top"].number
        out = s.figures["output_high"].value
        assert out is not None
        drawn = high * (high - out.value) / top
        delivered = out.value * out.value / load.number
        at_max = f"v_in {_show(req.v_in_max.value)}"
        s.figures["dissipation"] = Figure(
            "ok",
            Quantity(drawn - delivered, "W"),
            "P = Vin * (Vin - Vout) / Rtop - Vout^2 / Rload",
            _POWER,
            at_max,
        )
        s.figures["efficiency"] = Figure(
            "ok",
            Quantity(100.0 * delivered / drawn, "%"),
            "efficiency = (Vout^2 / Rload) / (Vin * (Vin - Vout) / Rtop)",
            _POWER,
            at_max,
        )
        _efficiency_limit(s)
    s.figures["load_model"] = Figure(
        "not applicable",
        note=(
            "the load is taken as a resistor v_out / i_out; a load that draws a "
            "set current moves the output further, and a divider has no regulation"
        ),
    )
    s.figures["parts"] = Figure("ok", Quantity(2, ""), source="two resistors")


_WORK = {
    "linear": _linear,
    "buck": _buck,
    "boost": _boost,
    "buck_boost": _buck_boost,
    "charge_pump": _charge_pump,
    "divider": _divider,
}


# What the topologies share.


def _switcher_power(s: _Sheet) -> Given | None:
    """Add a switcher's loss, junction temperature, efficiency and input current.

    Returns:
        The efficiency as a fraction, for the formulas that take one, or
        ``None`` when it was not given.
    """
    req = s.req
    stated = s.param("efficiency")
    if stated is None or not 0 < stated.number <= 100:
        s.ask("efficiency")
        for name in (
            "dissipation",
            "junction_temperature",
            "efficiency",
            "input_current",
        ):
            s.figures[name] = Figure("unverified", note="needs the efficiency")
        _junction_limit(s)
        if req.min_efficiency is not None:
            s.open.append("efficiency: not known")
        return None
    eta = stated.number / 100.0
    efficiency = Given("efficiency", Quantity(eta, ""), stated.origin, stated.ref)
    p_out = req.v_out.number * req.i_out.number
    loss = p_out * (1.0 / eta - 1.0)
    at = f"efficiency {_show(stated.value)}"
    s.figures["dissipation"] = Figure(
        "ok",
        Quantity(loss, "W"),
        "P = Vout * Iout * (1 / efficiency - 1)",
        _POWER,
        at,
        note="the whole converter's loss, inductor and capacitors included",
    )
    theta, ambient = s.param("theta_ja"), req.t_ambient
    if s.need("theta_ja", "t_ambient"):
        assert theta is not None and ambient is not None
        s.figures["junction_temperature"] = Figure(
            "bound",
            Quantity(ambient.number + loss * theta.number, "degC"),
            "TJ = TA + P * theta_JA",
            _THETA,
            at,
            "<=",
            _SWITCHER_TJ_NOTE,
        )
    else:
        s.figures["junction_temperature"] = Figure(
            "unverified", note="needs theta_ja and t_ambient"
        )
    _junction_limit(s)
    s.figures["efficiency"] = Figure("ok", stated.value, source=_stated(stated))
    _efficiency_limit(s)
    s.figures["input_current"] = _catalogue(
        "switcher_input_current",
        {
            "v_out": req.v_out,
            "i_out": req.i_out,
            "efficiency": efficiency,
            "v_in": req.v_in_min,
        },
        f"v_in {_show(req.v_in_min.value)}",
    )
    return efficiency


def _junction_limit(s: _Sheet) -> None:
    ambient = s.req.t_ambient
    figure = s.figures["junction_temperature"]
    if ambient is not None and ambient.origin.startswith(DEFAULT_SOURCE):
        said = f"at {ambient.number:g} degC, Kairo's default ambient; state t_ambient"
        s.figures["junction_temperature"] = replace(
            figure, note=f"{figure.note}; {said}" if figure.note else said
        )
    limit = s.param("t_j_max")
    if limit is None:
        s.ask("t_j_max")
        if s.figures["junction_temperature"].value is not None:
            s.open.append("junction temperature: t_j_max is not given")
        return
    s.at_most("junction_temperature", limit.value, "junction temperature")


def _efficiency_limit(s: _Sheet) -> None:
    if s.req.min_efficiency is not None:
        s.at_least("efficiency", Quantity(s.req.min_efficiency, "%"), "efficiency")


def _duty_limit(s: _Sheet) -> None:
    # The catalogue gives a duty cycle as a fraction; d_max is in percent.
    duty = s.figures["duty_cycle"]
    if duty.value is not None:
        s.figures["duty_cycle"] = Figure(
            "ok",
            Quantity(100.0 * duty.value.value, "%"),
            duty.equation,
            duty.source,
            duty.at,
        )
    limit = s.param("d_max")
    if limit is None:
        s.ask("d_max")
        return
    s.at_most("duty_cycle", limit.value, "duty cycle within d_max")


def _current_limit(s: _Sheet) -> None:
    limit = s.param("i_limit")
    if limit is None:
        s.ask("i_limit")
        return
    s.at_most("peak_switch_current", limit.value, "switch current within i_limit")


def _noise(s: _Sheet) -> None:
    noise = s.param("noise")
    if noise is not None:
        s.figures["noise"] = Figure("ok", noise.value, source=_stated(noise))
    elif s.req.max_noise is not None:
        s.ask("noise")
        s.figures["noise"] = Figure("unverified")
    else:
        return
    s.at_most("noise", _limit(s.req.max_noise), "noise")


def _stated_ripple(s: _Sheet) -> Figure:
    ripple = s.param("ripple")
    if ripple is not None:
        return Figure("ok", ripple.value, source=_stated(ripple))
    if s.req.max_ripple is not None:
        s.ask("ripple")
    return Figure(
        "unverified",
        note="Kairo has no sourced output-ripple formula with the figures given",
    )


def _parts(s: _Sheet, least: int, what: str) -> None:
    stated = s.param("parts")
    if stated is not None:
        s.figures["parts"] = Figure(
            "ok", Quantity(round(stated.number), ""), source=_stated(stated)
        )
        return
    s.figures["parts"] = Figure(
        "bound",
        Quantity(least, ""),
        source=f"the power path: {what}",
        bound=">=",
        note="the datasheet's application circuit may add more",
    )


def _catalogue(name: str, inputs: Mapping[str, Given], at: str) -> Figure:
    result = calculate(name, inputs)
    return _figure(result, at)


def _figure(result: CalcResult, at: str) -> Figure:
    if result.value is None:
        return Figure("unverified", equation=result.equation, source=result.source)
    return Figure(
        "bound" if result.bound else "ok",
        result.value,
        result.equation,
        result.source,
        at,
        result.bound,
    )


def _unverified(name: str) -> Figure:
    calc = CATALOGUE[name]
    return Figure("unverified", equation=calc.equation, source=calc.source)


def _as_given(name: str, figure: Figure) -> Given:
    assert figure.value is not None
    return Given(name, figure.value, "computed")


def _given(s: _Sheet, *names: str) -> dict[str, Given]:
    found = {name: s.param(name) for name in names}
    return {name: given for name, given in found.items() if given is not None}


def _stated(given: Given) -> str:
    return f"stated: {given.origin}" if given.origin else "stated, with no source"


def _limit(given: Given | None) -> Quantity | None:
    return None if given is None else given.value


def _show(value: Quantity) -> str:
    return f"{value.value:.4g} {value.unit}".rstrip()


def _requirements_text(req: Requirements) -> dict[str, str]:
    shown = {
        "v_in": f"{_show(req.v_in_min.value)} to {_show(req.v_in_max.value)}",
        "v_out": _show(req.v_out.value),
        "i_out": _show(req.i_out.value),
    }
    optional: dict[str, Quantity | None] = {
        "t_ambient": req.t_ambient.value if req.t_ambient else None,
        "v_out_tolerance": None
        if req.v_out_tolerance is None
        else Quantity(req.v_out_tolerance, "%"),
        "max_ripple": _limit(req.max_ripple),
        "max_noise": _limit(req.max_noise),
        "min_efficiency": None
        if req.min_efficiency is None
        else Quantity(req.min_efficiency, "%"),
    }
    shown.update({k: _show(v) for k, v in optional.items() if v is not None})
    return shown
