"""The shape of a design, for a model to read before it writes one.

A model reads this at the start of every design, and a chat client sends
it again with every later turn, so it is kept as small as it can be
without losing what a field means: the patch operations are given only
when asked for, since only an edit needs them, and each type is written
as a line per field (``name?: type. What it means.``) rather than as JSON
Schema, which says the same in about half as many characters again.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal, cast

from pydantic import TypeAdapter

from kairo.ir.models import PARAMETERS, Design
from kairo.ir.patch import PatchOp

Part = Literal["design", "patch", "board", "simulate"]

_SPACE = re.compile(r"\s+")

#: How to read the types, given with each part.
NOTATION = (
    "Each type lists its fields as 'name: type. Meaning'. name? may be left "
    "out; = gives the default; {name: T} is an object keyed by name; [T] a "
    'list; A | B either; "x" that exact text; /.../ the pattern text must '
    "match; quantity (V) is text with its unit, such as 3.3V. No key beyond "
    "those listed is read."
)

#: What a text parameter may say, where only certain words are read.
_TEXT_VALUES = {
    "regulator": "linear | switching, on the chip that makes a rail; "
    "without it that rail and its checks are unverified",
    "dielectric": "text: X7R, X5R, C0G, polymer and the like",
}

_RULES = [
    "Write every quantity as text with its unit: 3.3V, 300mA, 22uF, "
    "1%, 40degC, 90degC/W. A number with no unit is refused.",
    "Connect pins by name as REF.PIN, using the names library (action "
    "'symbol_pins') gives. A pin number is accepted only for a symbol "
    "whose pins have no names, such as a resistor.",
    "Never give a value you were not given: leave it out. For a missing "
    "tolerance Kairo uses its own wide default and the result says so; "
    "any other missing value leaves the result unverified, with what to "
    "supply. policy.margins 'stated' turns the defaults off.",
    "No coordinates, pin numbers for named pins, or identifiers: Kairo owns those.",
    "A footprint is needed only for a board; left out, the symbol's own is "
    "used where it has one.",
    "A design may instead be sent as text, one statement a line: 'design "
    "NAME', 'net NAME [power 5V|ground]: REF.PIN ...', 'REF KIND [VALUE] "
    "[PACKAGE] [param=value ...]' with KIND resistor, capacitor, led and the "
    "like or a library id, 'req TYPE key=value ...', 'block NAME: REF ...'.",
]


#: A whole design at its smallest, to show the shape at a glance: nets,
#: components and connections are objects keyed by name, never lists.
EXAMPLE: dict[str, Any] = {
    "design": "example",
    "nets": {"VIN": {"role": "power", "voltage": "5V"}, "GND": {"role": "ground"}},
    "components": {
        "R1": {
            "lib_id": "Device:R",
            "value": "10k",
            "footprint": "Resistor_SMD:R_0603_1608Metric",
        }
    },
    "connections": {"VIN": ["R1.1"], "GND": ["R1.2"]},
}


def design_schema(part: Part = "design") -> dict[str, Any]:
    """Describe exactly what a design or simulation request may hold.

    Args:
        part: ``design`` for what writing a design needs: its schema, the
            parameter names with their units, and the rules a schema
            cannot state. ``patch`` for the operations that change a
            built design. ``board`` for the printed circuit board's
            constraints, which only ``board`` reads, so a design's schema
            leaves them out. ``simulate`` for the simulation ``request``
            shape and metric units.

    Returns:
        The parts asked for, each as its types in the form `NOTATION`
        describes.

    Raises:
        ValueError: If ``part`` is not one of the four.
    """
    if part not in ("design", "patch", "board", "simulate"):
        raise ValueError(f"part is design, patch, board or simulate; got {part!r}")
    out: dict[str, Any] = {}
    if part == "simulate":
        from kairo.spice.request import METRICS, SimRequest

        out["example"] = {
            "analysis": {"kind": "ac", "f_start": "10Hz", "f_stop": "100kHz"},
            "stimuli": [{"net": "VIN", "kind": "ac"}],
        }
        out["metrics"] = dict(METRICS)
        out["notation"] = NOTATION
        out["simulate"] = compact(_slim(SimRequest.model_json_schema()), "SimRequest")
        out["more"] = (
            "Pass this as request to analyze (action 'simulate' or "
            "'simulate_schematic')."
        )
        return out
    whole = _slim(Design.model_json_schema())
    if part == "design":
        # The short parts come first, so a client that cuts a long answer
        # still keeps the example, the parameter names and the rules.
        out["example"] = EXAMPLE
        out["parameters"] = {
            name: unit if unit is not None else _TEXT_VALUES.get(name, "text")
            for name, unit in sorted(PARAMETERS.items())
        }
        out["rules"] = list(_RULES)
        out["notation"] = NOTATION
        out["design"] = compact(_without_board(whole), "Design")
    if part == "board":
        out["notation"] = NOTATION
        out["board"] = compact(_board_only(whole), "Board")
        out["more"] = (
            "board goes in the design beside nets and components; board reads "
            "it once design (action 'apply') has built the schematic"
        )
    if part == "patch":
        out["notation"] = NOTATION
        operations = _slim(TypeAdapter(list[PatchOp]).json_schema())
        out["patch_operations"] = compact(operations, "operations")
    if part == "patch":
        out["more"] = (
            "These are the operations design (action 'edit') takes, not the "
            "shape of a design: library (action 'schema', part 'design') gives "
            "that"
        )
    if part == "design":
        out["more"] = (
            "library (action 'schema') with part 'patch' gives the operations "
            "design (action 'edit') takes, part 'board' the board layout shape, "
            "and part 'simulate' the simulation request"
        )
    return out


#: The definitions only a board uses.
_BOARD_DEFS = ("Board", "Pour", "NetClass", "FabRules", "RouteGuide", "SignalPair")


def _without_board(schema: dict[str, Any]) -> dict[str, Any]:
    """A design's schema with the board's shape left for part 'board'."""
    out = dict(schema)
    out["$defs"] = {k: v for k, v in schema["$defs"].items() if k not in _BOARD_DEFS}
    out["properties"] = {
        **schema["properties"],
        "board": {
            "description": (
                "The printed circuit board's constraints, for board: library "
                "(action 'schema', part 'board') gives its shape"
            )
        },
    }
    return out


def _board_only(schema: dict[str, Any]) -> dict[str, Any]:
    """The board's schema, with every definition it refers to."""
    defs = schema["$defs"]
    keep: set[str] = set()
    todo = ["Board"]
    while todo:
        name = todo.pop()
        if name not in keep:
            keep.add(name)
            todo += _REF.findall(str(defs[name]))
    return {**defs["Board"], "$defs": {k: defs[k] for k in sorted(keep - {"Board"})}}


