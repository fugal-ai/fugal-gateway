"""Tokenomics v8, G2b: serving the lock allowance, end to end in the app world.

- The cheapest-route guard: an allowance pays only a miner priced STRICTLY below the
  cheapest non-miner route the catalog lists for the model, checked for every miner on its
  own (a dear miner never serves an allowance, not even as failover); a model with no
  non-miner catalog route is never paid from an allowance.
- The lockers' set-aside: a request is held to its payer's pool switch (an allowance:
  ``lockers_open``; card credit and hotkeys: ``buyers_open``); ``/v1/prices`` shows the
  buyers' view.
- Lockers who never bought credit: served at a miner from the allowance alone, never their
  starter credit; the brake does not fire; a short allowance at settlement collects (and
  pays the miner) only what it covered; concurrent requests cannot exceed the allowance.
- The midnight window: no allowance in the last minutes before 00:00 UTC.

The miners are ``tests.fakes.miners`` stand-ins; nothing reaches a network or a chain."""

from __future__ import annotations

import asyncio
import types

import pytest

from fugal_gateway.billing import stake_window
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import usd_text_to_pico
from fugal_gateway.contracts.types import CostSource, PayTier, SupplierClass, SupplierRoute
from fugal_gateway.finalizer.artifact import effective_earn_pico
from fugal_gateway.handlers import answer as answer_module
from fugal_gateway.handlers import run as run_module
from fugal_gateway.handlers.answer import (
    CODE_ALLOWANCE_MIDNIGHT,
    CODE_ALLOWANCE_NEEDS_MINER,
    CODE_HOTKEY_NEEDS_MINER,
    cheapest_route_guard,
    stake_cutoff_for,
)
from fugal_gateway.handlers.info import buyers_view
from tests.fakes.miners import MINER_PRICE, FakeMinerSupplier, miner_answering

from . import world as W
from .test_credits_support import (
    CUSTOMER,
    HOTKEY_ENV,
    MINER_BILL_MICRO,
    STAKE_ENV,
    build_credit_world,
    signed,
)
from .test_miners_only_rails import CHAT, DOLLAR, NAMED, fugal_calls, plans

# Above the world's cheapest non-miner route for W.MODEL (the reseller's 0.50 / 4.00 plus
# 5%), still below retail: a card buyer may be served by it, an allowance never.
DEAR_PRICE = make_price_row("miner/fake/dear/v1", 1_100_000, 8_800_000)
DAY = 86_400
MIDNIGHT = 1_766_188_800  # 2025-12-20 00:00:00 UTC


def _world(tmp_path, *, dear_down=False, cheap_down=False, env=STAKE_ENV, more=None):
    ups = {
        "w1": miner_answering(chunks=list(W.ANSWER), connect_error="down" if cheap_down else None),
        "w2": miner_answering(chunks=list(W.ANSWER), connect_error="down" if dear_down else None),
    }
    suppliers = {
        "w1": FakeMinerSupplier("w1", ups["w1"], product_id=W.MODEL),
        "w2": FakeMinerSupplier("w2", ups["w2"], product_id=W.MODEL, price=DEAR_PRICE),
        **(more or {}),
    }
    w = build_credit_world(tmp_path, env, more_suppliers=suppliers)
    w.extra["ups"] = ups
    w.sb.set_usage(W.USER, 20, 0)  # past the free tier
    w.sb.set_credit(W.USER, 5 * DOLLAR)
    w.sb.set_allowance(W.USER, DOLLAR)
    w.sb.set_wallet_credit(CUSTOMER.ss58, 5 * DOLLAR)
    return w


@pytest.fixture
async def gw2(tmp_path):
    w = _world(tmp_path)
    yield w
    await w.aclose()


# --------------------------------------------------------------------------- the guard


def _route(cls: SupplierClass, name: str, row) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=f"{name}:{W.MODEL}",
        supplier_id=name,
        cls=cls,
        product_id=W.MODEL,
        upstream_model=W.MODEL,
        cost_source=CostSource.PRICED,
        price=row,
        miner_hotkey="5Fminer" if miner else None,
        worker_id=name if miner else None,
        upstream_class=SupplierClass.MAKER if miner else None,
    )


