"""Property test: any interleaving of transitions, repeats, replays and billing failures
leaves the ledger consistent.

A small reference model says what state each request should be in after every step. The
journal must agree after every step, and at the end:

- at most one billing effect per request, and exactly one for every SETTLED row;
- never an effect (or even a billing call) for a request without durable usage;
- every billing call, first try or replay, carries the amounts first made durable in the
  journal, converted with the documented rounding (both round up).
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, event, given, settings
from hypothesis import strategies as st

from fugal_gateway.contracts import money
from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal, UnknownRequest

from .fake_billing import FileBilling
from .helpers import KINDS, FakeClock, amounts, make_open, new_id

DEADLINE_S = 600
REPLAY_AFTER_S = 30
SLOTS = range(3)  # three requests: paid, free-tier, miner

picos = st.one_of(
    st.integers(min_value=0, max_value=3_000_000),  # around the microdollar boundary
    st.integers(min_value=0, max_value=10**15),
)
billing_modes = st.sampled_from(["ok", "ok", "fail_before", "fail_after", "reject"])
slots = st.sampled_from(list(SLOTS))
noise = st.one_of(
    st.tuples(st.just("open"), slots),
    st.tuples(st.just("usage"), slots, picos, picos),
    st.tuples(st.just("settle"), slots, billing_modes),
    st.tuples(st.just("mark_settled"), slots),  # journal.settled with no billing behind it
    st.tuples(st.just("mark_rejected"), slots),  # journal.rejected likewise
    st.tuples(st.just("abandon"), slots),
    st.tuples(st.just("reconcile"), billing_modes),
    st.tuples(st.just("advance"), st.sampled_from([1, 29, 31, 300, 601])),
)


@st.composite
def scenarios(draw) -> list[tuple]:
    """Mostly-plausible request lives (open, usage, a few billing attempts), interleaved
    with each other in a random order, with random steps of every kind dropped in
    anywhere: repeats, transitions out of order, replays, outages, time passing.

    Purely random steps rarely get a request past OPEN, which would leave the interesting
    states (a lost response, a refusal, a replay) almost untested."""
    lives = []
    for slot in SLOTS:
        life: list[tuple] = []
        if draw(st.integers(0, 9)) > 0:
            life.append(("open", slot))
        if draw(st.integers(0, 9)) == 0:
            life.append(("abandon", slot))
        if draw(st.integers(0, 9)) > 0:
            life.append(("usage", slot, draw(picos), draw(picos)))
        for mode in draw(st.lists(billing_modes, max_size=3)):
            life.append(("settle", slot, mode))
        lives.append(life)
    order = draw(st.permutations([slot for slot in SLOTS for _ in lives[slot]]))
    steps = [lives[slot].pop(0) for slot in order]
    for extra in draw(st.lists(noise, max_size=20)):
        steps.insert(draw(st.integers(0, len(steps))), extra)
    return steps


class Model:
    """What the contract says should happen, with no SQLite involved."""

    def __init__(self) -> None:
        self.state: dict[int, str | None] = dict.fromkeys(SLOTS)
        self.first: dict[int, tuple[int, int]] = {}  # slot -> (cost_pico, bill_pico)
        self.opened_at: dict[int, int] = {}
        self.usage_at: dict[int, int] = {}
        self.charged: set[int] = set()  # slots with a billing effect

    def billing_outcome(self, slot: int, mode: str) -> None:
        """One billing call for a USAGE_KNOWN row, answered as `mode` says."""
        if mode == "fail_before":
            return
        if mode == "reject" and slot not in self.charged:
            self.state[slot] = "rejected"
            return
        self.charged.add(slot)  # the effect happens (or is found) ...
        if mode != "fail_after":  # ... and unless the response is lost, it is marked
            self.state[slot] = "settled"


async def play(steps: list[tuple], root: Path) -> None:
    clock, model = FakeClock(), Model()
    journal = SqliteJournal(root / "journal.sqlite", clock=clock, open_deadline_s=DEADLINE_S)
    billing = FileBilling(root / "billing.sqlite")
    settler = Settler(journal, billing)
    reconciler = Reconciler(
        journal, settler, replay_after_s=REPLAY_AFTER_S, backoff_base_s=30, backoff_max_s=120
    )
    rids = [new_id() for _ in SLOTS]
    slot_of = {rid: slot for slot, rid in enumerate(rids)}

    def usage_args(slot: int, cost: int, bill: int):
        return amounts(KINDS[slot], cost_pico=cost, bill_pico=recorded_bill(slot, cost, bill))

    def recorded_bill(slot: int, cost: int, bill: int) -> int:
        # A miner's bill is never below its earning (the cost): the journal refuses that.
        return 0 if KINDS[slot] == "free" else cost + bill if KINDS[slot] == "miner" else bill

    async def reconcile(mode: str) -> None:
        # The model applies what the pass must do: close dead OPEN rows, and give every
        # row billing was called for the scripted answer. Which rows are DUE is the
        # journal's business (age and backoff); that they were all USAGE_KNOWN is checked.
        for slot in SLOTS:
            if (
                model.state[slot] == "open"
                and clock.ms >= model.opened_at[slot] + DEADLINE_S * 1000
            ):
                model.state[slot] = "abandoned"
        seen = len(billing.calls())
        billing.script.extend([mode] * len(SLOTS))
        await reconciler.run_once()
        billing.script.clear()
        for call in billing.calls()[seen:]:
            slot = slot_of[call["ref"]]
            assert model.state[slot] == "usage_known", "replayed a row that was not owed"
            assert clock.ms - model.usage_at[slot] >= REPLAY_AFTER_S * 1000, "replayed too early"
            model.billing_outcome(slot, mode)

    try:
        for step in steps:
            op, calls_before = step[0], len(billing.calls())
            if op == "advance":
                clock.advance(step[1])
            elif op == "reconcile":
                await reconcile(step[1])
            else:
                slot = step[1]
                rid, state = rids[slot], model.state[slot]
                if op == "open":
                    journal.open(make_open(rid, KINDS[slot]))
                    if state is None:
                        model.state[slot], model.opened_at[slot] = "open", clock.ms
                elif state is None:
                    # Every other transition on an id never opened is a caller bug.
                    with pytest.raises(UnknownRequest):
                        if op == "usage":
                            journal.usage_known(rid, *usage_args(slot, step[2], step[3]))
                        elif op == "settle":
                            await settler.record_and_settle(rid, *usage_args(slot, 1, 1))
                        elif op == "mark_settled":
                            journal.settled(rid, 1)
                        elif op == "mark_rejected":
                            journal.rejected(rid, "x")
                        else:
                            journal.abandon(rid, "x")
                elif op == "usage":
                    journal.usage_known(rid, *usage_args(slot, step[2], step[3]))
                    if state == "open":
                        model.state[slot] = "usage_known"
                        model.first[slot] = (step[2], recorded_bill(slot, step[2], step[3]))
                        model.usage_at[slot] = clock.ms
                elif op == "settle":
                    billing.script.append(step[2])
                    await settler.settle(rid)
                    billing.script.clear()
                    if state == "usage_known":
                        model.billing_outcome(slot, step[2])
                elif op == "abandon":
                    journal.abandon(rid, "upstream failed")
                    if state == "open":
                        model.state[slot] = "abandoned"
                elif state != "usage_known":
                    # A bare mark with no billing behind it is only tried where it must be
                    # refused; on a USAGE_KNOWN row it would be the settler's own move.
                    if op == "mark_settled":
                        journal.settled(rid, 1)
                    else:
                        journal.rejected(rid, "x")

            # After every step the journal agrees with the model ...
            for slot, rid in enumerate(rids):
                row = journal.get(rid)
                assert (row and row["state"]) == model.state[slot], (step, slot)
                if slot in model.first:
                    assert (row["cost_pico"], row["bill_pico"]) == model.first[slot]
            # ... and billing was called only for rows whose usage was already durable.
            for call in billing.calls()[calls_before:]:
                assert slot_of[call["ref"]] in model.first

        # Billing comes back for good; time passes; the reconciler finishes everything.
        for _ in range(8):
            clock.advance(3600)
            await reconcile("ok")

        effects = billing.effects()
        for outcome in sorted({str(v) for v in model.state.values()}):
            event(f"a request ended {outcome}")
        if len(billing.calls()) > len(effects):
            event("billing was called more often than it took effect")
        for slot, rid in enumerate(rids):
            row, state = journal.get(rid), model.state[slot]
            assert state in (None, "settled", "abandoned", "rejected")
            assert (row and row["state"]) == state
            assert (rid in effects) == (state == "settled") == (slot in model.charged)
            if state == "settled":
                cost_pico, bill_pico = model.first[slot]
                assert effects[rid]["cost_micro"] == money.pico_to_micro_cost(cost_pico)
                assert effects[rid]["bill_micro"] == money.pico_to_micro_charge(bill_pico)
                assert effects[rid]["cost_micro"] * money.PICO_PER_MICRO >= cost_pico  # up
                assert effects[rid]["bill_micro"] * money.PICO_PER_MICRO >= bill_pico  # up
                assert (row["cost_micro"], row["bill_micro"]) == (
                    effects[rid]["cost_micro"],
                    effects[rid]["bill_micro"],
                )
        for call in billing.calls():  # every call, replays and failures included
            cost_pico, bill_pico = model.first[slot_of[call["ref"]]]
            assert call["cost_micro"] == money.pico_to_micro_cost(cost_pico)
            assert call["bill_micro"] == money.pico_to_micro_charge(bill_pico)
        assert billing.conflicts() == []
        assert journal.unsettled(0) == [] and journal.counts()["open"] == 0
    finally:
        journal.close()


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(scenarios())
def test_any_interleaving_settles_each_request_at_most_once(steps):
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(play(steps, Path(root)))
