# pypdfium2 has no complete type information, which a strict type checker
# cannot follow.
# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false
# pyright: reportUnknownArgumentType=false, reportMissingTypeStubs=false
"""Prove a part's figures and pins against its own datasheet, or say they are not.

A model writes a chip's figures and pins from memory, and a wrong one reads
like a right one: a typical current limit given as the least, a pinout of
the same chip in another package. This module opens the datasheet Kairo
keeps and looks for each figure and each pin. What it says of each is one
of three things:

- ``proven``: found, under the right name, in the right column, in the
  right unit;
- ``wrong``: the datasheet gives this figure or pin another value;
- ``unproven``: neither. Nothing is claimed, and the reason is given.

The two mistakes are not alike. Calling a wrong figure proven hides it for
good, and calling a right one wrong sends a model to break a sound design,
so each of those needs positive evidence on the page. Everything else,
whatever the reason, falls to ``unproven``, which a person or a model
settles by looking.

Words are read with their places on the page. A pin table is a column of
names beside a column of numbers, so a pin is read where a name and a
number share a line, and a column counts only where most of the symbol's
names meet numbers in it. A limits table is read the way
`kairo.parts.datasheet` reads one, by which heading each figure is under.
A drawing of a package is a picture, and is not read.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal

Verdict = Literal["proven", "wrong", "unproven"]

#: A gap wider than this share of the letters' height parts two words.
_WORD_GAP = 0.12
#: Two words are on one line if their middles are within this share of the
#: letters' height.
_SAME_LINE = 0.6
#: The share of a symbol's named pins a column must hold before it is taken
#: for the part's pin table.
_COLUMN_SHARE = 0.5
#: A table's heading is within this many points of its first row.
_HEADING_ROOM = 50.0
#: Figures this close are the same figure, written to fewer places.
_CLOSE = 0.0011
_DASHES = str.maketrans({"\u2212": "-", "\u2013": "-", "\u2012": "-", "\u2010": "-"})
_FIGURE = re.compile(r"[+\-\u00b1]?\d+(?:\.\d+)?")
_PIN_NUMBER = re.compile(r"[A-Z]?\d{1,3}")
_PIN_SPAN = re.compile(r"(\d{1,3})-(\d{1,3})")
#: A mark after a name that points to a note under the table.
_FOOTNOTE = re.compile(r"[\[(]\d[\])]$")
#: Words a pin table has over its columns and a drawing of a package has not.
_TABLE_WORDS = frozenset(
    {"PIN", "PINS", "NO", "NUMBER", "NAME", "SYMBOL", "DESCRIPTION", "FUNCTION", "TYPE"}
)
#: Names of the metal pad under a package, which few pin tables number.
_UNCONNECTED = frozenset({"NC", "DNC", "NIC"})
_PAD_NAMES = frozenset(
    {"EP", "PAD", "EPAD", "GNDPAD", "PGND", "THERMALPAD", "POWERPAD", "EXPOSEDPAD"}
)
_HEADINGS = {
    "MIN": "min",
    "MINIMUM": "min",
    "TYP": "typ",
    "TYPICAL": "typ",
    "NOM": "typ",
    "MAX": "max",
    "MAXIMUM": "max",
}


@dataclass(frozen=True, slots=True)
class Word:
    """A word and the box it is printed in, in points from the bottom left."""

    text: str
    left: float
    bottom: float
    right: float
    top: float

    @property
    def middle(self) -> float:
        """The height of its middle on the page."""
        return (self.bottom + self.top) / 2

    @property
    def centre(self) -> float:
        """The place of its middle across the page."""
        return (self.left + self.right) / 2

    @property
    def height(self) -> float:
        """The height of its letters' box."""
        return self.top - self.bottom


@dataclass(frozen=True, slots=True)
class Proof:
    """What the datasheet says of one figure or of a part's pins.

    Attributes:
        verdict: ``proven``, ``wrong`` or ``unproven``.
        detail: Where it was found, what was found instead, or why nothing
            can be said.
        page: The page, from 1, where there is one.
        limit: ``min`` or ``max`` where a proven figure is the datasheet's
            limit and the design did not say so.
    """

    verdict: Verdict
    detail: str
    page: int | None = None
    limit: str = ""


@dataclass(frozen=True, slots=True)
class Sheet:
    """A datasheet's words, page by page.

    Attributes:
        name: The file's name.
        pages: Each page's words, in the order they are drawn.
    """

    name: str
    pages: tuple[tuple[Word, ...], ...]
    _lines: dict[int, list[list[Word]]] = field(
        default_factory=dict[int, list[list[Word]]], compare=False, repr=False
    )

    def lines(self, page: int) -> list[list[Word]]:
        """A page's lines of words, top to bottom, each left to right.

        Args:
            page: The page, from 1.

        Returns:
            The lines.
        """
        if page not in self._lines:
            lines: list[list[Word]] = []
            for word in sorted(self.pages[page - 1], key=lambda w: -w.middle):
                last = lines[-1][0] if lines else None
                if last is None or last.middle - word.middle > _SAME_LINE * max(
                    4.0, min(last.height, word.height)
                ):
                    lines.append([])
                lines[-1].append(word)
            self._lines[page] = [sorted(line, key=lambda w: w.left) for line in lines]
        return self._lines[page]


def read_sheet(pdf: Path, pages: int | None = None) -> Sheet:
    """Read a datasheet's words and where each is printed.

    A sheet already read, and not changed since, is not read again.

    Args:
        pdf: The datasheet.
        pages: How many pages to read from the first; all if not given.

    Returns:
        Its words.

    Raises:
        OSError: If the file cannot be opened.
        ValueError: If it is not a PDF that can be read, or the reader is
            not installed.
    """
    found = pdf.stat()
    read = _read if pages is None else _read_first
    return read(str(pdf), found.st_mtime_ns, found.st_size, pages)


@lru_cache(maxsize=24)
def _read(pdf: str, _changed: int, _size: int, pages: int | None) -> Sheet:
    return _words_of(pdf, pages)


@lru_cache(maxsize=512)
def _read_first(pdf: str, _changed: int, _size: int, pages: int | None) -> Sheet:
    return _words_of(pdf, pages)


