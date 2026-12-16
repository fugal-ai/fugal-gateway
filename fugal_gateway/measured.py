"""Measured prices: what customers actually paid, against the model maker's list price.

Owner decision 2026-12-04: the Fugal price and saving shown on the site come from what
customers actually paid; until a model has enough requests, the site shows the supplier's
highest current offer, marked "est." (the price objects of ``/v1/prices``).

Source of truth: the gateway's own request journal (``ledger/journal.py``), the record every
charge is settled from. No web database is read. Per model, over a recent window, counting
each paying account's requests::

    paid_a     = sum of bill_pico                       (the charge, exactly as billed)
    official_a = sum of price(list row on the row, the same usage)
    capped at c: an account with official_a > c keeps c and paid_a * c / official_a,
      where c is the level at which no account is more than 1/min_accounts of the total
    ratio = sum(paid) / sum(official), over the capped accounts   (saving = 1 - ratio)

``price`` is ``contracts.money.price``, the function that bills. The list row is the one
the journal recorded with the row (``retail_*``): for a named model the catalog's list row
in force then; for a ``fugal/auto`` answer the router entry's menu price, the list price the
router scores on. The ratio is dollar-weighted (sums over sums), so the token mix needs no
assumption.

Like for like on cache: a row that used cached tokens counts only when its list row has a
cached rate. Most list rows have none (the maker's cache discount is not recorded), and
pricing those tokens at the full list input rate would turn the maker's own cache discount
into a Fugal "saving". Such rows are left out of both sums. No cached rate is invented.

A ``fugal/auto`` answer counts under the model that answered: the catalog product of the
route that served it, or for the pinned OpenRouter call its model slug (OpenRouter slugs are
the catalog's product ids). A row that maps to neither is left out: today that is a router
pick served by a miner route (``miner:...``), and no miner serves at launch.

Counted: settled rows of PAID requests (``pay_tier = 'paid'``) from accounts that had bought
credit when the request was admitted (``purchased_ever = 1``: the journal records
``account_state.purchased_ever`` at open; a hotkey account's gamma credit is always bought)
under any preset but Direct only (``principal_tier = 'all'``: the figure belongs to the
Best price tab and is labelled ``scope: all_presets_except_direct``), billed above zero by
the market rule (``market`` or ``market_capped``, both never above list), fully collected
(``collected_micro = bill_micro``), with a list row. Left out: the free tier and the stake
allowance (not money a customer paid), requests from an account whose credit was only ever
the one-time starter credit (``purchased_ever = 0``: Fugal's gift; five new accounts at $1
each must not publish a figure), rows whose buyer is unknown (``purchased_ever`` NULL:
written by an older build, or read from a web database without the column, so nothing is
published until it returns it, the safe side), Direct-only requests, rows open, abandoned
or rejected by billing, rows not fully collected, ``legacy_margin`` (cost x 1.4, not capped
at list: cutover-day pricing), and every special policy (``model_mismatch``,
``receipt_rejected``, ``not_delivered``, ``unpriced``, ``stream_cut``, ``relay_cut``,
``supplier_reported_nothing_used``, ``supplier_zero_with_content``). There are no refunds
in the gateway; one made in the web database would not be seen here.

Invariant: a published ratio is in (0, 1]. Anything else is not published and is a
``/health`` problem (``problems``).

Privacy: aggregates only. A model's figure is published only with at least
``min_requests`` requests, ``min_accounts`` distinct paying accounts (``principal_id``: the
Supabase user, the same for a browser session and an API key, or the hotkey of a wallet
account) and ``min_official_pico`` of capped list value. With the cap, no account is more
than ``1/min_accounts`` of a figure, so one customer can neither set it nor be read from it.
``requests`` is published as the largest step of 1, 2, 5, 10, 20, 50, 100, 200, 500, ... the
count reaches ("at least"); the ratio to three decimals.

Cost: one indexed query per interval (``requests_settled_at``, a partial index created by
the journal on open), over the window only, in a thread of the serving process, on a
read-only connection; ``/v1/prices`` reads the cached result. A failed pass keeps the last
figures for up to ``STALE_PASSES`` intervals and is a ``/health`` problem.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from fractions import Fraction
from typing import Any
from urllib.parse import quote

from fugal_gateway.billing.pricing import POLICY_MARKET_CAPPED, Policy
from fugal_gateway.contracts.money import PriceRow, Usage, price
from fugal_gateway.contracts.types import AUTO_PRODUCT_ID

DEFAULT_WINDOW_S = 7 * 24 * 3600
DEFAULT_MIN_REQUESTS = 50
DEFAULT_MIN_ACCOUNTS = 5
DEFAULT_MIN_OFFICIAL_PICO = 5 * 10**12  # $5 of capped list value
STALE_PASSES = 3  # figures older than this many intervals are not published
SCOPE = "all_presets_except_direct"
COUNTED_POLICIES = (Policy.MARKET.value, POLICY_MARKET_CAPPED)

_QUERY = f"""
SELECT principal_id, product_id, route_id, upstream_model, bill_pico,
       retail_in_pico, retail_out_pico, retail_cached_in_pico,
       input_tokens, output_tokens, cached_tokens
