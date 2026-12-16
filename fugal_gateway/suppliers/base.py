"""Shared machinery for supplier adapters: usage parsing, retry and masking rules, the
stream account, an SSE decoder, and the OpenAI-wire base class both HTTP adapters use.

Ported in part from fugal-core (Apache-2.0, https://github.com/fugal-ai/fugal-core):
``StreamAccount`` and the streaming loop of ``worker_stream`` (fugal/serve.py), the retry
rule of ``or_request`` and the idea of ``call_cost`` (fugal/router.py). ``usage_tokens``,
``retry_after``, the masked statuses and the header allowlists are adapted from
fugal-bot's modelproxy (MIT, Copyright 2026 Fugal AI).

Rules every adapter here keeps:

- ``stream`` never raises. A failure is one ``ERROR`` delta whose text is a fixed, masked
  message (never an upstream body, never an exception string, which can carry headers).
  ``retryable`` is true only when nothing has been yielded yet.
- Exactly one of ``DONE`` or ``ERROR`` ends the iteration.
- The key is read at call time, from its key file (one per supplier, mode 600) or from the
  environment by the NAME of the variable. It is never stored on the adapter, logged, or
  put into an exception or delta.
- Request and response bodies are never logged.
- Money never passes through a float: a reported cost is parsed from the raw bytes of the
  usage frame with ``money.json_number_to_pico``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import decimal
import email.utils
import json
import logging
import os
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from fugal_gateway.contracts.money import (
    MoneyError,
    PriceRow,
    Usage,
    json_number_to_pico,
    pico_to_usd_text,
    price_for_size,
    usd_text_to_pico,
)
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
    supplier_account,
)

from .rules import NO_RULES, RequestRules
from .status import KEY_NOT_SET, UNREACHABLE, SupplierStatus, class_for_status

log = logging.getLogger("fugal_gateway.suppliers")

# --------------------------------------------------------------------------- statuses

# Statuses worth asking again (before the first byte only). From fugal-core or_request.
RETRYABLE_STATUS = frozenset({408, 409, 429, 500, 502, 503, 504})

# Statuses that say something about OUR upstream account (its key, balance or rate limit),
# not about the buyer's request. The buyer gets a plain 503 with MSG_UNAVAILABLE, never a
# quota or key error. From modelproxy GATEWAY_MASKED_STATUS.
MASKED_STATUS = frozenset({401, 402, 403, 429, 503})

# Statuses that say the BUYER's request is wrong (a prompt over the context window, an
# invalid tool schema, a model the upstream does not know for this request, a body too
# large). Not retried, no fallback to another route, no health penalty: the next route
# would refuse the same request, and counting it against the route would let one buyer
# take a route out of rotation for everybody. The buyer gets a 400 with MSG_REJECTED,
# never the upstream's text (it can echo the prompt).
BUYER_ERROR_STATUS = frozenset({400, 404, 413, 422})

# Gateway-side classes whose buyer-error status may be about the ROUTE, not the request: a
# marketplace, reseller or host maps the product to its own model id and accepts its own
# subset of parameters, so a wrong id there or a parameter it does not take is a 400/404/422
# a maker (the model's own API) or the pinned aggregator would not give. For these the
# status is ``MSG_REJECTED_ON_ROUTE``: one other route is tried with the same request; if
# it refuses too the buyer is told their request was refused (400 ``MSG_REJECTED``), and if
# it serves, the refusing route is marked failed (handlers/run.py, ``_note_rejections``),
# so a broken route leaves selection through its circuit instead of staying first.
ROUTE_REJECT_CLASSES = frozenset(
    {SupplierClass.MARKETPLACE, SupplierClass.RESELLER, SupplierClass.HOST}
)

MSG_UNAVAILABLE = "The model provider is not available at the moment"
# An upstream 429. Internal only: the buyer is shown MSG_UNAVAILABLE (masked, as before);
# the gateway marks the route saturated (sorted last), not failed.
MSG_RATE_LIMITED = "The model provider is rate limiting requests at the moment"
MSG_REJECTED = (
    "The model provider rejected this request as invalid (for example, the prompt is longer "
    "than the model's context window, or a tool definition is not accepted)"
)
MSG_NOT_CONFIGURED = "The model provider is not configured"
# The upstream named a different model than the one asked for, seen before any byte reached
# the buyer, on a route whose echo is gated (``stream.relay.Relay(echo_gate=True)``): the
# call is stopped, not billed, counted against the route, and the next route is tried.
MSG_WRONG_MODEL = "The model provider answered with a different model than the one asked for"
MSG_UNREACHABLE = "The model provider could not be reached"
MSG_INTERRUPTED = "The model provider's answer was interrupted"
# A miner route whose upstream the relay list marks as holding back the stream's end until
# its verdict (``refuse_own_key_replies``: OpenRouter, a "verdict route"). Neither is ever a
# complete answer. MSG_RELAY_CUT: the relay said it cut the stream (its ``fugal_relay_cut``
# event); the worker's fault. MSG_UNVERIFIED_END: the stream ended with neither ``[DONE]``
# nor that event (a network break, a read timeout): an ordinary transport failure.
MSG_RELAY_CUT = "The relay cut the model provider's answer"
MSG_UNVERIFIED_END = "The model provider's answer broke off before it was verified"
# The relay's cut marker on a verdict route: ``event: fugal_relay_cut`` with data
# ``{"reason": <one of these>}`` and nothing else, written just before it closes.
RELAY_CUT_EVENT = b"fugal_relay_cut"
RELAY_CUT_REASONS = frozenset({"own_key_reply_refused", "own_key_unverified"})
RELAY_CUT_SENTINEL = b"\x00fugal_relay_cut:"
MSG_UPSTREAM_ERROR = "The model provider returned an error"
MSG_BAD_RESPONSE = "The model provider sent a response that could not be read"
MSG_INTERNAL = "Internal error while calling the model provider"
# A route that cannot carry this request's settings (a reasoning setting its provider does
# not document): not the supplier's failure and not the buyer's mistake. Another route is
# tried, nothing is penalised; the buyer is shown MSG_UNAVAILABLE if none can.
MSG_CANNOT_CARRY = "The model provider on this route cannot carry the requested settings"
# A Verified request on a route the gateway attests itself (``route.attested_by``) whose
# pinned connection is not available (no verified key, or another key presented). Like
# MSG_CANNOT_CARRY: another (verified) route is tried and NOTHING is marked, so the
# attestation state never moves the route's or the supplier's circuit, which the other
# presets share. The buyer is shown MSG_UNAVAILABLE if no route can serve.
MSG_NOT_ATTESTED = "The model provider's attested connection is not available"
# A provider's own 400 through a miner relay, or a buyer-error status from a gateway-side
# marketplace, reseller or host (``ROUTE_REJECT_CLASSES``): the request may be fine on
# another route (that account may not accept the model id or a parameter). Tried once
# elsewhere; only if that route refuses it too is it the buyer's error (MSG_REJECTED).
MSG_REJECTED_ON_ROUTE = "The model provider on this route rejected the request"
# A zero-retention aggregator route (``SupplierRoute.zdr_request``) whose aggregator has no
# zero-data-retention endpoint for the model right now (it answered 404). Like
# MSG_CANNOT_CARRY: the next route of the selection (also zero-retention) is tried and
# nothing is marked; with none left the request fails (never an answer served without the
# restriction). Since 2026-12-14 no buyer input selects such routes (presets were removed).
MSG_NO_ZDR_ENDPOINT = "The model provider has no zero-retention endpoint for this model"
# A plain aggregator route sent with the official price as its price limit
# (``provider.max_price``, review 8) that the aggregator refused (it answered 404: no
# endpoint at or under the limit), or that cannot be sent because the route has no
# official row to limit it by. Like MSG_NO_ZDR_ENDPOINT: nothing was served or billed, the
# next route is tried and nothing is marked; with none left the buyer gets 503
# MSG_UNAVAILABLE (masked), never an answer from a dearer host.
MSG_NO_ENDPOINT_AT_PRICE = (
    "The model provider has no endpoint at or under the official price for this model"
)

# Request headers that may be passed from a buyer to an upstream, and response headers that
# may be passed back. Everything else (credentials, cookies, forwarding addresses, the
# upstream account's organisation and rate-limit state) stays on its own side.
REQUEST_HEADER_ALLOWLIST = frozenset({"content-type", "accept", "user-agent"})
RESPONSE_HEADER_ALLOWLIST = frozenset({"content-type", "cache-control", "date", "x-request-id"})

USER_AGENT = "fugal-gateway/0.0.1"
MAX_BODY_BYTES = 16 * 1024 * 1024  # a non-streamed answer larger than this is refused
MAX_EVENT_BYTES = 4 * 1024 * 1024  # one SSE event larger than this is dropped


def error_message(status: int) -> str:
    """The ERROR delta text for an upstream HTTP status. Masked statuses say nothing about
    what went wrong; a buyer error is the fixed MSG_REJECTED; a 429 is MSG_RATE_LIMITED
    (shown to the buyer as MSG_UNAVAILABLE); others name only the status code, never the
    body."""
    if status == 429:
        return MSG_RATE_LIMITED
    if status in BUYER_ERROR_STATUS:
        return MSG_REJECTED
    if status in MASKED_STATUS:
        return MSG_UNAVAILABLE
    return f"{MSG_UPSTREAM_ERROR} (status {status})"


class ErrorKind:
    """What an ERROR delta's (fixed) text says about whose fault it was. ``Delta`` is a
    frozen contract with no room for a reason code, and every adapter's error text is one
    of the constants above, so the text is the discriminator."""

    BUYER = "buyer"  # the request is wrong: 400 to the buyer, no fallback, no penalty
    SATURATED = "saturated"  # 429: mark the route saturated, fall back, no failure
    SKIP = "skip"  # this route cannot carry the request: fall back, no mark at all
    ROUTE_REJECTED = "route_rejected"  # a relay provider's 400: one more route, no mark
    FAILURE = "failure"  # everything else: the supplier (or our account there) failed


def error_kind(text: str | None) -> str:
    if text == MSG_REJECTED:
        return ErrorKind.BUYER
    if text == MSG_RATE_LIMITED:
        return ErrorKind.SATURATED
    if text in (MSG_CANNOT_CARRY, MSG_NOT_ATTESTED, MSG_NO_ZDR_ENDPOINT, MSG_NO_ENDPOINT_AT_PRICE):
        return ErrorKind.SKIP
    if text == MSG_REJECTED_ON_ROUTE:
        return ErrorKind.ROUTE_REJECTED
    return ErrorKind.FAILURE


def buyer_message(text: str) -> str:
    """The text the buyer is shown for an ERROR delta's text: a rate limit is masked."""
    if text == MSG_REJECTED_ON_ROUTE:
        return MSG_REJECTED
    return (
        MSG_UNAVAILABLE
        if text
        in (
            MSG_RATE_LIMITED,
            MSG_CANNOT_CARRY,
            MSG_NOT_ATTESTED,
            MSG_NO_ZDR_ENDPOINT,
            MSG_NO_ENDPOINT_AT_PRICE,
        )
        else text
    )