def _words_of(pdf: str, count: int | None) -> Sheet:
    try:
        import pypdfium2
        import pypdfium2.raw as raw
    except ImportError as exc:
        raise ValueError(
            "reading a PDF needs an extra package: pip install kairo[datasheets]"
        ) from exc
    try:
        document = pypdfium2.PdfDocument(pdf)
    except pypdfium2.PdfiumError as exc:
        raise ValueError(f"{Path(pdf).name} could not be read as a PDF") from exc
    pages: list[tuple[Word, ...]] = []
    try:
        for number in range(min(len(document), count or len(document))):
            page = document[number]
            text = page.get_textpage()
            words: list[list[float | str]] = []
            open_word = False
            for i in range(text.count_chars()):
                letter = chr(raw.FPDFText_GetUnicode(text.raw, i))
                if letter.isspace() or letter in "\x00\x02\ufffe\uffff":
                    open_word = False
                    continue
                left, bottom, right, top = text.get_charbox(i, loose=True)
                if open_word:
                    word = words[-1]
                    height = float(word[4]) - float(word[2])
                    gap = left - float(word[3])
                    apart = bottom > float(word[4]) or top < float(word[2])
                    if -2 < gap < height * _WORD_GAP and not apart:
                        word[0] = f"{word[0]}{letter}"
                        word[2] = min(float(word[2]), bottom)
                        word[3] = right
                        word[4] = max(float(word[4]), top)
                        continue
                words.append([letter, left, bottom, right, top])
                open_word = True
            pages.append(
                tuple(
                    Word(str(w[0]), float(w[1]), float(w[2]), float(w[3]), float(w[4]))
                    for w in words
                )
            )
    finally:
        document.close()
    return Sheet(Path(pdf).name, tuple(pages))


# Which part a datasheet is for


