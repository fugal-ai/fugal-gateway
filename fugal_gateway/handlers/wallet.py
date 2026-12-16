"""The credit routes, and hotkey-signed (btauth/1) authentication for the answer routes.

Routes (each exists only while its feature is on; otherwise the app answers 404, as
before):

    GET  /services.json               hotkey requests on. The service document, any origin
    GET  /v1/wallet/balance           hotkey requests on. Signed by the hotkey (btauth/1)
    POST /v1/wallet/link/challenge    stake allowance on. A signed-in browser session
    POST /v1/wallet/link/verify       stake allowance on. A signed-in browser session

Who is calling (``resolve_caller``), on the answer routes:

- an ``Authorization`` or ``x-api-key`` credential is resolved exactly as before, whatever
  else the request carries;
- otherwise, with hotkey requests on and any ``X-Bittensor-*`` header present, the
  request is verified by ``auth.btauth`` (receiver must be this gateway's service
  hotkey; fresh; signature; not a replay) over the RAW body bytes, and becomes a
  ``HOTKEY`` principal billed through ``WalletBilling``;
- otherwise (no credential, or hotkey requests off) the stage 1 answer: 401.

Error bodies are the contract's envelope, ``{"error": {"message", "type"}}``, nothing
added. Each new failure also carries a machine-readable reason in the response header
``X-Fugal-Error-Code`` (table in ``docs/CREDITS_OPERATIONS.md``), so a client can branch
on it without parsing the message. No header value, signature or body is ever logged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway.auth import AuthUnavailable
from fugal_gateway.auth.btauth import (
    AuthError,
    BadSignature,
    MalformedAuth,
    NonceStoreFull,
    ReplayedRequest,
    StaleRequest,
    WrongReceiver,
    target_from_scope,
)
from fugal_gateway.auth.principal import credential_from_headers
from fugal_gateway.billing.supabase import LedgerError, micro_display
from fugal_gateway.contracts.types import Principal, PrincipalKind
from fugal_gateway.credits.service_doc import CORS_HEADERS
from fugal_gateway.credits.stake import LinkError
from fugal_gateway.wire.errors import error_body, json_response, rate_limited
from fugal_gateway.wire.middleware import (
    CODE_BODY_TIMEOUT,
    MAX_BODY,
    MSG_BODY_TIMEOUT,
    TOO_BIG,
    BodyTimeout,
    BodyTooLarge,
    read_body,
    read_json,
)

log = logging.getLogger("fugal_gateway.wallet")

PATH_SERVICES = "/services.json"
PATH_BALANCE = "/v1/wallet/balance"
PATH_LINK_CHALLENGE = "/v1/wallet/link/challenge"
PATH_LINK_VERIFY = "/v1/wallet/link/verify"

H_ERROR_CODE = "x-fugal-error-code"
BTAUTH_PREFIX = "x-bittensor-"

MSG_SIGN_BALANCE = (
    "sign this request with your hotkey (btauth/1), naming this gateway's service hotkey "
    "as the receiver"
)
MSG_SESSION = "sign in on the site to link a wallet"
MSG_SESSION_ONLY = "link a wallet from a signed-in browser session, not with an API key"
MSG_AUTH_DOWN = "sign-in is temporarily unavailable; try again shortly"
MSG_LEDGER_DOWN = "billing is temporarily unavailable; try again shortly"
MSG_RATE = "rate limit exceeded; try again in a minute"

# btauth failure -> (status, error type, X-Fugal-Error-Code). The messages are btauth's
# own, written to be safe for an unauthenticated caller.
_BTAUTH_CODES: tuple[tuple[type[AuthError], str], ...] = (
    (MalformedAuth, "btauth_malformed"),
    (WrongReceiver, "btauth_wrong_receiver"),
    (StaleRequest, "btauth_stale"),
    (BadSignature, "btauth_bad_signature"),
    (ReplayedRequest, "btauth_replayed"),
    (NonceStoreFull, "btauth_busy"),
)


class CallerRefused(Exception):
    """A request that carried hotkey-signature headers and failed verification. The app
    answers ``status`` with the envelope and ``X-Fugal-Error-Code: code``."""

    def __init__(self, status: int, message: str, type: str, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.message = message
        self.type = type
        self.code = code

    @property
    def headers(self) -> dict[str, str]:
        if self.status == 408:  # body_timeout: the unread body is never a next request
            return {H_ERROR_CODE: self.code, "connection": "close"}
        return {H_ERROR_CODE: self.code}

    def response(self) -> Response:
        return json_response(self.status, error_body(self.message, self.type), self.headers)


def _refused(e: AuthError) -> CallerRefused:
    code = next((c for cls, c in _BTAUTH_CODES if isinstance(e, cls)), "btauth_refused")
    if isinstance(e, NonceStoreFull):
        return CallerRefused(503, str(e), "service_error", code)
    return CallerRefused(401, str(e), "authentication_error", code)


def has_btauth(headers: Mapping[str, str]) -> bool:
    """Whether the request carries any ``X-Bittensor-*`` header."""
    return any(str(k).lower().startswith(BTAUTH_PREFIX) for k in headers)


def _credits(gw: Any) -> Any:
    return getattr(gw, "credits", None)


async def raw_body(request: Request, max_bytes: int = MAX_BODY) -> bytes:
    """The exact bytes received, bounded like ``read_json`` (declared length first, then
    counted as it arrives; and in time). Kept on the request, as Starlette's own ``body()``
    keeps it, so ``read_json`` reads the same bytes afterwards. Raises ``CallerRefused``
    (400; 408 ``body_timeout`` when the body does not arrive in time)."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = -1
    if declared < 0 or declared > max_bytes:
        raise CallerRefused(400, TOO_BIG, "invalid_request_error", "body_too_large")
    try:
        body = await read_body(request, max_bytes)
    except BodyTooLarge:
        raise CallerRefused(400, TOO_BIG, "invalid_request_error", "body_too_large") from None
    except BodyTimeout:
        raise CallerRefused(
            408, MSG_BODY_TIMEOUT, "invalid_request_error", CODE_BODY_TIMEOUT
        ) from None
    request._body = body  # Starlette's cache: later stream()/body() calls replay it
    return body


