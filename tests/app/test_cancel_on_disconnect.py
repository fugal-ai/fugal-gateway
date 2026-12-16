"""Cancel on disconnect (review 5, 2026-12-06, the owner's rule): Fugal must not cost a buyer
more than going direct when they stop an answer.

For a supplier whose adapter declares it can be cancelled with its usage read after the
fact, and that the operator switched on (``FUGAL_GATEWAY_CANCEL_ON_DISCONNECT``), a
disconnect closes the call at once, frees the running slot as soon as the connection is
closed, and settles on the supplier's own usage of the cancelled call: the house's cost is
the supplier's cost up to the cancel and the bill equals it within the bounds. No usage in
the window: the bounded estimate of what was RECEIVED (never the low estimate). Every
production adapter declares "cannot" today (read to the end, billed as reported) until its
launch-day paid cancel check passes."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.suppliers.base import CancelCapability, cancel_capability
from tests.fakes.upstream import FakeUpstream

from . import world as W
from .test_absorb_brake import RETAIL
from .test_exposure import bearer
from .test_never_purchased import starter
from .test_prompt_caching import MARKET, caching_model, direct

THAI = "ภาษาไทยเป็นภาษาที่ไม่มีการเว้นวรรคระหว่างคำทำให้การตัดคำเป็นเรื่องยาก" * 60
CHINESE = "中华人民共和国是一个历史悠久的国家，人民勤劳勇敢。" * 120
EMOJI = "😀🎉🚀🔥👍" * 600
ENGLISH = "Tell me. " * 500
PROMPT_TOKENS = 3_000
TOKENS_PER_PIECE = 7  # what the fake supplier bills per piece it produced


def official(inp: int, out: int) -> int:
    return price(RETAIL, Usage(input_tokens=inp, output_tokens=out))


@pytest.fixture
async def world(tmp_path, monkeypatch):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)
    produced = {"n": 0}
    original = FakeUpstream._sse

    async def counted(self, model):
        async for b in original(self, model):
            if b'"content": "' in b and b'"content": ""' not in b:
                produced["n"] += 1
            yield b

    monkeypatch.setattr(FakeUpstream, "_sse", counted)
    w.extra["produced"] = produced
    yield w
    await w.aclose()


def cancellable(world, *, usage_after: bool = True, delay_s: float = 0.0) -> None:
    """Switch the world's aggregator to a cancellable adapter whose after-the-fact usage is
    what it produced up to the cancel (as a generation record would say)."""
    sup = world.gw.suppliers["openrouter"]
    sup.cancel_capability = CancelCapability(True, True, "test: a cancellable supplier")

    async def usage_after_cancel(route, request_id):
        await asyncio.sleep(delay_s)
        if not usage_after:
            return None
        out = world.extra["produced"]["n"] * TOKENS_PER_PIECE
        return Usage(input_tokens=PROMPT_TOKENS, output_tokens=out), "%.12f" % (
            official(PROMPT_TOKENS, out) / 1e12
        )

    sup.usage_after_cancel = usage_after_cancel
    world.gw.config = dataclasses.replace(
        world.gw.config, cancel_on_disconnect=frozenset({"openrouter"}), cancel_usage_window_s=1.0
    )


def long_answer(world) -> None:
    world.extra["produced"]["n"] = 0
    up = world.openrouter
    up.chunks = ["Answer: forty-two. "] + ["filler text " * 5] * 100
    up.delay_s = 0.02
    up.usage = {"prompt_tokens": PROMPT_TOKENS, "completion_tokens": 100 * TOKENS_PER_PIECE}
    up.cost_text = "%.12f" % (official(PROMPT_TOKENS, 100 * TOKENS_PER_PIECE) / 1e12)


async def stop_after(world, prompt: str, after_s: float = 0.2) -> None:
    req = {
        "model": W.MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 4_000,
        "stream": True,
    }
    async with world.client() as c:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()}),
                after_s,
            )


@pytest.mark.parametrize("bought", [True, False], ids=["paid", "starter"])
@pytest.mark.parametrize(
    "prompt", [THAI, CHINESE, EMOJI, ENGLISH], ids=["thai", "zh", "emoji", "en"]
)
async def test_a_cancelled_call_costs_and_bills_the_suppliers_usage_up_to_the_cancel(
    world, prompt, bought
):
    starter(world, 50_000_000 if bought else 1_000_000, bought=bought)
    cancellable(world)
    long_answer(world)
    await stop_after(world, prompt)
    await world.settle()
    row = world.rows()[-1]
    out = row["output_tokens"]
    assert 0 < out < 30 * TOKENS_PER_PIECE  # stopped early: far below the full answer (700)
    assert not row["estimated"] and row["cost_source"] == "reported"
    assert row["cost_pico"] == official(PROMPT_TOKENS, out)  # the supplier's cost to the cancel
    assert row["bill_pico"] == row["cost_pico"]  # cost x 1.05 capped at the official price
    assert world.extra["produced"]["n"] * TOKENS_PER_PIECE == out  # nothing after the cancel
    if not bought:
        assert await world.gw.absorbed_total(W.USER) == 0


async def test_eight_cancelled_answers_give_their_slots_back_at_once(world):
    world.paid(credit_micro=50_000_000)
    cancellable(world, delay_s=0.3)  # the usage lookup is slow: slots are freed before it
    long_answer(world)
    await asyncio.gather(*(stop_after(world, "go", 0.1) for _ in range(8)))
    await asyncio.sleep(0.05)
    assert world.gw.exposure.running(W.USER) == 0  # connections closed: slots back
    assert world.gw.exposure.reserved_pico(W.USER) > 0  # money held until the accounts
    async with world.client() as c:
        r = await c.post(
            "/v1/chat/completions",
            json={
                "model": W.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 10,
            },
            headers={**bearer(), **direct()},
        )
    assert r.status_code == 200, r.text
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_no_usage_after_the_cancel_bills_the_bounded_estimate_of_what_was_received(world):
    starter(world, 1_000_000, bought=False)
    cancellable(world, usage_after=False)
    long_answer(world)
    await stop_after(world, ENGLISH)
    await world.settle()
    row = world.rows()[-1]
    assert row["estimated"] and row["bill_pico"] > 0
    received = world.extra["produced"]["n"]
    assert row["output_tokens"] <= -(-(len("Answer: forty-two. ") + received * 60) // 4)
    assert row["output_tokens"] > 0  # what was received, not the low estimate of delivered


async def test_a_supplier_not_switched_on_is_read_to_the_end(world):
    """Declared but not switched on by the operator: read to the end, billed as reported."""
    world.paid(credit_micro=50_000_000)
    world.gw.suppliers["openrouter"].cancel_capability = CancelCapability(True, True, "t")
    long_answer(world)
    await stop_after(world, "go")
    await world.settle()
    row = world.rows()[-1]
    assert row["output_tokens"] == 100 * TOKENS_PER_PIECE  # the whole answer, as reported


async def test_on_a_route_that_cannot_be_cancelled_the_429_says_cancelled_answers_still_run(world):
    world.paid(credit_micro=50_000_000)
    long_answer(world)
    await asyncio.gather(*(stop_after(world, "go", 0.1) for _ in range(8)))
    async with world.client() as c:
        r = await c.post(
            "/v1/chat/completions",
            json={
                "model": W.MODEL,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 10,
            },
            headers={**bearer(), **direct()},
        )
    assert r.status_code == 429
    assert "cancelled may still be finishing" in r.json()["error"]["message"]
    await world.settle()


def test_every_production_adapter_declares_cannot():
    from fugal_gateway.suppliers import MockSupplier, OpenAICompatSupplier, OpenRouterSupplier
    from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
    from fugal_gateway.suppliers.native import NativeWireSupplier

    for cls in (
        OpenRouterSupplier,
        OpenAICompatSupplier,
        NativeWireSupplier,
        MinerRelaySupplier,
        MockSupplier,
    ):
        cap = cancel_capability(cls)
        assert not cap.can and cap.source.startswith("cannot"), cls.__name__


# ---------------------------------------------------------------- review 6


def lookup(world, answers):
    """The aggregator switched on, its usage lookup answering ``answers`` in turn (the last
    repeats); every call counted in ``world.extra["lookups"]``."""
    cancellable(world)
    world.extra["lookups"] = 0

    async def usage_after_cancel(route, request_id):
        i = world.extra["lookups"]
        world.extra["lookups"] += 1
        a = answers[min(i, len(answers) - 1)]
        return a(world) if callable(a) else a

    world.gw.suppliers["openrouter"].usage_after_cancel = usage_after_cancel


def produced_usage(world):
    out = world.extra["produced"]["n"] * TOKENS_PER_PIECE
    return Usage(input_tokens=PROMPT_TOKENS, output_tokens=out), "%.12f" % (
        official(PROMPT_TOKENS, out) / 1e12
    )


@pytest.mark.parametrize(
    "answer",
    [(Usage(input_tokens=20, output_tokens=30), "not-a-number"), ("garbage",), ("x", "0.1")],
    ids=["cost-unreadable", "not-a-pair", "not-usage"],
)
async def test_usage_the_adapter_cannot_price_bills_the_estimate_at_once(
    world, monkeypatch, answer
):
    """Review 6, E2: a looked-up record the adapter cannot price is not usage. The estimate of
    what was received is billed at once: no watchdog, the reservation given back, the row
    billed (before: ``supplier.cost`` raised outside the lookup's try, the run waited for its
    watchdog with the money held, and nobody was billed)."""
    from fugal_gateway.handlers import run as run_module

    world.paid(credit_micro=5_000_000)
    world.gw.attempt_cap_s = 0.5
    monkeypatch.setattr(run_module, "WATCHDOG_MARGIN_S", 0.2)
    lookup(world, [answer])
    long_answer(world)
    await stop_after(world, ENGLISH, 0.1)
    await world.settle()
    row = world.rows()[-1]
    assert world.gw.stats.anomalies.get(run_module.RUN_WATCHDOG) is None
    assert world.extra["lookups"] == 1  # not retried: the record will not price better
    assert row["estimated"] and row["bill_pico"] > 0 and row["state"] != "open"
    assert world.gw.exposure.reserved_pico(W.USER) == 0
    assert world.gw.exposure.running(W.USER) == 0


async def test_the_lookup_is_retried_inside_the_window(world):
    """Review 6, X06: a record not there yet is looked for again until the window ends."""
    world.paid(credit_micro=50_000_000)
    lookup(world, [None, None, produced_usage])
    long_answer(world)
    await stop_after(world, ENGLISH)
    await world.settle()
    row = world.rows()[-1]
    assert world.extra["lookups"] == 3
    assert not row["estimated"] and row["cost_source"] == "reported"
    assert row["output_tokens"] == world.extra["produced"]["n"] * TOKENS_PER_PIECE


@pytest.mark.parametrize("how", ["cut", "no-usage"])
async def test_no_lookup_while_the_buyer_is_still_there(world, how):
    """Review 6, X10: the lookup is for a call WE cancelled. A supplier that breaks (or ends
    without usage) while the buyer is still reading is billed as before: the low delivered
    estimate, or the bounded cost estimate; its record is never looked up."""
    world.paid(credit_micro=50_000_000)
    lookup(world, [produced_usage])
    up = world.openrouter
    up.chunks = ["Answer: forty-two. "] * 5
    if how == "cut":
        up.cut_after = 3
    else:
        up.send_usage = False
    async with world.client() as c:
        await c.post(
            "/v1/chat/completions",
            json={
                "model": W.MODEL,
                "messages": [{"role": "user", "content": ENGLISH}],
                "max_tokens": 4_000,
                "stream": True,
            },
            headers={**bearer(), **direct()},
        )
    await world.settle()
    row = world.rows()[-1]
    assert world.extra["lookups"] == 0
    assert row["estimated"]


def test_stops_billing_alone_is_not_enough():
    """Review 6, X02: cancelling needs both halves of the declaration."""
    assert not CancelCapability(True, False, "t").can
    assert not CancelCapability(False, True, "t").can
    assert CancelCapability(True, True, "t").can


async def test_a_supplier_that_stops_billing_but_has_no_usage_record_is_read_to_the_end(world):
    """Review 6, X02: switched on by the operator, but the adapter cannot read a cancelled
    call's usage: not cancelled; read to the end, billed as reported."""
    world.paid(credit_micro=50_000_000)
    world.gw.suppliers["openrouter"].cancel_capability = CancelCapability(True, False, "t")
    world.gw.config = dataclasses.replace(
        world.gw.config, cancel_on_disconnect=frozenset({"openrouter"})
    )
    long_answer(world)
    await stop_after(world, "go")
    await world.settle()
    row = world.rows()[-1]
    assert row["output_tokens"] == 100 * TOKENS_PER_PIECE
    assert not row["estimated"]