def _plain(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


_PACKAGE = re.compile(
    r"([A-Z]*(?:SOP|QFN|DFN|SON|QFP)|SOIC|SO|SOT|TO)-?(\d+)(?:-(\d+))?(?:EP)?(?![\dA-Z])"
)
#: The first heading under a datasheet's title.
_FIRST_HEADING = re.compile(
    r"(?:\d\s*\.?\s*)?(?:features|description|general description|product summary|"
    r"applications?|key features)\b",
    re.I,
)
_TITLE_RANGE = re.compile(r"([A-Z]+(?:\d+[A-Z]+)??)(\d+(?:\.\d+)?)([A-Z]*)")


def may_be_about(sheet: Sheet, number: str) -> bool:
    """Whether a datasheet's title is how a part number starts.

    A datasheet also names the parts it can stand in for, so only the title
    and the running header count: TLV761's sheet says it replaces the
    LM1117, and its figures are not the LM1117's.

    Args:
        sheet: The datasheet, or its first two pages.
        number: The maker's part number.

    Returns:
        Whether `is_about` is worth asking of the whole sheet.
    """
    return _title_of(sheet, number) is not None


def is_about(sheet: Sheet, number: str) -> bool:
    """Whether a datasheet is a part number's own.

    Its title must be how the number starts, and what follows must be an
    option set off by a dash or a slash, or else the number must be printed
    in the sheet in full. One letter more can be another chip with a
    datasheet of its own, as TPS54360B is beside TPS54360, and one digit
    more nearly always is.

    Args:
        sheet: The whole datasheet.
        number: The maker's part number.

    Returns:
        Whether it is that part's.
    """
    title = _title_of(sheet, number)
    if title is None:
        return False
    rest = _after(number, len(title))
    return not rest or rest[0] in "-/ _" or lists_number(sheet, number)


def _after(number: str, count: int) -> str:
    """What follows the first ``count`` letters and digits of a number."""
    for i, letter in enumerate(number):
        if count == 0:
            return number[i:]
        count -= letter.isascii() and letter.isalnum()
    return ""


def lists_number(sheet: Sheet, number: str) -> bool:
    """Whether a datasheet prints a part number in full, as orderable.

    A title is how several numbers start, and a letter more can be another
    chip with a datasheet of its own, as TPS54360B is.

    Args:
        sheet: The whole datasheet.
        number: The maker's part number.

    Returns:
        Whether the number, or a longer one that starts with it, is printed.
    """
    wanted = _plain(number)
    for page in sheet.pages:
        for i, word in enumerate(page):
            if not _plain(word.text).startswith(wanted[:2]):
                continue
            # A number may be set with gaps, as ``AP2112K - 3.3``, but only a
            # dash joins two words: ``TPS5420 2-A`` is no TPS54202.
            joined, dashed = "", True
            for part in page[i : i + 4]:
                text = part.text.translate(_DASHES)
                if not dashed and not text.startswith("-"):
                    break
                joined += _plain(text)
                if joined.startswith(wanted):
                    return True
                if not wanted.startswith(joined):
                    break
                dashed = text.endswith("-")
    return False


def _titles(sheet: Sheet) -> list[list[Word]]:
    """The first page's lines above its first heading, and page 2's header."""
    out: list[list[Word]] = []
    if sheet.pages:
        for line in sheet.lines(1)[:12]:
            if _FIRST_HEADING.match(" ".join(word.text for word in line)):
                break
            out.append(line)
    if len(sheet.pages) > 1:
        out += sheet.lines(2)[:2]
    return out


def _title_of(sheet: Sheet, number: str) -> str | None:
    """The longest start of a number that a title names, or None."""
    wanted = _plain(number)
    named = [name for line in _titles(sheet) for name in _names(line, wanted)]
    return max(named, key=len, default=None)


def _names(line: Sequence[Word], wanted: str) -> list[str]:
    """The starts of a number that a title line names, singly or in a range."""
    found: list[str] = []
    for before, word in zip(("", *(w.text for w in line)), line, strict=False):
        if before.lower() == "use":
            continue  # "Not recommended for new design, use ..." names another.
        for piece in re.split(r"[,;/()]", word.text):
            # The mark of an automotive grade comes last in the number.
            named = _plain(piece).removesuffix("Q1")
            if (
                len(named) >= 4
                and re.search(r"\d", named)
                and re.match(r"[A-Z]", named)
            ):
                found.append(piece.upper().strip(".:"))
    out = [
        named
        for name in found
        if wanted.startswith(named := _plain(name).removesuffix("Q1"))
    ]
    text = " ".join(word.text for word in line).lower()
    if out or not re.search(r"\s(?:-|\u2013|\u2212|thru|through|to)\s", text):
        return out
    ends = [_TITLE_RANGE.fullmatch(name) for name in found]
    own = _TITLE_RANGE.match(wanted)
    if len(ends) < 2 or own is None or ends[0] is None or ends[1] is None:
        return []
    low, high = ends[0], ends[1]
    if (
        low[1] == high[1] == own[1]
        and float(low[2]) <= float(own[2]) <= float(high[2])
        and own[3].startswith(low[3])
    ):
        return [own[1] + own[2] + low[3]]
    return []


# Pins


@dataclass(frozen=True, slots=True)
class _Column:
    """One reading of a pin table: the numbers a column gives each name."""

    page: int
    #: Where the numbers and the names stand across the page.
    places: tuple[float, float]
    numbers: dict[str, frozenset[str]]
    #: The words printed over the numbers, which may name a package.
    over: tuple[str, ...]
    #: Whether the words over it are a pin table's, not a drawing's.
    table: bool

    def judge(
        self, wanted: Mapping[str, frozenset[str]]
    ) -> tuple[list[str], list[str]]:
        """The names this column agrees on, and those it does not."""
        right = [n for n, got in self.numbers.items() if got & wanted[n]]
        return right, [n for n in self.numbers if n not in right]

    def package(self, hints: Sequence[str], codes: Sequence[str]) -> int:
        """How much of a package's name over this column the hints hold."""
        found = [
            len(plain)
            for word in self.over
            if len(plain := _plain(word)) >= 2
            and (
                any(
                    hint.endswith(plain) if len(plain) < 4 else plain in hint
                    for hint in hints
                )
                or any(plain.startswith(c) or plain.endswith(c) for c in codes)
            )
        ]
        return max(found, default=0)


def _package_codes(footprint: str) -> list[str]:
    """A footprint's package as a pin table may head its column.

    KiCad says ``QFN-28-1EP_6x6mm`` and ``SOT-23-5``; a table says
    ``HVQFN28`` and ``SOT25``.
    """
    found = _PACKAGE.match(footprint.upper())
    if found is None:
        return []
    family, size, pins = found.groups()
    if family == "SOT" and size == "23":
        return [f"SOT23{pins or 3}", f"SOT2{pins or 3}"]
    if family == "SOIC":
        return [f"SOIC{size}", f"SO{size}"]
    return [f"{family}{size}"]


def pin_aliases(name: str) -> frozenset[str]:
    """The ways a datasheet may print a symbol's pin name.

    KiCad marks an overbar as ``~{EN}`` and joins a pin's uses with a
    slash; a datasheet may print any one of them.

    Args:
        name: The symbol's pin name.

    Returns:
        The names in plain capitals, empty for a pin with no name.
    """
    bare = name.replace("~{", "").replace("}", "")
    found = {_pin_name(part) for part in (bare, *re.split(r"[/,]", bare))}
    return frozenset(found - {""})


def _pin_name(text: str) -> str:
    # A sign is part of a name (IN+ and IN- are two pins).
    bare = _FOOTNOTE.sub("", text.translate(_DASHES))
    return re.sub(r"[^A-Z0-9+\-]", "", bare.upper())


def _pin_numbers(text: str) -> frozenset[str] | None:
    """The pins a cell lists, such as ``4``, ``4,6`` or ``4-6``; None if not one."""
    found: set[str] = set()
    for part in text.translate(_DASHES).strip("()[],;").split(","):
        span = _PIN_SPAN.fullmatch(part)
        if span is not None:
            first, last = int(span[1]), int(span[2])
            if not first < last < first + 64:
                return None
            found |= {str(n) for n in range(first, last + 1)}
        elif _PIN_NUMBER.fullmatch(part):
            found.add(part)
        else:
            return None
    return frozenset(found)


def check_pins(
    sheet: Sheet, pins: Iterable[tuple[str, str]], hints: Iterable[str] = ()
) -> Proof:
    """Compare a symbol's pins with the datasheet's pin table.

    Args:
        sheet: The part's datasheet.
        pins: Each pin of the symbol as its number and its name.
        hints: The part number and the footprint. Where the table has a
            column for each package, one that is named in these is the
            part's own.

    Returns:
        ``proven`` if every named pin has its number in the part's column;
        ``wrong`` if that column gives a pin another number; otherwise
        ``unproven``, with what could not be read.
    """
    gathered: dict[str, set[str]] = defaultdict(set)
    for number, name in pins:
        if pin_aliases(name):
            gathered[name].add(number)
    wanted = {name: frozenset(numbers) for name, numbers in gathered.items()}
    if len(wanted) < 3:
        return Proof("unproven", "too few named pins to find in a table")
    count = sum(len(numbers) for numbers in wanted.values())
    columns = [
        column
        for column in _pin_columns(sheet, wanted)
        if column.table
        and len(column.numbers) >= max(3, _COLUMN_SHARE * len(wanted))
        # Different names on one number: a column of something else.
        and len(set(column.numbers.values())) >= 0.8 * len(column.numbers)
        and all(
            not n.isdigit() or 0 < int(n) <= 2 * count + 4
            for got in column.numbers.values()
            for n in got
        )
    ]
    if not columns:
        return Proof("unproven", "no pin table could be read in its datasheet")
    # A shorter reading of the same table is not another package's column.
    most = max(len(column.numbers) for column in columns)
    columns = [c for c in columns if len(c.numbers) >= 0.75 * most]
    hints = [hint for hint in hints if hint]
    plain = [_plain(hint) for hint in hints]
    codes = [code for hint in hints for code in _package_codes(hint)]
    fit = max(column.package(plain, codes) for column in columns)
    own = [c for c in columns if c.package(plain, codes) == fit] if fit else columns
    best = min(own, key=lambda c: (len(c.judge(wanted)[1]), -len(c.numbers)))
    right, other = best.judge(wanted)
    if other:
        shown = ", ".join(
            f"{name} is pin {_listed(best.numbers[name])}, not {_listed(wanted[name])}"
            for name in other[:4]
        )
        return Proof("wrong", shown, best.page)
    if any(c.judge(wanted)[1] for c in own):
        packages = ", ".join(sorted({" ".join(c.over) for c in own if c.over}))
        return Proof(
            "unproven",
            "the pins agree with one package's column and not another's"
            + (f" ({packages})" if packages else "")
            + ": give the full part number and the footprint",
            best.page,
        )
    last = max((int(n) for ns in wanted.values() for n in ns if n.isdigit()), default=0)
    left = [name for name in wanted if name not in best.numbers]
    pad = [
        n
        for n in left
        if wanted[n] == frozenset({str(last)}) and _pin_name(n) in _PAD_NAMES
    ]
    # A pin that connects to nothing cannot be wired wrongly by its name.
    left = [n for n in left if n not in pad and _pin_name(n) not in _UNCONNECTED]
    if left:
        said = _printed_names(sheet, best)
        shown = ", ".join(
            f"{name} ({_listed(wanted[name])}"
            + "".join(
                f", where the table says {said[n]}"
                for n in sorted(wanted[name])[:1]
                if n in said
            )
            + ")"
            for name in left[:6]
        )
        return Proof(
            "unproven",
            f"{len(right)} of {len(wanted)} pin names agree; not read: {shown}"
            + (f" and {len(left) - 6} more" if len(left) > 6 else ""),
            best.page,
        )
    said = f"all {len(right)} pin names agree"
    return Proof(
        "proven",
        said + (f"; the table does not number the pad {pad[0]}" if pad else ""),
        best.page,
    )


def _listed(numbers: Iterable[str]) -> str:
    return "/".join(sorted(numbers, key=lambda n: (len(n), n)))


def _pin_columns(sheet: Sheet, wanted: Mapping[str, frozenset[str]]) -> list[_Column]:
    """Every column of numbers that stands beside a column of the pins' names."""
    called: dict[str, set[str]] = defaultdict(set)
    for name in wanted:
        for alias in pin_aliases(name):
            called[alias].add(name)
    found: list[_Column] = []
    for page in range(1, len(sheet.pages) + 1):
        pairs: list[tuple[Word, Word]] = []
        for line in sheet.lines(page):
            names = [w for w in line if _pin_name(w.text) in called]
            if names:
                numbers = [w for w in line if _pin_numbers(w.text)]
                pairs += [(n, w) for n in names for w in numbers if w is not n]
        columns: list[list[tuple[Word, Word]]] = []
        for pair in sorted(pairs, key=lambda p: p[1].centre):
            if not columns or pair[1].centre - columns[-1][-1][1].centre > 3:
                columns.append([])
            columns[-1].append(pair)
        for column in columns:
            aligned = _aligned(column)
            if not aligned:
                continue
            read: dict[str, set[str]] = defaultdict(set)
            for name_word, number_word in aligned:
                for name in called[_pin_name(name_word.text)]:
                    read[name] |= _pin_numbers(number_word.text) or frozenset()
            place = sum(w.centre for _, w in aligned) / len(aligned)
            over, table = _words_over(sheet, page, aligned, place)
            found.append(
                _Column(
                    page,
                    (place, min(n.left for n, _ in aligned)),
                    {name: frozenset(got) for name, got in read.items()},
                    over,
                    table,
                )
            )
    return _continued(found)


def _printed_names(sheet: Sheet, column: _Column) -> dict[str, str]:
    """The names a pin table prints beside each number of a column."""
    place, edge = column.places
    out: dict[str, str] = {}
    for line in sheet.lines(column.page):
        numbers = [
            w for w in line if abs(w.centre - place) < 3 and _pin_numbers(w.text)
        ]
        names = [w.text for w in line if abs(w.left - edge) < 3]
        if len(numbers) == 1 and names and not _pin_numbers(names[0]):
            for number in _pin_numbers(numbers[0].text) or ():
                out.setdefault(number, names[0])
    return out


def _aligned(pairs: Sequence[tuple[Word, Word]]) -> list[tuple[Word, Word]]:
    """The pairs whose names stand in one column, set left or centred."""
    best: list[tuple[Word, Word]] = []
    for anchor, _ in pairs:
        left = [p for p in pairs if abs(p[0].left - anchor.left) < 3]
        middle = [p for p in pairs if abs(p[0].centre - anchor.centre) < 3]
        best = max(best, left, middle, key=len)
    return best


def _words_over(
    sheet: Sheet, page: int, pairs: Sequence[tuple[Word, Word]], place: float
) -> tuple[tuple[str, ...], bool]:
    """What is printed over a column's numbers, and whether a table's heading is."""
    top = max(max(a.top, b.top) for a, b in pairs)
    lines = [
        line for line in sheet.lines(page) if 0 < line[0].middle - top < _HEADING_ROOM
    ]
    table = any(_plain(word.text) in _TABLE_WORDS for line in lines for word in line)
    over = tuple(
        word.text
        for line in lines
        for word in line
        if word.left - 8 <= place <= word.right + 8
        and _plain(word.text) not in _TABLE_WORDS
    )
    return over, table


def _continued(columns: list[_Column]) -> list[_Column]:
    """Join a table's column to the same column on the page after."""
    out: list[_Column] = []
    for column in sorted(columns, key=lambda c: c.page):
        out.append(column)
        for before in [c for c in out if c.page == column.page - 1 and c.table]:
            if (
                abs(before.places[0] - column.places[0]) < 4
                and abs(before.places[1] - column.places[1]) < 24
                and column.table
                and len(before.numbers) >= 3
                and not set(before.numbers) & set(column.numbers)
            ):
                out.append(
                    _Column(
                        column.page,
                        column.places,
                        {**before.numbers, **column.numbers},
                        before.over,
                        True,
                    )
                )
    return out


# Figures


_Careful = Literal["high", "low", "exact"]


@dataclass(frozen=True, slots=True)
class _Known:
    """How a parameter is printed, and which way it is safe to be wrong.

    Attributes:
        unit: The base unit Kairo keeps it in.
        called: What its row's name says.
        never: What a row that is about something else says.
        careful: The side that is cautious to assume: ``high`` for what a
            part takes or loses, ``low`` for what it can do, and ``exact``
            for what is a mistake either way, as a reference voltage is.
    """

    unit: str
    called: re.Pattern[str]
    never: re.Pattern[str]
    careful: _Careful


def _known(unit: str, called: str, never: str, careful: _Careful) -> _Known:
    return _Known(
        unit, re.compile(called, re.I), re.compile(never or r"(?!)", re.I), careful
    )


_NOT_A_LEVEL = (
    "current|leakage|hysteresis|line reg|load reg|over.?volt|under.?volt|threshold|"
    "drift|temperature|ripple|noise|rising|falling|power.?good"
)
#: The parameters whose rows have a name plain enough to be told by.
_FIGURES: dict[str, _Known] = {
    "v_ref": _known(
        "V",
        r"feedback.*volt|reference volt|voltage reference|regulation voltage",
        _NOT_A_LEVEL,
        "exact",
    ),
    "v_out": _known(
        "V", r"output voltage", _NOT_A_LEVEL + "|accuracy|low|high", "exact"
    ),
    "v_dropout": _known("V", r"drop.?out", "current|recovery", "high"),
    "i_out_max": _known(
        "A",
        r"output current|load current",
        "short|limit|leak|peak|pulse|quiescent|level|receiver|digital|rectified",
        "low",
    ),
    "i_limit": _known(
        "A",
        r"current.?limit|switch current|limit current",
        "short|foldback|thermal|input",
        "low",
    ),
    "i_q": _known(
        "A",
        r"quiescent|ground.?pin current|ground current|non.?switching",
        "shutdown|standby|disabled",
        "high",
    ),
    "i_adj": _known("A", r"adj.*current", "change", "high"),
    "f_sw": _known(
        "Hz",
        r"switching freq|oscillator freq|oscillation freq",
        "range|sync|foldback|shift|minimum|maximum",
        "exact",
    ),
    "theta_ja": _known(
        "degC/W",
        r"junction.{0,4}(?:to|-).{0,4}ambient|[R\u0398\u03b8]\s?\u03b8?JA\b",
        "case|board|top|lead",
        "high",
    ),
    "t_j_max": _known(
        "degC",
        r"junction.*temp",
        "storage only|coefficient|shutdown|rising|falling",
        "low",
    ),
    "v_f": _known("V", r"forward volt", "breakdown", "high"),
    "i_rating": _known(
        "A",
        r"average.*(?:forward|rectified)|forward current|rectified.*current|"
        r"continuous drain|drain current|collector current",
        "surge|peak|pulse|zero gate|cut.?off|leak|on.?state|repetitive",
        "low",
    ),
    "v_rating": _known(
        "V",
        r"repetitive.*reverse volt|working peak reverse|drain.{0,3}source volt|"
        r"collector.{0,3}emitter volt|dc blocking",
        "rms|saturation|on.?state|breakdown",
        "low",
    ),
    "v_rwm": _known("V", r"stand.?off|working.*volt", "", "low"),
    "v_clamp": _known("V", r"clamping volt", "", "high"),
}
#: Figures a part has one of, whatever is done with it. The others depend on
#: the load, a resistor or the board, so one that is not in the table may
#: still be right, and is never called wrong for that.
_FIXED = frozenset(
    {"v_ref", "i_adj", "i_q", "i_limit", "i_out_max", "i_rating", "v_rating"}
    | {"v_rwm", "v_clamp", "t_j_max"}
)
#: Ratings, whose printed maximum is what the part is sure to stand: a design
#: that calls it the least the part can do is saying the same.
_RATINGS = frozenset({"i_out_max", "i_rating", "v_rating", "v_rwm", "t_j_max"})
#: A tolerance, and the figure it is the tolerance of.
_TOLERANCES = {
    "v_ref_tolerance": "v_ref",
    "v_out_tolerance": "v_out",
    "v_f_tolerance": "v_f",
}
#: The parameters `check_figures` can look for.
PROVABLE = frozenset(_FIGURES) | frozenset(_TOLERANCES)
_SCALES = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "\u00b5": 1e-6,
    "\u03bc": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
}
_UNIT = re.compile(
    r"([pnu\u00b5\u03bcmkKMG]?)(V|A|Hz|F|H|W|\u2126|\u03a9)(?:dc|DC|rms)?"
)
#: The columns of one table are all within this many points of a figure.
_COLUMN_ROOM = 24.0


