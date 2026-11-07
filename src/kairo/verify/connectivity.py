"""Whether every pin is wired: the first thing a plan reports.

A model that joins two pins with no net between them, or leaves a pin
off, gets a dozen findings about what follows from it. This puts the
wiring alone in one short block, so the cause is read first: every pin of
a placed part that is on no net, and every net with only one pin. A pin
the design lists under ``no_connect``, or the library types as a
no-connect pin, is left open on purpose and is not listed.
"""

from __future__ import annotations

from typing import Any

from kairo.ir import split_pin
from kairo.library.grounding import Grounded
from kairo.library.resolve import PinError, pin_label, resolve_pin


def connectivity(grounded: Grounded) -> dict[str, Any]:
    """Every pin on no net and every net of one pin, in one block.

    Args:
        grounded: The design with its pins resolved.

    Returns:
        ``settled`` true when every pin is on a net of two or more pins;
        otherwise ``on_no_net`` (``REF.PIN`` in the design's part order),
        ``one_pin_nets`` (each net with its one pin) and a one-line
        ``summary`` of both.
    """
    design = grounded.design
    wired = {(pin.ref, pin.pin.number) for pin in grounded.pins}
    open_by_design: set[tuple[str, str]] = set()
    for written in design.no_connect:
        ref, name = split_pin(written, design.components)
        try:
            pins = resolve_pin(
                grounded.symbols[ref], ref, name, unit=design.components[ref].unit
            )
        except PinError:
            # A wrong name is the structure check's to report.
            continue
        open_by_design |= {(ref, pin.number) for pin in pins}
    on_no_net: list[str] = []
    for ref, part in design.components.items():
        seen: set[str] = set()
        for pin in grounded.symbols[ref].pins:
            if pin.unit not in (0, part.unit) or pin.body_style not in (0, 1):
                continue
            key = (ref, pin.number)
            if key in wired or key in open_by_design:
                continue
            if pin.electrical_type == "no_connect" or pin.number in seen:
                continue
            seen.add(pin.number)
            on_no_net.append(f"{ref}.{pin_label(pin)}")
    one_pin: dict[str, str] = {}
    for net in design.nets:
        pins = grounded.net_pins(net)
        if len(pins) == 1:
            one_pin[net] = f"{pins[0].ref}.{pin_label(pins[0].pin)}"
    if not on_no_net and not one_pin:
        return {"settled": True}
    rails = {n: p for n, p in one_pin.items() if design.nets[n].role in RAILS}
    said: list[str] = []
    if on_no_net:
        verb = "is" if len(on_no_net) == 1 else "are"
        said.append(f"{_and(on_no_net)} {verb} on no net")
    said += [
        f"net {net} has only {pin}" for net, pin in one_pin.items() if net not in rails
    ]
    summary = "; ".join(said)
    if said:
        summary += (
            ". Join each to the net it belongs on (a net joins two or more "
            "pins), or list it under no_connect if it is left open on purpose."
        )
    if rails:
        summary = (summary + " " if summary else "") + " ".join(
            rail_alone(net, pin) for net, pin in rails.items()
        )
    return {
        "settled": False,
        "summary": summary,
        "on_no_net": on_no_net,
        "one_pin_nets": one_pin,
    }


#: Net roles whose nets carry a supply, so one pin alone means its source
#: is missing rather than a pin to leave open.
RAILS = ("power", "ground")


def rail_alone(net: str, pin: str) -> str:
    """What a supply or ground net with one pin is missing, and how to mend it.

    A model told it could list such a pin under ``no_connect`` deleted
    both rails of an indicator and left its parts open: a rail with one
    pin lacks what supplies it, not a reason to disconnect the part.
    """
    return (
        f"{net} is a rail with only {pin}: it lacks what supplies it, such as "
        "the connector or regulator the request names. Add that part and join "
        f"its pin to {net}; do not remove {net} or leave {pin} open."
    )


def _and(items: list[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"
