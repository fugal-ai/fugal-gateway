"""HTTP clients that a burst of load or impatient buyers cannot lock up (load test 2026-12-07).

The failure. httpcore (1.0.9, and the newest release on 2026-12-07) loses a connection-pool
slot for good when a request that was QUEUED for a slot is cancelled from outside
(``asyncio.wait_for``, ``asyncio.timeout``, a cancelled task) after the pool assigned it a new
connection and before that connection was opened: the connection object stays in the pool,
never opened, never idle, never reused. Enough of them and every later call waits its pool
timeout and fails (``PoolTimeout``): on the box, after 300 requests in flight or 200 streams
whose buyers hung up, every request got 503 until a restart. Cancelling a call while it
READS a response body does not leak (the connection is closed cleanly); cancelling the
sending part (from the queue to the response headers) under contention does.
`an internal note` reproduces
it with httpx alone; ``tests/test_httpclient.py`` keeps it reproduced and shows these clients
immune.

What this module does about it:

- ``GuardedClient(shield=True)``, the shared client (Supabase, auth, the free balance reads):
  every ``send`` runs in its own task and is awaited shielded. A caller that is cancelled
  (its buyer left, its task was cancelled) stops waiting at once; the call itself carries
  on until it ends by httpx's own timeouts (connect, read, write, pool), and a streamed
  response nobody will read is closed when it arrives. Nothing outside httpx ever cancels it.
- ``GuardedClient(shield=False)``, the supplier clients: an orphaned supplier call would be a
  paid call nobody accounts for, so these are not shielded. They cannot queue instead: their
  pool (``supplier_limits``) is larger than the gateway's admission cap allows calls at once
  (``FUGAL_GATEWAY_MAX_IN_FLIGHT``, ``handlers/admission.py``), so no call ever waits for a
  slot, and the one outside deadline left on them (``stream.relay``'s, after the buyer left)
  cannot land on a queued call.
- Explicit pool sizes and a pool timeout on every client (``POOL_TIMEOUT_S``): a call that
  cannot get a connection fails fast with ``PoolTimeout`` (answered as the retryable 503 of
  its caller) instead of hanging.
- Self-healing, for anything not foreseen: a client whose calls have all failed with
  ``PoolTimeout`` for ``HEAL_AFTER_S`` (two at least, and no call got a connection in
  between) is rebuilt: new calls go to a fresh pool at once, the old one is closed once the
  calls on it have had time to end. Logged as an error, counted, and an operator ``/health``
  problem; the public ``/health`` says ``degraded`` while a client is failing that way and
  for ``DEGRADED_AFTER_REBUILD_S`` after a rebuild. The pool lives in the transport, so a
  client given a transport gets a NEW one for each rebuild (a factory, or the transport's
  ``fresh()``: the attested supplier's), and a transport the live client still uses is never
  closed with the old client (review 7, finding 2: the rebuild kept the locked pool, and the
  old client's close an hour later cut the answers streaming on the new one).
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger("fugal_gateway.http")

# A call waits at most this long for a free connection, then fails (httpx.PoolTimeout).
POOL_TIMEOUT_S = 5.0
# The shared client (Supabase): at least this many connections; more with a larger
# admission cap (``shared_limits``).
SHARED_MIN_CONNECTIONS = 100
# A supplier client: at least this many connections, and always twice the admission cap.
SUPPLIER_MIN_CONNECTIONS = 256
# Rebuild a client whose calls have all failed with PoolTimeout for this long.
HEAL_AFTER_S = 10.0
# The public /health says degraded for this long after a rebuild.
DEGRADED_AFTER_REBUILD_S = 300.0
# The old pool of a rebuilt client is closed after this long (its calls end by then).
RETIRE_AFTER_S = 60.0
# ... for a supplier client: an answer may stream for up to the attempt's cap.
SUPPLIER_RETIRE_AFTER_S = 3600.0

_CLIENTS: weakref.WeakSet[GuardedClient] = weakref.WeakSet()

# The sealed gateway's egress rule (baked.py): supplier id -> the hosts its client may reach.
# None (the default): no rule, every supplier client sends where its adapter says.
_SUPPLIER_EGRESS: dict[str, frozenset[str]] | None = None
# Calls refused by that rule, by supplier id (an operator /health problem).
_EGRESS_REFUSED: dict[str, int] = {}


class EgressRefused(httpx.ConnectError):
    """A supplier call to a host the baked supplier list does not name for that supplier:
    refused before any connection is made, so nothing was sent and nothing is owed."""


def restrict_supplier_egress(hosts_by_supplier: dict[str, frozenset[str]] | None) -> None:
    """Hold every supplier client (``supplier_client``) to ``hosts_by_supplier`` from now on;
    None lifts the rule (tests). A supplier client whose id the rule does not name reaches
    nothing."""
    global _SUPPLIER_EGRESS
    _SUPPLIER_EGRESS = (
        None
        if hosts_by_supplier is None
        else {str(k): frozenset(h.lower() for h in v) for k, v in hosts_by_supplier.items()}
    )
    _EGRESS_REFUSED.clear()


def supplier_egress() -> dict[str, frozenset[str]] | None:
    return None if _SUPPLIER_EGRESS is None else dict(_SUPPLIER_EGRESS)


def _check_egress(supplier_id: str, request: httpx.Request) -> None:
    rule = _SUPPLIER_EGRESS
    if rule is None:
        return
    host = (request.url.host or "").lower()
    if host in rule.get(supplier_id, frozenset()):
        return
    _EGRESS_REFUSED[supplier_id] = _EGRESS_REFUSED.get(supplier_id, 0) + 1
    log.error(
        "supplier %s: refused a call to host %s: not on the baked supplier list for it",
        supplier_id or "(unnamed)",
        host or "(none)",
    )
    raise EgressRefused("host not on the baked supplier list", request=request)


def shared_limits(max_in_flight: int) -> httpx.Limits:
    """The shared (Supabase) client's pool: every request in flight may hold one call, and
    the background work (settlements, usage detail, the reconciler) a few more."""
    n = max(SHARED_MIN_CONNECTIONS, int(max_in_flight) + 32)
    return httpx.Limits(max_connections=n, max_keepalive_connections=n // 2)


def supplier_limits(max_in_flight: int) -> httpx.Limits:
    """A supplier client's pool: twice the admission cap (a request holds one supplier
    connection; an answer read to its end after the buyer left holds one more), so a
    supplier call never waits for a slot."""
    n = max(SUPPLIER_MIN_CONNECTIONS, 2 * int(max_in_flight))
    return httpx.Limits(max_connections=n, max_keepalive_connections=n // 2)


_supplier_limits = supplier_limits(0)


def configure(max_in_flight: int) -> None:
    """Size the supplier clients made from now on for the gateway's admission cap
    (``cli.build_gateway`` calls it before any supplier is built)."""
    global _supplier_limits
    _supplier_limits = supplier_limits(max_in_flight)


def current_supplier_limits() -> httpx.Limits:
    return _supplier_limits


TransportSource = httpx.AsyncBaseTransport | Callable[[], httpx.AsyncBaseTransport] | None


def _transports(source: TransportSource) -> Callable[[], httpx.AsyncBaseTransport | None]:
    """A factory of transports for each (re)build of a client. A factory is used as given.
    A transport instance is used for the first client; each rebuild gets ``fresh()`` of it
    when it has one (``AttestedPinTransport``), else the same object (a transport with no
    pool of its own, such as a test's ``httpx.MockTransport``; ``_rebuild`` says so)."""
    if source is None:
        return lambda: None
    if not isinstance(source, httpx.AsyncBaseTransport):
        return source
    first = [source]

    def make() -> httpx.AsyncBaseTransport:
        if first:
            return first.pop()
        fresh = getattr(source, "fresh", None)
        return fresh() if callable(fresh) else source

    return make


def supplier_client(
    name: str, transport: TransportSource = None, *, supplier_id: str = ""
) -> GuardedClient:
    """A supplier's client: not shielded (an orphaned call would be a paid call nobody
    accounts for), its pool larger than the admission cap lets calls run at once, the
    wait for a connection bounded, rebuilt if its pool ever locks. ``transport``: none (httpx
    makes one, with a pool of ``supplier_limits``), a factory called for every (re)build, or
    an instance (see ``_transports``). ``supplier_id`` is what the sealed gateway's egress
    rule (``restrict_supplier_egress``) holds the client to."""
    limits = _supplier_limits
    make = _transports(transport)

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=make(), timeout=None, limits=limits)

    return GuardedClient(
        name,
        factory,
        shield=False,
        retire_after_s=SUPPLIER_RETIRE_AFTER_S,
        egress_id=supplier_id,
    )


