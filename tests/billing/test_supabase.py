import json

import httpx
import pytest

from fugal_gateway.billing.allowance import MSG_FREE_EXHAUSTED, MSG_LEDGER_UNAVAILABLE
from fugal_gateway.billing.supabase import (
    OPENROUTER_KEY_URL,
    LedgerError,
    SupabaseBilling,
    SupabaseConfig,
    openrouter_balance,
)
from fugal_gateway.contracts.money import MoneyError, usd_text_to_pico
from fugal_gateway.contracts.types import (
    Billing,
    PayTier,
    Principal,
    PrincipalKind,
    SettleRejected,
)
from tests.fakes.supabase import (
    ACCOUNT_STATE,
    API_KEYS,
    PLATFORM_SPEND,
    SETTLE_REQUEST,
    FakeSupabase,
)

UID = "00000000-0000-0000-0000-00000000a11c"
ME = Principal(user_id=UID, kind=PrincipalKind.SUPABASE)
KEYED = Principal(user_id=UID, kind=PrincipalKind.API_KEY, key_id="key-0001")
FIXTURES = __import__("pathlib").Path(__file__).parents[1] / "fixtures" / "web"


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def sb() -> FakeSupabase:
    s = FakeSupabase()
    s.set_credit(UID, 0)
    return s


@pytest.fixture
def clock() -> Clock:
    return Clock()


def limits(**kw) -> dict:
    base = {
        "free_daily_reqs": 10,
        "free_daily_pico": usd_text_to_pico("0.02"),
        "free_monthly_pico": usd_text_to_pico("50"),
    }
    base.update(kw)
    return base


@pytest.fixture
async def billing(sb, clock):
    async with sb.client() as client:
        yield SupabaseBilling(client, sb.config(**limits()), clock=clock)


# ------------------------------------------------------------------- config


def test_from_env_parses_dollars_as_integers():
    cfg = SupabaseConfig.from_env(
        {
            "FUGAL_SUPABASE_URL": "https://p.supabase.test/",
            "FUGAL_SUPABASE_ANON_KEY": "a",
            "FUGAL_SUPABASE_SERVICE_KEY": "s",
            "FUGAL_FREE_DAILY_REQS": "7",
            "FUGAL_FREE_DAILY_USD": "0.02",
            "FUGAL_FREE_MONTHLY_USD": "12.5",
            "FUGAL_PLATFORM_CACHE_S": "5",
        }
    )
    assert cfg.url == "https://p.supabase.test"
    assert cfg.free_daily_reqs == 7
    assert cfg.free_daily_pico == 20_000_000_000 and isinstance(cfg.free_daily_pico, int)
    assert cfg.free_monthly_pico == 12_500_000_000_000
    assert cfg.platform_cache_s == 5.0
    assert cfg.auth_enabled and cfg.ledger_enabled


def test_from_env_defaults_and_disabled():
    cfg = SupabaseConfig.from_env({})
    assert not cfg.auth_enabled and not cfg.ledger_enabled
    assert cfg.free_daily_reqs == 20
    assert cfg.free_daily_pico == usd_text_to_pico("0.05")
    assert cfg.free_monthly_pico == usd_text_to_pico("50")


def test_from_env_rejects_bad_dollars():
    with pytest.raises(MoneyError):
        SupabaseConfig.from_env({"FUGAL_FREE_DAILY_USD": "-1"})


def test_billing_needs_service_key():
    with pytest.raises(ValueError):
        SupabaseBilling(httpx.AsyncClient(), SupabaseConfig(url="https://x.test"))


async def test_satisfies_protocol(billing):
    b: Billing = billing  # structural; a type checker would flag a mismatch
    assert callable(b.allowance) and callable(b.settle)


# ------------------------------------------------------------------- allowance


async def test_free_then_paid(billing, sb):
    sb.set_credit(UID, 1_000_000)
    assert (await billing.allowance(ME)).pay_tier is PayTier.FREE
    sb.set_usage(UID, requests=10, cost_micro=100)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.PAID


async def test_free_exhausted_no_credit_denies(billing, sb):
    sb.set_usage(UID, requests=10, cost_micro=0)
    a = await billing.allowance(ME)
    assert not a.ok and a.message == MSG_FREE_EXHAUSTED


