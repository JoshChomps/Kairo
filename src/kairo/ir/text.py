"""A design written as lines of text, for a model that writes JSON poorly.

Small models given Kairo's JSON shape got the nesting wrong far more often
than the circuit: a pin joined straight to a pin, a list where an object
goes, one brace too many. The same design as lines needs no nesting::

    design led_indicator
    policy margins=stated
    net +5V power 5V: J1.Pin_1 R1.1
    net GND ground: J1.Pin_2 D1.K
    net LED_A: R1.2 D1.A
    J1 Connector:Conn_01x02_Pin
    R1 resistor 330 0603 tolerance=1% p_rating=0.1W
    D1 led 0603 v_f=2.0V v_f_tolerance=10%
    req max_component_power component=R1 derating=50%

A part is written by generic kind (``resistor``) and package (``0603``),
which `kairo.ir.kinds` turns into KiCad's names, or by its exact library
id. Text and design convert both ways with nothing lost: `write_text`
then `read_text` gives the same design. Every problem is reported with
its line number, all of them at once.

The format is described for people and other programs in
``docs/reference/design-text.md``.
"""

from __future__ import annotations

import json
import re
import types
from dataclasses import dataclass, field
from typing import Any, Literal, Union, cast, get_args, get_origin

from pydantic import BaseModel

from kairo.ir.kinds import Kind, kind_of_symbol, kinds
from kairo.ir.models import (
    PARAMETERS,
    USER_STATED,
    Board,
    Component,
    Design,
    Load,
    Net,
    Placement,
    Policy,
    Requirement,
    Sheet,
    TitleBlock,
    meant_parameter,
)
from kairo.units import Quantity

#: Sections written as ``word key=value ...``; a word may come on several
#: lines, whose keys are joined.
_SECTIONS: dict[str, type[BaseModel]] = {
    "policy": Policy,
    "placement": Placement,
    "title_block": TitleBlock,
    "board": Board,
}
#: Words that start a line. Any other first word is a part's reference.
KEYWORDS = frozenset(
    {"design", "kicad", "net", "nc", "part", "load", "req", "block", "sheet"}
    | set(_SECTIONS)
)
_ROLES = ("power", "ground", "signal")
#: What a parameter's value may end with to mark it a datasheet limit.
_LIMIT_MARKS = {"/max": "max", "/min": "min", "/limit": None}
#: The keys a part line takes besides its parameters.
_PART_KEYS = ("lib", "fp", "pkg", "value", "unit", "source", "limits", "pin_ratings")
#: The text form in one line, for a refusal to end with.
TEXT_SHAPE = (
    "A design as text is one statement a line: 'design NAME', then "
    "'net NAME [power 5V|ground]: REF.PIN REF.PIN', then "
    "'REF KIND [VALUE] [PACKAGE] [param=value ...]' (KIND is resistor, "
    "capacitor, led and the like, or a library id such as Device:R), then "
    "'req TYPE key=value ...' and 'block NAME: REF REF'"
)
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BARE = re.compile(r"[^\s\"\\]+")


def _requirement_types() -> dict[str, type[BaseModel]]:
    union = get_args(Requirement)[0]
    out: dict[str, type[BaseModel]] = {}
    for cls in get_args(union):
        model = cast("type[BaseModel]", cls)
        out[get_args(model.model_fields["type"].annotation)[0]] = model
    return out


_REQUIREMENTS = _requirement_types()


class TextError(ValueError):
    """A design's text that could not be read, with every problem by line.

    Attributes:
        problems: Each problem as its line number and what is wrong.
    """

    def __init__(self, problems: list[tuple[int, str]]) -> None:
        """Keep the problems; the message lists them all."""
        self.problems = problems
        super().__init__("; ".join(f"line {n}: {what}" for n, what in problems))


@dataclass
class ReadText:
    """A design read from text, not yet validated.

    Attributes:
        design: The design as JSON-ready data, as a design sent as JSON is.
        lines: Where each part of it was written, keyed by its place in
            the design (``("components", "R1")``), for reporting a
            validation error by line.
    """

    design: dict[str, Any]
    lines: dict[tuple[str | int, ...], int] = field(
        default_factory=dict[tuple[str | int, ...], int]
    )

    def line_of(self, loc: tuple[str | int, ...]) -> int | None:
        """The line that wrote a place in the design, or ``None``.

        Args:
            loc: The place, as a validation error gives it.

        Returns:
            The line of the longest part of it that a line wrote.
        """
        for end in range(len(loc), 0, -1):
            found = self.lines.get(tuple(loc[:end]))
            if found is not None:
                return found
        return None


