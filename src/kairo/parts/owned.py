"""The parts a person already has, read from their own list.

A list is a CSV or tab-separated file: a stock sheet kept by hand, or a
distributor's order saved as CSV. Its columns are found by their headings,
whatever their order, and an order's lines above the headings are passed
over. The reader says which column it took for what, so that a list read
wrongly is seen at once.

Each row is then one of these:

- ``listed``: the parts catalogue holds it, by its LCSC number or its
  maker's part number, so its listed figures are known;
- ``described``: a plain resistor, capacitor or inductor the catalogue does
  not hold, whose value its own row gives;
- ``named``: a maker's part number the catalogue does not hold, as most
  chips are;
- ``flagged``: a row that cannot be relied on, with the reason. A row that
  contradicts itself is one: an LCSC number that is another part than the
  maker's number beside it, or a part number that is a 12k resistor on a
  row that says 10k.

Only the first two are offered when a value is searched for, and none of
them rests a requirement: a list says what is in the drawer, not what its
datasheet guarantees. A figure that could be read two ways is left out,
never guessed at.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from kairo.kicad.drawn import MPN_FIELDS
from kairo.parts.catalogue import Catalogue, CataloguePart
from kairo.parts.distributors import same_number
from kairo.units import QuantityError, parse_quantity

State = Literal["listed", "described", "named", "flagged"]

#: The file in Kairo's cache folder that holds the lists read so far.
FILE_NAME = "owned-parts.json"
#: The stored file's layout; one of another layout is not read.
LAYOUT = 1
#: The largest list read, in bytes and in rows: far above any real drawer,
#: and small enough that a wrong file is refused quickly.
MOST_BYTES = 10_000_000
MOST_ROWS = 20_000
#: How far down the headings are looked for: an order's address and totals
#: come first in some distributors' files.
HEADING_ROWS = 40
#: The longest text kept from one cell. A list is data from outside, and
#: what it says is shown to a model.
LONGEST = 100

#: Headings by what they hold, with case and punctuation taken away, the
#: surest first: where a list has two such columns, the earlier name wins.
_HEADINGS: dict[str, tuple[str, ...]] = {
    "mpn": (
        "mpn",
        "manufacturerpartnumber",
        # LCSC's own orders spell it so.
        "manufacturepartnumber",
        "manufacturerpartno",
        "manufacturerpart",
        "mfrpartnumber",
        "mfrpartno",
        "mfgpartnumber",
        "mfgpartno",
        "mfrno",
        "mfgno",
        *sorted(MPN_FIELDS - {"mpn", "partnumber"}),
        "partnumber",
        "partno",
        "pn",
        "part",
    ),
    "lcsc": (
        "lcscpartnumber",
        "lcscpartno",
        "lcscpart",
        "lcsc",
        "lcscno",
        "lcscnumber",
        "jlcpcbpartnumber",
        "jlcpcbpartno",
        "jlcpcbpart",
        "jlcpart",
    ),
    "quantity": (
        "quantityonhand",
        "qtyonhand",
        "onhand",
        "instock",
        "qtyinstock",
        "quantityinstock",
        "remaining",
        "stock",
        "quantity",
        "qty",
        "count",
        "pcs",
        "quantityordered",
        "orderquantity",
        "orderqty",
        "orderedqty",
        "qtyordered",
    ),
    "manufacturer": (
        "manufacturer",
        "manufacturername",
        "mfr",
        "mfrname",
        "mfg",
        "mfgname",
        "maker",
        "brand",
    ),
    "package": ("package", "packagecase", "packagetype", "case", "footprint", "size"),
    "value": ("value", "val"),
    "description": (
        "description",
        "desc",
        "productdescription",
        "partdescription",
        "details",
        "comment",
        "name",
        "item",
    ),
    "kind": ("kind", "type", "category", "parttype", "componenttype"),
    "tolerance": ("tolerance", "tol"),
    "v_rating": ("voltagerating", "ratedvoltage", "voltage", "maxvoltage"),
    "p_rating": ("powerrating", "ratedpower", "power", "wattage"),
    "dielectric": ("dielectric",),
    "location": (
        "location",
        "storagelocation",
        "storage",
        "bin",
        "drawer",
        "shelf",
        "box",
        "place",
    ),
}
#: What says which part a row is; a list needs one of them.
_IDENTITY = ("mpn", "lcsc", "value", "description")
_SQUEEZE = re.compile(r"[^a-z0-9]+")
_LCSC = re.compile(r"[Cc]\d+")
#: ``="5-1234"``: how some exports keep a spreadsheet from changing a number.
_AS_TEXT = re.compile(r'^="(.*)"$')
#: A number as a spreadsheet leaves it after taking it for a sum or a date.
_MANGLED = re.compile(
    r"\d(?:[.,]\d+)?E\+\d+|\d{1,2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{2}",
    re.IGNORECASE,
)
_COUNT = re.compile(
    r"(\d+|\d{1,3}(?:,\d{3})+)(?:\.0+)?\s*(?:pcs?|ea|pieces|x)?\.?", re.I
)

_UNITS = {"resistor": "ohm", "capacitor": "F", "inductor": "H"}
#: Whole words that say which plain part a row is, wherever they stand.
_KIND_WORDS = {
    "resistor": frozenset({"RESISTOR", "RESISTORS"}),
    "capacitor": frozenset({"CAPACITOR", "CAPACITORS", "MLCC"}),
    "inductor": frozenset({"INDUCTOR", "INDUCTORS"}),
}
#: Short forms, which mean this only at the start of a description
#: (``RES 10K OHM``, ``FIXED IND 15UH``): further on, ``IND`` is a
#: temperature grade and ``C`` a sort of USB connector.
_KIND_SHORT = {"RES": "resistor", "CAP": "capacitor", "IND": "inductor"}
_KIND_LETTER = {"R": "resistor", "C": "capacitor", "L": "inductor"}
#: Words of parts that are not one plain resistor, capacitor or inductor,
#: though their descriptions may name one.
_NOT_PLAIN = frozenset(
    {
        "ARRAY",
        "NETWORK",
        "TRIMMER",
        "TRIMPOT",
        "POTENTIOMETER",
        "VARIABLE",
        "THERMISTOR",
        "NTC",
        "PTC",
        "VARISTOR",
        "COUPLED",
        "KIT",
        "ASSORTMENT",
        "FERRITE",
        "BEAD",
        "TRANSFORMER",
        "REGULATOR",
        "LDO",
        "IC",
        "CONVERTER",
        "AMPLIFIER",
        "OPAMP",
        "MCU",
        "MICROCONTROLLER",
        "SENSOR",
        "DRIVER",
        "CONTROLLER",
        "CHARGER",
        "LED",
        "DIODE",
        "MOSFET",
        "TRANSISTOR",
        "CONNECTOR",
        "MODULE",
        "OSCILLATOR",
        "CRYSTAL",
    }
)
_WORD = re.compile(r"[A-Z0-9]+")
_SIZE = re.compile(r"(?<![0-9])(0201|0402|0603|0805|1206|1210|1812|2010|2512)(?![0-9])")
_DIELECTRIC = re.compile(r"\b(C0G|NP0|X5R|X7R|X6S|X7S|X7T|X8R|Y5V|Z5U|U2J)\b", re.I)
_NUMBER = r"(?<![\w.])(\d+(?:\.\d+)?)"
# ``MOHM`` in capitals is a thousandth to one distributor and a million to
# another, so it is left out here and the row's value stays unread.
_IN_TEXT = {
    "resistor": re.compile(
        _NUMBER
        + r"\s*([kK]?|M(?=Ω)|m(?=Ω|[oO]hm)|(?<=\d)M(?=\s))"
        + r"\s*(?:ohms?|Ohms?|OHMS?|Ω)(?![A-Za-z])"
    ),
    "capacitor": re.compile(_NUMBER + r"\s*([pPnNuUµμ])[fF](?![A-Za-z])"),
    "inductor": re.compile(_NUMBER + r"\s*([nNuUµμmM])[hH](?![A-Za-z])"),
}
_PERCENT = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%")
_LOPSIDED = re.compile(r"\+\s*\d+(?:\.\d+)?\s*%?\s*[/,~]?\s*-\s*\d")
_VOLTS = re.compile(_NUMBER + r"\s*(k?)V(?![A-Za-z])", re.I)
_WATTS = re.compile(r"(?<![\w./])(\d+(?:\.\d+)?)(?:/(\d+))?\s*(m?)W(?![A-Za-z])", re.I)


class OwnedError(ValueError):
    """A list that cannot be read, or a store that is not one."""


@dataclass(frozen=True, slots=True)
class OwnedPart:
    """One row of a person's list.

    Attributes:
        row: The row's number in the file, counted from 1 as a
            spreadsheet shows it.
        state: How far the row is understood (see the module's text).
        mpn: The maker's part number; empty if the row gives none.
        lcsc: LCSC's number without its ``C``, for a part the catalogue
            holds or a row that gives one.
        manufacturer: The maker, as the row gives it.
        description: The row's description, cut at `LONGEST`.
        package: The package.
        quantity: How many, or ``None`` where the row does not say.
        location: Where they are kept, if the list says.
        kind: ``resistor``, ``capacitor`` or ``inductor`` for a plain
            part, the catalogue's kind for a listed one, else empty.
        value: The value the row gives, in ohms, farads or henries.
        tolerance: The tolerance the row gives, in percent.
        v_rating: The rated voltage the row gives.
        p_rating: The rated power the row gives.
        dielectric: The dielectric the row gives.
        why: Why the row is flagged.
    """

    row: int
    state: State
    mpn: str = ""
    lcsc: int | None = None
    manufacturer: str = ""
    description: str = ""
    package: str = ""
    quantity: int | None = None
    location: str = ""
    kind: str = ""
    value: float | None = None
    tolerance: float | None = None
    v_rating: float | None = None
    p_rating: float | None = None
    dielectric: str | None = None
    why: str = ""

    @property
    def name(self) -> str:
        """What to call the part: its number, or the words of its row."""
        if self.mpn:
            return self.mpn
        return f"C{self.lcsc}" if self.lcsc is not None else self.description


@dataclass(frozen=True, slots=True)
class ReadList:
    """A list as read, before its parts are looked up.

    Attributes:
        columns: What each column was taken for, by what it holds, with
            the heading as the file writes it.
        ignored: The headings not used.
        parts: The rows, each ``named``, ``described`` or ``flagged``.
        passed_over: Rows under the headings that name no part, such as
            an order's totals.
    """

    columns: dict[str, str]
    ignored: list[str]
    parts: list[OwnedPart]
    passed_over: int


def read_list(path: Path) -> ReadList:
    """Read a person's list of parts.

    Args:
        path: A CSV, semicolon-separated or tab-separated file.

    Returns:
        Its rows and how its columns were read.

    Raises:
        OwnedError: If the file is a spreadsheet's own format, too large,
            or has no headings that name parts.
    """
    if path.suffix.lower() in (".xlsx", ".xls", ".xlsm", ".ods", ".numbers"):
        raise OwnedError(
            f"{path.name} is a spreadsheet's own file: save it as CSV "
            "(File, Save As, CSV UTF-8) and give that"
        )
    try:
        if path.stat().st_size > MOST_BYTES:
            raise OwnedError(f"{path.name} is over {MOST_BYTES // 1_000_000} MB")
        text = _decode(path.read_bytes())
    except OSError as exc:
        raise OwnedError(f"{path.name} cannot be read: {exc}") from exc
    if "\0" in text:
        raise OwnedError(f"{path.name} is not a text file; give a CSV file")
    try:
        columns, headings, rows = _table(text)
    except csv.Error as exc:
        raise OwnedError(f"{path.name} is not a CSV file: {exc}") from exc
    if len(rows) > MOST_ROWS:
        raise OwnedError(f"{path.name} has over {MOST_ROWS} rows")
    parts: list[OwnedPart] = []
    passed_over = 0
    for number, row in rows:
        cells = {
            what: _AS_TEXT.sub(r"\1", row[at].strip()) if at < len(row) else ""
            for what, at in columns.items()
        }
        if not any(cells.get(what) for what in _IDENTITY):
            passed_over += any(cell.strip() for cell in row)
            continue
        parts.append(_read_row(number, cells))
    used = set(columns.values())
    return ReadList(
        columns={what: headings[at] for what, at in columns.items()},
        ignored=[h for at, h in enumerate(headings) if h and at not in used],
        parts=_merged(parts),
        passed_over=passed_over,
    )


def _decode(data: bytes) -> str:
    """A file's text: UTF-8 or UTF-16 by its mark, else Windows' Western set."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _table(
    text: str,
) -> tuple[dict[str, int], list[str], list[tuple[int, list[str]]]]:
    """Find the headings, and give the columns and the rows under them."""
    lines = text.splitlines()[:HEADING_ROWS]
    best: tuple[int, str, int, dict[str, int], list[str]] | None = None
    for mark in ",;\t":
        reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=mark)
        for at, row in enumerate(reader):
            columns = _columns(row)
            if not any(what in columns for what in _IDENTITY):
                continue
            # One known heading alone could be any sentence's word, unless
            # the whole file is that one column.
            if len(columns) < 2 and (len(row) > 1 or not {"mpn", "lcsc"} & {*columns}):
                continue
            if best is None or len(columns) > best[0]:
                best = (len(columns), mark, at, columns, [c.strip() for c in row])
    if best is None:
        raise OwnedError(
            "no row of headings was found: the list needs a heading row with a "
            "part number (MPN, Manufacturer Part Number or LCSC Part Number), or "
            "a Value and a Package, and best a Quantity"
        )
    _, mark, at, columns, headings = best
    reader = csv.reader(io.StringIO(text), delimiter=mark)
    rows: list[tuple[int, list[str]]] = []
    for index, row in enumerate(reader):
        if index > at and len(rows) <= MOST_ROWS:
            rows.append((index + 1, row))
    return columns, headings, rows


