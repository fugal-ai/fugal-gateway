"""The supplier watch: the prepaid BALANCE of each gateway-side supplier that publishes one.

Problem it solves: when a cheaper supplier's prepaid balance runs out, requests quietly fall
back to the next (dearer) route while the public price feed still shows the cheaper figure,
and nobody is told. Call failures are NOT its business: the route and supplier circuits
(``selection/health.py``), ``SupplierStatus`` and its ``/health`` problems already handle
them, and the feed's 10-minute smoothing keeps one failure from hiding a supplier.

Off unless ``FUGAL_GATEWAY_SUPPLIER_WATCH_S`` is set (at least 30 s); off, nothing here runs
and nothing anywhere changes.

**Check.** A periodic job in the serving process (never on a request's path), beside the
OpenRouter key check: one free GET of the balance, with the supplier's own key, for every
supplier whose entry has a ``balance_source`` (SayGM's ``/v1/credits`` today). An answer
that cannot be read (no answer, an error status, a malformed or absurd figure) is UNKNOWN
and changes nothing: unknown is neither out nor recovered. The watch writes nothing to
``SupplierStatus``.

**States** (balance only). ``out``: below the floor (``FUGAL_GATEWAY_SUPPLIER_OUT_USD``).
``degraded``: below the low mark (``FUGAL_GATEWAY_SUPPLIER_LOW_USD``). ``ok`` otherwise.
Hysteresis in time and in value: a new state is adopted only when two readings in a row
agree, and a supplier that is ``out`` or ``degraded`` comes back to ``ok`` only at the low
mark plus ``RECOVER_MARGIN_BP`` (10%), so a balance hovering at the mark alerts once. An
``out`` supplier stays ``out`` until such a reading, however long its balance is unknown.

**Out of selection and the feed.** An ``out`` supplier is skipped by selection through the
selector's existing per-supplier check (``Health.supplier_healthy``), and the public feed is
built as if it had no routes (an empty balance is not a short outage, so no smoothing).

**Kept across restarts.** The adopted states are written to ``supplier_watch.json`` beside
the journal (where ``zdr_refuted.json`` lives) on every change and read at start, so an
``out`` supplier stays out of selection from the first request after a restart, and the
restart sends no second alert.

**Show.** ``public(feed)``: per gateway-side supplier its public label, a state and the time
of the last check, for ``/v1/prices`` (``suppliers``). For a supplier with a balance source,
the worse of its balance state and the feed's; for one without, from the feed alone, after
its 10-minute smoothing: ``out`` when the feed offers none of its routes, else ``ok``. A
single refused call therefore never changes it. Never a balance, an id or anything secret.

**Alert.** One WARNING line ``supplier_watch.state_change`` per adopted change, and a
sentence in the operator ``/health`` ``problems`` while a supplier is ``out`` or low, which
the external check (``fugal-gateway check``) turns into one alert per change of state.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any

import httpx

from fugal_gateway.contracts.money import pico_to_usd_text
from fugal_gateway.pricefeed import _UNITS as _PRICE_UNITS
from fugal_gateway.pricefeed import AmountOutOfRange, decimal_of, scaled_int, write_state

log = logging.getLogger("fugal_gateway.suppliers.watch")

OK, DEGRADED, OUT = "ok", "degraded", "out"
_RANK = {OK: 0, DEGRADED: 1, OUT: 2}
MIN_INTERVAL_S = 30.0
RECOVER_MARGIN_BP = 1000  # back to ok only at the low mark + 10%
STALE_READINGS = 3  # a balance not read for this many intervals is a /health problem
FETCH_TIMEOUT_S = 15.0
MAX_BODY = 64 * 1024
USER_AGENT = "fugal-gateway-watch/1"
STATE_SCHEMA = "fugal.gateway.supplier_watch/1"

BALANCE_KEYS = frozenset({"url", "balance", "unit"})
# Picodollars per unit: a balance's units are the price refresh's, per token dropped.
_UNITS = {"usd": _PRICE_UNITS["usd_per_token"], "nano_usd": _PRICE_UNITS["nano_usd_per_token"]}

BALANCE_BELOW_FLOOR = "balance_below_floor"
BALANCE_LOW = "balance_low"


class BalanceSourceError(ValueError):
    """A balance source that is malformed, or an answer that does not hold a balance."""


def check_balance_source(src: Any) -> dict[str, Any]:
    """``{"url": "https://...", "balance": "<dotted path>", "unit": "usd" | "nano_usd"}``.
    The request always carries the supplier's own key (a balance is per account); the
    suppliers file checks that the URL is on the supplier's own host."""
    if not isinstance(src, Mapping):
        raise BalanceSourceError("balance_source must be an object")
    extra = set(src) - BALANCE_KEYS
    if extra:
        raise BalanceSourceError(f"balance_source has unknown keys {sorted(extra)}")
    for key in BALANCE_KEYS:
        if not isinstance(src.get(key), str) or not src[key]:
            raise BalanceSourceError(f"balance_source needs {key}")
    if not src["url"].startswith("https://"):
        raise BalanceSourceError("balance_source url must be https://")
    if src["unit"] not in _UNITS:
        raise BalanceSourceError(f"balance_source unit must be one of {sorted(_UNITS)}")
    return dict(src)