def is_text(value: str) -> bool:
    """Whether a design sent as a string is this text rather than JSON."""
    return not value.lstrip().startswith(("{", "["))


# Reading


@dataclass
class _Token:
    text: str
    key: str | None = None
    value: Any = None
    quoted: bool = False
    from_json: bool = False
    colon: bool = False


class _LineError(Exception):
    pass


def _tokens(line: str) -> list[_Token]:
    r"""Split a line at white space, reading quotes and JSON values.

    A token in double quotes may hold spaces, with ``\"`` and ``\\``
    for a quote and a backslash. A value after ``key=`` that starts with
    ``{`` or ``[`` is read as JSON up to its closing bracket. A token
    ending in an unquoted colon has it taken off and marked.
    """
    out: list[_Token] = []
    i, n = 0, len(line)
    while i < n:
        if line[i].isspace():
            i += 1
            continue
        token = _Token("")
        text: list[str] = []
        while i < n and not line[i].isspace():
            char = line[i]
            if char == '"':
                i += 1
                while i < n and line[i] != '"':
                    if line[i] == "\\" and i + 1 < n and line[i + 1] in '"\\':
                        i += 1
                    text.append(line[i])
                    i += 1
                if i >= n:
                    raise _LineError("a quote is not closed")
                i += 1
                token.quoted = True
                continue
            if char == "=" and token.key is None and _KEY.fullmatch("".join(text)):
                token.key, text = "".join(text), []
                i += 1
                if i < n and line[i] in "{[":
                    try:
                        token.value, i = json.JSONDecoder().raw_decode(line, i)
                    except json.JSONDecodeError as exc:
                        raise _LineError(
                            f"{token.key}: the value is not JSON: {exc.msg} at "
                            f"column {exc.pos + 1}"
                        ) from exc
                    token.from_json = True
                continue
            if char == ":" and (i + 1 == n or line[i + 1].isspace()):
                token.colon = True
                i += 1
                break
            text.append(char)
            i += 1
        if token.from_json:
            if text:
                raise _LineError(f"{token.key}: text follows its JSON value")
            token.text = f"{token.key}="
        else:
            token.text = "".join(text)
            if token.key is not None:
                token.value = token.text
                token.text = f"{token.key}={token.text}"
        out.append(token)
    return out


def _unknown_key(ref: str, key: str, value: object) -> str:
    meant = meant_parameter(key)
    if meant == "value":
        return (
            f"{ref} has no {key!r}: a part's resistance, capacitance or "
            f"inductance is its value, written bare after the kind "
            f"({ref} KIND {value}) or as value={value}"
        )
    if meant is not None:
        return f"{ref} has no {key!r}; write it as {meant}="
    return (
        f"{ref} has no {key!r}: a part takes {', '.join(_PART_KEYS)} "
        "and the parameters library (action 'schema', part 'design') lists"
    )


def _bare(token: _Token, what: str) -> str:
    if token.key is not None:
        raise _LineError(f"{what} comes before any key=value; got {token.text!r}")
    return token.text


def _split_at_colon(tokens: list[_Token]) -> tuple[list[_Token], list[_Token] | None]:
    for at, token in enumerate(tokens):
        if token.colon:
            return tokens[: at + 1], tokens[at + 1 :]
    return tokens, None


def _pins(tokens: list[_Token], what: str) -> list[str]:
    out: list[str] = []
    for token in tokens:
        if token.key is not None or token.colon:
            raise _LineError(f"{what} lists only REF.PIN after its colon")
        out.append(token.text)
    return out


def _flatten(annotation: Any) -> list[Any]:
    if get_origin(annotation) in (Union, types.UnionType):
        return [a for arg in get_args(annotation) for a in _flatten(arg)]
    return [annotation]


def _is_list(annotation: Any) -> bool:
    return any(get_origin(a) in (list, tuple) for a in _flatten(annotation))


def _wants_text(annotation: Any) -> bool:
    for a in _flatten(annotation):
        if a is str or a is Quantity:
            return True
        if get_origin(a) is Literal and any(isinstance(v, str) for v in get_args(a)):
            return True
    return False