def _columns(row: Sequence[str]) -> dict[str, int]:
    """Which column holds what, by the headings; the surest heading wins."""
    squeezed = [_SQUEEZE.sub("", cell.lower()) for cell in row]
    out: dict[str, int] = {}
    for what, names in _HEADINGS.items():
        for name in names:
            if name in squeezed:
                out[what] = squeezed.index(name)
                break
    return out


def _read_row(number: int, cells: dict[str, str]) -> OwnedPart:
    """Read one row by itself, with no catalogue."""
    kept = {what: " ".join(text.split())[:LONGEST] for what, text in cells.items()}
    mpn, code = kept.get("mpn", ""), kept.get("lcsc", "")
    if not code and _LCSC.fullmatch(mpn):
        # Some lists keep both sorts of number in one column.
        mpn, code = "", mpn
    part = OwnedPart(
        row=number,
        state="named",
        mpn=mpn,
        lcsc=int(code[1:]) if _LCSC.fullmatch(code) else None,
        manufacturer=kept.get("manufacturer", ""),
        description=kept.get("description", "") or kept.get("value", ""),
        package=kept.get("package", ""),
        location=kept.get("location", ""),
    )
    count = kept.get("quantity", "")
    if count:
        found = _COUNT.fullmatch(count)
        if found is None:
            return replace(
                part, state="flagged", why=f"the quantity {count!r} is not a count"
            )
        part = replace(part, quantity=int(found.group(1).replace(",", "")))
    if _MANGLED.fullmatch(mpn):
        return replace(
            part,
            state="flagged",
            why=f"the part number {mpn!r} looks changed by a spreadsheet into a "
            "sum or a date; format the column as text and enter it again",
        )
    part = _described(part, kept)
    if not part.mpn and part.lcsc is None and part.value is None:
        return replace(
            part,
            state="flagged",
            why="no part number, and no resistor, capacitor or inductor value "
            "that can be read one way only",
        )
    return part


