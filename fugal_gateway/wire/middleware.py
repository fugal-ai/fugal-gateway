"""Request body reading and the browser defences, as plain ASGI.

Ported from fugal-core (``fugal/serve.py``, Apache-2.0, see NOTICE): ``read_json`` and the
CORS / Host middleware. The production server differed here: it echoed any ``Origin`` with
credentials allowed and had no Host check. The gateway keeps core's stricter rule: no CORS
header unless the origin is listed, and on a loopback bind the Host header must name
loopback (DNS rebinding). Behind Caddy on the real site neither fires: same origin, public
bind.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from fugal_gateway.wire.errors import H_ERROR_CODE, error_body, error_response, json_response

MAX_BODY = 1024 * 1024  # other JSON bodies: at most 1 MB (answers: config max_body_bytes)
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOW_METHODS = "GET, POST, OPTIONS"
# Request headers a browser may send from an allowed origin: the credentials (a session
# or API key, or the six btauth/1 headers of a hotkey-signed request, named as in
# ``auth/btauth.py``) and the buyer's supply choice (``handlers/ask.py``).
BTAUTH_HEADERS = (
    "X-Bittensor-Version",
    "X-Bittensor-Hotkey",
    "X-Bittensor-Receiver",
    "X-Bittensor-Nonce",
    "X-Bittensor-Crypto",
    "X-Bittensor-Signature",
)
SUPPLY_HEADERS = ("X-Fugal-Preset", "X-Fugal-Supply", "X-Fugal-Providers")
ALLOW_HEADERS = ", ".join(
    ("Authorization", "Content-Type", "x-api-key", "anthropic-version")
    + BTAUTH_HEADERS
    + SUPPLY_HEADERS
)
# Response headers a page on an allowed origin may read (a browser hides every header
# that is not listed, whatever the origin): what the answer cost, whether the router
# stood in for an unknown model, the machine-readable error reason, the request id, and how
# long to wait after a 429 or 503 (Retry-After is not CORS-safelisted, so a page on
# https://fugalai.com calling api.fugalai.com could not read it otherwise).
EXPOSE_HEADERS = (
    "X-Fugal-Cost-USD, X-Fugal-Charge-USD, X-Fugal-Held-USD, X-Fugal-Model-Fallback, "
    "X-Fugal-Error-Code, X-Request-Id, Retry-After"
)

TOO_BIG = "empty or oversized request body"

# A request body may pause at most ``FUGAL_GATEWAY_BODY_READ_S`` seconds without a byte
# arriving, and at most ``BODY_TOTAL_FACTOR`` times that in all (review 7, finding 1 and
# review 8, finding 5: 15 s idle / 120 s whole-body cap by default, so a stalled body gives
# its admission slot back in 15 s while an honest slow 1 MB upload has 120 s).
# ``FUGAL_GATEWAY_BODY_READ_S``: the serving process's ``Admission.body_read_s``; this
# default elsewhere (the control process's registry).
DEFAULT_BODY_READ_S = 15.0
BODY_TOTAL_FACTOR = 8.0
CODE_BODY_TIMEOUT = "body_timeout"
MSG_BODY_TIMEOUT = (
    "the request body did not arrive in time; nothing was sent or charged. Send the whole "
    "body with the request"
)


class BodyTooLarge(Exception):
    """The body is longer than allowed (declared or counted)."""


class BodyTimeout(Exception):
    """The body did not arrive in full by the deadline."""


def body_read_s(request: Request) -> float:
    """The deadline for this request's body: its admission's (``FUGAL_GATEWAY_BODY_READ_S``),
    else ``DEFAULT_BODY_READ_S``."""
    state = request.scope.get("state")
    ticket = state.get("admission") if isinstance(state, dict) else None
    limit = getattr(getattr(ticket, "_admission", None), "body_read_s", None)
    return float(limit) if limit else DEFAULT_BODY_READ_S


async def read_body(request: Request, max_bytes: int, total_s: float | None = None) -> bytes:
    """The whole body, counted as it arrives and bounded both by an idle deadline per chunk
    (``body_read_s``, 15 s default) and a looser whole-body cap (``BODY_TOTAL_FACTOR *
    body_read_s``, 120 s default). Raises ``BodyTooLarge`` past ``max_bytes`` and
    ``BodyTimeout`` past either deadline.

    The deadline is a wait on the CLIENT's socket (``receive()``), never on an HTTP client
    call, so it cannot leave a connection pool slot behind (``httpclient.py``; listed in
    ``tests/test_no_outside_cancel.py``). Starlette keeps a body it has read, so a second
    call replays it at once.

    ``total_s`` (2026-12-16, security review): a tighter whole-body deadline for a small
    body (``/v1/route``)."""
    idle_s = body_read_s(request)
    whole_s = BODY_TOTAL_FACTOR * idle_s
    if total_s is not None:
        whole_s = min(whole_s, total_s)
    loop = asyncio.get_running_loop()
    hard_deadline = loop.time() + whole_s
    chunks: list[bytes] = []
    size = 0
    try:
        async with asyncio.timeout(min(idle_s, whole_s)) as cm:
            async for part in request.stream():
                size += len(part)
                if size > max_bytes:
                    raise BodyTooLarge
                if part:
                    chunks.append(part)
                    cm.reschedule(min(loop.time() + idle_s, hard_deadline))
    except TimeoutError:
        raise BodyTimeout from None
    return b"".join(chunks)


def body_timeout_response(headers: dict[str, str] | None = None) -> Response:
    """408 ``invalid_request_error``, ``error.code`` / ``X-Fugal-Error-Code``
    ``body_timeout``: the body did not arrive in time. Nothing was sent or charged. With
    ``Connection: close``: the unread rest of the body must not be read as a next request
    on the same connection (uvicorn closes it after this response)."""
    return json_response(
        408,
        error_body(MSG_BODY_TIMEOUT, "invalid_request_error", status=408, code=CODE_BODY_TIMEOUT),
        headers={**(headers or {}), H_ERROR_CODE: CODE_BODY_TIMEOUT, "connection": "close"},
    )


async def read_json(
    request: Request, max_bytes: int = MAX_BODY, total_s: float | None = None
) -> tuple[dict[str, Any] | None, Response | None]:
    """-> ``(parsed object, None)`` or ``(None, error response)``.

    Bounded twice in size: a Content-Length over the limit is refused before a byte is
    read, and the stream is counted as it arrives so a missing or false length cannot get
    past it. Empty, over-limit, not JSON, or JSON that is not an object are all 400s. And
    bounded in time (``read_body``): a body not in by the deadline is a 408.
    The body is never logged."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        return None, error_response(400, TOO_BIG)
    if declared < 0 or declared > max_bytes:
        return None, error_response(400, TOO_BIG)
    try:
        raw = await read_body(request, max_bytes, total_s)
    except BodyTooLarge:
        return None, error_response(400, TOO_BIG)
    except BodyTimeout:
        return None, body_timeout_response()
    if not raw:
        return None, error_response(400, TOO_BIG)
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # RecursionError: JSON nested deeper than the parser's stack (security review 2026-12-16),
        # a client error like any other malformed body, not a 500.
        return None, error_response(400, "body must be valid JSON")
    if not isinstance(obj, dict):
        return None, error_response(400, "body must be a JSON object")
    return obj, None


