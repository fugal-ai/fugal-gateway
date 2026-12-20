"""Rule 2 of tokenomics v8 through the whole gateway: the demand fee's u is frozen on a
request at admission, used for its reservation and its bill, recorded in the journal, and
the bill can be re-derived from the row. Card and hotkey buyers pay it; the free and stake
tiers never do; the price feed shows it; the cheapest-route guard ignores it; with the
switch off nothing changes.

The serving side's source of u is replaced by ``FakeDemand`` (the real one, reading
control's file, is tested in tests/credits/test_demand.py)."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.demand_fee import PPB, fee_pico
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import Usage, apply_markup, pico_to_micro_charge, price
from fugal_gateway.contracts.types import PayTier, SupplierClass
from fugal_gateway.handlers import answer as answer_module
from fugal_gateway.handlers import run as run_module
from tests.fakes.miners import MINER_PRICE

from . import world as W
from .test_credits_support import (
    CUSTOMER,
    HOTKEY_ENV,
    MINER_BILL_MICRO,
    STAKE_ENV,
    build_credit_world,
    signed,
    wallet_settlements,
)

CHAT = "/v1/chat/completions"
NAMED = {"model": W.MODEL, "max_tokens": 100}  # the model the fake miners serve
DOLLAR = 1_000_000
USAGE = Usage(input_tokens=12, output_tokens=5)  # what every fake upstream reports
OFFICIAL = price(W.RETAIL, USAGE)
EARN = price(MINER_PRICE, USAGE)
MINER_BASE = min(OFFICIAL, apply_markup(EARN, 500))  # the world's default miner markup
HALF = 5_000


class FakeDemand:
    """Serve's source of u (``credits.demand.DemandFile``'s interface). ``then``: the value
    every read after the first answers (a change of u while a request runs)."""

    def __init__(self, u: int, then: int | None = None) -> None:
        self.u, self.then, self.reads = u, then, 0

    def u_ppb(self) -> int:
        self.reads += 1
        if self.reads > 1 and self.then is not None:
            return self.then
        return self.u

    def status(self) -> dict:
        return {"u_ppb": self.u, "source": "file"}


def plans(monkeypatch) -> list:
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


def fee_for(base: int, u: int, official: int = OFFICIAL) -> int:
    return fee_pico(base, official, u, HALF)


@pytest.fixture
async def mw(tmp_path):
    """A card buyer (bought credit, past the free tier) and one fake miner worker."""
    w = build_credit_world(tmp_path, {}, miners=1)
    w.paid(credit_micro=5 * DOLLAR)
    yield w
    await w.aclose()


async def test_with_the_switch_off_nothing_is_frozen_and_nothing_changes(mw, monkeypatch):
    seen = plans(monkeypatch)
    assert mw.gw.demand is None and mw.gw.demand_u_ppb() is None
    r = await mw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.demand_u_ppb is None and plan.card_funded is True
    (row,) = mw.rows()
    assert row["supplier_class"] == "miner" and row["demand_u_ppb"] is None
    assert row["bill_pico"] == MINER_BASE and row["miner_earn_pico"] == EARN


@pytest.mark.parametrize("u", [0, PPB // 3, PPB])
async def test_a_card_buyer_on_a_miner_route_pays_the_fee_the_miner_earns_the_same(
    mw, monkeypatch, u
):
    mw.gw.demand = FakeDemand(u)
    seen = plans(monkeypatch)
    r = await mw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.demand_u_ppb == u and plan.pay_tier is PayTier.PAID
    (row,) = mw.rows()
    assert row["supplier_class"] == "miner" and row["demand_u_ppb"] == u
    assert row["bill_pico"] == MINER_BASE + fee_for(MINER_BASE, u)
    assert row["bill_pico"] <= OFFICIAL
    assert row["miner_earn_pico"] == EARN  # never the fee
    assert (
        row["collected_micro"]
        == row["bill_micro"]
        == pico_to_micro_charge(row["bill_pico"], OFFICIAL)
    )
    # u = 0 with the switch on is today's bill exactly.
    if u == 0:
        assert row["bill_pico"] == MINER_BASE


async def test_u_is_frozen_at_admission_a_later_change_never_moves_the_bill(mw, monkeypatch):
    """The source answers u1 to the first read and u2 to every later one: the request was
    admitted with u1, reserved with it, billed with it and records it; the source was read
    once (nothing after admission asks again)."""
    u1, u2 = PPB // 10, PPB
    demand = FakeDemand(u1, then=u2)
    mw.gw.demand = demand
    seen = plans(monkeypatch)
    r = await mw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert demand.reads == 1
    (plan,) = seen
    assert plan.demand_u_ppb == u1
    (row,) = mw.rows()
    assert row["demand_u_ppb"] == u1
    assert row["bill_pico"] == MINER_BASE + fee_for(MINER_BASE, u1)
    # The journal refuses to change what was recorded at open.
    with pytest.raises(Exception, match="never changes"):
        mw.journal._conn.execute(
            "UPDATE requests SET demand_u_ppb = ? WHERE request_id = ?", (u2, row["request_id"])
        )


@pytest.fixture
async def fugal_world(tmp_path):
    """A card buyer on Fugal's own routes only (no miner), under the owner's market
    pricing: OpenRouter's reported cost below the list price."""
    env = {
        "FUGAL_PRICING_POLICY": "aggregator=market",
        "FUGAL_BILL_MARKUP_BP": "500",
        "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
    }
    w = W.build_world(tmp_path, pricing=PricingConfig.from_env(env))
    w.openrouter.cost_text = "0.00005"  # 50,000,000 pico
    w.paid(credit_micro=5 * DOLLAR)
    yield w
    await w.aclose()


