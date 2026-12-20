"""Hotkey-signed (btauth/1) requests through the real ASGI app: verified, answered,
billed once to the hotkey's gamma account; every way a signature can be wrong; the
on-demand gamma read after a no-credit answer; the service document and the balance
route. Since tokenomics v8 a hotkey request is served by subnet miners only
(``tests/app/test_miners_only_rails.py``), so the answered requests here name the model a
fake miner serves."""

import copy
import json

import pytest

from fugal_gateway.billing.wallet import MSG_NO_CREDIT
from fugal_gateway.config import GatewayConfig
from fugal_gateway.credits.service_doc import accepts_btauth_gamma, validate_service_doc
from tests.fakes.chain import FakeChain
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .helpers import chat_frames
from .test_credits_support import (
    CUSTOMER,
    GAMMA,
    HOTKEY_ENV,
    MINER_BILL_MICRO,
    MINER_COST_MICRO,
    NETUID,
    OLD_SERVICE,
    PUBLIC_URL,
    SERVICE,
    STRANGER,
    Clock,
    SpySelector,
    build_credit_world,
    send,
    signed,
    signed_headers,
    stale_ns,
    wallet_settlements,
)

CHAT = "/v1/chat/completions"
BILL_MICRO, COST_MICRO = MINER_BILL_MICRO, MINER_COST_MICRO  # what the fake miner bills


def named(**kw):
    """A chat body for the model the fake miner serves."""
    return W.chat(model=W.MODEL, max_tokens=100, **kw)


@pytest.fixture
async def hw(tmp_path):
    w = build_credit_world(tmp_path, HOTKEY_ENV, miners=1)
    yield w
    await w.aclose()


# --------------------------------------------------------------------------- happy path


@pytest.mark.parametrize("stream", [False, True])
async def test_a_signed_request_is_answered_and_the_hotkey_account_charged_once(hw, stream):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    r = await signed(hw, CHAT, named(stream=stream))
    assert r.status_code == 200
    if stream:
        frames = chat_frames(r.content)
        text = "".join(
            f["choices"][0]["delta"].get("content") or "" for f in frames if f.get("choices")
        )
        rid = frames[-1]["fugal"]["meta"]["request_id"]
    else:
        # The golden chat shape, for a named model: its meta has no router pick, so
        # ``p_solve`` and ``ranked`` are null and there is no ``route_ms`` (the router's
        # pick time); every other field, nested ones included, has the fixture's shape.
        golden = copy.deepcopy(load_fixture("chat_nonstream"))
        del golden["fugal"]["route_ms"]
        golden["fugal"]["p_solve"] = golden["fugal"]["ranked"] = None
        assert_same_shape(r.json(), golden, "chat")
        text = r.json()["choices"][0]["message"]["content"]
        rid = r.json()["fugal"]["request_id"]
    assert text == "".join(W.ANSWER)
    row = hw.row(rid)
    assert (row["state"], row["principal_kind"], row["principal_id"], row["pay_tier"]) == (
        "settled",
        "hotkey",
        CUSTOMER.ss58,
        "paid",
    )
    # Billed through WalletBilling, once, under the gateway ref; Supabase users untouched.
    assert wallet_settlements(hw.sb) == {"gw:" + rid: (CUSTOMER.ss58, COST_MICRO, BILL_MICRO)}
    assert hw.sb.wallet_balance(CUSTOMER.ss58) == 5_000_000 - BILL_MICRO
    assert hw.settlements() == {}
    # A replayed settlement (the reconciler running again) changes nothing.
    await hw.gw.reconciler.run_once()
    assert hw.sb.wallet_balance(CUSTOMER.ss58) == 5_000_000 - BILL_MICRO


async def test_a_signed_messages_request_works_the_same(hw):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    r = await signed(hw, "/v1/messages", W.messages(model=W.MODEL))
    assert r.status_code == 200
    assert r.json()["content"][0]["text"] == "".join(W.ANSWER)
    assert len(wallet_settlements(hw.sb)) == 1