async def verify_hotkey(verifier: Any, request: Request) -> Principal:
    """A ``HOTKEY`` principal for a valid btauth/1 request. Raises ``CallerRefused``."""
    body = await raw_body(request)
    try:
        return verifier.verify(
            request.headers,
            body,
            method=request.method,
            target=target_from_scope(request.scope),
        )
    except AuthError as e:
        raise _refused(e) from None


async def resolve_caller(
    gw: Any,
    request: Request,
    *,
    lookup_slot: Callable[[], Any] | None = None,
    wait_slot: Callable[[], Any] | None = None,
) -> Principal | None:
    """The answer routes' authentication (see the module docstring). With hotkey
    requests off this is ``gw.authenticator.resolve_headers``. Raises
    ``AuthUnavailable`` (503) or ``CallerRefused``.

    ``lookup_slot`` (``handlers.caller``): the per-address check slot. An authenticator
    that shares one lookup per credential (``single_flight``) takes it only for a real
    lookup; any other check (a hotkey signature, another authenticator) takes it for its
    whole duration, as before."""
    credits = _credits(gw)
    verifier = None if credits is None else credits.verifier
    auth = gw.authenticator
    if (
        verifier is None
        or credential_from_headers(request.headers) is not None
        or not has_btauth(request.headers)
    ):
        if lookup_slot is not None and getattr(auth, "single_flight", False):
            return await auth.resolve_headers(
                request.headers, lookup_slot=lookup_slot, wait_slot=wait_slot
            )
        slot = lookup_slot() if lookup_slot is not None else None
        try:
            return await auth.resolve_headers(request.headers)
        finally:
            if slot is not None:
                slot.release()
    slot = lookup_slot() if lookup_slot is not None else None
    try:
        return await verify_hotkey(verifier, request)
    finally:
        if slot is not None:
            slot.release()


# --------------------------------------------------------------------------- routes


async def services_json(gw: Any, request: Request) -> Response:
    """The service document (subtensor ``services.mdx``), readable from any origin."""
    return json_response(200, _credits(gw).service_doc, headers=dict(CORS_HEADERS))


async def wallet_balance(gw: Any, request: Request) -> Response:
    """The signing hotkey's balance. A hotkey with no credit gets one on-demand gamma
    read first (rate limited), as an answer request would."""
    credits = _credits(gw)
    if not has_btauth(request.headers):
        return CallerRefused(
            401, MSG_SIGN_BALANCE, "authentication_error", "btauth_required"
        ).response()
    try:
        principal = await verify_hotkey(credits.verifier, request)
    except CallerRefused as e:
        return e.response()
    try:
        credit = await credits.wallet.balance(principal)
        if (credit or 0) <= 0 and credits.refresher is not None:
            try:
                await credits.refresher(principal.user_id)
            except Exception as e:  # a failed read is not a verdict; the balance stands
                log.warning("on-demand gamma read failed (%s)", type(e).__name__)
            credit = await credits.wallet.balance(principal)
    except LedgerError as e:
        log.warning("wallet balance unreadable (%s)", type(e).__name__)
        return json_response(
            503, error_body(MSG_LEDGER_DOWN, "service_error"), {H_ERROR_CODE: "ledger_unavailable"}
        )
    micro = credit or 0
    return json_response(
        200,
        {
            "hotkey": principal.user_id,
            "service_hotkey": credits.verifier.service_hotkey,
            "account": credit is not None,
            "credit_micro": micro,
            "credit_usd": micro_display(micro),
        },
    )


