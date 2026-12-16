"""What the gateway last heard from a supplier, for ``/health`` and for the operator's log.

On 2026-11-28 the production OpenRouter key turned out to be revoked: every answer failed
(cleanly: a 503, nothing charged) and nothing told anyone. ``SupplierStatus`` is the
missing signal. Each HTTP adapter (``suppliers/base.py``) records, per call, either a
success (the upstream accepted the call) or a failure and its class; the pinned supplier
also records a periodic check of its key against a free endpoint (``key_check``), so a
dead key shows even when nobody is asking anything.

Failure classes (what an operator does about each one):

- ``auth_refused``: 401. The key is wrong, revoked or disabled. Replace it.
- ``out_of_credit``: 402. The account or key has run out of credit. Top it up.
- ``forbidden``: 403. A permission or guardrail refusal. OpenRouter also answers 403 when
  a buyer's prompt is flagged by moderation, so a 403 is shown but never counted toward a
  problem: it says as much about one buyer's prompt as about the supplier.
- ``rate_limited``: 429.
- ``unreachable``: no connection, or no answer before the timeout.
- ``upstream_error``: any other 5xx (and 408, 409) after the adapter's own retries.
- ``key_not_set``: the key variable is empty in the process's environment.

A buyer's request being refused (400, 404, 413, 422) says nothing about the supplier and
is not recorded. Nothing here holds or logs any part of a key: only the NAME of the
variable that holds it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger("fugal_gateway.suppliers")

AUTH_REFUSED = "auth_refused"
OUT_OF_CREDIT = "out_of_credit"
FORBIDDEN = "forbidden"
RATE_LIMITED = "rate_limited"
UNREACHABLE = "unreachable"
UPSTREAM_ERROR = "upstream_error"
KEY_NOT_SET = "key_not_set"

# One of these on its own means every call fails until somebody acts.
FATAL = frozenset({AUTH_REFUSED, OUT_OF_CREDIT, KEY_NOT_SET})
# Failures in a row (with no success since) before any other class is reported as a problem.
FAILING_AFTER = 3
# Hysteresis: a reported (non-fatal) problem clears only after this many successes in a
# row, or one success with no failure for QUIET_S, so intermittent errors do not send a
# PROBLEM / RECOVERED pair every few minutes.
RECOVER_AFTER = 3
QUIET_S = 300.0
# Failures that say nothing about the supplier itself: a 403 is a guardrail or moderation
# refusal of one buyer's prompt as often as a permission problem. Shown, never counted.
NOT_COUNTED = frozenset({FORBIDDEN})

# Reported cost against the route's price row: over the last COST_WINDOW priced calls of a
# supplier that reports its cost, at least COST_MIN seen and three in four more than 1%
# above what its price row says, and its row is out of date (selection then thinks it
# cheaper than it is). Cleared when the window no longer says so.
COST_WINDOW = 20
COST_MIN = 10
COST_TOLERANCE_PERCENT = 1

KEY_OK = "ok"
KEY_REFUSED = "refused"
KEY_UNKNOWN = "unknown"  # the check itself could not be completed: says nothing either way

_WHAT = {
    AUTH_REFUSED: "refused the gateway's key",
    OUT_OF_CREDIT: "says the account or key is out of credit",
    FORBIDDEN: "is refusing calls as forbidden",
    RATE_LIMITED: "is rate limiting every call",
    UNREACHABLE: "cannot be reached",
    UPSTREAM_ERROR: "is answering with errors",
    KEY_NOT_SET: "has no key configured",
}


def class_for_status(status: int) -> str | None:
    """The failure class of an upstream HTTP status, or None when the status is the
    buyer's request being refused (or a success)."""
    if status == 401:
        return AUTH_REFUSED
    if status == 402:
        return OUT_OF_CREDIT
    if status == 403:
        return FORBIDDEN
    if status == 429:
        return RATE_LIMITED
    if status in (400, 404, 413, 422) or 200 <= status < 300:
        return None
    return UPSTREAM_ERROR


# Final receipts a broken requested_model / techniques promise stays a /health problem for.
RECEIPT_WINDOW = 20