# Errors an adapter yields only after the upstream answered 200: the upstream accepted the
# call and may have charged for it, even if no text or usage frame arrived.
ACCEPTED_ERRORS = frozenset(
    {MSG_INTERRUPTED, MSG_RELAY_CUT, MSG_UNVERIFIED_END, MSG_UPSTREAM_ERROR, MSG_BAD_RESPONSE}
)


def reasoning_delta(text: str, model_echo: str | None = None) -> Delta:
    """A reasoning fragment from the upstream. ``DeltaKind`` is frozen and has no reasoning
    kind, so it travels as a USAGE delta without token counts: never relayed to the buyer,
    but counted as output the upstream produced (it did the work, and charges for it)."""
    return Delta(kind=DeltaKind.USAGE, usage=None, text=text, model_echo=model_echo)


def is_progress(d: Delta) -> bool:
    """A reasoning fragment (see ``reasoning_delta``): work done, nothing for the buyer.
    It does not count as "yielded" for the retry rule, because the buyer has seen nothing."""
    return d.kind is DeltaKind.USAGE and d.usage is None


def _reasoning_text(delta: Mapping[str, Any]) -> str:
    """The reasoning text in one streamed delta: ``reasoning`` (OpenRouter) or
    ``reasoning_content`` (DeepSeek, vLLM), else the text of ``reasoning_details``."""
    for key in ("reasoning", "reasoning_content"):
        v = delta.get(key)
        if isinstance(v, str) and v:
            return v
    parts = []
    details = delta.get("reasoning_details")
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict):
                for key in ("text", "summary"):
                    v = item.get(key)
                    if isinstance(v, str):
                        parts.append(v)
    return "".join(parts)


def filter_headers(headers: Mapping[str, str] | Iterable[tuple[str, str]], allow: Iterable[str]):
    """Only the allowlisted headers, names lower-cased."""
    allowed = {a.lower() for a in allow}
    items = headers.items() if isinstance(headers, Mapping) else headers
    return {k.lower(): v for k, v in items if k.lower() in allowed}


# --------------------------------------------------------------------------- usage


PROMPT_COUNTS = ("detect", "in", "out")


def usage_tokens(obj: Any, reads: str = "detect", writes: str = "detect") -> Usage | None:
    """Token counts from an OpenAI-style object, or None if it carries no usage.

    ``reads`` and ``writes`` (2026-12-05, review of 92660d3): whether this supplier's
    ``prompt_tokens`` counts its cache reads and cache writes, pinned per supplier once a
    paid release check has shown it (``FUGAL_GATEWAY_PROMPT_TOKENS``): ``in`` (counted:
    clamped to the prompt), ``out`` (not counted: added to it), or ``detect`` (the default:
    the rules below, which take the reading with the fewest tokens that fits the counts).

    Understands Chat Completions (``usage.prompt_tokens`` / ``completion_tokens``) and the
    Responses API (``usage.input_tokens`` / ``output_tokens``, also nested under
    ``response``). Cached prompt tokens are read from the first field present of:
    ``prompt_tokens_details.cached_tokens`` (OpenAI, Chutes, vLLM),
    ``input_tokens_details.cached_tokens`` (Responses API), ``prompt_cache_hit_tokens``
    (DeepSeek), ``cache_read_input_tokens`` (Anthropic style), top-level ``cached_tokens``.
    Cached tokens are part of the prompt and are clamped to it.

    Cache WRITES (2026-12-05): ``prompt_tokens_details.cache_write_tokens`` (OpenRouter,
    Engy: "Tokens written to cache", https://openrouter.ai/docs/api/api-reference/chat/
    send-chat-completion-request read 2026-12-04), else top-level ``cache_write_tokens``,
    else ``cache_creation_input_tokens`` (Anthropic style); the 1-hour part from an
    Anthropic-style ``cache_creation.ephemeral_1h_input_tokens``. Writes are part of the
    prompt too (the OpenAI convention: ``prompt_tokens`` counts everything) and are clamped
    to what is left of it after the reads; when they do not fit in it, the supplier's
    ``prompt_tokens`` is read as EXCLUDING the writes (Anthropic's convention) and the input
    is the prompt plus the writes (2026-12-05).
    """
    if reads not in PROMPT_COUNTS or writes not in PROMPT_COUNTS:
        raise ValueError(f"reads and writes are one of {PROMPT_COUNTS}")
    writes_mode = writes
    if not isinstance(obj, dict):
        return None
    u = obj.get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("response"), dict):
        u = obj["response"].get("usage")
    if not isinstance(u, dict):
        return None

    def n(*names: str) -> int | None:
        for name in names:
            v = u.get(name)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                return v
        return None

    def cached_count() -> int:
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = u.get(key)
            v = details.get("cached_tokens") if isinstance(details, dict) else None
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                return v
        return n("prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens") or 0

    prompt = n("prompt_tokens", "input_tokens")
    completion = n("completion_tokens", "output_tokens")
    total = n("total_tokens")
    if completion is None:
        # No output count: the reasoning count, when given, is output the provider made
        # (on this wire completion tokens include reasoning, so it is a lower bound).
        r = reasoning_tokens(u)
        if r is not None:
            completion = r
    if prompt is None and completion is None:
        if total is None:
            return None
        return Usage(input_tokens=total)
    if prompt is None:
        prompt = max(0, total - completion) if total is not None else 0
    if completion is None:
        completion = max(0, total - prompt) if total is not None else 0
    cached = cached_count()
    if reads == "out":
        prompt += cached  # pinned: this supplier's prompt count excludes its cache reads
    elif reads == "in":
        cached = min(cached, prompt)  # pinned: included, so never more than the prompt
    elif cached > prompt:
        # More read from the cache than the prompt count can contain: this supplier's
        # prompt count EXCLUDES its cache reads (Anthropic's convention): the whole input is
        # the prompt plus the reads (2026-12-05, review of 571799e: clamping billed the
        # reads as nothing, at the house's cost). The reading that fits the counts with the
        # fewest tokens is taken, so a customer is never counted more than was reported.
        prompt += cached

    def write_counts() -> tuple[int, int]:
        details = u.get("prompt_tokens_details")
        v = details.get("cache_write_tokens") if isinstance(details, dict) else None
        if not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
            v = n("cache_write_tokens", "cache_creation_input_tokens")
        hour = 0
        creation = u.get("cache_creation")
        if isinstance(creation, dict):
            h = creation.get("ephemeral_1h_input_tokens")
            hour = h if isinstance(h, int) and not isinstance(h, bool) and h >= 0 else 0
        return v or 0, hour

    writes, hour = write_counts()
    if writes_mode == "out":
        prompt += writes  # pinned: this supplier's prompt count excludes its cache writes
    elif writes_mode == "in":
        writes = min(writes, prompt - cached)  # pinned: included, within the prompt
    elif writes > prompt - cached:
        # More written than the prompt holds after the reads: this supplier's prompt count
        # EXCLUDES its cache writes (Anthropic's own convention, seen on OpenAI-shaped
        # wires too). The whole input is the prompt plus the writes (2026-12-05, review of
        # 89ca858: clamping billed a full write as a few plain tokens). Never more than the
        # supplier said was used, so never above the official price of it.
        prompt += writes
    return Usage(
        input_tokens=prompt,
        output_tokens=completion,
        cached_tokens=cached,
        cache_write_tokens=writes,
        cache_write_1h_tokens=min(hour, writes),
    )


