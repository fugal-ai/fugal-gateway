"""Price rows that stay true without hand edits: the price refresh.

Two halves, the same split as the miner registry and its snapshot:

- **The refresh job** (``PriceRefresher``) runs in the control process, off unless
  ``FUGAL_GATEWAY_PRICE_REFRESH_S`` is above zero. Every interval it reads each supplier's
  price source (``price_source`` in the suppliers file: the supplier's own public, or
  authenticated, price or model list; never an inference call) and decides, per catalog
  route of that supplier, what the route's price row should be. It writes the result to
  ``FUGAL_GATEWAY_PRICES`` atomically.
- **The price book** (``PriceBook``) is read by the serving process. A supplier adapter
  built with one offers its routes with the refreshed row in place of the catalog's, so
  selection orders by the refreshed price. The file is re-read when it changes.

Rules (each one tested):

1. **No flapping.** A new price is applied only after the source has shown the same rates
   on two refreshes in a row (stable for one full interval). Until then it is ``pending``.
2. **Big moves are held.** A rate that moves by more than ``max_step`` (default 2) times in
   one step, up or down, is ``held`` and reported as a problem (in the serving gateway's
   ``/health`` problems, so ``fugal-gateway check`` alerts) instead of applied. It stays
   held while the source keeps saying so; it clears when the source comes back within the
   bound, or when the operator puts a new row in the catalog and restarts.
3a. **No slow walk.** In total, a refreshed price may not move more than ``max_drift``
   (default 2) times from the last OPERATOR-CONFIRMED price (``baseline``: the catalog row
   until ``fugal-gateway prices confirm <route>`` records a new one), and never below
   ``min_list_bp`` (default 10%) of the product's list price. A step-by-step walk that
   stays under ``max_step`` each time is therefore held once its total passes the bound,
   and reported like any other hold.
3. **Never above list.** A price above the product's list price (its catalog retail row) on
   any rate is held the same way: the market policy caps the bill at list, so serving it
   would sell below cost. The maker's list price is the cap reference. Except on a route the
   catalog flags ``subsidized`` (2026-12-15): selling below cost is its point, bounded by the
   daily subsidy allowance (``billing.subsidy``), so the other rules alone apply to it.
3b. **Nothing the catalog row states is lost** (2026-12-19). The source gives input, output
   and at most a cached rate, and the state file stores only those. The serving side bills
   a refreshed route from ``served_row``: those rates, plus the cache-write rates, the
   long-context tier and the time windows of the route's CURRENT catalog row, raised where
   needed so that no write is below its tier's input rate and no long-context rate below
   the short-context rate of its class. Before, the refreshed row had none of them, and a
   priced route billed cache writes at its input rate and long requests at short-context
   rates. Known limits: after a supplier's cut, those classes stay at the catalog's rate (at
   most list) until the catalog changes; nobody publishes the cut rate for them. The cached
   rate, when the source gives none, is the one stored when the row was applied (the price
   in force then), not the current catalog's: the previous build reads it from the file and
   the bounds compare it.
4. **Logged.** Every applied change is logged with its old and new rates and kept in the
   state file's ``history`` (the last 20 per route).
5. **A call's price is fixed when it is priced.** The route object selection hands to the
   call carries its row; a refresh that lands mid-call changes nothing for that call. The
   cost and the charge are computed from that row and journaled with the usage.
6. **Reported-cost suppliers.** Selection uses the row; settlement uses what the supplier
   reported. A supplier whose reports run persistently above its row is flagged by the
   serving process (``SupplierStatus.price_problem``).

A ``price_source``::

    {"url": "https://api.example/v1/models",     # GET; a JSON document
     "auth": "none",                             # or "key": the supplier's own key file
     "list": "data",                             # dotted path to the list of models
     "id": "id",                                 # field matched against upstream_model
     "input": "pricing.prompt",                  # dotted paths to the rates
     "output": "pricing.completion",
     "cached_input": "pricing.input_cache_read", # optional
     "unit": "usd_per_token"}                    # usd_per_token | usd_per_million |
                                                 # nano_usd_per_token |
                                                 # nano_usd_per_million | cents_per_100m

Amounts are read as exact decimals (never floats) and rounded UP to whole picodollars per
token (a cost we owe rounds up).

The production sources of SayGM, Engy and Cheaper Inference were written from one real
answer each (2026-12-04; the answers are fixtures in ``tests/fixtures/prices/`` and parsed
by the tests). Any other source's field paths are the survey's reading of the supplier's
documentation (2026-11-28) and must be checked against one real answer before use.

Each route's state carries ``confirmed_at``: when the source last showed the price in force
(the applied row, or the catalog row while none is applied). A failed or malformed read
leaves the price in force and that time as they were, so its age shows; the public feed
carries it as ``price_checked_at``.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os
import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, DecimalException
from pathlib import Path
from typing import Any

import httpx

from fugal_gateway.catalog.prices import (
    make_price_row,
    price_row_from_json,
    price_row_to_json,
    with_extras,
)
from fugal_gateway.catalog.products import Catalog, above_retail
from fugal_gateway.contracts.money import LongContext, PriceRow
from fugal_gateway.contracts.types import SupplierRoute

log = logging.getLogger("fugal_gateway.prices")

SCHEMA_ID = "fugal.gateway.prices/1"
DEFAULT_MAX_STEP = 2
DEFAULT_MAX_DRIFT = 2
DEFAULT_MIN_LIST_BP = 1000  # 10% of list
HISTORY = 20
FETCH_TIMEOUT_S = 15.0
MAX_SOURCE_BYTES = 8 * 1024 * 1024
USER_AGENT = "fugal-gateway-prices/1"
MAX_EXPONENT = 18  # a figure of 10^19 or more in any unit is not a price or a balance

# Picodollars per token for one unit of each source unit.
_UNITS: Mapping[str, Decimal] = {
    "usd_per_token": Decimal(10) ** 12,
    "usd_per_million": Decimal(10) ** 6,
    "nano_usd_per_token": Decimal(10) ** 3,
    "nano_usd_per_million": Decimal(10) ** 3 / Decimal(10) ** 6,
    "cents_per_100m": Decimal(10) ** 12 / Decimal(100) / Decimal(10) ** 8,
}
SOURCE_KEYS = frozenset(
    {"url", "auth", "list", "id", "input", "output", "cached_input", "unit"}
    | {"shown_input", "shown_output"}
)
# The state-file id of a route's SHOWN figure (``shown_input`` / ``shown_output``): refreshed
# by the same rules as the route's ordering row, read only by the public feed.
SHOWN = "#shown"
# A route's ``source_error`` when its supplier's price source answered but does not list
# the route's upstream model (the model is probably no longer served there). The miner
# registry reads it to avoid checking a provider on such a model (registry/api.py).
SOURCE_UNLISTED = "the source does not list this model"


class PriceSourceError(ValueError):
    """A price source that cannot be read or does not hold the route's model."""


