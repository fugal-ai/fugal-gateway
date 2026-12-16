"""The Usage page's per-request detail (2026-12-05; docs/WEB_CONTRACT.md "Usage detail").

After billing confirms a settlement, a separate, best-effort, non-money call
``record_settlement_detail(p_ref, p_user, p_detail)`` (``FUGAL_GATEWAY_USAGE_DETAIL``,
default off) carries the request's detail, built from its journal row alone. An older web
database (no such function: PostgREST's 404) is logged once and ignored; a failing call
never changes the settlement, the answer or a retry."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.billing.supabase import SupabaseBilling
from fugal_gateway.contracts.types import SupplierClass

from . import world as W
from .test_prompt_caching import SONNET, cached_usage, caching_model, messages_body

MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
KEYS = {
    "v",
    "preset",
    "cached_read_tokens",
    "cached_write_tokens",
    "price_in_per_mtok_usd",
    "price_out_per_mtok_usd",
    "price_cached_in_per_mtok_usd",
    "price_cache_write_per_mtok_usd",
    "official_in_per_mtok_usd",
    "official_out_per_mtok_usd",
    "official_cached_in_per_mtok_usd",
    "official_cache_write_per_mtok_usd",
    "cost_basis",
    "capped_at_official",
    "markup_bp",
    "route_ms",
    "cost_usd",
    "cached_write_1h_tokens",
    "price_cache_write_1h_per_mtok_usd",
    "official_cache_write_1h_per_mtok_usd",
    "long_context",
}


def use_detail(w, on: bool = True) -> SupabaseBilling:
    billing = SupabaseBilling(w.http, w.sb.config(), usage_detail=on)
    w.gw.billing._billing_for = lambda kind: billing  # tests only
    w.gw.settler._billing._billing_for = lambda kind: billing
    return billing


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    w.paid()
    caching_model(w)
    use_detail(w)
    yield w
    await w.aclose()


def detail_of(w, r) -> dict:
    rid = r.json()["fugal"]["request_id"]
    return w.sb.details_written["gw:" + rid]


async def test_a_named_cached_answer_carries_its_detail(world):
    cached_usage(world, prompt=10_000, read=6_000, write=3_000, cost="0.0050")
    r = await world.post("/v1/messages", messages_body(), {})
    assert r.status_code == 200
    d = detail_of(world, r)
    assert set(d) == KEYS and d["v"] == 1
    assert d["preset"] is None  # presets removed 2026-12-14: null on every new row
    assert (d["cached_read_tokens"], d["cached_write_tokens"]) == (6_000, 3_000)
    assert (d["official_in_per_mtok_usd"], d["official_out_per_mtok_usd"]) == (2.0, 10.0)
    assert d["official_cached_in_per_mtok_usd"] == 0.1
    assert d["official_cache_write_per_mtok_usd"] == 2.5
    # Bill $0.00525 against an official $0.0106: every class at 0.4953x its official rate.
    ratio = 5_250_000_000 / 10_600_000_000
    assert d["price_in_per_mtok_usd"] == pytest.approx(2.0 * ratio, abs=1e-6)
    assert d["price_cached_in_per_mtok_usd"] == pytest.approx(0.1 * ratio, abs=1e-6)
    tokens = (1_000, 50, 6_000, 3_000)
    prices = (
        d["price_in_per_mtok_usd"],
        d["price_out_per_mtok_usd"],
        d["price_cached_in_per_mtok_usd"],
        d["price_cache_write_per_mtok_usd"],
    )
    total = sum(t * p for t, p in zip(tokens, prices, strict=True)) / 1e6
    assert total == pytest.approx(0.00525, abs=1e-8)  # the classes add up to the bill
    assert d["cost_basis"] == "reported" and d["capped_at_official"] is False
    assert d["markup_bp"] == 500 and d["route_ms"] is None
    assert d["cost_usd"] == pytest.approx(0.005)


async def test_a_capped_answer_says_so_and_is_priced_at_the_official_rates(world):
    cached_usage(world, prompt=10_000, read=6_000, write=3_000, cost="0.0106")
    r = await world.post("/v1/messages", messages_body(), {})
    d = detail_of(world, r)
    assert d["capped_at_official"] is True
    assert d["price_in_per_mtok_usd"] == 2.0 and d["price_cached_in_per_mtok_usd"] == 0.1


async def test_a_router_answer_carries_its_route_time(world):
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    d = detail_of(world, r)
    assert isinstance(d["route_ms"], int) and d["preset"] is None


async def test_an_estimated_cost_route_says_estimated(world):
    world.openrouter.cost_text = None  # no reported cost: priced from the list row
    r = await world.post(
        "/v1/chat/completions",
        {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]},
        {},
    )
    assert r.status_code == 200
    assert detail_of(world, r)["cost_basis"] == "estimated"


async def test_flag_off_sends_nothing(world):
    use_detail(world, on=False)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    assert world.sb.details_written == {}
    assert not [c for c in world.sb.calls if "record_settlement_detail" in c.path]


async def test_an_older_database_is_harmless_and_asked_once(world, caplog):
    world.sb.detail_function = False
    for _ in range(3):
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
    calls = [c for c in world.sb.calls if "record_settlement_detail" in c.path]
    assert len(calls) == 1  # paused after the 404
    assert len(world.sb.settlements) == 3  # every settlement went through
    assert all(row["state"] == "settled" for row in world.rows())
    ours = [r for r in caplog.records if r.name.startswith("fugal_gateway")]
    assert sum("record_settlement_detail" in r.getMessage() for r in ours) == 1


async def test_a_failing_detail_call_changes_nothing(world):
    world.sb.fail("/rest/v1/rpc/record_settlement_detail", 500)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200 and "fugal" in r.json()
    (row,) = world.rows()
    assert row["state"] == "settled"
    assert len(world.sb.settlements) == 1
    world.sb.heal()
    # A reconciler pass has nothing to replay: the detail is never a settlement retry.
    await world.gw.reconciler.run_once()
    assert len([c for c in world.sb.calls if "settle_request" in c.path]) == 1


async def test_written_at_most_once(world):
    r = await world.post("/v1/chat/completions", W.chat())
    rid = r.json()["fugal"]["request_id"]
    sup = world.gw.settler._billing._billing_for(None)
    again = await sup.record_settlement_detail(ref=rid, user_id=W.USER, detail={"v": 9})
    assert again is False and world.sb.details_written["gw:" + rid]["v"] == 1


def test_the_detail_is_built_from_the_row_alone():
    from fugal_gateway.ledger.settle import settlement_detail

    row = {
        "retail_in_pico": 2_000_000,
        "retail_out_pico": 10_000_000,
        "retail_cached_in_pico": None,
        "retail_cache_write_pico": None,
        "bill_pico": 0,
        "official_pico": None,
        "estimated": False,
        "cost_source": "priced",
        "capped": None,
        "preset": None,
        "cached_tokens": 0,
        "cache_write_tokens": None,
        "markup_bp": None,
        "route_ms": None,
        "cost_pico": 0,
    }
    d = settlement_detail(row)  # an older row: no official price recorded
    assert d["price_in_per_mtok_usd"] is None and d["official_in_per_mtok_usd"] == 2.0
    assert d["official_cached_in_per_mtok_usd"] == 2.0  # no cached rate: the input rate
    assert d["capped_at_official"] is None and d["cost_basis"] == "priced"
    assert dataclasses.is_dataclass(SONNET)


def test_the_classes_add_up_to_the_bill_with_one_hour_writes():
    """Review item 9: the 1-hour write class has its own price, so the classes always add up
    to the bill, a 1-hour write included."""
    from fugal_gateway.ledger.settle import settlement_detail

    row = {
        "retail_in_pico": 2_000_000,
        "retail_out_pico": 10_000_000,
        "retail_cached_in_pico": 100_000,
        "retail_cache_write_pico": 2_500_000,
        "retail_cache_write_1h_pico": 4_000_000,
        "input_tokens": 10_000,
        "cached_tokens": 4_000,
        "cache_write_tokens": 5_000,
        "cache_write_1h_tokens": 2_000,
        "output_tokens": 100,
        "bill_pico": 12_345_678_901,
        "official_pico": 18_900_000_000,
        "estimated": False,
        "cost_source": "reported",
        "capped": 0,
        "preset": "best",
        "markup_bp": 500,
        "route_ms": None,
        "cost_pico": 1,
    }
    d = settlement_detail(row)
    total = (
        1_000 * d["price_in_per_mtok_usd"]
        + 4_000 * d["price_cached_in_per_mtok_usd"]
        + 3_000 * d["price_cache_write_per_mtok_usd"]
        + 2_000 * d["price_cache_write_1h_per_mtok_usd"]
        + 100 * d["price_out_per_mtok_usd"]
    ) / 1e6
    assert total == pytest.approx(0.012345678901, abs=1e-8)
    assert d["official_cache_write_1h_per_mtok_usd"] == 4.0 and d["long_context"] is False


async def test_ordinary_load_drops_no_detail(world):
    """Review of 571799e, item 2: twenty answers at once, every detail written (a bounded
    queue with four workers; only a full queue drops)."""
    import asyncio

    from .test_exposure import bearer

    world.paid(credit_micro=50_000_000)
    async with world.client() as c:
        rs = await asyncio.gather(
            *(c.post("/v1/chat/completions", json=W.chat(), headers=bearer()) for _ in range(20))
        )
    await world.settle()
    ok = [r for r in rs if r.status_code == 200]
    assert len(world.sb.details_written) == len(ok) > 4
    assert world.gw.settler.details_dropped == 0


async def test_a_full_queue_drops_counts_and_never_delays_a_settlement(world, monkeypatch):
    import asyncio

    from fugal_gateway.ledger import settle as settle_mod

    monkeypatch.setattr(settle_mod, "DETAIL_QUEUE", 1)
    monkeypatch.setattr(settle_mod, "DETAIL_WORKERS", 1)
    monkeypatch.setattr(settle_mod, "DETAIL_DRAIN_S", 0.2)
    gate = asyncio.Event()
    billing = world.gw.settler._billing._billing_for(None)
    real = billing.record_settlement_detail

    async def slow(**kw):
        await gate.wait()  # a web database that does not answer
        return await real(**kw)

    billing.record_settlement_detail = slow
    from .test_exposure import bearer, together

    world.paid(credit_micro=50_000_000)
    started = asyncio.get_running_loop().time()
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 6)
    assert all(r.status_code == 200 for r in rs)  # never delayed by the stuck detail calls
    assert all(row["state"] == "settled" for row in world.rows())
    # One held by the stuck worker, one queued, the rest dropped and counted; the drain at
    # the end gave up within its bound.
    assert world.gw.settler.details_dropped >= 1
    assert asyncio.get_running_loop().time() - started < 5
    gate.set()


async def test_a_worker_that_ends_is_restarted(world, monkeypatch):
    """Review of 92660d3: a usage-detail worker that ends (here: an error that is not an
    Exception) is replaced with the next detail, so the queue is never left unserved."""
    import asyncio

    from fugal_gateway.ledger import settle as settle_mod

    class Boom(BaseException):
        pass

    r = await world.post("/v1/chat/completions", W.chat(), None)
    await world.settle()
    assert r.status_code == 200
    row = world.rows()[-1]
    monkeypatch.setattr(settle_mod, "DETAIL_WORKERS", 1)
    settler = world.gw.settler
    billing = settler._billing._billing_for(None)
    real, calls = billing.record_settlement_detail, []

    async def first_one_ends_the_worker(**kw):
        calls.append(kw["ref"])
        if len(calls) == 1:
            raise Boom
        return await real(**kw)

    billing.record_settlement_detail = first_one_ends_the_worker
    settler._send_detail("first", row)
    for _ in range(20):
        await asyncio.sleep(0)
    assert settler._detail_workers[0].done()  # the worker ended
    settler._send_detail("second", row)
    await settler._drain_details(1.0)
    assert calls == ["first", "second"]
    assert settler.detail_workers_restarted == 1 and settler.details_dropped == 0
