"""Typical prices: what customers were actually charged through each supplier of each model,
as a share of the official price of the same tokens (owner-approved fix, 2026-12-15).

Why: for a supplier that reports its cost after each call (SayGM above all), the public
price list showed the supplier's HIGHEST current offer, often equal to the official price,
while what customers were charged (the supplier's reported cost plus the markup, capped at
the official price) was often about half of it. The feed's ``price`` is now the TYPICAL
charge (``board.feed_price``); this module is its "measured" source.

Source of truth: the gateway's own request journal (``ledger/journal.py``), the record every
charge is settled from. Per (model, supplier) over a recent window, each counted request
gives one share::

    share = bill_pico / official_pico      (what the buyer was charged over the official
                                            price of exactly what was used, in (0, 1])

``official_pico`` is the market policy's own cap for that request, recorded by the billing
code (cache reads and writes at the maker's rates, long-context rates above the threshold).
A row written before that column existed falls back to the list row recorded with it
(``retail_*``) when it used no cache writes, priced by ``contracts.money.price``, the
function that bills.

The figure is the weighted MEDIAN share, every account weighing the same (each account's
requests share one vote): one heavy account cannot set it. Of two middle values the higher
is taken (the dearer one: never understate a price). The feed shows the share times the
official rates in force now, rounded up to whole picodollars.

Counted: settled rows of PAID requests from accounts that had bought credit
(``purchased_ever = 1``; a hotkey account's gamma credit is always bought), billed above zero
by the market rule (``market`` or ``market_capped``, both never above the official price),
fully collected, with an official price above zero. Like for like on cache: a row that read
cached tokens counts only where its list row has a cached rate (else the maker's own cache
discount would read as a lower price). Left out: everything ``measured.py`` leaves out (the
free tier, the stake allowance, starter-credit-only accounts, rows of unknown buyer, special
policies, ``legacy_margin``). Router answers count under the model and supplier that
answered them.

Published per (model, supplier) only with at least ``min_requests`` requests from at least
``min_accounts`` distinct accounts in the window. ``requests`` is published as the largest
step of 1, 2, 5, 10, 20, 50, ... the count reaches. Aggregates only: never a request, an
account or a route id.

Invariant: a share is in (0, 1]. A row outside it is not counted and is a ``/health``
problem. Cost: one indexed query per interval (``requests_settled_at``), in a thread of the
serving process, on a read-only connection; ``/v1/prices`` reads the cached result.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from fugal_gateway.contracts.money import PriceRow, Usage, price
from fugal_gateway.contracts.types import AUTO_PRODUCT_ID
from fugal_gateway.measured import COUNTED_POLICIES, STALE_PASSES, at_least, readonly_uri

DEFAULT_WINDOW_S = 7 * 24 * 3600
DEFAULT_MIN_REQUESTS = 20
DEFAULT_MIN_ACCOUNTS = 3

_QUERY = f"""
SELECT principal_id, product_id, route_id, supplier_id, upstream_model, bill_pico,
       official_pico, retail_in_pico, retail_out_pico, retail_cached_in_pico,
       input_tokens, output_tokens, cached_tokens, cache_write_tokens
FROM requests
WHERE state = 'settled' AND settled_at_ms >= ? AND settled_at_ms <= ?
  AND pay_tier = 'paid' AND purchased_ever = 1 AND bill_pico > 0
  AND pricing_policy IN ({",".join("?" * len(COUNTED_POLICIES))})
  AND collected_micro = bill_micro
  AND retail_in_pico IS NOT NULL AND retail_out_pico IS NOT NULL
  AND (cached_tokens = 0 OR retail_cached_in_pico IS NOT NULL)
