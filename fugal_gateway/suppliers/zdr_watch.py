"""Keeping the aggregator's zero-retention routes honest (2026-12-05, reviews of 89ca858
and 571799e). Zero retention FAILS CLOSED on this watch.

A zero-retention route (``SupplierRoute.zdr_request``) sends ``provider.zdr: true`` and an
allow-list of upstream providers as ``provider.only`` on every call. OpenRouter's
per-request ``zdr`` still admits endpoints under a provider's "safety retention" policy, and
third-party providers may charge more than the model's official price. This watch reads
OpenRouter's public, keyless list of zero-data-retention endpoints (``GET
/api/v1/endpoints/zdr``: free, no key, no inference) as its own periodic job
(``FUGAL_GATEWAY_ZDR_WATCH_S``) and, per route, keeps only the allow-listed providers ALL
of whose endpoints for the model report ``safety_retention: false`` and charge at or below
the official price in force (input, output and cached input); the call's ``provider.only``
is that list. A route with none is out of service, with the reason.

The routes serve ONLY while the watch holds a good reading newer than its limit
(``FUGAL_GATEWAY_ZDR_MAX_AGE_S``, three intervals by default): before the first reading,
after failures past the limit, or with the watch off, every zero-retention route is out of
service (never a fallback without the restriction; since 2026-12-14 no buyer input
selects these routes, presets having been removed), and the operator ``/health`` says
why. A reading is judged only whole: a listing that says it has more pages, or with an
entry of the wrong shape for one of OUR zero-retention models, fails (the last good
reading stands until it ages out). Entries for other models are not ours to judge and
are skipped unread (review of 92660d3: one odd entry among the list's thousand must not
take Zero retention down)."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from fugal_gateway.contracts.money import MoneyError, PriceRow, usd_text_to_pico
from fugal_gateway.contracts.types import SupplierRoute
from fugal_gateway.suppliers.openrouter import NEVER_PROVIDERS

log = logging.getLogger("fugal_gateway.suppliers")

ZDR_LIST_URL = "https://openrouter.ai/api/v1/endpoints/zdr"
DEFAULT_AGE_INTERVALS = 3
# Keys a paginated answer would carry; any of them set makes the reading partial.
_MORE_KEYS = ("next", "next_cursor", "next_page", "cursor", "has_more", "page", "pages")


class ListingError(ValueError):
    """A listing that cannot be judged (partial or malformed): the reading fails."""


def provider_slug(tag: Any) -> str:
    """An endpoint's provider slug: the first part of its ``tag`` (``google-vertex/global``
    -> ``google-vertex``), the form ``provider.only`` takes."""
    return str(tag or "").split("/", 1)[0]


def _pico(text: Any, what: str) -> int:
    try:
        return usd_text_to_pico(str(text))
    except MoneyError as e:
        raise ListingError(f"{what} is not a decimal price") from e


def read_listing(raw: bytes | str, models: Collection[str] | None = None) -> list[dict[str, Any]]:
    """The listing's entries for ``models`` (all when None), strictly checked: an object
    with a ``data`` array and no sign of more pages; each entry for one of ``models`` with a
    ``tag`` (text), a ``safety_retention`` (true or false) and a ``pricing`` object whose
    ``prompt`` and ``completion`` (and ``input_cache_read`` when given) are decimal prices
    per token. ``ListingError`` otherwise: never judged on a partial list, or on a
    malformed entry for one of ``models``. An entry whose ``model_id`` is not one of
    ``models`` (or is not text: it cannot be one) is skipped unread."""
    try:
        doc = json.loads(raw)
    except ValueError as e:
        raise ListingError("the listing is not JSON") from e
    if not isinstance(doc, Mapping) or not isinstance(doc.get("data"), list):
        raise ListingError("the listing has no data array")
    if any(doc.get(k) for k in _MORE_KEYS):
        raise ListingError("the listing says it has more pages")
    total = doc.get("total", doc.get("count"))
    if isinstance(total, int) and total != len(doc["data"]):
        raise ListingError("the listing is partial")
    out = []
    for i, e in enumerate(doc["data"]):
        where = f"entry {i}"
        model = e.get("model_id") if isinstance(e, Mapping) else None
        if models is not None:
            if not isinstance(model, str) or model not in models:
                continue  # not one of ours: not judged, never fails the reading
        elif not isinstance(e, Mapping):
            raise ListingError(f"{where} is not an object")
        tag = e.get("tag")
        if not (isinstance(model, str) and model and isinstance(tag, str) and tag):
            raise ListingError(f"{where} lacks model_id or tag")
        if not isinstance(e.get("safety_retention"), bool):
            raise ListingError(f"{where} lacks safety_retention")
        p = e.get("pricing")
        if not isinstance(p, Mapping):
            raise ListingError(f"{where} lacks pricing")
        cached = p.get("input_cache_read")
        pname = e.get("provider_name")
        entry: dict[str, Any] = {
            "model_id": model,
            "provider": provider_slug(tag),
            "safety_retention": e["safety_retention"],
            "in_pico": _pico(p.get("prompt"), f"{where} prompt"),
            "out_pico": _pico(p.get("completion"), f"{where} completion"),
            "cached_pico": None
            if cached in (None, "")
            else _pico(cached, f"{where} input_cache_read"),
        }
        if isinstance(pname, str) and pname.strip():
            entry["provider_name"] = pname.strip()
        out.append(entry)
    return out


def provider_names(entries: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Lowercase ``provider_name`` -> ``provider`` slug from a parsed ZDR listing, so the
    OpenRouter adapter can resolve display names reported in ``openrouter_metadata`` back to
    the slugs sent in ``provider.only`` / ``provider.ignore``."""
    out: dict[str, str] = {}
    for e in entries:
        name = e.get("provider_name")
        slug = e.get("provider")
        if isinstance(name, str) and name.strip() and isinstance(slug, str) and slug:
            out[name.strip().lower()] = slug
    return out


