"""Supplier adapters: every upstream behind the frozen ``Supplier`` protocol."""

from .base import (
    BUYER_ERROR_STATUS,
    MASKED_STATUS,
    MSG_RATE_LIMITED,
    MSG_REJECTED,
    MSG_UNAVAILABLE,
    REQUEST_HEADER_ALLOWLIST,
    RESPONSE_HEADER_ALLOWLIST,
    RETRYABLE_STATUS,
    RouteSpec,
    StreamAccount,
    UnpricedError,
    compute_cost,
    error_kind,
    error_message,
    filter_headers,
    retry_after,
    usage_tokens,
)
from .mock import MockScript, MockSupplier
from .openai_compat import CostMode, OpenAICompatSupplier
from .openrouter import OpenRouterSupplier

__all__ = [
    "BUYER_ERROR_STATUS",
    "MASKED_STATUS",
    "MSG_RATE_LIMITED",
    "MSG_REJECTED",
    "MSG_UNAVAILABLE",
    "REQUEST_HEADER_ALLOWLIST",
    "RESPONSE_HEADER_ALLOWLIST",
    "RETRYABLE_STATUS",
    "CostMode",
    "MockScript",
    "MockSupplier",
    "OpenAICompatSupplier",
    "OpenRouterSupplier",
    "RouteSpec",
    "StreamAccount",
    "UnpricedError",
    "compute_cost",
    "error_kind",
    "error_message",
    "filter_headers",
    "retry_after",
    "usage_tokens",
]