def _field_value(model: type[BaseModel], token: _Token, where: str) -> Any:
    """A ``key=value`` read for a field of a model, by the field's type."""
    key = cast("str", token.key)
    if key not in model.model_fields:
        known = ", ".join(model.model_fields)
        raise _LineError(f"{where} has no {key!r}; it takes {known}")
    if token.from_json or token.quoted:
        return token.value
    annotation = model.model_fields[key].annotation
    raw = cast("str", token.value)
    if _is_list(annotation):
        return raw.split(",") if raw else []
    if not _wants_text(annotation):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    return raw


def _fields(
    model: type[BaseModel], tokens: list[_Token], where: str, into: dict[str, Any]
) -> list[str]:
    keys: list[str] = []
    for token in tokens:
        if token.key is None:
            raise _LineError(
                f"{where} takes only key=value after its name; got {token.text!r}"
            )
        if token.key in into:
            raise _LineError(f"{where} gives {token.key} twice")
        into[token.key] = _field_value(model, token, where)
        keys.append(token.key)
    return keys


class _Reader:
    def __init__(self, tool: str) -> None:
        self.kinds = kinds(tool)
        self.design: dict[str, Any] = {
            "nets": {},
            "components": {},
            "connections": {},
        }
        self.lines: dict[tuple[str | int, ...], int] = {}
        self.line = 0

    def mark(self, *loc: str | int) -> None:
        self.lines.setdefault(loc, self.line)

    def read(self, tokens: list[_Token]) -> None:
        word = _bare(tokens[0], "a line's first word")
        rest = tokens[1:]
        if word not in ("net", "block") and any(t.colon for t in tokens):
            raise _LineError(
                "a colon ends only a net's or a block's name; write a value "
                'that ends in one in quotes, such as note="Input:"'
            )
        if word == "part":
            if not rest:
                raise _LineError("part needs a reference, such as part R1 resistor")
            self.part(rest)
        elif word in KEYWORDS:
            getattr(self, f"line_{word}")(rest)
        else:
            self.part(tokens)

    def line_design(self, rest: list[_Token]) -> None:
        if len(rest) != 1:
            raise _LineError("write the design's name alone: design NAME")
        if "design" in self.design:
            raise _LineError("the design is named twice")
        self.design["design"] = _bare(rest[0], "the design's name")
        self.mark("design")

    def line_kicad(self, rest: list[_Token]) -> None:
        if len(rest) != 1:
            raise _LineError("write the KiCad version alone: kicad 9")
        self.design["kicad_version"] = _bare(rest[0], "the KiCad version")
        self.mark("kicad_version")

    def line_net(self, rest: list[_Token]) -> None:
        if not rest:
            raise _LineError("net needs a name: net LED_A: R1.2 D1.A")
        head, pins = _split_at_colon(rest)
        name = _bare(head[0], "the net's name")
        if name in self.design["nets"]:
            raise _LineError(
                f"net {name} is written twice (first on line "
                f"{self.lines[('nets', name)]}); give all its pins on one line"
            )
        net: dict[str, Any] = {}
        bare = [t for t in head[1:] if t.key is None]
        if bare and bare[0].text in _ROLES:
            net["role"] = bare.pop(0).text
        if bare:
            net["voltage"] = bare.pop(0).text
        if bare:
            raise _LineError(
                f"net {name}: after its name come a role (power, ground or "
                f"signal) and a voltage; {bare[0].text!r} is neither. Other "
                "figures are key=value, and pins follow a colon"
            )
        _fields(Net, [t for t in head[1:] if t.key is not None], f"net {name}", net)
        net.setdefault("role", "signal")
        self.design["nets"][name] = net
        self.mark("nets", name)
        if pins is not None:
            self.design["connections"][name] = _pins(pins, f"net {name}")
            self.mark("connections", name)

    def line_nc(self, rest: list[_Token]) -> None:
        self.design.setdefault("no_connect", []).extend(_pins(rest, "nc"))
        self.mark("no_connect")

    def line_load(self, rest: list[_Token]) -> None:
        bare = [t for t in rest if t.key is None]
        if len(bare) != 2:
            raise _LineError("write a load as: load NET CURRENT note=...")
        load: dict[str, Any] = {"net": bare[0].text, "current": bare[1].text}
        _fields(Load, [t for t in rest if t.key is not None], "load", load)
        loads = self.design.setdefault("loads", [])
        self.mark("loads", len(loads))
        loads.append(load)

    def line_req(self, rest: list[_Token]) -> None:
        if not rest:
            raise _LineError("req needs its type, such as req rail_voltage net=...")
        kind = _bare(rest[0], "the requirement's type")
        model = _REQUIREMENTS.get(kind)
        if model is None:
            raise _LineError(
                f"no requirement is called {kind!r}; known: {', '.join(_REQUIREMENTS)}"
            )
        requirement: dict[str, Any] = {"type": kind}
        _fields(model, rest[1:], f"req {kind}", requirement)
        requirements = self.design.setdefault("requirements", [])
        self.mark("requirements", len(requirements))
        requirements.append(requirement)

    def line_block(self, rest: list[_Token]) -> None:
        head, refs = _split_at_colon(rest)
        if len(head) != 1 or refs is None:
            raise _LineError("write a block as: block NAME: R1 D1")
        name = _bare(head[0], "the block's name")
        blocks = self.design.setdefault("blocks", {})
        if name in blocks:
            raise _LineError(f"block {name} is written twice")
        blocks[name] = _pins(refs, f"block {name}")
        self.mark("blocks", name)

    def line_sheet(self, rest: list[_Token]) -> None:
        if not rest:
            raise _LineError("sheet needs a name: sheet power title=... blocks=a,b")
        name = _bare(rest[0], "the sheet's name")
        sheets = self.design.setdefault("sheets", {})
        if name in sheets:
            raise _LineError(f"sheet {name} is written twice")
        sheets[name] = {}
        _fields(Sheet, rest[1:], f"sheet {name}", sheets[name])
        self.mark("sheets", name)

    def section(self, word: str, rest: list[_Token]) -> None:
        values = self.design.setdefault(word, {})
        for key in _fields(_SECTIONS[word], rest, word, values):
            self.mark(word, key)
        self.mark(word)

    def line_policy(self, rest: list[_Token]) -> None:
        self.section("policy", rest)

    def line_placement(self, rest: list[_Token]) -> None:
        self.section("placement", rest)

    def line_title_block(self, rest: list[_Token]) -> None:
        self.section("title_block", rest)

    def line_board(self, rest: list[_Token]) -> None:
        self.section("board", rest)

    def part(self, tokens: list[_Token]) -> None:
        ref = _bare(tokens[0], "the part's reference")
        if ref in self.design["components"]:
            raise _LineError(f"part {ref} is written twice")
        if len(tokens) < 2 or tokens[1].key is not None:
            raise _LineError(
                f"{ref}: after the reference comes a kind ({self._some_kinds()}) "
                "or a library id such as Device:R"
            )
        first = tokens[1].text
        kind: Kind | None = None
        lib: str | None = None
        if ":" in first:
            lib = first
        elif first in self.kinds:
            kind = self.kinds[first]
        else:
            raise _LineError(
                f"{ref}: {first!r} is not a kind Kairo knows ({self._some_kinds()}); "
                "for any other part give its library id, such as "
                "Regulator_Linear:AMS1117-3.3"
            )
        given: dict[str, str | Any] = {}
        params: dict[str, str] = {}
        marks: dict[str, str | None] = {}
        for token in tokens[2:]:
            if token.key is None:
                self._bare_word(ref, kind, token.text, given)
                continue
            key = token.key
            if key in given or key in params:
                raise _LineError(f"{ref} gives {key} twice")
            if key in _PART_KEYS:
                given[key] = token.value
            elif key in PARAMETERS:
                value = cast("str", token.value)
                for suffix, side in _LIMIT_MARKS.items():
                    if not token.quoted and value.endswith(suffix):
                        value = value[: -len(suffix)]
                        marks[key] = side
                        break
                params[key] = value
            else:
                raise _LineError(_unknown_key(ref, key, token.value))
        self.design["components"][ref] = self._component(
            ref, kind, lib, given, params, marks
        )
        self.mark("components", ref)

    def _some_kinds(self) -> str:
        return ", ".join(self.kinds)

    def _bare_word(
        self, ref: str, kind: Kind | None, word: str, given: dict[str, Any]
    ) -> None:
        if ":" in word:
            raise _LineError(
                f"{ref}: write a library id as lib={word} and a footprint as "
                f"fp={word}; only the kind or library id comes bare"
            )
        if kind is not None and word in kind.footprints and "pkg" not in given:
            given["pkg"] = word
        elif "value" not in given:
            given["value"] = word
        else:
            packages = (
                f" Packages for {kind.name}: {', '.join(kind.footprints)}."
                if kind is not None and kind.footprints
                else ""
            )
            raise _LineError(
                f"{ref}: {word!r} is a third bare word; a part takes its value "
                f"and its package bare, and the rest as key=value.{packages}"
            )

    def _component(
        self,
        ref: str,
        kind: Kind | None,
        lib: str | None,
        given: dict[str, Any],
        params: dict[str, str],
        marks: dict[str, str | None],
    ) -> dict[str, Any]:
        if "lib" in given:
            if lib is not None:
                raise _LineError(f"{ref} gives its library id twice")
            lib = cast("str", given["lib"])
        if lib is None:
            assert kind is not None
            if kind.symbol is None:
                raise _LineError(
                    f"{ref}: a {kind.name} has no one KiCad symbol; give it as "
                    f"lib=Library:Symbol ({kind.search})"
                )
            lib = kind.symbol
        component: dict[str, Any] = {"lib_id": lib}
        if "pkg" in given:
            if "fp" in given:
                raise _LineError(f"{ref}: give a package or a footprint, not both")
            package = cast("str", given["pkg"])
            if kind is None or package not in kind.footprints:
                known = (
                    f"{kind.name} packages are {', '.join(kind.footprints)}"
                    if kind is not None and kind.footprints
                    else "a part named by library id takes fp=Library:Footprint"
                )
                raise _LineError(f"{ref}: no package {package!r}; {known}")
            component["footprint"] = kind.footprints[package]
        elif "fp" in given:
            component["footprint"] = given["fp"]
        for key in ("value", "unit", "source", "pin_ratings"):
            if key in given:
                component[key] = given[key]
        if params:
            component["params"] = params
        if "limits" in given:
            if marks:
                raise _LineError(f"{ref}: mark limits with /max or limits=, not both")
            component["limits"] = given["limits"]
        elif marks:
            sides = set(marks.values())
            if None in sides and len(sides) > 1:
                raise _LineError(
                    f"{ref}: /limit says only that a value is some limit; mark "
                    "every limit /max or /min, or every one /limit"
                )
            component["limits"] = (
                list(marks) if None in sides else {k: v for k, v in marks.items()}
            )
        return component