def test_the_guard_is_rate_by_rate_and_per_route(gw2):
    """Check B against the catalog's routes (the reseller, which this key's supplier list
    leaves out, counts: a price ceiling, not an availability check): a miner at the
    reseller's own rates is refused, one below on every rate passes, a dear one does not.
    The rule itself: tests/billing/test_rate_guard.py."""
    product = gw2.gw.catalog.product(W.MODEL)
    guard = cheapest_route_guard(gw2.gw, product)
    cheaper = next(r for r in gw2.gw.catalog.routes_for(W.MODEL) if r.supplier_id == "cheaper")
    same = _route(SupplierClass.MINER, "same", cheaper.price)
    below = _route(SupplierClass.MINER, "below", MINER_PRICE)
    dear = _route(SupplierClass.MINER, "dear", DEAR_PRICE)
    assert guard.has_fugal_route and not guard.admits(same)
    assert guard.admits(below) and not guard.admits(dear)
    # Cheaper on input but dearer on output than the reseller: refused at every shape.
    out_dear = _route(
        SupplierClass.MINER, "o", make_price_row("miner/fake/o/v1", 100_000, 4_500_000)
    )
    assert not guard.admits(out_dear)


def test_a_model_with_no_non_miner_catalog_route_admits_no_miner(gw2):
    """Check A: SOL_PRO is a catalog product no Fugal route serves."""
    product = gw2.gw.catalog.product(W.SOL_PRO)
    assert not gw2.gw.catalog.routes_for(W.SOL_PRO)
    guard = cheapest_route_guard(gw2.gw, product)
    assert not guard.has_fugal_route
    assert not guard.admits(_route(SupplierClass.MINER, "m", MINER_PRICE))


async def test_an_allowance_never_reaches_a_miner_priced_at_or_above_fugal(gw2, monkeypatch):
    seen = plans(monkeypatch)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.pay_tier is PayTier.STAKE
    assert [x.supplier_id for x in plan.routes] == ["w1"]  # the dear w2 is not in the plan
    assert r.json()["fugal"]["supplier"] == "w1"
    # A card buyer is offered both miners (the guard is for allowances only).
    gw2.sb.set_allowance(W.USER, 0)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert {x.supplier_id for x in seen[-1].routes} >= {"w1", "w2"}
    assert seen[-1].pay_tier is PayTier.PAID


async def test_when_the_cheap_miner_fails_the_dear_one_is_not_tried_for_an_allowance(tmp_path):
    w = _world(tmp_path, cheap_down=True)
    try:
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code != 200
        assert [w.extra["ups"][k].calls for k in ("w1", "w2")] == [1, 0]
        assert fugal_calls(w) == 0 and w.settlements() == {}
        assert w.sb.stake_remaining(W.USER) == DOLLAR
    finally:
        await w.aclose()


async def test_with_only_a_dear_miner_the_allowance_falls_back_to_credit_or_refuses(
    tmp_path, request_lines
):
    w = _world(tmp_path, cheap_down=True)
    try:
        for _ in range(3):  # the cheap miner's circuit opens
            w.gw.health.mark_failure("miner:w1:openai:" + W.MODEL)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (s,) = w.settlements().values()
        assert s.tier == "paid" and w.sb.stake_remaining(W.USER) == DOLLAR
        # The log says the miner was refused on PRICE, not that no miner offers the model
        # (2026-12-20, rehearsal finding).
        line = request_lines()[-1]
        assert line["stake_skipped"] == answer_module.SKIP_MINER_PRICE
        assert "stake_guard" not in line
        w.sb.set_credit(W.USER, 0)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 402
        assert r.headers["x-fugal-error-code"] == CODE_ALLOWANCE_NEEDS_MINER
    finally:
        await w.aclose()


async def test_check_a_failing_says_why_in_the_request_log(tmp_path, request_lines):
    more = {"w3": FakeMinerSupplier("w3", miner_answering(), product_id=W.SOL_PRO)}
    w = _world(tmp_path, more=more)
    try:
        r = await w.post(CHAT, W.chat(model=W.SOL_PRO, max_tokens=50))
        assert r.status_code == 200, r.text
        line = request_lines()[-1]
        assert line["stake_guard"] == answer_module.CODE_ALLOWANCE_NO_FUGAL_ROUTE
        assert line["stake_skipped"] == "no_miner"
        # A model with a priced Fugal route logs no such field.
        await w.post(CHAT, W.chat(**NAMED))
        assert "stake_guard" not in request_lines()[-1]
    finally:
        await w.aclose()