async def test_a_fugal_route_reserves_and_bills_the_fee_and_the_row_re_derives_it(
    fugal_world, monkeypatch
):
    u = PPB * 3 // 4
    fugal_world.gw.demand = FakeDemand(u)
    seen = plans(monkeypatch)
    r = await fugal_world.post(CHAT, W.chat(model=W.MODEL, max_tokens=100))
    assert r.status_code == 200, r.text
    (plan,) = seen
    (row,) = fugal_world.rows()
    assert row["supplier_class"] != "miner" and row["pricing_policy"] == "market"
    base = min(row["official_pico"], apply_markup(row["cost_pico"], row["markup_bp"]))
    assert base == 52_500_000
    # Re-derived from the row alone: the cost, the markup, the official price and u.
    assert row["bill_pico"] == base + fee_pico(
        base, row["official_pico"], row["demand_u_ppb"], HALF
    )
    assert row["bill_pico"] > base
    # The reservation covered the bill with its fee (the worst case at the frozen u).
    assert plan.hold is not None and plan.hold.reserved_pico >= row["bill_pico"]
    # (OpenRouter has no price row of its own: it is reserved at the official price, the
    # most any bill can be, fee included. A priced route's worst case with the fee:
    # tests/billing/test_demand_fee.py.)


async def test_the_free_tier_never_pays_the_fee(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.gw.demand = FakeDemand(PPB)
        r = await w.post(CHAT, W.chat())  # a new user: free allotment, the router
        assert r.status_code == 200, r.text
        (row,) = w.rows()
        assert (row["pay_tier"], row["bill_pico"]) == ("free", 0)
        assert row["demand_u_ppb"] == PPB  # recorded, but the free tier bills nothing
    finally:
        await w.aclose()


async def test_a_hotkey_request_pays_the_fee(tmp_path):
    w = build_credit_world(tmp_path, HOTKEY_ENV, miners=1)
    try:
        w.sb.set_wallet_credit(CUSTOMER.ss58, 5 * DOLLAR)
        w.gw.demand = FakeDemand(PPB)
        r = await signed(w, CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (row,) = w.rows()
        assert (row["principal_kind"], row["pay_tier"]) == ("hotkey", "paid")
        bill = MINER_BASE + fee_for(MINER_BASE, PPB)
        assert row["bill_pico"] == bill and row["miner_earn_pico"] == EARN
        ((_who, _cost, billed),) = wallet_settlements(w.sb).values()
        assert billed == pico_to_micro_charge(bill, OFFICIAL) > MINER_BILL_MICRO
    finally:
        await w.aclose()


async def test_the_stake_tier_is_billed_the_miners_base_bill_whatever_u(tmp_path, monkeypatch):
    """One price per request (Deviation 8), and the cheapest-route guard stays fee-free:
    at full demand the allowance still pays the miner (the guard compares fee-free rates),
    at the miner's base bill."""
    w = build_credit_world(tmp_path, STAKE_ENV, miners=1)
    try:
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 5 * DOLLAR)
        w.sb.set_allowance(W.USER, DOLLAR)
        w.gw.demand = FakeDemand(PPB)
        seen = plans(monkeypatch)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (plan,) = seen
        assert plan.pay_tier is PayTier.STAKE and plan.demand_u_ppb == PPB
        assert [x.cls for x in plan.routes] == [SupplierClass.MINER]
        (s,) = w.settlements().values()
        assert (s.tier, s.stake_micro, s.bill_micro) == ("stake", MINER_BILL_MICRO, 0)
        (row,) = w.rows()
        assert row["bill_pico"] == MINER_BASE and row["demand_u_ppb"] == PPB
    finally:
        await w.aclose()


async def test_the_cheapest_route_guard_stays_fee_free_while_u_is_one(tmp_path, monkeypatch):
    """The guard a stake request at u = 1 is judged by uses Fugal's FEE-FREE rates: the
    reseller's 0.50 / 4.00 per million plus 5% (0.525 / 4.20), not those rates with the fee
    (0.8875 / 7.10). A miner priced between the two (0.63 / 4.725 with its 5%) is refused;
    it would pass if anyone added the fee to the guard's inputs."""
    from fugal_gateway.billing.rate_guard import INPUT, OUTPUT
    from fugal_gateway.catalog import make_price_row
    from tests.fakes.miners import FakeMinerSupplier, miner_answering

    between = make_price_row("miner/fake/between/v1", 600_000, 4_500_000)
    more = {"w1": FakeMinerSupplier("w1", miner_answering(), product_id=W.MODEL, price=between)}
    w = build_credit_world(tmp_path, STAKE_ENV, more_suppliers=more)
    try:
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 5 * DOLLAR)
        w.sb.set_allowance(W.USER, DOLLAR)
        w.gw.demand = FakeDemand(PPB)
        guards: list = []
        original = answer_module.cheapest_route_guard

        def spy(gw, product):
            g = original(gw, product)
            guards.append(g)
            return g

        monkeypatch.setattr(answer_module, "cheapest_route_guard", spy)
        seen = plans(monkeypatch)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (guard,) = guards
        floor = guard.floor(0)
        assert (floor[INPUT], floor[OUTPUT]) == (525_000, 4_200_000)  # fee-free
        miner = next(x for x in w.gw.selector.candidates(W.MODEL) if x.cls is SupplierClass.MINER)
        assert not guard.admits(miner)
        (plan,) = seen
        assert plan.demand_u_ppb == PPB and plan.pay_tier is PayTier.PAID  # fell back to credit
        assert w.sb.stake_remaining(W.USER) == DOLLAR
    finally:
        await w.aclose()


