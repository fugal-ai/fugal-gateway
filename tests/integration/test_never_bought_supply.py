"""An account that has never bought credit (or whose purchase is unknown) on the supply
the review named as untested (2026-12-05): a plan with a miner route, and the stake tier.

Its paid answers are reserved at their worst case with the full output budget sent
(``billing.exposure.never_purchased``), on every tier that pays, and a router answer without
``max_tokens`` is reserved at the pick's whole budget (32000 here), not the statistical bound
(10000) a buyer gets. Since 2026-12-13 (owner decision) such an account never reaches a miner
route: starter credit must not turn into miner emission; its named requests go to the other
suppliers."""

from __future__ import annotations

import pytest

from fugal_gateway import control
from fugal_gateway.billing.exposure import worst_case
from fugal_gateway.contracts.money import Usage
from fugal_gateway.handlers import run as run_module
from tests.app import world as W

from .test_credits_miners import GRANTS_ENV, Connects, grant_lock
from .world import MODEL, build_loop


@pytest.fixture
def connects(monkeypatch):
    seam = Connects()
    monkeypatch.setattr(control, "connect_chain", seam)
    return seam


def plans_seen(monkeypatch) -> list:
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append((self.plan, self.plan.hold.reserved_pico))
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


def full_budget_reservation(loop, plan) -> int:
    from fugal_gateway.billing.exposure import whole_micro

    usage = Usage(input_tokens=plan.reserved_input_tokens, output_tokens=plan.max_tokens)
    return whole_micro(worst_case(plan.routes, plan.retail, usage, loop.gw.pricing)[1])


@pytest.mark.parametrize("unknown", [False, True])
async def test_a_never_bought_account_is_kept_off_miner_routes_and_within_its_balance(
    tmp_path, connects, monkeypatch, unknown
):
    loop = build_loop(tmp_path)
    try:
        await loop.make_active()
        loop.paid(credit_micro=1_000_000)
        loop.sb.purchased_column = not unknown
        loop.sb.purchased = set()
        seen = plans_seen(monkeypatch)
        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] != "miner"
        assert answer.json()["model"] == MODEL
        ((plan, reserved),) = seen
        assert not any(r.cls.value == "miner" for r in plan.routes)
        assert reserved == full_budget_reservation(loop, plan) > 0
        row = loop.row(meta["request_id"])
        assert (row["state"], row["pay_tier"]) == ("settled", "paid")
        assert row["collected_micro"] == row["bill_micro"]
        assert loop.sb.balance(W.USER) >= 0

        # A router answer without max_tokens: its even share of the $1 (a quarter: a
        # starter may run 4 at once; review of 394b210), held in full at what it is sent.
        router = await loop.ask("fugal/auto")
        assert router.status_code == 200, router.text
        plan, reserved = seen[-1]
        assert 10_000 <= plan.max_tokens <= 32_000
        assert reserved == full_budget_reservation(loop, plan)
    finally:
        await loop.aclose()


async def test_a_never_bought_account_with_an_allowance_is_held_to_the_full_budget(
    tmp_path, connects, monkeypatch
):
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active()
        connects.chain = loop.chain
        await grant_lock(loop)
        loop.sb.set_usage(W.USER, 1000, 0)  # past the free tier
        loop.sb.set_credit(W.USER, 1_000_000)  # room beside the $0.50 allowance
        loop.sb.purchased = set()  # the starter credit only
        seen = plans_seen(monkeypatch)

        # Never bought: no miner, and since tokenomics v8 the allowance pays miners only.
        # The named model is paid from the (starter) credit at another supplier, held to
        # the full budget; the allowance is not touched.
        relayed = loop.relay_calls()
        stake_before = loop.sb.stake_remaining(W.USER)
        named = await loop.ask(MODEL)
        assert named.status_code == 200, named.text
        assert named.json()["fugal"]["supplier"] != "miner" and loop.relay_calls() == relayed
        plan, reserved = seen[-1]
        assert plan.pay_tier.value == "paid"
        assert reserved == full_budget_reservation(loop, plan) > 0
        assert loop.sb.stake_remaining(W.USER) == stake_before

        # The router never uses the allowance: paid from the (starter) credit, and held to
        # the never-bought account's full budget.
        router = await loop.ask("fugal/auto")
        assert router.status_code == 200, router.text
        plan, reserved = seen[-1]
        assert (plan.pay_tier.value, plan.max_tokens) == ("paid", 32_000)
        assert reserved == full_budget_reservation(loop, plan)
        statistical = Usage(input_tokens=plan.reserved_input_tokens, output_tokens=10_000)
        assert reserved > worst_case(plan.routes, plan.retail, statistical, loop.gw.pricing)[1]
    finally:
        await loop.aclose()


async def test_after_its_first_purchase_an_account_reaches_miner_routes(tmp_path, connects):
    loop = build_loop(tmp_path)
    try:
        await loop.make_active()
        loop.paid(credit_micro=1_000_000)
        loop.sb.purchased = set()
        first = await loop.ask(MODEL)
        assert first.status_code == 200 and first.json()["fugal"]["supplier"] != "miner"
        loop.sb.purchased = {W.USER}  # it buys credit
        second = await loop.ask(MODEL)
        assert second.status_code == 200, second.text
        assert second.json()["fugal"]["supplier"] == "miner"
    finally:
        await loop.aclose()