def host_name(request: Request) -> str:
    """The Host header without its port: ``[::1]:8090`` -> ``::1``."""
    h = (request.headers.get("host") or "").strip().lower()
    if h.startswith("["):
        return h[1 : h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


def cors_headers(request: Request, cors_origins: Iterable[str]) -> dict[str, str]:
    """CORS response headers for this request, or {} (no Origin, or it is not allowed)."""
    cors = set(cors_origins)
    origin = request.headers.get("origin")
    if not origin or not cors:
        return {}
    if "*" in cors:
        return {"access-control-allow-origin": "*"}
    if origin in cors:
        return {"access-control-allow-origin": origin, "vary": "Origin"}
    return {}


def browser_defences(
    inner: Callable[..., Any],
    *,
    cors_origins: Iterable[str] = (),
    allow_hosts: Iterable[str] = (),
    loopback_bind: bool = False,
) -> Callable[..., Any]:
    """Wrap an ASGI app with the Host check, CORS headers and preflight answers.

    - ``loopback_bind``: refuse (403) any Host that is not loopback or in ``allow_hosts``.
    - CORS headers only for listed origins (or ``*``); a preflight from an unlisted origin
      is a 403 and any other OPTIONS is a 204. A response to a listed origin also says
      which of our response headers the page may read (``EXPOSE_HEADERS``).
    """
    cors = frozenset(cors_origins)
    hosts_ok = LOOPBACK | {h.lower() for h in allow_hosts}

    async def middleware(scope, receive, send):
        if scope["type"] != "http":
            await inner(scope, receive, send)
            return
        request = Request(scope)
        if loopback_bind and host_name(request) not in hosts_ok:
            await error_response(
                403,
                "Host header not allowed; reach this server as localhost, or allow the host",
                "permission_error",
            )(scope, receive, send)
            return
        extra = cors_headers(request, cors)
        if request.method == "OPTIONS":
            if request.headers.get("origin") and not extra:
                await error_response(
                    403,
                    "origin not allowed; list it in the CORS origins to call this API in a browser",
                    "permission_error",
                )(scope, receive, send)
                return
            await Response(
                status_code=204,
                headers={
                    **extra,
                    "access-control-allow-methods": ALLOW_METHODS,
                    "access-control-allow-headers": ALLOW_HEADERS,
                },
            )(scope, receive, send)
            return
        if not extra:
            await inner(scope, receive, send)
            return
        extra["access-control-expose-headers"] = EXPOSE_HEADERS

        async def send_with_cors(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [(k.encode(), v.encode()) for k, v in extra.items()]
                message = {**message, "headers": headers}
            await send(message)

        await inner(scope, receive, send_with_cors)

    return middleware
