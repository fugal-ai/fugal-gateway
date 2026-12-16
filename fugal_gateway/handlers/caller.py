"""Who is calling, behind the per-address limits that protect the auth backend.

Every credential the gateway has not seen costs a call to Supabase. So, ahead of
authentication and per caller address (``Gateway.client_ip``, which believes
``X-Forwarded-For`` only from a trusted proxy):

- an address that has had ``FUGAL_GATEWAY_AUTH_FAILS_PER_MIN`` credentials refused in the
  last minute is answered 429 without asking Supabase;
- at most ``FUGAL_GATEWAY_MAX_RUNNING_UNAUTH`` credential checks run at once per address
  (``billing.exposure``); above that, 429. Only a real check takes a place (2026-12-06,
  launch rehearsal B8a): a request whose credential's verdict is cached, or whose
  credential is already being checked (it waits for that check, ``auth.Authenticator``),
  takes none, so a burst of parallel requests with one key makes one check and is never
  refused for it; a flood of different unknown credentials is limited as before.

A request with no credential at all is a 401 and is not counted as a failure. With the
credit features on, a hotkey-signed request (btauth/1) is a credential like any other: it
goes through the same limits, and a signature that fails verification counts as a refusal.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway.auth import AuthUnavailable, credential_from_headers
from fugal_gateway.contracts.types import Principal
from fugal_gateway.wire.errors import H_RETRY_AFTER, error_body, json_response, rate_limited

from . import wallet

# A credential check takes milliseconds: one that is running is done within a second.
RETRY_AUTH_BUSY_S = 1
MSG_AUTH_DOWN = "sign-in is temporarily unavailable; try again shortly"
MSG_AUTH_FAILS = (
    "too many failed sign-in attempts from this address (at most {limit} a minute); try again later"
)
MSG_TOO_MANY_IP_WAIT = (
    "too many requests from this address waiting for one sign-in check (at most {cap} at "
    "once); try again shortly"
)
MSG_TOO_MANY_IP_CAP = (
    "too many sign-in checks running from this address (at most {cap} at once); try again shortly"
)


class CallerRefused(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        type: str,
        outcome: str,
        headers: dict[str, str] | None = None,
        *,
        code: str | None = None,
        limit: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type
        self.outcome = outcome
        self.headers = dict(headers or {})  # response headers (a hotkey refusal's code)
        self.code = code  # a 429: which limit (error.code)
        self.limit = limit  # a 429: its value (error.limit)

    def response(self) -> Response:
        """The refusal as an answer: a 429 says which limit, its value and when to retry."""
        if self.status == 429 and self.code is not None and self.limit is not None:
            return rate_limited(
                self.message,
                code=self.code,
                limit=self.limit,
                retry_after_s=int(self.headers.get(H_RETRY_AFTER, "1")),
                headers=self.headers,
            )
        return json_response(self.status, error_body(self.message, self.type), self.headers)


def refused_429(message: str, code: str, limit: int, retry_after_s: int) -> CallerRefused:
    """A per-address limit before authentication (429), naming it and when to retry."""
    return CallerRefused(
        429,
        message,
        "rate_limit_error",
        code,
        {H_RETRY_AFTER: str(max(1, int(retry_after_s)))},
        code=code,
        limit=limit,
    )


async def authenticate(gw: Any, request: Request, *, sign_in_message: str) -> Principal:
    """The caller's ``Principal``. Raises ``CallerRefused`` (401, 429 or 503)."""
    presented = credential_from_headers(request.headers) is not None or wallet.has_btauth(
        request.headers
    )
    ip = gw.address_key(request)  # an IPv6 address by its /64
    key = "a|" + ip
    limiter = gw.auth_fail_limiter
    if limiter.blocked(key):
        raise refused_429(
            MSG_AUTH_FAILS.format(limit=limiter.limit),
            "auth_rate_limited",
            limiter.limit,
            limiter.retry_after(key),
        )

    def lookup_slot() -> Any:
        """A place for one real credential check from this address, or the 429."""
        slot = gw.exposure.auth_slot(ip)
        if slot is None:
            cap = gw.exposure.limits.unauth_max_running_per_ip
            raise refused_429(
                MSG_TOO_MANY_IP_CAP.format(cap=cap), "auth_busy", cap, RETRY_AUTH_BUSY_S
            )
        return slot

    def wait_slot() -> Any:
        """A place to wait for another request's lookup of the same credential (bounded
        per address, review 2), or the 429."""
        slot = gw.exposure.auth_wait_slot(ip)
        if slot is None:
            cap = gw.exposure.limits.unauth_max_waiting_per_ip
            raise refused_429(
                MSG_TOO_MANY_IP_WAIT.format(cap=cap), "auth_busy", cap, RETRY_AUTH_BUSY_S
            )
        return slot

    try:
        # A key or session, or (credits on) a hotkey-signed request (handlers.wallet).
        principal = await wallet.resolve_caller(
            gw, request, lookup_slot=lookup_slot, wait_slot=wait_slot
        )
    except AuthUnavailable:
        raise CallerRefused(503, MSG_AUTH_DOWN, "service_error", "auth_unavailable") from None
    except wallet.CallerRefused as e:  # a hotkey signature that failed verification
        gw.auth_fail_limiter.hit(key)
        raise CallerRefused(e.status, e.message, e.type, e.code, e.headers) from None
    if principal is None:
        if presented:  # a refused credential; no credential at all cost nothing
            gw.auth_fail_limiter.hit(key)
        raise CallerRefused(401, sign_in_message, "authentication_error", "authentication_error")
    return principal