def _described(part: OwnedPart, cells: dict[str, str]) -> OwnedPart:
    """Take a plain part's figures from its row, each only if it is plain."""
    # ``10uF_25V_X5R`` is three figures.
    cells = {what: cell.replace("_", " ") for what, cell in cells.items()}
    # A bill of materials calls the value a comment.
    value = cells.get("value", "") or cells.get("description", "")
    text = " ".join(
        cells.get(what, "") for what in ("kind", "value", "description", "package")
    )
    kind = _kind(cells, value)
    if not kind:
        return part
    size = _SIZE.search(part.package) or _SIZE.search(text)
    watts = _one(
        _WATTS.finditer(f"{cells.get('p_rating', '')} {text}"),
        lambda m: (
            float(m.group(1)) / float(m.group(2) or 1) * (1e-3 if m.group(3) else 1.0)
        ),
    )
    volts = _one(
        _VOLTS.finditer(f"{cells.get('v_rating', '')} {text}"),
        lambda m: float(m.group(1)) * (1e3 if m.group(2) else 1.0),
    )
    spread = f"{cells.get('tolerance', '')} {text}"
    percent = (
        None
        if _LOPSIDED.search(spread)
        else _one(_PERCENT.finditer(spread), lambda m: float(m.group(1)))
    )
    code = _DIELECTRIC.search(f"{cells.get('dielectric', '')} {text}")
    number = _value(kind, value, text)
    if number is None:
        # A kind with no value is a guess from a word or two.
        return part
    return replace(
        part,
        state="named" if part.mpn else "described",
        kind=kind,
        package=size.group(1) if size else part.package,
        value=number,
        tolerance=percent,
        v_rating=volts if kind == "capacitor" else None,
        p_rating=watts if kind == "resistor" else None,
        dielectric=code.group(1).upper() if code and kind == "capacitor" else None,
    )


