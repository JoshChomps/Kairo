"""Which library symbols are plain parts whose behaviour their value gives.

A resistor, capacitor, inductor or diode is recognised by its symbol or explicit
metadata, never by its reference letter: a part called C5 can be anything.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: Symbols simulated as an ideal resistor, capacitor or inductor.
PASSIVES: dict[str, tuple[str, str]] = {
    **dict.fromkeys(
        ("Device:R", "Device:R_Small", "Device:R_US", "Device:R_Small_US"),
        ("R", "ohm"),
    ),
    **dict.fromkeys(
        (
            "Device:C",
            "Device:C_Small",
            "Device:C_Polarized",
            "Device:C_Polarized_Small",
            "Device:C_Polarized_US",
        ),
        ("C", "F"),
    ),
    **dict.fromkeys(("Device:L", "Device:L_Small"), ("L", "H")),
}
#: Symbols simulated as a fixed forward drop when the design states one.
DIODES = frozenset(
    {
        "Device:LED",
        "Device:LED_Small",
        "Device:D",
        "Device:D_Small",
        "Device:D_Schottky",
        "Device:D_Schottky_Small",
    }
)
#: Libraries whose symbols are places to connect, with nothing inside.
TERMINAL_LIBRARIES = frozenset({"Connector", "Connector_Generic", "TestPoint"})
#: Libraries holding ESD and surge-protection parts.
PROTECTION_LIBRARIES = frozenset({"Power_Protection"})
#: Exact KiCad TVS symbols.
PROTECTION_SYMBOLS = frozenset({"Device:D_TVS", "Device:D_TVS_Dual_AAC"})

_PASSIVE_UNITS: dict[str, str] = {"R": "ohm", "C": "F", "L": "H"}
_TOKEN_SPLIT = re.compile(r"[^A-Z0-9]+")
_R_TOKENS = frozenset({"R", "RES", "RESISTOR"})
_C_TOKENS = frozenset({"C", "CAP", "CAPACITOR", "CP"})
_L_TOKENS = frozenset({"L", "IND", "INDUCTOR"})
_LED_TOKENS = frozenset({"LED"})
_DIODE_EXACT_TOKENS = frozenset({"D", "DIODE", "SCHOTTKY", "ZENER", "TVS"})
#: Package size codes a project's passive symbol may carry (``R0603``,
#: ``C_0805``). Only these: ``L7805`` is a regulator, not an inductor.
_PASSIVE_SIZES = frozenset(
    {"0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512"}
)
_PROTECTION_PREFIXES = (
    "PESD",
    "ESD",
    "TVS",
    "USBLC",
    "SMBJ",
    "SMAJ",
    "SMCJ",
    "PRTR",
    "TPD",
    "TCLAMP",
)
_PROTECTION_TOKENS = frozenset({"TVS", "ESD", "PESD"})
#: Name starts of a project's connector symbols. ``USB_`` with its mark,
#: since ``USB2514`` is a hub chip and ``USBLC6`` an ESD array.
_TERMINAL_PREFIXES = (
    "JST_",
    "MOLEX_",
    "CONN_",
    "USB_",
    "PINHEADER",
    "PINSOCKET",
    "HEADER",
    "JACK_",
    "BARREL",
    "TESTPOINT",
    "SCREW_TERMINAL",
    "XT30",
    "XT60",
    "RJ45",
    "DB9",
    "DE9",
    "MICROFIT",
    "MINIFIT",
)
#: Words of a connector symbol's name wherever they come
#: (``BBAI64_P8_Header``, ``Board_Socket``).
_TERMINAL_TOKENS = frozenset(
    {"HEADER", "CONN", "CONNECTOR", "SOCKET", "RECEPTACLE", "TERMINAL"}
)
#: Name starts of connectors that take wiring off the board; a connector
#: must first be one (`is_terminal`).
_EXTERNAL_CONNECTOR_PREFIXES = (
    "JST_",
    "MOLEX_",
    "RJ45",
    "DB9",
    "DE9",
    "BARREL",
    "XT30",
    "XT60",
    "JACK_",
    "MICROFIT",
    "MINIFIT",
    "SCREW_TERMINAL",
)


def _symbol_parts(lib_id: str) -> tuple[str, str, str]:
    lib, _, name = lib_id.partition(":")
    return lib, name, name.upper()


def _explicit_kind(params: Mapping[str, object] | None) -> str:
    if not params:
        return ""
    raw = params.get("kind")
    return str(raw).strip().upper() if isinstance(raw, str) else ""


def passive_kind(
    lib_id: str, params: Mapping[str, object] | None = None
) -> tuple[str, str] | None:
    """Return ``(kind, unit)`` if ``lib_id`` or metadata names a plain R, C or L.

    Args:
        lib_id: KiCad symbol identifier ``Library:Symbol``.
        params: Optional component parameter mapping (checking ``kind``).

    Returns:
        ``("R", "ohm")``, ``("C", "F")``, ``("L", "H")``, or ``None``.
    """
    direct = PASSIVES.get(lib_id)
    if direct is not None:
        return direct
    explicit = _explicit_kind(params)
    if explicit in _PASSIVE_UNITS:
        return (explicit, _PASSIVE_UNITS[explicit])
    if explicit:
        return None
    _, _, upper = _symbol_parts(lib_id)
    if not upper:
        return None
    # Match exact or delimited symbol names like R, R_0603, C_100n_0402, L_0805.
    # Single-letter tokens exclude multi-letter words such as CAN, CLK, CS, CTRL.
    tokens = [tok for tok in _TOKEN_SPLIT.split(upper) if tok]
    if not tokens:
        return None
    head = tokens[0]
    if head in _R_TOKENS or _sized(head, "R"):
        return ("R", "ohm")
    if head in _C_TOKENS or _sized(head, "C"):
        return ("C", "F")
    if head in _L_TOKENS or _sized(head, "L"):
        return ("L", "H")
    return None


def _sized(token: str, letter: str) -> bool:
    """Whether a name word is a kind letter and a package size: ``R0603``."""
    return token[:1] == letter and token[1:] in _PASSIVE_SIZES


def is_led(lib_id: str, params: Mapping[str, object] | None = None) -> bool:
    """Return True when the symbol or metadata explicitly identifies an LED."""
    explicit = _explicit_kind(params)
    if explicit == "LED":
        return True
    if explicit:
        return False
    if lib_id in ("Device:LED", "Device:LED_Small"):
        return True
    _, _, upper = _symbol_parts(lib_id)
    tokens = [tok for tok in _TOKEN_SPLIT.split(upper) if tok]
    return bool(_LED_TOKENS & set(tokens))


def is_diode(lib_id: str, params: Mapping[str, object] | None = None) -> bool:
    """Return True when symbol or metadata identifies a diode, LED, or TVS."""
    if lib_id in DIODES:
        return True
    explicit = _explicit_kind(params)
    if explicit in ("D", "DIODE", "LED", "ZENER", "TVS", "SCHOTTKY"):
        return True
    if explicit:
        return False
    if is_led(lib_id, params):
        return True
    _, _, upper = _symbol_parts(lib_id)
    # The first word only: ``FLIPFLOP_D`` names a flip-flop's data input.
    tokens = [tok for tok in _TOKEN_SPLIT.split(upper) if tok]
    return bool(tokens) and tokens[0] in _DIODE_EXACT_TOKENS


def is_protection(lib_id: str, params: Mapping[str, object] | None = None) -> bool:
    """Return True for TVS/ESD protection devices by library, symbol, or metadata."""
    lib, _, upper = _symbol_parts(lib_id)
    if lib in PROTECTION_LIBRARIES or lib_id in PROTECTION_SYMBOLS:
        return True
    if params is not None:
        explicit = _explicit_kind(params)
        if explicit in ("TVS", "ESD"):
            return True
        if params.get("v_clamp") is not None or params.get("v_rwm") is not None:
            return True
        if explicit:
            return False
    if upper.startswith(_PROTECTION_PREFIXES) or upper.startswith("D_TVS"):
        return True
    tokens = [tok for tok in _TOKEN_SPLIT.split(upper) if tok]
    return bool(_PROTECTION_TOKENS & set(tokens))


def is_testpoint(lib_id: str, params: Mapping[str, object] | None = None) -> bool:
    """Return True for probe test-point symbols."""
    lib, _, upper = _symbol_parts(lib_id)
    explicit = _explicit_kind(params)
    if explicit == "TESTPOINT":
        return True
    if explicit:
        return False
    return lib == "TestPoint" or upper.startswith("TESTPOINT")


def is_terminal(lib_id: str, params: Mapping[str, object] | None = None) -> bool:
    """Return True for connectors and test points with no internal active silicon."""
    lib, _, upper = _symbol_parts(lib_id)
    if lib in TERMINAL_LIBRARIES or is_testpoint(lib_id, params):
        return True
    explicit = _explicit_kind(params)
    if explicit in ("CONNECTOR", "EXTERNAL_CONNECTOR", "TESTPOINT"):
        return True
    if explicit:
        return False
    tokens = {tok for tok in _TOKEN_SPLIT.split(upper) if tok}
    return upper.startswith(_TERMINAL_PREFIXES) or bool(_TERMINAL_TOKENS & tokens)


def is_external_connector(
    lib_id: str, params: Mapping[str, object] | None = None
) -> bool:
    """Return True for field/harness connectors exposed outside the board enclosure.

    Excludes test points, generic pin headers/jumpers, and USB connectors (which
    carry their own dedicated bus rules).
    """
    if is_testpoint(lib_id, params):
        return False
    explicit = _explicit_kind(params)
    if explicit == "EXTERNAL_CONNECTOR":
        return True
    if explicit:
        return False
    _, _, upper = _symbol_parts(lib_id)
    if not is_terminal(lib_id, params) or "USB" in upper:
        return False
    return upper.startswith(_EXTERNAL_CONNECTOR_PREFIXES)