async def test_ledger_unreachable_denies(billing, sb):
    sb.set_credit(UID, 10_000_000)
    for inject in (lambda: sb.fail(ACCOUNT_STATE, 503), lambda: sb.timeout(ACCOUNT_STATE)):
        sb.heal()
        inject()
        a = await billing.allowance(ME)
        assert not a.ok and a.pay_tier is None and a.message == MSG_LEDGER_UNAVAILABLE


async def test_ledger_garbage_denies(sb, clock):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"credit_micro": 1.5, "requests_today": 0}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        b = SupabaseBilling(client, sb.config(), clock=clock)
        assert not (await b.allowance(ME)).ok


async def test_monthly_ceiling_closes_free_not_paid(billing, sb):
    other = "00000000-0000-0000-0000-0000000000ff"
    sb.set_credit(other, 0)
    sb.set_usage(other, requests=5000, cost_micro=50_000_000)  # strangers spent $50
    assert not (await billing.allowance(ME)).ok  # free closed, no credit
    sb.set_credit(UID, 1)
    a = await billing.allowance(ME)
    assert a.ok and a.pay_tier is PayTier.PAID


async def test_platform_unreachable_closes_free_only(billing, sb):
    sb.fail(PLATFORM_SPEND, 500)
    assert not (await billing.allowance(ME)).ok
    sb.set_credit(UID, 5)
    assert (await billing.allowance(ME)).pay_tier is PayTier.PAID


async def test_platform_cached(billing, sb, clock):
    await billing.allowance(ME)
    await billing.allowance(ME)
    assert len(sb.calls_to(PLATFORM_SPEND)) == 1
    clock.t += 61
    await billing.allowance(ME)
    assert len(sb.calls_to(PLATFORM_SPEND)) == 2


async def test_platform_not_read_when_ceiling_disabled(sb, clock):
    async with sb.client() as client:
        b = SupabaseBilling(client, sb.config(**limits(free_monthly_pico=0)), clock=clock)
        assert (await b.allowance(ME)).pay_tier is PayTier.FREE
    assert sb.calls_to(PLATFORM_SPEND) == []


# ------------------------------------------------------------------- settle


async def test_settle_paid_returns_balance(billing, sb):
    sb.set_credit(UID, 1_000_000)
    bal = await billing.settle(
        ref="01J0000000000000000000000A",
        principal=ME,
        cost_micro=700,
        bill_micro=980,
        pay_tier=PayTier.PAID,
    )
    assert bal == 999_020 and sb.balance(UID) == 999_020
    body = sb.calls_to(SETTLE_REQUEST)[0].body
    assert body == {
        "p_ref": "gw:01J0000000000000000000000A",  # gateway refs are namespaced
        "p_user": UID,
        "p_cost_micro": 700,
        "p_bill_micro": 980,
        "p_tier": "paid",
    }


async def test_settle_replay_charges_once(billing, sb):
    sb.set_credit(UID, 1_000_000)
    kw = dict(ref="R-1", principal=ME, cost_micro=100, bill_micro=140, pay_tier=PayTier.PAID)
    first = await billing.settle(**kw)
    second = await billing.settle(**kw)
    assert first == second == 999_860
    assert sb.balance(UID) == 999_860
    assert sb.usage[(UID, sb.today)] == [1, 100]  # usage counted once
    assert len(sb.calls_to(SETTLE_REQUEST)) == 2


async def test_settle_replay_reports_current_balance(billing, sb):
    sb.set_credit(UID, 1_000)
    await billing.settle(ref="A", principal=ME, cost_micro=1, bill_micro=100, pay_tier=PayTier.PAID)
    await billing.settle(ref="B", principal=ME, cost_micro=1, bill_micro=100, pay_tier=PayTier.PAID)
    replay = await billing.settle(
        ref="A", principal=ME, cost_micro=1, bill_micro=100, pay_tier=PayTier.PAID
    )
    assert replay == 800


async def test_settle_free_bills_nothing(billing, sb):
    sb.set_credit(UID, 500)
    bal = await billing.settle(
        ref="F", principal=ME, cost_micro=42, bill_micro=0, pay_tier=PayTier.FREE
    )
    assert bal == 500 and sb.usage[(UID, sb.today)] == [1, 42]


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_settle_raises_on_5xx(billing, sb, status):
    sb.set_credit(UID, 1_000)
    sb.fail(SETTLE_REQUEST, status)
    with pytest.raises(LedgerError) as ei:
        await billing.settle(
            ref="X", principal=ME, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
        )
    assert ei.value.status == status
    assert sb.balance(UID) == 1_000
    sb.heal()  # the journal's retry then lands exactly once
    assert (
        await billing.settle(
            ref="X", principal=ME, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
        )
        == 998
    )


