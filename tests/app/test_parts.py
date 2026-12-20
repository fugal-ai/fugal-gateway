"""The application's own parts, one at a time: the charge decision, request parsing, the
rate limiter, the pick runner, the job runner and the billing seam."""

import asyncio
import threading
import time

import pytest

from fugal_gateway.app import BillingByKind, NoBilling, one_billing
from fugal_gateway.billing.allowance import (
    AccountState,
    FreeTierLimits,
    LedgerAllowance,
    LedgerReadings,
)
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.handlers.ask import (
    AskError,
    clamp_max_tokens,
    read_ask,
    read_route_query,
    read_supply,
)
from fugal_gateway.handlers.charge import Abandon, Bill, decide, resolve_cost
from fugal_gateway.handlers.jobs import (
    JobRunner,
    PeriodicJob,
    job_factories,
    register_job_factory,
)
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.handlers.picks import PickRunner, RouterBusy
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.stream.relay import StreamResult
from tests.ledger.helpers import MINER_HOTKEY, new_id, principal

from . import world as W

RETAIL = PriceRow(in_pico=1_000_000, out_pico=4_000_000, row_id="retail", sha256="ab" * 32)
USAGE = Usage(input_tokens=100, output_tokens=50)
PRICING = PricingConfig()


def route(cls=SupplierClass.AGGREGATOR, source=CostSource.REPORTED, price=None, **kw):
    return SupplierRoute(
        route_id="r1",
        supplier_id="s1",
        cls=cls,
        product_id="m",
        upstream_model="m",
        cost_source=source,
        price=price,
        **kw,
    )


def miner_route():
    return route(
        SupplierClass.MINER,
        CostSource.PRICED,
        RETAIL.discounted(1000),
        miner_hotkey=MINER_HOTKEY,
        worker_id="w1",
    )


def result(**kw):
    base = dict(
        usage=USAGE,
        cost=Cost(1_000_000_000, CostSource.REPORTED),
        raw_cost="0.001",
        completed=True,
        accepted=True,
        chars_received=200,
        first_byte_sent=True,
    )
    base.update(kw)
    return StreamResult(**base)


def run(route_, res, *, retail=RETAIL, tier=PayTier.PAID, delivered=True):
    return decide(route_, res, retail=retail, pay_tier=tier, pricing=PRICING, delivered=delivered)


def journal_accepts(tmp_path, route_, decision: Bill, tier=PayTier.PAID):
    """The journal's own checks are the judge of whether a Bill is well formed."""
    with SqliteJournal(tmp_path / f"{new_id()}.sqlite") as j:
        rid = new_id()
        j.open(
            JournalOpen(
                request_id=rid,
                principal=principal(),
                product_id="m",
                route=route_,
                pay_tier=tier,
                retail=RETAIL,
            )
        )
        j.usage_known(rid, decision.usage, decision.cost, decision.charge)
        return j.get(rid)


# --------------------------------------------------------------------------- charge


def test_the_normal_case_is_compute_charge():
    d = run(route(), result())
    assert isinstance(d, Bill) and d.billed and d.note == "ok"
    assert (d.charge.cost_pico, d.charge.bill_pico, d.charge.policy) == (
        1_000_000_000,
        1_400_000_000,
        "legacy_margin",
    )
    assert d.charge.estimated is False and d.cost.source is CostSource.REPORTED
    free = run(route(), result(), tier=PayTier.FREE)
    assert (free.charge.bill_pico, free.charge.policy) == (0, "free")


def test_nothing_happened_is_abandoned():
    d = run(route(), StreamResult(error="The model provider is not available at the moment"))
    assert d == Abandon("The model provider is not available at the moment")
    assert run(route(), StreamResult()) == Abandon("no usage")
    # The buyer had left, so the relay estimated a prompt; the upstream still produced
    # nothing and failed. That is not billable either.
    gone = StreamResult(
        usage=Usage(input_tokens=30),
        estimated=True,
        error="The model provider could not be reached",
        client_disconnected=True,
    )
    assert isinstance(run(route(), gone), Abandon)