def read_unit(text: str) -> tuple[str, float] | None:
    """Read a printed unit such as ``mV``, ``mAdc`` or ``\u00b0C/W``.

    Args:
        text: What is printed, without its figure.

    Returns:
        The base unit as Kairo writes it, and how many of it one is.
    """
    bare = text.strip("().,;")
    heat = re.sub(r"[\u00b0\u00ba\uf0b0\s]", "", bare)
    if heat in ("C/W", "K/W"):
        return "degC/W", 1.0
    if heat == "C" and heat != bare:
        return "degC", 1.0
    if bare == "%":
        return "%", 1.0
    found = _UNIT.fullmatch(bare)
    if found is None:
        return None
    unit = "ohm" if found[2] in "\u2126\u03a9" else found[2]
    return unit, _SCALES[found[1]]


@dataclass(frozen=True, slots=True)
class _Line:
    """A line of a table that gives figures.

    Attributes:
        page: Its page.
        name: The words before its conditions, which name the parameter.
        figures: Its figures in base units, by ``min``, ``typ``, ``max`` or,
            where the table has no such columns, ``value``.
        unit: The base unit.
        shown: The line as printed, for a person to see.
        unsure: Why the figure cannot be told from others on the line.
        rivals: What the same row gives for other packages, in base units.
        beside: Whether it is a line with no name of its own that may be in
            the cell of the name it was given, or in the one next to it.
        absolute: Whether its table is of absolute maximum ratings.
    """

    page: int
    name: str
    figures: dict[str, float]
    unit: str
    shown: str
    unsure: str = ""
    rivals: tuple[float, ...] = ()
    beside: bool = False
    absolute: bool = False


