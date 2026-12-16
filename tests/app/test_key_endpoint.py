"""``GET /v1/key`` (launch gate 11b, 2026-12-14): the caller's balance less what its running
requests hold, and the sending key's own name and monthly spend. Needs an API key; free.
Nothing reaches a network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from fugal_gateway.auth import Authenticator
from fugal_gateway.billing.allowance import FreeTierLimits, LedgerReadings
from fugal_gateway.billing.supabase import AccountState
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.types import PayTier
from tests.app import world as W
from tests.shape import assert_same_shape, load_fixture

KEY = "sk-fugal-CANARY-API-KEY-BALANCE-777"
THIS_MONTH = datetime.now(UTC).date().replace(day=1).isoformat()
LAST_MONTH = (datetime.now(UTC).date().replace(day=1) - timedelta(days=1)).replace(day=1)


def keyed_world(tmp_path, *, key_settings: bool = True) -> W.World:
    w = W.build_world(
        tmp_path,
        config=GatewayConfig(
            rate_limit_per_min=0,
            grace_s=0.3,
            journal_path=str(tmp_path / "journal.sqlite"),
            key_settings=key_settings,
            settle_detail=True,
        ),
    )
    w.gw.authenticator = Authenticator(w.http, w.sb.config(), key_settings=key_settings)
    w.sb.set_credit(W.KEY_USER, 5_000_000)  # $5.00
    return w


def bearer(key: str = KEY) -> dict[str, str]:
    return {"authorization": "Bearer " + key}


@pytest.fixture
async def world(tmp_path):
    w = keyed_world(tmp_path)
    yield w
    await w.aclose()


async def test_a_key_with_a_limit_reads_its_balance_and_monthly_spend(world):
    world.sb.add_api_key(
        KEY,
        W.KEY_USER,
        name="CI runner",
        spend_limit_micro=10_000_000,
        spent_micro=2_500_001,
        spent_month=THIS_MONTH,
    )
    r = await world.get("/v1/key", bearer())
    assert r.status_code == 200, r.text
    assert r.json() == {
        "balance_usd": 5.0,
        "key": {
            "name": "CI runner",
            "spent_this_month_usd": 2.500001,
            "monthly_limit_usd": 10.0,
            "remaining_usd": 7.499999,
        },
    }
    assert_same_shape(r.json(), load_fixture("key"), "key")
    # Free: no supplier was called, nothing was journalled or billed.
    assert world.openrouter.calls == world.cheaper.calls == 0
    assert world.rows() == [] and world.sb.settlements == {}


async def test_a_key_with_no_limit_has_null_limit_and_remaining(world):
    world.sb.add_api_key(KEY, W.KEY_USER, name="laptop", spent_micro=420, spent_month=THIS_MONTH)
    r = await world.get("/v1/key", bearer())
    assert r.status_code == 200, r.text
    assert r.json()["key"] == {
        "name": "laptop",
        "spent_this_month_usd": 0.00042,
        "monthly_limit_usd": None,
        "remaining_usd": None,
    }
    assert_same_shape(r.json(), load_fixture("key"), "key without a limit")


async def test_spend_from_last_month_does_not_count_and_remaining_never_goes_below_zero(world):
    other = "sk-fugal-CANARY-API-KEY-OVER-888"
    world.sb.add_api_key(
        KEY,
        W.KEY_USER,
        spend_limit_micro=1_000_000,
        spent_micro=9_000_000,
        spent_month=LAST_MONTH.isoformat(),
    )
    world.sb.add_api_key(
        other, W.KEY_USER, spend_limit_micro=1_000_000, spent_micro=1_200_000, spent_month=None
    )
    key = (await world.get("/v1/key", bearer())).json()["key"]
    assert (key["spent_this_month_usd"], key["remaining_usd"]) == (0.0, 1.0)
    # Past its limit (the last request admitted may overshoot): remaining is 0, not negative.
    key = (await world.get("/v1/key", bearer(other))).json()["key"]
    assert (key["spent_this_month_usd"], key["remaining_usd"]) == (1.2, 0.0)
    assert key["name"] == "Default"


async def test_what_running_requests_hold_comes_off_the_balance(world):
    world.sb.add_api_key(KEY, W.KEY_USER)
    ex = world.gw.exposure
    readings = LedgerReadings(
        account=AccountState(5_000_000, 0, 0),
        platform=None,
        limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
    )
    hold = ex.enter(W.KEY_USER, PayTier.PAID, readings=readings)
    ex.admit(
        hold,
        readings=readings,
        read_at=ex.now(),
        worst_cost_pico=1_000_000_000_000,
        worst_bill_pico=1_234_567_000_000,  # a running request reserves $1.234567
    )
    # An answer delivered whose settlement is not confirmed yet: $0.5 and one picodollar.
    ex.note_unsettled("req-unsettled", W.KEY_USER, 500_000_000_001, free=False)
    # Another account's hold is not this one's.
    ex.note_unsettled("req-other", W.USER, 3_000_000_000_000, free=False)

    r = await world.get("/v1/key", bearer())
    # 5 - 1.234567 - 0.500000000001, rounded DOWN to the microdollar.
    assert r.json()["balance_usd"] == 3.265432
    hold.release()
    ex.settled("req-unsettled")
    world.sb.set_credit(W.KEY_USER, 4_499_999)  # the ledger now has the settled answer
    r = await world.get("/v1/key", bearer())
    assert r.json()["balance_usd"] == 4.499999


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer sk-fugal-CANARY-NOT-A-REAL-KEY-999"},
        {"x-api-key": "sk-fugal-CANARY-NOT-A-REAL-KEY-999"},
        {"authorization": "Bearer " + W.TOKEN},  # a site session is not a key
    ],
)
async def test_without_a_valid_key_the_answer_is_the_keyed_endpoints_401(world, headers):
    world.sb.add_api_key(KEY, W.KEY_USER)
    r = await world.get("/v1/key", headers)
    assert r.status_code == 401
    assert r.json()["error"]["type"] == "authentication_error"
    # The same 401 a keyed endpoint gives (status, type, shape) for the same credential.
    if "authorization" not in headers or W.TOKEN not in headers["authorization"]:
        async with world.client() as c:
            chat = await c.post("/v1/chat/completions", json=W.chat(), headers=headers)
        assert chat.status_code == 401
        assert chat.json()["error"].keys() == r.json()["error"].keys()
        assert chat.json()["error"]["type"] == r.json()["error"]["type"]


async def test_a_key_revoked_since_its_verdict_was_cached_is_refused(world):
    kid = world.sb.add_api_key(KEY, W.KEY_USER)
    assert (await world.get("/v1/key", bearer())).status_code == 200
    world.sb.revoke_key(kid)  # the verdict is still cached; the fresh read finds no key
    r = await world.get("/v1/key", bearer())
    assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"


async def test_a_ledger_outage_is_a_503_never_a_made_up_balance(world):
    world.sb.add_api_key(KEY, W.KEY_USER)
    assert (await world.get("/v1/key", bearer())).status_code == 200  # cache the verdict
    world.sb.fail_all(500)
    r = await world.get("/v1/key", bearer())
    assert r.status_code == 503 and "balance_usd" not in r.text


async def test_with_key_settings_off_the_endpoint_says_so(tmp_path):
    w = keyed_world(tmp_path, key_settings=False)
    w.sb.add_api_key(KEY, W.KEY_USER)
    try:
        r = await w.get("/v1/key", bearer())
        assert r.status_code == 503
        assert r.json()["error"]["type"] == "not_configured"
    finally:
        await w.aclose()
