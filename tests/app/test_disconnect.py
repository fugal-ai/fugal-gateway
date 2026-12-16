"""A buyer who leaves is still charged for what the supplier did (docs/CONTRACTS.md
section 5; the old server skipped the charge). Driven through the raw ASGI interface so
the test can hang up in the middle of a response."""

import asyncio

from fugal_gateway.contracts.money import apply_margin, ceil_div
from fugal_gateway.contracts.types import JournalState

from . import world as W
from .helpers import RawCall

AUTH = {"authorization": "Bearer " + W.TOKEN}
SLOW = ["ANSWER-CANARY one ", "two ", "three ", "four ", "five"]


def slow_world(tmp_path, **upstream):
    return W.build_world(
        tmp_path, openrouter=W.answering(chunks=list(SLOW), cost_text="0.000412", **upstream)
    )


def text_frames(call: RawCall) -> int:
    return call.body.count(b'"content": "')


async def hang_up_after_first_text(world, path="/v1/chat/completions", body=None):
    call = RawCall(world.app, path, body or W.chat(stream=True), AUTH).start()
    # The role chunk carries an empty content; wait for a real delta.
    await call.until(lambda c: b"ANSWER-CANARY one" in c.body)
    await call.hang_up()
    return call


async def test_disconnect_mid_stream_usage_arrives_late_and_is_charged_exactly(
    tmp_path, request_lines
):
    world = slow_world(tmp_path, delay_s=0.03, usage_delay_s=0.1)
    try:
        world.paid()
        call = await hang_up_after_first_text(world)
        assert call.status == 200 and not call.ended  # the stream was cut, not finished
        assert b"[DONE]" not in call.body and b'"meta"' not in call.body
        # The handler has returned; the request is still open in the journal.
        assert [r["state"] for r in world.rows()] == [JournalState.OPEN.value]
        await world.settle()
        (row,) = world.rows()
        # The usage frame arrived inside the grace period: the supplier's own numbers.
        assert row["state"] == "settled" and row["estimated"] == 0
        assert (row["input_tokens"], row["output_tokens"]) == (12, 5)
        assert (row["cost_pico"], row["cost_source"]) == (412_000_000, "reported")
        assert row["bill_pico"] == 576_800_000
        assert list(world.settlements()) == ["gw:" + row["request_id"]]
        assert world.sb.balance(W.USER) == 5_000_000 - 577
        (line,) = request_lines()
        assert line["client_gone"] is True and line["settle"] == "settled"
        assert line["bill_pico"] == 576_800_000
    finally:
        await world.aclose()


async def test_disconnect_mid_stream_usage_after_the_grace_is_still_the_real_usage(
    tmp_path, request_lines
):
    """Review 4 (C1): a buyer who leaves gets no discount. The answer is read to its END
    (bounded by the attempt's cap), not only the grace (0.3 s here): the usage frame that
    comes 1.5 s later is billed exactly, and the running slot stays taken until then."""
    world = slow_world(tmp_path, delay_s=0.03, usage_delay_s=1.5)
    try:
        world.paid()
        await hang_up_after_first_text(world, "/v1/messages", W.messages(stream=True))
        await asyncio.sleep(0.6)  # past the grace: the supplier is still being read
        assert world.gw.exposure.running(W.USER) == 1
        await world.settle()
        (row,) = world.rows()
        assert row["state"] == "settled" and row["estimated"] == 0
        assert (row["input_tokens"], row["output_tokens"]) == (12, 5)
        assert row["cost_source"] == "reported"
        assert world.gw.exposure.running(W.USER) == 0
        assert world.gw.exposure.reserved_pico(W.USER) == 0
        (line,) = request_lines()
        assert line["client_gone"] is True and line["settle"] == "settled"
    finally:
        await world.aclose()


async def test_disconnect_when_the_answer_never_ends_by_the_cap_bills_the_bounded_estimate(
    tmp_path, request_lines
):
    """The answer has not ended by the attempt's cap (0.5 s here): read stops there, and the
    leaver is billed the relay's estimate of what was produced, bounded by the hold, not the
    low delivered estimate."""
    world = slow_world(tmp_path, delay_s=0.03, usage_delay_s=30.0)
    try:
        world.paid()
        world.gw.attempt_cap_s = 0.5
        await hang_up_after_first_text(world, "/v1/messages", W.messages(stream=True))
        started = asyncio.get_running_loop().time()
        await world.settle()
        assert asyncio.get_running_loop().time() - started < 5.0
        (row,) = world.rows()
        assert row["state"] == "settled" and row["estimated"] == 1
        assert row["cost_source"] == "estimated" and row["pricing_policy"] == "legacy_margin"
        # Every character the upstream produced, at four a token, rounded up.
        produced = ceil_div(len("".join(SLOW)), 4)
        assert row["output_tokens"] == produced and row["input_tokens"] > 0
        assert row["bill_pico"] == apply_margin(row["cost_pico"], 1400)
        (line,) = request_lines()
        assert line["client_gone"] is True and line.get("cost_estimate_billed") is True
    finally:
        await world.aclose()


async def test_disconnect_while_waiting_for_a_non_streaming_answer_is_still_charged(tmp_path):
    world = slow_world(tmp_path, delay_s=0.05)
    try:
        world.paid()
        call = RawCall(world.app, "/v1/chat/completions", W.chat(), AUTH).start()
        while not world.openrouter.calls:
            await asyncio.sleep(0.005)
        await call.hang_up()
        await world.settle()
        (row,) = world.rows()
        assert row["state"] == "settled" and row["bill_pico"] == 576_800_000
        assert len(world.settlements()) == 1
    finally:
        await world.aclose()


async def test_cancelling_the_request_task_does_not_cancel_the_charge(tmp_path):
    world = slow_world(tmp_path, delay_s=0.03)
    try:
        world.paid()
        call = RawCall(world.app, "/v1/chat/completions", W.chat(stream=True), AUTH).start()
        await call.until(lambda c: b"ANSWER-CANARY one" in c.body)
        call.task.cancel()  # what a server does to the handler when it shuts a connection
        await asyncio.gather(call.task, return_exceptions=True)
        await world.settle()
        (row,) = world.rows()
        assert row["state"] == "settled" and row["bill_pico"] > 0
        assert len(world.settlements()) == 1
    finally:
        await world.aclose()


async def test_a_disconnect_before_the_supplier_answers_does_not_fall_back(tmp_path):
    # The buyer leaves while the first route is still silent, and that route then fails.
    # Nobody is waiting, so the next route is not called and nothing is charged.
    world = W.build_world(
        tmp_path, cheaper=W.answering(statuses=[503], cost_text=None, delay_s=0.0)
    )
    try:
        world.paid()
        gate = asyncio.Event()
        real = world.cheaper.handler

        async def held(request):
            await gate.wait()
            return await real(request)

        world.gw.suppliers["cheaper"]._client = None
        world.gw.suppliers["cheaper"]._transport = __import__("httpx").MockTransport(held)
        call = RawCall(
            world.app,
            "/v1/chat/completions",
            W.chat(model=W.MODEL, stream=True),
            {**AUTH, "x-test-all-suppliers": "1"},
        ).start()
        await call.until(lambda c: c.status == 200)
        await call.hang_up()
        gate.set()
        await world.settle()
        (row,) = world.rows()
        assert row["state"] == "abandoned" and row["route_id"] == f"cheaper:{W.MODEL}"
        assert world.openrouter.calls == 0 and world.settlements() == {}
    finally:
        await world.aclose()
