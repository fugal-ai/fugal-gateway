"""Served so far: a public total of the answers the gateway served and billed, and their
tokens (owner decision 2026-12-05, for the site's Home). Off unless FUGAL_GATEWAY_SERVED_S
is set.

The rule, from the request journal (``ledger/journal.py``), the record every charge is
settled from, never the web database::

    requests = count of rows SETTLED with bill_pico > 0
    tokens   = sum of input_tokens + output_tokens over those rows
    since    = the UTC date of the earliest of them (settled_at_ms)

So: answers a customer was charged for. Not counted: free-tier answers (billed 0), refused
requests (never journalled), failed or abandoned attempts, rows billing rejected, unbilled
attempts (a fallback's lost attempt, a model mismatch, a broken receipt, a relay cut),
route previews (never journalled), rows still waiting for billing. One answer is one row
(a fallback's failed attempt has its own unbilled row). Stake-tier and hotkey answers are
billed, so they count.

Refreshed by a periodic job on a read-only connection (one aggregate query, off the event
loop), never per request. The published figures only grow: a pass that reads less than
what was published (a replaced journal file) keeps the published figures and is a /health
problem. A restart recomputes from the journal, which keeps every settled row, so the total
survives it; the first start of a build with this on counts every settled row the journal
already holds (production's since the 2026-11-28 cutover). Aggregates only: no account,
supplier or model is in it. ``public()`` is None (the key is absent from ``/health``) until
a pass has worked, and when the last good pass is older than ``STALE_PASSES`` intervals.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from fugal_gateway.measured import readonly_uri

STALE_PASSES = 3


def two_significant(n: int) -> int:
    """``n`` rounded DOWN to two significant figures (123,456 -> 120,000; 87 -> 87)."""
    n = int(n)
    if n < 100:
        return max(n, 0)
    scale = 10 ** (len(str(n)) - 2)
    return n // scale * scale


QUERY = """
SELECT COUNT(*), COALESCE(SUM(input_tokens + output_tokens), 0), MIN(settled_at_ms)
FROM requests
WHERE state = 'settled' AND bill_pico > 0
"""


def count(conn: sqlite3.Connection) -> tuple[int, int, int | None]:
    """(requests, tokens, the earliest settled_at_ms) by the rule above."""
    requests, tokens, first = conn.execute(QUERY).fetchone()
    return int(requests or 0), int(tokens or 0), (int(first) if first is not None else None)


class ServedTotals:
    def __init__(
        self,
        journal_path: str,
        *,
        interval_s: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.journal_path = journal_path
        self.interval_s = float(interval_s)
        self._clock = clock
        self._figures: dict[str, Any] | None = None
        self._failed: str | None = None
        self._went_down = False

    def _compute(self) -> tuple[int, int, int | None]:
        conn = sqlite3.connect(readonly_uri(self.journal_path), uri=True, timeout=10.0)
        try:
            return count(conn)
        finally:
            conn.close()

    async def run_once(self) -> None:
        """One pass, at most once per ``interval_s`` (a call sooner keeps the published
        figures: they refresh no more often than the configured interval)."""
        if self._figures is not None and self._clock() - self._figures["as_of"] < self.interval_s:
            return
        try:
            requests, tokens, first = await asyncio.to_thread(self._compute)
        except Exception as e:
            self._failed = type(e).__name__
            raise
        self._failed = None
        now = self._clock()
        old = self._figures
        if old is not None and (requests < old["requests"] or tokens < old["tokens"]):
            # Never published smaller: keep the figures, say so.
            self._went_down = True
            self._figures = {**old, "as_of": int(now)}
            return
        self._went_down = False
        if requests == 0 or first is None:
            self._figures = None  # nothing served yet: absent, not zero
            return
        since = dt.datetime.fromtimestamp(first / 1000, tz=dt.UTC).date().isoformat()
        self._figures = {
            "tokens": tokens,
            "requests": requests,
            "since": since,
            "as_of": int(now),
        }

    def public(self) -> dict[str, Any] | None:
        """``served`` for the public ``/health``, or None (then absent). ``tokens`` and
        ``requests`` are rounded DOWN to two significant figures (2026-12-05, review
        finding G), so the public figure cannot be used as a traffic meter; the exact
        figures stay in the operator view (``exact``)."""
        figures = self.exact()
        if figures is None:
            return None
        return {
            **figures,
            "tokens": two_significant(figures["tokens"]),
            "requests": two_significant(figures["requests"]),
        }

    def exact(self) -> dict[str, Any] | None:
        """The figures as computed, or None (none yet, or stale)."""
        figures = self._figures
        if figures is None:
            return None
        if self._clock() - figures["as_of"] > STALE_PASSES * self.interval_s:
            return None
        return dict(figures)

    def problems(self) -> list[str]:
        out = []
        if self._failed is not None:
            out.append(
                f"The served totals could not be computed ({self._failed}); the last figures "
                f"are shown for at most {STALE_PASSES} intervals."
            )
        if self._went_down:
            out.append(
                "The served totals read from the journal are lower than those published (a "
                "replaced journal file?): the published figures are kept."
            )
        return out
