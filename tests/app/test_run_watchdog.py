"""No run can hold its running slot and reservation for ever (review 3, 2026-12-06): an
attempt still not decided after its cap, the grace read and a margin is abandoned by the
run's watchdog; the slot and the reservation are given back, the journal row closed, and the
operator /health says so. Idle, the account's running count is back to 0."""

from __future__ import annotations

import asyncio

import pytest

from fugal_gateway.handlers import run as run_module
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.stream.relay import Relay

from . import world as W


@pytest.mark.parametrize("upstream_read", [False, True])
async def test_a_relay_that_never_ends_is_abandoned_by_the_watchdog(
    world, monkeypatch, upstream_read
):
    """``upstream_read`` False: nothing is ever decided (the row is abandoned). True: the
    relay read the upstream and settled it, but the run never saw the end (the review-3
    hang): the row stays settled, billed once, and the run still ends."""
    world.paid()
    world.gw.attempt_cap_s = 0.2
    monkeypatch.setattr(run_module, "WATCHDOG_MARGIN_S", 0.1)

    async def never(self):
        if upstream_read:
            self.start()
        await asyncio.Event().wait()  # no delta, no end, ever
        yield  # pragma: no cover

    monkeypatch.setattr(Relay, "deltas", never)
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=10))
    assert r.status_code == 500
    await world.settle()
    ex = world.gw.exposure
    assert ex.running(W.USER) == 0 and ex.reserved_pico(W.USER) == 0
    (row,) = world.rows()
    assert row["state"] == ("settled" if upstream_read else "abandoned")
    assert len(world.sb.settlements) == (1 if upstream_read else 0)
    assert world.gw.stats.anomalies[run_module.RUN_WATCHDOG] == 1
    assert any("watchdog" in p for p in pricing_problems(world.gw))


async def test_the_watchdog_tells_the_relay_marks_the_attempt_and_releases_once(world, monkeypatch):
    """Kills W02 and W03: when the watchdog fires the relay is told the buyer is gone, the
    attempt is marked timed out, and the slot and the reservation are given back exactly
    once (no count below zero)."""
    world.paid()
    world.gw.attempt_cap_s = 0.2
    monkeypatch.setattr(run_module, "WATCHDOG_MARGIN_S", 0.1)
    told: list[bool] = []
    attempts: list = []
    original_gone = Relay.client_gone

    def gone(self):
        told.append(True)
        original_gone(self)

    async def never(self):
        await asyncio.Event().wait()
        yield  # pragma: no cover

    original_serve = run_module.Run._serve

    async def serve(self):
        try:
            await original_serve(self)
        finally:
            attempts.extend(self._attempts)

    monkeypatch.setattr(Relay, "client_gone", gone)
    monkeypatch.setattr(Relay, "deltas", never)
    monkeypatch.setattr(run_module.Run, "_serve", serve)
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=10))
    assert r.status_code == 500
    await world.settle()
    assert told and attempts and attempts[0].timed_out
    ex = world.gw.exposure
    assert not ex._running and not ex._confirmed and not ex._reserved_count and not ex._reserved
    assert all(v >= 0 for v in ex._running.values())
