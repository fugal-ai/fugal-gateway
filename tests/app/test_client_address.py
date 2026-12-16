"""The caller's address behind a reverse proxy, and the per-address limits ahead of
authentication that protect the auth backend from made-up credentials."""

from __future__ import annotations

import httpx
import pytest
from starlette.requests import Request

from fugal_gateway.auth import Authenticator
from fugal_gateway.config import DEFAULT_TRUSTED_PROXIES, ConfigError, GatewayConfig
from fugal_gateway.handlers.limits import RateLimiter, TrustedProxies, client_ip
from tests.fakes.supabase import AUTH_USER

from . import world as W

BRIDGE = ("172.18.0.2", 41000)  # Caddy in a container, reaching the host over the bridge


def request(peer: str, xff: list[str] | None = None) -> Request:
    headers = [(b"x-forwarded-for", v.encode()) for v in (xff or [])]
    return Request({"type": "http", "client": (peer, 1234), "headers": headers})


def test_forwarded_for_is_believed_only_from_a_trusted_proxy():
    loopback = TrustedProxies(DEFAULT_TRUSTED_PROXIES)
    assert client_ip(request("127.0.0.1", ["9.9.9.9"]), loopback) == "9.9.9.9"
    assert client_ip(request("::1", ["9.9.9.9"]), loopback) == "9.9.9.9"
    # The default trusts loopback only: a proxy on a bridge address is taken as the caller.
    assert client_ip(request("172.18.0.2", ["9.9.9.9"]), loopback) == "172.18.0.2"
    bridge = TrustedProxies(("127.0.0.0/8", "172.16.0.0/12"))
    assert client_ip(request("172.18.0.2", ["9.9.9.9"]), bridge) == "9.9.9.9"
    # Read from the right: a client's own forged entry cannot get past the proxy's.
    assert client_ip(request("172.18.0.2", ["6.6.6.6, 9.9.9.9"]), bridge) == "9.9.9.9"
    assert client_ip(request("172.18.0.2", ["6.6.6.6", "9.9.9.9, 172.17.0.1"]), bridge) == (
        "9.9.9.9"
    )
    # Nobody else's header is believed.
    assert client_ip(request("8.8.8.8", ["9.9.9.9"]), bridge) == "8.8.8.8"
    assert client_ip(request("172.18.0.2"), bridge) == "172.18.0.2"


def test_trusted_proxies_are_configurable_and_checked():
    assert GatewayConfig.from_env({}).trusted_proxies == DEFAULT_TRUSTED_PROXIES
    cfg = GatewayConfig.from_env({"FUGAL_GATEWAY_TRUSTED_PROXIES": "127.0.0.1, 172.18.0.0/16"})
    assert cfg.trusted_proxies == ("127.0.0.1/32", "172.18.0.0/16")
    with pytest.raises(ConfigError, match="TRUSTED_PROXIES"):
        GatewayConfig.from_env({"FUGAL_GATEWAY_TRUSTED_PROXIES": "caddy"})


async def test_behind_a_bridge_proxy_each_caller_gets_its_own_limit(tmp_path):
    cfg = GatewayConfig(
        rate_limit_per_min=0, grace_s=0.3, trusted_proxies=("127.0.0.0/8", "172.16.0.0/12")
    )
    world = W.build_world(tmp_path, config=cfg)
    transport = httpx.ASGITransport(app=world.app, client=BRIDGE)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            body = {"query": "q"}
            for _ in range(12):  # /v1/route allows 12 a minute per address
                r = await c.post("/v1/route", json=body, headers={"x-forwarded-for": "1.1.1.1"})
                assert r.status_code == 200
            r = await c.post("/v1/route", json=body, headers={"x-forwarded-for": "1.1.1.1"})
            assert r.status_code == 429
            # Another visitor through the same proxy is not affected.
            r = await c.post("/v1/route", json=body, headers={"x-forwarded-for": "2.2.2.2"})
            assert r.status_code == 200
    finally:
        await world.aclose()


async def test_made_up_credentials_from_one_address_stop_reaching_supabase(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, auth_fails_per_min=3)
    world = W.build_world(tmp_path, config=cfg)
    try:
        for i in range(3):
            r = await world.post(
                "/v1/chat/completions", W.chat(), {"authorization": f"Bearer made-up-{i}"}
            )
            assert r.status_code == 401
        assert len(world.sb.calls_to(AUTH_USER)) == 3
        r = await world.post("/v1/chat/completions", W.chat(), {"authorization": "Bearer x-9"})
        assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error"
        r = await world.get("/v1/me", {"authorization": "Bearer x-10"})
        assert r.status_code == 429
        assert len(world.sb.calls_to(AUTH_USER)) == 3  # Supabase was not asked again
        # No credential at all costs nothing and is not counted against the address.
        transport = httpx.ASGITransport(app=world.app, client=("10.0.0.7", 1))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            for _ in range(5):
                r = await c.post("/v1/chat/completions", json=W.chat())
                assert r.status_code == 401
            # ...and another address is served.
            r = await c.post(
                "/v1/chat/completions",
                json=W.chat(),
                headers={"authorization": "Bearer " + W.TOKEN},
            )
            assert r.status_code == 200
        await world.settle()
    finally:
        await world.aclose()


async def test_the_verdict_cache_evicts_the_least_recently_used_not_everything():
    from tests.fakes.supabase import FakeSupabase

    sb = FakeSupabase()
    sb.add_user(W.TOKEN, W.USER)
    async with sb.client() as http:
        auth = Authenticator(http, sb.config(), max_entries=3)
        assert await auth.resolve_principal(W.TOKEN) is not None
        for bad in ("bad-1", "bad-2"):
            assert await auth.resolve_principal(bad) is None
        assert await auth.resolve_principal(W.TOKEN) is not None  # a hit: now most recent
        assert await auth.resolve_principal("bad-3") is None  # evicts bad-1, not the user
        calls = len(sb.calls_to(AUTH_USER))
        assert await auth.resolve_principal(W.TOKEN) is not None
        assert len(sb.calls_to(AUTH_USER)) == calls  # still cached
        assert await auth.resolve_principal("bad-1") is None
        assert len(sb.calls_to(AUTH_USER)) == calls + 1  # bad-1 had been evicted


def test_the_rate_limiter_forgets_one_old_key_at_a_time():
    limiter = RateLimiter(1, max_keys=3)
    assert limiter.hit("a") is False and limiter.hit("a") is True
    limiter.hit("b")
    limiter.hit("c")
    assert limiter.hit("a") is True  # still limited; and now the most recently used
    limiter.hit("d")  # evicts b, the least recently used; a keeps its window
    assert limiter.hit("a") is True and limiter.blocked("a")
    assert limiter.hit("b") is False  # b was forgotten