"""


@dataclass(frozen=True)
class TypicalThresholds:
    window_s: int = DEFAULT_WINDOW_S
    min_requests: int = DEFAULT_MIN_REQUESTS
    min_accounts: int = DEFAULT_MIN_ACCOUNTS

    def __post_init__(self) -> None:
        if self.window_s < 3600:
            raise ValueError("the typical-price window must be at least an hour")
        if self.min_requests < 1 or self.min_accounts < 2:
            raise ValueError("a typical price needs at least 1 request and 2 accounts")


@dataclass(frozen=True)
class Typical:
    """One (model, supplier)'s measured figure: ``share`` of the official price (exact, in
    (0, 1]), the coarse count of requests behind it, the window and when it was computed."""

    share: Fraction
    requests: int
    window_s: int
    as_of: int

    def public(self) -> dict[str, int]:
        """What the feed says about the sample (``price_measured``): never the share itself
        (the feed's figures are the share applied to the official rates)."""
        return {"requests": self.requests, "window_s": self.window_s, "as_of": self.as_of}


def weighted_median(by_account: Mapping[str, list[Fraction]]) -> Fraction | None:
    """The median of every share, each account's shares weighing 1 in all (each share
    ``1 / n`` of its account's). Of two middle values the higher. None when empty."""
    weighted = sorted(
        (s, Fraction(1, len(shares))) for shares in by_account.values() for s in shares
    )
    if not weighted:
        return None
    half = Fraction(len(by_account), 2)
    seen = Fraction(0)
    for share, weight in weighted:
        seen += weight
        if seen > half:
            return share
    return weighted[-1][0]


def _model_of(
    row: Mapping[str, Any], route_product: Mapping[str, str], products: set[str]
) -> str | None:
    product = row["product_id"]
    if product != AUTO_PRODUCT_ID:
        return product if product in products else None
    by_route = route_product.get(row["route_id"])
    if by_route is not None:
        return by_route
    slug = row["upstream_model"]
    return slug if slug in products else None


def _official(row: Mapping[str, Any]) -> int | None:
    """The official price of what the request used: the billing code's recorded cap, else
    (an older row without it, and no cache writes) the recorded list row times the usage."""
    if row["official_pico"] is not None:
        return int(row["official_pico"])
    if row["cache_write_tokens"]:
        return None
    return price(
        PriceRow(
            in_pico=row["retail_in_pico"],
            out_pico=row["retail_out_pico"],
            cached_in_pico=row["retail_cached_in_pico"],
        ),
        Usage(
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cached_tokens=row["cached_tokens"],
        ),
    )


def measure_typical(
    conn: sqlite3.Connection,
    *,
    now: float,
    thresholds: TypicalThresholds,
    route_product: Mapping[str, str],
    products: set[str],
) -> tuple[dict[tuple[str, str], Typical], list[str]]:
    """``({(model, supplier_id): Typical}, problems)`` for every pair past the thresholds."""
    end_ms = int(now * 1000)
    start_ms = end_ms - thresholds.window_s * 1000
    shares: dict[tuple[str, str], dict[str, list[Fraction]]] = {}
    outside = 0
    cur = conn.execute(_QUERY, (start_ms, end_ms, *COUNTED_POLICIES))
    names = [d[0] for d in cur.description]
    for raw in cur:
        row = dict(zip(names, raw, strict=True))
        model = _model_of(row, route_product, products)
        if model is None:
            continue
        official = _official(row)
        if not official:
            continue
        share = Fraction(int(row["bill_pico"]), official)
        if not 0 < share <= 1:
            outside += 1
            continue
        key = (model, str(row["supplier_id"]))
        shares.setdefault(key, {}).setdefault(str(row["principal_id"]), []).append(share)
    out: dict[tuple[str, str], Typical] = {}
    for key, by_account in sorted(shares.items()):
        n = sum(len(v) for v in by_account.values())
        if n < thresholds.min_requests or len(by_account) < thresholds.min_accounts:
            continue
        median = weighted_median(by_account)
        if median is None:
            continue
        out[key] = Typical(
            share=median, requests=at_least(n), window_s=thresholds.window_s, as_of=int(now)
        )
    problems = (
        [
            "Some charges in the typical-price window are above the official price of what "
            "was used; they are not counted (a pricing rule above list, or a journal row to "
            "check)."
        ]
        if outside
        else []
    )
    return out, problems


class TypicalPrices:
    """The serving process's cached figures, refreshed by a periodic job (``run_once``)
    from a read-only connection to the journal. ``get(model, supplier_id)`` is what
    ``/v1/prices`` reads; figures older than ``STALE_PASSES`` intervals are not served."""

    def __init__(
        self,
        journal_path: str,
        catalog: Any,
        thresholds: TypicalThresholds,
        *,
        interval_s: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.journal_path = journal_path
        self.thresholds = thresholds
        self.interval_s = float(interval_s)
        self._products = {p for p in catalog.products if p != AUTO_PRODUCT_ID}
        self._route_product = {r.route_id: r.product_id for r in catalog.routes}
        self._clock = clock
        self._figures: dict[tuple[str, str], Typical] = {}
        self._problems: list[str] = []
        self._failed: str | None = None

    def _compute(self) -> tuple[dict[tuple[str, str], Typical], list[str]]:
        conn = sqlite3.connect(readonly_uri(self.journal_path), uri=True, timeout=10.0)
        try:
            return measure_typical(
                conn,
                now=self._clock(),
                thresholds=self.thresholds,
                route_product=self._route_product,
                products=self._products,
            )
        finally:
            conn.close()

    async def run_once(self) -> None:
        try:
            self._figures, self._problems = await asyncio.to_thread(self._compute)
        except Exception as e:
            self._failed = type(e).__name__
            raise
        self._failed = None

    def get(self, model: str, supplier_id: str) -> Typical | None:
        figure = self._figures.get((model, supplier_id))
        if figure is None:
            return None
        if self._clock() - figure.as_of > STALE_PASSES * self.interval_s:
            return None  # too old to show: the passes are failing
        return figure

    def problems(self) -> list[str]:
        out = list(self._problems)
        if self._failed is not None:
            out.append(
                f"The typical prices could not be computed ({self._failed}); the last "
                f"figures are shown for at most {STALE_PASSES} intervals."
            )
        return out
