"""The KiCad symbol and footprint for a real part.

A plain part (a resistor, a capacitor, an LED) takes KiCad's generic
symbol and the footprint for its listed package, from Kairo's kinds
dictionary. Any other part is looked for by its part number in the
installed libraries, and its footprint by its listed package.

A match is a candidate, never a verified pinout: a library symbol with the
part's name can be drawn for another package or another maker's part of
the same name. The answer says so, and says how to check it.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Collection
from typing import Any

from kairo.ir.kinds import kinds
from kairo.library import LibraryIndex

#: The catalogue's kinds that have one generic symbol, by Kairo's kind name.
GENERIC = {
    "resistor": "resistor",
    "capacitor": "capacitor",
    "inductor": "inductor",
    "led": "led",
}
#: The shortest part-number stem searched for, so a stem never matches
#: every part of a family (``LM`` would).
SHORTEST_STEM = 4
#: A 74-series logic part with its maker's prefix: TI's ``SN74LVC1G11DBVR``,
#: onsemi's ``MC74HC595``. KiCad names these by the logic function alone
#: (``74xGxx:74LVC1G11``), so the prefix is left off to find them.
_LOGIC = re.compile(r"[A-Z]{1,4}(74[A-Z]{1,6}\d.*)")
#: The most footprints offered from one symbol's footprint filters.
PER_FILTER = 1


def generic(kind: str, package: str) -> dict[str, Any] | None:
    """The generic symbol and footprint for a plain part, from the dictionary.

    Needs no library index, so a catalogue search can give it for every
    part it lists.

    Args:
        kind: The catalogue's kind, such as ``resistor``.
        package: The listed package, such as ``0603``.

    Returns:
        ``symbol`` and ``footprint`` (``None`` where the package has no
        entry), or ``None`` for a kind with no generic symbol.
    """
    name = GENERIC.get(kind)
    if name is None:
        return None
    entry = kinds()[name]
    return {
        "symbol": entry.symbol,
        "footprint": entry.footprints.get(_size(package)),
    }


def _size(package: str) -> str:
    """A listed package as the dictionary keys it: ``0603`` from ``0603(1608)``."""
    found = re.match(r"\s*(\d{4})\b", package)
    return found.group(1) if found else package.strip()


def match(
    index: LibraryIndex, mpn: str, package: str = "", kind: str = "", limit: int = 3
) -> dict[str, Any]:
    """The installed symbols and footprints that fit one part.

    Args:
        index: The library index.
        mpn: The maker's part number.
        package: The listed package, such as ``SOT-23-5``; empty if unknown.
        kind: The catalogue's kind, if known.
        limit: The most candidates of each sort.

    Returns:
        ``symbols`` and ``footprints``, each a list of candidates with
        ``lib_id``, ``installed`` and ``how`` it was matched, best first,
        and ``notes``.
    """
    symbols: list[dict[str, Any]] = []
    footprints: list[dict[str, Any]] = []
    notes: list[str] = []
    plain = generic(kind, package)
    if plain is not None:
        symbols.append(
            {
                "lib_id": plain["symbol"],
                "installed": index.symbol(plain["symbol"]) is not None,
                "how": f"KiCad's generic {kind} symbol",
            }
        )
        if plain["footprint"]:
            footprints.append(
                {
                    "lib_id": plain["footprint"],
                    "installed": index.footprint(plain["footprint"]) is not None,
                    "how": f"the {_size(package)} package",
                }
            )
    else:
        symbols = _by_number(index, mpn, limit)
        if symbols:
            notes.append(
                "A symbol named like the part is a candidate, not a checked "
                "pinout: compare its pins (library symbol_pins) with the "
                "datasheet's pin table for this exact package before using it."
            )
        else:
            notes.append(
                f"No installed symbol is named like {mpn}. Another part's symbol "
                "is not to be drawn in its place: its pins may differ. If the user "
                "named this part, tell them; they can add the maker's symbol in "
                "KiCad, or choose a part that has one."
            )
        for found in symbols:
            default = index.symbol(found["lib_id"])
            # Symbols of one family often share a footprint; list it once,
            # under the best match.
            if (
                default is not None
                and default.footprint
                and all(f["lib_id"] != default.footprint for f in footprints)
            ):
                footprints.append(
                    {
                        "lib_id": default.footprint,
                        "installed": index.footprint(default.footprint) is not None,
                        "how": f"the default footprint of {found['lib_id']}",
                    }
                )
    if symbols and not footprints:
        footprints = _allowed(index, symbols[0]["lib_id"], limit)
        if len(footprints) > 1:
            notes.append(
                f"{symbols[0]['lib_id']} names no footprint; these are the "
                "packages its footprint filters allow. Choose the one the "
                "part number's package code names."
            )
    if package and not any(f["installed"] for f in footprints):
        seen = {f["lib_id"] for f in footprints}
        for found in index.find_footprints(package, limit=limit):
            if found.lib_id not in seen:
                footprints.append(
                    {
                        "lib_id": found.lib_id,
                        "installed": True,
                        "how": f"named for the listed package {package}",
                    }
                )
    if package and not footprints:
        notes.append(
            f"No installed footprint is named for the package {package!r}: "
            "search by its body size and pitch (library find_footprint)."
        )
    if footprints:
        notes.append(
            "Check the footprint's land pattern against the datasheet's "
            "recommended layout and the part's package drawing."
        )
    return {
        "symbols": symbols[:limit],
        "footprints": footprints[:limit],
        "notes": notes,
    }


def _by_number(index: LibraryIndex, mpn: str, limit: int) -> list[dict[str, Any]]:
    """Symbols named as the part number, or as its stem.

    KiCad names many symbols by a family stem (``TLV767xx``) or drops the
    package and reel suffix, so the number is shortened one character at a
    time until a symbol name matches; only names that agree with the part
    number as far as both go are kept. A 74-series logic part found by
    none is tried again without its maker's prefix (``SN``, ``MC``).
    """
    wanted = _plain(mpn)
    found = _named(index, wanted, limit, "")
    logic = _LOGIC.fullmatch(wanted)
    if not found and logic is not None:
        prefix = wanted[: logic.start(1)]
        found = _named(
            index, logic.group(1), limit, f" (the maker's prefix {prefix} left off)"
        )
    return found


def _named(
    index: LibraryIndex, wanted: str, limit: int, aside: str
) -> list[dict[str, Any]]:
    """Symbols whose names agree with a plain part number, longest stem first."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for stem_length in range(len(wanted), SHORTEST_STEM - 1, -1):
        stem = wanted[:stem_length]
        for found in index.find_symbols(stem, limit=10):
            name = _plain(found.lib_id.partition(":")[2])
            if found.lib_id in seen or not _agrees(name, wanted):
                continue
            seen.add(found.lib_id)
            how = (
                "named exactly as the part"
                if name == wanted
                else (f"named for the family {found.lib_id.partition(':')[2]}")
            ) + aside
            out.append({"lib_id": found.lib_id, "installed": True, "how": how})
        if out:
            break
    out.sort(key=lambda s: not s["how"].startswith("named exactly as the part"))
    return out[:limit]