def _kind(cells: dict[str, str], value: str) -> str:
    """Which plain part a row describes; empty unless it is one only."""
    said, described, package = (
        _WORD.findall(cells.get(what, "").upper())
        for what in ("kind", "description", "package")
    )
    written = _WORD.findall(value.upper())
    if {*said, *described} & _NOT_PLAIN:
        return ""
    found = {
        kind
        for kind, names in _KIND_WORDS.items()
        if names & {*said, *described, *written}
    }
    found |= {_KIND_SHORT[w] for w in (*said, *described[:2]) if w in _KIND_SHORT}
    if len(said) == 1 and said[0] in _KIND_LETTER:
        found.add(_KIND_LETTER[said[0]])
    # ``R0603`` and ``C 0805 2012Metric`` are a kind's letter and a size.
    sized = re.match(r"([RCL]) ?\d{4}\b", " ".join(package))
    if sized:
        found.add(_KIND_LETTER[sized.group(1)])
    if found:
        return found.pop() if len(found) == 1 else ""
    # No word says it; a value written with its unit does.
    first = re.split(r"[\s/,;]", value, maxsplit=1)[0]
    for kind, unit in _UNITS.items():
        if (
            _quantity(first, unit, bare=False) is not None
            or _quantity(value, unit, bare=False) is not None
        ):
            return kind
    return ""


