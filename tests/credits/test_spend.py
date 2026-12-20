"""PayTier.STAKE: the allowance decision and stake-tier settlement over the fake Supabase."""

import httpx
import pytest

from fugal_gateway.billing.allowance import StakeSettle, selection_free_tier
from fugal_gateway.billing.supabase import LedgerError, StakeDisabled, SupabaseBilling
from fugal_gateway.contracts.money import usd_text_to_pico
from fugal_gateway.contracts.types import PayTier, Principal, PrincipalKind, SettleRejected
from tests.fakes.supabase import SETTLE_REQUEST, STAKE_STATE, FakeSupabase

UID = "00000000-0000-0000-0000-0000000057a6"
ME = Principal(user_id=UID, kind=PrincipalKind.SUPABASE)
LIMITS = {
    "free_daily_reqs": 2,
    "free_daily_pico": usd_text_to_pico("0.02"),
    "free_monthly_pico": usd_text_to_pico("50"),
}


@pytest.fixture
def sb() -> FakeSupabase:
    s = FakeSupabase()
    s.set_credit(UID, 0)
    return s


def billing_on(client, sb) -> SupabaseBilling:
    return SupabaseBilling(client, sb.config(**LIMITS), stake=True)


@pytest.fixture
async def billing(sb):
    async with sb.client() as client:
        yield billing_on(client, sb)


async def settle(billing, ref, bill, cost=None, tier=PayTier.STAKE, flags=None):
    """A settlement as the settler makes it: the stake tier through ``settle_detail`` with
    explicit flags (an account that has bought credit unless ``flags`` says otherwise);
    returns the balance."""
    kw = dict(
        ref=ref,
        principal=ME,
        cost_micro=bill if cost is None else cost,
        bill_micro=bill,
        pay_tier=tier,
    )
    if tier is not PayTier.STAKE:
        return await billing.settle(**kw)
    out = await billing.settle_detail(**kw, stake=flags or StakeSettle())
    return out.balance_micro


async def test_a_stake_settlement_without_flags_is_refused_before_anything_is_sent(billing, sb):
    """Review of PR 88: never a default split. Through the frozen ``settle`` (which carries
    no flags) or ``settle_detail`` without them: ValueError (certainly not applied: the
    row stays unsettled), nothing sent, nothing charged."""
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    kw = dict(ref="nf", principal=ME, cost_micro=1, bill_micro=1, pay_tier=PayTier.STAKE)
    with pytest.raises(ValueError, match="StakeSettle"):
        await billing.settle(**kw)
    with pytest.raises(ValueError, match="StakeSettle"):
        await billing.settle_detail(**kw)
    assert not sb.calls_to(SETTLE_REQUEST) and sb.balance(UID) == 500_000


# ------------------------------------------------------------------- allowance order


async def test_free_first_even_with_stake_allowance(billing, sb):
    sb.set_allowance(UID, 500_000)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.FREE
    # Read all the same (once): the exposure check covers a stake-funded request with it,
    # and a free-tier caller asking for a named model is then paid from the allowance.
    assert len(sb.calls_to(STAKE_STATE)) == 1
    assert a.readings.stake_remaining_micro == 500_000


async def test_stake_after_free_before_paid(billing, sb):
    sb.set_usage(UID, requests=2, cost_micro=0)  # free requests used up
    sb.set_credit(UID, 5_000_000)
    sb.set_allowance(UID, 500_000)
    assert (await billing.allowance(ME)).pay_tier is PayTier.STAKE
    sb.set_allowance(UID, 500_000, spent_micro=500_000)  # allowance used up
    assert (await billing.allowance(ME)).pay_tier is PayTier.PAID


async def test_stake_without_credit_is_allowed(billing, sb):
    sb.set_usage(UID, requests=2, cost_micro=0)
    sb.set_allowance(UID, 1)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.STAKE


async def test_no_grant_today_falls_through(billing, sb):
    sb.set_usage(UID, requests=2, cost_micro=0)
    a = await billing.allowance(ME)
    assert not a.ok and a.pay_tier is None


async def test_unreadable_stake_ledger_skips_stake_but_paid_still_works(billing, sb):
    sb.set_usage(UID, requests=2, cost_micro=0)
    sb.set_allowance(UID, 500_000)
    sb.fail(STAKE_STATE, 503)
    sb.set_credit(UID, 10)
    assert (await billing.allowance(ME)).pay_tier is PayTier.PAID
    sb.set_credit(UID, 0)
    assert not (await billing.allowance(ME)).ok


async def test_pilot_off_never_reads_or_offers_stake(sb):
    sb.set_usage(UID, requests=2, cost_micro=0)
    sb.set_allowance(UID, 500_000)
    async with sb.client() as client:
        off = SupabaseBilling(client, sb.config(**LIMITS))
        assert not (await off.allowance(ME)).ok
        with pytest.raises(StakeDisabled):
            await settle(off, "r", 1)
    assert sb.calls_to(STAKE_STATE) == []


