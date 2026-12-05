"""Live stock, price and lifecycle of a part, from distributors.

Kairo asks the distributors itself, with the user's own keys, so nothing
else has to be installed or run. A source with no key is reported as not
set up, never as a part out of stock. What comes back is a distributor's
listing: it says whether a part can be bought, at what price and whether
its maker still makes it, never what the part does. A figure for a design
comes from the datasheet.

Sources:

- Mouser Search API v2, search by part number
  (https://api.mouser.com/api/docs/ui/index): ``POST
  /api/v2/search/partnumber`` with the key as the ``apiKey`` query value.
- DigiKey Product Information API v4, keyword search
  (https://developer.digikey.com/products/product-information-v4), with an
  OAuth 2.0 client-credentials token
  (https://developer.digikey.com/documentation/oauth).

The request shapes and the reply's field names were checked against
pcbparts-mcp (MIT, https://github.com/Averyy/pcbparts-mcp), which calls
both services; the code here is Kairo's own.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, cast

#: Where the answers are kept, under Kairo's cache folder.
FOLDER = "distributors"
#: How long a kept answer is used before it is asked for again, in seconds.
#: Stock moves daily; both services count every call against a daily limit.
KEEP_FOR = 24 * 3600
#: How long to wait for a reply, in seconds.
TIMEOUT = 15.0
#: The most bytes read from one reply.
MOST_BYTES = 4_000_000
#: The least time between two requests to Mouser, in seconds: 24 a minute,
#: under the Search API's 30 calls a minute (Mouser API hub,
#: https://www.mouser.com/api-search/).
MOUSER_GAP = 2.5
#: The least time between two requests to DigiKey, in seconds: 100 a
#: minute, under the 120 a minute above which DigiKey answers 429
#: (https://developer.digikey.com/faq).
DIGIKEY_GAP = 0.6

MOUSER_URL = "https://api.mouser.com/api/v2/search/partnumber"
DIGIKEY_TOKEN_URL = "https://api.digikey.com/v1/oauth2/token"
DIGIKEY_SEARCH_URL = "https://api.digikey.com/products/v4/search/keyword"

Lifecycle = Literal["active", "nrnd", "last_time_buy", "obsolete", "unknown"]
Status = Literal["found", "not_found", "unavailable", "not_set_up"]

#: Sends a request and gives back the reply's body. Raises
#: `urllib.error.HTTPError` for an error status and `OSError` when the
#: service cannot be reached.
Opener = Callable[[urllib.request.Request, float], bytes]


def _http(request: urllib.request.Request, timeout: float) -> bytes:
    """Send a request over the network and read the reply."""
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return cast("bytes", reply.read(MOST_BYTES))


@dataclass(frozen=True, slots=True)
class Price:
    """One price break.

    Attributes:
        quantity: The least quantity this price is for.
        price: The price of one part at that quantity.
        currency: The currency, such as ``USD``.
    """

    quantity: int
    price: float
    currency: str


@dataclass(frozen=True, slots=True)
class Offer:
    """One distributor's listing of one part.

    Attributes:
        source: ``mouser`` or ``digikey``.
        mpn: The maker's part number as listed.
        manufacturer: The maker as listed.
        number: The distributor's own number for it.
        stock: How many it holds, or ``None`` if the listing does not say.
        prices: Its price breaks, least quantity first.
        lifecycle: The maker's status in one of five words.
        lifecycle_listed: The status in the distributor's own words.
        datasheet: A link to the datasheet, if listed.
        url: The listing's page.
        last_buy: The last day to order, ``YYYY-MM-DD``, where listed.
    """

    source: str
    mpn: str
    manufacturer: str
    number: str
    stock: int | None
    prices: tuple[Price, ...]
    lifecycle: Lifecycle
    lifecycle_listed: str
    datasheet: str
    url: str
    last_buy: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The listing as a tool shows it: only the fields it has."""
        out: dict[str, Any] = {
            "source": self.source,
            "mpn": self.mpn,
            "manufacturer": self.manufacturer,
            "number": self.number,
            "stock": self.stock,
            "lifecycle": self.lifecycle,
            "lifecycle_listed": self.lifecycle_listed,
        }
        if self.prices:
            out["prices"] = [
                {"from": p.quantity, "each": p.price, "currency": p.currency}
                for p in self.prices[:4]
            ]
        for name in ("datasheet", "url", "last_buy"):
            if getattr(self, name):
                out[name] = getattr(self, name)
        return out