def _quantity(text: str, unit: str, *, bare: bool) -> float | None:
    try:
        return parse_quantity(text, unit, bare=bare).value
    except QuantityError:
        return None


def _value(kind: str, value: str, text: str) -> float | None:
    """A row's value: its own column first, else the one its text gives."""
    unit = _UNITS[kind]
    for written in (value, re.split(r"[\s/,;]", value, maxsplit=1)[0]):
        plain = re.sub(r"(?i)\s*ohms?$", "ohm", written.strip())
        plain = re.sub(r"(?<=\d)\s*K(?=$|ohm|Ω)", "k", plain)
        if kind != "resistor":
            plain = re.sub(r"(?<=\d)([PNU])(?=[FH]?$)", _lower, plain)
        found = _quantity(plain, unit, bare=True) if plain else None
        if found is not None and (found > 0 or kind == "resistor"):
            return found
    scale = {"": 1.0, "k": 1e3, "M": 1e6, "m": 1e-3}
    scale |= {"p": 1e-12, "n": 1e-9, "u": 1e-6}
    if kind == "inductor":
        # No inductor is a megahenry, so a capital M is a thousandth here.
        scale["M"] = 1e-3

    def read(found: re.Match[str]) -> float:
        prefix = re.sub("[µμ]", "u", found.group(2))
        if prefix not in scale:
            prefix = prefix.lower()
        # To the figures written: 10 * 1e-6 is not quite 1e-5.
        return float(f"{float(found.group(1)) * scale[prefix]:.12g}")

    number = _one(_IN_TEXT[kind].finditer(text), read)
    return number if number or kind == "resistor" else None


