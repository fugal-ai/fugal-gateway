"""Epoch assignment: every served miner row lands in exactly one epoch."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.ledger import SqliteJournal

from .helpers import amounts, make_open, new_id
from .test_journal import to_state


def ids(rows) -> list[str]:
    return [r["request_id"] for r in rows]


def test_only_served_miner_rows_are_offered(journal, clock):
    settled = to_state(journal, "settled", kind="miner")
    clock.advance(1)
    rejected = to_state(journal, "rejected", kind="miner")
    clock.advance(1)
    abandoned = to_state(journal, "abandoned", kind="miner")
    to_state(journal, "open", kind="miner")
    to_state(journal, "usage_known", kind="miner")
    to_state(journal, "settled", kind="paid")
    to_state(journal, "settled", kind="free")
    to_state(journal, "rejected", kind="paid")

    # REJECTED counts as served: billing refused the buyer's charge, the miner did the work.
    assert ids(journal.unassigned_miner_rows()) == [settled, rejected]
    assert ids(journal.unassigned_miner_rows(include_abandoned=True)) == [
        settled,
        rejected,
        abandoned,
    ]
    row = journal.unassigned_miner_rows()[1]
    assert row["state"] == "rejected" and row["miner_earn_pico"] > 0


def test_assign_then_assign_again_changes_nothing(journal, clock):
    a = to_state(journal, "settled", kind="miner")
    b = to_state(journal, "rejected", kind="miner")
    assert journal.assign_epoch(7, [a, b]) == 2
    first = [journal.get(a), journal.get(b)]
    assert [r["epoch_index"] for r in first] == [7, 7]
    assert first[0]["epoch_assigned_at_ms"] == clock.ms

    clock.advance(100)
    assert journal.assign_epoch(7, [a, b]) == 0  # the same epoch again
    assert journal.assign_epoch(8, [a, b]) == 0  # and another epoch cannot take them
    assert [journal.get(a), journal.get(b)] == first
    assert journal.unassigned_miner_rows() == []
    assert ids(journal.epoch_rows(7)) == sorted([a, b])
    assert journal.epoch_rows(8) == []


def test_each_row_lands_in_exactly_one_epoch(journal):
    rows = [to_state(journal, "settled", kind="miner") for _ in range(12)]
    # Overlapping, repeated and duplicate-carrying batches, as a retrying finalizer sends.
    assert journal.assign_epoch(1, rows[:5]) == 5
    assert journal.assign_epoch(2, rows[3:9] + rows[3:5]) == 4
    assert journal.assign_epoch(1, rows[:5]) == 0
    assert journal.assign_epoch(3, rows + rows) == 3
    by_epoch = {e: ids(journal.epoch_rows(e)) for e in (1, 2, 3)}
    assert by_epoch[1] == sorted(rows[:5])
    assert by_epoch[2] == sorted(rows[5:9])
    assert by_epoch[3] == sorted(rows[9:])
    assert sorted(sum(by_epoch.values(), [])) == sorted(rows)
    assert journal.counts()["miner_rows_unassigned"] == 0


def test_rows_that_are_not_finished_miner_rows_are_left_alone(journal):
    not_eligible = [
        to_state(journal, "open", kind="miner"),
        to_state(journal, "usage_known", kind="miner"),
        to_state(journal, "settled", kind="paid"),
        to_state(journal, "settled", kind="free"),
        new_id(),  # never opened
    ]
    ok = to_state(journal, "settled", kind="miner")
    failed = to_state(journal, "abandoned", kind="miner")
    assert journal.assign_epoch(4, [*not_eligible, ok, failed]) == 2
    assert ids(journal.epoch_rows(4)) == sorted([ok, failed])
    for rid in not_eligible[:-1]:
        assert journal.get(rid)["epoch_index"] is None


def test_a_row_that_settles_late_goes_to_a_later_epoch(journal):
    early = to_state(journal, "settled", kind="miner")
    late = to_state(journal, "usage_known", kind="miner")
    assert journal.assign_epoch(1, ids(journal.unassigned_miner_rows())) == 1
    journal.settled(late, 10)
    assert ids(journal.unassigned_miner_rows()) == [late]
    assert journal.assign_epoch(2, [late, early]) == 1
    assert journal.get(early)["epoch_index"] == 1 and journal.get(late)["epoch_index"] == 2


def test_before_ms_and_limit(journal, clock):
    first = to_state(journal, "settled", kind="miner")
    clock.advance(10)
    cut = clock.ms
    second = to_state(journal, "settled", kind="miner")
    clock.advance(10)
    third = to_state(journal, "rejected", kind="miner")
    assert ids(journal.unassigned_miner_rows(before_ms=cut)) == [first]
    assert ids(journal.unassigned_miner_rows(limit=2)) == [first, second]
    assert ids(journal.unassigned_miner_rows()) == [first, second, third]


def test_assignment_is_one_transaction(db_path, clock):
    armed = []

    def fault(point):
        if armed and point == "assign_epoch:before_commit":
            raise RuntimeError("crash before the commit")

    with SqliteJournal(db_path, clock=clock, _fault=fault) as j:
        rows = []
        for _ in range(5):
            o = make_open(kind="miner")
            j.open(o)
            j.usage_known(o.request_id, *amounts("miner"))
            j.settled(o.request_id, 1)
            rows.append(o.request_id)
        armed.append(True)
        with pytest.raises(RuntimeError):
            j.assign_epoch(9, rows)
        assert j.epoch_rows(9) == [] and len(j.unassigned_miner_rows()) == 5
        armed.clear()
        assert j.assign_epoch(9, rows) == 5


@pytest.mark.parametrize("bad", [1.0, 2.5, True, -1, "3", None])
def test_epoch_index_must_be_a_non_negative_integer(journal, bad):
    rid = to_state(journal, "settled", kind="miner")
    with pytest.raises(MoneyError):
        journal.assign_epoch(bad, [rid])
    assert journal.get(rid)["epoch_index"] is None