def read_text(text: str, tool: str = "kicad") -> ReadText:
    """Read a design written as text.

    Args:
        text: The design, one statement a line. A line starting with ``#``
            is a comment.
        tool: The EDA tool whose names the kinds become.

    Returns:
        The design as data, not yet validated, with where each part of it
        was written.

    Raises:
        TextError: With every line that could not be read, if any.
    """
    reader = _Reader(tool)
    problems: list[tuple[int, str]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        reader.line = number
        try:
            tokens = _tokens(line)
            reader.read(tokens)
        except _LineError as exc:
            problems.append((number, str(exc)))
    if "design" not in reader.design:
        problems.insert(0, (1, "name the design first: design NAME"))
    if problems:
        raise TextError(problems)
    return ReadText(reader.design, reader.lines)


# Writing


def _quote(text: str) -> str:
    if (
        _BARE.fullmatch(text)
        and not text.startswith(("{", "[", "#"))
        and not text.endswith(":")
        and not (_KEY.match(text) and "=" in text)
    ):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _render(value: Any) -> str:
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, list):
        items = cast("list[Any]", value)
        if items and all(
            isinstance(x, str)
            and _BARE.fullmatch(x)
            and "," not in x
            and not x.startswith(("{", "[", '"'))
            for x in items
        ):
            return ",".join(cast("list[str]", items))
    return json.dumps(value, separators=(",", ":"))