def _table_lines(
    sheet: Sheet, hints: Sequence[str], codes: Sequence[str] = (), number: str = ""
) -> list[_Line]:
    """Every line of every table that has a name, a figure and a unit.

    Args:
        sheet: The datasheet.
        hints: The part number and the footprint, in plain capitals.
        codes: The part's package, as `_package_codes` gives it.
        number: The part number as written, which leaves out a table titled
            for another version of the part.
    """
    out: list[_Line] = []
    stem = _title_of(sheet, number) or ""
    for page in range(1, len(sheet.pages) + 1):
        lines = sheet.lines(page)
        units = [_line_unit(line) for line in lines]
        columns: dict[str, float] = {}
        conditions: float | None = None
        heading: int | None = None
        thermal = False
        version: bool | None = True
        absolute = False
        named: dict[int, _Line] = {}
        nameless: dict[int, _Line] = {}
        scales: dict[int, tuple[str, float]] = {}
        for i, line in enumerate(lines):
            found = _limit_headings(line)
            if found is not None:
                columns, conditions = found
                version = _own_version(
                    lines[max(heading or 0, i - 6) : i], stem, number
                )
                title = " ".join(
                    w.text for row in lines[max(heading or 0, i - 4) : i] for w in row
                )
                absolute = "ABSOLUTE MAXIMUM" in title.upper()
                heading = i
                thermal = "THERMAL METRIC" in " ".join(w.text for w in line).upper()
                continue
            if version is False:
                continue
            if heading is None or lines[heading][0].middle - line[0].middle > 620:
                continue
            read = _line_figures(line, columns, conditions, lines[heading:i], hints)
            if read is None:
                continue
            name, figures, unsure = read
            if _CONDITION.match(name):
                name = ""  # IOUT = 600mA: one of the lines of a named cell.
            if version is None:
                unsure = "the table is for one version of the part"
            rivals = _all_figures(line) if not columns else []
            if _packages_in(line):
                stack = _package_stack(lines, i)
                rivals = [f for other in stack for f in _all_figures(other)]
                own = _package_line(stack, codes)
                if own is None:
                    unsure = "the row is for one package, which is not the part's"
                else:
                    line, figures = own, _only_figure(own)
            unit = units[i] or _unit_around(units, i)
            if unit is None and thermal and "JA" in _plain(line[0].text):
                unit = ("degC/W", 1.0)
            if unit is None and not name:
                # Its cell's unit stands on the line with the name.
                unit = ("", 1.0)
            if unit is None:
                continue
            scales[i] = unit
            (named if name else nameless)[i] = _Line(
                page,
                name,
                {side: value * unit[1] for side, value in figures.items()},
                unit[0],
                " ".join(word.text for word in line)[:110],
                unsure,
                tuple(
                    f * unit[1]
                    for f in rivals
                    if not any(_same(f, own) for own in figures.values())
                ),
                absolute=absolute,
            )
        out += named.values()
        for i, line in named.items():
            out += _rest_of_cell(line, i, nameless, scales[i])
    return out


