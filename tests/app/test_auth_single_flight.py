"""One credential check at a time per credential (2026-12-06, launch rehearsal B8a / E6):
parallel requests with a key whose verdict is not cached share one lookup and are never
refused ``auth_busy`` for it; only a real lookup takes the address's check slot, so a flood
of DIFFERENT unknown keys from one address is limited as before. No verdict outlives its
10 s: a revoked key still stops within it."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from fugal_gateway.auth import Authenticator
from tests.fakes.supabase import API_KEYS

from . import world as W


def slow_auth(world: W.World, delay_s: float, **kw: Any) -> httpx.AsyncClient:
    """The world's authenticator, its every key or token lookup taking ``delay_s``."""
    sb = world.sb

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in (API_KEYS, "/auth/v1/user"):
            await asyncio.sleep(delay_s)
        return sb.handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    world.gw.authenticator = Authenticator(client, sb.config(), **kw)
    world.extra["auth_client"] = client
    return client


def lookups(world: W.World) -> int:
    return sum(1 for c in world.sb.calls_to(API_KEYS) if c.method == "GET")


def key(k: str = W.API_KEY) -> dict[str, str]:
    return {"authorization": "Bearer " + k}


async def burst(world: W.World, n: int, headers: dict[str, str]) -> list[httpx.Response]:
    async with world.client() as c:
        rs = await asyncio.gather(
            *(
                c.post(
                    "/v1/chat/completions",
                    json=W.chat(model=W.MODEL, max_tokens=5),
                    headers=headers,
                )
                for _ in range(n)
            )
        )
    await world.settle()
    return list(rs)


def codes(rs: list[httpx.Response]) -> list[str]:
    return [r.json()["error"].get("code") for r in rs if r.status_code != 200]


async def test_fifty_parallel_requests_on_a_cold_key_make_one_lookup(world):
    world.paid(user=W.KEY_USER, credit_micro=50_000_000)
    slow_auth(world, 0.2)
    rs = await burst(world, 50, key())
    assert "auth_busy" not in codes(rs)
    assert lookups(world) == 1
    # Past the key's own caps (8 running) the rest are the running cap's, not the check's.
    assert {r.status_code for r in rs} <= {200, 429}
    assert set(codes(rs)) <= {"too_many_running"}
    assert world.gw.exposure._ip_running == {}  # every check slot given back


async def test_the_rehearsal_burst_six_at_once_is_never_refused(world):
    """B8a exactly: 6 parallel requests with a key whose check is not cached."""
    world.paid(user=W.KEY_USER, credit_micro=50_000_000)
    slow_auth(world, 0.05)
    rs = await burst(world, 6, key())
    assert [r.status_code for r in rs] == [200] * 6
    assert lookups(world) == 1


async def test_expiry_under_steady_load_refuses_nothing(world):
    """The verdict expires every 0.2 s here (10 s in production) while 6 clients send one
    request after another: each expiry makes ONE lookup, the others wait for it."""
    world.paid(user=W.KEY_USER, credit_micro=50_000_000)
    slow_auth(world, 0.05, api_key_ttl_s=0.2)
    statuses: list[int] = []
    loop = asyncio.get_running_loop()
    stop = loop.time() + 1.5

    async def one(c: Any) -> None:
        while loop.time() < stop:
            r = await c.post(
                "/v1/chat/completions", json=W.chat(model=W.MODEL, max_tokens=5), headers=key()
            )
            statuses.append(r.status_code)
            assert r.status_code == 200, r.text

    async with world.client() as c:
        await asyncio.gather(*(one(c) for _ in range(6)))
    await world.settle()
    assert len(statuses) > 30
    assert 2 <= lookups(world) <= 1.5 / 0.2 + 2  # one per expiry, not one per request


async def test_a_flood_of_different_unknown_keys_is_still_limited_per_address(world):
    slow_auth(world, 0.2)
    bad = [f"sk-fugal-made-up-{i:04d}-xxxxxxxxxxxxxxxx" for i in range(10)]
    async with world.client() as c:
        rs = await asyncio.gather(
            *(c.post("/v1/chat/completions", json=W.chat(), headers=key(k)) for k in bad)
        )
    await world.settle()
    busy = [r for r in rs if r.status_code == 429]
    assert len(busy) == 6  # 4 checks at once from one address
    assert {r.json()["error"]["code"] for r in busy} == {"auth_busy"}
    assert sorted(r.status_code for r in rs if r.status_code != 429) == [401] * 4
    assert lookups(world) == 4


async def test_a_failed_lookup_gives_every_waiter_the_same_error_once(world):
    world.paid(user=W.KEY_USER, credit_micro=50_000_000)
    slow_auth(world, 0.1)
    world.sb.fail(API_KEYS, 503)
    rs = await burst(world, 10, key())
    assert [r.status_code for r in rs] == [503] * 10
    assert {r.json()["error"]["message"] for r in rs} == {
        "sign-in is temporarily unavailable; try again shortly"
    }
    assert lookups(world) == 1  # one call for the ten, and the outage is not a verdict
    world.sb.heal()
    rs = await burst(world, 3, key())
    assert [r.status_code for r in rs] == [200] * 3
    assert lookups(world) == 2


async def test_a_revoked_key_stops_within_its_time_to_live(world):
    world.paid(user=W.KEY_USER, credit_micro=50_000_000)
    slow_auth(world, 0.02, api_key_ttl_s=0.3)
    assert [r.status_code for r in await burst(world, 4, key())] == [200] * 4
    world.sb.revoke_key(next(iter(world.sb.keys)))
    await asyncio.sleep(0.35)
    rs = await burst(world, 4, key())
    assert [r.status_code for r in rs] == [401] * 4


async def test_waiters_on_one_made_up_key_are_bounded_per_address(world):
    """Review 2: during a slow lookup one address cannot park unbounded requests on one
    made-up key: at most ``unauth_max_waiting_per_ip`` wait, the rest are 429 auth_busy."""
    import dataclasses

    world.gw.exposure.limits = dataclasses.replace(
        world.gw.exposure.limits, unauth_max_waiting_per_ip=3
    )
    slow_auth(world, 0.2)
    made_up = "sk-fugal-made-up-waiting-xxxxxxxxxxxxxxxx"
    rs = await burst(world, 10, key(made_up))
    assert sorted(r.status_code for r in rs) == [401] * 4 + [429] * 6
    assert [c for c in codes(rs) if c == "auth_busy"] == ["auth_busy"] * 6
    assert lookups(world) == 1
    assert world.gw.exposure._ip_waiting == {} and world.gw.exposure._ip_running == {}
