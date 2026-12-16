"""The daily subsidy allowance (owner approval, 2026-12-15).

A catalog route flagged ``subsidized`` (``catalog.products``: priced, above its product's
retail row on some rate, with a ``subsidy_note``) costs the house more than the buyer is
billed: the market policy caps the bill at the official price (retail), and the house pays
the rest. That difference, cost minus charge, is the **subsidy**. It is bounded per UTC day
by ``FUGAL_GATEWAY_SUBSIDY_DAILY_USD`` (``GatewayConfig.subsidy_daily_pico``; default 0: a
subsidized route is never offered):

- **Reserve.** Before a request is sent to a subsidized route, its worst-case subsidy
  (``subsidy_bound``: every reserved input token at the largest per-token gap between the
  route's row and retail, every output token at the output gap) is reserved against what is
  left of the day's allowance. If it does not fit, the subsidized routes are dropped from
  the request; a product served only by them is refused ``503 product_paused``.
- **Record.** Each decided attempt on a subsidized route adds its real subsidy (cost minus
  the charge the pricing computed, never negative) to the day, durably (journal table
  ``subsidies``), so a restart does not reset the day; the reservation is released once the
  request's accounts are written.
- **Pause.** Once what was spent plus what is reserved reaches the allowance, selection
  stops offering subsidized routes (``DefaultSelector.refusal``) until 00:00 UTC, so the
  public feed shows the product with no supplier and ``paused``.

What can pass the allowance: only an attempt whose real usage exceeds its reservation (a
second subsidized attempt of the same request after a first that was billed, which the
relay's fallback rules make rare; or an upstream that generates past ``max_tokens``, as
Venice's E2EE models do: the answer is cut and billed at ``max_tokens``, and what the
supplier generated beyond it is subsidy). It is recorded all the same, never hidden.

Integers only; picodollars throughout.
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from fugal_gateway.contracts.money import PriceRow, Usage

log = logging.getLogger(__name__)

PAUSED_CODE = "product_paused"
PAUSED_REASON = "daily_subsidy_allowance_used"


def subsidy_bound(row: PriceRow, retail: PriceRow, usage: Usage) -> int:
    """An upper bound, in picodollars, of what a request of at most ``usage`` on a route
    priced at ``row`` can cost the house above its bill, when the bill is capped at the
    official price of ``retail`` (``billing.pricing.official_price``). Every input token is
    counted at the largest gap any input class can have (uncached, cache read, cache write,
    and a write priced as plain input when the buyer did not ask for it), every output token
    at the output gap. 0 when the route is not above retail."""
    r = retail.for_input(usage.input_tokens)
    per_in = max(
        0,
        row.in_pico - r.in_pico,
        row.cached_rate - r.cached_rate,
        row.write_rate - r.in_pico,
        row.write_1h_rate - r.in_pico,
    )
    per_out = max(0, row.out_pico - r.out_pico)
    return usage.input_tokens * per_in + usage.output_tokens * per_out


def utc_day(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%d")


def next_midnight(t: float) -> int:
    """Unix seconds of the next 00:00 UTC after ``t``."""
    day = dt.datetime.fromtimestamp(t, dt.UTC).date() + dt.timedelta(days=1)
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp())


def day_start_ms(t: float) -> int:
    return (next_midnight(t) - 86_400) * 1000


class SubsidyBudget:
    """The day's subsidy allowance: what is spent (from the journal, then kept here), what
    in-flight requests hold, and whether subsidized routes are open. One per serving
    process (the gateway runs one worker: ``cli.serve``)."""

    def __init__(
        self,
        daily_pico: int,
        *,
        journal: Any = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        if isinstance(daily_pico, bool) or not isinstance(daily_pico, int) or daily_pico < 0:
            raise ValueError("daily_pico must be a non-negative integer")
        self.daily_pico = daily_pico
        self._journal = journal
        self._now = now
        self._lock = threading.Lock()
        self._day = ""
        self._spent = 0
        self._loaded = False  # today's spend read from the journal
        self._unreadable = False
        self._held: dict[str, int] = {}

    def attach(self, journal: Any) -> None:
        """The journal today's spend is read from and written to (set once it is open)."""
        self._journal = journal

    @property
    def journal(self) -> Any:
        return self._journal

    # ---- the day

    def _roll(self) -> None:
        """Called under the lock: a new UTC day starts from zero (re-read from the journal).
        Reservations of requests still in flight are kept: they are real exposure."""
        day = utc_day(self._now())
        if day != self._day:
            self._day, self._spent, self._loaded, self._unreadable = day, 0, False, False

    def load(self) -> None:
        """Read today's recorded subsidies from the journal (blocking: run it off the loop).
        A journal that cannot be read closes the subsidized routes until a read succeeds."""
        with self._lock:
            self._roll()
            if self._loaded:
                return
            day = self._day
        read = getattr(self._journal, "subsidy_since", None)
        total = 0
        ok = True
        if callable(read):
            try:
                total = int(read(day_start_ms(self._now())))
            except Exception as e:  # never str(e)
                log.error("subsidy: today's spend unreadable (%s); routes closed", type(e).__name__)
                ok = False
        with self._lock:
            self._roll()
            if self._day != day or self._loaded:
                return
            if ok:
                # Anything recorded here since the read started is already in the journal.
                self._spent = max(self._spent, total)
                self._loaded, self._unreadable = True, False
            else:
                self._unreadable = True

    @property
    def loaded(self) -> bool:
        with self._lock:
            self._roll()
            return self._loaded

    # ---- the rule

    def is_open(self) -> bool:
        """Whether subsidized routes may be offered now: an allowance is set, today's
        spend could be read, and spend plus reservations is below it."""
        with self._lock:
            self._roll()
            if self.daily_pico <= 0 or self._unreadable:
                return False
            return self._spent + sum(self._held.values()) < self.daily_pico

    def reserve(self, request_id: str, pico: int) -> bool:
        """Hold ``pico`` of today's allowance for ``request_id``; False (nothing held) when
        it does not fit, the allowance is 0, or today's spend is not known."""
        pico = max(0, int(pico))
        with self._lock:
            self._roll()
            if self.daily_pico <= 0 or not self._loaded or self._unreadable:
                return False
            if self._spent + sum(self._held.values()) + pico > self.daily_pico:
                return False
            self._held[request_id] = self._held.get(request_id, 0) + pico
            return True

    def release(self, request_id: str) -> None:
        with self._lock:
            self._held.pop(request_id, None)

    def record(self, pico: int) -> None:
        """Add a real subsidy to today (the caller writes it to the journal)."""
        if pico <= 0:
            return
        with self._lock:
            self._roll()
            self._spent += int(pico)

    # ---- views

    def resets_at(self) -> int:
        return next_midnight(self._now())

    def spent_today_pico(self) -> int:
        with self._lock:
            self._roll()
            return self._spent

    def held_pico(self) -> int:
        with self._lock:
            return sum(self._held.values())

    def health(self) -> dict[str, Any]:
        """For the operator /health: integers, no ids."""
        with self._lock:
            self._roll()
            held = sum(self._held.values())
            return {
                "daily_pico": self.daily_pico,
                "spent_today_pico": self._spent,
                "held_pico": held,
                "in_flight": len(self._held),
                "open": self.daily_pico > 0
                and not self._unreadable
                and self._spent + held < self.daily_pico,
                "known": self._loaded,
                "resets_at": next_midnight(self._now()),
            }
