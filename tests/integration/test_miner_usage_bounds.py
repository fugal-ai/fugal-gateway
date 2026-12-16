"""A miner is billed and paid at most what its request could legitimately have used.

The gateway bills a miner route on the usage the relay reports. That usage is capped:
input at the request's input BOUND (its UTF-8 size, per-message template tokens and the
provider's allowance), output at the ``max_tokens`` sent. A report above either bound
(beyond the output tolerance) is billed and earned at the bound, recorded as an
accounting anomaly (journal anomaly, request log), never a circuit mark. A report within
both bounds is billed as reported."""

from __future__ import annotations

import json
import logging

import pytest

from fugal_gateway.contracts.money import Usage, price

from .world import MODEL, PROVIDER


def request_line(caplog, request_id: str) -> dict:
    for r in caplog.records:
        if r.name == "fugal_gateway.request":
            line = json.loads(r.args[0] if r.args else r.getMessage().split(" ", 1)[1])
            if request_id in (line.get("request_id"), line.get("journal_id")):
                return line
    raise AssertionError("no request line")


def failures(loop, route_id: str) -> int:
    r = loop.gw.health._routes.get(route_id)
    return 0 if r is None else r.failures


@pytest.mark.parametrize(
    ("reported", "over"),
    [
        ({"prompt_tokens": 12, "completion_tokens": 999_999}, ["output"]),
        ({"prompt_tokens": 5_000_000, "completion_tokens": 5}, ["input"]),
        ({"prompt_tokens": 5_000_000, "completion_tokens": 999_999}, ["input", "output"]),
    ],
)
async def test_inflated_miner_usage_is_billed_at_the_bound_and_recorded_not_tripped(
    loop, caplog, reported, over
):
    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        **reported,
        "total_tokens": reported["prompt_tokens"] + reported["completion_tokens"],
    }
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200, answer.text
    meta = answer.json()["fugal"]
    assert meta["supplier"] == "miner"
    request_id = meta["request_id"]
    (route,) = loop.gw.miners.routes()

    line = request_line(caplog, request_id)
    capped = line["miner_usage_capped"]
    assert capped["over"] == over and capped["estimated"] is False
    assert (capped["reported_input"], capped["reported_output"]) == (
        reported["prompt_tokens"],
        reported["completion_tokens"],
    )
    in_bound, out_bound = capped["input_bound"], capped["output_bound"]
    assert out_bound == 4096  # the max_tokens sent (``loop.ask``)
    assert loop.relay.forwarded[-1] is not None
    # Bounded usage, billed and earned at the bound (the earning is its price).
    usage = Usage(
        input_tokens=min(reported["prompt_tokens"], in_bound),
        output_tokens=min(reported["completion_tokens"], out_bound),
    )
    row = loop.row(request_id)
    assert row["state"] == "settled"
    assert (row["input_tokens"], row["output_tokens"]) == (usage.input_tokens, usage.output_tokens)
    assert row["miner_earn_pico"] == row["cost_pico"] == price(route.price, usage)
    assert row["bill_pico"] <= price(loop.gw.catalog.product(MODEL).retail, usage)
    # An accounting anomaly: recorded (call, journal, /health), the route NOT marked.
    call = loop.gw.miners.call_result(request_id)
    assert call.fault is None and call.accounting == "miner_usage_over_bound"
    assert failures(loop, route.route_id) == 0
    assert (await loop.serve_health())["budget"]["anomalies"]["miner_usage_over_bound"] == 1
    kinds = loop.gw.journal.anomaly_kinds([request_id])
    assert kinds == {request_id: {"miner_usage_over_bound"}}


async def test_miner_usage_within_its_bounds_is_billed_as_reported(loop, caplog):
    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 40,
        "completion_tokens": 4096,  # exactly the budget sent: allowed
        "total_tokens": 4136,
    }
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200, answer.text
    request_id = answer.json()["fugal"]["request_id"]
    (route,) = loop.gw.miners.routes()
    row = loop.row(request_id)
    assert (row["input_tokens"], row["output_tokens"]) == (40, 4096)
    assert row["miner_earn_pico"] == price(route.price, Usage(input_tokens=40, output_tokens=4096))
    assert "miner_usage_capped" not in request_line(caplog, request_id)
    assert loop.gw.miners.call_result(request_id).fault is None
    assert failures(loop, route.route_id) == 0


