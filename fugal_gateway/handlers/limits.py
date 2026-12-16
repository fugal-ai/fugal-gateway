# `RateLimiter` and `client_ip` are ported from the Fugal production server
# (openfugu-core `openfugu/fugu2.py`, Apache-2.0, see NOTICE): `rate_limited` and
# `_client_ip`.
"""Per-key sliding-window rate limits and the caller's address."""

from __future__ import annotations

import ipaddress
import itertools
import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request

LOOPBACK_NETWORKS = ("127.0.0.0/8", "::1/128")
MAX_KEYS = 10_000  # bound memory under address churn


def seconds_until(at: float, now: float) -> int:
    """Whole seconds from ``now`` until ``at``, rounded up, at least 1 (``Retry-After``)."""
    return max(1, math.ceil(at - now))


class RateLimiter:
    """At most ``limit`` hits per ``window_s`` for each key. A limit of 0 or less never
    refuses. Single event loop, so no lock: nothing here awaits. At most ``max_keys`` keys
    are kept; past that the least recently used is forgotten (one key at a time, so a flood
    of new keys cannot wipe the windows of the keys already being limited).

    A call may pass its own ``limit`` (the answer limit depends on the account); without
    one the limiter's own applies. A hit counts while it is younger than ``window_s``.

    The limiter remembers, per key, the last limit a caller applied to it (``remember``,
    and every ``hit`` with an explicit limit), kept and forgotten with the key's window.
    ``applied(key)`` reads it back, falling back to the limiter's own for an unseen key: the
    answer path checks a key against its account's own limit before reading the account
    (a refused flood then costs no ledger read). A key whose account's limit has since
    risen (it bought credit) waits at most one window under its old limit."""

    def __init__(
        self,
        limit: int,
        window_s: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
    ) -> None:
        self.limit = int(limit)
        self.window_s = float(window_s)
        self._clock = clock
        self._max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._applied: dict[str, int] = {}  # key -> the last limit applied to it

    def _prune(self, q: deque[float], now: float) -> None:
        while q and now - q[0] >= self.window_s:
            q.popleft()

    def _window(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            q = self._hits[key] = deque()
            while len(self._hits) > self._max_keys:
                gone, _ = self._hits.popitem(last=False)
                self._applied.pop(gone, None)
        else:
            self._hits.move_to_end(key)
        self._prune(q, now)
        return q

    def limit_for(self, limit: int | None = None) -> int:
        """``limit`` when given, else the limiter's own."""
        return self.limit if limit is None else int(limit)

    def remember(self, key: str, limit: int) -> None:
        """Record ``limit`` as the one that applies to ``key`` (``applied``), without
        counting a hit. Stored with the key's window (and forgotten with it)."""
        self._window(key, self._clock())
        self._applied[key] = int(limit)

    def applied(self, key: str) -> int:
        """The last limit applied to ``key``; the limiter's own for a key never seen."""
        return self._applied.get(key, self.limit)

    def hit(self, key: str, limit: int | None = None) -> bool:
        """Count one request for ``key`` under ``limit`` (default: the limiter's own). True
        means it is over the limit (and was not counted). An explicit ``limit`` is
        remembered as the key's (``applied``)."""
        if limit is not None:
            self.remember(key, limit)
        limit = self.limit_for(limit)
        if limit <= 0:
            return False
        now = self._clock()
        q = self._window(key, now)
        if len(q) >= limit:
            return True
        q.append(now)
        return False

    def blocked(self, key: str, limit: int | None = None) -> bool:
        """Whether ``key`` is at ``limit`` (default: the limiter's own) right now. Counts
        nothing (pair it with ``hit`` to count only some outcomes, such as failed sign-ins)."""
        limit = self.limit_for(limit)
        if limit <= 0:
            return False
        now = self._clock()
        q = self._hits.get(key)
        if q is None:
            return False
        self._prune(q, now)
        return len(q) >= limit

    def retry_after(self, key: str, limit: int | None = None) -> int:
        """Whole seconds until ``key`` may be counted again under ``limit`` (default: the
        limiter's own): the truthful ``Retry-After``, when enough of its hits have aged out
        of the window. 1 when it is not at the limit."""
        limit = self.limit_for(limit)
        q = self._hits.get(key)
        if limit <= 0 or q is None:
            return 1
        now = self._clock()
        self._prune(q, now)
        if len(q) < limit:
            return 1
        # One more hit is allowed once len(q) - limit + 1 of them have aged out: the last
        # of those, q[len(q) - limit], leaves the window at its time plus the window.
        return seconds_until(q[len(q) - limit] + self.window_s, now)


class CostLimiter:
    """At most ``budget`` units of cost per ``window_s`` for each key (router seconds per
    minute: ``/v1/route`` per address, router picks per account and address). A budget of
    0 or less never refuses. Single event loop, no lock. At most ``max_keys`` keys, least
    recently used forgotten.

    A cost larger than the whole budget is admitted when the key has nothing in its window
    (otherwise it could never run at all), and is then remembered for proportionally
    longer: ``window_s * cost / budget``. So over time no key is admitted more than
    ``budget`` per ``window_s`` on average, whatever the size of its costs, and
    ``retry_after`` is always a time at which ``spend`` admits the same cost. With
    ``cap_hold`` (2026-12-05, the per-address budget) such a charge is remembered for one
    window at most: an address is shared by many people (an office, a mobile carrier's
    NAT), so one long prompt must not lock every free account behind it out for minutes.

    Each charge has an id (``charge``), so it is the charge itself that is taken back
    (``unspend``) or re-sized to what the work really cost (``resize``), never another one
    of the same size."""

    def __init__(
        self,
        budget: float,
        window_s: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = MAX_KEYS,
        cap_hold: bool = False,
    ) -> None:
        self.budget = float(budget)
        self.window_s = float(window_s)
        self.cap_hold = cap_hold
        self._clock = clock
        self._max_keys = max_keys
        self._ids = itertools.count(1)
        # key -> [[charged at, expires at, cost, id]]: what still counts against the key.
        self._spent: OrderedDict[str, list[list[Any]]] = OrderedDict()

    def _live(self, key: str, now: float, *, create: bool) -> list[list[Any]] | None:
        q = self._spent.get(key)
        if q is None:
            if not create:
                return None
            q = self._spent[key] = []
            while len(self._spent) > self._max_keys:
                self._spent.popitem(last=False)
        else:
            self._spent.move_to_end(key)
            q[:] = [e for e in q if e[1] > now]
        return q

    def _lifetime(self, cost: float) -> float:
        if self.cap_hold or self.budget <= 0:
            return self.window_s
        return self.window_s * max(1.0, cost / self.budget)

    def fits(self, key: str, cost: float) -> bool:
        """Whether ``spend`` would admit ``cost`` for ``key`` right now. Charges nothing."""
        if self.budget <= 0:
            return True
        q = self._live(key, self._clock(), create=False)
        return not q or sum(e[2] for e in q) + cost <= self.budget

    def charge(self, key: str, cost: float) -> int | None:
        """Charge ``cost`` to ``key``: the charge's id, or None when it would exceed the
        budget (nothing charged). With a budget of 0 nothing is recorded (id 0)."""
        if self.budget <= 0:
            return 0
        now = self._clock()
        q = self._live(key, now, create=True)
        assert q is not None
        if q and sum(e[2] for e in q) + cost > self.budget:
            return None
        cid = next(self._ids)
        q.append([now, now + self._lifetime(cost), float(cost), cid])
        return cid

    def spend(self, key: str, cost: float) -> bool:
        """Charge ``cost`` to ``key``. True means it would exceed the budget (and was not
        charged)."""
        return self.charge(key, cost) is None

    def unspend(self, key: str, cid: int) -> None:
        """Take back charge ``cid`` of ``key`` (work that was charged but never done: a
        pick that never started)."""
        q = self._spent.get(key)
        if q:
            q[:] = [e for e in q if e[3] != cid]

    def resize(self, key: str, cid: int, cost: float) -> None:
        """Make charge ``cid`` of ``key`` cost ``cost`` instead (what the work really took),
        with the lifetime that cost has, from when it was charged. A charge already gone
        (aged out, forgotten) is charged again now, so a pass longer than its window still
        counts what it really took."""
        if self.budget <= 0 or not cid:
            return
        cost = max(0.0, float(cost))
        q = self._spent.get(key)
        for e in q or ():
            if e[3] == cid:
                e[2], e[1] = cost, e[0] + self._lifetime(cost)
                return
        now = self._clock()
        q = self._live(key, now, create=True)
        assert q is not None
        q.append([now, now + self._lifetime(cost), cost, cid])

    def spent(self, key: str) -> float:
        """What counts against ``key``'s budget right now."""
        q = self._live(key, self._clock(), create=False)
        return sum(e[2] for e in q) if q else 0.0

    def retry_after(self, key: str, cost: float) -> int:
        """Whole seconds until ``spend`` admits ``cost`` for ``key`` (``Retry-After``): when
        enough of its spending has aged out. 1 when it fits now. A cost larger than the
        whole budget is admitted once the window is empty."""
        if self.budget <= 0:
            return 1
        now = self._clock()
        q = self._live(key, now, create=False)
        if not q:
            return 1
        spent = sum(e[2] for e in q)
        if spent + cost <= self.budget:
            return 1
        for expires, c in sorted((e[1], e[2]) for e in q):
            spent -= c
            if spent + cost <= self.budget or spent <= 1e-9:
                return seconds_until(expires, now)
        return seconds_until(max(e[1] for e in q), now)


@dataclass(frozen=True)
class ShareCharge:
    """What one pick was charged (``RouterShare.take``): each budget, key and charge id."""

    charges: tuple[tuple[CostLimiter, str, int], ...]
    estimate_s: float


class RouterShare:
    """Router time for answer picks (``fugal/auto``), shared fairly. The router does one
    forward pass at a time, so the whole product has about 60 router seconds a minute per
    worker. Each pick is charged its ESTIMATED pass (``picks.estimate_pass_s``: a fixed
    cost plus a conservative per-token cost) BEFORE it queues, and once the pass has run its
    charge is re-sized to the MEASURED pass (``settle``), so the budgets are real router
    seconds: an account that bought credit has ``paid_s`` a minute, a free-tier or
    never-bought account ``new_s``, and so does each address such accounts come from (they
    are free to create; IPv6 addresses grouped by /64, ``address_key``). A charge that
    does not fit is refused with a truthful ``Retry-After``; a pick that never started
    (queue full, wait over, too many queued, the caller left while queued) is given back.
    The per-address budget remembers an oversize charge for one window at most. A budget
    of 0 is off."""

    def __init__(
        self,
        paid_s: float,
        new_s: float,
        window_s: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.paid = CostLimiter(paid_s, window_s, clock=clock)
        self.new = CostLimiter(new_s, window_s, clock=clock)
        self.address = CostLimiter(new_s, window_s, clock=clock, cap_hold=True)

    def _budgets(
        self, account: str, address: str | None, *, new: bool
    ) -> list[tuple[CostLimiter, str]]:
        budgets = [(self.new if new else self.paid, "a|" + account)]
        if new and address is not None:
            budgets.append((self.address, "i|" + address_key(address)))
        return budgets

    def take(
        self, account: str, address: str | None, cost: float, *, new: bool
    ) -> ShareCharge | int:
        """Charge ``cost`` to the account (and, for a ``new`` one, to its ``address``): the
        ``ShareCharge`` when charged; else the ``Retry-After`` seconds (an int; nothing
        charged). Both are checked before either is charged."""
        budgets = self._budgets(account, address, new=new)
        late = [b.retry_after(k, cost) for b, k in budgets if not b.fits(k, cost)]
        if late:
            return max(late)
        out = []
        for b, k in budgets:
            cid = b.charge(k, cost)
            out.append((b, k, cid or 0))
        return ShareCharge(tuple(out), float(cost))

    def give_back(self, charge: ShareCharge) -> None:
        """Take back a pick's charge (its pass never started)."""
        for b, k, cid in charge.charges:
            b.unspend(k, cid)

    def settle(self, charge: ShareCharge, measured_s: float) -> None:
        """The pass ran and took ``measured_s``: its charge becomes that (more, or a
        refund of the difference)."""
        for b, k, cid in charge.charges:
            b.resize(k, cid, measured_s)

    def budget(self, *, new: bool) -> float:
        return (self.new if new else self.paid).budget


def address_key(address: str) -> str:
    """The key an address is limited under: an IPv4 address as it is; an IPv6 address by
    its /64 (one subscriber's network: a phone or a home gets a whole /64, so limiting by
    the full address would give one person billions of budgets). An IPv4-mapped IPv6
    address is its IPv4 address. Anything that is not an address is kept as it is."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class TrustedProxies:
    """The peers whose ``X-Forwarded-For`` is believed: addresses and CIDR ranges."""

    def __init__(self, networks: Iterable[str] = LOOPBACK_NETWORKS) -> None:
        self.networks = tuple(ipaddress.ip_network(n, strict=False) for n in networks)

    def trusts(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address.strip())
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return any(ip.version == n.version and ip in n for n in self.networks)


LOOPBACK_ONLY = TrustedProxies()


def client_ip(request: Request, trusted: TrustedProxies | None = None) -> str:
    """The caller's address. ``X-Forwarded-For`` is believed only when the peer is a
    trusted proxy (loopback by default); from anyone else it is just a header they wrote.
    The chain is read from the right: each trusted hop is skipped, and the first address
    that is not a trusted proxy is the caller (a client cannot forge its way past a proxy
    that appends what it saw)."""
    trusted = trusted or LOOPBACK_ONLY
    peer = request.client.host if request.client else "127.0.0.1"
    if not trusted.trusts(peer):
        return peer
    hops = [
        h.strip()
        for value in request.headers.getlist("x-forwarded-for")
        for h in value.split(",")
        if h.strip()
    ]
    for hop in reversed(hops):
        if not trusted.trusts(hop):
            return hop[:64]
    return hops[0][:64] if hops else peer