# --------------------------------------------------------------------------- sources


def check_source(src: Any) -> dict[str, Any]:
    if not isinstance(src, Mapping):
        raise PriceSourceError("price_source must be an object")
    extra = set(src) - SOURCE_KEYS
    if extra:
        raise PriceSourceError(f"price_source has unknown keys {sorted(extra)}")
    for key in ("url", "id", "input", "output", "unit"):
        if not isinstance(src.get(key), str) or not src[key]:
            raise PriceSourceError(f"price_source needs {key}")
    if not src["url"].startswith("https://"):
        raise PriceSourceError("price_source url must be https://")
    if src["unit"] not in _UNITS:
        raise PriceSourceError(f"price_source unit must be one of {sorted(_UNITS)}")
    if src.get("auth", "none") not in ("none", "key"):
        raise PriceSourceError("price_source auth must be none or key")
    shown = [k for k in ("shown_input", "shown_output") if k in src]
    if shown and (len(shown) != 2 or not all(isinstance(src[k], str) and src[k] for k in shown)):
        raise PriceSourceError("price_source needs both shown_input and shown_output, or neither")
    return dict(src)


def shown_source(src: Mapping[str, Any]) -> dict[str, Any] | None:
    """The source of a route's shown figure: the same answer read at the shown paths (no
    cached rate), or None when the source has none."""
    if "shown_input" not in src:
        return None
    base = {
        k: v for k, v in src.items() if k not in ("shown_input", "shown_output", "cached_input")
    }
    return {**base, "input": src["shown_input"], "output": src["shown_output"]}


def _dig(obj: Any, path: str) -> Any:
    for part in path.split(".") if path else ():
        if not isinstance(obj, Mapping):
            return None
        obj = obj.get(part)
    return obj


class AmountOutOfRange(ValueError):
    """A number in a supplier's answer too large to be a price or a balance."""