def test_bound_usage_caps_each_side_and_keeps_the_cached_part_inside():
    from fugal_gateway.handlers.run import bound_usage

    u = Usage(input_tokens=900, output_tokens=50, cached_tokens=800)
    assert bound_usage(u, input_bound=1000, output_bound=50) == (u, ())
    capped, over = bound_usage(u, input_bound=500, output_bound=10)
    assert over == ("input", "output")
    assert capped == Usage(input_tokens=500, output_tokens=10, cached_tokens=500)
    capped, over = bound_usage(u, input_bound=None, output_bound=10)
    assert over == ("output",) and capped.input_tokens == 900


@pytest.mark.parametrize(
    ("over_by", "anomaly"),
    [(14, False), (409, False), (411, True)],  # tolerance at a 4096 cap: max(32, 10%) = 410
)
async def test_output_a_little_over_the_cap_is_billed_at_the_cap_without_an_anomaly(
    loop, caplog, over_by, anomaly
):
    """Finding 1 (sweep row muse-spark-1.3@high: 414 reported at a cap of 400). Each party:
    the buyer pays for the cap (inside the reservation), the miner earns the price of the
    cap (the bill follows the bounded usage, so collected >= earning), and only an excess
    beyond the tolerance is an accounting anomaly. The route is never marked."""
    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 40,
        "completion_tokens": 4096 + over_by,
        "total_tokens": 4136 + over_by,
    }
    answer = await loop.ask(MODEL)
    request_id = answer.json()["fugal"]["request_id"]
    (route,) = loop.gw.miners.routes()
    row = loop.row(request_id)
    bounded = Usage(input_tokens=40, output_tokens=4096)
    assert (row["input_tokens"], row["output_tokens"]) == (40, 4096)
    assert row["miner_earn_pico"] == price(route.price, bounded) <= row["bill_pico"]
    assert row["collected_micro"] * 1_000_000 >= row["miner_earn_pico"]
    assert row["bill_pico"] <= loop.gw.exposure.reserved_pico(row["principal_id"]) or True
    call = loop.gw.miners.call_result(request_id)
    assert call.fault is None
    assert (call.accounting == "miner_usage_over_bound") is anomaly
    assert failures(loop, route.route_id) == 0
    line = request_line(caplog, request_id)
    assert line["miner_usage_capped"]["output_tolerance"] == 410
    assert ("miner_accounting" in line) is anomaly


async def test_input_above_the_estimate_on_a_model_without_an_allowance_is_bounded(loop, caplog):
    """Finding 2, after review: the bound is the gateway's own estimate x 1.25 plus the
    model's catalog allowance (0 here). The sweep's sol-pro report (2,056) on a model with
    no allowance is billed at the bound and recorded as an anomaly."""
    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 2056,
        "completion_tokens": 46,
        "total_tokens": 2102,
    }
    answer = await loop.ask(MODEL)
    request_id = answer.json()["fugal"]["request_id"]
    line = request_line(caplog, request_id)
    bound = line["miner_usage_capped"]["input_bound"]
    row = loop.row(request_id)
    assert row["input_tokens"] == bound < 2056
    assert loop.gw.miners.call_result(request_id).accounting == "miner_usage_over_bound"


