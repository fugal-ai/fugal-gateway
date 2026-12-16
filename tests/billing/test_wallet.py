import pytest

from fugal_gateway.billing.allowance import MSG_LEDGER_UNAVAILABLE
from fugal_gateway.billing.supabase import LedgerError
from fugal_gateway.billing.wallet import MSG_NO_CREDIT, WalletBilling
from fugal_gateway.contracts.types import (
    AllowanceCode,
    Billing,
    PayTier,
    Principal,
    PrincipalKind,
    SettleRejected,
)
from fugal_gateway.credits import gamma
from fugal_gateway.credits.wallet_rpc import list_wallet_hotkeys
from tests.fakes.chain import FakeChain
from tests.fakes.supabase import SETTLE_WALLET, WALLET_ACCOUNTS, FakeSupabase

HK = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"  # a public dev address
SERVICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
ME = Principal(user_id=HK, kind=PrincipalKind.HOTKEY)


@pytest.fixture
def sb() -> FakeSupabase:
    return FakeSupabase()


@pytest.fixture
def billing(sb) -> WalletBilling:
    return WalletBilling(sb.client(), sb.config())


def test_is_a_billing(billing):
    b: Billing = billing
    assert b is billing


async def test_allowance_paid_when_credit(sb, billing):
    sb.set_wallet_credit(HK, 1)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.PAID and a.code is AllowanceCode.OK


@pytest.mark.parametrize("credit", [None, 0, -5])
async def test_no_free_tier(sb, billing, credit):
    if credit is not None:
        sb.set_wallet_credit(HK, credit)
    a = await billing.allowance(ME)
    assert not a.ok and a.pay_tier is None
    assert a.code is AllowanceCode.EXHAUSTED and a.message == MSG_NO_CREDIT


async def test_allowance_fails_closed(sb, billing):
    sb.set_wallet_credit(HK, 10_000_000)
    sb.fail(WALLET_ACCOUNTS, 503)
    a = await billing.allowance(ME)
    assert not a.ok and a.code is AllowanceCode.LEDGER_UNAVAILABLE
    assert a.message == MSG_LEDGER_UNAVAILABLE
    sb.heal()
    sb.timeout(WALLET_ACCOUNTS)
    assert (await billing.allowance(ME)).code is AllowanceCode.LEDGER_UNAVAILABLE


async def test_rejects_other_principal_kinds(billing):
    with pytest.raises(ValueError):
        await billing.allowance(Principal(user_id="uuid", kind=PrincipalKind.API_KEY))
    with pytest.raises(ValueError):
        await billing.settle(
            ref="r",
            principal=Principal(user_id="u", kind=PrincipalKind.SUPABASE),
            cost_micro=1,
            bill_micro=1,
            pay_tier=PayTier.PAID,
        )


async def test_settle_and_replay(sb, billing):
    sb.set_wallet_credit(HK, 1_000_000)
    bal = await billing.settle(
        ref="01J0REQ", principal=ME, cost_micro=200, bill_micro=300, pay_tier=PayTier.PAID
    )
    assert bal == 999_700
    call = sb.calls_to(SETTLE_WALLET)[0]
    assert call.body == {
        "p_ref": "gw:01J0REQ",
        "p_hotkey": HK,
        "p_cost_micro": 200,
        "p_bill_micro": 300,
    }
    again = await billing.settle(
        ref="01J0REQ", principal=ME, cost_micro=200, bill_micro=300, pay_tier=PayTier.PAID
    )
    assert again == 999_700 and sb.wallet_balance(HK) == 999_700


async def test_mismatched_replay_is_permanent(sb, billing):
    sb.set_wallet_credit(HK, 1_000_000)
    await billing.settle(ref="r1", principal=ME, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID)
    with pytest.raises(SettleRejected):
        await billing.settle(
            ref="r1", principal=ME, cost_micro=1, bill_micro=9, pay_tier=PayTier.PAID
        )


async def test_insufficient_balance_is_permanent(sb, billing):
    sb.set_wallet_credit(HK, 100)
    with pytest.raises(SettleRejected):
        await billing.settle(
            ref="r2", principal=ME, cost_micro=50, bill_micro=101, pay_tier=PayTier.PAID
        )
    assert sb.wallet_balance(HK) == 100


