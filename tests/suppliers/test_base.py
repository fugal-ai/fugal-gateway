"""Unit tests for the shared supplier machinery."""

from __future__ import annotations

import email.utils

import pytest

from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    CostSource,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.suppliers.base import (
    MASKED_STATUS,
    MSG_RATE_LIMITED,
    MSG_REJECTED,
    MSG_UNAVAILABLE,
    REQUEST_HEADER_ALLOWLIST,
    RESPONSE_HEADER_ALLOWLIST,
    ErrorKind,
    SSEDecoder,
    StreamAccount,
    UnpricedError,
    buyer_message,
    compute_cost,
    error_kind,
    error_message,
    filter_headers,
    guarded,
    reported_cost_text,
    retry_after,
    usage_tokens,
)


def route(cost_source=CostSource.PRICED, price=None):
    return SupplierRoute(
        route_id="r",
        supplier_id="s",
        cls=SupplierClass.RESELLER,
        product_id="p",
        upstream_model="m",
        cost_source=cost_source,
        price=price,
    )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": 10, "completion_tokens": 3}, Usage(10, 3, 0)),
        (
            {
                "prompt_tokens": 10,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 4},
            },
            Usage(10, 3, 4),
        ),
        (
            {"input_tokens": 10, "output_tokens": 3, "input_tokens_details": {"cached_tokens": 6}},
            Usage(10, 3, 6),
        ),
        (
            {"prompt_tokens": 10, "completion_tokens": 3, "prompt_cache_hit_tokens": 2},
            Usage(10, 3, 2),
        ),
        (
            {"prompt_tokens": 10, "completion_tokens": 3, "cache_read_input_tokens": 5},
            Usage(10, 3, 5),
        ),
        # More read than the prompt count holds: the count excluded the reads (Anthropic's
        # convention; review of 571799e): the input is the prompt plus the reads.
        ({"prompt_tokens": 10, "completion_tokens": 3, "cached_tokens": 99}, Usage(109, 3, 99)),
        ({"total_tokens": 7}, Usage(7, 0, 0)),
        ({"prompt_tokens": 4, "total_tokens": 9}, Usage(4, 5, 0)),
    ],
)
def test_usage_tokens_field_names(usage, expected):
    assert usage_tokens({"usage": usage}) == expected


def test_usage_tokens_absent_or_bogus():
    assert usage_tokens({"usage": None}) is None
    assert usage_tokens({}) is None
    assert usage_tokens("x") is None
    assert usage_tokens({"usage": {"prompt_tokens": True}}) is None  # bool is not a count
    assert usage_tokens({"response": {"usage": {"input_tokens": 2, "output_tokens": 1}}}) == Usage(
        2, 1, 0
    )


def test_retry_after_forms():
    assert retry_after({"retry-after": "3"}) == 3.0
    assert retry_after({"retry-after": "1.5"}) == 1.5
    assert retry_after({"retry-after-ms": "250", "retry-after": "9"}) == 0.25
    assert retry_after({}) is None
    assert retry_after({"retry-after": "soon"}) is None
    date = email.utils.formatdate(1_000_010, usegmt=True)
    assert retry_after({"retry-after": date}, now=lambda: 1_000_000) == pytest.approx(10.0)


def test_masking_and_messages():
    assert MASKED_STATUS == {401, 402, 403, 429, 503}
    for s in MASKED_STATUS - {429}:
        assert error_message(s) == MSG_UNAVAILABLE
    # A rate limit has its own internal text (the route is marked saturated, not failed);
    # the buyer is shown the masked message all the same.
    assert error_message(429) == MSG_RATE_LIMITED
    assert error_kind(MSG_RATE_LIMITED) == ErrorKind.SATURATED
    assert buyer_message(MSG_RATE_LIMITED) == MSG_UNAVAILABLE
    # The buyer's own bad request: one fixed text, never the status or the upstream's words.
    for s in (400, 404, 413, 422):
        assert error_message(s) == MSG_REJECTED and error_kind(MSG_REJECTED) == ErrorKind.BUYER
    assert "409" in error_message(409) and error_kind(error_message(500)) == ErrorKind.FAILURE