#: A reference to a definition in a JSON schema.
_REF = re.compile(r"#/[$]defs/(\w+)")


def _slim(node: Any) -> Any:
    """A JSON schema with nothing in it that says a thing twice.

    A ``title`` that is text is pydantic's restatement of a name; one
    that is a mapping is a field that happens to be called title, and
    is kept. An optional field's ``null`` alternative and its ``default:
    null`` are left out too: a field missing from ``required`` says it.
    """
    if isinstance(node, dict):
        slim: dict[str, Any] = {}
        for key, value in node.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "title" and isinstance(value, str):
                continue
            if key == "description" and isinstance(value, str):
                slim[key] = _SPACE.sub(" ", value).strip()
            else:
                slim[str(key)] = _slim(value)  # pyright: ignore[reportUnknownArgumentType]
        options = slim.get("anyOf")
        if isinstance(options, list) and "default" in slim and slim["default"] is None:
            kept = [o for o in cast("list[Any]", options) if o != {"type": "null"}]
            del slim["default"], slim["anyOf"]
            if len(kept) == 1 and isinstance(kept[0], dict):
                slim = {**cast("dict[str, Any]", kept[0]), **slim}
            else:
                slim["anyOf"] = kept
        return slim
    if isinstance(node, list):
        return [_slim(item) for item in node]  # pyright: ignore[reportUnknownVariableType]
    return node


#: Writing in a description that marks a literal, which a model needs no more
#: than the text inside it.
_LITERAL = re.compile(r"``([^`]+)``")

#: The entry for a quantity whose unit is not fixed, such as a part's params.
QUANTITY = "text with its unit, such as 3.3V, 300mA or 22uF"


def compact(schema: dict[str, Any], root: str) -> dict[str, Any]:
    """A slim JSON schema written as one entry per type, in `NOTATION`.

    Args:
        schema: A schema `_slim` has made, with its definitions in ``$defs``.
        root: The name to give the schema's own type.

    Returns:
        The root type first, then each definition, each either a line of
        text or ``{"about": ..., "fields": {name: "type. Meaning"}}``.
    """
    defs: dict[str, Any] = schema.get("$defs", {})
    out = {root: _entry({k: v for k, v in schema.items() if k != "$defs"})}
    for name, node in defs.items():
        # A part's params hold a quantity of any unit, written as text like
        # every other; the object pydantic describes for it is refused.
        out[name] = QUANTITY if name == "Quantity" else _entry(node)
    return out


