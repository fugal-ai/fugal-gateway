"""Exactly one charge, whatever fails between the answer and the ledger.

- Billing down during the request: the answer is still delivered, the journal row stays
  USAGE_KNOWN, and the reconciler settles it once.
- Billing refusing for good: the row becomes REJECTED and is never sent again.
- The process dying between USAGE_KNOWN and SETTLED: a restarted gateway on the same
  journal file settles it, and billing holds one effect.
"""

import subprocess
import sys
from pathlib import Path

import pytest

from fugal_gateway.contracts import money
from tests.fakes.supabase import SETTLE_REQUEST
from tests.ledger.fake_billing import FileBilling

from . import world as W
from .crash_driver import EXIT_CRASH, POINTS, billing_path

REPO = Path(__file__).resolve().parents[2]
COST_PICO = 412_000_000  # what the fake OpenRouter reports: $0.000412
BILL_PICO = 576_800_000  # x 1.4 (legacy_margin)
COST_MICRO, BILL_MICRO = 412, 577  # both rounded up at the Supabase boundary


async def test_a_paid_answer_is_charged_once_at_cost_times_the_margin(world):
    world.paid(credit_micro=5_000_000)
    r = await world.post("/v1/chat/completions", W.chat())
    rid = r.json()["fugal"]["request_id"]
    row = world.row(rid)
    assert (row["state"], row["pay_tier"], row["pricing_policy"]) == (
        "settled",
        "paid",
        "legacy_margin",
    )
    assert (row["cost_pico"], row["bill_pico"], row["estimated"]) == (COST_PICO, BILL_PICO, 0)
    assert row["cost_source"] == "reported" and row["miner_earn_pico"] == 0
    assert money.pico_to_micro_charge(BILL_PICO) == BILL_MICRO
    # One settlement, under the namespaced ref, for the journal's amounts.
    assert list(world.settlements()) == ["gw:" + rid]
    s = world.settlements()["gw:" + rid]
    assert (s.user_id, s.cost_micro, s.bill_micro, s.tier) == (
        W.USER,
        COST_MICRO,
        BILL_MICRO,
        "paid",
    )
    assert world.sb.balance(W.USER) == 5_000_000 - BILL_MICRO
    assert row["balance_micro"] == 5_000_000 - BILL_MICRO
    # What the buyer is shown is the supplier cost, for display; nothing is computed from it.
    assert r.json()["fugal"]["cost"] == 0.000412


async def test_a_free_answer_is_metered_and_not_billed(world):
    r = await world.post("/v1/chat/completions", W.chat())
    row = world.row(r.json()["fugal"]["request_id"])
    assert (row["state"], row["pay_tier"], row["pricing_policy"]) == ("settled", "free", "free")
    assert (row["cost_pico"], row["bill_pico"]) == (COST_PICO, 0)
    s = next(iter(world.settlements().values()))
    assert (s.cost_micro, s.bill_micro, s.tier) == (COST_MICRO, 0, "free")


@pytest.mark.parametrize("stream", [False, True])
async def test_billing_down_the_answer_is_delivered_and_the_reconciler_settles_once(world, stream):
    world.paid()
    world.sb.fail(SETTLE_REQUEST, 503)
    r = await world.post("/v1/chat/completions", W.chat(stream=stream))
    assert r.status_code == 200
    if stream:
        assert b"ANSWER-CANARY" in r.content and b'"finish_reason": "stop"' in r.content
        assert b'"error"' not in r.content
    else:
        assert r.json()["choices"][0]["message"]["content"] == "".join(W.ANSWER)
    (row,) = world.rows()
    assert row["state"] == "usage_known" and row["bill_pico"] == BILL_PICO
    assert row["last_error"] == "LedgerError"
    assert world.settlements() == {} and world.sb.balance(W.USER) == 5_000_000
    health = (await world.get("/health")).json()
    assert health["journal"]["unsettled"] == 1 and health["journal"]["open"] == 0

    # Still down: the reconciler tries, fails, and the row waits.
    report = await world.gw.reconciler.run_once()
    assert (report.claimed, report.settled, report.pending) == (1, 0, 1)
    assert world.rows()[0]["state"] == "usage_known"

    world.sb.heal()
    import asyncio

    await asyncio.sleep(0.05)  # past the row's (tiny, test-sized) replay backoff
    report = await world.gw.reconciler.run_once()
    assert (report.claimed, report.settled) == (1, 1)
    (row,) = world.rows()
    assert row["state"] == "settled"
    assert list(world.settlements()) == ["gw:" + row["request_id"]]
    assert world.sb.balance(W.USER) == 5_000_000 - BILL_MICRO

    # Nothing left to do, however often it runs: one charge.
    for _ in range(3):
        report = await world.gw.reconciler.run_once()
        assert report.claimed == 0
    assert world.sb.balance(W.USER) == 5_000_000 - BILL_MICRO
    assert len(world.settlements()) == 1
    assert (await world.get("/health")).json()["journal"]["unsettled"] == 0


