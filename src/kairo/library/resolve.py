"""Turn ``REF.PIN`` in a design into real pins of a library symbol.

A pin name a model wrote is checked against the installed library before
anything is written, so an invented pin is an error naming the symbol's
real pins, never a wrong connection.

Resolution order:

1. the exact pin name;
2. the same name in another letter case, then the pin's alternate names;
3. an alias the project's owner approved (for example ``VIN`` for ``VI``);
4. the name in plain form: KiCad's overbar markup ``~{...}`` dropped, and
   a name such as ``~{RESET}/PB5`` read as each of the names between its
   slashes, in any letter case;
5. the pin number, only for a pin whose name says nothing the number
   does not: no name (a resistor's pins, a gate's unnamed input), a
   number, or the number in a generic form such as a connector's
   ``Pin_1``.

A pin with a function name must be called by it. A number for one is
refused with the name it is, since the number may come from another
package's pinout or from habit: in a model run of 2026-11-08 an LED
written as ``D1.1`` on its anode net would have been drawn backwards,
KiCad's LED being pin 1 the cathode. The design's report says which
pin a plain name or a generic number was read as (`read_as`). A name
that fits more than one pin is an error unless the design writes
``NAME*`` to mean all of them.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from kairo.library.reader import Pin, Symbol


class PinError(ValueError):
    """A pin name in a design does not resolve.

    Attributes:
        code: ``E_PIN_UNKNOWN`` or ``E_PIN_AMBIGUOUS``.
        ref: The part's reference.
        pin: The pin name as the design wrote it.
        pins: The symbol's real pins, as ``name (number)``.
    """

    def __init__(
        self, code: str, ref: str, pin: str, message: str, pins: list[str]
    ) -> None:
        """Record what failed.

        Args:
            code: The error code.
            ref: The part's reference.
            pin: The pin name as written.
            message: What went wrong.
            pins: The symbol's real pins.
        """
        super().__init__(f"{code}: {message}")
        self.code = code
        self.ref = ref
        self.pin = pin
        self.pins = pins


def resolve_pin(
    symbol: Symbol,
    ref: str,
    name: str,
    *,
    unit: int = 1,
    aliases: Mapping[str, str] | None = None,
) -> list[Pin]:
    """Find the pin or pins a design means.

    Args:
        symbol: The part's symbol from the library index.
        ref: The part's reference, for error messages.
        name: The pin name the design wrote. A trailing ``*`` means every
            pin of that name.
        unit: The unit of the symbol the part is.
        aliases: Approved other names for pins, mapping alias to real name.

    Returns:
        One pin, or every pin of the name when the design wrote ``NAME*``.

    Raises:
        PinError: With ``E_PIN_UNKNOWN`` if nothing fits, or
            ``E_PIN_AMBIGUOUS`` if more than one pin fits and the design
            did not write ``NAME*``.
    """
    every = name.endswith("*") and len(name) > 1
    wanted = name[:-1] if every else name
    # Body style 2 is the alternate (De Morgan) drawing of the same pins.
    pins = [
        pin for pin in symbol.pins if pin.unit in (0, unit) and pin.body_style in (0, 1)
    ]
    real = [f"{pin.name or '(no name)'} ({pin.number})" for pin in pins]

    found = [pin for pin in pins if pin.name == wanted]
    if not found:
        found = [pin for pin in pins if pin.name.lower() == wanted.lower()]
    if not found:
        found = [
            pin
            for pin in pins
            if any(alt.name.lower() == wanted.lower() for alt in pin.alternates)
        ]
    if not found and aliases and wanted in aliases:
        found = [pin for pin in pins if pin.name == aliases[wanted]]
    if not found:
        plain = _plain(wanted)
        found = [
            pin
            for pin in pins
            if plain and (plain == _plain(pin.name) or plain in _parts(pin.name))
        ]
    if not found:
        found = [pin for pin in pins if pin.number == wanted and _generic(pin)]

    if not found:
        # A number of a named pin is refused (above), but saying which name
        # it is saves the model a guess.
        numbered = [pin for pin in pins if pin.number == wanted]
        hint = (
            f" Pins with a function are written by name: pin {wanted} is "
            f"{numbered[0].name}, so write {ref}.{numbered[0].name}"
            + ("*" if sum(p.name == numbered[0].name for p in pins) > 1 else "")
            + "."
            if numbered
            else ""
        )
        raise PinError(
            "E_PIN_UNKNOWN",
            ref,
            name,
            f"{ref} ({symbol.name}) has no pin {wanted!r}.{hint} Its pins: "
            f"{', '.join(real) or 'none'}.",
            real,
        )
    if len(found) > 1 and not every:
        numbers = ", ".join(pin.number for pin in found)
        raise PinError(
            "E_PIN_AMBIGUOUS",
            ref,
            name,
            f"{ref} ({symbol.name}) has {len(found)} pins called {wanted!r} "
            f"(numbers {numbers}). Write {ref}.{wanted}* to mean all of them.",
            real,
        )
    return found


def pin_label(pin: Pin) -> str:
    """What to call a pin in a message: its name, or its number if it has none.

    Args:
        pin: The pin.

    Returns:
        The name, or the number for a pin whose name is empty or ``~``,
        which is how KiCad writes "no name".
    """
    return pin.number if pin.name in ("", "~") else pin.name


def pin_form(symbol: Symbol, unit: int = 1) -> dict[str, str]:
    """A symbol's pins as a form to fill in: each pin's name, and no net.

    The keys are what `resolve_pin` takes: a pin's name, its number where
    it has no name, and ``NAME*`` once for a name several pins share. A
    pin the library marks ``no_connect`` comes filled in as open; every
    other value is empty, for the net.

    Args:
        symbol: The part's symbol.
        unit: The unit the part is.

    Returns:
        The form, in the library's pin order.
    """
    pins = [
        pin for pin in symbol.pins if pin.unit in (0, unit) and pin.body_style in (0, 1)
    ]
    form: dict[str, str] = {}
    for pin in pins:
        label = pin_label(pin)
        if sum(pin_label(other) == label for other in pins) > 1:
            label += "*"
        if label not in form:
            form[label] = "no_connect" if pin.electrical_type == "no_connect" else ""
    return form


def read_as(pin: Pin, written: str) -> str | None:
    """Say which pin a design's pin was read as, when it did not name it.

    Args:
        pin: The pin it resolved to.
        written: The pin as the design wrote it, ``NAME*`` included.

    Returns:
        None when the design gave the pin's own name in any letter case, one
        of its alternate names, or the number of a pin with no name;
        otherwise the pin's name and number, for the design's report.
    """
    wanted = written[:-1] if written.endswith("*") and len(written) > 1 else written
    own = [pin.name, *(alt.name for alt in pin.alternates)]
    if any(wanted.lower() == name.lower() for name in own):
        return None
    if _generic(pin) and wanted == pin.number:
        return None
    return f"{pin.name or 'no name'} (pin {pin.number})"


def _generic(pin: Pin) -> bool:
    """Whether a pin's name says nothing its number does not.

    No name, a number, or the number after ``Pin``, ``P`` or ``Pad`` with an
    optional ``_``, ``-`` or space, in any letter case and with leading
    zeros (``Pin_1``, ``P01``).
    """
    if pin.name in ("", "~") or pin.name.isdigit():
        return True
    found = _GENERIC.fullmatch(pin.name)
    return bool(found) and found.group(1).lstrip("0") == pin.number.lstrip("0")


_GENERIC = re.compile(r"(?:pin|pad|p)[_\- ]?(\d+)", re.IGNORECASE)


_MARKUP = re.compile(r"[~{}]")


def _plain(name: str) -> str:
    """A pin name without KiCad's overbar markup, in lower case."""
    return _MARKUP.sub("", name).lower()


def _parts(name: str) -> list[str]:
    """The names a pin name such as ``~{RESET}/PB5`` gives between slashes."""
    return [part for part in _plain(name).split("/") if part] if "/" in name else []