def retry_after(
    headers: Mapping[str, str], *, now: Callable[[], float] = time.time
) -> float | None:
    """Seconds the upstream asks us to wait (``retry-after-ms``, or ``Retry-After`` as
    seconds or an HTTP date), or None if it does not say."""
    try:
        ms = headers.get("retry-after-ms")
        if ms is not None:
            return max(0.0, float(ms) / 1000)
        raw = (headers.get("retry-after") or "").strip()
        if not raw:
            return None
        if re.fullmatch(r"\d+(\.\d+)?", raw):
            return float(raw)
        when = email.utils.parsedate_to_datetime(raw)
        if when.tzinfo is None:
            import datetime

            when = when.replace(tzinfo=datetime.UTC)
        return max(0.0, when.timestamp() - now())
    except (ValueError, TypeError, OverflowError):
        return None


def reported_cost_text(frame: bytes, key: str = "cost") -> str | None:
    """The supplier-reported cost in ``frame`` as exact decimal dollar text, or None.

    Read from the raw bytes with ``json_number_to_pico`` (never through a float). The usage
    object is searched first, so a ``"<key>"`` elsewhere in the frame cannot shadow it.
    The text is ``pico_to_usd_text`` of the parsed amount, so it round-trips exactly.
    """
    try:
        at = frame.rfind(b'"usage"')
        pico = json_number_to_pico(frame[at:], key) if at >= 0 else None
        if pico is None:
            pico = json_number_to_pico(frame, key)
    except MoneyError:
        log.warning("reported cost under %r is not a plain decimal; ignored", key)
        return None
    return None if pico is None else pico_to_usd_text(pico)


class DeclinedNow(RuntimeError):
    """Building a call's body found the route cannot be called at this instant (a state
    that changed since the check before it); ``message`` is what the call declines with."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(detail or message)
        self.message = message


class UnpricedError(ValueError):
    """A cost was needed but the route has neither a reported cost nor a price row."""


def compute_cost(route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
    """What a call cost us (the idea of fugal-core ``call_cost``).

    A reported cost wins when the route is REPORTED and the supplier sent one. Otherwise the
    route's price row prices the token counts (source PRICED). With neither, raises
    ``UnpricedError``: no rate is ever invented.
    """
    if route.cost_source is CostSource.REPORTED and raw_cost is not None:
        return Cost(pico=usd_text_to_pico(raw_cost), source=CostSource.REPORTED)
    if route.price is None:
        raise UnpricedError(f"route {route.route_id} has no reported cost and no price row")
    # At the rates for the request's size: the long-context rates above the row's
    # threshold (2026-12-15), as the supplier itself charges.
    return Cost(pico=price_for_size(route.price, usage), source=CostSource.PRICED)


# --------------------------------------------------------------------------- stream account


# A USAGE delta whose frame gave only a total (no input/output split): ``usage`` then holds
# the total as ``input_tokens`` (``usage_tokens``) and ``text`` carries this marker, so the
# accounts never bill it as a split.
USAGE_TOTAL_ONLY = "usage:total_only"
# A USAGE delta whose frame's reasoning detail exceeds its output count (recorded only).
USAGE_INCONSISTENT = "usage:details_inconsistent"
# A USAGE delta whose frame EXPLICITLY reports nothing used: zero input and zero output
# tokens, both given, together with an explicit cost of zero (an upstream that reports
# its cost per call). Settled at zero when nothing else was reported and no content came
# (``supplier_reported_nothing_used``, docs/CONTRACTS.md section 4).
USAGE_ZERO_REPORTED = "usage:zero_reported"
# A supplier's end-of-stream receipt broke a promise (``suppliers/receipts.py``): the
# answer is rejected like a wrong model echo (``StreamResult.model_mismatch``).
USAGE_RECEIPT_REJECTED = "usage:receipt_rejected"
# The same, where the broken promise was zero retention on a zero-retention route.
USAGE_RECEIPT_ZDR_REFUTED = "usage:receipt_zdr_refuted"


def usage_marker(obj: Any, frame: bytes | None = None) -> str:
    """The ``text`` of a USAGE delta for frame ``obj`` (its raw bytes ``frame``, for the
    cost): one of the markers above, or empty."""
    if total_only(obj):
        return USAGE_TOTAL_ONLY
    if frame is not None and explicit_zero_report(obj, frame):
        return USAGE_ZERO_REPORTED
    return USAGE_INCONSISTENT if details_inconsistent(obj) else ""


def _zero_text(text: str) -> bool:
    try:
        d = decimal.Decimal(text.strip())
    except (decimal.InvalidOperation, ValueError):
        return False
    return d.is_finite() and d == 0


def _counted_key(key: Any) -> bool:
    k = str(key).lower()
    return "token" in k or "cost" in k


def _all_zero(v: Any, *, counted: bool) -> bool:
    """Every number in ``v`` (at any depth) is zero; booleans and nulls are not numbers.
    Text counts only under a token or cost field (``counted``), where it must be decimal
    text equal to zero."""
    if v is None or isinstance(v, bool):
        return True
    if isinstance(v, (int, float, decimal.Decimal)):
        return v == 0
    if isinstance(v, str):
        return not counted or _zero_text(v)
    if isinstance(v, dict):
        return all(_all_zero(x, counted=counted or _counted_key(k)) for k, x in v.items())
    if isinstance(v, list):
        return all(_all_zero(x, counted=counted) for x in v)
    return False


def _costs_zero(v: Any) -> bool:
    """Every field of ``v`` (at any depth) whose name mentions a cost is zero."""
    if isinstance(v, dict):
        return all(
            _all_zero(x, counted=True) if "cost" in str(k).lower() else _costs_zero(x)
            for k, x in v.items()
        )
    if isinstance(v, list):
        return all(_costs_zero(x) for x in v)
    return True


def explicit_zero_report(obj: Any, frame: bytes) -> bool:
    """Whether a frame says, explicitly, that the call used and cost nothing, and reports
    nothing else. All of:

    - its usage gives input tokens 0 AND output tokens 0: at least one field of each pair
      (``prompt_tokens``/``input_tokens``, ``completion_tokens``/``output_tokens``)
      present as the integer 0, and every alias present is 0 (``{prompt_tokens: 0,
      input_tokens: 7}`` is not a zero);
    - every numeric field of the usage object, at any depth, is zero: totals, reasoning,
      cached, cache-read and cache-creation, image and audio counts, and the cost fields
      (``cost_details.upstream_inference_cost`` and the rest); a token or cost field given
      as text must be decimal text equal to zero;
    - every cost field anywhere in the frame is zero (the same test);
    - a ``cost`` of exactly zero is given (a frame without a cost, from an upstream that
      reports none, never qualifies).

    Numbers are read from the raw bytes as decimals, never through a float."""
    if not isinstance(obj, dict):
        return False
    try:
        exact = json.loads(frame, parse_float=decimal.Decimal)
    except ValueError:
        return False
    if not isinstance(exact, dict):
        return False
    u = exact.get("usage")
    if not isinstance(u, dict) and isinstance(exact.get("response"), dict):
        u = exact["response"].get("usage")
    if not isinstance(u, dict):
        return False

    def zero(*names: str) -> bool:
        found = [u[name] for name in names if name in u]
        return bool(found) and all(
            isinstance(v, int) and not isinstance(v, bool) and v == 0 for v in found
        )

    if not (zero("prompt_tokens", "input_tokens") and zero("completion_tokens", "output_tokens")):
        return False
    if not _all_zero(u, counted=False) or not _costs_zero(exact):
        return False
    text = reported_cost_text(frame, "cost")
    if text is None:
        return False
    try:
        return usd_text_to_pico(text) == 0
    except MoneyError:
        return False


def reasoning_tokens(u: Mapping[str, Any]) -> int | None:
    """``completion_tokens_details.reasoning_tokens`` (or the Responses API's
    ``output_tokens_details``) of a usage object, when given."""
    for key in ("completion_tokens_details", "output_tokens_details"):
        details = u.get(key)
        v = details.get("reasoning_tokens") if isinstance(details, dict) else None
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return None


def details_inconsistent(obj: Any) -> bool:
    """Whether a frame's reasoning detail exceeds its own output count. On the OpenAI wire
    completion tokens include reasoning by convention, so that is an inconsistency in
    the provider's report: recorded, never a fault, never billed above the completion
    count (what the provider bills)."""
    u = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(u, dict):
        return False
    r = reasoning_tokens(u)
    c = u.get("completion_tokens", u.get("output_tokens"))
    return isinstance(c, int) and not isinstance(c, bool) and r is not None and r > c


def total_only(obj: Any) -> bool:
    """Whether an object's usage gives only ``total_tokens``."""
    if not isinstance(obj, dict):
        return False
    u = obj.get("usage")
    if not isinstance(u, dict) and isinstance(obj.get("response"), dict):
        u = obj["response"].get("usage")
    if not isinstance(u, dict):
        return False
    names = ("prompt_tokens", "input_tokens", "completion_tokens", "output_tokens")
    return not any(isinstance(u.get(n), int) and not isinstance(u.get(n), bool) for n in names)


def choice_stop_sequence(choice: Mapping[str, Any]) -> str | None:
    """Whether an OpenAI-shaped choice that ended ``stop`` ended at a stop sequence, and
    which: OpenRouter's ``native_finish_reason`` ``stop_sequence`` (the text, when it is
    not given: ""), or vLLM's ``stop_reason`` holding the matched string. None when the
    provider does not say (OpenAI itself ends both ways with ``stop``)."""
    if choice.get("finish_reason") != "stop":
        return None
    matched = choice.get("stop_reason")
    if isinstance(matched, str) and matched:
        return matched
    if choice.get("native_finish_reason") == "stop_sequence":
        return ""
    return None


