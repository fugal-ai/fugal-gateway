"""The router pick: an adapter from ``fugal.router.Fugal`` to the gateway's ``Picker``.

fugal-core (package ``fugal``, Apache-2.0) is not a declared dependency: it is private and
has torch behind it. It is imported lazily, inside ``CorePicker``, so this package loads
without it and tests pass a stub. No code is ported from fugal-core here; the calls made
are the ones ``fugal/serve.py`` makes (``open_stream`` and ``route_only``).

The pick carries ``Fugal.worker_request(entry, max_tokens)`` VERBATIM as
``request_fields``: the call actually sent, with the caller's ``max_tokens`` cap if they
set one. Nothing here adds, drops or rewrites one of those fields.

``request_sha256`` is NOT the hash of that call. It is the hash of the entry's OWN pinned
request, ``Fugal.worker_request(entry, None)``: the call the head's odds were measured on
and the key a parity record is stored under. A buyer who caps ``max_tokens`` is still
asking for the same entry, so the same records apply to them. ``same_call_apart_from_cap``
is the check that the sent call differs from the entry's in ``max_tokens`` and nothing else.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    CostSource,
    RouterPick,
    SupplierClass,
    SupplierRoute,
    request_sha256,
)

from . import scores as score_kind

PINNED_SUPPLIER_ID = "openrouter"

# The router reads at most its head's input cap of tokens (``identity["input_cap_tokens"]``,
# right truncation). Tokenising a long query only to drop its end costs CPU inside the
# router's slot, so the query is cut first, to a length that keeps every token the router
# reads: no token of the pinned backbones' vocabularies (Qwen3 and Qwen3.5 byte-level BPE)
# is longer than ``ROUTER_TOKEN_MAX_CHARS`` bytes, so ``(cap + ROUTER_QUERY_MARGIN_TOKENS)
# x ROUTER_TOKEN_MAX_CHARS`` characters hold more than ``cap`` tokens, and the margin keeps
# the cut away from them (tests/selection/test_router_query_bound.py checks the token ids
# are identical with the real tokenizer when it is present).
ROUTER_TOKEN_MAX_CHARS = 128
ROUTER_QUERY_MARGIN_TOKENS = 512


def bound_router_query(query: str, input_cap_tokens: Any) -> str:
    """``query`` cut to what a router that reads ``input_cap_tokens`` tokens can read
    (unchanged when the router reports no cap)."""
    if isinstance(input_cap_tokens, bool) or not isinstance(input_cap_tokens, int):
        return query
    if input_cap_tokens < 1:
        return query
    limit = (input_cap_tokens + ROUTER_QUERY_MARGIN_TOKENS) * ROUTER_TOKEN_MAX_CHARS
    return query if len(query) <= limit else query[:limit]


class PickError(RuntimeError):
    """The router returned something that cannot be a pinned call."""


def pick_model(pick: RouterPick) -> str:
    """The model id the pinned call asks for. Raises PickError if there is none."""
    model = pick.request_fields.get("model") if isinstance(pick.request_fields, Mapping) else None
    if not isinstance(model, str) or not model:
        raise PickError("a router pick must name its model in request_fields")
    return model


def same_call_apart_from_cap(sent: Any, entry: Any) -> bool:
    """Whether ``sent`` (the call going upstream) is the entry's own request with at most
    a different ``max_tokens``. Every other field must be equal, and the sent budget must
    be a positive integer. This is what lets a record keyed on the entry's request serve
    a capped call, and nothing else."""
    if not isinstance(sent, Mapping) or not isinstance(entry, Mapping):
        return False
    cap = sent.get("max_tokens")
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        return False
    rest_sent = {k: v for k, v in sent.items() if k != "max_tokens"}
    rest_entry = {k: v for k, v in entry.items() if k != "max_tokens"}
    return "max_tokens" in entry and rest_sent == rest_entry


def pinned_route_id(entry_id: str, supplier_id: str = PINNED_SUPPLIER_ID) -> str:
    return f"{supplier_id}:pinned:{entry_id}"


def pinned_route(
    pick: RouterPick,
    *,
    product_id: str = AUTO_PRODUCT_ID,
    supplier_id: str = PINNED_SUPPLIER_ID,
    caps: frozenset[str] = frozenset(),
    price: PriceRow | None = None,
) -> SupplierRoute:
    """The exact call the head was scored on, as a route: OpenRouter, with the pick's own
    request fields (which pin the provider order and forbid fallbacks). The supplier
    reports what it charged, so the cost source is REPORTED; ``price`` is optional and
    only helps the selector estimate the charge when ordering routes."""
    return SupplierRoute(
        route_id=pinned_route_id(pick.entry_id, supplier_id),
        supplier_id=supplier_id,
        cls=SupplierClass.AGGREGATOR,
        product_id=product_id,
        upstream_model=pick_model(pick),
        cost_source=CostSource.REPORTED,
        price=price,
        caps=caps,
        pinned=True,
    )


def _bounded(f: Any, query: str) -> str:
    identity = getattr(f, "identity", None)
    cap = identity.get("input_cap_tokens") if isinstance(identity, Mapping) else None
    return bound_router_query(query, cap)


class CorePicker:
    """``Picker`` over a loaded ``fugal.router.Fugal``.

    ``pick`` and ``ranking`` BLOCK: each runs one torch forward pass behind the router's
    lock (about a second on a CPU core). They are synchronous on purpose. Call them with
    ``asyncio.to_thread`` from the event loop, never directly.

    The router reads the query alone. A head fit on multi-turn transcripts would also
    want the history, which the ``Picker`` protocol does not carry.
    """

    def __init__(
        self,
        fugal: Any = None,
        *,
        compose_system: Callable[[str | None], str] | None = None,
        pinned: bool = False,
    ) -> None:
        """With no arguments, loads the real router (backbone and head from the
        ``FUGAL_*`` environment, as fugal-core does). Tests pass a stub and a
        ``compose_system``; neither then imports ``fugal``."""
        if fugal is None:
            from fugal.router import Fugal  # lazy: private, and torch is behind it

            fugal = Fugal()
        if compose_system is None:
            from fugal.router import compose_system as core_compose_system

            compose_system = core_compose_system
        self._fugal = fugal
        self._compose_system = compose_system
        # A head pinned in the image (pinned_head.py): /health says so; nothing replaces it.
        self.pinned = pinned
        # id(pick) -> the router that made it, while the pick lives: after an in-process
        # head reload (``replace``) a pick made just before it is still priced and capped
        # from the head and menu that made it (``pinned_price``), never the new one.
        self._made_by: dict[int, Any] = {}

    def replace(self, fugal: Any) -> None:
        """Serve ``fugal`` from now on (head_reload.py). A pass already running keeps the
        router it started with; the next pass uses the new one. Never for a pinned head."""
        if self.pinned:
            raise RuntimeError("a pinned head is never replaced")
        self._fugal = fugal

    def _remember(self, pick: RouterPick, fugal: Any) -> None:
        key = id(pick)
        self._made_by[key] = fugal
        weakref.finalize(pick, self._made_by.pop, key, None)

    def _fugal_for(self, pick: RouterPick) -> Any:
        return self._made_by.get(id(pick), self._fugal)

    @property
    def identity(self) -> Mapping[str, Any]:
        """Which head answers, for ``GET /health``. Built by fugal-core from the artifact,
        with ``scores_are_odds`` replaced by the gateway's rule (``selection.scores``)."""
        out = dict(getattr(self._fugal, "identity", None) or {})
        if "scores_are_odds" in out:
            out["scores_are_odds"] = self.scores_are_odds
        if self.pinned:
            out["pinned"] = True
        return out

    @property
    def router_says_odds(self) -> bool:
        """What fugal-core itself reports. A router that does not say is taken to mean no."""
        return bool(getattr(self._fugal, "scores_are_odds", False) or False)

    @property
    def scores_are_odds(self) -> bool:
        """The router's word as a ceiling, and the head's own kind as the test: true only
        for a research head or a subnet head of protocol 3 or 4 (``selection.scores``).
        fugal-core answers true for a protocol 5 head, whose scores are not odds."""
        raw = dict(getattr(self._fugal, "identity", None) or {})
        return score_kind.scores_are_odds(raw, self.router_says_odds)

    def pick(
        self,
        query: str,
        *,
        max_tokens: int | None,
        client_system: str | None,
        temperature: float | None = None,
    ) -> RouterPick:
        """Route once. Blocking. ``temperature`` is an extension to the ``Picker``
        protocol: the caller's value, which the router keeps for a legacy head and
        drops for a subnet entry (whose odds were measured at the provider default)."""
        f = self._fugal
        ranked, probs, odds = f.route(_bounded(f, query), with_odds=True)
        ranked = list(ranked)
        if not ranked:
            raise PickError("the router ranked no model")
        first = ranked[0]
        # The entry's own pinned request is what the hash (and so every parity record) is
        # keyed on; the call sent may carry the caller's smaller budget.
        entry_request = f.worker_request(first, None)
        _check_request(entry_request)
        request = entry_request if max_tokens is None else f.worker_request(first, max_tokens)
        _check_request(request)
        try:
            digest = request_sha256(entry_request)
            request_sha256(request)  # the sent fields must be plain JSON too
        except (TypeError, ValueError):
            raise PickError("the router's request fields are not plain JSON") from None
        meta = f.route_meta(ranked, probs, odds, request)
        pick = RouterPick(
            entry_id=first,
            request_fields=request,  # verbatim: the same object worker_request returned
            request_sha256=digest,  # of the entry's own request, not of a capped call
            p_solve=float(meta["p_solve"]),
            ranked=tuple(meta["ranked"]),
            scores_are_odds=score_kind.scores_are_odds(
                getattr(f, "identity", None), bool(meta.get("scores_are_odds") or False)
            ),
            system_prompt=self._compose_system(client_system),
            timeout_s=float(f.worker_timeout(request)),
            temperature=f.worker_temperature(temperature),
            alternatives=tuple(ranked[1:3]),
            mean_output_tokens=_mean_output_tokens(f, first),
        )
        self._remember(pick, f)
        return pick

    def repick(
        self,
        first: RouterPick,
        *,
        max_tokens: int | None,
        client_system: str | None,
        temperature: float | None = None,
    ) -> RouterPick:
        """``first`` (a conversation's first pick) for a later turn, with NO forward pass
        (handlers/sticky.py): the same entry, scores and ranking; the call rebuilt from the
        entry's own pinned request with this turn's smaller ``max_tokens``, this turn's
        composed system prompt and temperature, by the router that made ``first``. Raises
        PickError when the entry's call cannot be built (the caller then picks fresh)."""
        f = self._fugal_for(first)
        entry = first.entry_id
        entry_request = f.worker_request(entry, None)
        _check_request(entry_request)
        request = entry_request if max_tokens is None else f.worker_request(entry, max_tokens)
        _check_request(request)
        try:
            digest = request_sha256(entry_request)
            request_sha256(request)
        except (TypeError, ValueError):
            raise PickError("the router's request fields are not plain JSON") from None
        if digest != first.request_sha256:
            raise PickError("the entry's pinned request changed since the first pick")
        pick = RouterPick(
            entry_id=entry,
            request_fields=request,
            request_sha256=digest,
            p_solve=first.p_solve,
            ranked=tuple(first.ranked),
            scores_are_odds=first.scores_are_odds,
            system_prompt=self._compose_system(client_system),
            timeout_s=float(f.worker_timeout(request)),
            temperature=f.worker_temperature(temperature),
            alternatives=tuple(first.alternatives),
            mean_output_tokens=first.mean_output_tokens,
        )
        self._remember(pick, f)
        return pick

    def ranking(self, query: str) -> Sequence[Mapping[str, Any]]:
        """Rows for ``POST /v1/route``, best first: model, p_solve, est_cost_usd, utility.
        Blocking. Never calls a supplier. ``est_cost_usd`` is the head's display estimate
        (a float from the router, as the old server sent it); nothing is charged from it.
        ``p_solve`` is the head's raw score whatever its kind: the route handler decides
        what of it the public may see (``handlers.info.route_body``)."""
        f = self._fugal
        ranked, probs = f.route(_bounded(f, query))
        mean_cost = {m: float(c) for m, c in zip(f.models, f.mean_cost, strict=True)}
        lam = float(f.lam)
        return [
            {
                "model": m,
                "p_solve": round(float(p), 4),
                "est_cost_usd": round(mean_cost[m], 6),
                "utility": round(float(p) - lam * mean_cost[m], 4),
            }
            for m, p in zip(ranked, probs, strict=True)
        ]

    def entry_request(self, entry_id: str) -> Mapping[str, Any] | None:
        """The entry's own pinned request, ``worker_request(entry, None)``: what
        ``RouterPick.request_sha256`` hashes. No forward pass. None for an entry the
        router does not know. The shape ``DefaultSelector(entry_request=...)`` takes."""
        try:
            request = self._fugal.worker_request(entry_id, None)
            _check_request(request)
        except Exception:  # an unknown entry grants nothing
            return None
        return request

    def menu_models(self) -> frozenset[str] | None:
        """The model ids on the LIVE menu the head is served from (2026-12-06: the
        operator check of official rows, ``info.menu_coverage_problems``); None when the
        head is not served from a published menu."""
        menu = getattr(getattr(self._fugal, "head", None), "menu", None)
        entries = getattr(menu, "entries", None)
        if entries is None:
            return None
        try:
            return frozenset(str(e.model) for e in entries if getattr(e, "model", None))
        except Exception:  # a menu this gateway cannot read: no claim either way
            return None

    def entry_price(self, entry_id: str) -> PriceRow | None:
        """The menu's price row for an entry (picodollars per token), when the head is
        served from a published menu. None otherwise; older heads price in floats."""
        return _entry_price(self._fugal, entry_id)

    def entry_mean_output_tokens(self, entry_id: str) -> int | None:
        """The entry's measured mean output per call in whole tokens, rounded up: the
        larger of the menu's call mean (``mean_out``) and pick mean (``pick.mean_out``),
        which the menu gives in milli-tokens. None when the head is not served from a
        published menu, the entry is not on it, or the menu measured nothing (zero): the
        router request is then reserved at the entry's full budget."""
        return _mean_output_tokens(self._fugal, entry_id)

    def pinned_price(self, pick: RouterPick) -> PriceRow | None:
        """``entry_price`` by pick, from the head and menu that made the pick; the shape
        ``DefaultSelector(pinned_price=...)`` takes."""
        return _entry_price(self._fugal_for(pick), pick.entry_id)

    def pinned_route(
        self,
        pick: RouterPick,
        *,
        product_id: str = AUTO_PRODUCT_ID,
        caps: frozenset[str] = frozenset(),
    ) -> SupplierRoute:
        return pinned_route(pick, product_id=product_id, caps=caps, price=self.pinned_price(pick))


