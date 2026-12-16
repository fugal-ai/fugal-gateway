"""Receipts version 2 in the journal and the finalizer (go-live item 8): a verified receipt is
kept with its request, a row whose call was stamped with a later billing epoch waits for that
epoch, and closing an epoch waits (a bounded time) for calls that may carry it."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.finalizer import FinalizerState
from fugal_gateway.finalizer.epoch import close_epoch
from fugal_gateway.ledger.journal import JournalError

from .helpers import serve


def _receipt(journal, rid, stamp, payload="cGF5bG9hZA==", sig="c2ln"):
    journal.record_receipt(
        rid,
        epoch_stamp=stamp,
        miner_hotkey="5Alice",
        td_pubkey="ab" * 32,
        payload_b64=payload,
        signature_b64=sig,
    )


def test_a_receipt_is_kept_once_and_never_changes(journal):
    rid = serve(journal)
    _receipt(journal, rid, 7)
    _receipt(journal, rid, 7)  # the same again: nothing changes
    with pytest.raises(JournalError, match="another receipt"):
        _receipt(journal, rid, 7, payload="b3RoZXI=")
    got = journal.receipts_for([rid, "nope"])
    assert list(got) == [rid] and got[rid]["epoch_stamp"] == 7


def test_a_row_stamped_with_a_later_epoch_waits_for_it(env):
    j = env.journal
    early, late, bare = serve(j), serve(j), serve(j)
    _receipt(j, early, 9)
    _receipt(j, late, 10)
    state = FinalizerState(env.state_dir)
    rec = close_epoch(j, state, env.clock, 9)
    assigned = {r["request_id"] for r in j.epoch_rows(9)}
    assert assigned == {early, bare}  # no receipt: as before
    assert rec.rows == 2
    close_epoch(j, state, env.clock, 10)
    assert {r["request_id"] for r in j.epoch_rows(10)} == {late}


def test_open_calls_opened_before_a_time_are_counted(journal):
    serve(journal)  # settled: not open
    assert journal.open_miner_rows_opened_before(10**13) == 0


def test_the_stamp_gate_holds_closing_for_a_bounded_time(env):
    calls = []

    def gate(index):
        calls.append(index)
        return False

    env.config = dataclasses.replace(env.config, first_epoch=9)
    fin = env.finalizer()
    fin.stamp_gate = gate
    env.head_to(1005)  # inside epoch 10: epoch 9 is due, the gate says wait
    fin.tick()
    assert 9 in calls and FinalizerState(env.state_dir).get(9) is None
    env.head_to(1000 + env.config.stamp_wait_blocks - 1)
    fin.tick()
    assert FinalizerState(env.state_dir).get(9) is None  # still inside the wait
    env.head_to(1000 + env.config.stamp_wait_blocks)  # the wait is over: it closes anyway
    fin.tick()
    assert FinalizerState(env.state_dir).get(9) is not None
