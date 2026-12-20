"""Tokenomics v8, the miners-only rails (design spec 4.4 A rows 1 and 2, section 6
invariant 6; ``handlers.answer.miners_only_rail``): a request paid from a stake allowance,
and a hotkey-signed request paid from gamma, are served by subnet miners only, never by a
route Fugal pays dollars for; failover stays on miners; the router never uses the
allowance; paid card requests, and everything with the credit features off, are
unchanged.

The miners are ``tests.fakes.miners`` stand-ins (real adapters over fake upstreams, routes
of class ``miner``); nothing reaches a network or a chain."""

from __future__ import annotations

import json
import types

import pytest

from fugal_gateway.billing.allowance import AccountState, FreeTierLimits, LedgerReadings
from fugal_gateway.billing.exposure import Exposure, Hold
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.types import (
    CostSource,
    PayTier,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.handlers import answer as answer_module
from fugal_gateway.handlers import run as run_module
from fugal_gateway.handlers.answer import (
    CODE_ALLOWANCE_NEEDS_MINER,
    CODE_ALLOWANCE_NOT_FOR_ROUTER,
    CODE_HOTKEY_NEEDS_MINER,
    CODE_HOTKEY_NO_MINER_MODEL,
    CODE_ROUTER_NOT_FOR_HOTKEY,
    RAIL_HOTKEY,
    RAIL_STAKE,
    SKIP_MINER_PRICE,
    SKIP_NO_MINER,
    RailDecision,
    miners_only_rail,
)
from fugal_gateway.wire.sse import parse_frames
from tests.fakes.miners import MINER_PRICE, FakeMinerSupplier, miner_answering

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


# --------------------------------------------------------------------------- the rule


def _route(cls: SupplierClass, name: str) -> SupplierRoute:
    miner = cls is SupplierClass.MINER
    return SupplierRoute(
        route_id=f"{name}:x",
        supplier_id=name,
        cls=cls,
        product_id="x",
        upstream_model="x",
        cost_source=CostSource.PRICED,
        price=MINER_PRICE,
        miner_hotkey="5Fminer" if miner else None,
        worker_id=name if miner else None,
        upstream_class=SupplierClass.MAKER if miner else None,
    )


M1, M2 = _route(SupplierClass.MINER, "m1"), _route(SupplierClass.MINER, "m2")
FUGAL = (
    _route(SupplierClass.AGGREGATOR, "openrouter"),
    _route(SupplierClass.RESELLER, "cheaper"),
    _route(SupplierClass.HOST, "host"),
)
MIXED = (FUGAL[0], M1, FUGAL[1], M2, FUGAL[2])


def readings(*, credit: int = DOLLAR, bought: bool | None = True, stake: int = DOLLAR):
    return LedgerReadings(
        account=AccountState(
            credit_micro=credit, requests_today=99, cost_micro_today=0, purchased_ever=bought
        ),
        platform=None,
        limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
        stake_remaining_micro=stake,
    )


# A cheapest-route guard every miner passes (the guard itself: test_lock_serve.py).
EVERY_MINER = types.SimpleNamespace(admits=lambda _route: True)


def rail(routes, tier, *, kind=PrincipalKind.SUPABASE, auto=False, **kw) -> RailDecision:
    return miners_only_rail(
        routes,
        pay_tier=tier,
        principal_kind=kind,
        auto=auto,
        readings=readings(**kw),
        guard=EVERY_MINER,
    )


def test_a_stake_request_keeps_only_miner_routes_in_their_order():
    d = rail(MIXED, PayTier.STAKE)
    assert d == RailDecision(RAIL_STAKE, (M1, M2), PayTier.STAKE)


def test_a_stake_request_with_no_miner_falls_back_to_any_credit():
    """The allowance never makes an account worse off: with credit (bought, or starter
    credit only) the request goes on at the paid tier over every route; the never-purchased
    drop later keeps starter credit off miners."""
    for kw in ({}, {"bought": False}, {"bought": None}):
        d = rail(FUGAL, PayTier.STAKE, **kw)
        assert (d.rail, d.routes, d.pay_tier, d.refusal, d.skipped) == (
            None,
            FUGAL,
            PayTier.PAID,
            None,
            "no_miner",
        ), kw
    d = rail(FUGAL, PayTier.STAKE, credit=0)
    assert (d.routes, d.refusal) == ((), CODE_ALLOWANCE_NEEDS_MINER)


def test_an_account_that_never_bought_credit_may_spend_its_allowance_at_a_miner():
    """G2 (owner decision 2026-12-19: the lock is enough): the allowance of such an account
    pays miners like anyone's (the request is then allowance-only: test_lock_serve.py)."""
    for kw in ({"bought": False}, {"bought": False, "credit": 0}, {"bought": None}):
        d = rail(MIXED, PayTier.STAKE, **kw)
        assert d == RailDecision(RAIL_STAKE, (M1, M2), PayTier.STAKE), kw


def test_a_miner_refused_on_price_is_logged_apart_from_no_miner():
    """2026-12-20 (rehearsal finding): miners offer the model and Fugal has a priced route,
    but the guard admits none: ``stake_skipped`` says so, apart from "no miner"."""
    dear = types.SimpleNamespace(admits=lambda _route: False, has_fugal_route=True)
    for credit in (DOLLAR, 0):
        d = miners_only_rail(
            MIXED,
            pay_tier=PayTier.STAKE,
            principal_kind=PrincipalKind.SUPABASE,
            auto=False,
            readings=readings(credit=credit),
            guard=dear,
        )
        assert d.skipped == SKIP_MINER_PRICE
    # No miner route at all: "no miner", whatever the guard.
    d = miners_only_rail(
        FUGAL,
        pay_tier=PayTier.STAKE,
        principal_kind=PrincipalKind.SUPABASE,
        auto=False,
        readings=readings(),
        guard=dear,
    )
    assert d.skipped == SKIP_NO_MINER == "no_miner"


def test_without_the_guard_no_miner_is_paid_from_an_allowance():
    """A caller that forgets the cheapest-route guard pays no miner (fails closed)."""
    d = miners_only_rail(
        MIXED,
        pay_tier=PayTier.STAKE,
        principal_kind=PrincipalKind.SUPABASE,
        auto=False,
        readings=readings(),
    )
    assert (d.rail, d.pay_tier, d.skipped) == (None, PayTier.PAID, "no_miner")


def test_the_router_never_uses_the_allowance():
    d = rail(MIXED, PayTier.STAKE, auto=True)
    assert (d.rail, d.routes, d.pay_tier, d.skipped) == (None, MIXED, PayTier.PAID, "router")
    # A never-bought account with starter credit: the router is paid from it, as without
    # an allowance.
    assert rail(MIXED, PayTier.STAKE, auto=True, bought=False).pay_tier is PayTier.PAID
    d = rail(MIXED, PayTier.STAKE, auto=True, credit=0)
    assert (d.routes, d.refusal) == ((), CODE_ALLOWANCE_NOT_FOR_ROUTER)


@pytest.mark.parametrize("auto", [False, True])
def test_a_hotkey_request_keeps_only_miners_or_is_refused(auto):
    d = rail(MIXED, PayTier.PAID, kind=PrincipalKind.HOTKEY, auto=auto)
    assert d == RailDecision(RAIL_HOTKEY, (M1, M2), PayTier.PAID)
    d = rail(FUGAL, PayTier.PAID, kind=PrincipalKind.HOTKEY, auto=auto)
    assert d == RailDecision(RAIL_HOTKEY, (), PayTier.PAID, refusal=CODE_HOTKEY_NEEDS_MINER)


@pytest.mark.parametrize("tier", [PayTier.FREE, PayTier.PAID])
@pytest.mark.parametrize("kind", [PrincipalKind.SUPABASE, PrincipalKind.API_KEY])
@pytest.mark.parametrize("auto", [False, True])
def test_free_and_paid_card_requests_are_untouched(tier, kind, auto):
    for routes in (MIXED, FUGAL, (M1,), ()):
        assert rail(routes, tier, kind=kind, auto=auto) == RailDecision(None, routes, tier)


def test_a_hold_that_may_not_use_the_allowance_leaves_the_free_tier_for_credit():
    """``Hold.stake_ok`` (set by the answer path from the rail): a request turned from free
    into paid, by the product rule or at admission, is paid from credit, not from the
    allowance, when the rail did not approve the allowance."""
    seen = {}
    for ok in (True, False):
        exposure = Exposure()
        hold = exposure.enter("acct", PayTier.FREE, readings=readings())
        hold.stake_ok = ok
        product = exposure.product_tier(hold, free_allowed=False, readings=readings())
        hold2 = exposure.enter("acct2", PayTier.FREE, readings=readings())
        hold2.stake_ok = ok
        admitted = exposure.admit(
            hold2, readings=readings(), read_at=exposure.now(), worst_cost_pico=1, worst_bill_pico=1
        )
        seen[ok] = (product, admitted)
    assert seen == {True: (PayTier.STAKE,) * 2, False: (PayTier.PAID,) * 2}


# --------------------------------------------------------------------------- end to end


def plans(monkeypatch) -> list:
    """Every plan a run starts with."""
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


def fugal_calls(w) -> int:
    return w.openrouter.calls + w.cheaper.calls + w.host.calls


def miner_calls(w) -> list[int]:
    return [u.calls for u in w.extra["miners"]]


@pytest.fixture
async def sw(tmp_path):
    w = build_credit_world(tmp_path, STAKE_ENV, miners=1)
    w.sb.set_usage(W.USER, 20, 0)  # past the free tier
    w.sb.set_credit(W.USER, 5 * DOLLAR)
    w.sb.set_allowance(W.USER, DOLLAR)
    yield w
    await w.aclose()


async def test_a_stake_request_with_miner_and_fugal_routes_is_served_by_the_miner_only(
    sw, monkeypatch, request_lines
):
    seen = plans(monkeypatch)
    r = await sw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.pay_tier is PayTier.STAKE
    assert [x.cls for x in plan.routes] == [SupplierClass.MINER]
    # The selector did offer Fugal's routes for the model (a paid request gets them).
    assert any(x.supplier_id == "openrouter" for x in sw.gw.catalog.routes_for(W.MODEL))
    assert r.json()["fugal"]["supplier"] == "w1" and fugal_calls(sw) == 0
    (s,) = sw.settlements().values()
    assert (s.tier, s.stake_micro, s.bill_micro) == ("stake", MINER_BILL_MICRO, 0)
    line = request_lines()[-1]
    assert (line["rail"], line["pay_tier"]) == (RAIL_STAKE, "stake")


async def test_a_stake_request_no_miner_serves_falls_to_paid_credit_for_a_purchaser(
    sw, monkeypatch, request_lines
):
    seen = plans(monkeypatch)
    r = await sw.post(CHAT, W.chat(model=W.OTHER_MODEL, max_tokens=100))  # no miner serves it
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.pay_tier is PayTier.PAID and r.json()["fugal"]["supplier"] == "host"
    (s,) = sw.settlements().values()
    assert (s.tier, s.stake_micro) == ("paid", 0) and s.bill_micro > 0
    assert sw.sb.stake_remaining(W.USER) == DOLLAR  # the allowance was not touched
    line = request_lines()[-1]
    assert (line["pay_tier"], line["stake_skipped"]) == ("paid", "no_miner")
    assert "rail" not in line


async def test_a_stake_request_no_miner_serves_is_refused_without_credit(sw):
    sw.sb.set_credit(W.USER, 0)
    r = await sw.post(CHAT, W.chat(model=W.OTHER_MODEL, max_tokens=100))
    assert r.status_code == 402, r.text
    assert r.headers["x-fugal-error-code"] == CODE_ALLOWANCE_NEEDS_MINER
    assert r.json()["error"]["type"] == "insufficient_credit"
    assert "stake allowance pays only subnet miners" in r.json()["error"]["message"]
    assert fugal_calls(sw) == 0 and miner_calls(sw) == [0]
    assert sw.rows() == [] and sw.settlements() == {}
    assert sw.sb.stake_remaining(W.USER) == DOLLAR


@pytest.mark.parametrize(
    "body, supplier",
    [
        (W.chat(model=W.OTHER_MODEL, max_tokens=100), "host"),  # a model no miner serves
    ],
)
async def test_a_never_bought_account_with_an_allowance_is_served_from_its_starter_credit(
    sw, monkeypatch, body, supplier
):
    """Review of PR 85: the allowance must not be a penalty. Starter credit only, never
    purchased, an allowance left, a model no miner serves: admitted, paid from credit on a
    non-miner route (starter credit never reaches a miner), the allowance not debited. (A
    model a miner serves is now paid from the allowance at the miner: G2,
    test_lock_serve.py.)"""
    sw.sb.purchased = set()
    sw.sb.set_credit(W.USER, DOLLAR)
    seen = plans(monkeypatch)
    r = await sw.post(CHAT, body)
    assert r.status_code == 200, r.text
    assert r.json()["fugal"]["supplier"] == supplier and miner_calls(sw) == [0]
    (plan,) = seen
    assert plan.pay_tier is PayTier.PAID
    assert all(x.cls is not SupplierClass.MINER for x in plan.routes)
    (s,) = sw.settlements().values()
    assert (s.tier, s.stake_micro) == ("paid", 0) and s.bill_micro > 0
    assert sw.sb.stake_remaining(W.USER) == DOLLAR


async def test_miners_the_reservation_cannot_hold_fall_back_to_paid_credit(
    sw, monkeypatch, request_lines
):
    """Review of PR 85: the rail kept only miners and they cannot be reserved for: the
    request goes on at the paid tier over the other routes (as with no miner), not 402."""
    monkeypatch.setattr(answer_module, "_miners_coverable", lambda *a, **k: False)
    seen = plans(monkeypatch)
    r = await sw.post(CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.pay_tier is PayTier.PAID and plan.hold.stake_ok is False
    assert plan.routes and all(x.cls is not SupplierClass.MINER for x in plan.routes)
    assert miner_calls(sw) == [0] and r.json()["fugal"]["supplier"] != "w1"
    (s,) = sw.settlements().values()
    assert (s.tier, s.stake_micro) == ("paid", 0)
    assert sw.sb.stake_remaining(W.USER) == DOLLAR
    line = request_lines()[-1]
    assert (line["pay_tier"], line["stake_skipped"]) == ("paid", "no_reservation")
    assert "rail" not in line


async def test_the_router_never_uses_the_stake_allowance(sw, monkeypatch, request_lines):
    seen = plans(monkeypatch)
    r = await sw.post(CHAT, W.chat())
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert plan.pay_tier is PayTier.PAID
    (s,) = sw.settlements().values()
    assert (s.tier, s.stake_micro) == ("paid", 0)
    assert sw.sb.stake_remaining(W.USER) == DOLLAR
    assert request_lines()[-1]["stake_skipped"] == "router"
    # No credit: refused, nothing called, the allowance untouched.
    sw.sb.set_credit(W.USER, 0)
    called = fugal_calls(sw)
    r = await sw.post(CHAT, W.chat())
    assert r.status_code == 402
    assert r.headers["x-fugal-error-code"] == CODE_ALLOWANCE_NOT_FOR_ROUTER
    assert fugal_calls(sw) == called and sw.sb.stake_remaining(W.USER) == DOLLAR


@pytest.fixture
async def hw(tmp_path):
    w = build_credit_world(tmp_path, HOTKEY_ENV, miners=1)
    w.sb.set_wallet_credit(CUSTOMER.ss58, 5 * DOLLAR)
    yield w
    await w.aclose()


async def test_a_hotkey_request_is_served_by_the_miner_only(hw, monkeypatch, request_lines):
    seen = plans(monkeypatch)
    r = await signed(hw, CHAT, W.chat(**NAMED))
    assert r.status_code == 200, r.text
    (plan,) = seen
    assert [x.cls for x in plan.routes] == [SupplierClass.MINER]
    assert r.json()["fugal"]["supplier"] == "w1" and fugal_calls(hw) == 0
    assert request_lines()[-1]["rail"] == RAIL_HOTKEY


def _nothing_charged(w):
    assert fugal_calls(w) == 0 and miner_calls(w) == [0]
    assert w.rows() == [] and wallet_settlements(w.sb) == {}
    assert w.sb.wallet_balance(CUSTOMER.ss58) == 5 * DOLLAR


async def test_a_hotkey_request_whose_miners_are_all_out_is_a_503_and_charges_nothing(hw):
    """Miners serve the model, none is usable right now (its circuit is open): transient."""
    for _ in range(3):  # HealthRegistry's failure threshold
        hw.gw.health.mark_failure("miner:w1:openai:" + W.MODEL)
    r = await signed(hw, CHAT, W.chat(**NAMED))
    assert r.status_code == 503, r.text
    assert r.headers["x-fugal-error-code"] == CODE_HOTKEY_NEEDS_MINER
    assert r.json()["error"]["type"] == "service_error"
    assert "try again" in r.json()["error"]["message"]
    _nothing_charged(hw)


async def test_a_hotkey_request_for_a_model_no_miner_serves_is_a_400(hw):
    r = await signed(hw, CHAT, W.chat(model=W.OTHER_MODEL, max_tokens=100))
    assert r.status_code == 400, r.text
    assert r.headers["x-fugal-error-code"] == CODE_HOTKEY_NO_MINER_MODEL
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert "try again" not in r.json()["error"]["message"].lower()
    _nothing_charged(hw)


async def test_a_hotkey_router_request_is_refused_before_the_router_runs(hw):
    before = len(hw.picker.calls)
    r = await signed(hw, CHAT, W.chat())
    assert r.status_code == 400, r.text
    assert r.headers["x-fugal-error-code"] == CODE_ROUTER_NOT_FOR_HOTKEY
    assert "try again" not in r.json()["error"]["message"].lower()
    assert len(hw.picker.calls) == before  # no router pass was spent on it
    _nothing_charged(hw)


def _two_miners(first_down: bool, second_down: bool):
    """Two fake miner workers, ``w1`` priced below ``w2`` so it is tried first; both below
    Fugal's cheapest route for the model, so an allowance may pay either (the
    cheapest-route guard; a dearer one: test_lock_serve.py)."""
    dearer = make_price_row("miner/fake/dearer/v1", 450_000, 3_600_000)
    ups = [
        miner_answering(chunks=list(W.ANSWER), connect_error="relay down" if down else None)
        for down in (first_down, second_down)
    ]
    return ups, {
        "w1": FakeMinerSupplier("w1", ups[0], product_id=W.MODEL),
        "w2": FakeMinerSupplier("w2", ups[1], product_id=W.MODEL, price=dearer),
    }


async def _ask(w, payer: str, body):
    if payer == "hotkey":
        return await signed(w, CHAT, body)
    return await w.post(CHAT, body)


def _payer_world(tmp_path, payer: str, more):
    env = HOTKEY_ENV if payer == "hotkey" else STAKE_ENV
    w = build_credit_world(tmp_path, env, more_suppliers=more)
    w.sb.set_wallet_credit(CUSTOMER.ss58, 5 * DOLLAR)
    w.sb.set_usage(W.USER, 20, 0)
    w.sb.set_credit(W.USER, 5 * DOLLAR)
    w.sb.set_allowance(W.USER, DOLLAR)
    return w


@pytest.mark.parametrize("payer", ["stake", "hotkey"])
async def test_failover_after_a_miner_fails_stays_on_miners(tmp_path, payer, request_lines):
    ups, more = _two_miners(first_down=True, second_down=False)
    w = _payer_world(tmp_path, payer, more)
    try:
        r = await _ask(w, payer, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "w2"
        assert [u.calls for u in ups] == [1, 1] and fugal_calls(w) == 0
        assert request_lines()[-1]["fallbacks"] == ["miner:w1:openai:" + W.MODEL]
    finally:
        await w.aclose()


@pytest.mark.parametrize("payer", ["stake", "hotkey"])
async def test_when_every_miner_fails_no_fugal_route_is_tried(tmp_path, payer):
    ups, more = _two_miners(first_down=True, second_down=True)
    w = _payer_world(tmp_path, payer, more)
    try:
        r = await _ask(w, payer, W.chat(**NAMED))
        assert r.status_code != 200
        assert [u.calls for u in ups] == [1, 1] and fugal_calls(w) == 0
        assert w.settlements() == {} and wallet_settlements(w.sb) == {}
    finally:
        await w.aclose()


async def test_a_paid_card_request_keeps_every_route(tmp_path, monkeypatch, request_lines):
    """Card credit, with the allowance feature on and an allowance left at 0: the plan
    holds the miner and Fugal's routes, as without the rails."""
    w = build_credit_world(tmp_path, STAKE_ENV, miners=1)
    try:
        w.sb.set_usage(W.USER, 20, 0)
        w.sb.set_credit(W.USER, 5 * DOLLAR)
        seen = plans(monkeypatch)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 200, r.text
        (plan,) = seen
        assert plan.pay_tier is PayTier.PAID
        classes = {x.cls for x in plan.routes}
        assert SupplierClass.MINER in classes and len(classes) > 1
        line = request_lines()[-1]
        assert "rail" not in line and "stake_skipped" not in line
    finally:
        await w.aclose()


# --------------------------------------------------------------------- defaults: unchanged

VOLATILE = {"id", "request_id", "journal_id", "created", "created_at", "route_ref"}
JUST_BEFORE_MIDNIGHT = 1_766_188_799.0  # 2025-12-19 23:59:59 UTC


def _stable(value):
    if isinstance(value, dict):
        return {
            k: _stable(v) for k, v in value.items() if k not in VOLATILE and not k.endswith("_ms")
        }
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


ROW_FIELDS = (
    "state",
    "pay_tier",
    "route_id",
    "supplier_class",
    "input_tokens",
    "output_tokens",
    "cost_micro",
    "bill_micro",
    "collected_micro",
    "miner_earn_pico",
)


def _shown(r) -> object:
    """A response with what differs between runs removed: a stream's frames, else JSON."""
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        frames = [d for _e, d in parse_frames(r.content)]
        return _stable([d if d == "[DONE]" else json.loads(d) for d in frames])
    return _stable(r.json())


async def _run_defaults(tmp_path, *, baseline: bool) -> list:
    """The same requests in a fresh gateway with every credit feature off (the default and
    production today) and a miner route present. ``baseline``: the gateway before the v8
    serving changes: no rail, ``Hold.stake_ok`` neutralised (always True, never assigned),
    and (G2) no pool switches applied, no cheapest-route guard, no midnight window, no
    allowance-only holds. The current gateway runs with its wall clock inside the midnight
    window, which must change nothing while the stake tier is off. (This build against
    itself with the new pieces neutralised; the comparison with the real base build is
    ``test_defaults_unchanged.py``.)"""
    with pytest.MonkeyPatch.context() as mp:
        if baseline:
            mp.setattr(
                answer_module,
                "miners_only_rail",
                lambda routes, *, pay_tier, **_: RailDecision(None, tuple(routes), pay_tier),
            )
            mp.setattr(Hold, "stake_ok", property(lambda self: True, lambda self, v: None))
            mp.setattr(answer_module, "drop_closed_miners", lambda gw, routes, payer: list(routes))
            mp.setattr(answer_module, "cheapest_route_guard", lambda *a: None)
            mp.setattr(answer_module, "in_stake_cutoff", lambda *a: False)
            mp.setattr(Hold, "allowance_only", property(lambda self: False, lambda self, v: None))
        out = []
        worlds = []
        try:
            more = {"w1": FakeMinerSupplier("w1", miner_answering(), product_id=W.MODEL)}
            w = W.build_world(tmp_path / "a", more_suppliers=more)
            worlds.append(w)
            if not baseline:
                w.gw.wall_clock = lambda: JUST_BEFORE_MIDNIGHT
            w.sb.set_allowance(W.USER, DOLLAR)  # ignored: the feature is off
            seen = plans(mp)
            out.append(await w.post(CHAT, W.chat()))  # free (the router)
            out.append(await w.post(CHAT, W.chat(**NAMED)))  # named, no credit: 402
            w.paid(credit_micro=5 * DOLLAR)
            w.paid(W.KEY_USER, credit_micro=5 * DOLLAR)
            key = {"authorization": "Bearer " + W.API_KEY}
            for body in (W.chat(), W.chat(**NAMED), W.chat(model=W.OTHER_MODEL, max_tokens=50)):
                out.append(await w.post(CHAT, body))
                out.append(await w.post(CHAT, body, headers=key))
            out.append(await w.post("/v1/messages", W.messages(model=W.MODEL)))
            out.append(await w.post(CHAT, W.chat(**NAMED, stream=True)))  # streamed
            out.append(await w.post(CHAT, W.chat(stream=True)))
            responses_body = {"model": W.MODEL, "input": W.PROMPT, "max_output_tokens": 100}
            out.append(await w.post("/v1/responses", responses_body))
            # No free room (the free-to-paid conversion in ``admit``): the platform's month
            # is one microdollar under its free ceiling, so the reading allows a free answer
            # and the admission, adding this request's estimate, does not.
            w2 = W.build_world(tmp_path / "b", more_suppliers=more)
            worlds.append(w2)
            if not baseline:
                w2.gw.wall_clock = lambda: JUST_BEFORE_MIDNIGHT
            w2.sb.set_usage("00000000-0000-4000-8000-0000000000ff", 1, 50 * DOLLAR - 1)
            w2.sb.set_credit(W.USER, 5 * DOLLAR)
            w2.sb.set_allowance(W.USER, DOLLAR)
            out.append(await w2.post(CHAT, W.chat()))
            responses = [
                (
                    r.status_code,
                    {k: v for k, v in r.headers.items() if k.startswith("x-fugal")},
                    _shown(r),
                )
                for r in out
            ]
            planned = [
                (p.pay_tier, [x.route_id for x in p.routes], p.max_tokens, p.hold.reserved_pico)
                for p in seen
            ]
            rows = [tuple(row[f] for f in ROW_FIELDS) for x in worlds for row in x.rows()]
            return [
                responses,
                planned,
                rows,
                w.sb.balance(W.USER),
                w.sb.balance(W.KEY_USER),
                w.sb.stake_remaining(W.USER),
                w2.sb.balance(W.USER),
            ]
        finally:
            for x in worlds:
                await x.aclose()


async def test_with_every_credit_feature_off_answers_are_unchanged(tmp_path, request_lines):
    (tmp_path / "now").mkdir()
    (tmp_path / "before").mkdir()
    for side in ("now", "before"):
        for sub in ("a", "b"):
            (tmp_path / side / sub).mkdir()
    now = await _run_defaults(tmp_path / "now", baseline=False)
    lines_now = request_lines()
    before = await _run_defaults(tmp_path / "before", baseline=True)
    lines_before = request_lines()[len(lines_now) :]
    assert json.dumps(now, default=str, sort_keys=True) == json.dumps(
        before, default=str, sort_keys=True
    )
    # The request log lines carry the same fields (no rail, no skipped stake tier).
    assert [sorted(x) for x in lines_now] == [sorted(x) for x in lines_before]
    assert not any("rail" in x or "stake_skipped" in x for x in lines_now)
    responses, planned, rows, balance, key_balance, stake, converted = now
    assert [r[0] for r in responses] == [200, 402] + [200] * 11
    # A miner route was in play (the paid named requests could use it) and the allowance
    # was never read for money.
    assert any(any(rid.startswith("miner:") for rid in p[1]) for p in planned)
    assert stake == DOLLAR and balance < 5 * DOLLAR and key_balance < 5 * DOLLAR and rows
    # The last request was admitted as free and converted: paid from credit.
    assert planned[-1][0] is PayTier.PAID and converted < 5 * DOLLAR