def _pairs(values: dict[str, Any]) -> list[str]:
    return [f"{key}={_render(value)}" for key, value in values.items()]


def _part_line(ref: str, part: Component, tool: str) -> str:
    words = ["part", _quote(ref)] if ref in KEYWORDS else [_quote(ref)]
    kind = kind_of_symbol(part.lib_id, tool)
    words.append(kind.name if kind is not None else _quote(part.lib_id))
    package = None
    if kind is not None and part.footprint is not None:
        package = next(
            (p for p, fp in kind.footprints.items() if fp == part.footprint), None
        )
    value = part.value
    if value is not None:
        if (
            _quote(value) == value
            and ":" not in value
            and not (kind is not None and value in kind.footprints)
        ):
            words.append(value)
        else:
            words.append(f"value={_quote(value)}")
    if package is not None:
        words.append(package)
    elif part.footprint is not None:
        words.append(f"fp={_quote(part.footprint)}")
    if part.unit != 1:
        words.append(f"unit={part.unit}")
    params = cast("dict[str, str]", part.model_dump(mode="json")["params"])
    limits = part.limits
    # A mark is read only on a value written bare, so a limit whose value
    # needs quotes has its limits written out whole instead.
    marked = all(_quote(params[name]) == params[name] for name in limits)
    for name, text in params.items():
        if marked and name in limits:
            side = "limit" if isinstance(limits, list) else limits[name]
            words.append(f"{name}={text}/{side}")
        elif text.endswith(tuple(_LIMIT_MARKS)):
            words.append(f'{name}="{text}"')
        else:
            words.append(f"{name}={_quote(text)}")
    if (limits and not marked) or (isinstance(limits, list) and not limits):
        words.append(f"limits={json.dumps(limits, separators=(',', ':'))}")
    if part.source != USER_STATED:
        words.append(f"source={_quote(part.source)}")
    if part.pin_ratings:
        ratings = {
            pin: rating.model_dump(mode="json", exclude_defaults=True)
            for pin, rating in part.pin_ratings.items()
        }
        words.append(f"pin_ratings={json.dumps(ratings, separators=(',', ':'))}")
    return " ".join(words)


