"""Rate limits on the registry's write routes (per source address, per hotkey) and on the
status route."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette

from fugal_gateway.registry import registry_routes
from fugal_gateway.registry.api import RegistryConfig
from tests.fakes.relay import TestMiner
from tests.registry.conftest import build_world


def limited(tmp_path, **limits):
    return build_world(tmp_path, config=limits)


async def call(world, method, path, body=None, *, client=("198.51.100.7", 4000), headers=None):
    app = Starlette(routes=registry_routes(world.registry))
    transport = httpx.ASGITransport(app=app, client=client)
    async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
        return await c.request(method, path, json=body, headers=headers)


def offer(world, discount, miner=None):
    miner = miner or world.miner
    world.clock.advance(1)
    body = world.offer_body("openai", "example/open-8b", discount, hotkey=miner.address)
    return miner.sign(body)


@pytest.fixture
def close():
    worlds = []
    yield worlds.append
    for w in worlds:
        w.store.close()


async def test_writes_per_source_address(tmp_path, close):
    w = limited(tmp_path, write_rate_per_address=3, write_rate_per_hotkey=0)
    close(w)
    for i in range(3):
        resp = await call(w, "POST", "/registry/v1/offers", offer(w, 1000 + i))
        assert resp.status_code == 200, resp.text
    resp = await call(w, "POST", "/registry/v1/offers", offer(w, 900))
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) >= 1
    # Junk bodies count too: the address limit runs before anything is read.
    assert (await call(w, "POST", "/registry/v1/workers", {"x": 1})).status_code == 429
    # Another address has its own allowance...
    other = await call(w, "POST", "/registry/v1/offers", offer(w, 800), client=("203.0.113.9", 1))
    assert other.status_code == 200
    # ...and the window passing restores the first.
    w.clock.advance(w.registry.config.rate_window_s)
    assert (await call(w, "POST", "/registry/v1/offers", offer(w, 700))).status_code == 200


async def test_writes_per_hotkey_count_only_signed_bodies(tmp_path, close):
    w = limited(tmp_path, write_rate_per_address=0, write_rate_per_hotkey=2)
    close(w)
    # Someone else sends bodies naming this miner's hotkey with a bad signature: refused
    # by the signature check, and none of them spends the miner's allowance.
    for i in range(5):
        forged = {**offer(w, 1000 + i), "signature": "00" * 64}
        resp = await call(w, "POST", "/registry/v1/offers", forged, client=(f"192.0.2.{i}", 1))
        assert resp.status_code == 401
    for i in range(2):
        resp = await call(w, "POST", "/registry/v1/offers", offer(w, 900 - i), client=("a", i))
        assert resp.status_code == 200, resp.text
    resp = await call(w, "POST", "/registry/v1/offers", offer(w, 800), client=("b", 9))
    assert (resp.status_code, resp.json()["error"]["code"]) == (429, "rate_limited")
    # Another miner is not affected.
    miner_b = TestMiner(seed=5)
    w.registry.invite(miner_b.address)
    resp = await call(w, "POST", "/registry/v1/offers", offer(w, 800, miner=miner_b))
    assert resp.status_code == 200, resp.text


async def test_status_route_per_source_address(tmp_path, close):
    w = limited(tmp_path, status_rate_per_address=2)
    close(w)
    path = f"/registry/v1/miners/{w.miner.address}"
    assert (await call(w, "GET", path)).status_code == 200
    assert (await call(w, "GET", "/registry/v1/terms")).status_code == 200
    resp = await call(w, "GET", path)
    assert resp.status_code == 429 and "retry-after" in resp.headers
    assert (await call(w, "GET", path, client=("203.0.113.1", 2))).status_code == 200


async def test_proxy_header_names_the_client(tmp_path, close):
    w = limited(tmp_path, status_rate_per_address=1, client_address_header="x-forwarded-for")
    close(w)
    path = f"/registry/v1/miners/{w.miner.address}"
    proxy = ("10.0.0.2", 80)  # every request arrives from the proxy
    for client_ip in ("198.51.100.1", "198.51.100.2"):
        h = {"x-forwarded-for": f"6.6.6.6, {client_ip}"}  # the proxy appended the last
        assert (await call(w, "GET", path, client=proxy, headers=h)).status_code == 200
    h = {"x-forwarded-for": "198.51.100.1"}
    assert (await call(w, "GET", path, client=proxy, headers=h)).status_code == 429


def test_rate_config_is_checked():
    with pytest.raises(ValueError):
        RegistryConfig(rate_window_s=0)
    with pytest.raises(ValueError):
        RegistryConfig(write_rate_per_hotkey=-1)


def test_limiter_stays_bounded():
    from fugal_gateway.registry.api import RateLimiter

    now = [0]
    lim = RateLimiter(lambda: now[0], max_keys=10)
    for i in range(100):
        lim.check("s", str(i), 5, 60)
    assert len(lim._windows) <= 10