@pytest.mark.parametrize("raw", ["0", "0.5", "10.5", "15", "3600", "nan", "x"])
def test_the_usage_window_is_bounded_when_the_config_is_read(raw):
    """Review 6: the lookup runs inside the run watchdog's margin; a window near or above it
    could race the watchdog, so the config refuses it."""
    from fugal_gateway.config import ConfigError, GatewayConfig

    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S"):
        GatewayConfig.from_env({"FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S": raw})


def test_the_window_bound_leaves_room_inside_the_watchdog():
    from fugal_gateway.config import CANCEL_USAGE_WINDOW_MAX_S, GatewayConfig
    from fugal_gateway.handlers.run import WATCHDOG_MARGIN_S

    assert CANCEL_USAGE_WINDOW_MAX_S + 5 <= WATCHDOG_MARGIN_S
    assert GatewayConfig.from_env({}).cancel_usage_window_s == 10.0
    for raw, v in (("1", 1.0), ("2.5", 2.5), ("10", 10.0)):
        cfg = GatewayConfig.from_env({"FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S": raw})
        assert cfg.cancel_usage_window_s == v


async def test_a_listed_id_that_switches_nothing_on_is_an_operator_problem(world, caplog):
    """Review 6: an id in FUGAL_GATEWAY_CANCEL_ON_DISCONNECT that no supplier has (a typo),
    or whose adapter declares "cannot", is a start-up warning and an operator /health
    problem; the public /health is unchanged."""
    import logging

    from fugal_gateway.app import build_app

    world.gw.config = dataclasses.replace(
        world.gw.config, cancel_on_disconnect=frozenset({"openrouter", "open-router"})
    )
    local = (await world.get("/health")).json()
    assert local["problems"] == [
        "FUGAL_GATEWAY_CANCEL_ON_DISCONNECT names 'open-router', which is not a configured "
        "supplier: nothing is cancelled for it.",
        "FUGAL_GATEWAY_CANCEL_ON_DISCONNECT names supplier 'openrouter', whose adapter "
        "declares it cannot be cancelled: its answers are still read to the end.",
    ]
    public = (await world.get("/health", {"x-forwarded-for": "203.0.113.9"})).json()
    assert "problems" not in public and "open-router" not in json_text(public)
    # At start (the lifespan; its shutdown closes the gateway, so this comes last).
    with caplog.at_level(logging.WARNING, logger="fugal_gateway.app"):
        app = build_app(world.gw, run_jobs=False)
        await lifespan_start_stop(app)
    assert sum("FUGAL_GATEWAY_CANCEL_ON_DISCONNECT" in r.getMessage() for r in caplog.records) == 2


async def test_a_listed_supplier_that_declares_it_can_is_no_problem(world):
    cancellable(world)
    assert (await world.get("/health")).json()["problems"] == []


def json_text(body) -> str:
    import json

    return json.dumps(body)


async def lifespan_start_stop(app) -> None:
    """Run an ASGI app's start-up and shutdown once."""
    sent = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive():
        return sent.pop(0)

    async def send(message):
        pass

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
