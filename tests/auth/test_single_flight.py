"""``Authenticator``: concurrent lookups of one credential are one lookup (2026-12-06)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from fugal_gateway.auth import Authenticator, AuthUnavailable
from tests.fakes.supabase import API_KEYS, FakeSupabase

KEY = "sk-fugal-SECRETPLAINTEXTKEY-cccccccccccccccc"


class Slot:
    def __init__(self) -> None:
        self.taken = 0
        self.released = 0

    def __call__(self) -> Slot:
        self.taken += 1
        return self

    def release(self) -> None:
        self.released += 1


def slow(sb: FakeSupabase, delay_s: float) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(delay_s)
        return sb.handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def gets(sb: FakeSupabase) -> int:
    return sum(1 for c in sb.calls_to(API_KEYS) if c.method == "GET")


async def test_one_lookup_one_slot_for_many_callers():
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    async with slow(sb, 0.05) as client:
        auth = Authenticator(client, sb.config())
        slot = Slot()
        ps = await asyncio.gather(
            *(auth.resolve_principal(KEY, lookup_slot=slot) for _ in range(20))
        )
        assert {p.user_id for p in ps} == {"uid-k"}
        assert gets(sb) == 1 and (slot.taken, slot.released) == (1, 1)
        # Cached now: no slot, no lookup.
        await auth.resolve_principal(KEY, lookup_slot=slot)
        assert gets(sb) == 1 and slot.taken == 1


async def test_a_refused_slot_looks_nothing_up_and_the_next_caller_tries_again():
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    async with slow(sb, 0.0) as client:
        auth = Authenticator(client, sb.config())

        def busy():
            raise RuntimeError("auth_busy")

        with pytest.raises(RuntimeError):
            await auth.resolve_principal(KEY, lookup_slot=busy)
        assert gets(sb) == 0 and auth._inflight == {}
        assert (await auth.resolve_principal(KEY, lookup_slot=Slot())).user_id == "uid-k"


async def test_a_waiter_whose_looker_goes_away_looks_again():
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    async with slow(sb, 0.1) as client:
        auth = Authenticator(client, sb.config())
        slot = Slot()
        leader = asyncio.create_task(auth.resolve_principal(KEY, lookup_slot=slot))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(auth.resolve_principal(KEY, lookup_slot=slot))
        await asyncio.sleep(0.01)
        leader.cancel()
        assert (await waiter).user_id == "uid-k"
        with pytest.raises(asyncio.CancelledError):
            await leader
        assert (slot.taken, slot.released) == (2, 2) and auth._inflight == {}


async def test_a_cancelled_waiter_leaves_the_lookup_to_the_others():
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    async with slow(sb, 0.1) as client:
        auth = Authenticator(client, sb.config())
        leader = asyncio.create_task(auth.resolve_principal(KEY))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(auth.resolve_principal(KEY))
        await asyncio.sleep(0.01)
        waiter.cancel()
        assert (await leader).user_id == "uid-k"
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gets(sb) == 1


async def test_an_outage_reaches_every_waiter_once_and_is_not_cached():
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    sb.fail(API_KEYS, 503)
    async with slow(sb, 0.05) as client:
        auth = Authenticator(client, sb.config())
        rs = await asyncio.gather(
            *(auth.resolve_principal(KEY) for _ in range(5)), return_exceptions=True
        )
        assert all(isinstance(r, AuthUnavailable) for r in rs)
        assert gets(sb) == 1
        sb.heal()
        assert (await auth.resolve_principal(KEY)).user_id == "uid-k"
        assert gets(sb) == 2


async def test_a_waiter_cancelled_with_its_looker_does_not_look_again():
    """Both the caller doing the lookup and a waiter are cancelled at once: the waiter's own
    cancellation wins; it does not start a second lookup (kills mutant M19)."""
    sb = FakeSupabase()
    sb.add_api_key(KEY, "uid-k")
    async with slow(sb, 0.1) as client:
        auth = Authenticator(client, sb.config())
        leader = asyncio.create_task(auth.resolve_principal(KEY))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(auth.resolve_principal(KEY))
        await asyncio.sleep(0.01)
        leader.cancel()
        waiter.cancel()
        for t in (leader, waiter):
            with pytest.raises(asyncio.CancelledError):
                await t
        await asyncio.sleep(0.15)
        assert gets(sb) <= 1 and auth._inflight == {}