async def test_a_hotkey_request_has_no_free_tier_and_may_reach_miner_routes(hw):
    spy = SpySelector(hw.gw.selector)
    hw.gw.selector = spy
    # Free answers left for nobody: a hotkey with credit is paid, never free.
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    assert (await signed(hw, CHAT, named())).status_code == 200
    # A Supabase user's first answer is free, and only that one is kept off miners.
    assert (await hw.post(CHAT, W.chat())).status_code == 200
    assert [i.free_tier for i in spy.inputs] == [False, True]


# --------------------------------------------------------------------------- refusals


async def _refused(w, r, code, status=401):
    assert r.status_code == status, r.text
    assert r.headers["x-fugal-error-code"] == code
    assert set(r.json()) == {"error"} and set(r.json()["error"]) == {"message", "type"}
    assert w.openrouter.calls == 0 and w.rows() == []
    assert wallet_settlements(w.sb) == {}


async def test_a_tampered_body_fails_the_signature(hw):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    raw = json.dumps(W.chat()).encode()
    headers = signed_headers(CHAT, raw)
    tampered = json.dumps(W.chat(prompt="something else")).encode()
    r = await send(hw, CHAT, tampered, headers)
    await _refused(hw, r, "btauth_bad_signature")
    assert r.json()["error"]["type"] == "authentication_error"


async def test_a_signature_made_by_another_key_fails(hw):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    raw = json.dumps(W.chat()).encode()
    headers = signed_headers(CHAT, raw)
    headers["X-Bittensor-Signature"] = signed_headers(CHAT, raw, signer=STRANGER)[
        "X-Bittensor-Signature"
    ]
    await _refused(hw, await send(hw, CHAT, raw, headers), "btauth_bad_signature")


async def test_a_signature_for_another_path_fails(hw):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    raw = json.dumps(W.chat()).encode()
    headers = signed_headers("/v1/messages", raw)
    await _refused(hw, await send(hw, CHAT, raw, headers), "btauth_bad_signature")


@pytest.mark.parametrize("age_s", [60.0, -60.0])
async def test_a_stale_or_future_nonce_is_refused(hw, age_s):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    r = await signed(hw, CHAT, W.chat(), nonce_ns=stale_ns(age_s))
    await _refused(hw, r, "btauth_stale")


async def test_a_replayed_request_is_refused_and_charged_once(hw):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    raw = json.dumps(named()).encode()
    headers = signed_headers(CHAT, raw)
    first = await send(hw, CHAT, raw, headers)
    assert first.status_code == 200
    again = await send(hw, CHAT, raw, headers)
    assert again.status_code == 401 and again.headers["x-fugal-error-code"] == "btauth_replayed"
    assert hw.extra["miners"][0].calls == 1 and len(wallet_settlements(hw.sb)) == 1
    assert hw.sb.wallet_balance(CUSTOMER.ss58) == 5_000_000 - BILL_MICRO


@pytest.mark.parametrize("receiver", ["other", "unbound", "old"])
async def test_a_request_not_addressed_to_this_gateway_is_refused(hw, receiver):
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    to = {"other": STRANGER.ss58, "unbound": "", "old": OLD_SERVICE.ss58}[receiver]
    r = await signed(hw, CHAT, W.chat(), receiver=to)
    await _refused(hw, r, "btauth_wrong_receiver")


async def test_malformed_headers_and_other_schemes_are_refused(hw):
    raw = json.dumps(W.chat()).encode()
    headers = signed_headers(CHAT, raw)
    headers["X-Bittensor-Crypto"] = "ed25519"
    await _refused(hw, await send(hw, CHAT, raw, headers), "btauth_malformed")
    headers = signed_headers(CHAT, raw)
    del headers["X-Bittensor-Nonce"]
    await _refused(hw, await send(hw, CHAT, raw, headers), "btauth_malformed")