async def test_failover_bills_every_attempt_with_the_same_frozen_u(tmp_path, monkeypatch):
    """The first miner fails, the second serves: both attempts' rows record the u frozen at
    admission and the bill uses it, although the source answers another u afterwards."""
    from .test_miners_only_rails import _two_miners

    ups, more = _two_miners(first_down=True, second_down=False)
    w = build_credit_world(tmp_path, {}, more_suppliers=more)
    try:
        w.paid(credit_micro=5 * DOLLAR)
        u = PPB // 3
        w.gw.demand = FakeDemand(u, then=PPB)
        r = await w.post(CHAT, W.chat(**NAMED, stream=True))
        assert r.status_code == 200, r.text
        assert [x.calls for x in ups] == [1, 1]
        rows = w.rows()
        assert len(rows) == 2 and all(row["demand_u_ppb"] == u for row in rows)
        (served,) = [row for row in rows if row["state"] == "settled"]
        base = min(served["official_pico"], apply_markup(served["cost_pico"], served["markup_bp"]))
        assert served["bill_pico"] == base + fee_for(base, u, served["official_pico"])
        assert w.gw.demand.reads == 1
    finally:
        await w.aclose()


async def test_switch_on_with_u_zero_answers_exactly_as_switch_off(tmp_path, monkeypatch):
    """The whole defaults scenario (tests/app/compat/defaults_scenario.py) with the switch on
    and u = 0, against the same with it off: identical responses, plans, prices and
    balances; journal rows differ only in demand_u_ppb (0 against NULL)."""
    from .compat import defaults_scenario as S

    monkeypatch.setattr(S, "ROW_FIELDS", (*S.ROW_FIELDS, "demand_u_ppb"))
    for top in ("off", "on"):
        for sub in ("a", "b"):
            (tmp_path / top / sub).mkdir(parents=True)
    off = await S.scenario(tmp_path / "off")
    built = W.build_world

    def build_on(*a, **k):
        w = built(*a, **k)
        w.gw.demand = FakeDemand(0)
        return w

    monkeypatch.setattr(W, "build_world", build_on)
    on = await S.scenario(tmp_path / "on")
    for part in ("responses", "planned", "balances"):
        assert on[part] == off[part], part
    assert len(on["rows"]) == len(off["rows"]) > 0
    for a, b in zip(on["rows"], off["rows"], strict=True):
        assert a[:-1] == b[:-1]
        assert (a[-1], b[-1]) == (0, None)