def decimal_of(value: Any) -> Decimal | None:
    """A JSON number or numeric text as an exact, finite ``Decimal``; None for anything
    else (never through a float). Shared by the price refresh and the supplier watch."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (DecimalException, ValueError):
        return None
    return d if d.is_finite() else None


def scaled_int(d: Decimal, factor: Decimal, rounding: str) -> int:
    """``d * factor`` as a whole number, rounded as told. Raises ``AmountOutOfRange`` for a
    figure of 10^19 or more (no real price or balance; a huge one would also cost seconds)
    or one outside the decimal context."""
    if d.adjusted() > MAX_EXPONENT:
        raise AmountOutOfRange("out of range")
    try:
        return int((d * factor).to_integral_value(rounding=rounding))
    except DecimalException:  # e.g. 1e999990 x 10^12: out of the decimal context's range
        raise AmountOutOfRange("out of range") from None


def to_pico(value: Any, unit: str) -> int | None:
    """An exact decimal amount in ``unit`` as whole picodollars per token, rounded up."""
    d = decimal_of(value)
    if d is None or d < 0:
        return None
    try:
        return scaled_int(d, _UNITS[unit], ROUND_CEILING)
    except AmountOutOfRange:
        raise PriceSourceError("a price in the answer is out of range") from None


def parse_source(raw: bytes, src: Mapping[str, Any]) -> dict[str, tuple[int, int, int | None]]:
    """model id -> (input, output, cached input or None) picodollars per token, from one
    answer of the source. Numbers are parsed as decimals, never floats."""
    try:
        doc = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    except ValueError as e:
        raise PriceSourceError("the price source did not answer JSON") from e
    items = _dig(doc, src.get("list", ""))
    if isinstance(items, Mapping):
        items = [{"id": k, **v} if isinstance(v, Mapping) else v for k, v in items.items()]
    if not isinstance(items, list):
        raise PriceSourceError("the price source's model list is not where it was said to be")
    out: dict[str, tuple[int, int, int | None]] = {}
    for item in items:
        mid = _dig(item, src["id"])
        if not isinstance(mid, str):
            continue
        i = to_pico(_dig(item, src["input"]), src["unit"])
        o = to_pico(_dig(item, src["output"]), src["unit"])
        if i is None or o is None:
            continue
        c = (
            to_pico(_dig(item, src["cached_input"]), src["unit"])
            if src.get("cached_input")
            else None
        )
        out[mid] = (i, o, c)
    return out


# --------------------------------------------------------------------------- state file


def _rates(row: PriceRow) -> tuple[int, int, int | None]:
    return row.in_pico, row.out_pico, row.cached_in_pico


def _rates_json(r: Sequence[Any]) -> dict[str, Any]:
    return {"in_pico": r[0], "out_pico": r[1], "cached_in_pico": r[2]}


def _rates_of(d: Any) -> tuple[int, int, int | None] | None:
    if not isinstance(d, Mapping):
        return None
    try:
        c = d.get("cached_in_pico")
        out = (int(d["in_pico"]), int(d["out_pico"]), None if c is None else int(c))
    except (KeyError, TypeError, ValueError):
        return None
    return out


def write_state(path: str | os.PathLike[str], doc: Mapping[str, Any]) -> None:
    """Atomic: temp file in the same directory, fsync, rename."""
    target = Path(path)
    data = json.dumps(doc, sort_keys=True, indent=1).encode()
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def unlisted_route_ids(doc: Mapping[str, Any]) -> frozenset[str]:
    """The routes whose price source answered, on its last refresh, without listing the
    route's upstream model (``source_error`` is ``SOURCE_UNLISTED``). A source that could
    not be read is not counted: that says nothing about one model."""
    routes = doc.get("routes")
    if not isinstance(routes, Mapping):
        return frozenset()
    return frozenset(
        rid
        for rid, entry in routes.items()
        if isinstance(entry, Mapping) and entry.get("source_error") == SOURCE_UNLISTED
    )


def read_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema": SCHEMA_ID, "routes": {}, "problems": []}
    except (OSError, ValueError) as e:
        raise PriceSourceError(f"the price state file is unreadable ({type(e).__name__})") from e
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA_ID:
        raise PriceSourceError("the price state file is of another schema")
    doc.setdefault("routes", {})
    doc.setdefault("problems", [])
    return doc


# --------------------------------------------------------------------------- the job


@dataclass
class RouteTarget:
    route: SupplierRoute
    retail: PriceRow | None
    source: Mapping[str, Any]
    key: Callable[[], str] | None = None


@dataclass
class PriceRefresher:
    """One refresh pass per ``run_once``. ``targets``: the catalog routes that have a price
    source. ``http``: a client (tests pass a fake transport). ``now``: wall clock."""

    targets: Sequence[RouteTarget]
    state_path: str
    http: httpx.AsyncClient
    max_step: int = DEFAULT_MAX_STEP
    now: Callable[[], float] = time.time
    applied: list[dict[str, Any]] = field(default_factory=list)  # this process's log
    # In total, a refreshed price may not move more than this factor from the last
    # operator-confirmed price (``baseline``: the catalog row until ``confirm``).
    max_drift: int = DEFAULT_MAX_DRIFT
    # Never apply a rate below this share of the product's list price (basis points).
    min_list_bp: int = DEFAULT_MIN_LIST_BP
    # Written into the state file for the serving side: a route whose price its source has
    # not confirmed for this long, or a file not written for this long, is a /health
    # problem (``PriceBook.problems``). None: not checked.
    stale_after_s: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_step", "max_drift"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"{name} must be a whole number")
            if v < 1:
                raise ValueError(f"{name} must be at least 1")
        v = self.min_list_bp
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10_000:
            raise ValueError("min_list_bp must be 0 to 10000")

    async def _fetch(self, src: Mapping[str, Any], key: Callable[[], str] | None) -> bytes:
        headers = {"accept": "application/json", "user-agent": USER_AGENT}
        if src.get("auth") == "key":
            k = key() if key is not None else ""
            if not k:
                raise PriceSourceError(
                    "the price source needs the supplier's key, which is not set"
                )
            headers["authorization"] = "Bearer " + k
            del k
        try:
            resp = await self.http.get(src["url"], headers=headers, timeout=FETCH_TIMEOUT_S)
        except httpx.HTTPError as e:
            raise PriceSourceError(
                f"the price source could not be reached ({type(e).__name__})"
            ) from None
        if resp.status_code != 200:
            raise PriceSourceError(f"the price source answered HTTP {resp.status_code}")
        if len(resp.content) > MAX_SOURCE_BYTES:
            raise PriceSourceError("the price source's answer is too large")
        return resp.content

    async def run_once(self) -> dict[str, Any]:
        doc = read_state(self.state_path)
        routes: dict[str, Any] = doc["routes"]
        problems: list[str] = []
        fetched: dict[str, dict[str, tuple[int, int, int | None]] | PriceSourceError] = {}
        answers: dict[str, bytes | PriceSourceError] = {}  # one GET per URL and auth
        stamp = datetime.datetime.fromtimestamp(self.now(), datetime.UTC)
        for t in self.targets:
            src = t.source
            cache_key = json.dumps(src, sort_keys=True)
            if cache_key not in fetched:
                url_key = json.dumps([src["url"], src.get("auth", "none")])
                try:
                    if url_key not in answers:
                        try:
                            answers[url_key] = await self._fetch(src, t.key)
                        except PriceSourceError as e:
                            answers[url_key] = e
                    raw = answers[url_key]
                    if isinstance(raw, PriceSourceError):
                        raise raw
                    fetched[cache_key] = parse_source(raw, src)
                except PriceSourceError as e:
                    fetched[cache_key] = e
                except Exception as e:  # one source's bad answer never stops the others
                    fetched[cache_key] = PriceSourceError(
                        f"its answer could not be used ({type(e).__name__})"
                    )
            got = fetched[cache_key]
            rid = t.route.route_id
            entry = routes.setdefault(rid, {"applied": None, "pending": None, "held": None})
            entry.setdefault("history", [])
            entry.setdefault("added_at", int(self.now()))
            if isinstance(got, PriceSourceError):
                entry["source_error"] = str(got)
                problems.append(f"The price of route {rid} could not be refreshed: {got}.")
                continue
            entry.pop("source_error", None)
            found = got.get(t.route.upstream_model)
            if found is None:
                entry["source_error"] = SOURCE_UNLISTED
                problems.append(
                    f"The price source of route {rid} does not list {t.route.upstream_model}."
                )
                continue
            try:
                self._judge(t, entry, found, stamp, problems)
            except Exception as e:  # one route's odd figures never stop the others
                entry["source_error"] = f"its price could not be judged ({type(e).__name__})"
                problems.append(
                    f"The price of route {rid} could not be refreshed: {entry['source_error']}."
                )
        doc["routes"] = routes
        doc["problems"] = problems
        doc["written_at"] = int(self.now())
        doc["stale_after_s"] = self.stale_after_s
        doc["schema"] = SCHEMA_ID
        write_state(self.state_path, doc)
        return doc

    def _judge(
        self,
        t: RouteTarget,
        entry: dict[str, Any],
        found: tuple[int, int, int | None],
        stamp: datetime.datetime,
        problems: list[str],
    ) -> None:
        rid = t.route.route_id
        applied = entry.get("applied")
        base_row = None
        if isinstance(applied, Mapping):
            try:
                base_row = price_row_from_json(applied)
            except ValueError:
                base_row = None
        if base_row is None:
            base_row = t.route.price
        # A cached rate the source does not give keeps the current one (none means none).
        if found[2] is None and base_row is not None:
            found = (found[0], found[1], base_row.cached_in_pico)
        base = _rates(base_row) if base_row is not None else None
        if base == found:
            entry["pending"] = entry["held"] = None
            entry["confirmed_at"] = int(self.now())
            return
        cand = make_price_row("refresh-candidate", found[0], found[1], found[2])
        baseline = _rates_of(entry.get("baseline"))
        if baseline is None and t.route.price is not None:
            baseline = _rates(t.route.price)
        reason = None
        if (
            t.retail is not None
            and not getattr(t.route, "subsidized", False)
            and (above := above_retail(cand, t.retail))
        ):
            reason = f"its {above} rate is above the product's list price"
        elif t.retail is not None and (below := self._below_floor(found, t.retail)):
            reason = (
                f"its {below} rate is below {self.min_list_bp / 100:g}% of the product's list price"
            )
        elif (new := self._new_rate(baseline, base, found)) is not None:
            reason = (
                f"it sets a {new} rate the confirmed price does not have (confirm it with "
                "`fugal-gateway prices confirm`)"
            )
        elif base is not None and self._too_far(base, found, self.max_step):
            reason = f"it moved by more than {self.max_step}x in one step"
        elif baseline is not None and self._too_far(baseline, found, self.max_drift):
            reason = (
                f"it drifted more than {self.max_drift}x from the last confirmed price "
                "(confirm a new baseline with `fugal-gateway prices confirm`)"
            )
        if reason is not None:
            if _rates_of(entry.get("held")) != found:  # logged once per new held price
                log.warning(
                    "price refresh: route %s held at %s/%s/%s pico per token, not applied: %s",
                    rid,
                    found[0],
                    found[1],
                    found[2],
                    reason,
                )
            entry["held"] = {**_rates_json(found), "reason": reason, "seen_at": int(self.now())}
            entry["pending"] = None
            problems.append(f"A refreshed price for route {rid} is held, not applied: {reason}.")
            return
        entry["held"] = None
        pending = _rates_of(entry.get("pending"))
        if pending != found:
            entry["pending"] = {**_rates_json(found), "seen_at": int(self.now())}
            return
        row_id = f"refresh/{rid}/{stamp:%Y%m%dT%H%M%SZ}"
        # Stored: only what the source states (input, output, cached). The serving side takes
        # every other rate from the CURRENT catalog row each time it reads the file
        # (``served_row``), so a later catalog correction is never overridden by a copy
        # frozen here, and the previous build still reads this file (2026-12-19).
        new_row = make_price_row(row_id, found[0], found[1], found[2])
        entry["applied"] = price_row_to_json(new_row)
        entry["pending"] = None
        entry["confirmed_at"] = int(self.now())
        change = {
            "at": int(self.now()),
            "route_id": rid,
            "old": None if base is None else _rates_json(base),
            "new": _rates_json(found),
            "row_id": row_id,
        }
        entry["history"] = (entry.get("history") or [])[-(HISTORY - 1) :] + [change]
        self.applied.append(change)
        log.warning(
            "price refresh: route %s now %s/%s/%s pico per token (was %s), row %s",
            rid,
            found[0],
            found[1],
            found[2],
            "catalog" if base is None else f"{base[0]}/{base[1]}/{base[2]}",
            row_id,
        )

    def _below_floor(self, found: Sequence[int | None], retail: PriceRow) -> str | None:
        bp = self.min_list_bp
        cached_cap = retail.in_pico if retail.cached_in_pico is None else retail.cached_in_pico
        for name, cur, cap in (
            ("input", found[0], retail.in_pico),
            ("output", found[1], retail.out_pico),
            ("cached input", found[2], cached_cap),
        ):
            if cur is not None and cur * 10_000 < cap * bp:
                return name
        return None

    @staticmethod
    def _new_rate(
        baseline: Sequence[int | None] | None,
        base: Sequence[int | None] | None,
        found: Sequence[int | None],
    ) -> str | None:
        """A rate the feed sets that neither the confirmed price nor the price in force has
        (today only cached input can be absent): it has no reference to bound its step or
        drift, so it waits for the operator."""
        names = ("input", "output", "cached input")
        for i, cur in enumerate(found):
            if cur is None:
                continue
            known = [r[i] for r in (baseline, base) if r is not None and r[i] is not None]
            if not known:
                return names[i]
        return None

    @staticmethod
    def _too_far(base: Sequence[int | None], new: Sequence[int | None], k: int) -> bool:
        for old, cur in zip(base, new, strict=True):
            if old is None or cur is None or old == cur:
                continue
            if old == 0 or cur == 0:
                return True
            if cur > old * k or old > cur * k:
                return True
        return False


def confirm(state_path: str, route_id: str, *, now: Callable[[], float] = time.time) -> str:
    """The operator's confirmation of a route's price (``fugal-gateway prices confirm``):
    a held candidate (if any) becomes the applied row, and the applied row becomes the new
    baseline the total-drift bound is measured from. Returns a sentence for the operator.
    A candidate below the list floor or above list is never accepted this way: change the
    catalog instead."""
    doc = read_state(state_path)
    entry = (doc.get("routes") or {}).get(route_id)
    if not isinstance(entry, dict):
        raise PriceSourceError(f"route {route_id} has no refreshed price to confirm")
    held = entry.get("held")
    stamp = datetime.datetime.fromtimestamp(now(), datetime.UTC)
    if isinstance(held, Mapping):
        reason = str(held.get("reason", ""))
        if "list price" in reason:
            raise PriceSourceError(
                f"route {route_id}: the held price is outside the list bounds ({reason}); "
                "it cannot be confirmed, change the catalog instead"
            )
        rates = _rates_of(held)
        if rates is None:
            raise PriceSourceError(f"route {route_id}: the held price is malformed")
        row = make_price_row(f"confirmed/{route_id}/{stamp:%Y%m%dT%H%M%SZ}", *rates)
        old = _rates_of(entry.get("applied"))
        entry["applied"] = price_row_to_json(row)
        entry["held"] = None
        entry["pending"] = None
        entry["history"] = (entry.get("history") or [])[-(HISTORY - 1) :] + [
            {
                "at": int(now()),
                "route_id": route_id,
                "old": None if old is None else _rates_json(old),
                "new": _rates_json(rates),
                "row_id": row.row_id,
                "confirmed": True,
            }
        ]
    applied = _rates_of(entry.get("applied"))
    if applied is None:
        raise PriceSourceError(f"route {route_id} has no applied price to confirm")
    entry["baseline"] = {**_rates_json(applied), "confirmed_at": int(now())}
    doc["problems"] = [p for p in doc.get("problems") or [] if route_id not in p]
    write_state(state_path, doc)
    log.warning("price refresh: route %s baseline confirmed at %s", route_id, applied)
    return (
        f"route {route_id}: price {applied[0]}/{applied[1]}/{applied[2]} pico per token "
        "confirmed as the new baseline"
    )


def targets_for(
    catalog: Catalog,
    entries: Sequence[Mapping[str, Any]],
    *,
    key_for: Callable[[Mapping[str, Any]], Callable[[], str] | None] | None = None,
) -> list[RouteTarget]:
    """Every catalog route whose supplier entry has a ``price_source``, and, where the
    source has ``shown_input``/``shown_output``, a second target for the route's SHOWN figure
    (state id ``<route_id>#shown``, baseline the catalog's ``shown_price`` or else the
    ordering row): the same rules (two reads, step, drift, list bounds) apply to both."""
    sources = {
        e["supplier_id"]: (check_source(e["price_source"]), e)
        for e in entries
        if isinstance(e, Mapping) and e.get("price_source") is not None
    }
    out = []
    for r in catalog.routes:
        hit = sources.get(r.supplier_id)
        if hit is None:
            continue
        src, entry = hit
        retail = catalog.products[r.product_id].retail
        key = key_for(entry) if key_for else None
        out.append(RouteTarget(r, retail, src, key))
        shown = shown_source(src)
        if shown is not None:
            row = catalog.shown_prices.get(r.route_id) or r.price
            out.append(
                RouteTarget(
                    dataclasses.replace(r, route_id=r.route_id + SHOWN, price=row),
                    retail,
                    shown,
                    key,
                )
            )
    return out


# --------------------------------------------------------------------------- serving side


def _clamped(row: PriceRow, below: PriceRow | None = None) -> PriceRow:
    """``row``'s rates, each raised only where needed so that a cache write is never below
    the tier's input rate and a 1-hour write never below its write; with ``below`` (the
    short-context tier under a long-context one), no class below that tier's rate for it.
    Every row in the catalog already satisfies this (checked 2026-12-19: write >= input,
    1-hour >= write, long-context >= short-context, on all 125 retail, route and shown
    rows), so a raised rate is never above what the supplier's own price structure implies
    and never above list (the refreshed short-context rates are at or below list)."""
    i, o, c = row.in_pico, row.out_pico, row.cached_in_pico
    if below is not None:
        i, o = max(i, below.in_pico), max(o, below.out_pico)
        c = None if c is None else max(c, below.cached_rate)
    w, w_floor = row.cache_write_pico, i if below is None else max(i, below.write_rate)
    if w is not None or w_floor > i:
        w = max(w or 0, w_floor)
    w_eff = i if w is None else w
    h, h_floor = (
        row.cache_write_1h_pico,
        w_eff if below is None else max(w_eff, below.write_1h_rate),
    )
    if h is not None or h_floor > w_eff:
        h = max(h or 0, h_floor)
    return PriceRow(
        in_pico=i, out_pico=o, cached_in_pico=c, cache_write_pico=w, cache_write_1h_pico=h
    )


def served_row(refreshed: PriceRow, catalog_row: PriceRow | None) -> PriceRow:
    """The row a route with an applied refreshed price is billed from (2026-12-19; the one
    source of truth: ``PriceBook.row_for`` returns it, so selection, the cost, the bill, the
    reservation and the lock guard all read it).

    Input, output and cached rates are the refreshed row's (its cached rate, else the
    catalog's); the cache-write rates, the long-context tier and the time windows are the
    CURRENT catalog row's, since no price source states them, each raised only as
    ``_clamped`` says (a supplier that raised its short-context rates within the refresh's
    step must not leave a write, or a request just above the threshold, cheaper than the
    tier below it). ``refreshed`` itself when that changes nothing; otherwise the row is
    renamed ``<id>+<12 hex of the catalog row's hash>`` with its hash over its content."""
    if catalog_row is None:
        return refreshed
    cached = refreshed.cached_in_pico
    if cached is None:
        cached = catalog_row.cached_in_pico
    base = _clamped(
        PriceRow(
            in_pico=refreshed.in_pico,
            out_pico=refreshed.out_pico,
            cached_in_pico=cached,
            cache_write_pico=catalog_row.cache_write_pico,
            cache_write_1h_pico=catalog_row.cache_write_1h_pico,
        )
    )
    lc = catalog_row.long_context
    tier = None if lc is None else LongContext(lc.above_input_tokens, _clamped(lc.rates, base))

    def build(row_id: str) -> PriceRow:
        row = make_price_row(
            row_id,
            base.in_pico,
            base.out_pico,
            base.cached_in_pico,
            base.cache_write_pico,
            base.cache_write_1h_pico,
        )
        if tier is None and not catalog_row.windows:
            return row
        return with_extras(row, long_context=tier, windows=catalog_row.windows)

    same = build(refreshed.row_id)
    if same.sha256 == refreshed.sha256:
        return refreshed
    tag = catalog_row.sha256[:12] or "catalog"
    return build(f"{refreshed.row_id}+{tag}")