def test_no_reported_cost_uses_the_routes_row_then_retail_and_is_estimated(tmp_path):
    unpriced = result(cost=None, raw_cost=None, error="unpriced")
    own = PriceRow(in_pico=2_000_000, out_pico=2_000_000)
    with_row = run(
        route(price=own), result(cost=Cost(300_000_000, CostSource.PRICED), raw_cost=None)
    )
    assert with_row.cost == Cost(300_000_000, CostSource.ESTIMATED)
    assert with_row.charge.estimated is True and with_row.billed
    from_retail = run(route(), unpriced)
    assert from_retail.cost == Cost(100 * 1_000_000 + 50 * 4_000_000, CostSource.ESTIMATED)
    assert from_retail.charge.estimated is True
    assert from_retail.charge.bill_pico == 300_000_000 * 14 // 10
    journal_accepts(tmp_path, route(), from_retail)
    # No row anywhere: nothing is invented, nothing is billed, and it says so.
    nothing = run(route(), unpriced, retail=None)
    assert (nothing.note, nothing.charge.policy) == ("unpriced", "unpriced")
    assert (nothing.charge.cost_pico, nothing.charge.bill_pico, nothing.cost.pico) == (0, 0, 0)
    assert nothing.charge.estimated is True and not nothing.billed
    journal_accepts(tmp_path, route(), nothing)


def test_a_policy_that_cannot_price_bills_nothing(tmp_path):
    # A market route with no retail row (a router pick on a head without menu prices).
    host = route(SupplierClass.ATTESTED_HOST, CostSource.PRICED, PriceRow(1_000, 1_000))
    d = run(host, result(cost=Cost(150_000, CostSource.PRICED), raw_cost=None), retail=None)
    assert (d.note, d.charge.bill_pico, d.charge.cost_pico) == ("unpriced", 0, 150_000)
    journal_accepts(tmp_path, host, d)


def test_model_mismatch_bills_nothing_and_a_miner_earns_nothing(tmp_path):
    d = run(route(), result(model_mismatch=True))
    assert (d.note, d.charge.policy) == ("model_mismatch", "model_mismatch")
    assert (d.charge.cost_pico, d.charge.bill_pico, d.charge.miner_earn_pico) == (
        1_000_000_000,
        0,
        0,
    )
    journal_accepts(tmp_path, route(), d)

    miner = miner_route()
    earn = 100 * 900_000 + 50 * 3_600_000
    ok = run(miner, result(cost=Cost(earn, CostSource.PRICED), raw_cost=None))
    assert ok.charge.miner_earn_pico == earn and ok.charge.bill_pico > earn
    journal_accepts(tmp_path, miner, ok)
    bad = run(miner, result(cost=Cost(earn, CostSource.PRICED), raw_cost=None, model_mismatch=True))
    assert (bad.charge.cost_pico, bad.charge.bill_pico, bad.charge.miner_earn_pico) == (0, 0, 0)
    assert bad.cost.pico == 0
    row = journal_accepts(tmp_path, miner, bad)
    assert row["pricing_policy"] == "model_mismatch" and row["miner_earn_pico"] == 0
    # On the free tier too (a free row may carry no bill and no earning).
    free = run(route(), result(model_mismatch=True), tier=PayTier.FREE)
    journal_accepts(tmp_path, route(), free, PayTier.FREE)


def test_not_delivered_bills_nothing_but_keeps_what_the_supplier_cost(tmp_path):
    cut = result(cost=None, raw_cost=None, estimated=True, completed=False, error="interrupted")
    priced = route(SupplierClass.RESELLER, CostSource.PRICED, PriceRow(500_000, 2_000_000))
    d = run(priced, cut, delivered=False)
    assert (d.note, d.charge.bill_pico) == ("not_delivered", 0)
    assert d.charge.cost_pico == 100 * 500_000 + 50 * 2_000_000 and d.charge.estimated
    journal_accepts(tmp_path, priced, d)
    # The same cut after the buyer received part of the answer is billed, estimated.
    part = run(priced, cut, delivered=True)
    assert part.billed and part.charge.estimated and part.charge.bill_pico > 0
    journal_accepts(tmp_path, priced, part)


def test_an_estimate_is_always_marked_estimated():
    est = result(cost=Cost(5, CostSource.ESTIMATED), raw_cost=None, estimated=True)
    priced = route(SupplierClass.RESELLER, CostSource.PRICED, PriceRow(500_000, 2_000_000))
    assert resolve_cost(priced, est, RETAIL).source is CostSource.ESTIMATED
    assert run(priced, est).charge.estimated is True
    real = result(cost=Cost(150_000_000, CostSource.PRICED), raw_cost=None)
    assert resolve_cost(priced, real, RETAIL) == Cost(150_000_000, CostSource.PRICED)


# --------------------------------------------------------------------------- ask


