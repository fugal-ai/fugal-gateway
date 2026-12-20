"""The public gateway as ``cli.build_gateway`` assembles it from the environment, with the
credit features on, and with them off (where it must be the stage 1 gateway)."""

import json

import httpx
import pytest

from fugal_gateway import cli
from fugal_gateway.app import build_app
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.types import PrincipalKind
from fugal_gateway.credits.service_doc import validate_service_doc
from fugal_gateway.selection.parity import public_key_bytes
from tests.app import world as W
from tests.app.test_cli import Upstreams
from tests.app.test_credits_support import (
    CUSTOMER,
    GAMMA,
    HOTKEY_ENV,
    NETUID,
    SERVICE,
    STAKE_ENV,
    signed_headers,
    wallet_settlements,
)
from tests.fakes.chain import FakeChain
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY, FakeSupabase
from tests.selection.helpers import TRUSTED, TRUSTED_ID


@pytest.fixture(autouse=True)
def supplier_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", W.OPENROUTER_KEY)
    monkeypatch.setenv("CHEAPER_API_KEY", W.RESELLER_KEY)
    monkeypatch.setenv("HOST_API_KEY", W.RESELLER_KEY)
    monkeypatch.delenv("FUGAL_API_KEY", raising=False)


@pytest.fixture
def env(tmp_path):
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    (tmp_path / "parity").mkdir()
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_PARITY_DIR": str(tmp_path / "parity"),
        "FUGAL_GATEWAY_PARITY_KEYS": f"{TRUSTED_ID}={public_key_bytes(TRUSTED.public_key()).hex()}",
        "FUGAL_GATEWAY_RATE_LIMIT": "0",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
    }


class Built:
    def __init__(self, env, chain=None):
        self.sb, self.ups = FakeSupabase(), Upstreams()
        self.sb.add_user(W.TOKEN, W.USER)
        self.http = self.sb.client()
        self.gw = cli.build_gateway(
            GatewayConfig.from_env(env),
            env,
            picker=W.PricedPicker(always=W.ENTRY),
            http=self.http,
            supplier_transport=self.ups.transport(),
            chain=chain,
        )
        self.app = build_app(self.gw, run_jobs=False)

    async def request(self, method, path, raw=b"", headers=None):
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            r = await c.request(method, path, content=raw, headers=headers or {})
        assert await self.gw.drain(5.0)
        return r

    async def aclose(self):
        await self.gw.aclose()
        await self.http.aclose()


async def test_with_every_credit_feature_on_the_gateway_takes_hotkeys_and_stake(env):
    chain = FakeChain()
    b = Built({**env, **HOTKEY_ENV, **STAKE_ENV}, chain=chain)
    try:
        assert b.gw.credits is not None and b.gw.credits.refresher is not None
        # A customer who spent 1 gamma at the service hotkey, never seen before: the
        # first signed request reads the chain (no-credit path), is credited, is served.
        # This gateway has no miner supply, and since tokenomics v8 a hotkey request is
        # served by miners only: a router request is refused before the router runs (400,
        # retrying does not help) once the account is credited; nothing called or charged.
        chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, GAMMA)
        raw = json.dumps(W.chat()).encode()
        r = await b.request(
            "POST", "/v1/chat/completions", raw, signed_headers("/v1/chat/completions", raw)
        )
        assert r.status_code == 400, r.text
        assert r.headers["x-fugal-error-code"] == "router_not_for_hotkey"
        assert wallet_settlements(b.sb) == {}
        assert b.sb.wallet_balance(CUSTOMER.ss58) == 1_000_000

        # A signed-in user past the free tier, with an allowance: the stake tier pays
        # miners only, never a router pick (402 without credit) and, with no miner here,
        # no named model either; the allowance is untouched.
        b.sb.set_usage(W.USER, 20, 0)
        b.sb.set_allowance(W.USER, 1_000_000)
        auth = {"authorization": "Bearer " + W.TOKEN, "content-type": "application/json"}
        r = await b.request("POST", "/v1/chat/completions", raw, auth)
        assert r.status_code == 402
        assert r.headers["x-fugal-error-code"] == "allowance_not_for_router"
        named = json.dumps(W.chat(model=W.MODEL)).encode()
        r = await b.request("POST", "/v1/chat/completions", named, auth)
        assert r.status_code == 402
        assert r.headers["x-fugal-error-code"] == "allowance_needs_miner"
        assert b.sb.settlements == {} and b.ups.calls == 0
        me = (await b.request("GET", "/v1/me", headers=auth)).json()
        assert me["stake_allowance"]["remaining_usd"] == 1.0

        doc = (await b.request("GET", "/services.json")).json()
        assert validate_service_doc(doc) == []
    finally:
        await b.aclose()


async def test_with_every_credit_feature_off_the_gateway_is_the_stage_1_gateway(env):
    b = Built(env)
    try:
        assert b.gw.credits is None
        assert b.gw.billing.for_kind(PrincipalKind.HOTKEY) is None
        sb_billing = b.gw.billing.for_kind(PrincipalKind.SUPABASE)
        assert type(sb_billing).__name__ == "SupabaseBilling" and sb_billing.stake is False
        for path in ("/services.json", "/v1/wallet/balance"):
            r = await b.request("GET", path)
            assert r.status_code == 404 and r.json()["error"]["type"] == "not_found_error"
        r = await b.request("POST", "/v1/wallet/link/challenge", b"{}")
        assert r.status_code == 404
        # A hotkey-signed request is just a request without a credential.
        raw = json.dumps(W.chat()).encode()
        r = await b.request(
            "POST", "/v1/chat/completions", raw, signed_headers("/v1/chat/completions", raw)
        )
        assert r.status_code == 401 and r.json()["error"]["type"] == "authentication_error"
        assert "x-fugal-error-code" not in r.headers
        assert b.ups.calls == 0 and b.sb.calls_to("/rest/v1/wallet_accounts") == []
    finally:
        await b.aclose()