async def test_a_permanent_refusal_is_rejected_once_and_never_retried(world):
    world.paid()
    world.sb.fail(SETTLE_REQUEST, 400)  # PostgREST's answer when settle_request raises
    r = await world.post("/v1/messages", W.messages())
    assert r.status_code == 200 and r.json()["content"][0]["text"] == "".join(W.ANSWER)
    (row,) = world.rows()
    assert row["state"] == "rejected" and row["bill_pico"] == BILL_PICO
    assert len(world.sb.calls_to(SETTLE_REQUEST)) == 1

    world.sb.heal()  # even once billing would accept it, a rejected row is not replayed
    for _ in range(3):
        report = await world.gw.reconciler.run_once()
        assert (report.claimed, report.settled, report.rejected) == (0, 0, 0)
    assert len(world.sb.calls_to(SETTLE_REQUEST)) == 1
    assert world.settlements() == {} and world.rows()[0]["state"] == "rejected"
    health = (await world.get("/health")).json()
    assert health["journal"]["rejected"] == 1 and health["journal"]["unsettled"] == 0


async def test_a_ledger_outage_during_settlement_is_not_the_buyers_error(world, request_lines):
    world.paid()
    world.sb.timeout(SETTLE_REQUEST)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    (line,) = request_lines()
    assert line["outcome"] == "ok" and line["status"] == 200 and line["settle"] == "pending"


# --------------------------------------------------------------------------- crash


def crash(tmp_path: Path, point: str, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tests.app.crash_driver", str(tmp_path), point, *extra],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
    )


AFTER_CRASH = {
    "before_billing": ("usage_known", 0),
    "after_billing": ("usage_known", 1),
    "none": ("settled", 1),
}


def test_the_points_are_the_window_between_usage_known_and_settled():
    assert set(POINTS) == set(AFTER_CRASH)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("point", POINTS)
async def test_a_restart_between_usage_known_and_settled_yields_one_charge(tmp_path, point, stream):
    done = crash(tmp_path, point, *(["stream"] if stream else []))
    assert done.returncode == (0 if point == "none" else EXIT_CRASH), done.stderr[-2000:]

    billing = FileBilling(billing_path(tmp_path))
    state, effects = AFTER_CRASH[point]
    assert len(billing.effects()) == effects

    # The restart: a new gateway on the same journal file, with the same billing.
    world = W.build_world(tmp_path, billing=billing)
    try:
        (row,) = world.rows()
        assert row["state"] == state
        assert (row["cost_pico"], row["bill_pico"]) == (COST_PICO, BILL_PICO)
        for _ in range(3):
            await world.gw.reconciler.run_once()
        (row,) = world.rows()
        assert row["state"] == "settled"
    finally:
        await world.aclose()

    effects = billing.effects()
    assert list(effects) == [row["request_id"]]
    effect = effects[row["request_id"]]
    assert (effect["cost_micro"], effect["bill_micro"]) == (COST_MICRO, BILL_MICRO)
    assert effect["user_id"] == W.USER and billing.conflicts() == []
    # A replay after the charge existed was answered from billing's own record.
    assert len(billing.calls()) == (1 if point == "none" else 2 if point == "after_billing" else 1)