class PriceBook:
    """The serving process's view of the refreshed prices. ``row_for(route_id)`` is the
    applied row, or None (the catalog row stands). Re-reads the file when it changes. A row
    above its product's list price is never served from here, whatever the file says. With
    the catalog, a row is served as ``served_row`` of it and the route's current catalog row:
    the one row a refreshed route is billed, ordered, reserved and guarded from."""

    def __init__(
        self, path: str, catalog: Catalog | None = None, *, now: Callable[[], float] = time.time
    ) -> None:
        self.path = path
        self._catalog = catalog
        self._now = now
        self._key: tuple[int, int, int] | None = None
        self._rows: dict[str, PriceRow] = {}
        self._checked: dict[str, int] = {}
        self._problems: list[str] = []
        # Staleness, judged at read time: (stale_after_s, written_at, route -> the time its
        # price in force was last confirmed, or the time the route was first seen).
        self._stale: tuple[int, int, dict[str, int]] | None = None
        self.version = 0

    def _refresh(self) -> None:
        try:
            s = os.stat(self.path)
            key = (s.st_ino, s.st_mtime_ns, s.st_size)
        except OSError:
            key = None
        if key == self._key:
            return
        self._key = key
        self.version += 1
        self._stale = None
        if key is None:
            self._rows, self._checked, self._problems = {}, {}, []
            return
        try:
            doc = read_state(self.path)
        except PriceSourceError as e:
            log.error("price book: %s; catalog prices stand", e)
            self._rows, self._checked = {}, {}
            self._problems = [f"The refreshed price file is not usable: {e}."]
            return
        rows: dict[str, PriceRow] = {}
        checked: dict[str, int] = {}
        retail = {}
        listed: dict[str, PriceRow | None] = {}
        if self._catalog is not None:
            # Each route's catalog row (and, for ``<route>#shown``, its shown row): every
            # rate the source does not give is taken from it (``served_row``).
            for r in self._catalog.routes:
                listed[r.route_id] = r.price
                listed[r.route_id + SHOWN] = self._catalog.shown_prices.get(r.route_id) or r.price
            # A subsidized route's row may be above list (catalog ``subsidized``): the bill is
            # still capped at list, the house pays the rest within the day's allowance.
            retail = {
                r.route_id: self._catalog.products[r.product_id].retail
                for r in self._catalog.routes
                if not getattr(r, "subsidized", False)
            }
            retail.update({rid + SHOWN: row for rid, row in retail.items()})
        last_seen: dict[str, int] = {}
        for rid, entry in (doc.get("routes") or {}).items():
            at = entry.get("confirmed_at") if isinstance(entry, Mapping) else None
            if isinstance(at, int) and not isinstance(at, bool):
                checked[rid] = at
            first = entry.get("added_at") if isinstance(entry, Mapping) else None
            seen = at if isinstance(at, int) else first
            # Staleness only for a route the catalog still lists (2026-12-21): the refresh
            # keeps a removed route's entry in the file (a rollback to the catalog that had
            # it reads it back), but it is never refreshed again, so judged here it would
            # be reported stale on /health for ever (the 2026-12-14 Gemini removals did).
            current = self._catalog is None or rid in listed
            if current and isinstance(seen, int) and not isinstance(seen, bool):
                last_seen[rid] = seen
            applied = entry.get("applied") if isinstance(entry, Mapping) else None
            if not isinstance(applied, Mapping):
                continue
            try:
                row = price_row_from_json(applied)
            except ValueError:
                log.error("price book: route %s has a malformed row; catalog price stands", rid)
                continue
            try:
                row = served_row(row, listed.get(rid))
            except ValueError:
                log.error("price book: route %s row cannot be served; catalog price stands", rid)
                continue
            cap = retail.get(rid)
            if cap is not None and above_retail(row, cap):
                log.error("price book: route %s row is above list; catalog price stands", rid)
                continue
            rows[rid] = row
        self._rows = rows
        # A time belongs to the row in force: a refreshed row the book refused (malformed,
        # above list) leaves the catalog row in force, which that time did not confirm.
        self._checked = {
            rid: at
            for rid, at in checked.items()
            if rid in rows or not isinstance((doc["routes"].get(rid) or {}).get("applied"), Mapping)
        }
        self._problems = [str(p) for p in doc.get("problems") or []]
        stale, written = doc.get("stale_after_s"), doc.get("written_at")
        if isinstance(stale, int) and stale > 0 and isinstance(written, int):
            self._stale = (stale, written, last_seen)

    def row_for(self, route_id: str) -> PriceRow | None:
        self._refresh()
        return self._rows.get(route_id)

    def problems(self) -> list[str]:
        """The refresh's own problems, and the staleness the serving side sees now: the file
        not written, or a route's price not confirmed by its source, for longer than the
        refresh's ``stale_after_s`` (no counts in the sentences, so the external check
        alerts once per change)."""
        self._refresh()
        out = list(self._problems)
        if self._stale is not None:
            stale, written, last_seen = self._stale
            now = self._now()
            minutes = max(1, stale // 60)
            if now - written > stale:
                out.append(
                    f"The price refresh has not written its file for over {minutes} minutes "
                    "(is the control process running?); the refreshed prices are frozen."
                )
            for rid in sorted(last_seen):
                if now - last_seen[rid] > stale:
                    out.append(
                        f"The price of route {rid} has not been confirmed by its source for "
                        f"over {minutes} minutes (the source keeps changing or cannot be "
                        "read); its estimate is old."
                    )
        return out

    def shown_for(self, route_id: str) -> tuple[PriceRow, int | None] | None:
        """The refreshed SHOWN row of a route and when its source last confirmed it, or None
        (no shown figure refreshed: the catalog's stands)."""
        row = self.row_for(route_id + SHOWN)
        return None if row is None else (row, self.checked_at(route_id + SHOWN))

    def checked_at(self, route_id: str) -> int | None:
        """When the supplier's own source last showed the route's price in force (Unix
        seconds), or None: never confirmed by a refresh (a hand-entered catalog row)."""
        self._refresh()
        return self._checked.get(route_id)

    def current_version(self) -> int:
        self._refresh()
        return self.version


# --------------------------------------------------------------------------- the control job


def price_jobs(ctx: Any) -> list[Any]:
    """The price refresh for ``fugal-gateway control``: none unless
    ``FUGAL_GATEWAY_PRICE_REFRESH_S`` is above zero. It then needs ``FUGAL_GATEWAY_PRICES``
    (where to write), the catalog and the suppliers file; a missing one stops the start."""
    from fugal_gateway.catalog import load_catalog
    from fugal_gateway.config import ConfigError
    from fugal_gateway.handlers.jobs import PeriodicJob
    from fugal_gateway.supplier_config import SupplierConfigError, read_doc
    from fugal_gateway.suppliers.base import read_key_file

    cfg = ctx.config
    interval = float(getattr(cfg, "price_refresh_s", 0.0) or 0.0)
    if interval <= 0:
        return []
    if not cfg.prices_path or not cfg.catalog_path:
        raise ConfigError(
            "FUGAL_GATEWAY_PRICE_REFRESH_S is on: set FUGAL_GATEWAY_PRICES (where the "
            "refreshed prices are written) and FUGAL_GATEWAY_CATALOG"
        )
    try:
        catalog = load_catalog(cfg.catalog_path)
        doc = read_doc(cfg.suppliers_path, secrets_dir=cfg.secrets_dir or None)

        def key_for(entry: Mapping[str, Any]) -> Callable[[], str] | None:
            from fugal_gateway import sealed_bundle

            sid = str(entry.get("supplier_id"))
            if sealed_bundle.supplier_key(sid) is not None:  # the bundle is the only source
                return lambda: sealed_bundle.supplier_key(sid) or ""
            name = entry.get("key_file")
            if not isinstance(name, str):
                return None
            path = name if os.path.isabs(name) else os.path.join(doc.secrets_dir, name)
            return lambda: read_key_file(path, supplier_id=str(entry.get("supplier_id")))

        targets = targets_for(catalog, doc.entries, key_for=key_for)
    except (OSError, ValueError, SupplierConfigError) as e:
        raise ConfigError(f"the price refresh cannot start: {e}") from None
    refresher = PriceRefresher(
        targets,
        cfg.prices_path,
        ctx.http,
        max_step=int(cfg.price_max_step),
        max_drift=int(cfg.price_max_drift),
        min_list_bp=int(cfg.price_min_list_bp),
        stale_after_s=int(interval * int(getattr(cfg, "price_stale_intervals", 6))),
    )
    ctx.prices = refresher
    log.info("price refresh: %d routes every %.0f s", len(targets), interval)
    return [PeriodicJob("price-refresh", interval, refresher.run_once)]


def _register() -> None:
    from fugal_gateway.handlers.jobs import register_job_factory

    register_job_factory(price_jobs)


_register()
