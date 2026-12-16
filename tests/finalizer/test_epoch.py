"""Closing an epoch and the finalizer's durable state."""

from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from fugal_gateway.finalizer.artifact import aggregate
from fugal_gateway.finalizer.clock import FakeEpochClock
from fugal_gateway.finalizer.epoch import (
    BUILT,
    CARRIED,
    CLOSED,
    CLOSING,
    CONFLICT,
    DROPPED,
    LATE,
    PUBLISHED,
    EpochRecord,
    FinalizerState,
    StateError,
    close_epoch,
)

from .helpers import ALICE, BOB, serve

CLOCK = FakeEpochClock(100)


@pytest.fixture
def state(tmp_path):
    return FinalizerState(tmp_path / "state")


def ids(rows) -> set[str]:
    return {r["request_id"] for r in rows}


def test_closing_assigns_every_finished_miner_row_and_nothing_else(journal, state):
    settled = serve(journal, earn_pico=5_000)
    rejected = serve(journal, earn_pico=6_000, state="rejected")
    abandoned = serve(journal, state="abandoned")
    rec = close_epoch(journal, state, CLOCK, 10)
    assert (rec.status, rec.rows, rec.epoch_id) == (CLOSED, 3, "e00000010")
    assert ids(journal.epoch_rows(10)) == {settled, rejected, abandoned}
    assert journal.unassigned_miner_rows(include_abandoned=True) == []


def test_a_row_that_settles_after_its_epoch_closed_rolls_into_the_next(journal, state):
    first = serve(journal, earn_pico=5_000)
    close_epoch(journal, state, CLOCK, 10)
    late_row = serve(journal, earn_pico=7_000)
    close_epoch(journal, state, CLOCK, 11)
    assert ids(journal.epoch_rows(10)) == {first}
    assert ids(journal.epoch_rows(11)) == {late_row}


def test_closing_twice_changes_nothing(journal, state):
    first = serve(journal, earn_pico=5_000)
    rec = close_epoch(journal, state, CLOCK, 10)
    serve(journal, earn_pico=7_000)  # arrives after the close
    again = close_epoch(journal, state, CLOCK, 10)
    assert again == rec
    assert ids(journal.epoch_rows(10)) == {first}
    assert len(journal.unassigned_miner_rows()) == 1
    # A restarted process sees the same thing.
    assert close_epoch(journal, FinalizerState(state.root), CLOCK, 10) == rec
    assert ids(journal.epoch_rows(10)) == {first}


def test_an_empty_epoch_closes_with_no_rows(journal, state):
    rec = close_epoch(journal, state, CLOCK, 10)
    assert (rec.status, rec.rows) == (CLOSED, 0)
    assert journal.epoch_rows(10) == []


def test_a_crash_between_the_assignment_and_the_record_is_finished_on_restart(journal, state):
    a = serve(journal, earn_pico=5_000)
    # The process wrote its intent, assigned the rows, and died before saying "closed".
    state.put(EpochRecord(epoch_index=10, epoch_id="e00000010", status=CLOSING))
    journal.assign_epoch(10, [a])
    b = serve(journal, earn_pico=7_000)  # nothing was built yet, so this may still join
    rec = close_epoch(journal, FinalizerState(state.root), CLOCK, 10)
    assert (rec.status, rec.rows) == (CLOSED, 2)
    assert ids(journal.epoch_rows(10)) == {a, b}


def test_a_journal_failure_leaves_the_epoch_unclosed(journal, state):
    serve(journal, earn_pico=5_000)

    class Broken:
        def __getattr__(self, name):
            return getattr(journal, name)

        def assign_epoch(self, epoch_index, request_ids):
            raise RuntimeError("journal busy")

    with pytest.raises(RuntimeError):
        close_epoch(Broken(), state, CLOCK, 10)
    assert state.get(10).status == CLOSING
    assert journal.epoch_rows(10) == []
    assert close_epoch(journal, state, CLOCK, 10).rows == 1  # the retry finishes it


def test_rows_in_an_epoch_the_state_has_never_heard_of_are_refused(journal, tmp_path):
    a = serve(journal, earn_pico=5_000)
    close_epoch(journal, FinalizerState(tmp_path / "state"), CLOCK, 10)
    # The state directory is lost. A fresh one must not close epoch 10 a second time.
    fresh = FinalizerState(tmp_path / "new-state")
    serve(journal, earn_pico=7_000)
    with pytest.raises(StateError, match="lost or replaced"):
        close_epoch(journal, fresh, CLOCK, 10)
    assert ids(journal.epoch_rows(10)) == {a}
    assert fresh.get(10) is None


