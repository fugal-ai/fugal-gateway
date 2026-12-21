"""``GET /v1/tokenomics/live``: the public tokenomics counts (``credits/feed.py``).

Unauthenticated and read-only. The serving process only reads the file control writes
(``<FUGAL_GATEWAY_MINERS_DIR>/tokenomics_live.json``): no chain read and no database read,
ever, on this route. The file is read at most once per ``feed.INTERVAL_S`` (30 s) and the
answer's bytes are kept in memory, so a flood of requests costs a dictionary lookup each;
callers are also limited per address with the public ``/health``'s limiter.

The answer is built from the documented fields only (``feed.KNOWN_FIELDS``): any other
key in the file is dropped, never passed through. The two rule-2 fields
(``buyers_pool_usage_u``, ``demand_fee_share``) are this serving process's own: null while it
charges no demand fee (its switch off, or no usable ``u``), else the ``u`` it admits
requests with and its own ceiling times it (``demand_fields``).

404 (the answer an unknown path gets) when the switch is off, when control has written no
file yet (there is no usable day record), when the file cannot be read or is not a valid
feed, or when control wrote it more than ``feed.STALE_AFTER_S`` (15 minutes) ago: control
is down, and stale numbers are hidden rather than shown as live. It never raises.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway.credits import feed
from fugal_gateway.wire.errors import error_response

log = logging.getLogger("fugal_gateway.tokenomics")

MSG_NOT_FOUND = "not found"  # the same answer as app.MSG_NOT_FOUND (an unknown path)


class FeedFile:
    """The feed file, read at most once per ``ttl_s``; ``body()`` is the answer's bytes or
    None (no file, unreadable, not a valid feed, or written more than ``stale_after_s``
    ago by the ``wall`` clock). Never raises."""

    def __init__(
        self,
        path: str,
        *,
        ttl_s: float = feed.INTERVAL_S,
        stale_after_s: float = feed.STALE_AFTER_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.ttl_s = float(ttl_s)
        self.stale_after_s = float(stale_after_s)
        self._clock = clock
        self._wall = wall
        self._at: float | None = None
        self._body: tuple[bytes, int] | None = None  # (answer, written at, unix seconds)
        self._problem: str | None = None
        self.reads = 0  # file reads (for tests and diagnosis)
        self._doc: dict[str, Any] | None = None
        self._with: tuple[Any, bytes] | None = None  # (demand fields, answer) memo

    def _read(self) -> tuple[bytes, int] | None:
        self.reads += 1
        try:
            with open(self.path, "rb") as f:
                raw = f.read(feed.MAX_BYTES + 1)
        except FileNotFoundError:
            self._problem = None  # not written yet: the normal "hidden" state
            return None
        except OSError as e:
            return self._refuse(f"unreadable ({type(e).__name__})")
        if len(raw) > feed.MAX_BYTES:
            return self._refuse("too large")
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("not an object")
            doc = feed.check_document(feed.without_bad_optional(feed.known_fields(parsed)))
            written_at = feed.utc_seconds(doc["written_at_utc"])
        except (ValueError, TypeError, RecursionError) as e:
            return self._refuse(f"not a valid feed ({type(e).__name__})")
        self._problem = None
        self._doc, self._with = doc, None
        return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode(), written_at

    def _refuse(self, problem: str) -> None:
        if problem != self._problem:  # once per change, not once per read
            log.warning("tokenomics feed: %s is %s; answering 404", self.path, problem)
        self._problem = problem
        return None

    def body(self) -> bytes | None:
        now = self._clock()
        if self._at is None or now - self._at >= self.ttl_s:
            try:
                self._body = self._read()
            except Exception as e:  # noqa: BLE001 - this route never raises
                self._body = self._refuse(f"failed ({type(e).__name__})")
            self._at = now
        if self._body is None:
            return None
        body, written_at = self._body
        if self._wall() - written_at > self.stale_after_s:
            return None  # control stopped writing: hidden, not shown as live
        return body

    def body_with(self, demand: tuple[str | None, str | None]) -> bytes | None:
        """``body()`` with the two rule-2 fields (``buyers_pool_usage_u``,
        ``demand_fee_share``) replaced by what THIS serving process charges now
        (``demand_fields``): control's file says what control computed, serve says whether
        and at what u it charges. Memoised per value, so a flood still costs a lookup."""
        body = self.body()
        if body is None or self._doc is None:
            return body
        memo = self._with
        if memo is not None and memo[0] == (id(self._doc), demand):
            return memo[1]
        doc = {
            **self._doc,
            "buyers_pool_usage_u": demand[0],
            "demand_fee_share": demand[1],
        }
        out = json.dumps(feed.check_document(doc), sort_keys=True, separators=(",", ":"))
        self._with = ((id(self._doc), demand), out.encode())
        return self._with[1]


def demand_fields(gw: Any) -> tuple[str | None, str | None]:
    """The feed's ``buyers_pool_usage_u`` and ``demand_fee_share`` as this serving process
    charges now: both null while its demand-fee switch is off or it holds no usable ``u``
    (no file, stale, unreadable: it is admitting requests with no fee); else ``u`` and
    ``ceiling x u`` from its OWN ceiling (``FUGAL_FEE_CEILING_BPS``). Never raises."""
    from fugal_gateway.billing.demand_fee import share_text

    source = getattr(gw, "demand", None)
    if source is None:
        return None, None
    try:
        status = source.status()
        if status.get("source") != "file":
            return None, None
        u = int(status["u_ppb"])
        ceiling = int(getattr(getattr(gw, "pricing", None), "fee_ceiling_bps", 5_000))
        return feed.fraction(*share_text(u)), feed.fraction(*share_text(u, ceiling))
    except Exception as e:  # noqa: BLE001 - null rather than a wrong figure
        log.warning("tokenomics feed: the demand fee's u is unreadable (%s)", type(e).__name__)
        return None, None


def feed_file_from_env(env: Any) -> FeedFile | None:
    """The serving process's ``FeedFile`` when ``FUGAL_GATEWAY_TOKENOMICS_FEED`` is on and
    the miner state directory is set; None otherwise (the route then 404s)."""
    from fugal_gateway.config import TokenomicsFeedConfig

    cfg = TokenomicsFeedConfig.from_env(env)
    if not cfg.enabled or not cfg.state_dir:
        return None
    return FeedFile(feed.feed_path(os.path.abspath(cfg.state_dir)))


async def live(gw: Any, request: Request) -> Response:
    """``GET /v1/tokenomics/live``."""
    source = getattr(gw, "tokenomics", None)
    if not isinstance(source, FeedFile):
        return error_response(404, MSG_NOT_FOUND, "not_found_error")
    limiter = getattr(gw, "health_limiter", None)
    if limiter is not None:
        from .info import address_of, per_address_refusal

        key = "tk|" + address_of(gw, request)
        if limiter.hit(key):
            return per_address_refusal(gw, key, limiter)
    body = source.body_with(demand_fields(gw))
    if body is None:
        return error_response(404, MSG_NOT_FOUND, "not_found_error")
    return Response(
        body,
        status_code=200,
        media_type="application/json",
        headers={"cache-control": f"public, max-age={int(feed.INTERVAL_S)}"},
    )


__all__ = ["FeedFile", "demand_fields", "feed_file_from_env", "live"]