def _rest_of_cell(
    named: _Line,
    at: int,
    nameless: Mapping[int, _Line],
    unit: tuple[str, float],
) -> list[_Line]:
    """The other lines of a cell that gives a figure for several conditions.

    The name stands on the cell's first line or on its middle one, and the
    words do not say which. So a line that is in the cell either way is
    given its name; one that is in it only one way counts against the
    named figure and is never proof by itself.
    """
    above = below = 0
    while at - above - 1 in nameless:
        above += 1
    while at + below + 1 in nameless:
        below += 1
    out: list[_Line] = []
    for step in [*range(-above, 0), *range(1, below + 1)]:
        line = nameless[at + step]
        figures = line.figures
        if not line.unit:
            if step < -below:
                continue  # In neither: the unit is centred as the name is.
            figures = {side: v * unit[1] for side, v in figures.items()}
        out.append(
            replace(
                line,
                name=named.name,
                figures=figures,
                unit=line.unit or unit[0],
                beside=not 0 < step <= above,
            )
        )
    return out


def _own_version(
    above: Sequence[Sequence[Word]], stem: str, number: str
) -> bool | None:
    """Whether a table is for a version of a part, by the lines over it.

    A regulator's datasheet may give each output voltage a table of its own,
    titled ``AP2112-3.3``.

    Returns:
        True if it is, or is for every version; False if it is another's;
        None if the part number does not say which version it is.
    """
    if not stem:
        return True
    options = {
        option
        for line in above
        for word in line
        if (text := word.text.translate(_DASHES)).count("-")
        and _plain(text).startswith(stem)
        and re.search(r"\d", option := _plain(_after(text, len(stem))))
    }
    rest = _plain(_after(number, len(stem)))
    if not options or any(option in rest for option in options):
        return True
    return False if re.search(r"\d", rest) else None


def _packages_in(line: Sequence[Word]) -> list[str]:
    """The packages a table's row names, in plain capitals."""
    return [
        _plain(word.text.upper().removesuffix("EP"))
        for word in line
        if _PACKAGE.match(word.text.upper().removeprefix("U-"))
    ]


def _package_stack(lines: Sequence[list[Word]], i: int) -> list[list[Word]]:
    """The lines of a cell split by package, ``SOT25 184`` over ``SO-8 114``.

    The parameter's name stands beside only one of them.
    """
    stack = [lines[i]]
    for step in (-1, 1):
        at = i + step
        while (
            0 <= at < len(lines) and _packages_in(lines[at]) and _only_figure(lines[at])
        ):
            stack.append(lines[at])
            at += step
    return stack


def _package_line(
    stack: Sequence[list[Word]], codes: Sequence[str]
) -> list[Word] | None:
    """The one line of a stack that is for the part's package, or None."""
    own = [line for line in stack if set(_packages_in(line)) & set(codes)]
    return own[0] if len(own) == 1 and _only_figure(own[0]) else None


def _all_figures(line: Sequence[Word]) -> list[float]:
    return [_number(w) for w in line if _is_figure(w.text)]


def _only_figure(line: Sequence[Word]) -> dict[str, float]:
    """A line's one figure, or nothing if it has none or several."""
    figures = [w for w in line if _is_figure(w.text)]
    return {"value": _number(figures[0])} if len(figures) == 1 else {}


def _limit_headings(
    line: Sequence[Word],
) -> tuple[dict[str, float], float | None] | None:
    """A table's heading line: where MIN, TYP and MAX are, and its conditions.

    A heading with none of the three, as over a ratings table, gives an
    empty mapping; a line that is no heading gives None.
    """
    words = [_plain(word.text) for word in line]
    if not set(words) & {"UNIT", "UNITS"}:
        return None
    columns: dict[str, float] = {}
    for word, plain in zip(line, words, strict=True):
        side = _HEADINGS.get(plain)
        if side is not None and side not in columns:
            columns[side] = word.centre
    conditions = next(
        (
            word.left
            for word, plain in zip(line, words, strict=True)
            if plain in ("TEST", "CONDITIONS", "CONDITION")
        ),
        None,
    )
    if set(columns) == {"max"} and "MAXIMUM" in words:
        columns = {}
    return columns, conditions


def _line_unit(line: Sequence[Word]) -> tuple[str, float] | None:
    """The unit printed after a line's figures, in a word or two."""
    last = max((i for i, w in enumerate(line) if _is_figure(w.text)), default=None)
    alone = 0 if len(line) <= 2 else len(line)
    after = alone if last is None else last + 1
    for i in range(after, min(after + 3, len(line))):
        for text in (line[i].text, "".join(w.text for w in line[i : i + 2])):
            unit = read_unit(text)
            if unit is not None:
                return unit
    return None


def _is_figure(text: str) -> bool:
    return _FIGURE.fullmatch(text.translate(_DASHES)) is not None


#: A resistor among a switching frequency's conditions, such as RT = 200 kΩ.
_SET_BY_PART = re.compile(r"[kM]\s?[Ω\u2126]|\bR\(?(?:T|FREQ|OSC|SET)\)?\b", re.I)


#: The start of a condition, such as ``VIN =`` or ``IOUT ≤``.
_CONDITION = re.compile(r"\S{1,8} ?[=≤≥<>]")


