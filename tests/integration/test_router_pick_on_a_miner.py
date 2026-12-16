"""Rule 3 of the owner's pricing (2026-11-28), end to end with a fixture parity record: a
router pick leaves its pinned call only for a route holding a passing, signed record for
that exact request, and (for a miner route) only when the miner's price is at or below the
entry's menu price on every rate and the relay path carries every setting of the entry's
pinned request. Served by the miner, the pick is charged at 0% over the miner's price under
the market settings, the earning is recorded, and what is collected covers it."""

from __future__ import annotations

from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PICO_PER_MICRO, PriceRow
from fugal_gateway.finalizer.artifact import effective_earn_pico
from fugal_gateway.selection.parity import public_key_bytes
from fugal_gateway.wire.common import route_ref
from tests.app import world as W
from tests.fakes.picker import DEFAULT_ENTRIES, FakeEntry
from tests.selection.helpers import TRUSTED, TRUSTED_ID, grant

from .world import build_loop

MARKET = {
    "FUGAL_PRICING_POLICY": "aggregator=market",
    "FUGAL_BILL_MARKUP_BP": "500",
    "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0",
}
# An entry of the same model WITHOUT a reasoning setting: the relay path carries all of it.
PLAIN = FakeEntry(
    "openai/gpt-6.1-sol@none",
    {
        "model": W.MODEL,
        "max_tokens": 32000,
        "provider": {"order": ["openai"], "allow_fallbacks": False},
    },
    0.0003,
    1500,
)


class Picker(W.PricedPicker):
    menu: dict[str, tuple[int, int]] = {}

    def entry_price(self, entry_id):
        hit = self.menu.get(entry_id)
        if hit is None:
            return super().entry_price(entry_id)
        return PriceRow(in_pico=hit[0], out_pico=hit[1], row_id=entry_id, sha256="ab" * 32)


def _env(tmp_path):
    parity = tmp_path / "parity"
    parity.mkdir()
    return parity, {
        "FUGAL_GATEWAY_PARITY_DIR": str(parity),
        "FUGAL_GATEWAY_PARITY_KEYS": f"{TRUSTED_ID}={public_key_bytes(TRUSTED.public_key()).hex()}",
        **MARKET,
    }


def _loop(tmp_path, entry_id, menu=None):
    parity, env = _env(tmp_path)
    picker = Picker(entries=(*DEFAULT_ENTRIES, PLAIN), always=entry_id)
    picker.menu = dict(menu or {PLAIN.id: (1_250_000, 10_000_000)})
    return parity, build_loop(tmp_path, env=env, picker=picker)


async def _granted(loop, parity):
    await loop.make_active()
    (route,) = loop.gw.miners.routes()
    loop.paid()
    pick = loop.gw.picker.pick("q", max_tokens=None, client_system=None)
    grant(parity, route, pick, upstream_host="api.openai.com")
    loop.gw.selector._parity.reload()
    return route, pick


async def test_a_router_pick_goes_to_a_miner_with_a_record_and_is_charged_at_0_percent(tmp_path):
    parity, loop = _loop(tmp_path, PLAIN.id)
    try:
        assert loop.gw.pricing == PricingConfig.from_env(MARKET)
        await loop.make_active()
        loop.paid()
        before = loop.relay_calls()
        pinned = await loop.ask("fugal/auto")  # no record yet: pinned
        assert pinned.json()["fugal"]["supplier"] == "openrouter"
        assert loop.relay_calls() == before
        route, _ = await _granted(loop, parity)

        answer = await loop.ask("fugal/auto")
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        assert meta["parity_record"] == "parity-0001" and meta["final_model"] == PLAIN.id
        assert loop.relay_calls() == before + 1
        row = loop.row(meta["request_id"])
        earn = row["miner_earn_pico"]
        assert row["state"] == "settled" and row["entry_id"] == PLAIN.id and earn > 0
        assert row["cost_pico"] == earn and row["bill_pico"] == earn  # 0% over the miner
        assert row["pricing_policy"] == "market" and meta["charge"] == meta["cost"]
        assert row["collected_micro"] * PICO_PER_MICRO >= effective_earn_pico(row) == earn
        assert route.price.in_pico <= 1_250_000  # at or below the menu price
    finally:
        await loop.aclose()