def test_read_ask_chat_shape():
    ask = read_ask(
        {
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": [{"type": "text", "text": "second"}]},
            ],
            "stream": 1,
            "max_tokens": 77,
            "temperature": 0,
        },
        anthropic=False,
    )
    assert (ask.model_id, ask.stream, ask.query, ask.routing_query) == (
        "fugal/auto",
        True,
        "second",
        "second",
    )
    assert ask.client_system == "be brief" and ask.temperature == 0.0 and ask.max_tokens == 77
    assert ask.history == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "answer"},
    ]
    assert ask.auto_messages("HOUSE")[0] == {"role": "system", "content": "HOUSE"}
    assert [m["role"] for m in ask.auto_messages("HOUSE")] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    named = ask.named_messages()
    assert named[0] == {"role": "system", "content": "be brief"} and len(named) == 4
    assert named[-1]["content"] == [{"type": "text", "text": "second"}]  # theirs, untouched


def test_read_ask_routes_on_the_user_turn_in_a_tool_loop():
    body = {
        "model": "fugal/auto",
        "tools": [{"type": "function", "function": {"name": "ls"}}],
        "tool_choice": "auto",
        "messages": [
            {"role": "user", "content": "list the files"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a.txt b.txt"},
        ],
    }
    ask = read_ask(body, anthropic=False)
    assert ask.query == "a.txt b.txt" and ask.routing_query == "list the files"
    sent = ask.auto_messages("HOUSE")
    assert sent[0]["role"] == "system" and sent[1:] == body["messages"]  # verbatim
    assert ask.tool_choice == "auto"


def test_read_ask_anthropic_shape_and_query_fallback():
    ask = read_ask(
        {
            "model": "m",
            "system": [{"type": "text", "text": "sys"}],
            "max_tokens": 10,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        },
        anthropic=True,
    )
    assert (ask.model_id, ask.query, ask.client_system, ask.stream) == ("m", "hi", "sys", False)
    assert read_ask({"query": "plain"}, anthropic=False).query == "plain"
    for bad in (
        {},
        {"messages": []},
        {"messages": [{"role": "user", "content": ""}]},
        {"model": 5, "query": "x"},
    ):
        with pytest.raises(AskError) as e:
            read_ask(bad, anthropic=False)
        assert e.value.status == 400


def test_clamp_max_tokens_and_route_query():
    # Absent or junk: the model's whole ceiling (2026-12-13; admission fits it to the balance).
    assert clamp_max_tokens(None) == 32000 and clamp_max_tokens("junk") == 32000
    assert clamp_max_tokens(100) == 100 and clamp_max_tokens(10**9) == 32000
    assert clamp_max_tokens(10**9, 4000) == 4000 and clamp_max_tokens(None, 1000) == 1000
    assert clamp_max_tokens(None, 128_000) == 128_000
    assert clamp_max_tokens(True) == 32000 and clamp_max_tokens(-5) == 32000
    assert read_route_query({"query": "q"}, 10) == "q"
    assert (
        read_route_query({"messages": [{"role": "user", "content": "m"}], "query": "q"}, 10) == "m"
    )
    with pytest.raises(AskError):
        read_route_query({"query": "x" * 11}, 10)


def test_read_supply():
    known = ["openrouter", "Cheaper"]
    assert not read_supply({}, known).restricted
    # X-Fugal-Supply: all (what meant every supplier) is accepted without effect.
    s = read_supply({"x-fugal-supply": " ALL ", "x-fugal-providers": "maker, cheaper"}, known)
    assert not hasattr(s, "tier") and not hasattr(s, "preset")
    assert s.classes == {SupplierClass.MAKER}
    assert s.supplier_ids == {"Cheaper"} and s.selector_classes is None
    assert s.allows(route(SupplierClass.MAKER)) and not s.allows(route(SupplierClass.CLOUD))
    only_classes = read_supply({"x-fugal-providers": "cloud,maker"}, known)
    assert only_classes.selector_classes == {SupplierClass.CLOUD, SupplierClass.MAKER}
    for bad in (
        {"x-fugal-supply": "some"},
        {"x-fugal-supply": "direct"},
        {"x-fugal-preset": "zdr"},
        {"x-fugal-providers": " "},
        {"x-fugal-providers": "x y"},
    ):
        with pytest.raises(AskError):
            read_supply(bad, known)


# --------------------------------------------------------------------------- limiter, picks


def test_rate_limiter_is_a_sliding_window_per_key():
    now = [0.0]
    lim = RateLimiter(2, 60.0, clock=lambda: now[0])
    assert [lim.hit("a"), lim.hit("a"), lim.hit("a")] == [False, False, True]
    assert lim.hit("b") is False
    now[0] = 61.0
    assert lim.hit("a") is False
    assert RateLimiter(0).hit("a") is False  # off


async def test_pick_runner_bounds_threads_and_times_out():
    runner = PickRunner(workers=1, timeout_s=0.1, wait_s=0.1, max_waiting=1)
    release = threading.Event()
    running = []

    def blocking(x):
        running.append(x)
        release.wait(2.0)
        return x * 2

    first = asyncio.create_task(runner.run(blocking, 1))
    await asyncio.sleep(0.02)
    with pytest.raises(RouterBusy):
        await runner.run(blocking, 2)  # no slot within the deadline
    with pytest.raises(RouterBusy):
        await first  # the pick itself overran
    assert runner.running == 1 and running == [1]  # its thread still holds the slot
    release.set()
    await asyncio.sleep(0.05)
    assert runner.running == 0
    assert await runner.run(lambda: "ok") == "ok"

    def boom():
        raise KeyError("x")

    with pytest.raises(KeyError):
        await runner.run(boom)


async def test_pick_runner_refuses_when_the_queue_is_full():
    runner = PickRunner(workers=1, timeout_s=1.0, max_waiting=0)
    gate = threading.Event()
    first = asyncio.create_task(runner.run(gate.wait, 2.0))
    await asyncio.sleep(0.02)
    started = time.monotonic()
    with pytest.raises(RouterBusy):
        await runner.run(lambda: 1)
    assert time.monotonic() - started < 0.2  # refused at once, not after the deadline
    gate.set()
    assert await first is True


# --------------------------------------------------------------------------- jobs


async def test_job_runner_runs_each_job_and_survives_a_failing_one():
    calls = {"good": 0, "bad": 0}

    async def good():
        calls["good"] += 1

    async def bad():
        calls["bad"] += 1
        raise RuntimeError("PROMPT-CANARY must not be logged")

    runner = JobRunner([PeriodicJob("good", 0.01, good), PeriodicJob("bad", 0.01, bad)])
    runner.start()
    await asyncio.sleep(0.2)
    await runner.stop()
    assert calls["good"] >= 2 and calls["bad"] >= 2
    status = runner.status()
    assert status["bad"]["last_error"] == "RuntimeError" and status["bad"]["failures"] >= 2
    assert status["good"]["last_error"] is None and status["good"]["failures"] == 0
    seen = calls["good"]
    await asyncio.sleep(0.03)
    assert calls["good"] == seen  # stopped means stopped
    with pytest.raises(ValueError):
        runner.register(PeriodicJob("good", 1.0, good))
    with pytest.raises(ValueError):
        PeriodicJob("", 1.0, good)


async def test_a_job_does_not_run_at_start_unless_it_asks_to():
    ran = []

    async def note(name):
        ran.append(name)

    runner = JobRunner(
        [
            PeriodicJob("later", 30.0, lambda: note("later")),
            PeriodicJob("now", 30.0, lambda: note("now"), run_at_start=True),
        ]
    )
    stop = asyncio.Event()
    task = asyncio.create_task(runner.run_forever(stop))
    await asyncio.sleep(0.03)
    stop.set()
    await task
    assert ran == ["now"]
    assert await runner.run_once("later") is True and ran == ["now", "later"]


def test_register_job_factory_is_idempotent():
    def factory(ctx):
        return []

    before = len(job_factories())
    assert register_job_factory(factory) is factory
    register_job_factory(factory)
    assert len(job_factories()) == before + 1
    from fugal_gateway.handlers import jobs

    jobs._FACTORIES.remove(factory)


# --------------------------------------------------------------------------- billing seam


class HotkeyBilling:
    """A later package's billing for hotkey-signed buyers, in miniature."""

    def __init__(self):
        self.settled = []

    async def allowance(self, principal):
        # A billing must report the balance it decided from: the exposure check reserves
        # each paid request's worst case against it (a plain Allowance is refused).
        return LedgerAllowance(
            ok=True,
            pay_tier=PayTier.PAID,
            readings=LedgerReadings(
                # A hotkey account's credit is gamma it spent: always a purchaser
                # (``billing.wallet``), so miner routes are open to it.
                account=AccountState(
                    credit_micro=10_000_000,
                    requests_today=0,
                    cost_micro_today=0,
                    purchased_ever=True,
                ),
                platform=None,
                limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
            ),
        )

    async def settle(self, *, ref, principal, cost_micro, bill_micro, pay_tier):
        self.settled.append((ref, principal.user_id, cost_micro, bill_micro, pay_tier))
        return 123


async def test_billing_is_chosen_by_principal_kind():
    sup, hot = HotkeyBilling(), HotkeyBilling()
    by_kind = BillingByKind(
        lambda kind: (
            hot if kind is PrincipalKind.HOTKEY else sup if kind is PrincipalKind.SUPABASE else None
        )
    )
    hotkey = Principal(user_id="5Fhotkey", kind=PrincipalKind.HOTKEY)
    assert (await by_kind.allowance(hotkey)).ok
    await by_kind.settle(
        ref="r", principal=hotkey, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
    )
    assert hot.settled == [("r", "5Fhotkey", 1, 2, PayTier.PAID)] and sup.settled == []
    key = Principal(user_id="u", kind=PrincipalKind.API_KEY, key_id="k")
    assert by_kind.for_kind(PrincipalKind.API_KEY) is None
    with pytest.raises(NoBilling):
        await by_kind.settle(
            ref="r", principal=key, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
        )
    assert one_billing(sup).for_kind(PrincipalKind.HOTKEY) is None
    assert one_billing(sup).for_kind(PrincipalKind.API_KEY) is sup


class HotkeyAuth:
    async def resolve_headers(self, headers):
        if headers.get("x-test-hotkey"):
            return Principal(user_id="5Fhotkey", kind=PrincipalKind.HOTKEY, tier=TrustTier.ALL)
        return None


async def test_a_new_kind_of_principal_is_served_and_settled_through_its_own_billing(tmp_path):
    from tests.fakes.miners import FakeMinerSupplier, miner_answering

    hot = HotkeyBilling()
    # A hotkey is served by subnet miners only (tokenomics v8): one fake miner worker.
    miner = FakeMinerSupplier("w1", miner_answering(), product_id=W.MODEL)
    world = W.build_world(tmp_path, more_suppliers={"w1": miner})
    try:
        world.gw.authenticator = HotkeyAuth()
        world.gw.billing._billing_for = lambda kind: hot if kind is PrincipalKind.HOTKEY else None
        async with world.client() as c:
            r = await c.post(
                "/v1/chat/completions",
                json=W.chat(model=W.MODEL),
                headers={"x-test-hotkey": "1"},
            )
        await world.settle()
        assert r.status_code == 200
        # A hotkey is held to miner routes (the reseller is cheaper, and was not used),
        # and its own billing was charged.
        assert r.json()["fugal"]["supplier"] == "w1"
        (row,) = world.rows()
        assert (row["principal_kind"], row["state"], row["balance_micro"]) == (
            "hotkey",
            "settled",
            123,
        )
        assert hot.settled[0][:2] == (row["request_id"], "5Fhotkey")
        assert world.settlements() == {}  # Supabase billing was not involved

        world.gw.billing._billing_for = lambda kind: None
        async with world.client() as c:
            r = await c.post("/v1/chat/completions", json=W.chat(), headers={"x-test-hotkey": "1"})
        assert r.status_code == 503 and r.json()["error"]["type"] == "not_configured"
    finally:
        await world.aclose()


def test_miner_routes_need_a_worst_case_reservation_at_retail():
    from fugal_gateway.app import Gateway
    from fugal_gateway.billing.exposure import worst_case
    from fugal_gateway.billing.pricing import PricingConfig
    from fugal_gateway.contracts.money import Usage, price
    from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute
    from fugal_gateway.handlers.answer import drop_unreserved_miners

    def route(cls: SupplierClass, row: PriceRow) -> SupplierRoute:
        return SupplierRoute(
            route_id=f"{cls.value}:x",
            supplier_id=cls.value,
            cls=cls,
            product_id="x",
            upstream_model="x",
            cost_source=CostSource.PRICED,
            price=row,
            miner_hotkey="5Fminer" if cls is SupplierClass.MINER else None,
            worker_id="w" if cls is SupplierClass.MINER else None,
        )

    retail = PriceRow(in_pico=1_000_000, out_pico=8_000_000)
    miner = route(SupplierClass.MINER, PriceRow(in_pico=900_000, out_pico=7_200_000))
    reseller = route(SupplierClass.RESELLER, PriceRow(in_pico=100_000, out_pico=400_000))
    routes = [miner, reseller]
    assert drop_unreserved_miners(routes, reserved=False) == [reseller]
    assert drop_unreserved_miners(routes, reserved=True) == routes
    # The seam is gone: the exposure component decides, nothing else can say yes.
    assert "worst_case_reserved" not in Gateway.__dataclass_fields__
    # A miner route is reserved at retail for the usage: the most its bill can be.
    usage = Usage(input_tokens=1000, output_tokens=4096)
    cost, bill = worst_case([miner], retail, usage, PricingConfig())
    assert bill == price(retail, usage) and cost == price(miner.price, usage)
    assert worst_case(routes, retail, usage, PricingConfig())[1] == price(retail, usage)