def with_pool_timeout(timeout: httpx.Timeout | float | None) -> httpx.Timeout:
    """``timeout`` with the pool wait bounded by ``POOL_TIMEOUT_S`` (never unbounded)."""
    t = httpx.Timeout(timeout)
    pool = POOL_TIMEOUT_S if t.pool is None else min(t.pool, POOL_TIMEOUT_S)
    return httpx.Timeout(connect=t.connect, read=t.read, write=t.write, pool=pool)


class _Unused(httpx.AsyncBaseTransport):
    """The outer client's transport: never used (``GuardedClient.send`` goes to its inner
    client)."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise RuntimeError("GuardedClient sends through its inner client")


class GuardedClient(httpx.AsyncClient):
    """An ``httpx.AsyncClient`` (same API) whose calls go through an inner client made by
    ``factory`` and replaced by a fresh one when its pool locks up. ``shield``: a caller's
    cancellation never reaches the call (see the module docstring). ``name`` is for logs and
    /health (never a URL or a key)."""

    def __init__(
        self,
        name: str,
        factory: Callable[[], httpx.AsyncClient],
        *,
        shield: bool,
        heal_after_s: float = HEAL_AFTER_S,
        retire_after_s: float = RETIRE_AFTER_S,
        clock: Callable[[], float] = time.monotonic,
        egress_id: str | None = None,
    ) -> None:
        inner = factory()
        # The outer builds requests exactly as the inner would (timeout, headers, base URL);
        # its own transport is never used.
        super().__init__(
            timeout=inner.timeout,
            headers=inner.headers,
            base_url=inner.base_url,
            follow_redirects=inner.follow_redirects,
            transport=_Unused(),
            trust_env=False,
        )
        self.name = name
        self.shield = shield
        # A supplier client's id under the egress rule; None: not a supplier client.
        self.egress_id = egress_id
        self._factory = factory
        self._inner = inner
        self._heal_after_s = heal_after_s
        self._retire_after_s = retire_after_s
        self._clock = clock
        self._tasks: set[asyncio.Task[Any]] = set()
        self._retired: list[httpx.AsyncClient] = []
        # Pool timeouts in a row on the current inner client with no call getting a
        # connection in between, and when the first of them came.
        self._failing = 0
        self._failing_since: float | None = None
        self._last_pool_timeout: float | None = None
        self.pool_timeouts = 0
        self.rebuilds = 0
        self.last_rebuild_at: float | None = None
        self.orphans_closed = 0
        _CLIENTS.add(self)

    # ---------------------------------------------------------------- sending

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:  # type: ignore[override]
        if self.egress_id is not None:
            _check_egress(self.egress_id, request)
        inner = self._inner
        if not self.shield:
            return await self._send_on(inner, request, kwargs)
        task = asyncio.ensure_future(self._send_on(inner, request, kwargs))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The caller went away; the call carries on to its own end (httpx's timeouts).
            # A response nobody will read is closed when it arrives.
            task.add_done_callback(self._close_orphan)
            raise

    async def _send_on(
        self, inner: httpx.AsyncClient, request: httpx.Request, kwargs: dict[str, Any]
    ) -> httpx.Response:
        # The wait for a connection is bounded whatever timeout the caller gave the call.
        t = request.extensions.get("timeout")
        if isinstance(t, dict):
            pool = t.get("pool")
            request.extensions["timeout"] = {
                **t,
                "pool": POOL_TIMEOUT_S if pool is None else min(pool, POOL_TIMEOUT_S),
            }
        try:
            response = await inner.send(request, **kwargs)
        except httpx.PoolTimeout:
            self._pool_timeout(inner)
            raise
        except httpx.TransportError:
            self._got_connection(inner)  # a slot was had; the call failed after it
            raise
        self._got_connection(inner)
        return response

    def _close_orphan(self, task: asyncio.Task[Any]) -> None:
        if task.cancelled() or task.exception() is not None:
            return
        response = task.result()
        if response.is_closed:
            return
        self.orphans_closed += 1
        closing = asyncio.ensure_future(response.aclose())
        self._tasks.add(closing)
        closing.add_done_callback(self._tasks.discard)

    # ---------------------------------------------------------------- healing

    def _got_connection(self, inner: httpx.AsyncClient) -> None:
        if inner is self._inner:
            self._failing, self._failing_since = 0, None

    def _pool_timeout(self, inner: httpx.AsyncClient) -> None:
        now = self._clock()
        self.pool_timeouts += 1
        self._last_pool_timeout = now
        if inner is not self._inner:
            return  # a call on a pool already replaced
        if self._failing_since is None:
            self._failing_since = now
        self._failing += 1
        if self._failing >= 2 and now - self._failing_since >= self._heal_after_s:
            self._rebuild(now)

    def _rebuild(self, now: float) -> None:
        old = self._inner
        try:
            self._inner = self._factory()
        except Exception as e:  # keep the old one rather than none
            log.error("http client %s: rebuild failed (%s)", self.name, type(e).__name__)
            return
        self.rebuilds += 1
        self.last_rebuild_at = now
        failing, self._failing, self._failing_since = self._failing, 0, None
        log.error(
            "http client %s: connection pool exhausted (%d calls in a row found no free "
            "connection for %.0fs); %s (rebuild %d)",
            self.name,
            failing,
            self._heal_after_s,
            "rebuilt, but on the same transport: NO fresh pool (restart fugal-gateway if "
            "this lasts)"
            if _transport_of(self._inner) is _transport_of(old)
            else "rebuilt with a fresh pool",
            self.rebuilds,
        )
        self._retired.append(old)
        task = asyncio.ensure_future(self._retire(old))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _retire(self, old: httpx.AsyncClient) -> None:
        """Close a replaced pool once the calls on it have had time to end; never a
        transport the live client still uses (it is closed with that client)."""
        try:
            await asyncio.sleep(self._retire_after_s)
        finally:
            if old in self._retired:
                self._retired.remove(old)
            if _transport_of(old) is not _transport_of(self._inner):
                try:
                    await old.aclose()
                except Exception as e:
                    log.warning("http client %s: old pool close (%s)", self.name, type(e).__name__)

    # ---------------------------------------------------------------- status

    def troubled(self, now: float | None = None) -> bool:
        """Calls are failing for want of a connection right now, or the pool was rebuilt
        recently: the public /health says degraded."""
        now = self._clock() if now is None else now
        failing = self._failing > 0 and (
            self._last_pool_timeout is not None
            and now - self._last_pool_timeout <= 3 * self._heal_after_s
        )
        rebuilt = (
            self.last_rebuild_at is not None
            and now - self.last_rebuild_at <= DEGRADED_AFTER_REBUILD_S
        )
        return failing or rebuilt

    def status(self, now: float | None = None) -> dict[str, Any]:
        now = self._clock() if now is None else now
        return {
            "pool_timeouts": self.pool_timeouts,
            "failing_in_a_row": self._failing,
            "rebuilds": self.rebuilds,
            "last_rebuild_age_s": None
            if self.last_rebuild_at is None
            else int(now - self.last_rebuild_at),
            "troubled": self.troubled(now),
        }

    # ---------------------------------------------------------------- closing

    async def aclose(self) -> None:
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
        closed: set[int] = set()  # each transport once, however many clients shared it
        for c in [self._inner, *self._retired]:
            if id(_transport_of(c)) in closed:
                continue
            closed.add(id(_transport_of(c)))
            try:
                await c.aclose()
            except Exception as e:
                log.warning("http client %s: close (%s)", self.name, type(e).__name__)
        self._retired = []
        _CLIENTS.discard(self)
        await super().aclose()

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


def _transport_of(client: httpx.AsyncClient) -> Any:
    """The transport (and with it the connection pool) a client sends through."""
    return getattr(client, "_transport", None)


def clients() -> list[GuardedClient]:
    """Every open guarded client in this process."""
    return [c for c in list(_CLIENTS) if not c.is_closed]


def degraded() -> bool:
    """Any client in this process is failing for want of connections, or was rebuilt
    recently (public /health: ``degraded``)."""
    return any(c.troubled() for c in clients())


def status() -> dict[str, Any]:
    """Operator /health: each client's counters, by name (names may repeat: summed)."""
    out: dict[str, Any] = {}
    for c in clients():
        s = c.status()
        prev = out.get(c.name)
        if prev is None:
            out[c.name] = s
        else:
            for k in ("pool_timeouts", "failing_in_a_row", "rebuilds"):
                prev[k] += s[k]
            prev["troubled"] = prev["troubled"] or s["troubled"]
            ages = [
                a for a in (prev["last_rebuild_age_s"], s["last_rebuild_age_s"]) if a is not None
            ]
            prev["last_rebuild_age_s"] = min(ages) if ages else None
    return out