async def test_settle_raises_on_timeout(billing, sb):
    sb.timeout(SETTLE_REQUEST)
    with pytest.raises(LedgerError):
        await billing.settle(
            ref="T", principal=ME, cost_micro=1, bill_micro=0, pay_tier=PayTier.FREE
        )


@pytest.mark.parametrize("status", [400, 409, 422])
async def test_settle_permanent_refusal_is_settle_rejected(billing, sb, status):
    """A mismatched replay (400) or a deleted account (409) cannot succeed on a retry."""
    sb.fail(SETTLE_REQUEST, status)
    with pytest.raises(SettleRejected):
        await billing.settle(
            ref="T", principal=ME, cost_micro=1, bill_micro=0, pay_tier=PayTier.FREE
        )


@pytest.mark.parametrize("status", [401, 404, 429, 500, 503])
async def test_settle_transient_failure_is_ledger_error(billing, sb, status):
    """Anything else, including a missing function (404), is retried, not given up on."""
    sb.fail(SETTLE_REQUEST, status)
    with pytest.raises(LedgerError):
        await billing.settle(
            ref="T", principal=ME, cost_micro=1, bill_micro=0, pay_tier=PayTier.FREE
        )


@pytest.mark.parametrize(
    "kw",
    [
        dict(cost_micro=-1, bill_micro=0, pay_tier=PayTier.PAID),
        dict(cost_micro=1.0, bill_micro=0, pay_tier=PayTier.PAID),
        dict(cost_micro=True, bill_micro=0, pay_tier=PayTier.PAID),
        dict(cost_micro=1, bill_micro=5, pay_tier=PayTier.FREE),
    ],
)
async def test_settle_rejects_bad_amounts(billing, sb, kw):
    with pytest.raises(ValueError):
        await billing.settle(ref="V", principal=ME, **kw)
    assert sb.calls_to(SETTLE_REQUEST) == []


async def test_settle_stake_is_phase3(billing):
    with pytest.raises(NotImplementedError):
        await billing.settle(
            ref="S", principal=ME, cost_micro=1, bill_micro=1, pay_tier=PayTier.STAKE
        )


# ------------------------------------------------------------------- account / health


def _shape(obj):
    if isinstance(obj, dict):
        return {k: _shape(v) for k, v in obj.items() if not k.startswith("_")}
    return type(obj).__name__


async def test_account_matches_me_fixture(billing, sb):
    sb.set_credit(UID, 4_250_000)
    sb.set_usage(UID, requests=3, cost_micro=1_236)
    me = await billing.account(ME)
    fixture = json.loads((FIXTURES / "me.json").read_text())
    assert _shape(me) == _shape(fixture)
    assert list(me) == [k for k in fixture if not k.startswith("_")]
    assert me["credit_usd"] == 4.25
    assert me["usage_today"] == {"requests": 3, "cost_usd": 0.001236}
    assert me["free_tier"] == {"requests_per_day": 10, "usd_per_day": 0.02, "requests_remaining": 7}


async def test_account_negative_balance(billing, sb):
    sb.set_credit(UID, -1_500)
    assert (await billing.account(ME))["credit_usd"] == -0.0015


async def test_account_raises_when_ledger_down(billing, sb):
    sb.fail(ACCOUNT_STATE, 503)
    with pytest.raises(LedgerError):
        await billing.account(ME)


async def test_touch_key_best_effort(billing, sb):
    kid = sb.add_api_key("sk-fugal-touch", UID)
    assert await billing.touch_key(KEYED) is True
    assert sb.keys[kid].last_used_at is not None
    sb.fail(API_KEYS, 503)
    assert await billing.touch_key(KEYED) is False
    assert await billing.touch_key(ME) is False  # no key id