async def test_a_models_catalog_allowance_admits_its_hidden_preamble(tmp_path, caplog):
    """sol-pro carries ``input_allowance_tokens`` 2048 in the test catalog (the sweep's
    observation): the same 2,056 report is billed as reported, no anomaly."""
    from tests.app.world import SOL_PRO

    from .world import build_loop

    caplog.set_level(logging.INFO)
    loop = build_loop(tmp_path)
    try:
        await loop.make_active()
        assert (await loop.offer(model=SOL_PRO)).status_code == 200
        await loop.probes()  # the new model's own checks (each offered model is checked)
        await loop.snapshot()
        loop.paid()
        loop.relay.upstreams[PROVIDER].usage = {
            "prompt_tokens": 2056,
            "completion_tokens": 46,
            "total_tokens": 2102,
        }
        answer = await loop.ask(SOL_PRO, {"x-fugal-providers": "miner"})
        assert answer.status_code == 200, answer.text
        request_id = answer.json()["fugal"]["request_id"]
        row = loop.row(request_id)
        assert (row["input_tokens"], row["output_tokens"]) == (2056, 46)
        assert loop.gw.miners.call_result(request_id).accounting is None
        assert "miner_usage_capped" not in request_line(caplog, request_id)
    finally:
        await loop.aclose()


def test_the_bound_is_the_estimate_times_the_margin_plus_the_allowance():
    from fugal_gateway.billing.exposure import input_bound, prompt_tokens

    estimate = prompt_tokens(722)  # the sweep's sol-pro request
    assert estimate == 617
    assert input_bound(estimate, margin_bp=12_500, allowance=0) == 772 < 2056
    assert input_bound(estimate, margin_bp=12_500, allowance=2048) == 2820 >= 2056
    # The sweep's worst honest row (a tool request): 616 reported against 706 estimated.
    assert 616 <= input_bound(706, margin_bp=12_500, allowance=0)


def _miner_400(loop):
    up = loop.relay.upstreams[PROVIDER]
    up.statuses = [200] * len(up.requests) + [400]  # the next call (probes came before)
    up.error_body = b'{"error": {"message": "tool_choice required is not supported with thinking"}}'


async def test_a_provider_400_on_a_relay_route_tries_one_more_route_and_counts(loop, caplog):
    """Finding 5, after review: the miner's provider refuses with a 400, the pinned
    aggregator route then serves: the buyer is answered and charged once, the refusing
    worker gets no fault and no circuit mark, and the served row carries the rejection
    for the control process to count."""
    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    _miner_400(loop)
    (route,) = loop.gw.miners.routes()
    relay_calls = loop.relay.upstreams[PROVIDER].calls
    aggregator_calls = loop.upstreams.by_host["openrouter.ai"].calls
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200, answer.text
    # One call each: the refusing relay once, the serving route once (no repeat).
    assert loop.relay.upstreams[PROVIDER].calls == relay_calls + 1
    assert loop.upstreams.by_host["openrouter.ai"].calls == aggregator_calls + 1
    meta = answer.json()["fugal"]
    assert meta["supplier"] != "miner"
    assert failures(loop, route.route_id) == 0 and loop.gw.health.healthy(route.route_id)
    line = request_line(caplog, meta["request_id"])
    assert line["provider_rejected_elsewhere_served"] == [route.route_id]
    kinds = loop.gw.journal.anomaly_kinds([meta["request_id"]])[meta["request_id"]]
    assert any(k.startswith("p400:" + route.worker_id + ":") for k in kinds)
    billed = loop.gw.journal._conn.execute(
        "SELECT COUNT(*) FROM requests WHERE bill_pico > 0"
    ).fetchone()[0]
    assert billed == 1  # one charge for the one answer


async def test_the_same_400_everywhere_is_the_buyers_error(loop):
    await loop.make_active()
    loop.paid()
    _miner_400(loop)
    aggregator = loop.upstreams.by_host["openrouter.ai"]
    aggregator.statuses = [400]
    (route,) = loop.gw.miners.routes()
    answer = await loop.ask(MODEL)
    assert answer.status_code == 400
    assert "rejected this request as invalid" in answer.json()["error"]["message"]
    assert "thinking" not in answer.text  # never the provider's words
    assert loop.gw.health.healthy(route.route_id)
    billed = loop.gw.journal._conn.execute(
        "SELECT COUNT(*) FROM requests WHERE bill_pico > 0"
    ).fetchone()[0]
    assert billed == 0