def parse_balance(raw: bytes, src: Mapping[str, Any]) -> int:
    """The balance in whole picodollars, rounded DOWN (what we hold, never more). Read as
    an exact decimal from the JSON text, never through a float."""
    try:
        doc = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    except ValueError as e:
        raise BalanceSourceError("the balance source did not answer JSON") from e
    value: Any = doc
    for part in src["balance"].split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    if isinstance(value, bool) or value is None:
        raise BalanceSourceError("the answer holds no balance where it was said to be")
    d = decimal_of(value)
    if d is None:
        raise BalanceSourceError("the balance is not a usable number")
    try:
        return scaled_int(d, _UNITS[src["unit"]], ROUND_FLOOR)
    except AmountOutOfRange:
        raise BalanceSourceError("the balance is not a usable number") from None


@dataclass
class Watched:
    """One gateway-side supplier: its public label, and (when its entry has one) its
    balance source and key reader. Without a balance source it is only shown."""

    supplier_id: str
    label: str
    read_key: Callable[[], str] | None = None
    balance_source: Mapping[str, Any] | None = None


@dataclass
class _State:
    state: str = OK
    reason: str | None = None
    since: float | None = None
    candidate: str | None = None
    checked_at: float | None = None
    balance_pico: int | None = None
    balance_at: float | None = None


