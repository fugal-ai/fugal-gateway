"""``SupabaseBilling`` and the settle detail parameters: sent only with the setting on,
named exactly as lane A's ``settle_request`` takes them, and an older function that does
not take them leaves the row pending (retried), never rejected."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.supabase import LedgerError, SettleInfo, SupabaseBilling
from fugal_gateway.contracts.types import PayTier, Principal, PrincipalKind, SettleRejected
from tests.fakes.supabase import SETTLE_REQUEST, FakeSupabase

INFO = SettleInfo(
    key_id=None,
    model="openai/gpt-6.1-sol",
    supplier="OpenAI",
    supplier_class="maker",
    input_tokens=10,
    output_tokens=20,
)
WHO = Principal(user_id="uid-1", kind=PrincipalKind.SUPABASE)


@pytest.fixture
def sb():
    s = FakeSupabase()
    s.set_credit("uid-1", 1_000_000)
    return s


async def settle(sb, *, on: bool, ref="r1"):
    async with sb.client() as http:
        billing = SupabaseBilling(http, sb.config(), settle_detail=on)
        assert billing.takes_settle_info is on
        return await billing.settle_detail(
            ref=ref, principal=WHO, cost_micro=5, bill_micro=7, pay_tier=PayTier.PAID, info=INFO
        )


async def test_on_sends_exactly_the_six_named_parameters(sb):
    await settle(sb, on=True)
    (call,) = sb.calls_to(SETTLE_REQUEST)
    assert set(call.body) == {
        "p_ref",
        "p_user",
        "p_cost_micro",
        "p_bill_micro",
        "p_tier",
        "p_key_id",
        "p_model",
        "p_supplier",
        "p_supplier_class",
        "p_input_tokens",
        "p_output_tokens",
    }
    assert sb.details["gw:r1"]["p_supplier"] == "OpenAI"


async def test_off_sends_the_original_five_even_when_given_info(sb):
    await settle(sb, on=False)
    (call,) = sb.calls_to(SETTLE_REQUEST)
    assert set(call.body) == {"p_ref", "p_user", "p_cost_micro", "p_bill_micro", "p_tier"}


async def test_an_older_function_is_a_retry_not_a_rejection(sb):
    sb.settle_detail_params = False
    with pytest.raises(LedgerError) as e:
        await settle(sb, on=True)
    assert not isinstance(e.value, SettleRejected) and e.value.status == 404


async def test_a_key_that_is_no_longer_the_users_settles_without_it(sb):
    import dataclasses

    info = dataclasses.replace(INFO, key_id="key-gone")
    async with sb.client() as http:
        billing = SupabaseBilling(http, sb.config(), settle_detail=True)
        await billing.settle_detail(
            ref="r2", principal=WHO, cost_micro=5, bill_micro=7, pay_tier=PayTier.PAID, info=info
        )
    first, second = sb.calls_to(SETTLE_REQUEST)
    assert first.body["p_key_id"] == "key-gone" and second.body["p_key_id"] is None
    assert sb.settlements["gw:r2"].bill_micro == 7  # served, so billed all the same


async def test_the_stake_tier_carries_the_detail_too(sb):
    kid = sb.add_api_key("sk-fugal-stake-detail-key", "uid-1")
    sb.set_allowance("uid-1", 1_000_000)
    import dataclasses

    from fugal_gateway.billing.allowance import StakeSettle

    info = dataclasses.replace(INFO, key_id=kid)
    async with sb.client() as http:
        billing = SupabaseBilling(http, sb.config(), settle_detail=True, stake=True)
        await billing.settle_detail(
            ref="r3",
            principal=WHO,
            cost_micro=5,
            bill_micro=7,
            pay_tier=PayTier.STAKE,
            info=info,
            stake=StakeSettle(),
        )
    (call,) = sb.calls_to(SETTLE_REQUEST)
    assert call.body["p_tier"] == "stake" and call.body["p_key_id"] == kid
    assert sb.details["gw:r3"]["p_model"] == INFO.model


# --------------------------------------------------------------------------- /v1/me


async def me(sb, *, on: bool):
    from fugal_gateway.billing.supabase import SupabaseConfig

    sb.set_credit("uid-1", 4_250_000)
    sb.set_usage("uid-1", requests=3, cost_micro=1_236)  # our supplier cost
    sb.bills[("uid-1", sb.today)] = 1_298  # what the user was charged
    cfg = SupabaseConfig(**{**sb.config().__dict__, "free_daily_reqs": 10})
    async with sb.client() as http:
        return await SupabaseBilling(http, cfg, settle_detail=on).account(WHO)


async def test_me_with_settle_detail_reports_the_bill_never_our_cost(sb):
    import json
    import pathlib

    from tests.shape import assert_same_shape

    body = await me(sb, on=True)
    assert body["usage_today"] == {"requests": 3, "cost_usd": 0.001298, "bill_usd": 0.001298}
    fixture = json.loads(
        (pathlib.Path(__file__).parents[1] / "fixtures/web/me_billed.json").read_text()
    )
    assert_same_shape(body, fixture, "me with settle detail")
    assert 0.001236 not in body["usage_today"].values()


async def test_me_without_settle_detail_is_unchanged(sb):
    body = await me(sb, on=False)
    assert body["usage_today"] == {"requests": 3, "cost_usd": 0.001236}
    assert sb.calls_to("/rest/v1/rpc/account_bill_today") == []


async def test_me_when_the_bill_cannot_be_read_is_an_outage(sb):
    sb.fail("/rest/v1/rpc/account_bill_today", 500)
    with pytest.raises(LedgerError):
        await me(sb, on=True)