def _allowed(index: LibraryIndex, lib_id: str, limit: int) -> list[dict[str, Any]]:
    """Installed footprints a symbol's footprint filters allow, one per filter.

    A KiCad symbol lists the footprints it fits as name patterns
    (``TSSOP*4.4x7.8mm*``), in the order its library gives them; KiCad's
    footprint chooser applies the same patterns.
    """
    symbol = index.symbol(lib_id)
    if symbol is None or not symbol.footprint_filters:
        return []
    out: list[dict[str, Any]] = []
    for pattern in symbol.footprint_filters.split():
        words = " ".join(w for w in re.split(r"[*?]+", pattern) if len(w) > 1)
        if not words:
            continue
        kept = 0
        for found in index.find_footprints(words, limit=50):
            name = found.lib_id.partition(":")[2]
            if not fnmatch.fnmatchcase(name.lower(), pattern.lower()):
                continue
            if any(f["lib_id"] == found.lib_id for f in out):
                continue
            out.append(
                {
                    "lib_id": found.lib_id,
                    "installed": True,
                    "how": f"allowed by {lib_id}'s footprint filter {pattern}",
                }
            )
            kept += 1
            if kept >= PER_FILTER:
                break
        if len(out) >= limit:
            break
    return out


def _plain(text: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", text.upper())


def without_symbol(index: LibraryIndex, numbers: Collection[str]) -> list[str]:
    """The part numbers no installed symbol is named like.

    The rule is `match`'s, over every symbol name at once: a list of a few
    hundred chips searched one by one takes the better part of a minute.

    Args:
        index: The library index.
        numbers: The makers' part numbers.

    Returns:
        Those with no symbol, in the order given.
    """
    # Names that agree share their first characters, by `_agrees`.
    names: dict[str, set[str]] = {}
    for library in index.symbol_libraries():
        for raw in index.symbol_names(library):
            name = _plain(raw)
            names.setdefault(name[:SHORTEST_STEM], set()).add(name)

    def drawn(wanted: str) -> bool:
        near = names.get(wanted[:SHORTEST_STEM], ())
        return len(wanted) >= SHORTEST_STEM and any(_agrees(n, wanted) for n in near)

    out: list[str] = []
    for number in numbers:
        wanted = _plain(number)
        logic = _LOGIC.fullmatch(wanted)
        if not drawn(wanted) and not (logic and drawn(logic.group(1))):
            out.append(number)
    return out


def _agrees(name: str, number: str) -> bool:
    """Whether a symbol name fits a part number.

    It fits when one starts with the other, or when the name ends in
    ``X`` placeholders (``TLV767XX``) and the rest agrees.
    """
    if not name or len(name) < SHORTEST_STEM:
        return False
    if number.startswith(name) or name.startswith(number):
        return True
    fixed = name.rstrip("X")
    return len(fixed) >= SHORTEST_STEM and fixed != name and number.startswith(fixed)