def _within(ep: Mapping[str, Any], official: PriceRow | None) -> bool:
    if official is None:
        return False
    return (
        ep["in_pico"] <= official.in_pico
        and ep["out_pico"] <= official.out_pico
        and (ep["cached_pico"] is None or ep["cached_pico"] <= official.cached_rate)
    )


def verdicts(
    routes: Iterable[SupplierRoute],
    entries: list[Mapping[str, Any]],
    official_for: Callable[[SupplierRoute], PriceRow | None],
) -> dict[str, tuple[str | None, tuple[str, ...]]]:
    """route id -> (None and the providers to allow, or the reason it is out and ()), from
    one whole reading. A provider is kept only when ALL its endpoints for the model keep
    nothing and charge at or below the official price in force (``provider.only`` names a
    provider, not one endpoint). A provider on ``NEVER_PROVIDERS`` is never kept, allow-list
    or not (review 8: a route with an empty allow-list would otherwise admit any)."""
    out: dict[str, tuple[str | None, tuple[str, ...]]] = {}
    for r in routes:
        if not r.zdr_request:
            continue
        allow = set(r.zdr_providers)
        official = official_for(r)
        by: dict[str, list[Mapping[str, Any]]] = {}
        for e in entries:
            if e["provider"] in NEVER_PROVIDERS:
                continue
            if e["model_id"] == r.upstream_model and (not allow or e["provider"] in allow):
                by.setdefault(e["provider"], []).append(e)
        if not by:
            out[r.route_id] = ("no allow-listed zero-retention endpoint is listed", ())
            continue
        retaining = sorted(p for p, eps in by.items() if any(e["safety_retention"] for e in eps))
        dear = sorted(p for p, eps in by.items() if not all(_within(e, official) for e in eps))
        keep = tuple(sorted(p for p in by if p not in retaining and p not in dear))
        if keep:
            out[r.route_id] = (None, keep)
        elif retaining:
            out[r.route_id] = ("safety retention reported by " + ", ".join(retaining), ())
        else:
            out[r.route_id] = (
                "every allow-listed provider charges above the official price ("
                + ", ".join(dear)
                + ")",
                (),
            )
    return out