async def test_a_model_fugal_does_not_carry_is_never_paid_from_an_allowance(tmp_path):
    """The self-deal bound (spec section 7, case a): a miner on a model the catalog gives no
    non-miner route earns no allowance; with credit the request is a paid one, without it
    402."""
    more = {"w3": FakeMinerSupplier("w3", miner_answering(), product_id=W.SOL_PRO)}
    w = _world(tmp_path, more=more)
    try:
        body = W.chat(model=W.SOL_PRO, max_tokens=50)
        r = await w.post(CHAT, body)
        assert r.status_code == 200, r.text
        (s,) = w.settlements().values()
        assert s.tier == "paid" and w.sb.stake_remaining(W.USER) == DOLLAR
        w.sb.set_credit(W.USER, 0)
        r = await w.post(CHAT, body)
        assert r.status_code == 402
        assert r.headers["x-fugal-error-code"] == CODE_ALLOWANCE_NEEDS_MINER
        assert w.sb.stake_remaining(W.USER) == DOLLAR
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- switches


def _switches(w, lockers: bool, buyers: bool) -> None:
    for sid in ("w1", "w2"):
        w.gw.suppliers[sid].pool_switches = lambda: (lockers, buyers)


async def test_the_lockers_switch_closed_sends_the_allowance_to_credit(gw2, monkeypatch):
    _switches(gw2, lockers=False, buyers=True)
    seen = plans(monkeypatch)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert seen[-1].pay_tier is PayTier.PAID
    (s,) = gw2.settlements().values()
    assert s.tier == "paid" and gw2.sb.stake_remaining(W.USER) == DOLLAR


def _model_feed(r) -> dict:
    assert r.status_code == 200, r.text
    return next(m for m in r.json()["models"] if m["id"] == W.MODEL)


def _miner_shown(m: dict) -> bool:
    return (m["best"] or {}).get("supplier_class") == "miner" or any(
        s["label"] == "Subnet miners" or s["id"].startswith("w") for s in m["suppliers"]
    )


async def test_the_buyers_switch_closed_keeps_card_buyers_off_miners_only(gw2, monkeypatch):
    # Both switches open: the cheap miner is the feed's best price.
    open_feed = _model_feed(await gw2.get("/v1/prices"))
    assert open_feed["best"]["supplier_class"] == "miner" and _miner_shown(open_feed)
    _switches(gw2, lockers=True, buyers=False)
    seen = plans(monkeypatch)
    # An allowance still reaches the cheap miner.
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert seen[-1].pay_tier is PayTier.STAKE and r.json()["fugal"]["supplier"] == "w1"
    # A card buyer is served by Fugal's routes.
    gw2.sb.set_allowance(W.USER, 0)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert seen[-1].pay_tier is PayTier.PAID
    assert all(x.cls is not SupplierClass.MINER for x in seen[-1].routes)
    # The price feed shows what a buyer can get: no miner, not even through the outage
    # grace (the feed's memory of the last healthy board is kept; only its 60 s cache is
    # dropped).
    view = buyers_view(gw2.gw, gw2.gw.selector)
    assert view is not gw2.gw.selector
    assert all(x.cls is not SupplierClass.MINER for x in view.candidates(W.MODEL))
    gw2.gw._prices_cache = None
    closed_feed = _model_feed(await gw2.get("/v1/prices"))
    assert closed_feed["best"]["supplier_class"] != "miner" and not _miner_shown(closed_feed)
    assert closed_feed["best"]["in"] > open_feed["best"]["in"]
    _switches(gw2, lockers=True, buyers=True)
    assert buyers_view(gw2.gw, gw2.gw.selector) is gw2.gw.selector


async def test_the_buyers_switch_closed_gives_a_hotkey_the_transient_503(tmp_path):
    w = _world(tmp_path, env=HOTKEY_ENV)
    try:
        _switches(w, lockers=True, buyers=False)
        r = await signed(w, CHAT, W.chat(**NAMED))
        assert r.status_code == 503, r.text
        assert r.headers["x-fugal-error-code"] == CODE_HOTKEY_NEEDS_MINER
    finally:
        await w.aclose()


async def test_a_card_buyer_with_only_miners_and_the_buyers_switch_closed_gets_503(tmp_path):
    more = {"w3": FakeMinerSupplier("w3", miner_answering(), product_id=W.SOL_PRO)}
    w = _world(tmp_path, more=more)
    try:
        w.sb.set_allowance(W.USER, 0)
        w.gw.suppliers["w3"].pool_switches = lambda: (True, False)
        r = await w.post(CHAT, W.chat(model=W.SOL_PRO, max_tokens=50))
        assert r.status_code == 503 and r.json()["error"]["type"] == "service_error"
        assert r.json()["error"]["message"] == answer_module.MSG_NO_ROUTE
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- new lockers