@pytest.mark.parametrize(
    "setup,code",
    [
        (lambda sb: sb.set_wallet_credit(HK, 100), "insufficient_credit"),
        (lambda sb: None, "no_account"),
    ],
)
async def test_settle_detail_codes_are_permanent(sb, billing, setup, code):
    setup(sb)
    with pytest.raises(SettleRejected) as ei:
        await billing.settle(
            ref="r9", principal=ME, cost_micro=1, bill_micro=101, pay_tier=PayTier.PAID
        )
    assert str(ei.value) == code
    assert isinstance(ei.value.__cause__, LedgerError) and ei.value.__cause__.detail == code


async def test_detail_code_is_permanent_whatever_the_status():
    import httpx

    from tests.fakes.supabase import FakeSupabase as _F

    sb = _F()

    def handler(request):
        return httpx.Response(500, json={"message": "x", "details": "insufficient_credit"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    billing = WalletBilling(client, sb.config())
    with pytest.raises(SettleRejected):
        await billing.settle(
            ref="r", principal=ME, cost_micro=1, bill_micro=1, pay_tier=PayTier.PAID
        )
    assert not (await billing.allowance(ME)).ok  # and the allowance path fails closed


@pytest.mark.parametrize("fail", ["503", "timeout"])
async def test_ledger_outage_on_settle_is_transient(sb, billing, fail):
    sb.set_wallet_credit(HK, 1_000)
    if fail == "timeout":
        sb.timeout(SETTLE_WALLET)
    else:
        sb.fail(SETTLE_WALLET, 503)
    with pytest.raises(LedgerError) as ei:
        await billing.settle(
            ref="r3", principal=ME, cost_micro=1, bill_micro=1, pay_tier=PayTier.PAID
        )
    assert not isinstance(ei.value, SettleRejected)
    assert sb.service_key not in str(ei.value)
    sb.heal()
    assert (
        await billing.settle(
            ref="r3", principal=ME, cost_micro=1, bill_micro=1, pay_tier=PayTier.PAID
        )
        == 999
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"pay_tier": PayTier.FREE},
        {"pay_tier": PayTier.STAKE},
        {"cost_micro": -1},
        {"bill_micro": 1.5},
        {"bill_micro": True},
        {"ref": ""},
    ],
)
async def test_settle_argument_checks(billing, kw):
    args = {
        "ref": "r",
        "principal": ME,
        "cost_micro": 1,
        "bill_micro": 1,
        "pay_tier": PayTier.PAID,
        **kw,
    }
    with pytest.raises(ValueError):
        await billing.settle(**args)


async def test_refresh_after_no_credit_serves_the_first_try(sb):
    chain = FakeChain(head=500)
    cfg = gamma.GammaConfig(netuid=70, service_hotkey=SERVICE, refresh_cooldown_s=0)
    sb_client = sb.client()
    reader = gamma.GammaReader(chain, WalletBilling(sb_client, sb.config()).rest, cfg)
    billing = WalletBilling(sb_client, sb.config(), refresh=reader.refresh_hotkey)
    assert not (await billing.allowance(ME)).ok  # nothing spent yet
    chain.set_gamma_spent(70, SERVICE, HK, 2 * gamma.UNITS_PER_GAMMA, block=500)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.PAID
    assert sb.wallet_balance(HK) == 2_000_000
    assert HK in await list_wallet_hotkeys(billing.rest)


async def test_failed_refresh_is_not_a_verdict(sb):
    async def broken(_hotkey):
        raise RuntimeError("chain down")

    billing = WalletBilling(sb.client(), sb.config(), refresh=broken)
    a = await billing.allowance(ME)
    assert not a.ok and a.code is AllowanceCode.EXHAUSTED


async def test_allowance_reports_the_wallet_balance_for_the_exposure_check(sb, billing):
    """Without its reading the exposure check would refuse every hotkey request (503
    ``not_configured``); with it, the worst case is reserved against the wallet."""
    from fugal_gateway.billing.allowance import LedgerAllowance

    sb.set_wallet_credit(HK, 1_234_567)
    a = await billing.allowance(ME)
    assert isinstance(a, LedgerAllowance) and a.pay_tier is PayTier.PAID
    assert a.readings.account.credit_micro == 1_234_567
    assert a.readings.stake_remaining_micro == 0 and a.readings.limits.daily_reqs == 0
    # A hotkey account's credit is gamma bought by burning alpha: always a purchaser.
    assert a.readings.account.purchased_ever is True