class StreamAccount:
    """What one streamed call accumulates as deltas arrive: the usage frame (most suppliers
    send it in their LAST chunk), the reported cost text, the model echo, the finish reason,
    and tool-call fragments, which stream as index-keyed pieces that must be concatenated
    before a client can act on them. Ported from fugal-core ``StreamAccount``."""

    def __init__(self) -> None:
        self.usage: Usage | None = None  # the last credible frame (input above zero)
        # That frame as detection reads it, when a pinned prompt count read it differently.
        self.usage_detected: Usage | None = None
        self.raw_cost: str | None = None  # that frame's reported cost
        self.total_only: int | None = None  # the last total-only frame's total
        self.output_hint = 0  # output reported by frames that are not credible
        self.frames = 0  # usage frames seen, credible or not
        self.details_inconsistent = False  # the billed frame's reasoning > its output
        # A frame reported, explicitly, zero input, zero output and a zero cost
        # (``USAGE_ZERO_REPORTED``). Counts only when no credible frame arrives.
        self.zero_reported = False
        # The supplier's receipt broke a promise (USAGE_RECEIPT_REJECTED), zero retention
        # among them (USAGE_RECEIPT_ZDR_REFUTED).
        self.receipt_rejected = False
        self.zdr_refuted = False
        self.model_echo: str | None = None
        self.finish_reason: str | None = None
        self.stop_sequence: str | None = None
        self._tcalls: dict[int, dict[str, Any]] = {}

    def observe(self, d: Delta) -> None:
        if d.model_echo and self.model_echo is None:
            self.model_echo = d.model_echo
        if d.finish_reason:
            self.finish_reason = d.finish_reason
        if d.stop_sequence is not None:
            self.stop_sequence = d.stop_sequence
        if d.kind is DeltaKind.USAGE and d.text in (
            USAGE_RECEIPT_REJECTED,
            USAGE_RECEIPT_ZDR_REFUTED,
        ):
            self.receipt_rejected = True
            self.zdr_refuted = self.zdr_refuted or d.text == USAGE_RECEIPT_ZDR_REFUTED
            return
        if d.kind is DeltaKind.USAGE and d.usage is not None:
            self.frames += 1
            u = d.usage
            if d.text == USAGE_TOTAL_ONLY:
                # A total with no split: never split by guess. Kept only as a fallback
                # (the call is then estimated, with it as a floor).
                self.total_only = u.input_tokens
            elif u.input_tokens > 0:
                # The last credible frame, whole: its counts and its reported cost
                # together, never fields mixed from different frames.
                self.usage, self.raw_cost = u, d.raw_cost
                self.usage_detected = d.usage_detected
                self.details_inconsistent = d.text == USAGE_INCONSISTENT
            else:
                # Zero input is not a count of the call (every call sends a prompt); its
                # output count, if any, is kept for an estimate. Unless the frame says,
                # explicitly and with its cost, that nothing was used (see the marker).
                self.output_hint = max(self.output_hint, u.output_tokens)
                if d.text == USAGE_ZERO_REPORTED:
                    self.zero_reported = True
        if d.kind is DeltaKind.TOOL_CALL and d.tool_call:
            self.add_tool_delta(d.tool_call)

    def add_tool_delta(self, tc: Mapping[str, Any]) -> None:
        idx = tc.get("index", 0)
        if not isinstance(idx, int) or isinstance(idx, bool):
            idx = 0
        cur = self._tcalls.setdefault(
            idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
        )
        if tc.get("id"):
            cur["id"] = tc["id"]
        fn = tc.get("function") or {}
        if isinstance(fn, Mapping):
            if fn.get("name"):
                cur["function"]["name"] = fn["name"]
            if isinstance(fn.get("arguments"), str):
                cur["function"]["arguments"] += fn["arguments"]

    def tool_calls(self) -> list[dict[str, Any]]:
        return [self._tcalls[i] for i in sorted(self._tcalls)]


# --------------------------------------------------------------------------- SSE


class SSEDecoder:
    """Incremental server-sent-events decoder over raw bytes. ``feed`` returns the data
    payload (bytes, multi-line data joined by newlines) of every event completed by the
    chunk. Comment lines (``: OPENROUTER PROCESSING``) and other fields are ignored.

    The relay's cut marker (``event: fugal_relay_cut``) is never returned as data. With
    ``relay_cut`` (a verdict route) a well-formed one is returned, in its place in the
    stream, as ``RELAY_CUT_SENTINEL + reason``; otherwise (any other route, or a malformed
    marker) it is dropped."""

    def __init__(self, *, relay_cut: bool = False) -> None:
        self._buf = b""
        self._data: list[bytes] = []
        self._size = 0
        self._name = b""
        self._relay_cut = relay_cut

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf += chunk
        out: list[bytes] = []
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            line, self._buf = self._buf[:nl], self._buf[nl + 1 :]
            self._line(line.rstrip(b"\r"), out)
        if len(self._buf) > MAX_EVENT_BYTES:  # one unterminated line too long: drop it
            self._buf = b""
        return out

    def flush(self) -> list[bytes]:
        out: list[bytes] = []
        if self._buf:
            self._line(self._buf.rstrip(b"\r"), out)
            self._buf = b""
        self._line(b"", out)
        return out

    def _line(self, line: bytes, out: list[bytes]) -> None:
        if not line:
            name, self._name = self._name, b""
            if self._data:
                data = b"\n".join(self._data)
                if name == RELAY_CUT_EVENT:
                    reason = _relay_cut_reason(data) if self._relay_cut else None
                    if reason is not None:
                        out.append(RELAY_CUT_SENTINEL + reason.encode())
                elif self._size <= MAX_EVENT_BYTES:
                    out.append(data)
                self._data, self._size = [], 0
            return
        if line.startswith(b":"):
            return
        name, _, value = line.partition(b":")
        if name == b"event":
            self._name = value.strip()
            return
        if name != b"data":
            return
        if value.startswith(b" "):
            value = value[1:]
        self._data.append(value)
        self._size += len(value)


def _relay_cut_reason(data: bytes) -> str | None:
    """The reason of a well-formed relay cut marker's data, else None."""
    try:
        obj = json.loads(data)
    except ValueError:
        return None
    if not isinstance(obj, dict) or set(obj) != {"reason"}:
        return None
    reason = obj["reason"]
    return reason if reason in RELAY_CUT_REASONS else None


# --------------------------------------------------------------------------- routes


@dataclass(frozen=True)
class RouteSpec:
    """Configuration for one route of a supplier. ``upstream_model`` defaults to the
    adapter's model map entry for ``product_id``, then to ``product_id`` itself."""

    product_id: str
    upstream_model: str | None = None
    price: PriceRow | None = None
    caps: frozenset[str] = frozenset()
    pinned: bool = False
    route_id: str | None = None
    # An aggregator route restricted to zero-retention endpoints (catalog zdr_endpoints),
    # and its allow-list of upstream providers (catalog zdr_providers).
    zdr_request: bool = False
    zdr_providers: tuple[str, ...] = ()
    # A route that is zero-retention by its supplier's own policy (catalog zdr_endpoints
    # on a supplier other than OpenRouter): nothing is added to the request.
    zdr_policy: bool = False
    # A subsidized route (catalog ``subsidized``, 2026-12-15): its price row may be above
    # retail; selection offers it only within the day's subsidy allowance.
    subsidized: bool = False

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> RouteSpec:
        p = cfg.get("price")
        row = None
        if p is not None:
            row = PriceRow(
                in_pico=p["in_pico"],
                out_pico=p["out_pico"],
                cached_in_pico=p.get("cached_in_pico"),
                row_id=p.get("row_id", ""),
                sha256=p.get("sha256", ""),
            )
        return cls(
            product_id=cfg["product_id"],
            upstream_model=cfg.get("upstream_model"),
            price=row,
            caps=frozenset(cfg.get("caps", ())),
            pinned=bool(cfg.get("pinned", False)),
            route_id=cfg.get("route_id"),
            zdr_request=bool(cfg.get("zdr_endpoints", False)),
            zdr_providers=tuple(cfg.get("zdr_providers", ())),
        )


def _pin_refused(exc: BaseException) -> bool:
    from fugal_gateway.registry.attest import is_pin_mismatch

    return is_pin_mismatch(exc)


def build_routes(
    supplier_id: str,
    cls: SupplierClass,
    cost_source: CostSource,
    specs: Iterable[RouteSpec],
    model_map: Mapping[str, str],
    *,
    zdr: bool = False,
) -> tuple[SupplierRoute, ...]:
    """The supplier's routes. ``zdr``: the supplier's request rules force zero retention
    on every call (``RequestRules.forces_zdr``), so every route of it is a zero-retention
    route."""
    return tuple(
        SupplierRoute(
            route_id=s.route_id or f"{supplier_id}:{s.product_id}",
            supplier_id=supplier_id,
            cls=cls,
            product_id=s.product_id,
            upstream_model=s.upstream_model or model_map.get(s.product_id, s.product_id),
            cost_source=cost_source,
            price=s.price,
            caps=s.caps,
            pinned=s.pinned,
            zdr=zdr or s.zdr_request or s.zdr_policy,
            zdr_request=s.zdr_request,
            zdr_providers=s.zdr_providers,
            subsidized=s.subsidized,
        )
        for s in specs
    )


# --------------------------------------------------------------------------- deltas