async def test_an_entry_with_a_reasoning_setting_stays_pinned_even_with_a_record(tmp_path):
    parity, loop = _loop(tmp_path, W.ENTRY)  # "@high": reasoning effort high
    try:
        route, pick = await _granted(loop, parity)
        assert loop.gw.selector.parity_record_for(pick, route) is not None
        why = loop.gw.selector.router_refusal(route, pick)
        assert why is not None and "cannot carry reasoning" in why
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "openrouter"
    finally:
        await loop.aclose()


async def test_a_miner_priced_above_the_menu_entry_is_refused_for_the_pick(tmp_path):
    # The menu price drifted below the catalog's (and so below the miner's row).
    parity, loop = _loop(tmp_path, PLAIN.id, menu={PLAIN.id: (100_000, 1_000_000)})
    try:
        route, pick = await _granted(loop, parity)
        why = loop.gw.selector.router_refusal(route, pick)
        assert why is not None and "above the entry's menu price" in why
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "openrouter"
    finally:
        await loop.aclose()


async def test_an_effort_pinned_entry_goes_to_a_miner_whose_provider_documents_the_effort(
    tmp_path, monkeypatch
):
    """Item 7: with the provider's documented reasoning values in the relay list, the
    "@high" entry carries, so a passing record moves it to the miner, and the provider
    receives its own field (``reasoning_effort: high``), not the menu's spelling."""
    import copy

    from . import world as LW

    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["reasoning"] = {
        "reasoning_effort": ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    }
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    parity, loop = _loop(tmp_path, W.ENTRY, menu={W.ENTRY: (1_250_000, 10_000_000)})
    try:
        route, pick = await _granted(loop, parity)
        assert pick.request_fields.get("reasoning") == {"effort": "high"}
        assert loop.gw.selector.router_refusal(route, pick) is None
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "miner", answer.text
        sent = loop.relay.upstreams["openai"].requests[-1].json
        assert sent["reasoning_effort"] == "high" and "reasoning" not in sent
    finally:
        await loop.aclose()


PARITY_TOKEN = "NOT-A-REAL-parity-call-token"


async def _parity_call(loop, body, token=PARITY_TOKEN, path="/v1/parity/chat/completions"):
    import httpx

    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    headers = {
        "authorization": "Bearer " + W.TOKEN,
        "x-fugal-providers": "miner",
        "x-test-all-suppliers": "1",
    }
    if token is not None:
        headers["x-fugal-parity-token"] = token
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        r = await c.post(path, json=body, headers=headers)
    assert await loop.gw.drain(10.0)
    return r