def _lower(found: re.Match[str]) -> str:
    return found.group(1).lower()


def _one(
    found: Iterable[re.Match[str]], read: Callable[[re.Match[str]], float]
) -> float | None:
    """The one figure a text gives, or ``None`` if it gives none or several."""
    figures = {round(read(m), 15) for m in found}
    return figures.pop() if len(figures) == 1 else None


def _merged(parts: Sequence[OwnedPart]) -> list[OwnedPart]:
    """Join rows of the same part number, adding what each has.

    Two drawers of one part stay two rows, so that each can be found.
    """
    out: dict[object, OwnedPart] = {}
    for part in parts:
        key: object = part.row
        if part.state != "flagged" and (part.mpn or part.lcsc is not None):
            key = (part.mpn.upper(), part.lcsc, part.location, part.value)
        first = out.get(key)
        if first is None:
            out[key] = part
        else:
            both = first.quantity is not None and part.quantity is not None
            total = (first.quantity or 0) + (part.quantity or 0) if both else None
            out[key] = replace(first, quantity=total)
    return list(out.values())


def looked_up(part: OwnedPart, catalogue: Catalogue) -> OwnedPart:
    """Find a row's part in the catalogue, and check the row against it.

    Args:
        part: The row, as `read_list` gives it.
        catalogue: The catalogue.

    Returns:
        The row, ``listed`` if the catalogue holds the part, ``flagged`` if
        the row contradicts it or gives a number that names nothing, and as
        it was otherwise.
    """
    if part.state == "flagged":
        return part
    by_code = catalogue.lookup(f"C{part.lcsc}") if part.lcsc is not None else None
    if by_code is not None and part.mpn and not same_number(by_code.mpn, part.mpn):
        return replace(
            part,
            state="flagged",
            why=f"C{part.lcsc} is {by_code.mpn} in the catalogue, not {part.mpn}",
        )
    found = by_code or (catalogue.lookup(part.mpn) if part.mpn else None)
    if found is None:
        if part.mpn or part.value is not None:
            return part
        return replace(
            part,
            state="flagged",
            why=f"the catalogue does not hold C{part.lcsc} (it keeps resistors, "
            "capacitors, inductors, LEDs and regulators); add the maker's part "
            "number to the row",
        )
    clash = _clash(part, found)
    if clash:
        return replace(part, state="flagged", why=clash)
    return replace(
        part,
        state="listed",
        mpn=found.mpn,
        lcsc=found.lcsc,
        manufacturer=part.manufacturer or found.manufacturer,
        package=found.package or part.package,
        kind=found.kind,
    )


def _clash(part: OwnedPart, found: CataloguePart) -> str:
    """How a row's own words differ from the catalogue's part, if they do."""
    if part.kind and part.kind != found.kind:
        return f"the row describes a {part.kind} and {found.mpn} is a {found.kind}"
    if part.value is not None and found.value is not None:
        unit = _UNITS[part.kind]
        if abs(part.value - found.value) > 1e-3 * found.value:
            return (
                f"the row says {part.value:.6g} {unit} and {found.mpn} is "
                f"{found.value:.6g} {unit}"
            )
    sizes = [_SIZE.search(text) for text in (part.package, found.package)]
    if sizes[0] and sizes[1] and sizes[0].group(1) != sizes[1].group(1):
        return (
            f"the row says {sizes[0].group(1)} and {found.mpn} is {sizes[1].group(1)}"
        )
    return ""


