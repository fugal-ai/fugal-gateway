"""Exposure end to end (``billing.exposure``): many requests at once cannot spend more
than the free budgets or an account's balance, running requests are capped per account,
and every refusal happens before any supplier is called."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fugal_gateway.billing.supabase import SupabaseBilling
from fugal_gateway.catalog import parse_catalog
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.money import usd_text_to_pico
from fugal_gateway.handlers import run as run_module
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .helpers import RawCall

ERR = load_fixture("error")
ERR_429 = load_fixture("error_rate_limited")
ERR_402 = load_fixture("error_worst_case")


def expected_error(r):
    """The error fixture for this answer: a 429 and a worst-case 402 carry more fields."""
    if r.status_code == 429:
        return ERR_429
    if r.json()["error"].get("code") == "worst_case_exceeds_balance":
        return ERR_402
    return ERR


def refused(r, status, type_):
    assert r.status_code == status, r.text
    assert_same_shape(r.json(), expected_error(r), "error")
    assert r.json()["error"]["type"] == type_
    return r.json()["error"]["message"]


def slow(world: W.World, seconds: float = 0.2) -> None:
    """Every supplier answers slowly, so requests sent together overlap."""
    for up in (world.openrouter, world.cheaper, world.host):
        up.delay_s = seconds


def users(world: W.World, n: int) -> list[str]:
    tokens = []
    for i in range(n):
        token = f"tok-user-{i:03d}"
        world.sb.add_user(token, f"00000000-0000-4000-8000-{i:012d}")
        tokens.append(token)
    return tokens


async def together(world: W.World, calls: list[tuple[str, dict[str, Any], dict[str, str]]]):
    """Send every request at once; wait for all of them and their settlements."""
    async with world.client() as c:
        rs = await asyncio.gather(*(c.post(p, json=b, headers=h) for p, b, h in calls))
    await world.settle()
    return rs


def bearer(token: str = W.TOKEN) -> dict[str, str]:
    return {"authorization": "Bearer " + token}


def supplier_calls(world: W.World) -> int:
    return world.openrouter.calls + world.cheaper.calls + world.host.calls


def use_billing(world: W.World, **config: Any) -> None:
    """Swap in Supabase billing with other free-tier settings (shared by the settler)."""
    billing = SupabaseBilling(world.http, world.sb.config(**config))
    world.gw.billing._billing_for = lambda kind: billing  # tests only


# --------------------------------------------------------------------------- free tier


async def test_free_accounts_at_once_cannot_overshoot_the_monthly_free_ceiling(world):
    # One free answer's worst case is about $0.041 (gpt-6.1-sol at 4096 output tokens, the
    # caller's own budget); a $0.10 monthly ceiling admits two at once, never three.
    use_billing(world, free_monthly_pico=usd_text_to_pico("0.10"))
    slow(world)
    tokens = users(world, 8)
    body = W.chat(max_tokens=4096)
    rs = await together(world, [("/v1/chat/completions", body, bearer(t)) for t in tokens])
    served = [r for r in rs if r.status_code == 200]
    assert len(served) == 2
    for r in rs:
        if r.status_code != 200:
            assert "free answers for today" in refused(r, 402, "insufficient_credit")
    assert world.openrouter.calls == 2  # the refusals never reached a supplier
    assert world.gw.exposure.free_in_flight_pico() == 0  # everything was released


async def test_a_free_account_cannot_overshoot_its_daily_ceiling_by_concurrency(tmp_path):
    # $0.05 a day and $0.041 worst case each (4096 output tokens, the caller's own budget).
    # As on the old server a request is admitted
    # while the account is under its ceiling, so the last one may overshoot it by its own
    # cost; requests running at once no longer multiply that.
    world = W.build_world(
        tmp_path,
        config=GatewayConfig(
            rate_limit_per_min=0, pick_queued_new=0, grace_s=0.3, max_running_free=10
        ),
    )
    try:
        slow(world)
        body = W.chat(max_tokens=4096)
        rs = await together(world, [("/v1/chat/completions", body, bearer())] * 6)
        assert sorted(r.status_code for r in rs) == [200, 200, 402, 402, 402, 402]
        assert world.openrouter.calls == 2
    finally:
        await world.aclose()


async def test_free_tier_named_model_needs_credit(world):
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert "named models need credit" in refused(r, 402, "insufficient_credit")
    assert supplier_calls(world) == 0 and world.rows() == []
    # With credit (and free answers left) the named model is paid for, not refused.
    world.sb.set_credit(W.USER, 5_000_000)
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert r.status_code == 200
    (row,) = world.rows()
    assert row["pay_tier"] == "paid" and row["bill_pico"] > 0


async def test_free_tier_max_tokens_is_capped_for_router_picks_and_named_models(tmp_path):
    world = W.build_world(
        tmp_path, config=GatewayConfig(rate_limit_per_min=0, grace_s=0.3, free_max_tokens=100)
    )
    try:
        # A free router request is sent at most the free cap (release 17b), whether the
        # caller set a larger value or none (the entry's own budget is 32000); a smaller
        # caller value is kept.
        r = await world.post("/v1/chat/completions", W.chat(max_tokens=20000))
        assert r.status_code == 200
        assert world.openrouter.requests[0].json["max_tokens"] == 100
        assert world.rows()[-1]["pay_tier"] == "free"
        await world.settle()
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
        assert world.openrouter.requests[1].json["max_tokens"] == 100
        await world.settle()
        r = await world.post("/v1/chat/completions", W.chat(max_tokens=40))
        assert r.status_code == 200
        assert world.openrouter.requests[2].json["max_tokens"] == 40
        await world.settle()
        # A product the catalog opens to the free tier is served free, capped.
        doc = W.catalog_doc()
        doc["products"][2]["free_tier"] = True
        world.gw.catalog = parse_catalog(json.loads(json.dumps(doc)))
        r = await world.post("/v1/chat/completions", W.chat(model=W.OTHER_MODEL))
        assert r.status_code == 200
        assert world.host.requests[0].json["max_tokens"] == 100
        assert world.rows()[-1]["pay_tier"] == "free"
        # A paid request keeps its own budget.
        world.paid()
        await world.post("/v1/chat/completions", W.chat(max_tokens=20000))
        assert world.openrouter.requests[-1].json["max_tokens"] == 20000
    finally:
        await world.aclose()


async def test_a_free_router_picks_estimate_covers_the_budget_it_is_sent(tmp_path, monkeypatch):
    """A free request is admitted on an estimate of its cost; for a router pick that estimate
    must cover the output budget actually sent (release 17b): no free answer is sent a larger
    budget than the free accounting counted."""
    from fugal_gateway.billing.exposure import worst_case
    from fugal_gateway.contracts.money import Usage

    world = W.build_world(
        tmp_path, config=GatewayConfig(rate_limit_per_min=0, grace_s=0.3, free_max_tokens=100)
    )
    seen: list[Any] = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    try:
        for body in (W.chat(), W.chat(max_tokens=20000), W.chat(max_tokens=40)):
            r = await world.post("/v1/chat/completions", body)
            assert r.status_code == 200, r.text
            await world.settle()
            plan = seen[-1]
            assert plan.pay_tier.value == "free" and plan.max_tokens <= 100
            sent = Usage(input_tokens=plan.input_estimate, output_tokens=plan.max_tokens)
            at_sent, _ = worst_case(
                plan.routes,
                plan.reserve_rates,
                sent,
                world.gw.pricing,
                cache_writes=plan.cache_write_worst,
            )
            assert plan.hold.free_estimate_pico >= at_sent
    finally:
        await world.aclose()


# --------------------------------------------------------------------------- running cap


async def test_running_requests_are_capped_per_account_and_released(world):
    slow(world)
    world.paid(credit_micro=50_000_000)
    rs = await together(world, [("/v1/chat/completions", W.chat(max_tokens=64), bearer())] * 12)
    codes = sorted(r.status_code for r in rs)
    assert codes.count(200) == 8 and codes.count(429) == 4  # paid default: 8 at once
    for r in rs:
        if r.status_code == 429:
            assert "running" in refused(r, 429, "rate_limit_error")
    assert world.openrouter.calls == 8
    assert world.gw.exposure.running(W.USER) == 0
    # Released however they finished: failures, then a disconnect, all give the slot back.
    slow(world, 0.0)
    world.openrouter.statuses = [200] * 8 + [503] * 2  # the next two calls fail
    rs = await together(world, [("/v1/chat/completions", W.chat(max_tokens=64), bearer())] * 2)
    assert {r.status_code for r in rs} == {503}
    assert world.gw.exposure.running(W.USER) == 0
    slow(world, 0.5)
    call = RawCall(
        world.app, "/v1/chat/completions", W.chat(max_tokens=64, stream=True), bearer()
    ).start()
    try:
        await call.until(lambda c: len(c.chunks) >= 2)
    except TimeoutError:
        raise AssertionError((call.status, call.body[:300])) from None
    assert world.gw.exposure.running(W.USER) == 1
    await call.hang_up()
    await world.settle()
    assert world.gw.exposure.running(W.USER) == 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_free_account_runs_at_most_two(world):
    slow(world)
    use_billing(world, free_daily_pico=usd_text_to_pico("10"))
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 5)
    assert sorted(r.status_code for r in rs) == [200, 200, 429, 429, 429]


# --------------------------------------------------------------------------- paid


async def test_a_tiny_balance_cannot_be_driven_negative_by_concurrency(world):
    # $0.10 of credit; each answer's worst case at max_tokens 4096 is about $0.058.
    world.paid(credit_micro=100_000)
    slow(world)
    rs = await together(world, [("/v1/chat/completions", W.chat(max_tokens=4096), bearer())] * 6)
    assert sorted(r.status_code for r in rs) == [200] + [402] * 5
    for r in rs:
        if r.status_code == 402:
            assert "not enough credit" in refused(r, 402, "insufficient_credit")
    assert world.openrouter.calls == 1
    assert world.sb.balance(W.USER) >= 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_worst_case_over_the_balance_is_refused_before_any_supplier(world, monkeypatch):
    world.paid(credit_micro=100_000)  # $0.10; 32000 tokens of the entry cost up to $0.45

    def explode(*a, **kw):
        raise AssertionError("no supplier may be called for a refused request")

    for s in world.gw.suppliers.values():
        monkeypatch.setattr(s, "stream", explode)
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=32000))
    assert "lower max_tokens" in refused(r, 402, "insufficient_credit")
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=32000))
    refused(r, 402, "insufficient_credit")
    assert world.rows() == [] and supplier_calls(world) == 0


async def test_a_paid_request_holds_its_reservation_while_it_runs(world, monkeypatch):
    world.paid()
    seen: list[tuple[bool, int]] = []
    original = run_module.Run.start

    def start(self):
        seen.append((self.plan.holds_reservation, self.gw.exposure.reserved_pico(W.USER)))
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=1000))
    assert r.status_code == 200
    ((holds, reserved),) = seen
    assert holds is True and reserved > 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0
    # A free request holds none (it has no bill to reserve).
    world.sb.set_usage(W.USER, 0, 0)
    world.sb.set_credit(W.USER, 0)
    await world.post("/v1/chat/completions", W.chat())
    assert seen[-1][0] is False


def test_the_router_reservation_formula():
    from fugal_gateway.billing.exposure import router_reserve_output as r

    # No caller value, a measured mean: min(entry budget, max(4096, 4 x mean)).
    assert r(128_000, caller_set=False, mean_output_tokens=2_500) == 10_000
    assert r(128_000, caller_set=False, mean_output_tokens=600) == 4_096  # the floor
    assert r(8_192, caller_set=False, mean_output_tokens=3_000) == 8_192  # the entry's budget
    assert r(2_000, caller_set=False, mean_output_tokens=100) == 2_000  # budget under the floor
    # No measurement (or a zero one): the entry's full budget.
    assert r(128_000, caller_set=False, mean_output_tokens=None) == 128_000
    assert r(128_000, caller_set=False, mean_output_tokens=0) == 128_000
    # The caller set max_tokens: reserved at what is sent (theirs, capped by the entry's).
    assert r(64, caller_set=True, mean_output_tokens=2_500) == 64
    assert r(20_000, caller_set=True, mean_output_tokens=2_500) == 20_000
    assert r(32_000, caller_set=True, mean_output_tokens=10) == 32_000


async def test_a_router_request_is_sent_its_entrys_budget_and_reserved_at_a_bound(
    world, monkeypatch
):
    """Without max_tokens a router pick is SENT with the entry's own budget (32000 here,
    up to 128000 on the real menu) and, since the review of ba2fb42, RESERVED at that full
    budget too, for every account (it was min(budget, max(4096, 4 x the measured mean)), a
    statistical bound). A caller's value is sent (capped by the entry's budget) and reserved
    at. A named model without max_tokens is sent its whole ceiling (2026-12-13)."""
    import dataclasses

    from fugal_gateway.billing.exposure import worst_case
    from fugal_gateway.contracts.money import Usage

    world.paid()
    seen: list[tuple[int, int, int]] = []
    original = run_module.Run.start

    def start(self):
        plan = self.plan
        seen.append((plan.max_tokens, plan.hold.reserved_pico, plan))
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)

    async def ask(body, sent, reserved_out):
        r = await world.post("/v1/chat/completions", body)
        assert r.status_code == 200, r.text
        got_sent, reserved, plan = seen[-1]
        usage = Usage(input_tokens=plan.reserved_input_tokens, output_tokens=reserved_out)
        assert got_sent == sent
        bill = worst_case(plan.routes, plan.retail, usage, world.gw.pricing)[1]
        assert reserved == -(-bill // 1_000_000) * 1_000_000  # whole microdollars
        assert world.openrouter.requests[-1].json["max_tokens"] == sent
        return reserved, plan

    # gpt-6.1-sol@high: budget 32000 (measured mean 2500: no longer what it is reserved at).
    reserved, plan = await ask(W.chat(), 32_000, 32_000)
    out_pico = W.MENU_PRICES[W.ENTRY][1]
    in_pico = W.MENU_PRICES[W.ENTRY][0]
    expect = (plan.reserved_input_tokens * in_pico + 32_000 * out_pico) * 14 // 10
    assert expect <= reserved <= expect + 1_000_000  # the margin, then whole microdollars
    await ask(W.chat(max_tokens=20_000), 20_000, 20_000)  # the caller's value
    await ask(W.chat(max_tokens=1_000_000), 32_000, 32_000)  # capped at the entry's
    await ask(W.chat(max_tokens=64), 64, 64)
    # mimo-v2.6-flash: budget 8192 -> reserved at 8192.
    world.picker.always = "xiaomi/mimo-v2.6-flash@none"
    await ask(W.chat(), 8_192, 8_192)
    # An entry the menu gives no mean for: reserved at its full budget.
    world.picker.always = W.ENTRY
    world.picker.entries = tuple(
        dataclasses.replace(e, mean_out_tokens=None) for e in world.picker.entries
    )
    await ask(W.chat(), 32_000, 32_000)
    # A named model without max_tokens (2026-12-13): its whole ceiling, sent and reserved
    # (a true worst case) when the balance covers it; fitted to the balance otherwise
    # (tests/app/test_worst_case_hint.py).
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert r.status_code == 200 and seen[-1][0] == 32_000
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=99_999))
    assert r.status_code == 200 and seen[-1][0] == 32_000
    await world.settle()
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_router_answer_reporting_more_than_its_budget_is_billed_within_it(
    tmp_path, monkeypatch
):
    """A supplier that reports more output than the budget sent (40000 where the entry's
    budget sent is 32000): until 2026-12-06 a purchaser was billed what was reported, above
    its reservation. Now (launch rehearsal E3b, the owner's rule) the bill counts at most the
    budget sent, so it is within the reservation; the supplier's cost is kept, and the hold
    is released. Under the production (market) pricing."""
    from fugal_gateway.billing.pricing import Policy, PricingConfig
    from fugal_gateway.contracts.types import SupplierClass

    world = W.build_world(
        tmp_path, pricing=PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
    )
    try:
        world.paid(credit_micro=5_000_000)
        world.openrouter.usage = {
            "prompt_tokens": 40,
            "completion_tokens": 40_000,
            "total_tokens": 40_040,
        }
        world.openrouter.cost_text = "0.40005"
        seen: list[int] = []
        original = run_module.Run.start

        def start(self):
            seen.append(self.plan.hold.reserved_pico)
            original(self)

        monkeypatch.setattr(run_module.Run, "start", start)
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200, r.text
        await world.settle()
        (row,) = world.rows()
        assert row["state"] == "settled" and row["output_tokens"] == 32_000
        assert row["cost_pico"] == 400_050_000_000  # what the supplier charged: kept
        official = 40 * 1_250_000 + 32_000 * 10_000_000  # the entry's menu price
        assert row["bill_pico"] == official <= seen[0]
        assert world.sb.credit[W.USER] == 5_000_000 - row["collected_micro"]
        assert world.gw.exposure.reserved_pico(W.USER) == 0
    finally:
        await world.aclose()


async def test_a_billing_without_a_balance_reading_is_refused(world):
    from fugal_gateway.contracts.types import Allowance, PayTier

    class Blind:
        async def allowance(self, principal):
            return Allowance(ok=True, pay_tier=PayTier.PAID)

        async def settle(self, **kw):
            raise AssertionError("never reached")

    world.gw.billing._billing_for = lambda kind: Blind()
    r = await world.post("/v1/chat/completions", W.chat())
    refused(r, 503, "not_configured")
    assert supplier_calls(world) == 0


async def test_health_shows_the_exposure_accounts(world):
    health = (await world.get("/health")).json()
    assert health["budget"]["exposure"] == {
        "running": 0,
        "reserved_usd": 0.0,
        "free_in_flight_usd": 0.0,
        "unsettled": 0,  # delivered answers billing has not confirmed (2026-12-07)
        "unsettled_usd": 0.0,
        "refused": {},
    }
