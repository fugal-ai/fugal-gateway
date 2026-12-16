"""The public ``/health`` under many callers at once (release 17b): the journal is read once
for all of them (single flight, a reading reused for ``HEALTH_CACHE_S``), each address may
ask ``HEALTH_PER_ADDRESS_PER_MIN`` times a minute, and the body keeps its documented keys.
The operator view still reads the journal fresh."""

from __future__ import annotations

import asyncio

import httpx

from fugal_gateway.handlers import info
from fugal_gateway.handlers.info import HEALTH_PER_ADDRESS_PER_MIN, JournalHealth
from fugal_gateway.handlers.limits import RateLimiter
from tests.app import world as W

from .test_contract import PUBLIC_HEALTH_KEYS

PUBLIC = {"x-forwarded-for": "203.0.113.9"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class SlowJournal:
    """A reconciler whose ``health`` takes a while and counts its calls."""

    def __init__(self, delay_s: float = 0.05, fail: bool = False) -> None:
        self.calls = 0
        self.delay_s = delay_s
        self.fail = fail

    async def health(self):
        self.calls += 1
        await asyncio.sleep(self.delay_s)
        if self.fail:
            raise RuntimeError("journal unreadable")
        return {"open": self.calls}


async def test_many_callers_at_once_share_one_reading():
    cache, journal = JournalHealth(), SlowJournal()
    got = await asyncio.gather(*(cache.read(journal, 1.0) for _ in range(500)))
    assert journal.calls == 1
    assert all(g == {"open": 1} for g in got)


async def test_a_reading_is_reused_until_it_is_older_than_the_ttl():
    clock = Clock()
    cache, journal = JournalHealth(1.5, clock=clock), SlowJournal(0)
    assert await cache.read(journal, 1.0) == {"open": 1}
    clock.now += 1.4
    assert await cache.read(journal, 1.0) == {"open": 1}
    clock.now += 0.2
    assert await cache.read(journal, 1.0) == {"open": 2}
    assert journal.calls == 2


async def test_a_failed_reading_is_shared_too_and_raised_to_every_caller():
    clock = Clock()
    cache, journal = JournalHealth(1.5, clock=clock), SlowJournal(0.01, fail=True)
    results = await asyncio.gather(
        *(cache.read(journal, 1.0) for _ in range(50)), return_exceptions=True
    )
    assert journal.calls == 1 and all(isinstance(r, RuntimeError) for r in results)
    try:
        await cache.read(journal, 1.0)
    except RuntimeError:
        pass
    else:
        raise AssertionError("a remembered failure is raised")
    assert journal.calls == 1
    clock.now += 2
    journal.fail = False
    assert await cache.read(journal, 1.0) == {"open": 2}


async def test_a_slow_reading_times_out_the_caller_and_is_left_to_finish():
    cache, journal = JournalHealth(), SlowJournal(0.2)
    try:
        await cache.read(journal, 0.01)
    except TimeoutError:
        pass
    else:
        raise AssertionError("a reading not in within the timeout is a TimeoutError")
    # A caller meanwhile joins the reading in flight; it is not started again.
    assert await cache.read(journal, 1.0) == {"open": 1}
    assert journal.calls == 1


async def test_a_flood_of_public_health_reads_the_journal_once(tmp_path, monkeypatch):
    world = W.build_world(tmp_path)
    try:
        calls = 0
        original = world.gw.reconciler.health

        async def counted():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return await original()

        monkeypatch.setattr(world.gw.reconciler, "health", counted)
        transport = httpx.ASGITransport(app=world.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            rs = await asyncio.gather(
                *(
                    c.get("/health", headers={"x-forwarded-for": f"203.0.113.{i}"})
                    for i in range(200)
                )
            )
        assert all(r.status_code == 200 for r in rs)
        assert calls == 1
        for r in rs:
            body = r.json()
            assert set(body) == PUBLIC_HEALTH_KEYS and body["status"] == "ok"
        # The operator view reads the journal itself, fresh, with the full body.
        local = (await world.get("/health")).json()
        assert calls == 2 and "journal" in local
    finally:
        await world.aclose()


async def test_the_public_view_is_limited_per_address_and_the_operator_view_is_not(tmp_path):
    world = W.build_world(tmp_path)
    try:
        assert world.gw.health_limiter.limit == HEALTH_PER_ADDRESS_PER_MIN
        world.gw.health_limiter = RateLimiter(3)
        for _ in range(3):
            assert (await world.get("/health", PUBLIC)).status_code == 200
        r = await world.get("/health", PUBLIC)
        assert r.status_code == 429
        assert r.json()["error"]["code"] == info.CODE_PER_ADDRESS
        assert int(r.headers["retry-after"]) >= 1
        # The operator view (from the box itself) is not counted against it.
        for _ in range(5):
            assert (await world.get("/health")).status_code == 200
    finally:
        await world.aclose()
