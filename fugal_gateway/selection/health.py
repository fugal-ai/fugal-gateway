"""In-memory route health: a failure circuit, a saturation mark and conversation affinity.

One registry per gateway process. Nothing here is durable and nothing here is money:
losing it on restart only means every route starts healthy and conversations may move.

- **Circuit.** ``failure_threshold`` failures in a row open a route's circuit; the selector
  then drops the route. After ``cooldown_s`` the circuit is half-open: the route is offered
  again, one more failure reopens it at once, one success closes it.
- **Saturation.** A rate-limited route is not broken, only busy. It stays selectable but
  the selector sorts it last until the mark expires.
- **Supplier circuit.** The same rule one level up, for gateway-side suppliers:
  ``supplier_failure_threshold`` failures in a row on ANY of a supplier's routes (no
  success on any of them in between) open the supplier's circuit, and the selector skips
  every route of that supplier, for every model, until ``cooldown_s`` has passed (then
  half-open, as for a route). A supplier with no key (``mark_supplier_down``) opens at
  once. So one failing supplier cannot make every request for each model it offers wait
  through its retries first. The caller decides which suppliers it marks (not miners: one
  relay's fault is that worker's, and not the pinned aggregator: the router's pinned call
  never moves).
- **Affinity.** ``affinity_key -> route_id``, so a conversation stays on one supplier (its
  prompt cache is there). A mapping unused for ``affinity_ttl_s`` is forgotten.

The clock is injectable so tests do not sleep.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"

# An upstream's Retry-After is advice, not an order: one absurd value must not park a
# route at the back of the queue for a day.
MAX_SATURATION_S = 300.0


class Health(Protocol):
    """The slice of the registry the selector reads."""

    def healthy(self, route_id: str) -> bool: ...

    def saturated(self, route_id: str) -> bool: ...

    def affinity(self, key: str) -> str | None: ...


@dataclass
class _Route:
    failures: int = 0  # consecutive failures since the last success
    opened_at: float | None = None  # when the circuit last opened; None while closed
    saturated_until: float = 0.0


class HealthRegistry:
    """Thread-safe; every method is O(1) apart from affinity eviction."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        failure_threshold: int = 3,
        supplier_failure_threshold: int = 5,
        cooldown_s: float = 30.0,
        saturation_s: float = 20.0,
        affinity_ttl_s: float = 3600.0,
        max_affinity: int = 65536,
    ) -> None:
        if failure_threshold < 1 or supplier_failure_threshold < 1:
            raise ValueError("failure thresholds must be at least 1")
        if cooldown_s < 0 or saturation_s < 0 or affinity_ttl_s <= 0 or max_affinity < 1:
            raise ValueError("health timings must not be negative")
        self._clock = clock
        self._threshold = failure_threshold
        self._cooldown = float(cooldown_s)
        self._saturation = float(saturation_s)
        self._ttl = float(affinity_ttl_s)
        self._max_affinity = max_affinity
        self._supplier_threshold = supplier_failure_threshold
        self._routes: dict[str, _Route] = {}
        self._suppliers: dict[str, _Route] = {}
        # key -> (route_id, last used); oldest first, so eviction pops from the front.
        self._affinity: OrderedDict[str, tuple[str, float]] = OrderedDict()
        # key -> the share of the conversation's last answer's input that was read from a
        # prompt cache, in basis points (2026-12-13): how warm its route is, for ordering.
        self._warmth: dict[str, int] = {}
        # route -> its time to first text, a moving average in milliseconds (2026-12-13):
        # a route far slower than the others is ordered behind them.
        self._speed: dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ marks

    def mark_success(
        self,
        route_id: str,
        *,
        affinity_key: str | None = None,
        cached_bp: int | None = None,
    ) -> None:
        """The route answered. Closes its circuit, clears saturation, and (when a key is
        given) binds the conversation to it; ``cached_bp`` is the share of that answer's
        input read from a prompt cache (0..10000), kept as the route's warmth for it."""
        with self._lock:
            r = self._routes.get(route_id)
            if r is not None:
                r.failures, r.opened_at, r.saturated_until = 0, None, 0.0
            if affinity_key is not None:
                self._bind(affinity_key, route_id)
                if cached_bp is not None:
                    self._warmth[affinity_key] = max(0, min(10_000, int(cached_bp)))

    def mark_failure(self, route_id: str) -> None:
        """The route failed (transport error, 5xx, wrong model echoed). A rate limit is
        not a failure: use ``mark_saturated``."""
        with self._lock:
            now = self._clock()
            r = self._routes.setdefault(route_id, _Route())
            r.failures += 1
            if r.opened_at is not None or r.failures >= self._threshold:
                # Opening, or failing the half-open probe: the cooldown starts again.
                r.opened_at = now

    def mark_down(self, route_id: str) -> None:
        """The route cannot be reached at all (its relay refused or did not take the
        connection). Opens the circuit at once instead of after ``failure_threshold``
        failures; after ``cooldown_s`` it is half-open like any other open circuit."""
        with self._lock:
            r = self._routes.setdefault(route_id, _Route())
            r.failures = max(r.failures + 1, self._threshold)
            r.opened_at = self._clock()

    def mark_saturated(self, route_id: str, retry_after_s: float | None = None) -> None:
        """The route said "slow down" (429). ``retry_after_s`` is the upstream's hint."""
        hold = self._saturation if retry_after_s is None else float(retry_after_s)
        hold = min(max(hold, 0.0), MAX_SATURATION_S)
        with self._lock:
            r = self._routes.setdefault(route_id, _Route())
            r.saturated_until = max(r.saturated_until, self._clock() + hold)

    def mark_supplier_success(self, supplier_id: str) -> None:
        """One of the supplier's routes answered: its supplier circuit closes."""
        with self._lock:
            r = self._suppliers.get(supplier_id)
            if r is not None:
                r.failures, r.opened_at = 0, None

    def mark_supplier_failure(self, supplier_id: str) -> None:
        """One of the supplier's routes failed (the same failures a route counts)."""
        with self._lock:
            r = self._suppliers.setdefault(supplier_id, _Route())
            r.failures += 1
            if r.opened_at is not None or r.failures >= self._supplier_threshold:
                r.opened_at = self._clock()

    def mark_supplier_down(self, supplier_id: str) -> None:
        """The supplier cannot serve anything (no key configured): open at once."""
        with self._lock:
            r = self._suppliers.setdefault(supplier_id, _Route())
            r.failures = max(r.failures + 1, self._supplier_threshold)
            r.opened_at = self._clock()

    def supplier_healthy(self, supplier_id: str) -> bool:
        """False only while the supplier's circuit is open."""
        with self._lock:
            return self._open_state(self._suppliers.get(supplier_id), self._clock()) != OPEN

    # ------------------------------------------------------------------ reads

    def state(self, route_id: str) -> str:
        with self._lock:
            return self._state(route_id, self._clock())

    def healthy(self, route_id: str) -> bool:
        """False only while the circuit is open. Half-open counts as healthy: that is how
        a recovered route gets its probe."""
        return self.state(route_id) != OPEN

    def saturated(self, route_id: str) -> bool:
        with self._lock:
            r = self._routes.get(route_id)
            return r is not None and self._clock() < r.saturated_until

    def marks(self) -> dict[str, list[str]]:
        """Route ids whose circuit is open now, and route ids saturated now."""
        with self._lock:
            now = self._clock()
            return {
                "open": sorted(r for r in self._routes if self._state(r, now) == OPEN),
                "saturated": sorted(r for r, v in self._routes.items() if now < v.saturated_until),
                "suppliers_open": sorted(
                    s for s, v in self._suppliers.items() if self._open_state(v, now) == OPEN
                ),
            }

    def _state(self, route_id: str, now: float) -> str:
        return self._open_state(self._routes.get(route_id), now)

    def _open_state(self, r: _Route | None, now: float) -> str:
        if r is None or r.opened_at is None:
            return CLOSED
        return OPEN if now - r.opened_at < self._cooldown else HALF_OPEN

    # ------------------------------------------------------------------ affinity

    def affinity(self, key: str) -> str | None:
        """The route this conversation last used, or None. A hit counts as use and
        restarts the idle timer."""
        with self._lock:
            hit = self._affinity.get(key)
            if hit is None:
                return None
            route_id, last = hit
            now = self._clock()
            if now - last >= self._ttl:
                del self._affinity[key]
                self._warmth.pop(key, None)
                return None
            self._bind(key, route_id, now)
            return route_id

    def set_affinity(self, key: str, route_id: str) -> None:
        with self._lock:
            self._bind(key, route_id)

    def forget_affinity(self, key: str) -> None:
        with self._lock:
            self._affinity.pop(key, None)
            self._warmth.pop(key, None)

    def note_speed(self, route_id: str, ttft_ms: int) -> None:
        """One answer's time to first text on ``route_id``; kept as a moving average
        (each new sample a fifth of it). Bounded: at most ``max_affinity`` routes."""
        with self._lock:
            old = self._speed.get(route_id)
            value = float(max(0, int(ttft_ms)))
            self._speed[route_id] = value if old is None else old + (value - old) / 5.0
            if len(self._speed) > self._max_affinity:
                self._speed.pop(next(iter(self._speed)))

    def speed(self, route_id: str) -> float | None:
        """The route's average time to first text in milliseconds, or None if unmeasured."""
        with self._lock:
            return self._speed.get(route_id)

    def warmth(self, key: str) -> int | None:
        """The share (basis points) of this conversation's last answer's input that its
        route read from a prompt cache, or None when unknown or the binding has lapsed.
        Does not count as use."""
        with self._lock:
            hit = self._affinity.get(key)
            if hit is None or self._clock() - hit[1] >= self._ttl:
                return None
            return self._warmth.get(key)

    def _bind(self, key: str, route_id: str, now: float | None = None) -> None:
        self._affinity[key] = (route_id, self._clock() if now is None else now)
        self._affinity.move_to_end(key)
        # Keys come from buyers; the map is bounded so they cannot grow it without limit.
        while len(self._affinity) > self._max_affinity:
            old, _ = self._affinity.popitem(last=False)
            self._warmth.pop(old, None)
