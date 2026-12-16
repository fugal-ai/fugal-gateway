"""A delivered answer whose settlement times out (load test 2026-12-07: 121 such answers under
overload, each recorded as a ``collection_unknown`` anomaly). The rule: it is settled exactly
once, eventually, whatever Supabase did at the time, and until then its charge keeps counting
against the account (``Gateway.sync_unsettled``, ``Exposure.settled``)."""

from __future__ import annotations

import asyncio

import httpx

from tests.fakes.supabase import SETTLE_REQUEST

from . import world as W

BILL_MICRO = 577  # tests/app/test_charge_once.py: what the fake answer bills


def _applied_then_lost(world) -> list[int]:
    """settle_request commits, then its answer is lost (a timeout after the database
    applied it): the worst case for a settlement, its outcome unknown to the gateway."""
    original = world.sb._settle
    applied: list[int] = []

    def settle(body):
        response = original(body)
        applied.append(response.status_code)
        raise httpx.ReadTimeout("fake supabase: committed, answer lost")

    world.sb._settle = settle
    return applied


async def test_a_delivered_answer_whose_settlement_is_lost_is_billed_once_when_billing_recovers(
    world,
):
    world.paid(credit_micro=5_000_000)
    applied = _applied_then_lost(world)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200  # the answer was delivered
    rid = r.json()["fugal"]["request_id"]
    assert applied == [200]  # Supabase applied the charge; the gateway never heard
    row = world.row(rid)
    assert row["state"] == "usage_known" and row["billing_in_doubt"] == 1
    # The reservation is let go, but the charge still counts against the account.
    gw = world.gw
    assert gw.exposure.reserved_pico(W.USER) == 0 and gw.exposure.unsettled_ids() == [rid]
    assert await gw.sync_unsettled() == 0  # still USAGE_KNOWN: kept

    # Supabase is down for a while: the reconciler's replays fail; nothing changes.
    world.sb._settle = applied_original = type(world.sb)._settle.__get__(world.sb)
    world.sb.timeout(SETTLE_REQUEST)
    for _ in range(3):
        report = await gw.reconciler.run_once()
        assert report.settled == 0
    assert world.row(rid)["state"] == "usage_known" and gw.exposure.unsettled_ids() == [rid]

    # It recovers: the replay settles the row once, on billing's idempotency record.
    world.sb.heal()
    for _ in range(100):  # the row's replay backoff (tiny in the test world) runs out
        report = await gw.reconciler.run_once()
        if report.claimed:
            break
        await asyncio.sleep(0.02)
    assert report.settled == 1
    row = world.row(rid)
    assert row["state"] == "settled"
    assert list(world.settlements()) == ["gw:" + rid]  # one effect
    assert world.sb.balance(W.USER) == 5_000_000 - BILL_MICRO  # charged exactly once
    # The first answer was lost, so what was collected is not known: recorded as none (a
    # miner would earn nothing on the row), with the anomaly an operator sees.
    assert row["collected_micro"] == 0
    kinds = world.journal.anomaly_kinds([rid])
    assert kinds.get(rid) == {"collection_unknown"}
    for _ in range(2):
        assert (await gw.reconciler.run_once()).claimed == 0  # never sent again
    assert len(world.settlements()) == 1 and applied_original is not None

    assert await gw.sync_unsettled() == 1
    assert gw.exposure.unsettled_ids() == []


async def test_a_restart_while_billing_is_down_keeps_counting_the_unsettled_charge(tmp_path):
    first = W.build_world(tmp_path)
    try:
        first.paid(credit_micro=5_000_000)
        first.sb.timeout(SETTLE_REQUEST)  # down: nothing applied
        r = await first.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
        rid = r.json()["fugal"]["request_id"]
        assert first.row(rid)["state"] == "usage_known"
    finally:
        await first.aclose()

    second = W.build_world(tmp_path)  # the restarted gateway, same journal file
    try:
        second.paid(credit_micro=5_000_000)
        gw = second.gw
        assert gw.exposure.unsettled_ids() == []
        await gw.sync_unsettled()  # its first pass takes over the journal's unsettled rows
        assert gw.exposure.unsettled_ids() == [rid]
        assert gw.exposure.snapshot()["unsettled_pico"] == second.row(rid)["bill_pico"]

        await gw.reconciler.run_once()  # billing is up for the new process
        assert second.row(rid)["state"] == "settled"
        assert list(second.settlements()) == ["gw:" + rid]
        assert await gw.sync_unsettled() == 1 and gw.exposure.unsettled_ids() == []
    finally:
        await second.aclose()


async def test_a_charge_unsettled_past_the_replays_longest_wait_is_named_to_the_operator(world):
    """Review 7, finding 5 (visibility only). An applied-but-unconfirmed settlement counts
    against the account twice until the replay lands (conservative; unchanged). A row still
    unsettled after the replay's longest backoff (900 s) is an operator problem naming the
    request and its age, so the check timer alerts; it clears when the row settles."""
    from fugal_gateway.ledger.reconcile import DEFAULT_BACKOFF_MAX_S

    world.paid(credit_micro=5_000_000)
    _applied_then_lost(world)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    rid = r.json()["fugal"]["request_id"]
    assert world.row(rid)["state"] == "usage_known"
    world.sb._settle = type(world.sb)._settle.__get__(world.sb)
    world.sb.timeout(SETTLE_REQUEST)  # billing stays down

    journal = world.journal
    real = journal._clock
    shift = [0]
    journal._clock = lambda: real() + shift[0]

    async def named() -> list[str]:
        problems = (await world.get("/health")).json()["problems"]
        return [p for p in problems if rid in p]

    shift[0] = int((DEFAULT_BACKOFF_MAX_S - 60) * 1000)
    assert await named() == []  # the replay may still be waiting its turn
    shift[0] = int((DEFAULT_BACKOFF_MAX_S + 60) * 1000)
    (line,) = await named()
    assert "15 minutes" in line
    shift[0] = int((DEFAULT_BACKOFF_MAX_S + 600) * 1000)
    assert await named() == [line]  # the same sentence while it lasts: one alert
    shift[0] = int(2 * 3600 * 1000)
    (later,) = await named()
    assert later != line and "1 hour" in later  # older: a new sentence, a new alert
    # What counts against the balance is unchanged (finding 5: no logic change).
    assert world.gw.exposure.unsettled_ids() == [rid]

    world.sb.heal()
    report = await world.gw.reconciler.run_once()
    assert report.settled == 1
    assert await named() == []