def test_stake_requests_may_use_miners_free_ones_may_not():
    assert selection_free_tier(PayTier.FREE) is True
    assert selection_free_tier(PayTier.STAKE) is False
    assert selection_free_tier(PayTier.PAID) is False


# ------------------------------------------------------------------- settlement


async def test_charge_inside_the_allowance(billing, sb):
    sb.set_allowance(UID, 500_000)
    sb.set_credit(UID, 1_000)
    bal = await settle(billing, "r1", 200_000, cost=150_000)
    assert bal == 1_000  # credit untouched
    assert sb.stake_remaining(UID) == 300_000
    row = sb.settlements["gw:r1"]
    assert (row.tier, row.stake_micro, row.bill_micro, row.cost_micro) == (
        "stake",
        200_000,
        0,
        150_000,
    )


async def test_charge_straddles_allowance_and_credit(billing, sb):
    sb.set_allowance(UID, 500_000, spent_micro=400_000)  # 100_000 left
    sb.set_credit(UID, 1_000_000)
    bal = await settle(billing, "r2", 250_000)
    assert sb.stake_remaining(UID) == 0
    assert bal == 850_000
    row = sb.settlements["gw:r2"]
    assert (row.tier, row.stake_micro, row.bill_micro) == ("stake", 100_000, 150_000)


async def test_straddle_with_some_credit_may_go_negative_like_paid(billing, sb):
    sb.set_allowance(UID, 100)
    sb.set_credit(UID, 1)
    assert await settle(billing, "r3", 300) == -199


async def test_straddle_with_no_credit_takes_the_balance_negative(billing, sb):
    """``settle_request`` never raises ``insufficient_credit`` (fugal-web PR #107): the
    paid part is applied anyway; what was collected is measured from the balance."""
    sb.set_allowance(UID, 100)
    sb.set_credit(UID, 0)
    await settle(billing, "r3b", 300)
    row = sb.settlements["gw:r3b"]
    assert (row.stake_micro, row.bill_micro) == (100, 200)
    assert sb.stake_remaining(UID) == 0 and sb.balance(UID) == -200


async def test_spend_order_across_free_stake_paid(billing, sb):
    sb.set_credit(UID, 1_000_000)
    sb.set_allowance(UID, 300_000)
    tiers = []
    for i, bill in enumerate([10, 10, 200_000, 200_000, 50_000]):
        a = await billing.allowance(ME)
        tiers.append(a.pay_tier)
        charged = 0 if a.pay_tier is PayTier.FREE else bill
        await settle(billing, f"o{i}", charged, cost=bill, tier=a.pay_tier)
    assert tiers == [PayTier.FREE, PayTier.FREE, PayTier.STAKE, PayTier.STAKE, PayTier.PAID]
    # 300_000 from the allowance, the rest of 400_000 + 50_000 from credit
    assert sb.stake_remaining(UID) == 0
    assert sb.balance(UID) == 1_000_000 - 100_000 - 50_000


async def test_zero_charge_stake_request(billing, sb):
    sb.set_allowance(UID, 10)
    await settle(billing, "z", 0)
    assert sb.settlements["gw:z"].stake_micro == 0 and sb.stake_remaining(UID) == 10


# ------------------------------------------------------------------- concurrency


async def test_allowance_used_up_by_a_concurrent_request_falls_back_to_paid(billing, sb):
    sb.set_usage(UID, requests=2, cost_micro=0)
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    assert (await billing.allowance(ME)).pay_tier is PayTier.STAKE
    sb.set_allowance(UID, 100_000, spent_micro=100_000)  # a concurrent request spent it all
    bal = await settle(billing, "c1", 40_000)
    assert bal == 460_000
    row = sb.settlements["gw:c1"]
    assert (row.tier, row.stake_micro, row.bill_micro) == ("stake", 0, 40_000)


async def test_allowance_partly_used_concurrently_moves_more_to_credit(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    sb.set_allowance(UID, 100_000, spent_micro=90_000)  # between check and settle
    await settle(billing, "c2", 40_000)
    row = sb.settlements["gw:c2"]
    assert (row.tier, row.stake_micro, row.bill_micro) == ("stake", 10_000, 30_000)


async def test_database_refuses_short_allowance_then_paid_fallback(sb):
    # The allowance shrinks AFTER the gateway read it and BEFORE settle_request runs.
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)

    def race(request: httpx.Request) -> httpx.Response:
        if request.url.path == SETTLE_REQUEST and not sb.calls_to(SETTLE_REQUEST):
            sb.set_allowance(UID, 100_000, spent_micro=95_000)
        return sb.handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(race)) as client:
        bal = await settle(billing_on(client, sb), "c3", 40_000)
    assert bal == 460_000
    bodies = [c.body for c in sb.calls_to(SETTLE_REQUEST)]
    assert [(b["p_stake_micro"], b["p_bill_micro"]) for b in bodies] == [(40_000, 0), (0, 40_000)]
    assert sb.stake_remaining(UID) == 5_000  # the refused stake part was not drawn