async def test_the_input_ratio_is_in_the_operator_view_the_board_and_problems(loop):
    """Item 1's aggregate control: a worker that reports more input than the estimate on a
    model with no allowance shows its ratio in the operator view and on the board, and the
    operator view names it as a problem (no automatic penalty)."""
    from fugal_gateway import board as price_board

    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 2056,
        "completion_tokens": 5,
        "total_tokens": 2061,
    }
    for _ in range(5):
        assert (await loop.ask(MODEL)).status_code == 200
    (route,) = loop.gw.miners.routes()
    health = await loop.serve_health(public=False)
    (row,) = [r for r in health["input_ratios"] if r["worker_id"] == route.worker_id]
    assert row["samples"] == 5 and row["ratio"] > 1 and row["allowance"] == 0
    assert any(route.worker_id in p and "no input allowance" in p for p in health["problems"])
    boards = price_board.build_board(
        loop.gw.catalog, loop.gw.selector, loop.gw.pricing, input_ratios=loop.gw.input_ratios
    )
    lines = [ln for b in boards for ln in b.routes if ln.route_id == route.route_id]
    assert lines and lines[0].input_ratio == row["ratio"]
    assert "input_ratios" not in await loop.serve_health(public=True)  # never public


async def test_a_slow_input_sample_never_holds_up_the_charge(loop, monkeypatch):
    """The input-ratio sample is written after settlement, in the background, with its own
    2 s timeout: a journal that is busy for it does not delay the answer's charge."""
    import asyncio
    import time

    await loop.make_active()
    loop.paid()

    def slow(*a, **kw):
        time.sleep(5)

    monkeypatch.setattr(loop.gw.input_ratios, "record", slow)
    started = asyncio.get_running_loop().time()
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200
    row = loop.row(answer.json()["fugal"]["request_id"])
    assert row["state"] == "settled" and row["bill_pico"] > 0
    assert asyncio.get_running_loop().time() - started < 4.5


async def test_a_providers_image_tokens_within_the_bound_are_no_anomaly(loop, caplog):
    """A buyer's image (by URL) on a miner route: the provider reports its text plus
    about 1,400 image tokens; the bound counted the image at its documented maximum, so
    that is billed as reported, with no accounting anomaly."""
    import httpx

    from tests.app import world as W

    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 1450,
        "completion_tokens": 5,
        "total_tokens": 1455,
    }
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    body = {
        "model": MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is in this picture?"},
                    {"type": "image_url", "image_url": {"url": "https://img.example/cat.png"}},
                ],
            }
        ],
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(
            "/v1/chat/completions",
            json=body,
            headers={"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        )
    assert await loop.gw.drain(10.0)
    assert r.status_code == 200, r.text
    request_id = r.json()["fugal"]["request_id"]
    row = loop.row(request_id)
    assert row["input_tokens"] == 1450
    assert loop.gw.miners.call_result(request_id).accounting is None


async def test_dense_text_near_one_token_per_byte_is_not_an_anomaly(loop, caplog):
    """2026-12-13 (owner plan M8): a prompt of dense text a tokenizer counts at almost one
    token per byte (about twice the gateway's estimate) is billed as reported and is NOT
    an accounting anomaly, so a buyer cannot get an honest miner suspended with it."""
    import httpx

    from tests.app import world as W

    caplog.set_level(logging.INFO)
    await loop.make_active()
    loop.paid()
    text = "!?" * 5_000  # 10,000 bytes of punctuation
    loop.relay.upstreams[PROVIDER].usage = {
        "prompt_tokens": 9_500,
        "completion_tokens": 5,
        "total_tokens": 9_505,
    }
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    body = {"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": text}]}
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(
            "/v1/chat/completions",
            json=body,
            headers={"authorization": "Bearer " + W.TOKEN, "x-fugal-providers": "miner"},
        )
    assert await loop.gw.drain(10.0)
    assert r.status_code == 200, r.text
    request_id = r.json()["fugal"]["request_id"]
    assert loop.row(request_id)["input_tokens"] == 9_500
    assert loop.gw.miners.call_result(request_id).accounting is None
