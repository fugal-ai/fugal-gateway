"""The stake allowance through the real ASGI app: the stake tier (free, then stake, then
paid), a charge split between allowance and credit and settled once across failures,
``/v1/me``'s stake fields, and the wallet-link routes. Since tokenomics v8 the allowance
pays only subnet miners, for named models (``tests/app/test_miners_only_rails.py``), so
the stake-tier requests here name the model a fake miner serves."""

import httpx
import pytest

from tests.fakes.supabase import SETTLE_REQUEST, STAKE_STATE
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_credits_support import (
    COLD,
    COLD_TAKEN,
    HOTKEY_ENV,
    MINER_BILL_MICRO,
    MINER_COST_MICRO,
    OTHER_TOKEN,
    OTHER_USER,
    STAKE_ENV,
    SpySelector,
    build_credit_world,
)

CHAT = "/v1/chat/completions"
CHALLENGE = "/v1/wallet/link/challenge"
VERIFY = "/v1/wallet/link/verify"


NAMED = {"model": W.MODEL, "max_tokens": 100}  # served by the fake miner


@pytest.fixture
async def sw(tmp_path):
    w = build_credit_world(tmp_path, STAKE_ENV, miners=1)
    yield w
    await w.aclose()


def used_free(w, user=W.USER):
    w.sb.set_usage(user, 20, 0)


# --------------------------------------------------------------------------- the tier


async def test_order_is_free_then_stake_then_paid_and_only_free_avoids_miners(sw):
    spy = SpySelector(sw.gw.selector)
    sw.gw.selector = spy
    sw.sb.set_credit(W.USER, 5_000_000)
    sw.sb.set_allowance(W.USER, MINER_BILL_MICRO)  # exactly one miner answer's worth
    r1 = await sw.post(CHAT, W.chat())  # free answers left: free
    used_free(sw)
    r2 = await sw.post(CHAT, W.chat(**NAMED))  # free used up, allowance left: stake
    r3 = await sw.post(CHAT, W.chat(**NAMED))  # allowance spent: paid credit
    tiers = [sw.row(r.json()["fugal"]["request_id"])["pay_tier"] for r in (r1, r2, r3)]
    assert tiers == ["free", "stake", "paid"]
    assert [i.free_tier for i in spy.inputs] == [True, False, False]
    assert r2.json()["fugal"]["supplier"] == "w1"
    s2 = sw.settlements()["gw:" + r2.json()["fugal"]["request_id"]]
    assert (s2.tier, s2.stake_micro, s2.bill_micro) == ("stake", MINER_BILL_MICRO, 0)
    paid = sw.row(r3.json()["fugal"]["request_id"])["bill_micro"]
    assert sw.sb.balance(W.USER) == 5_000_000 - paid  # only the paid one
    assert sw.sb.stake_remaining(W.USER) == 0


async def test_an_api_key_spends_the_allowance_too(sw):
    used_free(sw, W.KEY_USER)
    sw.sb.set_allowance(W.KEY_USER, 1_000_000)
    r = await sw.post(CHAT, W.chat(**NAMED), headers={"authorization": "Bearer " + W.API_KEY})
    assert sw.row(r.json()["fugal"]["request_id"])["pay_tier"] == "stake"


async def test_with_the_feature_off_an_allowance_is_ignored(world):
    world.paid()
    world.sb.set_allowance(W.USER, 1_000_000)
    r = await world.post(CHAT, W.chat())
    assert world.row(r.json()["fugal"]["request_id"])["pay_tier"] == "paid"
    assert world.sb.stake_remaining(W.USER) == 1_000_000


class LoseReplyOnce:
    """Wraps the fake Supabase's handler so the next ``settle_request`` commits and then
    times out: a committed transaction whose reply was lost."""

    def __init__(self, inner):
        self.inner, self.armed = inner, True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        resp = self.inner(request)
        if self.armed and request.url.path == SETTLE_REQUEST and resp.status_code == 200:
            self.armed = False
            raise httpx.ReadTimeout("committed, reply lost", request=request)
        return resp


@pytest.mark.parametrize("failure", ["down", "reply_lost"])
async def test_a_split_charge_is_settled_once_across_a_failure_and_a_retry(tmp_path, failure):
    w = build_credit_world(tmp_path, STAKE_ENV, miners=1)
    try:
        used_free(w)
        w.sb.set_credit(W.USER, 5_000_000)
        w.sb.set_allowance(W.USER, 10)  # covers part of one answer
        if failure == "down":
            w.sb.fail(SETTLE_REQUEST, 503)
        else:
            transport = w.http._transport  # tests only: the fake's MockTransport
            transport.handler = LoseReplyOnce(transport.handler)
        r = await w.post(CHAT, W.chat(**NAMED))
        assert r.status_code == 200
        rid = r.json()["fugal"]["request_id"]
        assert r.json()["fugal"]["supplier"] == "w1"
        assert w.row(rid)["state"] == "usage_known"
        if failure == "down":
            assert w.settlements() == {}
            w.sb.heal()
        else:
            assert list(w.settlements()) == ["gw:" + rid]  # it did commit
        await w.gw.reconciler.run_once()
        await w.gw.reconciler.run_once()  # and again: still one effect
        assert w.row(rid)["state"] == "settled"
        assert list(w.settlements()) == ["gw:" + rid]
        s = w.settlements()["gw:" + rid]
        assert (s.tier, s.cost_micro, s.stake_micro, s.bill_micro) == (
            "stake",
            MINER_COST_MICRO,
            10,
            MINER_BILL_MICRO - 10,
        )
        assert w.sb.balance(W.USER) == 5_000_000 - (MINER_BILL_MICRO - 10)
        assert w.sb.stake_remaining(W.USER) == 0
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- /v1/me


