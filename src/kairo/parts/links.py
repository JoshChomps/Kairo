"""A part number read from a distributor's product page link.

A user who has a part open at a distributor can paste the page's link
instead of copying its number. Only the link's own path is read; the page
is never fetched. Each site puts the number in one place:

- Mouser: ``/ProductDetail/<maker>/<maker's number>`` or
  ``/ProductDetail/<Mouser's number>`` (such as ``595-TLV76733DRVR``).
- DigiKey: ``/<language>/products/detail/<maker>/<maker's number>/<id>``,
  or the older ``/product-detail/<language>/<maker>/<maker's number>/...``.
- LCSC and JLCPCB: the LCSC number, ``C`` and digits, at the path's end.

A link from any other site, or one whose path is not in these shapes, is
refused with what to give instead, never guessed at.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Literal

Kind = Literal["mpn", "mouser", "lcsc"]


class LinkError(ValueError):
    """A link that names no part Kairo can read."""


@dataclass(frozen=True, slots=True)
class LinkedPart:
    """The part a link names.

    Attributes:
        site: ``mouser``, ``digikey``, ``lcsc`` or ``jlcpcb``.
        number: The number the link holds.
        kind: ``mpn`` for the maker's number, ``mouser`` for Mouser's own,
            ``lcsc`` for an LCSC number written ``C25804``.
    """

    site: str
    number: str
    kind: Kind


def is_link(text: str) -> bool:
    """Whether a part given by a user is a web link rather than a number."""
    return bool(re.match(r"\s*(https?://|www\.)", text, re.IGNORECASE))


def read_link(text: str) -> LinkedPart:
    """The part a distributor's product link names.

    Args:
        text: The link as pasted.

    Returns:
        The site, the number and which sort of number it is.

    Raises:
        LinkError: If the site is not one Kairo reads, or the path is not
            a product page's.
    """
    link = text.strip()
    if not re.match(r"https?://", link, re.IGNORECASE):
        link = f"https://{link}"
    parts = urllib.parse.urlsplit(link)
    host = (parts.hostname or "").lower()
    path = [urllib.parse.unquote(p) for p in parts.path.split("/") if p]
    lowered = [p.lower() for p in path]
    if _site(host, "mouser"):
        if "productdetail" in lowered:
            after = path[lowered.index("productdetail") + 1 :]
            if len(after) >= 2:
                return LinkedPart("mouser", after[1], "mpn")
            if len(after) == 1:
                return LinkedPart("mouser", after[0], "mouser")
        raise LinkError(_not_a_product("Mouser", "/ProductDetail/"))
    if _site(host, "digikey"):
        for at, word in enumerate(lowered):
            # products/detail/<maker>/<number>, or the older
            # product-detail/<language>/<maker>/<number>; a category page
            # (products/filter/...) has neither.
            product = word == "products" and lowered[at + 1 : at + 2] == ["detail"]
            if product or word == "product-detail":
                after = path[at + 2 :]
                if len(after) >= 2:
                    return LinkedPart("digikey", after[1], "mpn")
        raise LinkError(_not_a_product("DigiKey", "/products/detail/"))
    for site in ("lcsc", "jlcpcb"):
        if _site(host, site):
            query = urllib.parse.parse_qs(parts.query)
            places = [*reversed(path), *(v for vs in query.values() for v in vs)]
            for place in places:
                found = re.search(
                    r"(?:^|[_/\-])(C\d{2,})(?:\.html)?$", place, re.IGNORECASE
                )
                if found:
                    return LinkedPart(site, found.group(1).upper(), "lcsc")
            raise LinkError(
                f"the {site.upper()} link holds no LCSC number (C and digits); "
                "give the part number instead"
            )
    raise LinkError(
        f"{host or 'that link'} is not a site Kairo reads part numbers from "
        "(Mouser, DigiKey, LCSC, JLCPCB); give the part number instead"
    )


def _site(host: str, name: str) -> bool:
    """Whether a host is the named site, in any country (``www.mouser.ca``).

    The site's name must be followed only by a country or ``com`` ending
    (``.com``, ``.de``, ``.co.uk``, ``.com.au``), so a look-alike such as
    ``mouser.com.example.net`` is not read as Mouser.
    """
    ending = r"(com|[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})"
    return re.search(rf"(^|\.){name}\.{ending}$", host) is not None


def _not_a_product(site: str, shape: str) -> str:
    return (
        f"the {site} link is not a product page (its path has no {shape}); "
        "open the part's own page and copy that link, or give the part number"
    )