def _entry(node: dict[str, Any]) -> Any:
    """One type's entry: its meaning and a line per field."""
    about = _LITERAL.sub(r"\1", node.get("description", ""))
    properties: dict[str, Any] = node.get("properties") or {}
    if not properties:
        shape = _kind(node)
        return f"{shape}. {about}" if about else shape
    need = set(node.get("required", []))
    about, docs = _split(about, list(properties))
    fields: dict[str, str] = {}
    for name, field in properties.items():
        shape = _kind(field)
        doc = docs.get(name) or _LITERAL.sub(r"\1", field.get("description", ""))
        if doc.rstrip(".") == field.get("const"):
            # A requirement's type restated in words says nothing more.
            doc = ""
        if not doc:
            line = shape
        elif shape == "any":
            line = doc
        else:
            line = f"{shape}. {doc}"
        fields[name if name in need else f"{name}?"] = line
    return {"about": about, "fields": fields} if about else {"fields": fields}


def _split(text: str, names: list[str]) -> tuple[str, dict[str, str]]:
    """A docstring's summary, and what its Attributes section says of each field.

    The section is found by each field's name followed by a colon, in the
    order the fields are declared. When the first is not where the section
    begins, the text is kept whole, so nothing it says is lost.
    """
    head, mark, rest = text.partition(" Attributes: ")
    if not mark:
        return text, {}
    found: list[tuple[int, str]] = []
    at = 0
    for name in names:
        index = rest.find(f"{name}: ", at)
        if index < 0 or (index > 0 and rest[index - 1] != " "):
            continue
        found.append((index, name))
        at = index + len(name)
    if not found or found[0][0] != 0:
        return text, {}
    docs: dict[str, str] = {}
    for n, (index, name) in enumerate(found):
        end = found[n + 1][0] if n + 1 < len(found) else len(rest)
        docs[name] = rest[index + len(name) + 2 : end].strip()
    return head, docs


_SCALARS = {
    "string": "text",
    "integer": "int",
    "number": "number",
    "boolean": "bool",
    "null": "null",
}


def _kind(node: Any) -> str:
    """A field's type in `NOTATION`, with the limits its schema sets."""
    if not isinstance(node, dict) or not node:
        return "any"
    item = cast("dict[str, Any]", node)
    if "$ref" in item:
        text = str(item["$ref"]).rsplit("/", 1)[-1]
    elif "const" in item:
        text = json.dumps(item["const"])
    elif "enum" in item:
        text = "|".join(json.dumps(e) for e in item["enum"])
    elif "anyOf" in item or "oneOf" in item:
        options = cast("list[Any]", item.get("anyOf") or item.get("oneOf") or [])
        text = " | ".join(_kind(option) for option in options)
    elif item.get("type") == "array":
        text = _array(item)
    elif item.get("type") == "object":
        text = _object(item)
    elif item.get("type") == "string" and "unit" in item:
        text = f"quantity ({item['unit']})"
    else:
        text = _scalar(item)
    if item.get("default") is not None:
        text += f" = {json.dumps(item['default'])}"
    return text


def _scalar(node: dict[str, Any]) -> str:
    """Text, a number or a flag, with the limits its schema sets."""
    text = _SCALARS.get(str(node.get("type")), "any")
    if "pattern" in node:
        text += f" /{node['pattern']}/"
    low, high = node.get("minLength"), node.get("maxLength")
    if high is not None:
        text += f" ({low or 0} to {high} characters)"
    elif low:
        text += f" (at least {low} characters)"
    if "minimum" in node:
        text += f" >= {node['minimum']}"
    if "exclusiveMinimum" in node:
        text += f" > {node['exclusiveMinimum']}"
    return text


def _array(node: dict[str, Any]) -> str:
    """A list, or a fixed tuple, with any bound on its length."""
    if "prefixItems" in node:
        return "[" + ", ".join(_kind(o) for o in node["prefixItems"]) + "]"
    text = f"[{_kind(node.get('items'))}]"
    low, high = node.get("minItems"), node.get("maxItems")
    if high is not None:
        text += f" ({low or 0} to {high} items)"
    elif low:
        text += f" (at least {low})"
    return text


def _object(node: dict[str, Any]) -> str:
    """An object written inline, or a mapping keyed by name."""
    properties: dict[str, Any] = node.get("properties") or {}
    if properties:
        need = set(node.get("required", []))
        inner = ", ".join(
            f"{k}{'' if k in need else '?'}: {_kind(v)}" for k, v in properties.items()
        )
        return "{" + inner + "}"
    key = _kind(node["propertyNames"]) if "propertyNames" in node else "name"
    return f"{{{key}: {_kind(node.get('additionalProperties'))}}}"