FROM requests
WHERE state = 'settled' AND settled_at_ms >= ? AND settled_at_ms <= ?
  AND pay_tier = 'paid' AND purchased_ever = 1 AND principal_tier = 'all' AND bill_pico > 0
  AND pricing_policy IN ({",".join("?" * len(COUNTED_POLICIES))})
  AND collected_micro = bill_micro
  AND retail_in_pico IS NOT NULL AND retail_out_pico IS NOT NULL
  AND (cached_tokens = 0 OR retail_cached_in_pico IS NOT NULL)
"""


@dataclass(frozen=True)
class Thresholds:
    window_s: int = DEFAULT_WINDOW_S
    min_requests: int = DEFAULT_MIN_REQUESTS
    min_accounts: int = DEFAULT_MIN_ACCOUNTS
    min_official_pico: int = DEFAULT_MIN_OFFICIAL_PICO

    def __post_init__(self) -> None:
        if self.window_s < 3600:
            raise ValueError("the measured window must be at least an hour")
        if self.min_requests < 1 or self.min_accounts < 2 or self.min_official_pico < 1:
            raise ValueError(
                "a measured figure needs at least 1 request, 2 accounts and some list value"
            )


@dataclass
class _Sums:
    requests: int = 0
    by_account: dict[str, list[int]] = field(default_factory=dict)  # id -> [paid, official]


def model_of(
    row: Mapping[str, Any], route_product: Mapping[str, str], products: set[str]
) -> str | None:
    """The catalog product a row counts under: its own for a named model; for a router
    answer the product of the catalog route that served it, else its model slug; None when
    neither is a catalog product (a miner route serving a router pick)."""
    product = row["product_id"]
    if product != AUTO_PRODUCT_ID:
        return product if product in products else None
    by_route = route_product.get(row["route_id"])
    if by_route is not None:
        return by_route
    slug = row["upstream_model"]
    return slug if slug in products else None


def at_least(n: int) -> int:
    """The largest of 1, 2, 5, 10, 20, 50, 100, 200, 500, ... that ``n`` reaches (0 for 0):
    two publications differ by a whole step or not at all."""
    best, step = 0, 1
    while step <= n:
        best = step
        step = step * 5 // 2 if str(step)[0] == "2" else step * 2
    return best


def cap_level(officials: list[int], k: int) -> Fraction | None:
    """The level ``c`` at which no account holds more than ``1/k`` of the capped total
    (``sum(min(o, c)) = k * c``), or None when no account is above that share already.
    Needs at least ``k`` accounts."""
    vals = sorted(officials)
    total = sum(vals)
    if not vals or max(vals) * k <= total:
        return None
    below = 0
    n = len(vals)
    for i, v in enumerate(vals):  # accounts i.. are capped; 0..i-1 are below c
        capped = n - i
        if k > capped:
            c = Fraction(below, k - capped)
            if (i == 0 or c >= vals[i - 1]) and c <= v:
                return c
        below += v
    return None


def measure(
    conn: sqlite3.Connection,
    *,
    now: float,
    thresholds: Thresholds,
    route_product: Mapping[str, str],
    products: set[str],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """``({model: figure}, problems)``: a figure per catalog product past every threshold,
    ``{"ratio", "requests", "scope", "window_s", "as_of"}``; a model whose ratio breaks the
    (0, 1] invariant is left out and named in ``problems``."""
    end_ms = int(now * 1000)
    start_ms = end_ms - thresholds.window_s * 1000
    sums: dict[str, _Sums] = {}
    cur = conn.execute(_QUERY, (start_ms, end_ms, *COUNTED_POLICIES))
    names = [d[0] for d in cur.description]
    for raw in cur:
        row = dict(zip(names, raw, strict=True))
        model = model_of(row, route_product, products)
        if model is None:
            continue
        list_row = PriceRow(
            in_pico=row["retail_in_pico"],
            out_pico=row["retail_out_pico"],
            cached_in_pico=row["retail_cached_in_pico"],
        )
        usage = Usage(
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cached_tokens=row["cached_tokens"],
        )
        s = sums.setdefault(model, _Sums())
        acct = s.by_account.setdefault(str(row["principal_id"]), [0, 0])
        acct[0] += row["bill_pico"]
        acct[1] += price(list_row, usage)
        s.requests += 1
    figures: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    k = thresholds.min_accounts
    for model, s in sorted(sums.items()):
        if s.requests < thresholds.min_requests or len(s.by_account) < k:
            continue
        c = cap_level([o for _, o in s.by_account.values()], k)
        paid = official = Fraction(0)
        for p, o in s.by_account.values():
            if o == 0:
                continue
            keep = Fraction(1) if c is None or o <= c else c / o
            paid += p * keep
            official += o * keep
        if official < thresholds.min_official_pico:
            continue
        exact = paid / official
        if not 0 < exact <= 1:
            problems.append(
                f"The measured price of {model} is outside (0, 1] of list; it is not published "
                "(a pricing rule above list, or a journal row to check)."
            )
            continue
        ratio = (Decimal(exact.numerator) / Decimal(exact.denominator)).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_EVEN
        )
        figures[model] = {
            "ratio": float(max(ratio, Decimal("0.001"))),
            "requests": at_least(s.requests),
            "scope": SCOPE,
            "window_s": thresholds.window_s,
            "as_of": int(now),
        }
    return figures, problems


def readonly_uri(path: str) -> str:
    """The SQLite URI of ``path`` opened read-only; ``?``, ``#`` and ``%`` in the path are
    escaped so they cannot be read as URI syntax."""
    return "file:" + quote(os.path.abspath(path), safe="/") + "?mode=ro"


class MeasuredPrices:
    """The serving process's cached figures, refreshed by a periodic job (``run_once``)
    from a read-only connection to the journal. ``get(model)`` is what ``/v1/prices``
    reads; figures older than ``STALE_PASSES`` intervals are not served. A failed pass is
    raised (the job runner logs it once) and kept for ``problems``."""

    def __init__(
        self,
        journal_path: str,
        catalog: Any,
        thresholds: Thresholds,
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
        self._figures: dict[str, dict[str, Any]] = {}
        self._problems: list[str] = []
        self._failed: str | None = None  # the last pass's exception class, None when it worked

    def _compute(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        conn = sqlite3.connect(readonly_uri(self.journal_path), uri=True, timeout=10.0)
        try:
            return measure(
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

    def get(self, model: str) -> dict[str, Any] | None:
        figure = self._figures.get(model)
        if figure is None:
            return None
        if self._clock() - figure["as_of"] > STALE_PASSES * self.interval_s:
            return None  # too old to show: the passes are failing
        return dict(figure)

    def problems(self) -> list[str]:
        out = list(self._problems)
        if self._failed is not None:
            out.append(
                f"The measured prices could not be computed ({self._failed}); the last "
                f"figures are shown for at most {STALE_PASSES} intervals."
            )
        return out