def _unit_around(
    units: Sequence[tuple[str, float] | None], i: int
) -> tuple[str, float] | None:
    """The unit of a cell that spans lines, if the lines about it agree."""
    above = next((u for u in reversed(units[max(0, i - 2) : i]) if u), None)
    below = next((u for u in units[i + 1 : i + 3] if u), None)
    if above and below and above != below:
        return None
    return above or below


def _line_figures(
    line: Sequence[Word],
    columns: Mapping[str, float],
    conditions: float | None,
    above: Sequence[Sequence[Word]],
    hints: Sequence[str],
) -> tuple[str, dict[str, float], str] | None:
    """A table line's name and its figures by column, with any doubt."""
    figures = [w for w in line if _is_figure(w.text)]
    if columns:
        under: dict[str, Word] = {}
        for word in figures:
            side = min(columns, key=lambda s, w=word: abs(columns[s] - w.centre))
            if abs(columns[side] - word.centre) > _COLUMN_ROOM:
                continue
            if side in under:
                return None
            under[side] = word
        if not under:
            return None
        start = min(
            min(columns.values()) - _COLUMN_ROOM, *(w.left for w in under.values())
        )
        edge = min(start, conditions - 2) if conditions is not None else start
        name = " ".join(w.text for w in line if w.right <= edge + 4)
        return name, {side: _number(w) for side, w in under.items()}, ""
    # A ratings or a thermal table: one column, or one for each part or
    # package, told by what is printed over it.
    if not figures:
        return None
    first = next(
        (
            i
            for i, w in enumerate(line)
            if _is_figure(w.text)
            and all(
                _is_figure(x.text)
                or x.text.lower() in ("to", "~", "\u2014", "\u2013", "-")
                or read_unit(x.text)
                or x.text in ("\u00b0",)
                for x in line[i:]
            )
        ),
        None,
    )
    if first is None:
        return None
    figures = [w for w in line[first:] if _is_figure(w.text)]
    name = " ".join(w.text for w in line[:first])
    if any(w.text.lower() == "to" for w in line[first:]):
        return name, {"value": max(_number(w) for w in figures)}, ""
    if len({_number(w) for w in figures}) == 1:
        return name, {"value": _number(figures[0])}, ""
    for size in (3, 2):
        own = [
            w
            for w in figures
            if any(
                len(plain := _plain(over.text)) >= size
                and any(plain == hint or plain in hint for hint in hints)
                for row in above
                for over in row
                if over.left - 6 <= w.centre <= over.right + 6
            )
        ]
        if len({_number(w) for w in own}) == 1:
            return name, {"value": _number(own[0])}, ""
    listed = ", ".join(w.text for w in figures[:6])
    return (
        name,
        {f"value{i}": _number(w) for i, w in enumerate(figures)},
        f"the row has {listed}, one for each package or part",
    )


def _number(word: Word) -> float:
    return float(word.text.translate(_DASHES).lstrip("+\u00b1"))


def _same(a: float, b: float) -> bool:
    return abs(abs(a) - abs(b)) <= _CLOSE * max(abs(a), abs(b))


def _lines_for(sheet: Sheet, hints: Sequence[str]) -> list[_Line]:
    return _table_lines(
        sheet,
        [_plain(hint) for hint in hints],
        [code for hint in hints for code in _package_codes(hint)],
        next((hint for hint in hints if _title_of(sheet, hint)), ""),
    )


@dataclass(frozen=True, slots=True)
class Figure:
    """One of a part's figures, as its datasheet gives it.

    Attributes:
        value: The figure in ``unit``.
        unit: The base unit.
        limit: ``min`` or ``max`` where it is a limit, else empty.
        page: Its page.
        shown: Its row as printed; empty for a tolerance, which is worked
            out from the row of the figure it belongs to.
    """

    value: float
    unit: str
    limit: str
    page: int
    shown: str


def own_figures(sheet: Sheet, hints: Iterable[str]) -> dict[str, Figure]:
    """The figures a part's datasheet gives beyond doubt, by parameter name.

    Each is the one to design with: the limit on the careful side where
    there is one, else the typical figure. One that `check_figures` would
    not prove is left out, so what is given here is never a guess.

    Args:
        sheet: The part's own datasheet.
        hints: The part number and the footprint, as for `check_figures`.

    Returns:
        The figures found; those missing are to be read from the page.
    """
    lines = _lines_for(sheet, [hint for hint in hints if hint])
    out: dict[str, Figure] = {}
    for name, known in _FIGURES.items():
        rows = [row for row in _rows_of(lines, name) if not (row.unsure or row.beside)]
        for side in _sides(name, known.careful):
            held = [row for row in rows if row.figures.get(side)]
            if not held:
                continue
            pick = max if known.careful == "high" else min
            row = pick(held, key=lambda r, s=side: abs(r.figures[s]))
            value = float(f"{abs(row.figures[side]):.6g}")
            limit = side if side in ("min", "max") else ""
            if _judge(sheet, lines, name, value, limit or None).verdict == "proven":
                out[name] = Figure(value, known.unit, limit, row.page, row.shown)
                break
    if "v_ref" in out:
        # A sheet for both the adjustable and the fixed part gives both, and
        # only one of them is this part's.
        out.pop("v_out", None)
    for name, base in _TOLERANCES.items():
        if base not in out:
            continue
        nominal = out[base].value
        spread = _widest(_rows_of(lines, base), nominal)
        if spread is not None:
            # Rounded up, so that it still covers both limits.
            percent = math.ceil(round(spread[0] * 100, 6)) / 100
            out[name] = Figure(percent, "%", "", spread[1].page, "")
    return out


def _sides(name: str, careful: _Careful) -> tuple[str, ...]:
    """The columns to take a figure from, the safest first."""
    if name == "t_j_max":  # Its row's minimum is how cold the part may be.
        return "max", "value"
    if careful == "high":
        return "max", "value", "typ"
    if careful == "exact":
        return "typ", "value"
    return ("min", "value", "max") if name in _RATINGS else ("min", "value", "typ")