@dataclass(frozen=True, slots=True)
class Answer:
    """What one source said about one part number.

    Attributes:
        source: ``mouser`` or ``digikey``.
        status: ``found``, ``not_found``, ``unavailable`` (the service
            could not be asked or refused) or ``not_set_up`` (no key).
        offers: The listings whose part number is the one asked for.
        detail: Why, for any status but ``found``.
        read_at: When it was asked, in seconds since 1970; 0 if never.
    """

    source: str
    status: Status
    offers: tuple[Offer, ...] = ()
    detail: str = ""
    read_at: int = 0

    def as_dict(self) -> dict[str, Any]:
        """The answer as a tool shows it."""
        out: dict[str, Any] = {"source": self.source, "status": self.status}
        if self.read_at:
            out["read_on"] = time.strftime("%Y-%m-%d", time.gmtime(self.read_at))
        if self.offers:
            out["offers"] = [o.as_dict() for o in self.offers]
        if self.detail:
            out["detail"] = self.detail
        return out


class Pacer:
    """Sends one source's requests one at a time, spaced apart.

    Used as a context around each request: the next waits until the one
    before has finished and the gap since it began has passed, however many
    threads ask at once.

    Args:
        gap: The least time between the starts of two requests, in seconds.
        clock: A clock that only goes forward, in seconds.
        sleep: Waits a number of seconds.
    """

    def __init__(
        self,
        gap: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Start with no request sent."""
        self.gap = gap
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last: float | None = None

    def __enter__(self) -> Pacer:
        """Wait for the previous request and the gap after it."""
        self._lock.acquire()
        if self._last is not None:
            wait = self._last + self.gap - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Let the next request go."""
        self._lock.release()


class Source:
    """A distributor that can be asked about one part number."""

    name: str = ""

    def ask(self, mpn: str) -> Answer:
        """Ask about one part number.

        Args:
            mpn: The maker's part number.

        Returns:
            What the distributor said; never raises for a failed call.
        """
        raise NotImplementedError


def same_number(a: str, b: str) -> bool:
    """Whether two part numbers are the same, ignoring case and punctuation.

    ``LM1117MPX-3.3/NOPB`` and ``lm1117mpx-33nopb`` are the same; a longer
    number that only starts with the one asked for is a different part
    (often another package or grade) and is not.
    """
    return _plain(a) == _plain(b) and bool(_plain(a))


def _plain(number: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", number.upper())


def mouser_lifecycle(listed: str | None, discontinued: object) -> tuple[Lifecycle, str]:
    """A Mouser listing's status in Kairo's five words, with Mouser's own.

    Mouser leaves the status empty for a part in normal production, so an
    empty status reads as active; a part marked discontinued at Mouser is
    unknown, since only Mouser has stopped selling it.

    Args:
        listed: The listing's ``LifecycleStatus``.
        discontinued: The listing's ``IsDiscontinued``.

    Returns:
        The status, and the words it was read from.
    """
    if str(discontinued).strip().lower() in ("true", "yes"):
        return "unknown", "discontinued at Mouser"
    if not listed or not listed.strip():
        return "active", "not stated by Mouser"
    words = listed.strip().casefold()
    table: tuple[tuple[str, Lifecycle], ...] = (
        ("not recommended for new designs", "nrnd"),
        ("end of life", "last_time_buy"),
        ("obsolete", "obsolete"),
        ("new product", "active"),
        ("new at mouser", "active"),
        ("active", "active"),
    )
    for phrase, status in table:
        if phrase in words:
            return status, listed.strip()
    return "unknown", listed.strip()


def digikey_lifecycle(
    listed: str | None, discontinued: object, end_of_life: object
) -> tuple[Lifecycle, str]:
    """A DigiKey listing's status in Kairo's five words, with DigiKey's own.

    Args:
        listed: The listing's ``ProductStatus.Status``.
        discontinued: The listing's ``Discontinued``.
        end_of_life: The listing's ``EndOfLife``.

    Returns:
        The status, and the words it was read from.
    """
    words = (listed or "").strip().casefold()
    table: tuple[tuple[str, Lifecycle], ...] = (
        ("not for new designs", "nrnd"),
        ("last time buy", "last_time_buy"),
        ("obsolete", "obsolete"),
        ("discontinued", "unknown"),
        ("active", "active"),
    )
    status: Lifecycle = "unknown"
    for phrase, found in table:
        if phrase in words:
            status = found
            break
    said = (listed or "").strip() or "not stated by DigiKey"
    if end_of_life is True and status in ("active", "nrnd", "unknown"):
        return "last_time_buy", f"{said}; end of life"
    if discontinued is True and status == "active":
        return "unknown", f"{said}; discontinued at DigiKey"
    return status, said


def _money(text: object) -> float | None:
    """A listed price such as ``$0.414`` or ``0,414 €`` as a number."""
    if isinstance(text, int | float) and not isinstance(text, bool):
        return float(text)
    digits = re.sub(r"[^0-9.,]", "", str(text))
    if not digits:
        return None
    if "," in digits and "." not in digits:
        digits = digits.replace(",", ".")
    digits = digits.replace(",", "")
    try:
        return float(digits)
    except ValueError:
        return None


def _count(text: object) -> int | None:
    if isinstance(text, int) and not isinstance(text, bool):
        return text
    found = re.search(r"\d[\d,]*", str(text or ""))
    return int(found.group(0).replace(",", "")) if found else None


class Mouser(Source):
    """Mouser's Search API, with the user's key.

    Args:
        key: The API key from Mouser's API hub.
        opener: Sends a request; the network unless a test gives another.
        clock: The time now, in seconds since 1970.
        pacer: Spaces requests; one at Mouser's gap unless given.
    """

    name = "mouser"

    def __init__(
        self,
        key: str,
        opener: Opener = _http,
        clock: Callable[[], float] = time.time,
        pacer: Pacer | None = None,
    ) -> None:
        """Keep the key; nothing is sent until a part is asked about."""
        self._key = key
        self._open = opener
        self._clock = clock
        self._pace = pacer or Pacer(MOUSER_GAP)

    def ask(self, mpn: str) -> Answer:
        """Ask Mouser about one part number.

        Args:
            mpn: The maker's part number, or Mouser's own (``595-...``).

        Returns:
            Mouser's listings whose maker's number or Mouser number is
            exactly that number.
        """
        body = {
            "SearchByPartRequest": {
                "mouserPartNumber": mpn,
                "partSearchOptions": "None",
            }
        }
        request = urllib.request.Request(
            f"{MOUSER_URL}?{urllib.parse.urlencode({'apiKey': self._key})}",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        now = int(self._clock())
        with self._pace:
            reply = _send(self._open, request, self.name)
        if isinstance(reply, Answer):
            return reply
        errors = cast("list[Any]", reply.get("Errors") or [])
        if errors:
            said = "; ".join(
                str(e.get("Message") or e.get("Code") or e)
                for e in cast("list[dict[str, Any]]", errors)
            )
            return Answer(self.name, "unavailable", detail=f"Mouser said: {said}")
        results = cast("dict[str, Any]", reply.get("SearchResults") or {})
        offers = tuple(
            _mouser_offer(p)
            for p in cast("list[dict[str, Any]]", results.get("Parts") or [])
            if same_number(str(p.get("ManufacturerPartNumber", "")), mpn)
            or same_number(str(p.get("MouserPartNumber", "")), mpn)
        )
        if not offers:
            return Answer(
                self.name,
                "not_found",
                detail=f"Mouser lists no part {mpn}",
                read_at=now,
            )
        return Answer(self.name, "found", offers, read_at=now)


def _mouser_offer(part: Mapping[str, Any]) -> Offer:
    stock = _count(part.get("AvailabilityInStock"))
    if stock is None:
        found = re.search(r"(\d[\d,]*)\s+In Stock", str(part.get("Availability") or ""))
        stock = int(found.group(1).replace(",", "")) if found else None
    prices: list[Price] = []
    for brk in cast("list[dict[str, Any]]", part.get("PriceBreaks") or []):
        each, quantity = _money(brk.get("Price")), _count(brk.get("Quantity"))
        if each is not None and quantity is not None:
            prices.append(Price(quantity, each, str(brk.get("Currency") or "USD")))
    lifecycle, listed = mouser_lifecycle(
        cast("str | None", part.get("LifecycleStatus")), part.get("IsDiscontinued")
    )
    return Offer(
        source="mouser",
        mpn=str(part.get("ManufacturerPartNumber", "")),
        manufacturer=str(part.get("Manufacturer", "")),
        number=str(part.get("MouserPartNumber", "")),
        stock=stock,
        prices=tuple(sorted(prices, key=lambda p: p.quantity)),
        lifecycle=lifecycle,
        lifecycle_listed=listed,
        datasheet=str(part.get("DataSheetUrl") or ""),
        url=str(part.get("ProductDetailUrl") or ""),
    )


class DigiKey(Source):
    """DigiKey's Product Information API, with the user's application.

    Args:
        client_id: The application's client ID from DigiKey's developer
            portal.
        secret: Its client secret.
        locale: Site, language and currency, such as ``("US", "en", "USD")``.
        opener: Sends a request; the network unless a test gives another.
        clock: The time now, in seconds since 1970.
        pacer: Spaces requests; one at DigiKey's gap unless given.
    """

    name = "digikey"

    def __init__(
        self,
        client_id: str,
        secret: str,
        locale: tuple[str, str, str] = ("US", "en", "USD"),
        opener: Opener = _http,
        clock: Callable[[], float] = time.time,
        pacer: Pacer | None = None,
    ) -> None:
        """Keep the application's keys; no token is asked for until needed."""
        self._pace = pacer or Pacer(DIGIKEY_GAP)
        self._id = client_id
        self._secret = secret
        self._locale = locale
        self._open = opener
        self._clock = clock
        self._token = ""
        self._expires = 0.0

    def _bearer(self) -> str | Answer:
        """A token, kept until it has under 100 s left."""
        if self._token and self._expires - self._clock() > 100:
            return self._token
        form = urllib.parse.urlencode(
            {
                "client_id": self._id,
                "client_secret": self._secret,
                "grant_type": "client_credentials",
            }
        ).encode()
        request = urllib.request.Request(
            DIGIKEY_TOKEN_URL,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self._pace:
            reply = _send(self._open, request, self.name)
        if isinstance(reply, Answer):
            return reply
        token = reply.get("access_token")
        if not isinstance(token, str) or not token:
            return Answer(self.name, "unavailable", detail="DigiKey gave no token")
        lifetime = reply.get("expires_in")
        seconds = float(lifetime) if isinstance(lifetime, int | float) else 599.0
        self._token, self._expires = token, self._clock() + seconds
        return token

    def ask(self, mpn: str) -> Answer:
        """Ask DigiKey about one part number.

        Args:
            mpn: The maker's part number.

        Returns:
            DigiKey's listings of exactly that number.
        """
        token = self._bearer()
        if isinstance(token, Answer):
            return token
        site, language, currency = self._locale
        request = urllib.request.Request(
            DIGIKEY_SEARCH_URL,
            data=json.dumps({"Keywords": mpn, "Limit": 10, "Offset": 0}).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "X-DIGIKEY-Client-Id": self._id,
                "X-DIGIKEY-Locale-Site": site,
                "X-DIGIKEY-Locale-Language": language,
                "X-DIGIKEY-Locale-Currency": currency,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        now = int(self._clock())
        with self._pace:
            reply = _send(self._open, request, self.name)
        if isinstance(reply, Answer):
            if "401" in reply.detail:
                self._token = ""
            return reply
        listed = [
            *cast("list[dict[str, Any]]", reply.get("ExactMatches") or []),
            *cast("list[dict[str, Any]]", reply.get("Products") or []),
        ]
        seen: set[tuple[str, str]] = set()
        offers: list[Offer] = []
        for product in listed:
            number = str(product.get("ManufacturerProductNumber", ""))
            maker = str(
                cast("dict[str, Any]", product.get("Manufacturer") or {}).get(
                    "Name", ""
                )
            )
            if not same_number(number, mpn) or (maker, _plain(number)) in seen:
                continue
            seen.add((maker, _plain(number)))
            offers.append(_digikey_offer(product, currency))
        if not offers:
            return Answer(
                self.name,
                "not_found",
                detail=f"DigiKey lists no part {mpn}",
                read_at=now,
            )
        offers.sort(key=lambda o: -(o.stock or 0))
        return Answer(self.name, "found", tuple(offers), read_at=now)


def _digikey_offer(product: Mapping[str, Any], currency: str) -> Offer:
    variations = cast("list[dict[str, Any]]", product.get("ProductVariations") or [])
    # Cut tape is the variation a prototype buys; otherwise the first.
    chosen: dict[str, Any] = next(
        (
            v
            for v in variations
            if "cut tape"
            in str(
                cast("dict[str, Any]", v.get("PackageType") or {}).get("Name", "")
            ).lower()
        ),
        variations[0] if variations else {},
    )
    prices = [
        Price(int(b["BreakQuantity"]), float(b["UnitPrice"]), currency)
        for b in cast("list[dict[str, Any]]", chosen.get("StandardPricing") or [])
        if isinstance(b.get("BreakQuantity"), int)
        and isinstance(b.get("UnitPrice"), int | float)
    ]
    status = cast("dict[str, Any]", product.get("ProductStatus") or {})
    lifecycle, listed = digikey_lifecycle(
        cast("str | None", status.get("Status")),
        product.get("Discontinued"),
        product.get("EndOfLife"),
    )
    last = str(product.get("DateLastBuyChance") or "")[:10]
    return Offer(
        source="digikey",
        mpn=str(product.get("ManufacturerProductNumber", "")),
        manufacturer=str(
            cast("dict[str, Any]", product.get("Manufacturer") or {}).get("Name", "")
        ),
        number=str(chosen.get("DigiKeyProductNumber", "")),
        stock=_count(product.get("QuantityAvailable")),
        prices=tuple(sorted(prices, key=lambda p: p.quantity)),
        lifecycle=lifecycle,
        lifecycle_listed=listed,
        datasheet=str(product.get("DatasheetUrl") or ""),
        url=str(product.get("ProductUrl") or ""),
        last_buy=last if re.fullmatch(r"\d{4}-\d{2}-\d{2}", last) else None,
    )


def _send(
    opener: Opener, request: urllib.request.Request, source: str
) -> dict[str, Any] | Answer:
    """Send a request and read its JSON, or say why it could not be."""
    try:
        body = opener(request, TIMEOUT)
    except urllib.error.HTTPError as exc:
        why = {
            401: "the key was refused",
            403: "the key was refused or a limit was reached",
            404: "not found",
            429: "the service's rate limit was reached",
        }.get(exc.code, "the service answered with an error")
        return Answer(source, "unavailable", detail=f"HTTP {exc.code}: {why}")
    except (OSError, ValueError) as exc:
        return Answer(source, "unavailable", detail=f"could not reach it: {exc}")
    try:
        reply = json.loads(body)
    except ValueError:
        return Answer(source, "unavailable", detail="the reply was not JSON")
    if not isinstance(reply, dict):
        return Answer(source, "unavailable", detail="the reply was not an object")
    return cast("dict[str, Any]", reply)


@dataclass
class Distributors:
    """The sources set up on this computer, with their answers kept a day.

    Args:
        sources: The sources that have keys.
        missing: For each source with no key, what would set it up.
        folder: Where answers are kept; nothing is kept if ``None``.
        clock: The time now, in seconds since 1970.
    """

    sources: Sequence[Source]
    missing: dict[str, str] = field(default_factory=dict[str, str])
    folder: Path | None = None
    clock: Callable[[], float] = time.time

    #: The environment names `from_environ` takes keys from, which an
    #: extension must pass on from its settings. The locale names have
    #: defaults and are left out.
    KEYS = ("MOUSER_API_KEY", "DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET")

    @classmethod
    def from_environ(
        cls, environ: Mapping[str, str], cache_dir: Path, opener: Opener = _http
    ) -> Distributors:
        """The sources whose keys the environment holds.

        ``MOUSER_API_KEY`` sets up Mouser; ``DIGIKEY_CLIENT_ID`` with
        ``DIGIKEY_CLIENT_SECRET`` sets up DigiKey, in the site, language
        and currency of ``DIGIKEY_LOCALE_SITE``, ``_LANGUAGE`` and
        ``_CURRENCY`` (US, en and USD unless set). The names are those
        other part-search tools use, so one set of keys serves both.

        Args:
            environ: The environment.
            cache_dir: Kairo's cache folder.
            opener: Sends requests; the network unless a test gives another.

        Returns:
            The sources, and what is missing for the others.
        """
        sources: list[Source] = []
        missing: dict[str, str] = {}
        key = environ.get("MOUSER_API_KEY", "").strip()
        if key:
            sources.append(Mouser(key, opener))
        else:
            missing["mouser"] = (
                "set MOUSER_API_KEY (a free key from Mouser's API hub, "
                "https://www.mouser.com/api-hub/)"
            )
        client = environ.get("DIGIKEY_CLIENT_ID", "").strip()
        secret = environ.get("DIGIKEY_CLIENT_SECRET", "").strip()
        if client and secret:
            locale = (
                environ.get("DIGIKEY_LOCALE_SITE", "US"),
                environ.get("DIGIKEY_LOCALE_LANGUAGE", "en"),
                environ.get("DIGIKEY_LOCALE_CURRENCY", "USD"),
            )
            sources.append(DigiKey(client, secret, locale, opener))
        else:
            missing["digikey"] = (
                "set DIGIKEY_CLIENT_ID and DIGIKEY_CLIENT_SECRET (an "
                "application at https://developer.digikey.com/)"
            )
        return cls(sources, missing, cache_dir / FOLDER)

    def ask(self, mpn: str) -> list[Answer]:
        """Ask every source about one part number, using kept answers.

        Args:
            mpn: The maker's part number.

        Returns:
            One answer per source, those not set up included.
        """
        answers: list[Answer] = []
        for source in self.sources:
            kept = self._kept(source.name, mpn)
            if kept is not None:
                answers.append(kept)
                continue
            answer = source.ask(mpn)
            if answer.status in ("found", "not_found"):
                self._keep(source.name, mpn, answer)
            answers.append(answer)
        answers += [
            Answer(name, "not_set_up", detail=how) for name, how in self.missing.items()
        ]
        return answers

    def _path(self, source: str, mpn: str) -> Path | None:
        if self.folder is None:
            return None
        digest = hashlib.sha256(_plain(mpn).encode()).hexdigest()[:24]
        return self.folder / source / f"{digest}.json"

    def _kept(self, source: str, mpn: str) -> Answer | None:
        path = self._path(source, mpn)
        if path is None or not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["mpn"] != _plain(mpn) or self.clock() - data["read_at"] > KEEP_FOR:
                return None
            return _answer_from(data["answer"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _keep(self, source: str, mpn: str, answer: Answer) -> None:
        path = self._path(source, mpn)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "mpn": _plain(mpn),
                "read_at": answer.read_at,
                "answer": _answer_to(answer),
            }
            path.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            # A cache that cannot be written only costs a call next time.
            pass


def _answer_to(answer: Answer) -> dict[str, Any]:
    return {
        "source": answer.source,
        "status": answer.status,
        "detail": answer.detail,
        "read_at": answer.read_at,
        "offers": [
            {
                **{k: getattr(o, k) for k in Offer.__slots__ if k != "prices"},
                "prices": [[p.quantity, p.price, p.currency] for p in o.prices],
            }
            for o in answer.offers
        ],
    }


def _answer_from(data: Mapping[str, Any]) -> Answer:
    offers = tuple(
        Offer(
            **{k: v for k, v in o.items() if k != "prices"},
            prices=tuple(Price(int(q), float(p), str(c)) for q, p, c in o["prices"]),
        )
        for o in cast("list[dict[str, Any]]", data["offers"])
    )
    return Answer(
        str(data["source"]),
        cast("Status", data["status"]),
        offers,
        str(data["detail"]),
        int(data["read_at"]),
    )


def lifecycle_of(answers: Sequence[Answer]) -> dict[str, Any]:
    """The part's lifecycle across every source that found it.

    The least favourable status any source gives decides, since a part one
    distributor lists as obsolete is not safe to design in because another
    still has stock. ``unknown`` decides only when nothing else is known.

    Args:
        answers: Each source's answer.

    Returns:
        ``status`` and, per source, the words each listing used; ``status``
        is ``not_checked`` when no source found the part.
    """
    order: dict[str, int] = {
        "obsolete": 4,
        "last_time_buy": 3,
        "nrnd": 2,
        "active": 1,
        "unknown": 0,
    }
    found = [o for a in answers for o in a.offers]
    if not found:
        return {"status": "not_checked"}
    worst = max(found, key=lambda o: order[o.lifecycle])
    return {
        "status": worst.lifecycle,
        "listed": {o.source: o.lifecycle_listed for o in found},
    }