async def test_me_keeps_its_shape_and_adds_the_allowance_when_on(sw, world):
    plain = await world.get("/v1/me", headers={"authorization": "Bearer " + W.TOKEN})
    assert_same_shape(plain.json(), load_fixture("me"), "me")
    assert "stake_allowance" not in plain.json()

    sw.sb.set_allowance(W.USER, 500_000, spent_micro=125_000)
    r = await sw.get("/v1/me", headers={"authorization": "Bearer " + W.TOKEN})
    body = r.json()
    allowance = body.pop("stake_allowance")
    assert_same_shape(body, load_fixture("me"), "me")  # additive: the rest is unchanged
    assert allowance == {
        "day": sw.sb.today.isoformat(),
        "granted_usd": 0.5,
        "spent_usd": 0.125,
        "remaining_usd": 0.375,
        "resets": "00:00 UTC",
    }
    # No grant today: zeros, not an error.
    r = await sw.get("/v1/me", headers={"authorization": "Bearer " + OTHER_TOKEN})
    assert r.json()["stake_allowance"]["granted_usd"] == 0.0


async def test_me_still_answers_when_the_allowance_cannot_be_read(sw):
    sw.sb.fail(STAKE_STATE, 503)
    r = await sw.get("/v1/me", headers={"authorization": "Bearer " + W.TOKEN})
    assert r.status_code == 200 and r.json()["stake_allowance"] is None
    assert r.json()["user_id"] == W.USER


# --------------------------------------------------------------------------- wallet link


async def _challenge(w, coldkey, token=W.TOKEN):
    return await w.post(
        CHALLENGE, {"coldkey": coldkey}, headers={"authorization": "Bearer " + token}
    )


async def _verify(w, coldkey, message, signature, token=W.TOKEN):
    return await w.post(
        VERIFY,
        {"coldkey": coldkey, "message": message, "signature": signature},
        headers={"authorization": "Bearer " + token},
    )


async def test_link_a_coldkey_and_refuse_a_replay(sw):
    r = await _challenge(sw, COLD.ss58)
    assert r.status_code == 200
    msg = r.json()["message"]
    assert COLD.ss58 in msg and W.USER in msg and "btcli wallet sign" in r.json()["btcli_command"]
    sig = COLD.sign(msg.encode())
    r = await _verify(sw, COLD.ss58, msg, sig)
    assert r.status_code == 200
    assert r.json() == {"linked": True, "coldkey": COLD.ss58, "user_id": W.USER}
    assert sw.sb.links[COLD.ss58][0] == W.USER
    again = await _verify(sw, COLD.ss58, msg, sig)
    assert again.status_code == 400 and again.headers["x-fugal-error-code"] == "replayed"
    assert set(again.json()["error"]) == {"message", "type"}


async def test_a_coldkey_linked_to_another_account_is_refused(sw):
    sw.sb.add_link(OTHER_USER, COLD_TAKEN.ss58)
    msg = (await _challenge(sw, COLD_TAKEN.ss58)).json()["message"]
    r = await _verify(sw, COLD_TAKEN.ss58, msg, COLD_TAKEN.sign(msg.encode()))
    assert r.status_code == 409 and r.headers["x-fugal-error-code"] == "coldkey_taken"
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert sw.sb.links[COLD_TAKEN.ss58][0] == OTHER_USER


async def test_link_refusals(sw):
    msg = (await _challenge(sw, COLD.ss58)).json()["message"]
    # Signed by a different key.
    r = await _verify(sw, COLD.ss58, msg, COLD_TAKEN.sign(msg.encode()))
    assert r.status_code == 400 and r.headers["x-fugal-error-code"] == "bad_signature"
    # A message issued to one account, presented by another.
    r = await _verify(sw, COLD.ss58, msg, COLD.sign(msg.encode()), token=OTHER_TOKEN)
    assert r.status_code == 403 and r.headers["x-fugal-error-code"] == "wrong_user"
    assert r.json()["error"]["type"] == "permission_error"
    # An edited message.
    edited = msg.replace("Nonce: ", "Nonce: X")[: len(msg)]
    r = await _verify(sw, COLD.ss58, edited, COLD.sign(edited.encode()))
    assert r.status_code == 400 and r.headers["x-fugal-error-code"] == "bad_challenge"
    # Not an address.
    r = await _challenge(sw, "not-an-address")
    assert r.status_code == 400 and r.headers["x-fugal-error-code"] == "bad_address"
    assert sw.sb.links == {}


async def test_link_needs_a_browser_session(sw):
    r = await sw.post(CHALLENGE, {"coldkey": COLD.ss58}, anonymous=True)
    assert r.status_code == 401 and r.headers["x-fugal-error-code"] == "sign_in"
    r = await sw.post(
        CHALLENGE, {"coldkey": COLD.ss58}, headers={"authorization": "Bearer " + W.API_KEY}
    )
    assert r.status_code == 403 and r.headers["x-fugal-error-code"] == "session_only"
    async with sw.client() as c:
        r = await c.post(
            CHALLENGE, content=b"not json", headers={"authorization": "Bearer " + W.TOKEN}
        )
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"


async def test_link_routes_exist_only_with_the_stake_allowance(tmp_path, world):
    r = await _challenge(world, COLD.ss58)
    assert r.status_code == 404 and r.json()["error"]["type"] == "not_found_error"
    w = build_credit_world(tmp_path, HOTKEY_ENV)  # hotkey requests on, stake off
    try:
        assert (await _challenge(w, COLD.ss58)).status_code == 404
    finally:
        await w.aclose()