def error_delta(text: str, *, retryable: bool) -> Delta:
    return Delta(kind=DeltaKind.ERROR, text=text, retryable=retryable)


async def guarded(
    source: AsyncIterator[Delta], *, supplier_id: str, route_id: str
) -> AsyncIterator[Delta]:
    """Wrap an adapter's raw delta stream so it keeps the ``Supplier.stream`` promises:
    it never raises (an unexpected exception becomes a masked ERROR), ``retryable`` is
    cleared once anything has been yielded, and exactly one of DONE or ERROR ends it."""
    yielded = False
    async with contextlib.aclosing(source) as it:
        try:
            async for d in it:
                if d.kind is DeltaKind.ERROR and d.retryable and yielded:
                    d = error_delta(d.text, retryable=False)
                yield d
                if not is_progress(d):  # reasoning reaches nobody: still safe to retry
                    yielded = True
                if d.kind is DeltaKind.DONE:
                    # Only if the consumer reads on after DONE (``stream.relay`` does, after
                    # the buyer has the end): the adapter reads the rest of the response
                    # body, so its connection goes back to the pool for the next call.
                    async for _ in it:
                        pass
                    return
                if d.kind is DeltaKind.ERROR:
                    return
        except Exception as exc:  # never str(exc): transport errors can quote headers
            log.warning(
                "supplier %s route %s: adapter failed (%s)",
                supplier_id,
                route_id,
                type(exc).__name__,
            )
            yield error_delta(MSG_INTERNAL, retryable=not yielded)
            return
    yield error_delta(MSG_INTERRUPTED, retryable=not yielded)


# --------------------------------------------------------------------------- base adapter


@dataclass
class _StreamState:
    model_echo: str | None = None
    finish_reason: str | None = None
    stop_sequence: str | None = None  # a stop-sequence end (``choice_stop_sequence``)
    saw_usage: bool = False
    yielded: bool = False
    accepted: bool = False  # the upstream answered 200: a later failure is never retried here
    ended: bool = False
    # The stream is complete only with its end marker (a miner route whose upstream the
    # relay holds back the end for); otherwise a finish reason or usage completes it.
    require_end: bool = False
    relay_cut_reason: str | None = None  # the relay's cut marker arrived (verdict route)
    # For a supplier's end-of-stream receipt (``suppliers/receipts.py``): the route's model
    # and zero-retention promise, and the last usage frame (the receipt carries the cost).
    route_model: str = ""
    route_zdr: bool = False
    last_usage: Usage | None = None
    last_marker: str = ""
    route: SupplierRoute | None = None
    sent_provider: Mapping[str, Any] | None = None
    served_provider: str | None = None
    provider_checked: bool = False
    # An end-to-end encrypted call (``suppliers/venice_e2ee.py``): this attempt's client key,
    # which opens the answer; None for every other call.
    e2ee: Any = None


Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class CancelCapability:
    """What an adapter can do when the buyer disconnects (2026-12-06, review 5). An answer is
    cancelled at the supplier on a disconnect only when the adapter declares BOTH:
    ``stops_billing`` (closing the stream stops the call, and its billing, at the supplier)
    and ``usage_after`` (the supplier's own usage of a cancelled call can be read after the
    fact, ``usage_after_cancel``), and the operator lists the supplier in
    ``FUGAL_GATEWAY_CANCEL_ON_DISCONNECT`` (after its launch-day paid cancel check). Otherwise
    the answer is read to its end and billed as reported. ``source``: where the declaration
    comes from (a recorded check), or why it is "cannot"."""

    stops_billing: bool = False
    usage_after: bool = False
    source: str = "not established: no recorded check that closing the stream stops billing"

    @property
    def can(self) -> bool:
        return self.stops_billing and self.usage_after


CANNOT_CANCEL = CancelCapability()


def cancel_capability(supplier: Any) -> CancelCapability:
    """The adapter's declared ``cancel_capability``; "cannot" when it declares none."""
    cap = getattr(supplier, "cancel_capability", None)
    return cap if isinstance(cap, CancelCapability) else CANNOT_CANCEL


