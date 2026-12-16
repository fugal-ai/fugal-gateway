"""The buyer's max_tokens enforced on an upstream that over-delivers (suppliers/output_cap.py;
the 15e blocker of 2026-12-15: Venice's E2EE models ignore max_tokens). Nothing reaches a
network."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.estimate import tokens_low
from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Delta, DeltaKind
from fugal_gateway.suppliers.base import reasoning_delta
from fugal_gateway.suppliers.output_cap import cap_output
from tests.suppliers.test_venice_e2ee import FakeTee, make, req, run, text_of

LONG = " ".join(f"word{i}" for i in range(400))  # about 400 tokens by any count


async def deltas(*items):
    for d in items:
        yield d


def text(t):
    return Delta(kind=DeltaKind.TEXT, text=t)


def usage(out):
    return Delta(kind=DeltaKind.USAGE, usage=Usage(input_tokens=10, output_tokens=out))


def done(reason="stop"):
    return Delta(kind=DeltaKind.DONE, finish_reason=reason)


async def collect(source, cap):
    return [d async for d in cap_output(source, cap)]


async def test_an_answer_within_the_cap_passes_untouched():
    src = [text("Hello "), text("there."), usage(3), done()]
    out = await collect(deltas(*src), 8)
    assert out == src


async def test_a_longer_answer_is_cut_at_the_cap_and_read_to_its_usage():
    pieces = [text(LONG[i : i + 37]) for i in range(0, len(LONG), 37)]
    out = await collect(deltas(*pieces, usage(450), done("stop")), 8)
    shown = "".join(d.text for d in out if d.kind is DeltaKind.TEXT)
    assert shown and LONG.startswith(shown) and tokens_low(shown) <= 8
    # The usage frame (what the supplier generated, our cost) still arrives, then the end.
    assert [d.kind for d in out[-2:]] == [DeltaKind.USAGE, DeltaKind.DONE]
    assert out[-2].usage.output_tokens == 450
    assert out[-1].finish_reason == "length" and out[-1].stop_sequence is None


async def test_reasoning_counts_toward_the_cap_and_is_dropped_past_it():
    out = await collect(
        deltas(reasoning_delta("ok then"), reasoning_delta(LONG), text("Answer."),
               usage(400), done()),
        10,
    )  # fmt: skip
    assert text_of(out) == ""  # the cap went on reasoning, as max_tokens does upstream
    assert sum(1 for d in out if d.kind is DeltaKind.USAGE and d.usage is None) == 1
    assert out[-1].finish_reason == "length"


async def test_errors_pass_and_nothing_follows_a_cut_but_usage_and_the_end():
    tool = Delta(kind=DeltaKind.TOOL_CALL, tool_call={"index": 0})
    out = await collect(deltas(text(LONG), tool, usage(500), done()), 5)
    assert [d.kind for d in out] == [DeltaKind.TEXT, DeltaKind.USAGE, DeltaKind.DONE]
    err = Delta(kind=DeltaKind.ERROR, text="masked")
    assert (await collect(deltas(err), 5)) == [err]


@pytest.mark.parametrize("stream", [True, False])
async def test_the_e2ee_adapter_cuts_a_reply_longer_than_max_tokens(tmp_path, key_env, stream):
    """A fixture reply far longer than the 8 tokens asked (the probe's case)."""
    tee = FakeTee(reply=LONG, thought="ok")
    sup = make(tee, tmp_path, key_env)
    out, _ = await run(sup, req(stream=stream, max_tokens=8))
    shown = text_of(out)
    assert shown and LONG.startswith(shown) and tokens_low(shown) + tokens_low("ok") <= 8
    assert len(shown) < len(LONG) // 10
    assert out[-1].kind is DeltaKind.DONE and out[-1].finish_reason == "length"
    # Read to the end: Venice's usage (what we pay for) is there.
    assert any(d.kind is DeltaKind.USAGE and d.usage for d in out)


@pytest.mark.parametrize("stream", [True, False])
async def test_the_e2ee_adapter_leaves_an_answer_within_max_tokens_alone(tmp_path, key_env, stream):
    tee = FakeTee()
    out, _ = await run(make(tee, tmp_path, key_env), req(stream=stream, max_tokens=64))
    assert text_of(out) == "Hello from the enclave" and out[-1].finish_reason == "stop"


async def test_only_e2ee_routes_are_wrapped(tmp_path, key_env, monkeypatch):
    from fugal_gateway.suppliers import venice_e2ee as adapter

    seen = []
    monkeypatch.setattr(adapter, "cap_output", lambda s, n, route_id="": seen.append(route_id) or s)
    sup = make(FakeTee(), tmp_path, key_env)
    for r in sup.routes():
        gen = sup.stream(r, req(), request_id="r")
        await gen.aclose()
    assert seen == ["venice:qwen/qwen3.8-27b"]