class ZdrWatch:
    """The watch for an aggregator supplier, or (2026-12-15) for several connections to the
    same aggregator (the pinned one and the opt-in zero-retention one), all judged on ONE
    reading per interval. ``fetch`` returns the list's raw bytes;
    ``official_for`` a route's official price in force; ``max_age_s`` how long a good
    reading keeps the routes in service."""

    def __init__(
        self,
        supplier: Any,
        fetch: Callable[[], Any],
        *,
        max_age_s: float,
        official_for: Callable[[SupplierRoute], PriceRow | None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.suppliers: list[Any] = (
            list(supplier) if isinstance(supplier, (list, tuple)) else [supplier]
        )
        self.supplier = self.suppliers[0] if self.suppliers else None
        self._fetch = fetch
        self.max_age_s = float(max_age_s)
        self._official_for = official_for or (lambda r: r.price)
        self._clock = clock
        self.last_ok: float | None = None
        self.last_error: str | None = None
        for s in self.suppliers:
            s.zdr_clock = clock

    async def run_once(self) -> dict[str, tuple[str | None, tuple[str, ...]]]:
        try:
            routes = [r for s in self.suppliers for r in s.zdr_candidates()]
            ours = {r.upstream_model for r in routes}
            entries = read_listing(await self._fetch(), ours)
            found = verdicts(routes, entries, self._official_for)
        except Exception as e:  # a reading that fails changes nothing until it ages out
            self.last_error = str(e) if isinstance(e, ListingError) else type(e).__name__
            log.error("zero-retention watch: the list could not be used (%s)", self.last_error)
            return {}
        now = self._clock()
        self.last_error, self.last_ok = None, now
        for route_id, (reason, _) in found.items():
            was = next((s.zdr_out[route_id] for s in self.suppliers if route_id in s.zdr_out), None)
            if reason is not None and was is None:
                log.error(
                    "zero-retention route %s OUT of service: %s (it serves nothing until the "
                    "list clears it)",
                    route_id,
                    reason,
                )
            elif reason is None and was is not None:
                log.warning("zero-retention route %s back in service", route_id)
        names = provider_names(entries)
        for s in self.suppliers:
            mine = {r.route_id for r in s.zdr_candidates()}
            if hasattr(s, "note_provider_names"):
                s.note_provider_names(names)
            s.set_zdr_reading(
                {k: v[0] for k, v in found.items() if k in mine and v[0] is not None},
                {k: v[1] for k, v in found.items() if k in mine and v[0] is None},
                fresh_until=now + self.max_age_s,
            )
        return found

    def problems(self) -> list[str]:
        out = []
        now = self._clock()
        if self.last_ok is None:
            out.append(
                "Zero retention is not served yet: the aggregator's zero-retention list has "
                "not been read (" + (self.last_error or "first reading pending") + ")."
            )
        elif now - self.last_ok > self.max_age_s:
            out.append(
                "Zero retention is not served: the last good reading of the aggregator's "
                f"zero-retention list is {int(now - self.last_ok)} s old (limit "
                f"{int(self.max_age_s)} s)"
                + (f"; {self.last_error}" if self.last_error else "")
                + "."
            )
        elif self.last_error is not None:
            out.append(
                f"The aggregator's zero-retention list could not be used ({self.last_error}); "
                "the last good reading stands until it ages out."
            )
        out += [
            f"Zero-retention route {rid} is out of service: {why}."
            for rid, why in sorted(
                (rid, why) for sup in self.suppliers for rid, why in sup.zdr_out.items()
            )
        ]
        return out