@pytest.fixture
async def locker(tmp_path):
    """An account that never bought credit: $1 starter credit, a $1 allowance."""
    w = _world(tmp_path)
    w.sb.purchased = set()
    w.sb.set_credit(W.USER, DOLLAR)
    yield w
    await w.aclose()


async def test_a_locker_who_never_bought_is_served_by_a_miner_from_the_allowance(
    locker, monkeypatch, request_lines
):
    seen = plans(monkeypatch)

    async def brake_is_full(account):
        return 10**15  # far past the starter-credit brake: it must not apply here

    locker.gw.absorbed_total = brake_is_full
    r = await locker.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    assert r.json()["fugal"]["supplier"] == "w1"
    (plan,) = seen
    assert plan.pay_tier is PayTier.STAKE and plan.hold.allowance_only
    (s,) = locker.settlements().values()
    assert (s.tier, s.stake_micro, s.bill_micro) == ("stake", MINER_BILL_MICRO, 0)
    assert locker.sb.balance(W.USER) == DOLLAR  # the starter credit is untouched
    (row,) = locker.rows()
    assert (row["stake_micro"], row["collected_micro"]) == (MINER_BILL_MICRO, MINER_BILL_MICRO)
    # The starter credit is still braked: a model no miner serves, paid from it, refused.
    r = await locker.post(CHAT, W.chat(model=W.OTHER_MODEL, max_tokens=50))
    assert r.status_code == 402 and r.json()["error"]["code"] == "starter_allowance_used"


@pytest.mark.parametrize("max_tokens", [100, None])
async def test_a_lockers_worst_case_402_names_the_allowance_not_credit(locker, max_tokens):
    """2026-12-20 (rehearsal finding): a request paid from the allowance alone whose worst
    case does not fit is told its limit is the allowance (its starter credit never pays a
    miner), with the documented code ``worst_case_exceeds_balance``."""
    locker.sb.set_allowance(W.USER, 1)  # one microdollar left
    locker.sb.set_credit(W.USER, 0)  # (with starter credit it would go on at the paid tier)
    body = W.chat(model=W.MODEL, max_tokens=max_tokens)
    if max_tokens is None:
        body.pop("max_tokens", None)
    r = await locker.post(CHAT, body)
    assert r.status_code == 402, r.text
    err = r.json()["error"]
    assert err["code"] == "worst_case_exceeds_balance"
    assert "stake allowance" in err["message"] and "credit left" not in err["message"]
    assert fugal_calls(locker) == 0


async def test_a_purchasers_worst_case_402_keeps_the_credit_message(gw2):
    gw2.sb.set_allowance(W.USER, 0)
    gw2.sb.set_credit(W.USER, 1)
    r = await gw2.post(CHAT, W.chat(model=W.MODEL, max_tokens=100))
    assert r.status_code == 402, r.text
    err = r.json()["error"]
    assert err["code"] == "worst_case_exceeds_balance"
    assert "credit left" in err["message"] and "stake allowance" not in err["message"]


async def test_a_lockers_short_allowance_settles_what_it_covers_and_pays_the_miner_that(
    locker, monkeypatch
):
    """Admitted with plenty; by settlement another request left 5 micro: stake 5, credit
    0, collected 5, the miner paid earn x 5 / bill."""
    from fugal_gateway.credits import rpc as stake_rpc

    original = stake_rpc.stake_allowance_state
    done = []

    async def shrunk(rest, user_id):
        done.append(1)
        if len(done) == 2:  # the settlement's read (the first is the admission's)
            locker.sb.set_allowance(W.USER, DOLLAR, spent_micro=DOLLAR - 5)
        return await original(rest, user_id)

    monkeypatch.setattr(stake_rpc, "stake_allowance_state", shrunk)
    r = await locker.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (s,) = locker.settlements().values()
    assert (s.tier, s.stake_micro, s.bill_micro) == ("stake", 5, 0)
    assert locker.sb.balance(W.USER) == DOLLAR
    (row,) = locker.rows()
    assert (row["bill_micro"], row["stake_micro"], row["collected_micro"]) == (
        MINER_BILL_MICRO,
        5,
        5,
    )
    assert effective_earn_pico(row) == row["miner_earn_pico"] * 5 // MINER_BILL_MICRO


