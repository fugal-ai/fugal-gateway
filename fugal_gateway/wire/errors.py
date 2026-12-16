"""The error envelope and JSON responses. Shapes frozen in ``docs/WEB_CONTRACT.md``.

Every error, at every status, is ``{"error": {"message": ..., "type": ...}}``.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.responses import Response

# The types listed in tests/fixtures/web/error.json, plus `permission_error`, which the
# fugal-core CORS/Host middleware uses for its 403s (not in the fixture's list; see report).
ERROR_TYPES = frozenset(
    {
        "invalid_request_error",
        "authentication_error",
        "rate_limit_error",
        "not_found_error",
        "service_error",
        "insufficient_credit",
        "not_configured",
        "permission_error",
    }
)

_DEFAULT_TYPE = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "insufficient_credit",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
    503: "not_configured",
}


def default_error_type(status: int) -> str:
    """The usual ``type`` for a status. Anything unlisted that is a 5xx is `service_error`."""
    if status in _DEFAULT_TYPE:
        return _DEFAULT_TYPE[status]
    return "service_error" if status >= 500 else "invalid_request_error"


def error_body(
    message: str,
    type: str | None = None,
    *,
    status: int = 400,
    code: str | None = None,
    limit: int | None = None,
    max_tokens_fit: int | None = None,
    suggestion: str | None = None,
) -> dict[str, Any]:
    """``{"error": {"message", "type"}}``. ``type`` defaults from ``status``. ``code``, a
    machine-readable reason, is added only when given (additive: ``key_limit_reached``,
    ``no_allowed_supplier``); the same value goes in ``X-Fugal-Error-Code``. ``limit`` (a
    429: the value of the limit that was hit), ``max_tokens_fit`` (a 402 worst case: the
    largest ``max_tokens`` that would fit now) and ``suggestion`` (a 404
    ``model_not_found``: the one model id the request obviously meant) are added only when
    given (additive)."""
    err: dict[str, Any] = {"message": message, "type": type or default_error_type(status)}
    if code is not None:
        err["code"] = code
    if limit is not None:
        err["limit"] = int(limit)
    if max_tokens_fit is not None:
        err["max_tokens_fit"] = int(max_tokens_fit)
    if suggestion is not None:
        err["suggestion"] = str(suggestion)
    return {"error": err}


H_RETRY_AFTER = "retry-after"
H_ERROR_CODE = "x-fugal-error-code"


def rate_limited(
    message: str,
    *,
    code: str,
    limit: int,
    retry_after_s: int,
    headers: dict[str, str] | None = None,
) -> Response:
    """A 429 ``rate_limit_error`` that says which limit was hit (``error.code``, also in
    ``X-Fugal-Error-Code``), its value (``error.limit``), and when to retry: ``Retry-After``
    in whole seconds, which the OpenAI and Anthropic SDKs wait for before their retry."""
    return json_response(
        429,
        error_body(message, "rate_limit_error", status=429, code=code, limit=limit),
        headers={
            **(headers or {}),
            H_RETRY_AFTER: str(max(1, int(retry_after_s))),
            H_ERROR_CODE: code,
        },
    )


def json_response(status: int, obj: Any, headers: dict[str, str] | None = None) -> Response:
    """A JSON response serialised the way the old server did (``json.dumps`` defaults)."""
    return Response(
        json.dumps(obj).encode(),
        status_code=status,
        media_type="application/json",
        headers=headers,
    )


def error_response(status: int, message: str, type: str | None = None) -> Response:
    """An error answer: the envelope above at ``status``."""
    return json_response(status, error_body(message, type, status=status))