def problems() -> list[str]:
    """Operator /health problems: a client failing for want of connections, or rebuilt; a
    supplier call refused by the sealed gateway's egress rule."""
    out = [
        f"Supplier {sid or '(unnamed)'}: {n} call(s) refused because the host is not on the "
        "baked supplier list for it (fugal_gateway/baked.py): its connection or catalogue "
        "data names a host the image does not allow."
        for sid, n in sorted(_EGRESS_REFUSED.items())
    ]
    for name, s in sorted(status().items()):
        if s["failing_in_a_row"] and s["troubled"]:
            out.append(
                f"HTTP client {name}: {s['failing_in_a_row']} calls in a row found no free "
                f"connection within {POOL_TIMEOUT_S:.0f}s (pool exhausted; it is rebuilt after "
                f"{HEAL_AFTER_S:.0f}s of this). If this lasts: restart fugal-gateway "
                "(the operator runbook, 'Lock-up runbook')."
            )
        if s["rebuilds"] and s["last_rebuild_age_s"] is not None:
            if s["last_rebuild_age_s"] <= DEGRADED_AFTER_REBUILD_S:
                out.append(
                    f"HTTP client {name}: its connection pool was exhausted and rebuilt "
                    f"{s['rebuilds']} time(s), the last {s['last_rebuild_age_s']}s ago. Look "
                    "for a burst or for calls cancelled from outside (the operator runbook, "
                    "'Lock-up runbook')."
                )
    return out