def write_text(design: Design, tool: str = "kicad") -> str:
    """Write a design as text that `read_text` reads back to the same design.

    Nets come first, each with its pins; then the parts, by kind and
    package where the dictionary has them and by library id where it
    does not; then everything else.

    Args:
        design: The design.
        tool: The EDA tool whose names are turned back into kinds.

    Returns:
        The text, ending in a newline.
    """
    lines = [f"design {design.design}"]
    if design.kicad_version != "10":
        lines.append(f"kicad {design.kicad_version}")
    for word in ("policy", "title_block"):
        values = cast(BaseModel, getattr(design, word)).model_dump(
            mode="json", exclude_defaults=True
        )
        if values:
            lines.append(" ".join([word, *_pairs(values)]))
    lines.append("")
    for name, net in design.nets.items():
        values = net.model_dump(mode="json", exclude_defaults=True)
        words = ["net", _quote(name)]
        role = values.pop("role")
        if role != "signal":
            words.append(role)
        if "voltage" in values:
            words.append(_quote(values.pop("voltage")))
        words += _pairs(values)
        if name in design.connections:
            words[-1] += ":"
            words += [_quote(pin) for pin in design.connections[name]]
        lines.append(" ".join(words))
    if design.no_connect:
        lines.append(" ".join(["nc", *(_quote(pin) for pin in design.no_connect)]))
    lines.append("")
    lines += [_part_line(ref, part, tool) for ref, part in design.components.items()]
    rest: list[str] = []
    for load in design.loads:
        values = load.model_dump(mode="json", exclude_defaults=True)
        words = ["load", _quote(values.pop("net")), _quote(values.pop("current"))]
        rest.append(" ".join(words + _pairs(values)))
    for requirement in design.requirements:
        values = requirement.model_dump(mode="json", exclude_defaults=True)
        rest.append(" ".join(["req", values.pop("type"), *_pairs(values)]))
    for name, refs in design.blocks.items():
        rest.append(" ".join([f"block {_quote(name)}:", *map(_quote, refs)]))
    placement = design.placement.model_dump(mode="json", exclude_defaults=True)
    if placement:
        rest.append(" ".join(["placement", *_pairs(placement)]))
    for name, sheet in design.sheets.items():
        values = sheet.model_dump(mode="json", exclude_defaults=True)
        rest.append(" ".join(["sheet", _quote(name), *_pairs(values)]))
    if design.board is not None:
        board = design.board.model_dump(mode="json", exclude_defaults=True)
        rest += [f"board {pair}" for pair in _pairs(board)]
    if rest:
        lines += ["", *rest]
    return "\n".join(lines) + "\n"