async def test_an_oversized_signed_body_is_refused_before_verifying(hw):
    raw = b'{"model": "fugal/auto", "pad": "' + b"x" * (1024 * 1024) + b'"}'
    r = await send(hw, CHAT, raw, signed_headers(CHAT, raw))
    await _refused(hw, r, "body_too_large", status=400)


async def test_an_api_key_or_session_is_unaffected_by_btauth_headers(hw):
    raw = json.dumps(W.chat()).encode()
    junk = signed_headers(CHAT, b"not this body")
    r = await send(hw, CHAT, raw, {**junk, "x-api-key": W.API_KEY})
    assert r.status_code == 200
    assert hw.row(r.json()["fugal"]["request_id"])["principal_kind"] == "api_key"
    r = await send(hw, CHAT, raw, {**junk, "authorization": "Bearer " + W.TOKEN})
    assert r.status_code == 200
    assert hw.row(r.json()["fugal"]["request_id"])["principal_kind"] == "supabase"
    assert wallet_settlements(hw.sb) == {}


# --------------------------------------------------------------------------- credit


async def test_no_credit_then_a_gamma_spend_then_success(tmp_path):
    chain, clock = FakeChain(), Clock()
    w = build_credit_world(tmp_path, HOTKEY_ENV, chain=chain, clock=clock, miners=1)
    try:
        # 1. Never spent anything: one on-demand read, nothing to credit, 402.
        r = await signed(w, CHAT, named())
        assert r.status_code == 402 and r.json()["error"] == {
            "message": MSG_NO_CREDIT,
            "type": "insufficient_credit",
        }
        reads = [c for c in chain.calls if c[0] == "gamma_spent"]
        # Both publisher hotkeys (current and previous) are read, at one block.
        assert {c[2] for c in reads} == {SERVICE.ss58, OLD_SERVICE.ss58}
        assert w.openrouter.calls == 0 and w.rows() == []

        # 2. The customer spends 2 gamma on chain. Asking again at once: the per-hotkey
        #    cooldown holds the chain read back, so the spend is not seen yet.
        chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, 2 * GAMMA)
        chain.advance(3)
        r = await signed(w, CHAT, named())
        assert r.status_code == 402
        assert len([c for c in chain.calls if c[0] == "gamma_spent"]) == len(reads)

        # 3. After the cooldown the refusal path reads again, credits, and serves.
        clock.advance(11)
        r = await signed(w, CHAT, named())
        assert r.status_code == 200, r.text
        assert w.sb.gamma_total(NETUID, SERVICE.ss58, CUSTOMER.ss58)[0] == 2 * GAMMA
        assert w.sb.wallet_balance(CUSTOMER.ss58) == 2_000_000 - BILL_MICRO
        assert len(wallet_settlements(w.sb)) == 1
    finally:
        await w.aclose()


async def test_on_demand_reads_have_a_global_limit(tmp_path):
    chain = FakeChain()
    env = {**HOTKEY_ENV, "FUGAL_GATEWAY_GAMMA_REFRESH_PER_MIN": "1"}
    w = build_credit_world(tmp_path, env, chain=chain)
    try:
        assert (await signed(w, CHAT, W.chat())).status_code == 402
        assert (await signed(w, CHAT, W.chat(), signer=STRANGER)).status_code == 402
        rt = w.extra["rt"]
        assert (rt.refresher.calls, rt.refresher.limited) == (1, 1)
        assert {c[3] for c in chain.calls if c[0] == "gamma_spent"} == {CUSTOMER.ss58}
    finally:
        await w.aclose()


async def test_a_chain_outage_during_the_on_demand_read_is_a_plain_402(tmp_path):
    chain = FakeChain()
    chain.fail("finalized_head")
    w = build_credit_world(tmp_path, HOTKEY_ENV, chain=chain)
    try:
        r = await signed(w, CHAT, W.chat())
        assert r.status_code == 402 and w.sb.wallet_balance(CUSTOMER.ss58) is None
    finally:
        await w.aclose()