def test_header_allowlists():
    buyer = {"Content-Type": "application/json", "Authorization": "Bearer x", "Cookie": "a=b"}
    assert filter_headers(buyer, REQUEST_HEADER_ALLOWLIST) == {"content-type": "application/json"}
    upstream = [("x-ratelimit-remaining", "0"), ("Date", "d"), ("openai-organization", "o")]
    assert filter_headers(upstream, RESPONSE_HEADER_ALLOWLIST) == {"date": "d"}


def test_sse_decoder_split_chunks_comments_and_multiline():
    dec = SSEDecoder()
    out = dec.feed(b': keepalive\n\ndata: {"a"')
    assert out == []
    out = dec.feed(b":1}\r\n\r\ndata:x\ndata: y\n\nevent: z\ndata: [DONE]\n")
    assert out == [b'{"a":1}', b"x\ny"]
    assert dec.flush() == [b"[DONE]"]


def test_reported_cost_text_is_exact_and_prefers_usage():
    frame = b'{"meta":{"cost":9},"usage":{"prompt_tokens":1,"cost":0.1}}'
    assert reported_cost_text(frame) == "0.100000000000"
    assert reported_cost_text(b'{"usage":{"cost":null}}') is None
    assert reported_cost_text(b'{"usage":{"cost":"bad-"}}') is None
    assert reported_cost_text(b'{"usage":{"total_cost":2.5e-7}}', "total_cost") == "0.000000250000"


def test_compute_cost_rules():
    row = PriceRow(in_pico=300, out_pico=1200, cached_in_pico=30)
    u = Usage(input_tokens=1000, output_tokens=10, cached_tokens=400)
    c = compute_cost(route(CostSource.PRICED, row), u, "0.5")  # a priced route ignores reports
    assert (c.pico, c.source) == (600 * 300 + 400 * 30 + 10 * 1200, CostSource.PRICED)
    rep = compute_cost(route(CostSource.REPORTED, row), u, "0.1")
    assert (rep.pico, rep.source) == (10**11, CostSource.REPORTED)
    fallback = compute_cost(route(CostSource.REPORTED, row), u, None)
    assert fallback.source is CostSource.PRICED
    with pytest.raises(UnpricedError):
        compute_cost(route(CostSource.REPORTED, None), u, None)


def test_stream_account_reassembles_fragments():
    from fugal_gateway.contracts.types import Delta

    a = StreamAccount()
    for tc in (
        {"index": 1, "id": "b", "function": {"name": "g", "arguments": ""}},
        {"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"x"'}},
        {"index": 0, "function": {"arguments": ": 1}"}},
        {"index": 1, "function": {"arguments": "{}"}},
    ):
        a.observe(Delta(kind=DeltaKind.TOOL_CALL, tool_call=tc))
    assert a.tool_calls() == [
        {"id": "a", "type": "function", "function": {"name": "f", "arguments": '{"x": 1}'}},
        {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{}"}},
    ]


async def test_guarded_never_raises_and_always_terminates():
    from fugal_gateway.contracts.types import Delta

    async def boom():
        yield Delta(kind=DeltaKind.TEXT, text="a")
        raise RuntimeError("secret-in-message")

    out = [d async for d in guarded(boom(), supplier_id="s", route_id="r")]
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.ERROR]
    assert out[-1].retryable is False and "secret" not in out[-1].text

    async def silent():
        if False:
            yield

    out = [d async for d in guarded(silent(), supplier_id="s", route_id="r")]
    assert [d.kind for d in out] == [DeltaKind.ERROR] and out[0].retryable is True

    async def after_done():
        yield Delta(kind=DeltaKind.DONE)
        yield Delta(kind=DeltaKind.TEXT, text="late")

    out = [d async for d in guarded(after_done(), supplier_id="s", route_id="r")]
    assert [d.kind for d in out] == [DeltaKind.DONE]