class SupplierStatus:
    """Thread-safe. Times are wall-clock seconds (injectable for tests).

    Two kinds of problem. A fatal class (key refused, out of credit, no key) is a problem
    at once and clears at the next success or a newer good key check. Any other counted
    class becomes a problem after ``FAILING_AFTER`` failures in a row and, once reported,
    clears only after ``RECOVER_AFTER`` successes in a row or a success with no failure for
    ``QUIET_S`` (hysteresis). A 403 is recorded but not counted."""

    def __init__(
        self, supplier_id: str, key_env: str, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.supplier_id = supplier_id
        self.key_env = key_env  # the variable's NAME, for messages; never its value
        self._clock = clock
        self._lock = threading.Lock()
        self.last_success_at: float | None = None
        self.last_failure_at: float | None = None
        self.last_failure: str | None = None
        self.last_failure_status: int | None = None
        self.failures_in_a_row = 0  # counted failures since the last success
        self.successes_in_a_row = 0
        self.fatal: str | None = None  # a fatal class seen on a call, until cleared
        self.fatal_at: float | None = None
        self.failing: str | None = None  # a reported non-fatal problem (latched)
        self.key_state: str | None = None  # None: never checked
        self.key_checked_at: float | None = None
        self.key_failure: str | None = None
        self._alerted: str | None = None
        self._cost_above: list[bool] = []  # the last COST_WINDOW reported-cost checks
        # Promises a supplier's receipt broke (``suppliers/receipts.py``): name -> count
        # since start; the last RECEIPT_WINDOW final receipts' problem names (empty: kept);
        # the last final receipt's verdict. A refuted zero retention is sticky (and kept
        # across restarts by the state file, ``suppliers/zdr_state.py``).
        self.receipt_problems: dict[str, int] = {}
        self._receipts: list[tuple[str, ...]] = []
        self.last_receipt: dict[str, Any] | None = None
        self.zdr_refuted = False
        self._price_alerted = False

    # ---- what the adapter reports

    def success(self) -> None:
        with self._lock:
            now = self._clock()
            self.last_success_at = now
            self.failures_in_a_row = 0
            self.successes_in_a_row += 1
            self.fatal = None
            if self.failing is not None and (
                self.successes_in_a_row >= RECOVER_AFTER
                or self.last_failure_at is None
                or now - self.last_failure_at >= QUIET_S
            ):
                self.failing = None
            recovered = None
            if self._alerted is not None and self.failing is None:
                recovered, self._alerted = self._alerted, None
        if recovered is not None:
            log.warning("supplier %s: answering again (was %s)", self.supplier_id, recovered)

    def failure(self, cls: str, status: int | None = None) -> None:
        alert = False
        with self._lock:
            now = self._clock()
            self.last_failure_at = now
            self.last_failure = cls
            self.last_failure_status = status
            if cls in NOT_COUNTED:
                return
            self.failures_in_a_row += 1
            self.successes_in_a_row = 0
            if cls in FATAL:
                self.fatal, self.fatal_at = cls, now
                alert = self._should_alert(cls)
            elif self.failures_in_a_row >= FAILING_AFTER:
                self.failing = cls
                alert = self._should_alert(cls)
        if alert:
            self._log_alert(cls, status)

    def cost_seen(self, reported_pico: int, row_pico: int) -> None:
        """One call whose supplier reported its cost, against what the route's price row
        prices the same usage at (integers, picodollars)."""
        above = reported_pico * 100 > row_pico * (100 + COST_TOLERANCE_PERCENT)
        alert = False
        with self._lock:
            self._cost_above.append(above)
            del self._cost_above[:-COST_WINDOW]
            flagged = self._price_problem() is not None
            if flagged and not self._price_alerted:
                self._price_alerted, alert = True, True
            elif not flagged:
                self._price_alerted = False
        if alert:
            log.error(
                "supplier %s reports costs above its price row on most recent calls: the "
                "row is out of date and selection under-prices this supplier",
                self.supplier_id,
            )

    def _price_problem(self) -> str | None:
        n, above = len(self._cost_above), sum(self._cost_above)
        if n >= COST_MIN and above * 4 >= n * 3:
            return (
                f"Supplier {self.supplier_id} reports costs above its price row on most "
                "recent calls; refresh the row (or let the price refresh do it)."
            )
        return None

    def price_problem(self) -> str | None:
        with self._lock:
            return self._price_problem()

    def key_check(self, state: str, cls: str | None = None, status: int | None = None) -> None:
        """The result of checking the key against the supplier's free key endpoint:
        ``KEY_OK``, ``KEY_REFUSED`` (with the class, ``auth_refused`` or ``out_of_credit``)
        or ``KEY_UNKNOWN`` (the check failed for another reason and proves nothing)."""
        alert = False
        with self._lock:
            self.key_checked_at = self._clock()
            self.key_state = state
            self.key_failure = cls if state == KEY_REFUSED else None
            if state == KEY_REFUSED and cls is not None:
                alert = self._should_alert(cls)
            elif state == KEY_OK:
                self.fatal = None  # a newer good check outranks an older refused call
                if self._alerted in FATAL:
                    self._alerted = None
        if alert and cls is not None:
            self._log_alert(cls, status, by_check=True)

    def _should_alert(self, cls: str) -> bool:
        if self._alerted != cls:
            self._alerted = cls
            return True
        return False

    def _log_alert(self, cls: str, status: int | None, *, by_check: bool = False) -> None:
        how = f" (HTTP {status})" if status is not None else ""
        source = "its key check" if by_check else "a call"
        if cls in FATAL:
            log.error(
                "supplier %s %s%s, seen on %s: every call to it will fail until the key in "
                "%s is replaced or the account is topped up",
                self.supplier_id,
                _WHAT[cls],
                how,
                source,
                self.key_env,
            )
        else:
            log.error(
                "supplier %s %s%s: %d failures in a row",
                self.supplier_id,
                _WHAT.get(cls, "is failing"),
                how,
                self.failures_in_a_row,
            )

    # ---- what /health shows

    def problem(self) -> str | None:
        """One plain sentence when the latest evidence says this supplier is not serving,
        else None."""
        with self._lock:
            return self._problem()

    def _problem(self) -> str | None:
        name = self.supplier_id
        # The key check is the freshest word on the key when it is newer than any success.
        if self.key_state == KEY_REFUSED and self.key_failure is not None:
            newer_success = (
                self.last_success_at is not None
                and self.key_checked_at is not None
                and self.last_success_at > self.key_checked_at
            )
            if not newer_success:
                what = _WHAT[self.key_failure]
                return f"Supplier {name} {what} (key check); replace {self.key_env}."
        if self.fatal is not None:
            fix = (
                f"set {self.key_env}"
                if self.fatal == KEY_NOT_SET
                else f"replace {self.key_env} or top up the account"
            )
            return f"Supplier {name} {_WHAT[self.fatal]}; {fix}."
        if self.failing is not None:
            return (
                f"Supplier {name} {_WHAT.get(self.failing, 'is failing')}: "
                f"{FAILING_AFTER} or more calls in a row failed."
            )
        return None

    def receipt_verdict(
        self, problems: list[str], *, model_lock: Any = None, cost_stated: bool = False
    ) -> None:
        """One final receipt's verdict (stable problem names, no content)."""
        with self._lock:
            for name in problems:
                self.receipt_problems[name] = self.receipt_problems.get(name, 0) + 1
            self._receipts.append(tuple(sorted(problems)))
            del self._receipts[:-RECEIPT_WINDOW]
            self.last_receipt = {
                "at": int(self._clock()),
                "problems": sorted(problems),
                "model_lock": model_lock,
                "cost_stated": cost_stated,
            }

    def _receipt_problem(self) -> str | None:
        recent = sorted({n for r in self._receipts for n in r if n != "zero_data_retention"})
        parts = []
        if recent:
            parts.append(
                f"Supplier {self.supplier_id}'s receipts broke promises ({', '.join(recent)}) "
                f"within its last {RECEIPT_WINDOW}; those answers were not billed and counted "
                "against their routes."
            )
        if self.zdr_refuted:
            parts.append(
                f"Supplier {self.supplier_id} did not confirm zero retention on an answer: its "
                "routes are out of Zero retention until an operator clears it "
                f"(fugal-gateway zdr-refuted clear {self.supplier_id}, then restart)."
            )
        return " ".join(parts) or None

    def snapshot(self) -> dict[str, Any]:
        now = self._clock()

        def age(t: float | None) -> int | None:
            return None if t is None else max(0, int(now - t))

        with self._lock:
            problem = self._problem()
            return {
                "state": "failing"
                if problem
                else ("ok" if self.last_success_at or self.key_state == KEY_OK else "unknown"),
                "last_success_age_s": age(self.last_success_at),
                "last_failure_age_s": age(self.last_failure_at),
                "last_failure": self.last_failure,
                "last_failure_status": self.last_failure_status,
                "failures_in_a_row": self.failures_in_a_row,
                "successes_in_a_row": self.successes_in_a_row,
                "key_check": self.key_state,
                "key_check_age_s": age(self.key_checked_at),
                "key_env": self.key_env,
                "problem": problem,
                "reported_cost_checks": len(self._cost_above),
                "reported_cost_above_row": sum(self._cost_above),
                "price_problem": self._price_problem(),
                "receipt_problems": dict(self.receipt_problems),
                "last_receipt": None if self.last_receipt is None else dict(self.last_receipt),
                "zdr_refuted": self.zdr_refuted,
                "receipt_problem": self._receipt_problem(),
            }