class SupplierWatch:
    def __init__(
        self,
        watched: Sequence[Watched],
        http: httpx.AsyncClient,
        *,
        interval_s: float,
        out_pico: int,
        low_pico: int,
        state_path: str = "",
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not math.isfinite(interval_s) or interval_s < MIN_INTERVAL_S:
            raise ValueError(f"the watch interval must be a finite {MIN_INTERVAL_S:g} s or more")
        if not 0 <= out_pico <= low_pico:
            raise ValueError("the low mark must be at or above the out floor")
        self.watched = {w.supplier_id: w for w in watched}
        self.http = http
        self.interval_s = float(interval_s)
        self.out_pico = out_pico
        self.low_pico = low_pico
        self.recover_pico = low_pico + low_pico * RECOVER_MARGIN_BP // 10_000
        self.state_path = state_path
        self._clock = clock
        self._states = {sid: _State() for sid in self.watched}
        self._started = clock()
        self._restore()

    # ------------------------------------------------------------------ the check

    async def run_once(self) -> None:
        for sid, w in self.watched.items():
            if w.balance_source is None:
                continue
            st = self._states[sid]
            now = self._clock()
            st.checked_at = now
            try:
                bal = await self._read_balance(w)
            except Exception as e:  # one supplier's bad answer never stops the others
                log.warning("supplier watch: %s balance unusable (%s)", sid, type(e).__name__)
                bal = None
            if bal is None:
                continue  # unknown changes nothing: not out, not recovered
            st.balance_pico, st.balance_at = bal, now
            level, reason = self._desired(st, bal)
            self._adopt(sid, st, level, reason, now)

    async def _read_balance(self, w: Watched) -> int | None:
        """The balance in picodollars, or None when it is unknown. Never logs the key, a
        header or the body."""
        src, read_key = w.balance_source, w.read_key
        if src is None or read_key is None:
            return None
        key = read_key()
        if not key:
            return None
        headers = {
            "accept": "application/json",
            "user-agent": USER_AGENT,
            "authorization": "Bearer " + key,
        }
        del key
        try:
            resp = await self.http.get(src["url"], headers=headers, timeout=FETCH_TIMEOUT_S)
        except httpx.HTTPError as e:
            log.info("supplier watch: %s balance unreachable (%s)", w.supplier_id, type(e).__name__)
            return None
        finally:
            headers.clear()
        if resp.status_code != 200 or len(resp.content) > MAX_BODY:
            log.info(
                "supplier watch: %s balance unknown (HTTP %d)", w.supplier_id, resp.status_code
            )
            return None
        try:
            return parse_balance(resp.content, src)
        except BalanceSourceError as e:
            log.warning("supplier watch: %s balance unreadable (%s)", w.supplier_id, e)
            return None

    def _desired(self, st: _State, bal: int) -> tuple[str, str | None]:
        if bal < self.out_pico:
            return OUT, BALANCE_BELOW_FLOOR
        if st.state != OK and bal < self.recover_pico:
            # On the way back up, below the low mark plus the margin: out stays out, low
            # stays low (an out supplier topped up to between the floor and the mark is
            # still low: it stays out until the mark plus the margin).
            return st.state, st.reason
        if bal < self.low_pico:
            return DEGRADED, BALANCE_LOW
        return OK, None

    def _adopt(self, sid: str, st: _State, level: str, reason: str | None, now: float) -> None:
        if level == st.state:
            st.candidate = None
            return
        if st.candidate != level:
            st.candidate = level  # seen once: adopted if the next reading agrees
            return
        before = st.state
        st.state, st.reason, st.since, st.candidate = level, reason, now, None
        log.warning(
            "supplier_watch.state_change supplier=%s from=%s to=%s reason=%s",
            sid,
            before,
            level,
            reason or "recovered",
        )
        self._persist()

    # ------------------------------------------------------------------ kept across restarts

    def _persist(self) -> None:
        if not self.state_path:
            return
        doc = {
            "schema": STATE_SCHEMA,
            "suppliers": {
                sid: {"state": st.state, "reason": st.reason, "since": st.since}
                for sid, st in self._states.items()
                if st.state != OK
            },
        }
        try:
            write_state(self.state_path, doc)
        except OSError as e:
            log.error("supplier watch: state not saved (%s)", type(e).__name__)

    def _restore(self) -> None:
        if not self.state_path:
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                doc = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.error("supplier watch: saved state unreadable (%s); starting ok", type(e).__name__)
            return
        saved = doc.get("suppliers") if isinstance(doc, Mapping) else None
        if (
            not isinstance(doc, Mapping)
            or doc.get("schema") != STATE_SCHEMA
            or not isinstance(saved, Mapping)
        ):
            log.error("supplier watch: saved state is of another schema; starting ok")
            return
        for sid, entry in saved.items():
            st = self._states.get(sid)
            w = self.watched.get(sid)
            if st is None or w is None or w.balance_source is None:
                continue
            if isinstance(entry, Mapping) and entry.get("state") in (OUT, DEGRADED):
                st.state = entry["state"]
                st.reason = BALANCE_BELOW_FLOOR if st.state == OUT else BALANCE_LOW
                since = entry.get("since")
                finite = isinstance(since, int | float) and not isinstance(since, bool)
                st.since = float(since) if finite and math.isfinite(since) else None
                log.info("supplier watch: %s restored as %s", sid, st.state)

    # ------------------------------------------------------------------ what others read

    def is_out(self, supplier_id: str) -> bool:
        st = self._states.get(supplier_id)
        return st is not None and st.state == OUT

    def out_suppliers(self) -> list[str]:
        return sorted(sid for sid in self._states if self.is_out(sid))

    def view(self, health: Any) -> WatchHealth:
        """``health`` as the selector reads it, with the ``out`` suppliers taken out."""
        return WatchHealth(health, self.is_out)

    def public(self, models: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """The public status of the gateway-side suppliers, one entry per public label:
        label, state, last check. ``models``: the feed's rows AS SHOWN, after the 10-minute
        smoothing (``suppliers`` lists every supplier that can serve the model; a key's
        supplier list only narrows it). A label the shown feed offers no route of is ``out``;
        else the worst balance state among its suppliers (``ok`` without one). Two suppliers
        sharing a label (two unnamed resellers) are one entry: the feed cannot tell them
        apart, so neither can this. Nothing else."""
        offered = {
            p.get("label")
            for m in models
            for p in (m.get("suppliers") or ())
            if isinstance(p, Mapping)
        }
        now = self._clock()
        by_label: dict[str, dict[str, Any]] = {}
        for sid, w in self.watched.items():
            st = self._states[sid]
            shown = OK if w.label in offered else OUT
            state = max(st.state, shown, key=_RANK.__getitem__)
            checked = st.checked_at if w.balance_source is not None else now
            entry = by_label.setdefault(
                w.label, {"label": w.label, "state": OK, "checked_at": None}
            )
            entry["state"] = max(entry["state"], state, key=_RANK.__getitem__)
            if checked is not None:
                entry["checked_at"] = max(entry["checked_at"] or 0, int(checked))
        return sorted(by_label.values(), key=lambda x: x["label"])

    def problems(self) -> list[str]:
        """Plain sentences for the operator's ``/health`` (no balance, no count, so the
        external check alerts once per change of state)."""
        out = []
        now = self._clock()
        stale_after = STALE_READINGS * self.interval_s
        for sid in sorted(self.watched):
            st, w = self._states[sid], self.watched[sid]
            if st.state == OUT:
                out.append(
                    f"Supplier {sid}'s prepaid balance was below ${_usd(self.out_pico)} at its "
                    "last reading: it is out of selection and the price feed until two "
                    f"readings show ${_usd(self.recover_pico)} or more."
                )
            elif st.state == DEGRADED:
                out.append(
                    f"Supplier {sid}'s prepaid balance was below ${_usd(self.low_pico)} at its "
                    "last reading; top it up."
                )
            if (
                w.balance_source is not None
                and now - (st.balance_at or self._started) > stale_after
            ):
                out.append(
                    f"Supplier {sid}'s prepaid balance has not been read for over "
                    f"{max(1, int(stale_after // 60))} minutes (its balance endpoint is not "
                    f"answering usably); the watch keeps it {st.state} until it is read again."
                )
        return out

    def snapshot(self, supplier_id: str) -> dict[str, Any] | None:
        """The operator's view (``/health`` from the box itself): includes the balance."""
        st = self._states.get(supplier_id)
        w = self.watched.get(supplier_id)
        if st is None or w is None or w.balance_source is None:
            return None
        now = self._clock()

        def age(t: float | None) -> int | None:
            return None if t is None else max(0, int(now - t))

        return {
            "state": st.state,
            "reason": st.reason if st.state != OK else None,
            "since_age_s": age(st.since),
            "checked_age_s": age(st.checked_at),
            "balance_usd": None if st.balance_pico is None else _usd(max(0, st.balance_pico)),
            "balance_age_s": age(st.balance_at),
            "out_of_selection": st.state == OUT,
        }


def _usd(pico: int) -> str:
    text = pico_to_usd_text(pico, 6)
    return text.rstrip("0").rstrip(".") if "." in text else text


class WatchHealth:
    """A health registry as the selector reads it, with ``blocked`` suppliers reported
    unhealthy. Everything else is the registry's own."""

    def __init__(self, health: Any, blocked: Callable[[str], bool]) -> None:
        self._health = health
        self._blocked = blocked

    def supplier_healthy(self, supplier_id: str) -> bool:
        if self._blocked(supplier_id):
            return False
        check = getattr(self._health, "supplier_healthy", None)
        return bool(check(supplier_id)) if callable(check) else True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._health, name)


def build_watch(
    suppliers: Mapping[str, Any],
    entries: Sequence[Mapping[str, Any]],
    http: httpx.AsyncClient,
    *,
    interval_s: float,
    out_pico: int,
    low_pico: int,
    state_path: str = "",
    pinned_supplier_id: str = "openrouter",
) -> SupplierWatch:
    """A watch over every gateway-side supplier that is on and offers routes (not the
    pinned aggregator, whose call never moves, and not the miners); those whose entry has a
    ``balance_source`` have their balance read."""
    from fugal_gateway import labels
    from fugal_gateway.contracts.types import SupplierClass

    by_id = {e.get("supplier_id"): e for e in entries if isinstance(e, Mapping)}
    watched = []
    for sid in sorted(suppliers):
        s = suppliers[sid]
        cls = getattr(s, "cls", None)
        # A zero-retention connection offers its routes only after the zero-retention watch's
        # first reading (2026-12-15: openrouter-zdr): its candidates count here.
        zdr_candidates = getattr(s, "zdr_candidates", None)
        offers = bool(s.routes()) or (callable(zdr_candidates) and bool(zdr_candidates()))
        if sid == pinned_supplier_id or cls in (None, SupplierClass.MINER) or not offers:
            continue
        src = (by_id.get(sid) or {}).get("balance_source")
        watched.append(
            Watched(
                supplier_id=sid,
                label=labels.supplier_label(sid, cls),
                read_key=getattr(s, "read_key", None),
                balance_source=None if src is None else check_balance_source(src),
            )
        )
    return SupplierWatch(
        watched,
        http,
        interval_s=interval_s,
        out_pico=out_pico,
        low_pico=low_pico,
        state_path=state_path,
    )
