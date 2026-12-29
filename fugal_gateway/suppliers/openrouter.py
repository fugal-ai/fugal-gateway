"""OpenRouter adapter (supplier class ``aggregator``).

Adapted from fugal-core (Apache-2.0, https://github.com/fugal-ai/fugal-core): the payload of
``or_request`` (fugal/router.py) and the streaming loop of ``worker_stream``
(fugal/serve.py), rewritten as async httpx code over the shared base.

- Always sends ``usage: {"include": true}``, so the usage frame carries ``usage.cost``:
  what OpenRouter actually charged. Cost source is REPORTED, parsed from the raw bytes of
  that frame (``money.json_number_to_pico``), never through a float.
- ``req.extra`` (``reasoning``, ``provider``, and anything else the pinned request holds)
  is passed through verbatim: for a router pick those fields ARE the pinned call. Only the
  fields the adapter itself owns (model, messages, max_tokens, stream, usage) cannot be
  overridden from ``extra``, and the restrictions the adapter adds to ``provider`` (below)
  cannot be loosened by it.
- A plain catalog route (not zero-retention, not a router pick's pinned call) never reaches
  a provider on ``NEVER_PROVIDERS``: every call it makes sends them as ``provider.ignore``
  (review 8, finding 1: Direct only promises never a reseller or marketplace). And it never
  reaches a host dearer than the price we can bill: every call sends the product's official
  row in force as ``provider.max_price`` (review 8, finding 2; operator switch
  ``FUGAL_GATEWAY_OPENROUTER_MAX_PRICE``, on by default). OpenRouter's refusal (404: no
  endpoint at or under it) declines the route: nothing billed, the next route tried.
- A router pick's pinned call keeps its own provider order and fallback rule, and (owner
  decision 2026-12-29, the same switch) is sent with the pick's bill cap as
  ``provider.max_price`` (``official_in_force``), so it never costs more than it can bill.
- Routes come from the configuration given to the constructor. ``stream`` also accepts a
  route built elsewhere (the selection package may build the pinned route per pick), as
  long as its ``supplier_id`` is this one's.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from fugal_gateway.contracts.money import PICO_PER_MICRO, PriceRow, Usage
from fugal_gateway.contracts.types import (
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.suppliers.base import CancelCapability

from .base import (
    MSG_NO_ENDPOINT_AT_PRICE,
    MSG_NO_ZDR_ENDPOINT,
    USAGE_RECEIPT_ZDR_REFUTED,
    USER_AGENT,
    DeclinedNow,
    OpenAICompatibleBase,
    RouteSpec,
    _StreamState,
)
from .status import AUTH_REFUSED, KEY_NOT_SET, KEY_OK, KEY_REFUSED, KEY_UNKNOWN, OUT_OF_CREDIT

log = logging.getLogger("fugal_gateway.suppliers")

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# "Get current API key": GET /api/v1/key, documented at
# https://openrouter.ai/docs/api-reference/api-keys/get-current-key (read 2026-11-28).
# It returns the key's limits and usage and runs no model; 401 for a bad key.
KEY_PATH = "/key"
KEY_CHECK_TIMEOUT_S = 10.0

# What a zero-retention route sends in ``provider`` on every call (provider routing,
# https://openrouter.ai/docs/features/provider-routing, read 2026-12-04): ``zdr`` "Restrict
# routing to only ZDR (Zero Data Retention) endpoints" ("When zdr is set to true, the
# request will only be routed to ZDR endpoints"); ``data_collection: deny`` "use only
# providers which do not collect user data". Both, so neither loosens the other.
ZDR_PROVIDER = {"zdr": True, "data_collection": "deny"}

# OpenRouter providers that are never reached THROUGH OpenRouter: Chutes and Venice. Since
# 2026-12-09 (owner decisions, confirmed 2026-12-10; they replace decision 3 of 2026-12-07)
# we buy from both directly, each under its own class in the suppliers file (Chutes a
# marketplace, Best price only; Venice an aggregator), so OpenRouter must not also hand a
# request to them: through OpenRouter, Chutes would be served under OpenRouter's class
# (Direct only, Zero retention), which the owner's Best-price-only rule for Chutes forbids,
# and a Venice "anonymized" model would be one more hop to the maker under our Direct-only
# order. THE list, in one place: every plain route sends it as
# ``provider.ignore`` (``_extra_fields``), and the zero-retention watch never keeps one of
# them in a route's ``provider.only`` (``zdr_watch.verdicts``). Lowercase provider slugs, the
# form ``ignore`` takes ("string[]" of provider slugs; ``chutes`` and ``venice`` appear as
# slugs in https://openrouter.ai/docs/features/provider-routing, read 2026-12-07). No switch
# turns it off.
NEVER_PROVIDERS: tuple[str, ...] = ("chutes", "venice")

# The operator switch for ``provider.max_price`` on plain routes (review 8, finding 2): on by
# default; "0" sends no price limit (OpenRouter then picks among every endpoint, as before
# 2026-12-07). A restart applies it; no deploy. There is no switch for ``NEVER_PROVIDERS``.
MAX_PRICE_ENV = "FUGAL_GATEWAY_OPENROUTER_MAX_PRICE"

# OpenRouter includes the serving host (``openrouter_metadata``) only when asked with this
# request header (https://openrouter.ai/docs, read 2026-12-07; review 8, finding 6).
METADATA_HEADER = "x-openrouter-metadata"

# OpenRouter's display names whose ``tag`` slug is not their lower-cased words joined by
# hyphens (verified on GET /api/v1/endpoints/zdr, 2026-12-07 and 2026-12-08); ``zdr_watch``
# also adds ``provider_name -> slug`` from every fresh ZDR reading.
KNOWN_PROVIDER_SLUGS: Mapping[str, str] = {
    "amazon bedrock": "amazon-bedrock",
    "claude platform on aws": "claude-on-aws",
    "google": "google-vertex",
    "google ai studio": "google-ai-studio",
    "inferencenet": "inference-net",
    "moonshot ai": "moonshotai",
    "openinference": "open-inference",
    "z.ai": "z-ai",
}

_SUMMARY_SELECTED = re.compile(r"(?:^|,\s*)selected=([^,]+)")


def served_provider_from(obj: Mapping[str, Any]) -> str | None:
    """The serving host reported in one OpenRouter JSON object (SSE chunk or response body):
    ``openrouter_metadata.endpoints.available`` (``selected: true``), ``summary``, or
    top-level ``provider``; None when the frame carries none."""
    meta = obj.get("openrouter_metadata")
    if isinstance(meta, Mapping):
        eps = meta.get("endpoints")
        avail = eps.get("available") if isinstance(eps, Mapping) else None
        if isinstance(avail, list):
            for ep in avail:
                if (
                    isinstance(ep, Mapping)
                    and ep.get("selected") is True
                    and isinstance(ep.get("provider"), str)
                    and ep["provider"].strip()
                ):
                    return ep["provider"].strip()
        summary = meta.get("summary")
        if isinstance(summary, str):
            m = _SUMMARY_SELECTED.search(summary)
            if m and m.group(1).strip():
                return m.group(1).strip()
    prov = obj.get("provider")
    if isinstance(prov, str) and prov.strip():
        return prov.strip()
    return None


OfficialFor = Callable[[SupplierRoute], PriceRow | None]


def usd_per_million(pico_per_token: int) -> int | float:
    """A rate in picodollars per token as USD per million tokens, the unit of OpenRouter's
    ``provider.max_price`` ("USD price per million tokens"). One picodollar per token is
    exactly one micro-dollar per million, so the value has at most six decimals. It is sent
    as a JSON number, as the provider-routing guide's example does (``{"prompt": 1,
    "completion": 2}``; its OpenAPI schema types the fields as strings: the paid probe
    confirms which the live API takes, the operator runbook). An int when whole; otherwise a float
    used ONLY to carry the exact decimal onto the wire (never in arithmetic): checked to
    print back exactly, and rounded DOWN (a lower limit, the platform's side) if it ever
    did not."""
    d = Decimal(pico_per_token) / PICO_PER_MICRO
    if d == d.to_integral_value():
        return int(d)
    places = 6
    while True:
        f = float(d)
        if Decimal(repr(f)) == d:
            return f
        places -= 1
        d = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_FLOOR)


def max_price(row: PriceRow) -> dict[str, int | float]:
    """``provider.max_price`` for an official row: its input rate as ``prompt`` and its
    output rate as ``completion``. OpenRouter documents no key for cached input, so a cached
    rate is not limited (the operator runbook, known losses)."""
    return {"prompt": usd_per_million(row.in_pico), "completion": usd_per_million(row.out_pico)}


def official_in_force(catalog: Any, clock: Callable[[], dt.datetime] | None = None) -> OfficialFor:
    """A route's official row in force now: its product's retail row at this instant
    (``in_force``: a maker's time windows) at its base tier (``for_input(0)``). THE row both
    the zero-retention watch compares listings against and a plain route sends as its
    ``provider.max_price``; None for a product without one.

    A router pick's pinned call (``route.pinned``; owner decision 2026-12-29) gets the
    pick's bill cap at its base tier instead (``billing.pricing.router_cap``): the picked
    model's official row (its product's retail row, else the catalog's ``official_rows``
    entry) when the catalog has one, else the route's own price row, the entry's menu
    price. So the pinned call never reaches a host dearer than the pick can bill."""
    now = clock or (lambda: dt.datetime.now(dt.UTC))

    def official_for(route: SupplierRoute) -> PriceRow | None:
        if route.pinned:
            model = route.upstream_model
            product = catalog.products.get(model) if model else None
            retail = getattr(product, "retail", None)
            if retail is None and model:
                retail = (getattr(catalog, "official_rows", None) or {}).get(model)
            if retail is None:
                return route.price
            return retail.in_force(now()).for_input(0)
        product = catalog.products.get(route.product_id)
        retail = getattr(product, "retail", None)
        return None if retail is None else retail.in_force(now()).for_input(0)

    return official_for


# Payload keys the adapter owns; an ``extra`` entry with one of these names is ignored.
RESERVED_FIELDS = frozenset(
    {"model", "messages", "max_tokens", "stream", "stream_options", "usage", "tools", "tool_choice"}
)


class ZdrOutOfService(DeclinedNow):
    """A body was asked for a zero-retention route the current reading does not keep in
    service (it went stale or out between the check and the body): the call declines with
    the no-zero-retention-endpoint message (``OpenAICompatibleBase._prepare_now``)."""

    def __init__(self, route_id: str) -> None:
        super().__init__(MSG_NO_ZDR_ENDPOINT, route_id)


class OpenRouterSupplier(OpenAICompatibleBase):
    # Cancel on disconnect (review 5): NOT declared. Whether closing the stream stops
    # OpenRouter's billing for every provider behind it is not recorded in the repos, and the
    # after-the-fact usage source (its generation record) has no recorded response shape here
    # to read: the launch-day paid cancel check establishes both (the operator runbook).
    cancel_capability = CancelCapability(
        source="cannot until the launch-day paid cancel check: billing on close not recorded; "
        "generation-record shape not recorded"
    )
    # OpenRouter's chat completions carries cache_control on content parts and a top-level
    # cache_control for Anthropic models (https://openrouter.ai/docs/features/prompt-caching,
    # read 2026-12-04: "Place cache_control directly on individual content blocks", "Add a
    # single cache_control field at the top level", ttl "1h" for every Claude provider).
    carries_cache_control = True

    def __init__(
        self,
        *,
        routes: Sequence[RouteSpec] = (),
        key_env: str = "OPENROUTER_API_KEY",
        supplier_id: str = "openrouter",
        base_url: str = OPENROUTER_BASE_URL,
        model_map: Mapping[str, str] | None = None,
        official_for: OfficialFor | None = None,
        send_max_price: bool = True,
        **kwargs: Any,
    ) -> None:
        """``official_for``: a route's official row in force (``official_in_force``; the
        serving path always gives it); without it, the route's own price row. A plain route
        whose row is None is declined while ``send_max_price`` is on (never sent unlimited).
        ``send_max_price``: ``FUGAL_GATEWAY_OPENROUTER_MAX_PRICE`` (on by default)."""
        super().__init__(
            supplier_id=supplier_id,
            cls=SupplierClass.AGGREGATOR,
            base_url=base_url,
            key_env=key_env,
            routes=routes,
            cost_source=CostSource.REPORTED,
            cost_key="cost",
            model_map=model_map,
            stream_usage_option=False,  # OpenRouter's own switch is `usage.include`
            **kwargs,
        )
        self.zdr_out = {}
        self.zdr_only: dict[str, tuple[str, ...]] = {}
        self.zdr_fresh_until = float("-inf")  # no reading: zero-retention routes do not serve
        self.zdr_clock: Any = time.time
        self.official_for: OfficialFor = official_for or (lambda r: r.price)
        self.send_max_price = bool(send_max_price)
        # Plain-route calls OpenRouter refused for having no endpoint at or under the
        # official price (404 with max_price sent), by route id, since start.
        self.price_refusals: dict[str, int] = {}
        self.provider_names: dict[str, str] = dict(KNOWN_PROVIDER_SLUGS)
        self.zdr_violations: dict[str, int] = {}
        self.ignored_served: dict[str, int] = {}

    def uncarried(self, req: UpstreamRequest) -> list[str]:
        return []  # OpenRouter takes every OpenAI parameter (and top_k), passed through

    # ---- zero-retention routes in and out of service (suppliers/zdr_watch.py)

    zdr_out: dict[str, str]

    def zdr_candidates(self) -> list[SupplierRoute]:
        """Every zero-retention route of this supplier, in service or not."""
        return [r for r in self._priced() if r.zdr_request]

    def note_provider_names(self, names: Mapping[str, str]) -> None:
        """Record ``provider_name.lower() -> slug`` from a fresh ZDR listing."""
        for name, slug in names.items():
            if name and slug:
                self.provider_names[name.strip().lower()] = slug

    def provider_slug_for(self, reported: str) -> str:
        """OpenRouter's ``provider.only`` / ``provider.ignore`` slug for a reported host
        display name or tag."""
        key = reported.strip().lower()
        if not key:
            return ""
        if key in self.provider_names:
            return self.provider_names[key]
        head = key.split("/", 1)[0].strip()
        if head in self.provider_names:
            return self.provider_names[head]
        return re.sub(r"[^a-z0-9]+", "-", head).strip("-")

    def set_zdr_reading(
        self, out: dict[str, str], only: dict[str, tuple[str, ...]], *, fresh_until: float
    ) -> None:
        """The watch's reading (suppliers/zdr_watch.py): the routes out of service (route id
        -> why), the providers each in-service route may reach (its ``provider.only``), and
        until when the reading keeps them in service."""
        self.zdr_out = dict(out)
        self.zdr_only = dict(only)
        self.zdr_fresh_until = float(fresh_until)

    def zdr_in_service(self, route: SupplierRoute) -> bool:
        """A zero-retention route serves only on a good, fresh reading of the watch that
        keeps it in, and never after a zero-retention refutation (fails closed)."""
        now = self.zdr_clock()
        return (
            not self.zdr_refuted
            and now < self.zdr_fresh_until
            and route.route_id not in self.zdr_out
            and bool(self.zdr_only.get(route.route_id))
        )

    def routes(self) -> Sequence[SupplierRoute]:
        routes = super().routes()
        return tuple(r for r in routes if not r.zdr_request or self.zdr_in_service(r))

    def _extra_fields(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in req.extra.items():
            if k in RESERVED_FIELDS:
                log.debug(
                    "route %s: extra field %r is owned by the adapter; ignored", route.route_id, k
                )
                continue
            out[k] = v
        out["usage"] = {"include": True}
        if self.is_plain(route):
            # A plain route: EVERY call it makes ignores the providers we never reach,
            # whatever else the request holds (a pinned provider order included), and no
            # extra field can drop one from the list.
            provider = out.get("provider")
            base = dict(provider) if isinstance(provider, dict) else {}
            asked = base.get("ignore")
            ignore = [x for x in asked if isinstance(x, str)] if isinstance(asked, list) else []
            base["ignore"] = ignore + [x for x in NEVER_PROVIDERS if x not in ignore]
            if self.send_max_price:
                # Never a host dearer than the official row in force: the most the bill
                # can be (market pricing caps it there), so a call never costs more than it
                # can bill. Over anything the extra holds.
                row = self.official_for(route)
                if row is None:
                    log.warning(
                        "route %s: no official row to limit the price by; not sent",
                        route.route_id,
                    )
                    raise DeclinedNow(MSG_NO_ENDPOINT_AT_PRICE, route.route_id)
                base["max_price"] = max_price(row)
            out["provider"] = base
        elif self.limits_pick(route):
            # A router pick's pinned call (owner decision 2026-12-29): the pick's own
            # provider order and fallback rule go as they are (they ARE the scored call),
            # with the pick's bill cap added as ``provider.max_price`` so a pinned host
            # dearer than the pick can bill is skipped (OpenRouter goes to the next host of
            # the order under the limit, or answers 404: declined, nothing billed).
            row = self.official_for(route)
            if row is None:
                log.warning(
                    "route %s: no bill cap to limit the pick's price by; not sent",
                    route.route_id,
                )
                raise DeclinedNow(MSG_NO_ENDPOINT_AT_PRICE, route.route_id)
            provider = out.get("provider")
            base = dict(provider) if isinstance(provider, dict) else {}
            base["max_price"] = max_price(row)
            out["provider"] = base
        if route.zdr_request:
            # A zero-retention route: EVERY call it makes is restricted to OpenRouter's
            # zero-data-retention endpoints, whatever else the request holds (retries,
            # streams, tools and the Anthropic-format path all go through here), and no
            # extra field can loosen it. docs/CONTRACTS.md 3b.
            provider = out.get("provider")
            out["provider"] = {**(provider if isinstance(provider, dict) else {}), **ZDR_PROVIDER}
            # Only the providers the CURRENT reading of the watch found keeping nothing at
            # or below the official price: "only" in OpenRouter's provider routing
            # (suppliers/zdr_watch.py). Never the catalog's list, never empty: a route the
            # reading does not keep in service is declined before the call
            # (``_declined_now``), and a body is never built for one.
            only = self.zdr_only.get(route.route_id) if self.zdr_in_service(route) else None
            if not only:
                raise ZdrOutOfService(route.route_id)
            out["provider"]["only"] = list(only)
        return out

    def _declined_now(self, route: SupplierRoute, req: UpstreamRequest) -> str | None:
        """A zero-retention route selected before a reading that took it out of service
        (or before its reading went stale) is not called: declined as having no
        zero-retention endpoint (with none left the request fails, never unrestricted)."""
        if route.zdr_request and not self.zdr_in_service(route):
            return MSG_NO_ZDR_ENDPOINT
        return None

    @staticmethod
    def is_plain(route: SupplierRoute) -> bool:
        """A catalog route of its own: not zero-retention (those reach only their watch's
        ``provider.only``) and not a router pick's pinned call (the selector builds that one
        from the entry's own provider order, ``selection.router_pick.pinned_route``)."""
        return not route.zdr_request and not route.pinned

    def limits_pick(self, route: SupplierRoute) -> bool:
        """Whether ``route`` is a router pick's pinned call that is sent with the pick's
        bill cap as ``provider.max_price`` (owner decision 2026-12-29; the same operator
        switch as plain routes, ``FUGAL_GATEWAY_OPENROUTER_MAX_PRICE``)."""
        return route.pinned and not route.zdr_request and self.send_max_price

    def _headers(self, key: str, stream: bool) -> dict[str, str]:
        return {**super()._headers(key, stream), METADATA_HEADER: "enabled"}

    def _on_prepared(self, route: SupplierRoute, body: bytes, st: _StreamState) -> None:
        try:
            doc = json.loads(body)
        except ValueError:
            st.sent_provider = None
            return
        prov = doc.get("provider") if isinstance(doc, Mapping) else None
        st.sent_provider = prov if isinstance(prov, Mapping) else None

    def _observe_object(self, obj: Mapping[str, Any], st: _StreamState) -> None:
        found = served_provider_from(obj)
        if found is not None and (st.served_provider is None or "openrouter_metadata" in obj):
            st.served_provider = found
            self.last_provider = found

    def _finalize_object(self, st: _StreamState) -> list[Delta]:
        if st.provider_checked or st.served_provider is None or st.route is None:
            return []
        st.provider_checked = True
        route = st.route
        slug = self.provider_slug_for(st.served_provider)
        sent = st.sent_provider or {}
        if route.zdr_request:
            only = sent.get("only")
            if isinstance(only, list) and slug not in only:
                self.zdr_violations[route.route_id] = self.zdr_violations.get(route.route_id, 0) + 1
                self.refute_zdr(
                    f"route {route.route_id} served by {st.served_provider} ({slug}), "
                    f"outside provider.only {only}"
                )
                log.error(
                    "supplier %s route %s: served by %r (%s), outside provider.only %s; "
                    "zero retention refuted",
                    self.supplier_id,
                    route.route_id,
                    st.served_provider,
                    slug,
                    only,
                )
                usage = st.last_usage or Usage(input_tokens=0, output_tokens=0)
                return [
                    Delta(
                        kind=DeltaKind.USAGE,
                        usage=usage,
                        model_echo=st.model_echo,
                        text=USAGE_RECEIPT_ZDR_REFUTED,
                    )
                ]
        elif self.is_plain(route) and slug in NEVER_PROVIDERS:
            self.ignored_served[route.route_id] = self.ignored_served.get(route.route_id, 0) + 1
            log.warning(
                "supplier %s route %s: served by ignored provider %r (%s)",
                self.supplier_id,
                route.route_id,
                st.served_provider,
                slug,
            )
        return []

    def payload(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        body = super().payload(route, req)
        if route.zdr_request:
            assert body["provider"]["zdr"] is True  # the restriction is never dropped
        if self.is_plain(route):  # nor these
            assert set(NEVER_PROVIDERS) <= set(body["provider"]["ignore"])
            assert not self.send_max_price or "max_price" in body["provider"]
        if self.limits_pick(route):
            assert "max_price" in body["provider"]
        return body

    def _declined_status(
        self, route: SupplierRoute, req: UpstreamRequest, status: int
    ) -> str | None:
        """A zero-retention route answered 404: OpenRouter has no endpoint for the model
        that meets the restriction ("No endpoints found matching your data policy": a 404 in
        the reports read 2026-12-04; its docs do not give the status). The next
        zero-retention route is tried; with none, the request fails, never unrestricted."""
        if route.zdr_request and status == 404:
            return MSG_NO_ZDR_ENDPOINT
        if status == 404 and (
            (self.is_plain(route) and self.send_max_price) or self.limits_pick(route)
        ):
            # A plain route sent with the official price as its limit: OpenRouter has no
            # endpoint at or under it now (its docs do not give the status; 404 is how it
            # answers a restriction no endpoint meets, as for zero retention; the paid
            # probe confirms it, the operator runbook). Declined: nothing served or billed, the
            # next route tried, nothing marked; 503 to the buyer with none left.
            self.price_refusals[route.route_id] = self.price_refusals.get(route.route_id, 0) + 1
            log.warning(
                "route %s: OpenRouter has no endpoint at or under the official price "
                "(404 with provider.max_price); declined (%d since start)",
                route.route_id,
                self.price_refusals[route.route_id],
            )
            return MSG_NO_ENDPOINT_AT_PRICE
        return None

    async def check_key(self) -> str:
        """Ask OpenRouter whether the key is accepted, with its free key-information
        endpoint (no inference). Records the result on ``supplier_status`` and returns
        ``KEY_OK``, ``KEY_REFUSED`` or ``KEY_UNKNOWN``. Never raises; never logs the key."""
        key = self.read_key()
        if not key:
            self.supplier_status.failure(KEY_NOT_SET)
            return KEY_REFUSED
        try:
            r = await self._http().get(
                self.base_url + KEY_PATH,
                headers={"authorization": "Bearer " + key, "user-agent": USER_AGENT},
                timeout=KEY_CHECK_TIMEOUT_S,
            )
        except Exception as e:  # noqa: BLE001 - a probe: any failure proves nothing
            log.warning("supplier %s: key check failed (%s)", self.supplier_id, type(e).__name__)
            self.supplier_status.key_check(KEY_UNKNOWN)
            return KEY_UNKNOWN
        finally:
            del key
        if r.status_code == 200:
            self.supplier_status.key_check(KEY_OK)
            return KEY_OK
        if r.status_code in (401, 402):
            cls = AUTH_REFUSED if r.status_code == 401 else OUT_OF_CREDIT
            self.supplier_status.key_check(KEY_REFUSED, cls, r.status_code)
            return KEY_REFUSED
        log.warning("supplier %s: key check answered HTTP %d", self.supplier_id, r.status_code)
        self.supplier_status.key_check(KEY_UNKNOWN)
        return KEY_UNKNOWN