async def test_a_chain_reader_that_cannot_connect_is_a_plain_402(hw):
    # No chain was passed in, so the reader is one whose every read fails (as the real
    # reader's first connection does while the chain is down): the refusal is the ordinary
    # no-credit one.
    assert hw.extra["rt"].refresher is not None
    assert (await signed(hw, CHAT, W.chat())).status_code == 402
    hw.sb.set_wallet_credit(CUSTOMER.ss58, 1_000_000)  # the control job credited it meanwhile
    assert (await signed(hw, CHAT, named())).status_code == 200


async def test_the_wallet_ledger_down_is_a_503(hw):
    from tests.fakes.supabase import WALLET_ACCOUNTS

    hw.sb.fail(WALLET_ACCOUNTS, 503)
    r = await signed(hw, CHAT, W.chat())
    assert r.status_code == 503 and r.json()["error"]["type"] == "service_error"


# --------------------------------------------------------------------------- routes


async def test_the_balance_route_needs_a_signature_and_reports_the_account(tmp_path):
    chain = FakeChain()
    w = build_credit_world(tmp_path, HOTKEY_ENV, chain=chain)
    try:
        r = await w.get("/v1/wallet/balance")
        assert r.status_code == 401 and r.headers["x-fugal-error-code"] == "btauth_required"
        r = await w.get("/v1/wallet/balance", headers={"authorization": "Bearer " + W.TOKEN})
        assert r.status_code == 401 and r.headers["x-fugal-error-code"] == "btauth_required"

        # No account yet: one on-demand read happens, then the answer says so.
        r = await signed(w, "/v1/wallet/balance", method="GET")
        assert r.status_code == 200
        assert r.json() == {
            "hotkey": CUSTOMER.ss58,
            "service_hotkey": SERVICE.ss58,
            "account": False,
            "credit_micro": 0,
            "credit_usd": 0.0,
        }
        assert any(c[0] == "gamma_spent" for c in chain.calls)

        w.sb.set_wallet_credit(CUSTOMER.ss58, 1_234_567)
        r = await signed(w, "/v1/wallet/balance", method="GET")
        assert r.json()["account"] is True and r.json()["credit_micro"] == 1_234_567
        assert r.json()["credit_usd"] == 1.234567

        r = await signed(w, "/v1/wallet/balance", method="GET", nonce_ns=stale_ns(60))
        assert r.status_code == 401 and r.headers["x-fugal-error-code"] == "btauth_stale"
    finally:
        await w.aclose()


async def test_the_service_document_validates_and_is_open_to_any_origin(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, cors_origins=("https://fugalai.com",))
    w = build_credit_world(tmp_path, HOTKEY_ENV, config=cfg)
    try:
        for origin in (None, "https://fugalai.com", "https://wallet.example"):
            headers = {"origin": origin} if origin else {}
            async with w.client() as c:
                r = await c.get("/services.json", headers=headers)
            assert r.status_code == 200
            assert r.headers.get_list("access-control-allow-origin") == ["*"]
            doc = r.json()
            assert validate_service_doc(doc) == [] and accepts_btauth_gamma(doc)
        assert doc["publishers"] == [
            {"netuid": NETUID, "hotkey": SERVICE.ss58},
            {"netuid": NETUID, "hotkey": OLD_SERVICE.ss58},
        ]
        assert doc["services"][0] == {"type": "http", "endpoint": PUBLIC_URL + "/v1"}
        assert doc["payments"][0]["balance"] == PUBLIC_URL + "/v1/wallet/balance"
        async with w.client() as c:
            pre = await c.options(
                "/services.json",
                headers={
                    "origin": "https://wallet.example",
                    "access-control-request-method": "GET",
                },
            )
        assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == "*"
        # Every other path keeps the browser defences: no CORS for an unlisted origin.
        r = await w.get("/v1/models", headers={"origin": "https://wallet.example"})
        assert "access-control-allow-origin" not in r.headers
    finally:
        await w.aclose()