def check_figures(
    sheet: Sheet,
    figures: Mapping[str, float],
    limits: Mapping[str, str],
    hints: Iterable[str] = (),
) -> dict[str, Proof]:
    """Look in a datasheet's tables for the figures a design gives a part.

    Args:
        sheet: The part's datasheet.
        figures: The figures by parameter name, in base units.
        limits: Those the design calls the datasheet's ``min`` or ``max``.
        hints: The part number and the footprint, which choose a column
            where a table has one for each part or package.

    Returns:
        What the datasheet says of each figure in `PROVABLE`. The others
        are not looked for, and are not in the answer.
    """
    lines = _lines_for(sheet, [hint for hint in hints if hint])
    out: dict[str, Proof] = {}
    for name, value in figures.items():
        if name in _TOLERANCES:
            base = _TOLERANCES[name]
            out[name] = _judge_tolerance(
                _rows_of(lines, base), figures.get(base), value
            )
        elif name in _FIGURES:
            out[name] = _judge(sheet, lines, name, value, limits.get(name))
    return out


def _rows_of(lines: Sequence[_Line], name: str) -> list[_Line]:
    known = _FIGURES[name]
    return [
        line
        for line in lines
        if line.unit == known.unit
        and known.called.search(line.name)
        and not known.never.search(line.name)
    ]


def _judge(
    sheet: Sheet, lines: Sequence[_Line], name: str, value: float, side: str | None
) -> Proof:
    known = _FIGURES[name]
    rows = _rows_of(lines, name)
    if name == "v_out":
        # A row with no typical figure is the range an adjustable part covers.
        rows = [row for row in rows if "typ" in row.figures]
    if name == "i_out_max":
        # What destroys a part is no figure to design to.
        rows = [row for row in rows if not row.absolute]
    if not any(not row.beside for row in rows):
        return Proof("unproven", "no row of its tables could be read as this figure")
    beside = [row for row in rows if row.beside]
    rows = [row for row in rows if not row.beside]
    sure = [row for row in rows if not row.unsure]
    held = [
        (row, column)
        for row in sure
        for column, figure in row.figures.items()
        if _same(figure, value)
    ]
    if not held and any(
        _same(f, value) for row in beside for f in row.figures.values()
    ):
        page = beside[0].page
        return Proof("unproven", f"it is one of several rows on p.{page}", page)
    if held and name == "f_sw" and any(_SET_BY_PART.search(r.shown) for r, _ in held):
        row = held[0][0]
        return Proof(
            "unproven",
            f"a resistor sets it, and this is for the one tested: {row.shown!r}",
            row.page,
        )
    if held:
        wanted = side if side in ("min", "max") else None
        allowed = {wanted, "value"} | ({"max"} if name in _RATINGS else set[str]())
        fit = [(r, c) for r, c in held if wanted is None or c in allowed]
        if not fit:
            row, column = held[0]
            long = {"min": "minimum", "typ": "typical figure", "max": "maximum"}
            return Proof(
                "wrong",
                f"this is the {long[column]}, not the {long[str(wanted)]}: "
                f"{row.shown!r}",
                row.page,
            )
        # A typical figure is wanted unless the design calls it a limit.
        fit.sort(key=lambda rc: rc[1] != "typ" if wanted is None else rc[1] != wanted)
        row, column = fit[0]
        others = {
            abs(r.figures[column])
            for r in (*sure, *beside)
            if column in r.figures and not _same(r.figures[column], value)
        }
        careful = known.careful != "exact" and all(
            abs(value) >= other if known.careful == "high" else abs(value) <= other
            for other in others
        )
        if others and not (careful and column != "typ"):
            return Proof(
                "unproven",
                f"it is one of several rows, whose conditions differ: {row.shown!r}",
                row.page,
            )
        limit = column if wanted is None and column in ("min", "max") else ""
        return Proof("proven", repr(row.shown), row.page, limit)
    if len(sure) < len(rows):
        row = next(r for r in rows if r.unsure)
        near = any(_same(f, value) for f in row.figures.values())
        return Proof(
            "unproven" if near or sure or name not in _FIXED else "wrong",
            row.unsure
            + (": give the full part number and the footprint" if near else ""),
            row.page,
        )
    row = sure[0]
    every = [abs(f) for r in sure for f in r.figures.values()]
    cautious = {
        "high": abs(value) > max(every),
        "low": abs(value) < min(every),
        "exact": False,
    }[known.careful]
    rival = any(_same(f, value) for r in sure for f in r.rivals)
    if rival and not cautious and known.careful != "exact":
        return Proof(
            "wrong", f"that is another package's or part's: {row.shown!r}", row.page
        )
    elsewhere = _printed(sheet, known.unit, value)
    if cautious or elsewhere is not None or name not in _FIXED:
        return Proof(
            "unproven",
            (
                "it is not the datasheet's figure, though more cautious"
                if cautious
                else f"it is printed on p.{elsewhere} but not in this figure's row"
                if elsewhere is not None
                else "it is not in the table, and depends on how the part is used"
            )
            + f": {row.shown!r}",
            row.page,
        )
    return Proof("wrong", f"the datasheet says {row.shown!r}", row.page)


def _judge_tolerance(
    rows: Sequence[_Line], nominal: float | None, value: float
) -> Proof:
    """Whether a stated tolerance covers the range the datasheet gives."""
    found = _widest(rows, nominal)
    if found is None:
        return Proof("unproven", "no row gives this figure's typical and its limits")
    widest, row = found
    if value >= widest - 0.011:
        return Proof("proven", f"covers {row.shown!r}", row.page)
    return Proof(
        "wrong", f"{row.shown!r} is {widest:.2f}% either way, not {value:g}%", row.page
    )


def _widest(rows: Sequence[_Line], nominal: float | None) -> tuple[float, _Line] | None:
    """How far a row's limits stand from its typical figure, in percent."""
    spans: list[tuple[float, _Line]] = []
    for row in rows:
        middle = row.figures.get("typ")
        ends = [row.figures[side] for side in ("min", "max") if side in row.figures]
        if row.unsure or not middle or not ends:
            continue
        if nominal is not None and not _same(middle, nominal):
            continue
        spans.append((max(abs(end - middle) / abs(middle) * 100 for end in ends), row))
    return max(spans, key=lambda s: s[0], default=None)


def _printed(sheet: Sheet, unit: str, value: float) -> int | None:
    """A page that prints this figure with its unit, or None."""
    for page, words in enumerate(sheet.pages, 1):
        for i, word in enumerate(words):
            text = word.text.translate(_DASHES).strip("(),;:")
            found = re.match(r"[+\-\u00b1]?\d+(?:\.\d+)?", text)
            if found is None:
                continue
            after = text[found.end() :].lstrip("-")
            if not after and i + 1 < len(words):
                after = words[i + 1].text
            read = read_unit(after)
            if (
                read is not None
                and read[0] == unit
                and _same(float(found[0].lstrip("+\u00b1")) * read[1], value)
            ):
                return page
    return None