async def test_a_lockers_allowance_spent_between_read_and_settle_never_moves_to_credit(
    locker, monkeypatch
):
    """The database refuses the stake part (insufficient_allowance): read again, settle
    what is left (here 3), still nothing on credit."""
    from tests.fakes import supabase as fake

    sb, done = locker.sb, []
    original = sb._settle

    def settle(body):
        if not done:
            done.append(1)
            sb.set_allowance(W.USER, DOLLAR, spent_micro=DOLLAR - 3)
        return original(body)

    monkeypatch.setattr(sb, "_settle", settle)
    assert fake  # the fake's own rule refuses the larger stake part
    r = await locker.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (s,) = locker.settlements().values()
    assert (s.stake_micro, s.bill_micro) == (3, 0) and locker.sb.balance(W.USER) == DOLLAR
    (row,) = locker.rows()
    assert row["collected_micro"] == 3


async def test_concurrent_locker_requests_cannot_exceed_the_allowance(tmp_path):
    """Requests in flight together are admitted only while their worst cases fit the
    allowance left; the starter credit is never counted."""
    slow = miner_answering(chunks=list(W.ANSWER), usage_delay_s=0.3)
    w = build_credit_world(
        tmp_path,
        STAKE_ENV,
        more_suppliers={"w1": FakeMinerSupplier("w1", slow, product_id=W.MODEL)},
    )
    try:
        w.sb.purchased = set()
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 0)  # no starter credit to fall back to
        w.sb.set_allowance(W.USER, DOLLAR)
        probe = await w.post(CHAT, W.chat(**NAMED))
        assert probe.status_code == 200, probe.text
        held = usd_text_to_pico(probe.headers["x-fugal-held-usd"]) // 10**6  # micro
        w.sb.set_allowance(W.USER, 2 * held + held // 2)
        async with w.client() as c:
            h = {"authorization": "Bearer " + W.TOKEN}
            rs = await asyncio.gather(
                *(c.post(CHAT, json=W.chat(**NAMED), headers=h) for _ in range(4))
            )
        await w.settle()
        codes = sorted(r.status_code for r in rs)
        assert codes == [200, 200, 402, 402], [r.text for r in rs]
        assert w.sb.balance(W.USER) == 0
        assert all(x.tier == "stake" for x in w.settlements().values())
    finally:
        await w.aclose()


async def test_a_purchasers_allowance_still_splits_onto_credit(gw2, monkeypatch):
    from fugal_gateway.credits import rpc as stake_rpc

    original = stake_rpc.stake_allowance_state

    async def five_left(rest, user_id):
        gw2.sb.set_allowance(W.USER, DOLLAR, spent_micro=DOLLAR - 5)
        return await original(rest, user_id)

    monkeypatch.setattr(stake_rpc, "stake_allowance_state", five_left)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (s,) = gw2.settlements().values()
    assert (s.stake_micro, s.bill_micro) == (5, MINER_BILL_MICRO - 5)
    (row,) = gw2.rows()
    assert row["collected_micro"] == MINER_BILL_MICRO


# --------------------------------------------------------------------------- midnight


def test_the_window_is_derived_from_the_config(gw2):
    """4 attempts x the named timeout + the grace + 15 s settlement: 745 s with the
    defaults (4 x 180 + 10 + 15), never below the floor."""
    from fugal_gateway.config import GatewayConfig

    def cut(cfg):
        return stake_cutoff_for(types.SimpleNamespace(config=cfg))

    assert cut(GatewayConfig()) == 745
    cfg = gw2.gw.config
    whole = 4 * cfg.named_timeout_s + cfg.grace_s + 15
    assert stake_cutoff_for(gw2.gw) == max(300, -int(-whole // 1))
    small = types.SimpleNamespace(named_timeout_s=10.0, grace_s=1.0)
    assert cut(small) == stake_window.MIN_CUTOFF_S


@pytest.mark.parametrize(
    "where, in_window",
    [
        ("one second before the window", False),
        ("the window's first second", True),
        ("just before midnight", True),
        ("midnight: the new day", False),
        ("just after midnight", False),
    ],
)
async def test_the_allowance_is_not_used_just_before_midnight(gw2, monkeypatch, where, in_window):
    n = stake_cutoff_for(gw2.gw)
    at = {
        "one second before the window": MIDNIGHT - n - 1,
        "the window's first second": MIDNIGHT - n,
        "just before midnight": MIDNIGHT - 1,
        "midnight: the new day": MIDNIGHT,
        "just after midnight": MIDNIGHT + 1,
    }[where]
    gw2.gw.wall_clock = lambda: float(at)
    seen = plans(monkeypatch)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (s,) = gw2.settlements().values()
    if in_window:
        assert seen[-1].pay_tier is PayTier.PAID and s.tier == "paid"
        assert gw2.sb.stake_remaining(W.USER) == DOLLAR
    else:
        assert seen[-1].pay_tier is PayTier.STAKE and s.tier == "stake"


async def test_in_the_window_without_credit_it_is_refused_until_midnight(gw2):
    gw2.sb.set_credit(W.USER, 0)
    gw2.gw.wall_clock = lambda: float(MIDNIGHT - 100)
    r = await gw2.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 402
    assert r.headers["x-fugal-error-code"] == CODE_ALLOWANCE_MIDNIGHT
    assert r.headers["retry-after"] == "100"
    assert gw2.sb.stake_remaining(W.USER) == DOLLAR and gw2.settlements() == {}


def test_the_empty_guard_admits_nothing():
    assert not answer_module.NO_CEILING.admits(_route(SupplierClass.MINER, "m", MINER_PRICE))


def test_the_margin_and_the_end_instant():
    from fugal_gateway.handlers.run import WATCHDOG_MARGIN_S

    margin = stake_window.settle_margin_s(
        grace_s=10.0, settle_timeout_s=15.0, watchdog_s=WATCHDOG_MARGIN_S
    )
    assert margin == 45 and margin >= WATCHDOG_MARGIN_S + 5
    assert stake_window.stake_ends_by(MIDNIGHT - 800, 30) == MIDNIGHT - 30
    assert stake_window.stake_ends_by(MIDNIGHT, 30) == MIDNIGHT + DAY - 30


@pytest.mark.parametrize("bought", [True, False])
async def test_a_stake_request_admitted_just_outside_the_window_must_end_before_midnight(
    tmp_path, monkeypatch, bought
):
    """Admitted one second before the window opens; the plan must end by 00:00 UTC less
    the settlement margin, and an answer still streaming then is cut at that instant,
    billed for what was delivered and settled on the day it was admitted (the database's
    day: the fake's ``today``), on the allowance."""
    slow = miner_answering(chunks=[f"part{i} " for i in range(8)], delay_s=0.15)
    w = build_credit_world(
        tmp_path,
        STAKE_ENV,
        more_suppliers={"w1": FakeMinerSupplier("w1", slow, product_id=W.MODEL)},
    )
    try:
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 5 * DOLLAR if bought else 0)
        if not bought:
            w.sb.purchased = set()
        w.sb.set_allowance(W.USER, DOLLAR)
        n = stake_cutoff_for(w.gw)
        clock = [float(MIDNIGHT - n - 1)]
        w.gw.wall_clock = lambda: clock[0]
        seen = []
        original = run_module.Run.start

        def start(self):
            seen.append(self.plan)
            clock[0] = self.plan.ends_by - 0.4  # the run starts 0.4 s before its end
            original(self)

        monkeypatch.setattr(run_module.Run, "start", start)
        r = await w.post(CHAT, W.chat(**NAMED, stream=True))
        assert r.status_code == 200
        (plan,) = seen
        assert plan.pay_tier is PayTier.STAKE
        assert plan.ends_by == MIDNIGHT - stake_window.settle_margin_s(
            grace_s=w.gw.config.grace_s, settle_timeout_s=15.0, watchdog_s=15.0
        )
        text = r.text
        assert "part0" in text and "part7" not in text  # cut at the end instant
        (row,) = w.rows()
        assert (row["state"], row["pay_tier"]) == ("settled", "stake")
        (s,) = w.settlements().values()
        assert s.tier == "stake" and s.bill_micro == 0  # nothing on credit
        assert s.stake_micro == row["bill_micro"] and w.sb.stake_remaining(W.USER) < DOLLAR
    finally:
        await w.aclose()


async def test_no_new_attempt_starts_after_the_end_instant(tmp_path, monkeypatch):
    w = _world(tmp_path, cheap_down=True)
    try:
        clock = [float(MIDNIGHT - 2 * DAY // 2)]
        w.gw.wall_clock = lambda: clock[0]
        original = run_module.Run.start

        def start(self):
            clock[0] = self.plan.ends_by + 1  # already past it
            original(self)

        monkeypatch.setattr(run_module.Run, "start", start)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code != 200
        assert w.extra["ups"]["w1"].calls == 0 and w.settlements() == {}
        assert w.sb.stake_remaining(W.USER) == DOLLAR
    finally:
        await w.aclose()