def _entry_price(fugal: Any, entry_id: str) -> PriceRow | None:
    menu = getattr(getattr(fugal, "head", None), "menu", None)
    if menu is None or not callable(getattr(menu, "entry", None)):
        return None
    try:
        e = menu.entry(entry_id)
        return PriceRow(
            in_pico=e.price_in,
            out_pico=e.price_out,
            row_id=str(entry_id),
            sha256=str(getattr(menu, "hash", "") or ""),
        )
    except (KeyError, AttributeError, ValueError):
        return None


def _mean_output_tokens(fugal: Any, entry_id: str) -> int | None:
    menu = getattr(getattr(fugal, "head", None), "menu", None)
    if menu is None or not callable(getattr(menu, "entry", None)):
        return None
    try:
        e = menu.entry(entry_id)
        milli = max(int(getattr(e, "call_out", 0) or 0), int(getattr(e, "pick_out", 0) or 0))
    except (KeyError, AttributeError, ValueError, TypeError):
        return None
    if milli <= 0:
        return None
    return -(-milli // 1000)


def _check_request(request: Any) -> None:
    if not isinstance(request, dict):
        raise PickError("worker_request did not return a dict")
    model, mtok = request.get("model"), request.get("max_tokens")
    if not isinstance(model, str) or not model:
        raise PickError("worker_request named no model")
    if isinstance(mtok, bool) or not isinstance(mtok, int) or mtok < 1:
        raise PickError("worker_request gave no positive integer max_tokens")