async def test_only_insufficient_allowance_triggers_the_fallback(sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    attempts = []

    def refuse(request: httpx.Request) -> httpx.Response:
        if request.url.path == SETTLE_REQUEST:
            attempts.append(1)
            body = b'{"code":"P0001","message":"x","details":"no_account"}'
            return httpx.Response(400, content=body)
        return sb.handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        with pytest.raises(SettleRejected):
            await settle(billing_on(client, sb), "c6", 40_000)
    assert len(attempts) == 1  # permanent at once: no paid fallback attempt


async def test_a_400_without_a_code_is_permanent_not_a_fallback(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.fail(SETTLE_REQUEST, 400)
    with pytest.raises(SettleRejected):
        await settle(billing, "c7", 40_000)
    assert len(sb.calls_to(SETTLE_REQUEST)) == 1


async def test_shortfall_with_no_credit_goes_to_credit_and_negative(billing, sb):
    sb.set_allowance(UID, 100_000, spent_micro=100_000)
    sb.set_credit(UID, 0)
    await settle(billing, "c4", 40_000)
    assert sb.settlements["gw:c4"].stake_micro == 0 and sb.balance(UID) == -40_000


async def test_database_refusal_with_no_credit_retries_on_credit(sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 0)

    def race(request: httpx.Request) -> httpx.Response:
        if request.url.path == SETTLE_REQUEST:
            sb.set_allowance(UID, 100_000, spent_micro=100_000)
        return sb.handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(race)) as client:
        await settle(billing_on(client, sb), "c5", 40_000)
    # insufficient_allowance, then the whole charge on credit, which goes negative
    assert sb.settlements["gw:c5"].stake_micro == 0 and sb.balance(UID) == -40_000


async def test_transient_failure_is_retried_and_charged_once(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    sb.fail(SETTLE_REQUEST, 503)
    with pytest.raises(LedgerError):
        await settle(billing, "t1", 150_000)
    sb.heal()
    await settle(billing, "t1", 150_000)
    row = sb.settlements["gw:t1"]
    assert (row.stake_micro, row.bill_micro) == (100_000, 50_000)
    assert sb.balance(UID) == 450_000


class Journal:
    """The contract's journal rules, in miniature: SettleRejected -> REJECTED (terminal);
    any other exception leaves the row USAGE_KNOWN for the reconciler; success -> SETTLED."""

    def __init__(self) -> None:
        self.state = "usage_known"

    async def settle(self, billing, ref, bill):
        if self.state != "usage_known":
            return
        try:
            await settle(billing, ref, bill)
        except SettleRejected:
            self.state = "rejected"
        except Exception:  # noqa: BLE001 - transient: retried later
            return
        else:
            self.state = "settled"


async def test_restart_after_a_lost_reply_settles_once_with_a_different_split(sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    journal = Journal()

    def lose_reply(request: httpx.Request) -> httpx.Response:
        resp = sb.handler(request)  # the database commits ...
        if request.url.path == SETTLE_REQUEST:
            raise httpx.ReadTimeout("reply lost", request=request)  # ... the reply is lost
        return resp

    async with httpx.AsyncClient(transport=httpx.MockTransport(lose_reply)) as client:
        await journal.settle(billing_on(client, sb), "lost", 150_000)
    assert journal.state == "usage_known"
    assert sb.stake_remaining(UID) == 0 and sb.balance(UID) == 450_000

    # The process restarts. The new instance reads the allowance left NOW (0, because
    # the lost settlement used it) and sends a different split with the same total.
    async with sb.client() as client:
        await journal.settle(billing_on(client, sb), "lost", 150_000)
    bodies = [c.body for c in sb.calls_to(SETTLE_REQUEST)]
    assert [(b["p_stake_micro"], b["p_bill_micro"]) for b in bodies] == [
        (100_000, 50_000),
        (0, 150_000),
    ]
    assert journal.state == "settled"  # not rejected
    assert len(sb.settlements) == 1 and sb.balance(UID) == 450_000  # charged once
    assert sb.stake_remaining(UID) == 0


async def test_replay_with_a_different_total_is_rejected(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 500_000)
    await settle(billing, "m1", 10_000)
    with pytest.raises(SettleRejected):
        await settle(billing, "m1", 20_000)


async def test_stake_state_unreadable_at_settle_is_transient(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.fail(STAKE_STATE, 503)
    with pytest.raises(LedgerError):
        await settle(billing, "t2", 10)
    assert sb.calls_to(SETTLE_REQUEST) == []


async def test_replay_is_idempotent(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.set_credit(UID, 10)
    await settle(billing, "i1", 30_000)
    await settle(billing, "i1", 30_000)
    assert sb.stake_remaining(UID) == 70_000 and len(sb.settlements) == 1


async def test_deleted_account_is_rejected(billing, sb):
    sb.set_allowance(UID, 100_000)
    sb.fail(SETTLE_REQUEST, 409)
    with pytest.raises(SettleRejected):
        await settle(billing, "d1", 10)