async def test_budget_health(sb, clock):
    sb.set_usage(UID, requests=4, cost_micro=12_345)
    calls = []

    async def probe():
        calls.append(1)
        return usd_text_to_pico("12.5")

    async with sb.client() as client:
        b = SupabaseBilling(client, sb.config(**limits()), clock=clock, balance_probe=probe)
        h = await b.budget_health()
        await b.budget_health()
    assert h == {
        "free_monthly_usd": 50.0,
        "openrouter_balance_usd": 12.5,
        "free_spent_month_usd": 0.012345,
        "free_spent_today_usd": 0.012345,
        "metered_requests_today": 4,
    }
    assert len(calls) == 1  # cached


async def test_budget_health_unknowns(billing, sb):
    sb.fail(PLATFORM_SPEND, 503)
    assert await billing.budget_health() == {
        "free_monthly_usd": 50.0,
        "openrouter_balance_usd": None,
    }


# ------------------------------------------------------------------- openrouter probe


def _or_client(status: int, body: bytes) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == OPENROUTER_KEY_URL
        return httpx.Response(status, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_openrouter_balance_exact():
    body = b'{"data":{"label":"x","limit":25.5,"usage":10.123456789012345,"rate_limit":{}}}'
    async with _or_client(200, body) as c:
        assert await openrouter_balance(c, "or-key") == 15_376_543_210_987


async def test_openrouter_balance_unknowns():
    async with _or_client(200, b'{"data":{"limit":null,"usage":3}}') as c:
        assert await openrouter_balance(c, "or-key") is None
    async with _or_client(401, b"{}") as c:
        assert await openrouter_balance(c, "or-key") is None
    async with _or_client(200, b"{}") as c:
        assert await openrouter_balance(c, None) is None
    async with _or_client(200, b'{"data":{"limit":1,"usage":5}}') as c:
        assert await openrouter_balance(c, "or-key") == 0


def test_error_detail_keeps_only_a_code_token():
    from fugal_gateway.billing.supabase import _error_detail

    assert _error_detail(b'{"code":"22023","details":"insufficient_allowance"}') == (
        "insufficient_allowance"
    )
    # free text, other types and junk are dropped, so nothing from a response body leaks
    for body in (
        b'{"details":"User 123 has no credit left"}',
        b'{"details":null}',
        b'{"details":5}',
        b'{"message":"x"}',
        b"not json",
        b"[1,2]",
    ):
        assert _error_detail(body) is None


# ------------------------------------------------------------- purchased_ever


@pytest.mark.parametrize(
    ("column", "bought", "want"),
    [
        (True, True, True),  # bought credit by card
        (True, False, False),  # only ever the starter credit
        (False, True, None),  # a database before the column: unknown (counts as no buyer)
    ],
)
async def test_account_state_purchased_ever(sb, clock, column, bought, want):
    sb.purchased_column = column
    sb.purchased = {UID} if bought else set()
    sb.set_credit(UID, 1_000_000)
    sb.set_usage(UID, 20, 0)  # free allotment used: paid from credit
    async with sb.client() as client:
        b = SupabaseBilling(client, sb.config(**limits()), clock=clock)
        a = await b.allowance(ME)
    # The charge side is unchanged either way: credit above zero is the paid tier.
    assert a.ok and a.pay_tier is PayTier.PAID
    assert a.readings.account.purchased_ever is want
    assert a.readings.account.credit_micro == 1_000_000


@pytest.mark.parametrize("value", [None, "true", 1])
async def test_purchased_ever_is_true_only_for_a_json_true(sb, clock, value):
    sb.set_credit(UID, 1_000_000)

    async with sb.client() as client:
        b = SupabaseBilling(client, sb.config(**limits()), clock=clock)

        async def odd(*args, **kwargs):
            return [
                {
                    "credit_micro": 1_000_000,
                    "requests_today": 0,
                    "cost_micro_today": 0,
                    "purchased_ever": value,
                }
            ]

        b.rest.call = odd
        a = await b.allowance(ME)
    assert a.readings.account.purchased_ever is False


async def test_a_user_with_no_profile_never_pays(sb, clock):
    async with sb.client() as client:
        b = SupabaseBilling(client, sb.config(**limits()), clock=clock)
        a = await b.allowance(Principal(user_id="nobody", kind=PrincipalKind.SUPABASE))
    # Free tier at most (no credit to pay with); the purchase fact is unknown.
    assert a.pay_tier is PayTier.FREE and a.readings.account.credit_micro == 0
    assert a.readings.account.purchased_ever is None