@dataclass(frozen=True, slots=True)
class OwnedList:
    """One list as kept.

    Attributes:
        name: The list's name, its file's name without the ending.
        file: The file it was read from.
        read_on: The day it was read.
        parts: Its rows.
    """

    name: str
    file: str
    read_on: str
    parts: tuple[OwnedPart, ...]


class OwnedParts:
    """The lists a person has given, kept in Kairo's cache folder.

    Args:
        path: The file that holds them; it need not exist.
    """

    def __init__(self, path: Path) -> None:
        """Remember the file; it is read when asked for."""
        self.path = path
        self._seen: tuple[int, int] | None = None
        self._lists: tuple[OwnedList, ...] = ()

    def lists(self) -> tuple[OwnedList, ...]:
        """The lists kept, by name.

        Returns:
            Them; empty if none was ever read.

        Raises:
            OwnedError: If the file is not one this Kairo wrote.
        """
        try:
            stat = self.path.stat()
        except OSError:
            self._seen, self._lists = None, ()
            return ()
        # Another Kairo may have written it since, so its time is checked.
        seen = (stat.st_mtime_ns, stat.st_size)
        if seen != self._seen:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if data["layout"] != LAYOUT:
                    raise ValueError(f"layout {data['layout']}")
                self._lists = tuple(
                    OwnedList(
                        name=name,
                        file=kept["file"],
                        read_on=kept["read_on"],
                        parts=tuple(OwnedPart(**p) for p in kept["parts"]),
                    )
                    for name, kept in sorted(data["lists"].items())
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise OwnedError(
                    f"{self.path.name} cannot be read ({exc}); delete it and "
                    "import the lists again"
                ) from exc
            self._seen = seen
        return self._lists

    def put(self, given: OwnedList) -> OwnedList | None:
        """Keep a list, in place of the one of the same name.

        Args:
            given: The list.

        Returns:
            The list it replaced, if there was one.
        """
        kept = {one.name: one for one in self.lists()}
        before = kept.get(given.name)
        kept[given.name] = given
        self._write(kept.values())
        return before

    def forget(self, name: str) -> bool:
        """Drop a list.

        Args:
            name: The list's name.

        Returns:
            Whether there was one.
        """
        kept = {one.name: one for one in self.lists()}
        if kept.pop(name, None) is None:
            return False
        self._write(kept.values())
        return True

    def _write(self, lists: Iterable[OwnedList]) -> None:
        blank = asdict(OwnedPart(row=0, state="named"))
        data = {
            "layout": LAYOUT,
            "lists": {
                one.name: {
                    "file": one.file,
                    "read_on": one.read_on,
                    "parts": [
                        {
                            k: v
                            for k, v in asdict(p).items()
                            if k in ("row", "state") or v != blank[k]
                        }
                        for p in one.parts
                    ],
                }
                for one in lists
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        beside = self.path.with_suffix(".tmp")
        beside.write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(beside, self.path)
        self._seen = None

    def holding(self, mpn: str) -> list[dict[str, Any]]:
        """Where one part is held.

        Args:
            mpn: The maker's part number.

        Returns:
            For each row of that number that is not flagged, its list, how
            many there are and where.
        """
        return [
            _held(one, part)
            for one in self.lists()
            for part in one.parts
            if part.state != "flagged" and part.mpn and same_number(part.mpn, mpn)
        ]

    def codes(self) -> dict[int, list[dict[str, Any]]]:
        """The parts the catalogue lists, by LCSC number, that are not used up.

        Returns:
            For each, where it is held.
        """
        out: dict[int, list[dict[str, Any]]] = {}
        for one in self.lists():
            for part in one.parts:
                if part.state == "listed" and part.lcsc and part.quantity != 0:
                    out.setdefault(part.lcsc, []).append(_held(one, part))
        return out

    def described(
        self,
        kind: str,
        value: float,
        *,
        package: str | None = None,
        tolerance: float | None = None,
        minimums: dict[str, float] | None = None,
        dielectric: str | None = None,
    ) -> list[dict[str, Any]]:
        """Plain parts no catalogue lists that fit a search, by their own rows.

        Args:
            kind: The kind of part.
            value: Its value, in ohms, farads or henries.
            package: The package wanted.
            tolerance: The widest tolerance accepted, in percent.
            minimums: The least ratings accepted, by field name.
            dielectric: The dielectric wanted.

        Returns:
            The parts. One whose row does not give a figure that was asked
            for is kept, and names it under ``not_stated``: the person can
            look at the reel, which a distributor's part does not allow.
        """
        out: list[dict[str, Any]] = []
        for one in self.lists():
            for part in one.parts:
                if (
                    part.kind != kind
                    or part.state not in ("described", "named")
                    or part.value is None
                    or part.quantity == 0
                    or abs(part.value - value) > 1e-6 * value
                ):
                    continue
                asked: list[tuple[str, Any, bool]] = []
                if package is not None:
                    fits = part.package.casefold() == package.casefold()
                    asked.append(("package", part.package or None, fits))
                if tolerance is not None:
                    given = part.tolerance
                    asked.append(
                        ("tolerance", given, given is not None and given <= tolerance)
                    )
                for name, least in (minimums or {}).items():
                    rating = cast("float | None", getattr(part, name, None))
                    asked.append((name, rating, rating is not None and rating >= least))
                if dielectric is not None:
                    fits = (part.dielectric or "").casefold() == dielectric.casefold()
                    asked.append(("dielectric", part.dielectric, fits))
                if any(given is not None and not fits for _, given, fits in asked):
                    continue
                row = {**shown(part), "held": [_held(one, part)]}
                missing = [name for name, given, _ in asked if given is None]
                if missing:
                    row["not_stated"] = missing
                out.append(row)
        return out

    def search(self, words: str) -> list[dict[str, Any]]:
        """The rows holding every word, in any of their texts.

        Args:
            words: The words, in any letter case; empty for every row.

        Returns:
            The rows as a tool shows them, with where each is held.
        """
        wanted = words.casefold().split()
        out: list[dict[str, Any]] = []
        for one in self.lists():
            for part in one.parts:
                text = " ".join(
                    (
                        part.mpn,
                        f"C{part.lcsc}" if part.lcsc else "",
                        part.manufacturer,
                        part.description,
                        part.package,
                        part.kind,
                        part.location,
                    )
                ).casefold()
                if all(word in text for word in wanted):
                    out.append({**shown(part), "held": [_held(one, part)]})
        return out


def _held(one: OwnedList, part: OwnedPart) -> dict[str, Any]:
    out: dict[str, Any] = {"list": one.name, "quantity": part.quantity}
    if part.location:
        out["location"] = part.location
    return out


def shown(part: OwnedPart) -> dict[str, Any]:
    """A row as a tool shows it: only what it gives.

    Args:
        part: The row.

    Returns:
        Its number, its words and the figures read from it.
    """
    out: dict[str, Any] = {}
    if part.mpn:
        out["mpn"] = part.mpn
    if part.lcsc is not None:
        out["lcsc"] = f"C{part.lcsc}"
    for name in ("manufacturer", "description", "package", "kind", "dielectric"):
        if getattr(part, name):
            out[name] = getattr(part, name)
    if part.value is not None:
        out["value"] = f"{part.value:.6g} {_UNITS[part.kind]}"
    for name, unit in (("tolerance", "%"), ("v_rating", " V"), ("p_rating", " W")):
        figure = getattr(part, name)
        if figure is not None:
            out[name] = f"{figure:.4g}{unit}"
    if part.state == "flagged":
        out["flagged"] = part.why
    return out