async def test_the_parity_path_sends_the_relay_exactly_what_a_router_pick_sends(
    tmp_path, monkeypatch
):
    """End to end on the real app: the "@high" entry (reasoning and an OpenRouter provider
    order) served as a router pick on the miner, then the same call through the operator
    parity path with the entry's pinned extra. The relay receives identical bodies."""
    import copy
    import hashlib

    from fugal_gateway.suppliers.carry import pick_extra

    from . import world as LW

    doc = copy.deepcopy(LW.UPSTREAMS_DOC)
    doc["upstreams"][0]["reasoning"] = {"reasoning_effort": ["low", "medium", "high"]}
    monkeypatch.setattr(LW, "UPSTREAMS_DOC", doc)
    parity, env = _env(tmp_path)
    env["FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256"] = hashlib.sha256(
        PARITY_TOKEN.encode()
    ).hexdigest()
    picker = Picker(entries=(*DEFAULT_ENTRIES, PLAIN), always=W.ENTRY)
    picker.menu = {W.ENTRY: (1_250_000, 10_000_000)}
    loop = build_loop(tmp_path, env=env, picker=picker)
    try:
        route, pick = await _granted(loop, parity)
        assert set(pick.request_fields) >= {"provider", "reasoning"}
        answer = await loop.ask("fugal/auto")
        assert answer.json()["fugal"]["supplier"] == "miner", answer.text
        upstream = loop.relay.upstreams["openai"]
        served = upstream.requests[-1].json
        body = {
            "model": route.product_id,
            "messages": served["messages"],
            "max_tokens": pick.request_fields["max_tokens"],
            "stream": False,
            "fugal_pinned": pick_extra(pick.request_fields),
        }
        if pick.temperature is not None:
            body["temperature"] = pick.temperature
        r = await _parity_call(loop, body)
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["route_ref"] == route_ref(route.route_id)
        assert upstream.requests[-1].json == served
        # Without the token, or on a gateway with none set: never open.
        assert (await _parity_call(loop, body, token="wrong")).status_code == 403
        assert (await _parity_call(loop, body, token=None)).status_code == 403
    finally:
        await loop.aclose()


async def test_the_parity_path_does_not_exist_without_a_token_and_buyers_cannot_pin(tmp_path):
    parity, loop = _loop(tmp_path, PLAIN.id)
    try:
        await loop.make_active()
        loop.paid()
        body = {
            "model": W.MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64,
            "fugal_pinned": {"provider": {"order": ["x"]}},
        }
        assert (await _parity_call(loop, body)).status_code == 404
        # On the buyer path the field is ignored: it never reaches a supplier.
        before = loop.relay.upstreams["openai"].calls
        r = await _parity_call(loop, body, token=None, path="/v1/chat/completions")
        assert r.status_code == 200, r.text
        if loop.relay.upstreams["openai"].calls > before:
            assert "provider" not in loop.relay.upstreams["openai"].requests[-1].json
    finally:
        await loop.aclose()


async def test_the_parity_paths_404_is_an_unknown_routes(tmp_path):
    parity, loop = _loop(tmp_path, PLAIN.id)
    try:
        body = {"model": W.MODEL, "messages": [{"role": "user", "content": "hi"}]}
        missing = await _parity_call(loop, body)
        unknown = await _parity_call(loop, body, path="/v1/no/such/path")
        assert missing.status_code == unknown.status_code == 404
        assert missing.content == unknown.content
    finally:
        await loop.aclose()


async def test_wrong_parity_tokens_are_rate_limited(tmp_path):
    import hashlib

    parity, env = _env(tmp_path)
    env["FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256"] = hashlib.sha256(
        PARITY_TOKEN.encode()
    ).hexdigest()
    env["FUGAL_GATEWAY_AUTH_FAILS_PER_MIN"] = "3"
    loop = build_loop(tmp_path, env=env, picker=Picker(entries=(*DEFAULT_ENTRIES, PLAIN)))
    try:
        body = {"model": W.MODEL, "messages": [{"role": "user", "content": "hi"}]}
        codes = [(await _parity_call(loop, body, token="wrong")).status_code for _ in range(4)]
        assert codes == [403, 403, 403, 429]
        # Even the right token waits out the window from that address.
        assert (await _parity_call(loop, body)).status_code == 429
    finally:
        await loop.aclose()


def test_a_parity_token_hash_not_in_the_documented_form_refuses_to_start():
    import hashlib

    import pytest

    from fugal_gateway.config import ConfigError, GatewayConfig

    good = hashlib.sha256(b"t").hexdigest()
    assert (
        GatewayConfig.from_env(
            {"FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256": good}
        ).parity_call_token_sha256
        == good
    )
    for bad in ("the-token-itself", good.upper(), good[:-1], good + "0", "g" * 64):
        with pytest.raises(ConfigError, match="sha256"):
            GatewayConfig.from_env({"FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256": bad})
