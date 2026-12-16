"""Uptime per model: the public share of requests answered, over the last 7 days.

Owner decision 2026-12-06 (additive, public, read-only; ``GET /v1/prices``, per model
``uptime``). Source: the gateway's own request journal, table ``request_outcomes``: one row
per buyer request that reached a supplier, written when the request ends
(``handlers.run.uptime_outcome``, ``Run._note_outcome``)::

    uptime = answered / (answered + failed)    over requests that ENDED in the window

- **Counted** (the denominator): requests admitted to a supplier, i.e. at least one
  supplier call was made (a journal row opened).
- **Answered**: the answer was sent to the buyer (200), after any fallback.
- **Failed**: the buyer saw an error after every fallback was tried: a supplier error or a
  stream it broke, a timeout, no route left, or the gateway's own error while serving. A
  supplier that failed and was replaced by a fallback that answered is NOT a failure.
- **Not counted**: refusals (400, 402, 429, ...: never admitted, or refused upstream as the
  buyer's request), the buyer's own disconnects before the answer was delivered (whatever
  the supplier did after, an answer finished for nobody included), a run cancelled by a
  shutdown.

A ``fugal/auto`` answer counts under the model its last attempt called. The window is the
last ``WINDOW_S`` (7 days); ``since`` is its start, or the first recorded outcome if that is
later (the table began recording then), so a young window says so. A model's figure is
published only when its window holds at least ``min_requests`` counted requests
(``FUGAL_GATEWAY_UPTIME_MIN_REQUESTS``, default ``DEFAULT_MIN_REQUESTS`` = 100: one failure
then moves the figure by at most one percentage point; below that a single bad minute would
swing it, so a thin sample is never shown).

Published: ``{"ratio", "requests", "window_s", "since", "as_of"}``. ``ratio`` rounded DOWN
to three decimals (never shown higher than measured); ``requests`` rounded down to two
significant figures (``served.two_significant``), an "at least". Aggregates per model only:
no account, key, supplier, route, cost or per-supplier failure is read or published (the
table holds none).

Cost: one aggregate query per interval (``FUGAL_GATEWAY_UPTIME_S``, off at 0; 300 suggested)
over the window only (indexed on ``at_ms``), in a thread, on a read-only connection;
``/v1/prices`` reads the cached result. Figures older than ``STALE_PASSES`` intervals are not
served; a failed pass is an operator ``/health`` problem.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from fugal_gateway.measured import readonly_uri
from fugal_gateway.served import two_significant

WINDOW_S = 7 * 24 * 3600
DEFAULT_MIN_REQUESTS = 100
MIN_MIN_REQUESTS = 20
STALE_PASSES = 3
PUBLIC_KEYS = ("ratio", "requests", "window_s", "since", "as_of")

_QUERY = """
SELECT model, COUNT(*), SUM(answered)
FROM request_outcomes
WHERE at_ms >= ? AND at_ms <= ?
GROUP BY model
"""
_FIRST = "SELECT MIN(at_ms) FROM request_outcomes"


def ratio_down(answered: int, total: int) -> float:
    """``answered / total`` rounded DOWN to three decimals."""
    return (answered * 1000 // total) / 1000


def compute(
    conn: sqlite3.Connection,
    *,
    now: float,
    min_requests: int,
    products: set[str],
    window_s: int = WINDOW_S,
) -> dict[str, dict[str, Any]]:
    """``{model: figure}`` for every catalog model whose window holds at least
    ``min_requests`` counted requests."""
    has = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'request_outcomes'"
    ).fetchone()
    if has is None:  # a journal written by older code: nothing recorded yet
        return {}
    end_ms = int(now * 1000)
    start_ms = end_ms - window_s * 1000
    first = conn.execute(_FIRST).fetchone()[0]
    since = max(start_ms, int(first)) // 1000 if first is not None else start_ms // 1000
    out: dict[str, dict[str, Any]] = {}
    for model, total, answered in conn.execute(_QUERY, (start_ms, end_ms)):
        total, answered = int(total or 0), int(answered or 0)
        if model not in products or total < min_requests or total <= 0:
            continue
        out[model] = {
            "ratio": ratio_down(answered, total),
            "requests": two_significant(total),
            "window_s": window_s,
            "since": since,
            "as_of": int(now),
        }
    return out


class ModelUptime:
    """The serving process's cached figures, refreshed by a periodic job (``run_once``)
    from a read-only connection to the journal. ``get(model)`` is what ``/v1/prices``
    reads."""

    def __init__(
        self,
        journal_path: str,
        catalog: Any,
        *,
        interval_s: float,
        min_requests: int = DEFAULT_MIN_REQUESTS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if min_requests < MIN_MIN_REQUESTS:
            raise ValueError(f"the uptime needs at least {MIN_MIN_REQUESTS} requests a model")
        self.journal_path = journal_path
        self.interval_s = float(interval_s)
        self.min_requests = int(min_requests)
        self._products = {p for p in catalog.products if p != "fugal/auto"}
        self._clock = clock
        self._figures: dict[str, dict[str, Any]] = {}
        self._failed: str | None = None

    def _compute(self) -> dict[str, dict[str, Any]]:
        conn = sqlite3.connect(readonly_uri(self.journal_path), uri=True, timeout=10.0)
        try:
            return compute(
                conn, now=self._clock(), min_requests=self.min_requests, products=self._products
            )
        finally:
            conn.close()

    async def run_once(self) -> None:
        try:
            self._figures = await asyncio.to_thread(self._compute)
        except Exception as e:
            self._failed = type(e).__name__
            raise
        self._failed = None

    def get(self, model: Any) -> dict[str, Any] | None:
        figure = self._figures.get(model)
        if figure is None:
            return None
        if self._clock() - figure["as_of"] > STALE_PASSES * self.interval_s:
            return None  # too old to show: the passes are failing
        return {k: figure[k] for k in PUBLIC_KEYS}

    def problems(self) -> list[str]:
        if self._failed is None:
            return []
        return [
            f"The uptime per model could not be computed ({self._failed}); the last figures "
            f"are shown for at most {STALE_PASSES} intervals."
        ]