async def _session(gw: Any, request: Request) -> tuple[Principal | None, Response | None]:
    """The signed-in browser session the wallet-link routes require."""
    try:
        principal = await gw.authenticator.resolve_headers(request.headers)
    except AuthUnavailable:
        return None, json_response(
            503, error_body(MSG_AUTH_DOWN, "service_error"), {H_ERROR_CODE: "auth_unavailable"}
        )
    if principal is None:
        return None, json_response(
            401, error_body(MSG_SESSION, "authentication_error"), {H_ERROR_CODE: "sign_in"}
        )
    if principal.kind is not PrincipalKind.SUPABASE:
        return None, json_response(
            403, error_body(MSG_SESSION_ONLY, "permission_error"), {H_ERROR_CODE: "session_only"}
        )
    limiter = _credits(gw).link_limiter
    key = "l|" + principal.user_id
    if limiter.hit(key):
        return None, rate_limited(
            MSG_RATE,
            code="rate_limited",
            limit=limiter.limit,
            retry_after_s=limiter.retry_after(key),
        )
    return principal, None


def _link_error(e: LinkError) -> Response:
    kind = {403: "permission_error", 503: "service_error"}.get(e.status, "invalid_request_error")
    return json_response(e.status, error_body(e.message, kind), {H_ERROR_CODE: e.code})


async def _link(
    gw: Any, request: Request, act: Callable[[Principal, dict[str, Any]], Any]
) -> Response:
    principal, refusal = await _session(gw, request)
    if refusal is not None or principal is None:
        return refusal  # type: ignore[return-value]
    body, err = await read_json(request)
    if err is not None or body is None:
        return err if err is not None else json_response(400, error_body("bad request"))
    try:
        out = act(principal, body)
        if hasattr(out, "__await__"):
            out = await out
    except LinkError as e:
        return _link_error(e)
    return json_response(200, out)


async def link_challenge(gw: Any, request: Request) -> Response:
    """``{"coldkey"}`` -> the message to sign with that coldkey (and a btcli command)."""
    return await _link(gw, request, _credits(gw).linker.challenge)


async def link_verify(gw: Any, request: Request) -> Response:
    """``{"coldkey", "message", "signature"}`` -> ``{"linked": true, ...}``."""
    return await _link(gw, request, _credits(gw).linker.verify)


# --------------------------------------------------------------------------- CORS


def open_cors(app: Callable[..., Any], paths: frozenset[str] = frozenset({PATH_SERVICES})):
    """Wrap the app so ``paths`` answer any origin with exactly one
    ``Access-Control-Allow-Origin: *``. The browser defences add their own header for a
    listed origin; two values would make a browser refuse the response, so theirs is
    dropped on these paths. A preflight for these paths is answered here."""

    async def wrapper(scope, receive, send):
        if scope["type"] != "http" or scope.get("path", "").rstrip("/") not in paths:
            await app(scope, receive, send)
            return
        if scope.get("method") == "OPTIONS":
            await Response(
                status_code=204,
                headers={**CORS_HEADERS, "access-control-allow-methods": "GET, HEAD, OPTIONS"},
            )(scope, receive, send)
            return

        async def send_open(message):
            if message["type"] == "http.response.start":
                drop = {b"access-control-allow-origin", b"vary"}
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() not in drop]
                headers.append((b"access-control-allow-origin", b"*"))
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, send_open)

    return wrapper


__all__ = [
    "H_ERROR_CODE",
    "PATH_BALANCE",
    "PATH_LINK_CHALLENGE",
    "PATH_LINK_VERIFY",
    "PATH_SERVICES",
    "CallerRefused",
    "has_btauth",
    "link_challenge",
    "link_verify",
    "open_cors",
    "raw_body",
    "resolve_caller",
    "services_json",
    "verify_hotkey",
    "wallet_balance",
]