def test_each_row_is_in_exactly_one_epoch_under_concurrent_settlement_and_closing(journal, state):
    """Requests keep finishing on other threads while epochs are being closed."""
    per_thread, threads_n = 40, 3
    served: list[tuple[str, int]] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(per_thread):
                earn = 1_000 * (n + 1) + i  # distinct amounts, none a whole nanodollar multiple
                state_ = "abandoned" if i % 7 == 6 else ("rejected" if i % 5 == 4 else "settled")
                rid = serve(journal, hotkey=(ALICE, BOB)[n % 2], earn_pico=earn, state=state_)
                with lock:
                    served.append((rid, earn // 1000 if state_ == "settled" else 0))
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(threads_n)]
    for t in threads:
        t.start()
    epoch = 0
    while any(t.is_alive() for t in threads):
        close_epoch(journal, state, CLOCK, epoch)
        epoch += 1
    for t in threads:
        t.join()
    close_epoch(journal, state, CLOCK, epoch)  # whatever finished after the last close
    assert not errors
    assert epoch >= 1  # epochs really were closed while requests were finishing

    seen: dict[str, int] = {}
    total = 0
    for e in range(epoch + 1):
        rows = journal.epoch_rows(e)
        assert state.get(e).rows == len(rows)
        for r in rows:
            assert r["request_id"] not in seen, "a row is in two epochs"
            assert r["epoch_index"] == e
            seen[r["request_id"]] = e
        total += sum(
            a["earnings_ndollars"]
            for a in aggregate(rows, epoch_id=CLOCK.epoch_id(e), epoch_index=e)
        )
    assert set(seen) == {rid for rid, _ in served}  # every row, exactly once
    assert len(served) == per_thread * threads_n
    assert journal.unassigned_miner_rows(include_abandoned=True) == []
    assert total == sum(nano for _, nano in served)  # every nanodollar, exactly once


# --------------------------------------------------------------------------- state


def rec(index: int, status: str, **over) -> EpochRecord:
    return EpochRecord(epoch_index=index, epoch_id=CLOCK.epoch_id(index), status=status, **over)


def test_state_survives_a_restart(state):
    state.put(rec(10, LATE, rows=3))
    state.put(
        rec(
            11,
            BUILT,
            rows=1,
            carried_from=(10,),
            published_at_block=1203,
            manifest_sha256="ab" * 32,
        )
    )
    again = FinalizerState(state.root)
    assert again.records() == state.records()
    assert again.get(11).carried_from == (10,)
    assert again.last_index() == 11
    assert again.lowest_open().epoch_index == 11
    assert FinalizerState(state.root / "elsewhere").last_index() is None


def test_pending_carry_is_late_epochs_with_rows_not_yet_taken(state):
    state.put(rec(8, LATE, rows=2))
    state.put(rec(9, LATE, rows=0))  # nothing to carry
    state.put(rec(10, LATE, rows=3))
    state.put(rec(11, CLOSED, rows=1))
    assert [r.epoch_index for r in state.pending_carry()] == [8, 10]
    state.mark_published(replace(state.get(11), status=BUILT, carried_from=(8, 10)))
    assert state.pending_carry() == []
    assert state.get(8).status == CARRIED and state.get(8).published_in == 11
    assert state.get(10).status == CARRIED
    assert state.get(9).status == LATE


def test_a_crash_between_published_and_carried_is_repaired_on_load(state):
    state.put(rec(10, LATE, rows=3))
    # Only the one atomic write happened: epoch 11 is published and says it carried 10.
    state.put(rec(11, PUBLISHED, rows=1, carried_from=(10,)))
    assert state.pending_carry() == []  # already not pending: the published record decides
    again = FinalizerState(state.root)
    assert again.get(10).status == CARRIED and again.get(10).published_in == 11
    assert again.pending_carry() == []


def test_a_conflicted_epochs_carried_epochs_are_taken_after_a_restore_from_backup(state):
    # Epoch 11 was built carrying late epoch 10, then found a different artifact in the
    # store and went to conflict. The backup was taken before 10 was ever marked, so after
    # the restore 10 is still LATE on disk.
    state.put(rec(10, LATE, rows=3))
    state.put(
        rec(
            11,
            CONFLICT,
            rows=1,
            carried_from=(10,),
            published_at_block=1203,
            manifest_sha256="ab" * 32,
        )
    )
    state.put(rec(12, CLOSED, rows=2))
    restored = FinalizerState(state.root)
    assert restored.get(10).status == LATE
    assert restored.pending_carry() == []  # 10 may already be paid: never carried again
    assert state.pending_carry() == []


@pytest.mark.parametrize("status", [PUBLISHED, CARRIED, DROPPED])
def test_a_settled_record_never_changes(state, status):
    state.put(rec(10, LATE, rows=3))
    final = state.put(rec(10, status, rows=3))
    assert state.put(final) == final  # the same again is fine
    with pytest.raises(StateError, match="does not change"):
        state.put(replace(final, status=LATE))
    with pytest.raises(StateError):
        state.put(replace(final, rows=4))


def test_a_damaged_record_stops_the_finalizer_rather_than_being_skipped(state):
    state.put(rec(10, CLOSED, rows=3))
    (state.root / "epochs" / "0000000010.json").write_bytes(b"{not json")
    with pytest.raises(StateError, match="unreadable"):
        FinalizerState(state.root)
    (state.root / "epochs" / "0000000010.json").write_bytes(rec(11, CLOSED).to_bytes())
    with pytest.raises(StateError, match="another epoch"):
        FinalizerState(state.root)


def test_built_files_round_trip_and_missing_ones_are_an_error(state, signer):
    from .test_artifact import build

    files = dict(build(signer, []).files)
    state.save_artifact("e00000010", files)
    assert FinalizerState(state.root).load_artifact("e00000010") == files
    (state.root / "artifacts" / "e00000010" / "manifest.sig").unlink()
    with pytest.raises(StateError, match="missing"):
        state.load_artifact("e00000010")
    with pytest.raises(StateError):
        state.save_artifact("e00000010", {"manifest.json": b""})