class OpenAICompatibleBase:
    """An upstream speaking the OpenAI Chat Completions wire, streamed (SSE) or not.

    Subclasses decide the payload's extra fields (``_extra_fields``) and how cost is read
    (``cost_key``; None means the upstream reports none). Everything else is shared:
    retries with backoff before the first byte, Retry-After, masking, SSE parsing, the
    non-streaming path, and the never-raise wrapper.
    """

    supplier_id: str
    cls: SupplierClass
    cost_source: CostSource
    cost_key: str | None
    # Whether this adapter's wire carries prompt-cache markers (``suppliers/caching.py``);
    # off unless a subclass or the supplier's entry says so.
    carries_cache_control: bool = False
    # Whether this supplier's prompt count includes its cache reads and writes ("in",
    # "out" or "detect"; ``usage_tokens``): pinned per supplier by FUGAL_GATEWAY_PROMPT_TOKENS
    # after the paid release check, else detected from each answer's counts.
    prompt_counts: tuple[str, str] = ("detect", "detect")
    prompt_count_disagreements: int = 0  # answers the pin and detection read differently

    def __init__(
        self,
        *,
        supplier_id: str,
        cls: SupplierClass,
        base_url: str,
        key_env: str,
        routes: Sequence[RouteSpec],
        cost_source: CostSource,
        cost_key: str | None,
        model_map: Mapping[str, str] | None = None,
        stream_usage_option: bool = False,
        auth_header: str = "authorization",
        auth_scheme: str = "Bearer",
        key_file: str | None = None,
        rules: RequestRules | None = None,
        max_tokens_field: str = "max_tokens",
        prices: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        attested_transport: httpx.AsyncBaseTransport | None = None,
        max_retries: int = 2,
        backoff_s: float = 1.0,
        retry_max_wait_s: float = 30.0,
        connect_timeout_s: float = 10.0,
        sleep: Sleep | None = None,
        rand: Callable[[], float] | None = None,
        receipt: str | None = None,
    ) -> None:
        from fugal_gateway.suppliers.receipts import RECEIPT_KINDS

        if receipt is not None and receipt not in RECEIPT_KINDS:
            raise ValueError(f"receipt must be one of {RECEIPT_KINDS}")
        # The supplier's end-of-stream receipt kind (``suppliers/receipts.py``), or None.
        self.receipt = receipt
        self.zdr_refuted = False  # a receipt said zero retention did not hold (sticky)
        self.receipt_seen: dict[str, Any] | None = None  # the last final receipt's verdict
        self.last_provider: str | None = None  # the serving host reported on the last call
        if key_file is not None:
            if not isinstance(key_file, str) or not os.path.isabs(key_file):
                raise ValueError("key_file must be an absolute path")
        elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env or ""):
            raise ValueError("key_env must be the NAME of an environment variable")
        if max_tokens_field not in ("max_tokens", "max_completion_tokens"):
            raise ValueError("max_tokens_field must be max_tokens or max_completion_tokens")
        self.supplier_id = supplier_id
        self.cls = cls
        self.base_url = base_url.rstrip("/")
        # Where the key is read from at call time: a file (one per supplier, mode 600) or an
        # environment variable, by NAME. The key itself is never stored on the adapter.
        self.key_file = key_file
        self.key_env = key_env if key_file is None else f"key file {key_file}"
        self.rules = rules if rules is not None else NO_RULES
        self.max_tokens_field = max_tokens_field
        self.cost_source = cost_source
        self.cost_key = cost_key
        self.model_map = dict(model_map or {})
        self.stream_usage_option = stream_usage_option
        self.auth_header = auth_header.lower()
        self.auth_scheme = auth_scheme
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self.retry_max_wait_s = retry_max_wait_s
        self.connect_timeout_s = connect_timeout_s
        self._sleep: Sleep = sleep or asyncio.sleep
        self._rand = rand or random.random
        self._transport = transport
        self._client = client
        self._owns_client = client is None
        # A supplier the gateway attests itself (docs/CONTRACTS.md 3b): requests that need
        # an attested route go only over this transport (pinned to the verified TLS key).
        # Every other request uses the normal one, whatever the attestation state.
        self._attested_transport = attested_transport
        self._attested_client: httpx.AsyncClient | None = None
        self._routes = build_routes(
            supplier_id, cls, cost_source, routes, self.model_map, zdr=self.rules.forces_zdr
        )
        # The refreshed prices (``pricefeed.PriceBook``), or None: the catalog's rows stand.
        self._prices = prices
        self._prices_seen = -1
        self._priced_routes = self._routes
        # What this supplier last did, for /health (suppliers/status.py).
        self.supplier_status = SupplierStatus(supplier_id, self.key_env)
        if receipt is not None:
            self.supplier_status.receipt_problems = {}

    def __repr__(self) -> str:
        return f"{type(self).__name__}(supplier_id={self.supplier_id!r}, cls={self.cls.value!r})"

    # ---- Supplier protocol

    def routes(self) -> Sequence[SupplierRoute]:
        """The routes, each with its refreshed price row when the price book has one (so
        selection orders by it). A call keeps the route object it was selected with, and
        so the row it was priced at, whatever the book says by the time it ends. After a
        receipt refuted the supplier's zero retention (``zdr_refuted``) no route of it is
        a zero-retention route until restart."""
        routes = self._priced()
        if self.zdr_refuted:
            return tuple(dataclasses.replace(r, zdr=False) for r in routes)
        return routes

    def _priced(self) -> Sequence[SupplierRoute]:
        if self._prices is None:
            return self._routes
        try:
            version = self._prices.current_version()
            if version != self._prices_seen:
                self._priced_routes = tuple(
                    dataclasses.replace(r, price=self._prices.row_for(r.route_id) or r.price)
                    for r in self._routes
                )
                self._prices_seen = version
        except Exception as e:  # a broken book: the catalog rows stand
            log.error("supplier %s: price book unusable (%s)", self.supplier_id, e)
            return self._routes
        return self._priced_routes

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        """What the call cost us. For a supplier that reports its cost on a route that also
        has a price row (the row orders selection; settlement uses the report), the two are
        compared, and a supplier whose reports run persistently above its row is flagged
        (``SupplierStatus.price_problem``)."""
        out = compute_cost(route, usage, raw_cost)
        if out.source is CostSource.REPORTED and route.price is not None:
            try:
                self.supplier_status.cost_seen(out.pico, price_for_size(route.price, usage))
            except Exception as e:  # a check; never in the way of the charge
                log.error("supplier %s: cost check failed (%s)", self.supplier_id, e)
        return out

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        return guarded(
            self._stream(route, req, request_id),
            supplier_id=self.supplier_id,
            route_id=route.route_id,
        )

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None
        if self._attested_client is not None:
            await self._attested_client.aclose()
            self._attested_client = None

    # ---- hooks

    def _extra_fields(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        return {}

    def _declined_status(
        self, route: SupplierRoute, req: UpstreamRequest, status: int
    ) -> str | None:
        """An upstream status that means "this route cannot take the request" rather than
        the buyer's error or a failure (the next route is tried, nothing marked), as the
        message for it; None for the usual handling."""
        return None

    def _declined_now(self, route: SupplierRoute, req: UpstreamRequest) -> str | None:
        """Checked just before every attempt (the first and each retry): a reason this
        route cannot be called NOW (a state that may have changed since the route was
        selected), as the message to decline with; None to go on."""
        return None

    def uncarried(self, req: UpstreamRequest) -> list[str]:
        """What of the buyer's request this supplier cannot send as asked (its generation
        parameters, ``carry.param_problems``). Non-empty: the call is declined before it
        is made (``MSG_CANNOT_CARRY``) and another route is tried; never dropped."""
        from fugal_gateway.suppliers.carry import param_problems

        return param_problems(
            "openai", req.extra, getattr(self, "extra_allowlist", ())
        ) + self.dropped_by_rules(req)

    def dropped_by_rules(self, req: UpstreamRequest) -> list[str]:
        """Buyer settings this supplier's own request rules would remove (``drop_body``):
        a supplier that drops a parameter does not carry it, so the call is declined
        rather than sent without it. One decision with the carry check."""
        from fugal_gateway.suppliers.carry import BUYER_PARAMS

        asked = {k for k in req.extra if k in BUYER_PARAMS}
        if req.temperature is not None:
            asked.add("temperature")
        if "stop" in asked:
            asked.add("stop_sequences")  # the Anthropic spelling a rule may name
        return sorted(k for k in self.rules.drop_body if k in asked)

    # ---- internals

    @property
    def url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _http(self) -> httpx.AsyncClient:
        """One client per supplier connection (its own key), made once and reused, so its
        connections stay open between calls (``httpclient.supplier_client``)."""
        if self._client is None:
            from fugal_gateway import httpclient

            self._client = httpclient.supplier_client(
                f"supplier {self.supplier_id}",
                self._transport,
                supplier_id=supplier_account(self.supplier_id),  # the egress rule's account
            )
        return self._client

    def _http_for(self, route: SupplierRoute, req: UpstreamRequest) -> httpx.AsyncClient | None:
        """The client for one call. A Verified request on a route this gateway attests
        itself (``route.attested_by``) goes only over the attested transport, pinned to the
        verified TLS key; None if there is none (the call is then refused). Every other call
        (other presets, and routes attested by their class or their relay) uses the normal
        client, whatever the attestation state."""
        if not (req.need_attested and route.attested_by is not None):
            return self._http()
        if self._attested_transport is None:
            return None
        if self._attested_client is None:
            from fugal_gateway import httpclient

            self._attested_client = httpclient.supplier_client(
                f"supplier {self.supplier_id} attested",
                self._attested_transport,
                supplier_id=supplier_account(self.supplier_id),
            )
        return self._attested_client

    def payload(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        """The JSON body sent upstream. The model is the route's ``upstream_model``: the
        route is the authority on what this supplier is asked for."""
        if req.model and req.model != route.upstream_model:
            log.debug(
                "route %s: request model differs from the route's upstream model; "
                "the route's is sent",
                route.route_id,
            )
        body: dict[str, Any] = {}
        body.update(self._extra_fields(route, req))
        body.update(
            {
                "model": route.upstream_model,
                "messages": [dict(m) for m in req.messages],
                self.max_tokens_field: req.max_tokens,
                "stream": bool(req.stream),
            }
        )
        if req.stream and self.stream_usage_option:
            body["stream_options"] = {"include_usage": True}
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.tools:
            body["tools"] = [dict(t) for t in req.tools]
            if req.tool_choice is not None:
                body["tool_choice"] = req.tool_choice
        return body

    def _headers(self, key: str, stream: bool) -> dict[str, str]:
        value = f"{self.auth_scheme} {key}" if self.auth_scheme else key
        return {
            **self.rules.force_headers,
            "content-type": "application/json",
            "accept": "text/event-stream" if stream else "application/json",
            "user-agent": USER_AGENT,
            self.auth_header: value,
        }

    def read_key(self) -> str:
        """The key, read now (from its file or its variable); "" when there is none. Never
        stored, logged or put into an exception. A key file readable by anyone but its
        owner is refused (treated as no key, with a logged reason)."""
        from fugal_gateway import sealed_bundle

        sealed = sealed_bundle.supplier_key(self.supplier_id)
        if sealed is not None:  # the sealed bundle is installed: it is the only source
            return sealed
        if self.key_file is None:
            return os.environ.get(self.key_env, "").strip()
        return read_key_file(self.key_file, supplier_id=self.supplier_id)

    def _prepare(
        self, route: SupplierRoute, req: UpstreamRequest
    ) -> tuple[str, bytes, dict[str, str], Callable[[], Any] | None]:
        """(URL, body bytes, extra headers, reader factory) for one call. The reader
        factory is None for the OpenAI readers; a native wire returns one that makes a fresh
        ``outbound_*`` reader per attempt. The supplier's request rules are applied here."""
        from fugal_gateway.suppliers.caching import for_adapter

        req = for_adapter(req, self.carries_cache_control)
        body = self.rules.apply_body(self.payload(route, req))
        return self.url, json.dumps(body).encode(), {}, None

    def _usage_readings(self, obj: Any) -> tuple[Usage | None, Usage | None]:
        """The usage as this supplier's pinned prompt-count convention reads it, and, when
        that differs from what detection reads, the detected reading too (the bill's
        official-price cap takes the smaller: a wrong pin can only lower a bill). A
        disagreement is counted and logged once per supplier: the operator's sign that the
        pin may be wrong."""
        usage = usage_tokens(obj, *self.prompt_counts)
        if usage is None or self.prompt_counts == ("detect", "detect"):
            return usage, None
        detected = usage_tokens(obj)
        if detected is None or detected == usage:
            return usage, None
        self.prompt_count_disagreements += 1
        if self.prompt_count_disagreements == 1:
            log.warning(
                "supplier %s: its pinned prompt count (cache reads %s, writes %s) and "
                "detection read an answer differently (%d vs %d input tokens); the bill is "
                "capped on the smaller. Check FUGAL_GATEWAY_PROMPT_TOKENS (counted from now on)",
                self.supplier_id,
                *self.prompt_counts,
                usage.input_tokens,
                detected.input_tokens,
            )
        return usage, detected

    def _prepare_now(
        self, route: SupplierRoute, req: UpstreamRequest, request_id: str, attempt: int
    ) -> tuple[str, bytes, dict[str, str], Callable[[], Any] | None] | str:
        """The prepared call for this attempt, or the message to decline it with: the
        state is checked (``_declined_now``), and a body that cannot be built from the
        state at that instant (``DeclinedNow``: it changed in between) declines too, never
        an error of ours."""
        declined = self._declined_now(route, req)
        if declined is None:
            try:
                return self._prepare(route, req)
            except DeclinedNow as e:
                declined = e.message
        log.info(
            "supplier %s route %s request %s: declined before attempt %d (%s)",
            self.supplier_id,
            route.route_id,
            request_id,
            attempt + 1,
            declined,
        )
        return declined

    def _backoff(self, attempt: int) -> float:
        return self.backoff_s * (2**attempt) + self._rand() * self.backoff_s

    def _on_prepared(self, route: SupplierRoute, body: bytes, st: _StreamState) -> None:
        return None

    def _observe_object(self, obj: Mapping[str, Any], st: _StreamState) -> None:
        return None

    def _finalize_object(self, st: _StreamState) -> list[Delta]:
        return []

    async def _stream(
        self, route: SupplierRoute, req: UpstreamRequest, request_id: str
    ) -> AsyncIterator[Delta]:
        self.last_provider = None
        missing = self.uncarried(req)
        if missing:
            log.info(
                "supplier %s route %s: cannot carry %s; declined",
                self.supplier_id,
                route.route_id,
                ", ".join(missing),
            )
            yield error_delta(MSG_CANNOT_CARRY, retryable=True)
            return
        key = self.read_key()
        if not key:
            log.warning("supplier %s: no key (%s)", self.supplier_id, self.key_env)
            self.supplier_status.failure(KEY_NOT_SET)
            yield error_delta(MSG_NOT_CONFIGURED, retryable=True)
            return
        prepared = self._prepare_now(route, req, request_id, 0)
        if isinstance(prepared, str):
            yield error_delta(prepared, retryable=True)
            return
        url, body, extra_headers, make_reader = prepared
        sent_headers = self._headers(key, req.stream)
        headers = {**sent_headers, **extra_headers}
        del key
        timeout = httpx.Timeout(req.timeout_s, connect=min(self.connect_timeout_s, req.timeout_s))
        st = _StreamState(route_model=route.upstream_model, route_zdr=route.zdr, route=route)
        self._on_prepared(route, body, st)
        attempt, waited = 0, 0.0
        client = self._http_for(route, req)
        if client is None:  # fail closed: never a verified request on an unchecked line
            log.warning(
                "supplier %s route %s: an attested connection is needed and none is set up",
                self.supplier_id,
                route.route_id,
            )
            yield error_delta(MSG_NOT_ATTESTED, retryable=True)
            return
        while True:
            pause: float | None = None
            failure: str
            failed_status: int | None = None
            try:
                async with client.stream(
                    "POST", url, content=body, headers=headers, timeout=timeout
                ) as resp:
                    status = resp.status_code
                    if status == 200:
                        st.accepted = True
                        self.supplier_status.success()
                        if make_reader is None:
                            reader = self._read_sse if req.stream else self._read_json
                            deltas = reader(resp, route, st)
                        else:
                            deltas = read_shaped(resp, make_reader(), req.stream)
                        async for d in deltas:
                            if not is_progress(d):
                                st.yielded = True
                            yield d
                        return
                    failure = error_message(status)
                    failed_status = status
                    declined = self._declined_status(route, req, status)
                    if declined is not None:
                        log.info(
                            "supplier %s route %s request %s: upstream status %d (%s)",
                            self.supplier_id,
                            route.route_id,
                            request_id,
                            status,
                            declined,
                        )
                        yield error_delta(declined, retryable=True)
                        return
                    if status in BUYER_ERROR_STATUS:
                        on_route = self.cls in ROUTE_REJECT_CLASSES
                        log.info(
                            "supplier %s route %s request %s: upstream status %d "
                            "(the request was refused as invalid; not retried%s)",
                            self.supplier_id,
                            route.route_id,
                            request_id,
                            status,
                            "; one other route may be tried" if on_route else "",
                        )
                        if on_route:
                            yield error_delta(MSG_REJECTED_ON_ROUTE, retryable=True)
                        else:
                            yield error_delta(failure, retryable=False)
                        return
                    if status in RETRYABLE_STATUS:
                        pause = retry_after(resp.headers)
                        if pause is None:
                            pause = self._backoff(attempt)
                    log.info(
                        "supplier %s route %s request %s: upstream status %d (attempt %d)",
                        self.supplier_id,
                        route.route_id,
                        request_id,
                        status,
                        attempt + 1,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if st.accepted:
                    log.warning(
                        "supplier %s route %s request %s: stream interrupted (%s)",
                        self.supplier_id,
                        route.route_id,
                        request_id,
                        type(exc).__name__,
                    )
                    yield error_delta(MSG_INTERRUPTED, retryable=not st.yielded)
                    return
                if req.need_attested and route.attested_by is not None and _pin_refused(exc):
                    # The verified key was not presented: no retry can change that.
                    log.warning(
                        "supplier %s route %s request %s: the attested TLS key was not "
                        "presented; not sent",
                        self.supplier_id,
                        route.route_id,
                        request_id,
                    )
                    yield error_delta(MSG_NOT_ATTESTED, retryable=True)
                    return
                log.info(
                    "supplier %s route %s request %s: transport failure %s (attempt %d)",
                    self.supplier_id,
                    route.route_id,
                    request_id,
                    type(exc).__name__,
                    attempt + 1,
                )
                failure = MSG_UNREACHABLE
                pause = self._backoff(attempt)
            if (
                pause is not None
                and attempt < self.max_retries
                and waited + pause <= self.retry_max_wait_s
            ):
                attempt, waited = attempt + 1, waited + pause
                log.info(
                    "supplier %s route %s: waiting %.2fs before attempt %d",
                    self.supplier_id,
                    route.route_id,
                    pause,
                    attempt + 1,
                )
                await self._sleep(pause)
                # The state may have changed while waiting: checked again, and the body
                # rebuilt from it (a zero-retention route's provider list is the reading
                # current at each attempt, never an older one).
                prepared = self._prepare_now(route, req, request_id, attempt)
                if isinstance(prepared, str):
                    yield error_delta(prepared, retryable=True)
                    return
                url, body, extra_headers, make_reader = prepared
                self._on_prepared(route, body, st)
                headers = {**sent_headers, **extra_headers}
                continue
            if failed_status is None:
                self.supplier_status.failure(UNREACHABLE)
            else:
                self.supplier_status.failure(
                    class_for_status(failed_status) or "upstream_error", failed_status
                )
            yield error_delta(failure, retryable=True)
            return

    # ---- readers

    def _raw_cost(self, frame: bytes) -> str | None:
        return reported_cost_text(frame, self.cost_key) if self.cost_key else None

    def _event(self, data: bytes, st: _StreamState) -> list[Delta]:
        if data.strip() == b"[DONE]":
            st.ended = True
            return [
                *self._finalize_object(st),
                Delta(
                    kind=DeltaKind.DONE,
                    model_echo=st.model_echo,
                    finish_reason=st.finish_reason,
                    stop_sequence=st.stop_sequence,
                ),
            ]
        try:
            obj = json.loads(data)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        if obj.get("error"):
            st.ended = True
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=not st.yielded)]
        self._observe_object(obj, st)
        if self.receipt is not None:
            handled = self._receipt_event(obj, st)
            if handled is not None:
                return handled
        model = obj.get("model")
        if st.model_echo is None and isinstance(model, str) and model:
            st.model_echo = model
        out: list[Delta] = []
        choices = obj.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            c = choices[0]
            delta = c.get("delta") or {}
            if isinstance(delta, dict):
                thought = _reasoning_text(delta)
                if thought:
                    out.append(reasoning_delta(thought, st.model_echo))
                content = delta.get("content")
                if isinstance(content, str) and content:
                    out.append(Delta(kind=DeltaKind.TEXT, text=content, model_echo=st.model_echo))
                for tc in delta.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        out.append(
                            Delta(kind=DeltaKind.TOOL_CALL, tool_call=tc, model_echo=st.model_echo)
                        )
            if isinstance(c.get("finish_reason"), str):
                st.finish_reason = c["finish_reason"]
                st.stop_sequence = choice_stop_sequence(c)
        usage, detected = self._usage_readings(obj)
        if usage is not None:
            st.saw_usage = True
            st.last_usage, st.last_marker = usage, usage_marker(obj, data)
            out.append(
                Delta(
                    kind=DeltaKind.USAGE,
                    usage=usage,
                    usage_detected=detected,
                    raw_cost=self._raw_cost(data),
                    model_echo=st.model_echo,
                    text=st.last_marker,
                )
            )
        return out

    def _receipt_event(self, obj: Mapping[str, Any], st: _StreamState) -> list[Delta] | None:
        """A supplier's end-of-stream receipt (``suppliers/receipts.py``), or None when the
        event is not one. Its cost is attached to the last usage frame (sent again with
        the cost); a broken promise rejects the answer. Never forwarded to the buyer."""
        from fugal_gateway.suppliers.receipts import check_cheaper_inference

        v = check_cheaper_inference(obj, upstream_model=st.route_model, zdr=st.route_zdr)
        if not v.is_receipt:
            return None
        if v.final:
            self.receipt_seen = {
                "problems": list(v.problems),
                "model_lock": v.model_lock,
                "cost_stated": v.cost_text is not None,
            }
            self.supplier_status.receipt_verdict(
                v.problems, model_lock=v.model_lock, cost_stated=v.cost_text is not None
            )
        usage = st.last_usage or Usage(input_tokens=0, output_tokens=0)
        if v.problems:
            if v.zdr_refuted:
                self.refute_zdr("zero_data_retention not true on a receipt")
            log.warning(
                "supplier %s: receipt broke a promise (%s); the answer is rejected",
                self.supplier_id,
                ",".join(v.problems),
            )
            return [
                Delta(
                    kind=DeltaKind.USAGE,
                    usage=usage,
                    model_echo=st.model_echo,
                    text=USAGE_RECEIPT_ZDR_REFUTED if v.zdr_refuted else USAGE_RECEIPT_REJECTED,
                )
            ]

        if v.cost_text is None or st.last_usage is None:
            return []  # no stated cost: the usage frame stands (no cost reported)
        return [
            Delta(
                kind=DeltaKind.USAGE,
                usage=st.last_usage,
                raw_cost=v.cost_text,
                model_echo=st.model_echo,
                text=st.last_marker,
            )
        ]

    def refute_zdr(self, reason: str) -> None:
        """Take every route of this supplier out of Zero retention: now (sticky in this
        process) and, when a state file is set (``zdr_state_path``), across restarts until
        an operator clears it (``fugal-gateway zdr-refuted clear <id>``)."""
        self.zdr_refuted = True
        self.supplier_status.zdr_refuted = True
        path = getattr(self, "zdr_state_path", None)
        if path:
            from fugal_gateway.suppliers.zdr_state import record_refuted

            try:
                record_refuted(path, self.supplier_id, reason)
            except (OSError, ValueError) as e:
                log.error(
                    "supplier %s: zero-retention refutation not saved (%s)",
                    self.supplier_id,
                    type(e).__name__,
                )

    async def _read_sse(
        self, resp: httpx.Response, route: SupplierRoute, st: _StreamState
    ) -> AsyncIterator[Delta]:
        dec = SSEDecoder(relay_cut=st.require_end)
        chunks = resp.aiter_bytes()
        async for chunk in chunks:
            for data in dec.feed(chunk):
                done = False
                for d in self._sse_data(data, st):
                    done = d.kind is DeltaKind.DONE
                    yield d
                if st.ended:
                    if done:  # resumed after [DONE]: the rest of the body, for keep-alive
                        await drain_body(chunks)
                    return
        for data in dec.flush():
            for d in self._sse_data(data, st):
                yield d
            if st.ended:
                return
        # No [DONE]. Some hosts omit it; a finish reason or a usage frame means the answer
        # completed. Otherwise the stream was cut. On a verdict route (``st.require_end``:
        # the relay holds [DONE] back until its verdict) nothing else completes it, and an
        # end without the relay's cut marker is an ordinary transport failure.
        st.ended = True
        if st.require_end:
            yield error_delta(MSG_UNVERIFIED_END, retryable=not st.yielded)
        elif st.finish_reason or st.saw_usage:
            for d in self._finalize_object(st):
                yield d
            yield Delta(
                kind=DeltaKind.DONE,
                model_echo=st.model_echo,
                finish_reason=st.finish_reason,
                stop_sequence=st.stop_sequence,
            )
        else:
            yield error_delta(MSG_INTERRUPTED, retryable=not st.yielded)

    def _sse_data(self, data: bytes, st: _StreamState) -> list[Delta]:
        if data.startswith(RELAY_CUT_SENTINEL):
            # Only a verdict route's decoder returns it. The stream ends here: whatever
            # follows (a [DONE] included) is not read, so it cannot pass as complete.
            st.ended = True
            st.relay_cut_reason = data[len(RELAY_CUT_SENTINEL) :].decode()
            return [error_delta(MSG_RELAY_CUT, retryable=not st.yielded)]
        return self._event(data, st)

    async def _read_json(
        self, resp: httpx.Response, route: SupplierRoute, st: _StreamState
    ) -> AsyncIterator[Delta]:
        raw = bytearray()
        async for chunk in resp.aiter_bytes():
            raw += chunk
            if len(raw) > MAX_BODY_BYTES:
                st.ended = True
                yield error_delta(MSG_BAD_RESPONSE, retryable=True)
                return
        st.ended = True  # the whole body is in; nothing below can be retried by a re-read
        try:
            obj = json.loads(bytes(raw))
        except ValueError:
            yield error_delta(MSG_BAD_RESPONSE, retryable=True)
            return
        if not isinstance(obj, dict) or obj.get("error") or not obj.get("choices"):
            yield error_delta(MSG_UPSTREAM_ERROR, retryable=True)
            return
        model = obj.get("model")
        echo = model if isinstance(model, str) and model else None
        st.model_echo = echo
        self._observe_object(obj, st)
        c = obj["choices"][0] if isinstance(obj["choices"], list) else {}
        if not isinstance(c, dict):
            c = {}
        msg = c.get("message") or {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str) and content:
            yield Delta(kind=DeltaKind.TEXT, text=content, model_echo=echo)
        tool_calls = msg.get("tool_calls") if isinstance(msg, dict) else None
        for i, tc in enumerate(tool_calls or []):
            if isinstance(tc, dict):
                yield Delta(kind=DeltaKind.TOOL_CALL, tool_call={"index": i, **tc}, model_echo=echo)
        usage, detected = self._usage_readings(obj)
        if usage is not None:
            st.saw_usage = True
            st.last_usage = usage
            yield Delta(
                kind=DeltaKind.USAGE,
                usage=usage,
                usage_detected=detected,
                raw_cost=self._raw_cost(bytes(raw)),
                model_echo=echo,
                text=usage_marker(obj, bytes(raw)),
            )
        for d in self._finalize_object(st):
            yield d
        fr = c.get("finish_reason") if isinstance(c, dict) else None
        yield Delta(
            kind=DeltaKind.DONE,
            model_echo=echo,
            finish_reason=fr if isinstance(fr, str) else None,
            stop_sequence=choice_stop_sequence(c) if isinstance(fr, str) else None,
        )


# At most this much of a response body is read after its answer ended, so the connection can
# be reused (load test 2026-12-07: a new TLS connection per call, because the body was closed
# unread after [DONE]). A body with more than that left is closed instead.
DRAIN_MAX_BYTES = 64 * 1024


async def drain_body(chunks: AsyncIterator[bytes]) -> None:
    """Read what is left of a response body (normally only its last chunk marker), up to
    ``DRAIN_MAX_BYTES``; the caller then closes the response, which returns the connection
    to the pool when the body was read to its end."""
    n = 0
    async for part in chunks:
        n += len(part)
        if n > DRAIN_MAX_BYTES:
            return


# --------------------------------------------------------------------------- native wires


class ShapedReader(Protocol):
    """``outbound_anthropic.AnthropicReader`` / ``outbound_gemini.GeminiReader``."""

    ended: bool

    def event(self, data: bytes) -> list[Delta]: ...

    def end(self) -> list[Delta]: ...

    def whole(self, raw: bytes) -> list[Delta]: ...

    def receipt_usage(self) -> Usage | None: ...


async def read_shaped(
    resp: httpx.Response, reader: ShapedReader, stream: bool
) -> AsyncIterator[Delta]:
    """An Anthropic or Gemini answer through its reader: SSE events, or one whole body."""
    if stream:
        dec = SSEDecoder()
        chunks = resp.aiter_bytes()
        async for chunk in chunks:
            for data in dec.feed(chunk):
                for d in reader.event(data):
                    yield d
                if reader.ended:  # resumed after the end: the rest of the body, for keep-alive
                    await drain_body(chunks)
                    return
        for data in dec.flush():
            for d in reader.event(data):
                yield d
            if reader.ended:
                return
        for d in reader.end():
            yield d
        return
    raw = bytearray()
    async for chunk in resp.aiter_bytes():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            yield error_delta(MSG_BAD_RESPONSE, retryable=True)
            return
    for d in reader.whole(bytes(raw)):
        yield d


# --------------------------------------------------------------------------- key files

MAX_KEY_BYTES = 4096


class KeyFileError(ValueError):
    """A key file that must not be used (its message never holds any part of the key)."""


def key_file_problem(path: str) -> str | None:
    """Why the key file at ``path`` cannot be used, or None when it can: it must be a
    regular file readable by its owner only (mode 600 or 400), not empty, at most 4 KiB."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "no key file"
    except OSError as e:
        return f"key file unreadable ({type(e).__name__})"
    import stat as stat_mod

    if not stat_mod.S_ISREG(st.st_mode):
        return "key file is not a regular file"
    if st.st_mode & 0o077:
        return f"key file is readable by others (mode {st.st_mode & 0o777:o}; chmod 600 it)"
    if st.st_size == 0:
        return "key file is empty"
    if st.st_size > MAX_KEY_BYTES:
        return "key file is larger than 4 KiB"
    return None


def read_key_file(path: str, *, supplier_id: str = "") -> str:
    """The key in ``path`` (surrounding whitespace removed), or "" when the file cannot be
    used; the reason is logged, the key never."""
    problem = key_file_problem(path)
    if problem is not None:
        log.warning("supplier %s: %s", supplier_id, problem)
        return ""
    try:
        with open(path, "rb") as f:
            raw = f.read(MAX_KEY_BYTES + 1)
    except OSError as e:
        log.warning("supplier %s: key file unreadable (%s)", supplier_id, type(e).__name__)
        return ""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        log.warning("supplier %s: key file is not text", supplier_id)
        return ""
    if any(c in text for c in "\r\n"):
        log.warning("supplier %s: key file holds more than one line", supplier_id)
        return ""
    return text


__all__ = [
    "ACCEPTED_ERRORS",
    "BUYER_ERROR_STATUS",
    "MASKED_STATUS",
    "MSG_RELAY_CUT",
    "MSG_INTERRUPTED",
    "MSG_UNVERIFIED_END",
    "MSG_NOT_CONFIGURED",
    "MSG_WRONG_MODEL",
    "MSG_RATE_LIMITED",
    "MSG_REJECTED",
    "MSG_UNAVAILABLE",
    "MSG_UNREACHABLE",
    "MSG_UPSTREAM_ERROR",
    "REQUEST_HEADER_ALLOWLIST",
    "RESPONSE_HEADER_ALLOWLIST",
    "RETRYABLE_STATUS",
    "OpenAICompatibleBase",
    "RouteSpec",
    "SSEDecoder",
    "StreamAccount",
    "UnpricedError",
    "ErrorKind",
    "build_routes",
    "buyer_message",
    "compute_cost",
    "error_delta",
    "error_kind",
    "error_message",
    "is_progress",
    "reasoning_delta",
    "filter_headers",
    "guarded",
    "reported_cost_text",
    "retry_after",
    "usage_tokens",
]