def _seen(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        e = task.exception()
        if e is not None:
            log.warning("a call left to finish on its own failed (%s)", type(e).__name__)


async def wait_without_cancelling(aw: Any, timeout_s: float) -> Any:
    """``aw``'s result if it ends within ``timeout_s``; else ``TimeoutError``, and ``aw`` is
    left running in its own task to end by itself. Where an outer deadline is needed around
    something that makes HTTP calls, this replaces ``asyncio.wait_for``, which cancels it
    (see the module docstring). A caller cancelled meanwhile does not cancel ``aw`` either."""
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
    except asyncio.CancelledError:
        task.add_done_callback(_seen)
        raise
    if not done:
        task.add_done_callback(_seen)
        raise TimeoutError
    return task.result()


def shared_client(name: str, timeout_s: float, max_in_flight: int) -> GuardedClient:
    """The shared client (Supabase, auth, free reads): shielded, sized for the admission
    cap, every phase timed out by httpx itself (pool: ``POOL_TIMEOUT_S``)."""
    limits = shared_limits(max_in_flight)
    timeout = with_pool_timeout(httpx.Timeout(timeout_s))

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, limits=limits)

    return GuardedClient(name, factory, shield=True)


__all__ = [
    "DEGRADED_AFTER_REBUILD_S",
    "EgressRefused",
    "restrict_supplier_egress",
    "supplier_egress",
    "HEAL_AFTER_S",
    "POOL_TIMEOUT_S",
    "GuardedClient",
    "clients",
    "degraded",
    "problems",
    "shared_client",
    "shared_limits",
    "status",
    "configure",
    "current_supplier_limits",
    "supplier_client",
    "supplier_limits",
    "wait_without_cancelling",
    "with_pool_timeout",
]