async def test_the_price_feed_shows_the_buyer_price_with_the_fee(mw):
    async def miner_price() -> tuple[str, str]:
        mw.gw._prices_cache = None
        r = await mw.get("/v1/prices")
        assert r.status_code == 200, r.text
        (m,) = [m for m in r.json()["models"] if m["id"] == W.MODEL]
        return m

    before = await miner_price()
    mw.gw.demand = FakeDemand(0)
    assert await miner_price() == before  # u = 0: today's prices exactly
    mw.gw.demand = FakeDemand(PPB)
    after = await miner_price()
    assert after != before
    # The board's buyer rates are the billing code's: a million tokens of each kind.
    from fugal_gateway import board as B

    lines = {
        line.route_id: line
        for b in B.build_board(mw.gw.catalog, mw.gw.selector, mw.gw.pricing, demand_u_ppb=PPB)
        if b.product_id == W.MODEL
        for line in b.routes
    }
    base_lines = {
        line.route_id: line
        for b in B.build_board(mw.gw.catalog, mw.gw.selector, mw.gw.pricing)
        if b.product_id == W.MODEL
        for line in b.routes
    }
    retail_out = price(W.RETAIL, B.MILLION_OUT)
    for rid, line in lines.items():
        base = base_lines[rid]
        assert line.buyer_out_pico == base.buyer_out_pico + fee_for(
            base.buyer_out_pico, PPB, retail_out
        )
    # The board's order key agrees with the selector's (rule 2: the buyer price, fee
    # included, for the reference request of 1M in + 1M out against its official price).
    from fugal_gateway.contracts.types import SelectionInput, TrustTier
    from fugal_gateway.selection.select import REFERENCE_USAGE

    product = mw.gw.catalog.product(W.MODEL)
    every = SelectionInput(product=product, pick=None, tier=TrustTier.ALL)
    ref_official = price(W.RETAIL, REFERENCE_USAGE)
    fee_sel = mw.gw.selector.with_demand(PPB, True)
    for r in mw.gw.selector.candidates(W.MODEL):
        plain = mw.gw.selector.order_amount(r, every)
        with_fee = fee_sel.order_amount(r, every)
        assert lines[r.route_id].order_amount == B.usd(with_fee)
        assert base_lines[r.route_id].order_amount == B.usd(plain)
        assert with_fee == plain + fee_for(plain, PPB, ref_official)


async def test_the_operator_health_says_where_u_comes_from(mw):
    r = await mw.get("/health")
    assert "demand_fee" not in r.json()
    mw.gw.demand = FakeDemand(PPB // 2)
    body = (await mw.get("/health")).json()
    assert body["demand_fee"]["u_ppb"] == PPB // 2
    assert body["demand_fee"]["source"] == "file"
    assert body["demand_fee"]["fee_ceiling_bps"] == HALF

    class Missing(FakeDemand):
        def status(self):
            return {"u_ppb": 0, "source": "missing"}

    mw.gw.demand = Missing(0)
    body = (await mw.get("/health")).json()
    assert any("demand fee is on" in p for p in body["problems"])


async def test_a_broken_source_means_no_fee_never_a_failed_request(mw):
    class Broken:
        def u_ppb(self):
            raise OSError("disk")

        def status(self):
            raise OSError("disk")

    mw.gw.demand = Broken()
    assert mw.gw.demand_u_ppb() == 0
    r = await mw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (row,) = mw.rows()
    assert row["demand_u_ppb"] == 0 and row["bill_pico"] == MINER_BASE


async def test_a_hotkey_never_reaches_the_stake_tier(tmp_path, monkeypatch, caplog):
    """A hotkey's wallet billing answers the paid tier only. Were the tier ever decided as
    stake for one, it is held at paid: no fee-free stake order, no second selection, and
    it is ordered and billed with the fee at its frozen u."""
    from fugal_gateway.billing.exposure import Exposure

    w = build_credit_world(tmp_path, HOTKEY_ENV, miners=1)
    try:
        w.sb.set_wallet_credit(CUSTOMER.ss58, 5 * DOLLAR)
        w.gw.demand = FakeDemand(PPB)
        original = Exposure.product_tier

        def stake_for_hotkeys(self, hold, **kw):
            tier = original(self, hold, **kw)
            hold.pay_tier = PayTier.STAKE
            return PayTier.STAKE if tier is PayTier.PAID else tier

        monkeypatch.setattr(Exposure, "product_tier", stake_for_hotkeys)
        selections = []
        real = answer_module.fee_selector

        def counting(selector, u, card):
            out = real(selector, u, card)
            selections.append((u, card))
            return out

        monkeypatch.setattr(answer_module, "fee_selector", counting)
        seen = plans(monkeypatch)
        r = await signed(w, CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (plan,) = seen
        assert plan.pay_tier is PayTier.PAID and plan.card_funded is False
        assert selections == [(PPB, False)]
        assert "a hotkey request reached the stake tier" in caplog.text
        (row,) = w.rows()
        assert row["bill_pico"] == MINER_BASE + fee_for(MINER_BASE, PPB)
    finally:
        await w.aclose()
