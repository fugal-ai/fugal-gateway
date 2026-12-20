"""A web page on an allowed origin, against the whole application: it may send a
hotkey-signed request and the supply headers (the preflight allows them), and it can read
the gateway's own response headers (they are exposed)."""

import json

import pytest

from fugal_gateway.auth import btauth
from fugal_gateway.config import GatewayConfig

from . import world as W
from .test_credits_support import (
    CUSTOMER,
    HOTKEY_ENV,
    build_credit_world,
    signed_headers,
    stale_ns,
)

CHAT = "/v1/chat/completions"
SITE = "https://fugalai.com"


@pytest.fixture
async def site(tmp_path):
    # The model-fallback header exists only with FUGAL_GATEWAY_UNKNOWN_MODEL=auto (the old
    # default; refused by default since 2026-12-05).
    cfg = GatewayConfig(
        rate_limit_per_min=0, grace_s=0.3, cors_origins=(SITE,), unknown_model="auto"
    )
    # A hotkey is served by subnet miners only (tokenomics v8): one fake miner worker.
    w = build_credit_world(tmp_path, HOTKEY_ENV, config=cfg, miners=1)
    yield w
    await w.aclose()


def names(value: str) -> set[str]:
    return {h.strip().lower() for h in value.split(",")}


async def test_the_preflight_for_a_signed_request_with_a_supply_choice_passes(site):
    wanted = [h.lower() for h in btauth._HEADERS] + ["x-fugal-supply", "x-fugal-providers"]
    async with site.client() as c:
        pre = await c.options(
            CHAT,
            headers={
                "origin": SITE,
                "access-control-request-method": "POST",
                "access-control-request-headers": ", ".join([*wanted, "content-type"]),
            },
        )
        other = await c.options(
            CHAT,
            headers={
                "origin": "https://elsewhere.example",
                "access-control-request-method": "POST",
                "access-control-request-headers": ", ".join(wanted),
            },
        )
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == SITE
    # A browser sends the request only if every header it asked about is listed.
    assert set(wanted) | {"content-type"} <= names(pre.headers["access-control-allow-headers"])
    assert other.status_code == 403 and "access-control-allow-headers" not in other.headers
    assert site.openrouter.calls == 0  # a preflight reaches no handler


async def test_a_page_can_read_the_cost_the_request_id_and_the_model_fallback(site):
    site.sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    raw = json.dumps(W.chat(model=W.MODEL, max_tokens=100)).encode()
    headers = {**signed_headers(CHAT, raw), "origin": SITE, "x-fugal-supply": "all"}
    async with site.client() as c:
        r = await c.post(CHAT, content=raw, headers=headers)
    await site.settle()
    assert r.status_code == 200, r.text
    assert r.headers["access-control-allow-origin"] == SITE
    exposed = names(r.headers["access-control-expose-headers"])
    for name in ("x-fugal-cost-usd", "x-request-id", "x-fugal-model-fallback"):
        assert name in exposed, name
    for name in ("x-fugal-cost-usd", "x-request-id"):
        assert r.headers[name], name
    # The model fallback (a router pick, which a hotkey's miners-only rail does not reach):
    # a signed-in page asking for a model the gateway does not sell.
    raw = json.dumps(W.chat(model="not-a-model-we-sell")).encode()
    headers = {"authorization": "Bearer " + W.TOKEN, "origin": SITE}
    async with site.client() as c:
        r = await c.post(CHAT, content=raw, headers={**headers, "content-type": "application/json"})
    await site.settle()
    assert r.status_code == 200, r.text
    assert "x-fugal-model-fallback" in names(r.headers["access-control-expose-headers"])
    assert r.headers["x-fugal-model-fallback"] == "router"


async def test_a_page_can_read_why_a_signed_request_was_refused(site):
    raw = json.dumps(W.chat()).encode()
    headers = {**signed_headers(CHAT, raw, nonce_ns=stale_ns(60)), "origin": SITE}
    async with site.client() as c:
        r = await c.post(CHAT, content=raw, headers=headers)
    assert r.status_code == 401 and r.headers["x-fugal-error-code"] == "btauth_stale"
    assert "x-fugal-error-code" in names(r.headers["access-control-expose-headers"])
    assert r.headers["access-control-allow-origin"] == SITE
    # Another origin gets the same refusal and no permission to read any of it.
    async with site.client() as c:
        r = await c.post(CHAT, content=raw, headers={**headers, "origin": "https://x.example"})
    assert r.status_code == 401
    assert "access-control-allow-origin" not in r.headers
    assert "access-control-expose-headers" not in r.headers
