"""The job, end to end: journal -> closed epoch -> signed artifact -> store."""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path

import pytest

from fugal_gateway.chain.substrate import SourcedPoolInputs
from fugal_gateway.finalizer import FakeEpochClock, FinalizerConfig, FinalizerState
from fugal_gateway.finalizer.artifact import (
    AGGREGATED,
    FINALIZED,
    MANIFEST,
    SUMMARY,
    UPLOAD_ORDER,
    build_artifact,
    check_artifact,
)
from fugal_gateway.finalizer.epoch import (
    BUILT,
    CARRIED,
    CLOSED,
    CONFLICT,
    DROPPED,
    LATE,
    PUBLISHED,
    close_epoch,
)
from fugal_gateway.finalizer.job import DEFAULT_SOURCES
from tests.fakes.chain import FakeChain

from .helpers import (
    ALICE,
    BOB,
    CHARLIE,
    NETUID,
    POOL,
    TEST_SEED,
    Crash,
    Env,
    RecordingPublisher,
    serve,
)
from .test_sign import secrets_of

E10 = "e00000010"
KEYS_10 = [f"inference/v1/{E10}/{name}" for name in UPLOAD_ORDER]


def summary_of(env: Env, index: int) -> dict:
    return json.loads(env.store.stored(env.epoch_id(index))[SUMMARY])


def rows_of(env: Env, index: int) -> list[dict]:
    body = env.store.stored(env.epoch_id(index))[AGGREGATED]
    return [json.loads(line) for line in body.splitlines()]


def late_epoch(env: Env, index: int, **rows) -> None:
    """Epoch ``index`` ends while the control process is away: by the time the job runs
    its cutoff has passed."""
    if rows:
        serve(env.journal, **rows)
    env.head_to(100 * (index + 1) + 50)
    result = env.finalizer().tick()
    assert (index, "late") in result.actions(), result


# ------------------------------------------------------------------- the happy path


def test_an_epoch_is_closed_and_published_once_the_finalized_head_reaches_its_end(env):
    serve(env.journal, hotkey=ALICE, earn_pico=1_234_567, tokens=(100, 20))
    serve(env.journal, hotkey=BOB, earn_pico=2_000_999, tokens=(30, 7))
    env.head_to(1100)  # the first block of epoch 11: epoch 10 is over
    result = env.finalizer().tick()

    assert result.ok and result.head_block == 1100 and result.error is None
    assert result.actions() == [(10, "closed"), (10, "published")]
    assert result.outcomes[-1].rows == 2 and result.outcomes[-1].total_ndollars == 1_234 + 2_000
    assert env.store.puts == KEYS_10

    files = env.store.stored(E10)
    summary = check_artifact(files, public_key=env.signer.public_key, netuid=NETUID, epoch_index=10)
    assert summary["pinned_block"] == 1100  # the first block of E+1
    assert summary["pinned_block_hash"] == env.chain.block_hash(1100)
    assert summary["total_earnings_ndollars"] == 3_234 and summary["rows"] == 2
    assert summary["carried_from"] == []
    assert summary["sources"] == DEFAULT_SOURCES
    for field in (
        "emission_alpha_rao",
        "miner_share_ppb",
        "mech_split_u16",
        "alpha_price_tao_ppb",
        "tao_usd_micro",
    ):
        assert summary[field] == getattr(POOL, field)
    manifest = json.loads(files[MANIFEST])
    assert manifest["published_at_block"] == 1100 and manifest["key_id"] == env.signer.key_id
    # The pool inputs were read at the pinned block, for mechanism 1.
    assert ("pool_inputs", NETUID, 1, 1100) in env.chain.calls
    assert env.unassigned() == 0


def test_nothing_happens_before_the_finalized_head_reaches_the_boundary(env):
    serve(env.journal, earn_pico=5_000)
    env.config = FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=80, first_epoch=10)
    job = env.finalizer()
    for head in (1050, 1098, 1099):  # epoch 10's last block is 1099: not over until 1100
        env.head_to(head)
        result = job.tick()
        assert result.ok and result.outcomes == () and result.head_block == head
    assert env.unassigned() == 1 and env.journal.epoch_rows(10) == []
    assert env.store.puts == []
    assert list((env.state_dir / "epochs").iterdir()) == []
    # The only thing ever asked of the chain was its FINALIZED head.
    assert {c[0] for c in env.chain.calls} == {"finalized_head"}

    env.head_to(1100)
    assert job.tick().actions() == [(10, "closed"), (10, "published")]


def test_the_job_never_reads_state_past_the_finalized_head(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1103)
    env.finalizer().tick()
    for call in env.chain.calls:
        if call[0] == "pool_inputs":
            assert call[-1] <= 1103
    assert summary_of(env, 10)["pinned_block"] == 1100
    assert json.loads(env.store.stored(E10)[MANIFEST])["published_at_block"] == 1103


def test_an_epoch_with_no_miner_rows_publishes_an_empty_artifact(env):
    env.head_to(1100)
    result = env.finalizer().tick()
    assert result.actions() == [(10, "closed"), (10, "published")]
    files = env.store.stored(E10)
    assert files[AGGREGATED] == b""
    summary = check_artifact(files, public_key=env.signer.public_key)
    assert summary["rows"] == 0 and summary["total_earnings_ndollars"] == 0
    assert summary["pool_ndollars"] > 0  # the pool is still stated: "nothing earned", not "missing"
    assert FINALIZED in files


def test_consecutive_epochs_each_get_their_own_rows(env):
    serve(env.journal, hotkey=ALICE, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    job.tick()
    serve(env.journal, hotkey=BOB, earn_pico=7_000)  # settles during epoch 11
    assert job.tick().outcomes == ()  # nothing new is due
    env.head_to(1200)
    assert job.tick().actions() == [(11, "closed"), (11, "published")]
    assert [r["miner_hotkey"] for r in rows_of(env, 10)] == [ALICE]
    assert [r["miner_hotkey"] for r in rows_of(env, 11)] == [BOB]
    assert summary_of(env, 11)["pinned_block"] == 1200


def test_what_the_chain_reader_says_of_its_prices_reaches_the_summary(env):
    sourced = SourcedPoolInputs(
        emission_alpha_rao=360_000_000_000,
        miner_share_ppb=410_002_288,
        mech_split_u16=13_107,
        alpha_price_tao_ppb=2_662_671,
        tao_usd_micro=183_265_960,
        sources={
            "price_alpha_spot_ppb": "2338957",
            "price_alpha_moving_ppb": "2662671",
            "price_alpha_rule": "max_spot_moving/1",
        },
    )
    env.chain.set_pool_inputs(NETUID, 1, sourced, block=1100)
    env.head_to(1100)
    env.finalizer().tick()
    summary = summary_of(env, 10)
    assert summary["sources"] == {**DEFAULT_SOURCES, **sourced.sources}
    assert summary["alpha_price_tao_ppb"] == 2_662_671
    assert summary["pool_alpha_rao"] == 29_520_164_736


# ----------------------------------------------------------- idempotence and restart


def test_running_again_and_restarting_reproduce_the_same_bytes(env):
    serve(env.journal, hotkey=ALICE, earn_pico=1_234_567)
    serve(env.journal, hotkey=BOB, earn_pico=999, state="rejected")
    serve(env.journal, hotkey=BOB, state="abandoned")
    env.head_to(1101)
    first = env.finalizer()
    first.tick()
    published = env.store.stored(E10)
    assert len(published) == 5

    # More requests finish, time passes, and the job runs again: epoch 10 does not change.
    serve(env.journal, hotkey=CHARLIE, earn_pico=50_000)
    env.head_to(1110)
    assert first.tick().outcomes == ()
    assert first.artifact_files(10) == published

    # A restarted process (new objects over the same journal, state and store).
    restarted = env.finalizer()
    assert restarted.tick().outcomes == ()
    assert restarted.artifact_files(10) == published
    assert env.store.stored(E10) == published and env.store.puts == KEYS_10

    # Closing epoch 10 again is a no-op, and building it again from the journal gives
    # the same bytes: same rows, same pinned block, same published_at_block.
    record = close_epoch(env.journal, FinalizerState(env.state_dir), env.clock, 10)
    assert (record.status, record.rows, record.published_at_block) == (PUBLISHED, 3, 1101)
    rebuilt = build_artifact(
        netuid=NETUID,
        epoch_index=10,
        epoch_id=E10,
        journal_rows=env.journal.epoch_rows(10),
        pool=env.chain.pool_inputs(NETUID, 1, 1100),
        pinned_block=1100,
        pinned_block_hash=env.chain.block_hash(1100),
        published_at_block=record.published_at_block,
        carried_from=[],
        sources=env.config.sources,
        signer=env.signer,
    )
    assert dict(rebuilt.files) == published
    assert rebuilt.manifest_sha256 == record.manifest_sha256 == published[FINALIZED].decode()


def test_two_ticks_at_once_do_not_both_run(env):
    env.head_to(1100)
    job = env.finalizer()
    assert job._lock.acquire(blocking=False)
    try:
        result = job.tick()
    finally:
        job._lock.release()
    assert not result.ok and result.error == "busy" and env.store.puts == []
    assert job.tick().ok


# -------------------------------------------------------------- chain failure, retry


def test_a_chain_that_cannot_be_read_ends_the_tick_and_the_next_one_retries(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    env.chain.fail("finalized_head")
    result = job.tick()
    assert not result.ok and result.error == "ChainDown" and result.outcomes == ()
    assert env.unassigned() == 1 and env.store.puts == []
    assert job.tick().actions() == [(10, "closed"), (10, "published")]


def test_a_chain_failure_while_building_is_retried_without_duplicating_work(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    env.chain.fail("pool_inputs", times=2)

    result = job.tick()
    assert not result.ok
    assert result.actions() == [(10, "closed"), (10, "retry")]
    assert result.outcomes[-1].detail == "publish: ChainDown"
    assert env.store.puts == [] and len(env.journal.epoch_rows(10)) == 1

    serve(env.journal, earn_pico=9_000)  # must NOT slip into the already closed epoch
    env.head_to(1102)
    assert job.tick().actions() == [(10, "retry")]
    env.head_to(1104)
    result = job.tick()
    assert result.ok and result.actions() == [(10, "published")]
    assert env.store.puts == KEYS_10  # five puts in total, not five per attempt
    assert summary_of(env, 10)["total_earnings_ndollars"] == 5
    assert json.loads(env.store.stored(E10)[MANIFEST])["published_at_block"] == 1104
    assert env.unassigned() == 1


# ------------------------------------------------------------ storage failure, retry


def test_a_storage_failure_is_retried_with_the_same_bytes_and_no_duplicate_uploads(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()

    class FailThird(type(env.store)):
        def put(self, key, data):
            if len(self.puts) == 2 and not getattr(self, "failed", False):
                self.failed = True
                raise OSError("disk went away")
            super().put(key, data)

    env.store.__class__ = FailThird
    result = job.tick()
    assert not result.ok and result.actions() == [(10, "closed"), (10, "retry")]
    assert result.outcomes[-1].detail == "publish: OSError"
    assert env.store.puts == KEYS_10[:2]
    assert FINALIZED not in env.store.stored(E10)  # not published yet
    built = job.artifact_files(10)

    env.head_to(1107)  # time has passed; the artifact must not be rebuilt
    result = job.tick()
    assert result.ok and result.actions() == [(10, "published")]
    assert env.store.puts == KEYS_10  # each file was uploaded exactly once
    assert env.store.stored(E10) == built
    assert json.loads(built[MANIFEST])["published_at_block"] == 1100
    assert [c for c in env.chain.calls if c[0] == "pool_inputs"] == [
        ("pool_inputs", NETUID, 1, 1100)
    ]


def test_a_store_that_cannot_even_be_read_is_retried(env):
    env.head_to(1100)
    job = env.finalizer()
    env.store.fail_gets = 1
    assert job.tick().actions() == [(10, "closed"), (10, "retry")]
    assert job.tick().actions() == [(10, "published")]
    assert env.store.puts == KEYS_10


# ------------------------------------------------------------------ crash recovery


@pytest.mark.parametrize("crash_at", range(5))
def test_a_crash_before_each_file_is_recovered_by_the_restarted_job(env, crash_at):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.crash_at = crash_at
    with pytest.raises(Crash):
        env.finalizer().tick()
    assert FINALIZED not in env.store.stored(E10)
    assert env.store.puts == KEYS_10[:crash_at]

    env.store.crash_at = None
    serve(env.journal, earn_pico=9_000)  # finished while the process was down
    env.head_to(1105)
    restarted = env.finalizer()
    assert restarted.tick().actions() == [(10, "published")]
    files = env.store.stored(E10)
    check_artifact(files, public_key=env.signer.public_key, epoch_index=10)
    assert env.store.puts == KEYS_10 and env.store.puts[-1].endswith("/_FINALIZED")
    assert files == restarted.artifact_files(10)
    assert summary_of(env, 10)["total_earnings_ndollars"] == 5  # the later row waits for epoch 11
    assert json.loads(files[MANIFEST])["published_at_block"] == 1100


def test_a_crash_after_finalized_but_before_the_state_knew_is_not_published_twice(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.crash_after = 4  # dies right after _FINALIZED lands
    with pytest.raises(Crash):
        env.finalizer().tick()
    assert FinalizerState(env.state_dir).get(10).status == BUILT
    env.store.crash_after = None
    assert env.finalizer().tick().actions() == [(10, "already_published")]
    assert FinalizerState(env.state_dir).get(10).status == PUBLISHED
    assert env.store.puts == KEYS_10


def test_published_then_crashed_then_past_the_cutoff_is_published_not_carried(env):
    """The dangerous one: `_FINALIZED` is in the store, the state still says `built`, and
    by the time the process is back the cutoff has passed. The rows must not be paid again
    in the next artifact."""
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.crash_after = 4
    with pytest.raises(Crash):
        env.finalizer().tick()
    env.store.crash_after = None

    env.head_to(1250)  # epoch 10's cutoff (1120) and epoch 11's (1220) are both gone
    result = env.finalizer().tick()
    assert result.actions() == [(11, "closed"), (10, "already_published"), (11, "late")]
    assert FinalizerState(env.state_dir).get(10).status == PUBLISHED

    serve(env.journal, earn_pico=7_000)
    env.head_to(1300)
    env.finalizer().tick()
    assert summary_of(env, 12)["carried_from"] == []  # 10 is not carried; 11 had no rows
    assert summary_of(env, 12)["total_earnings_ndollars"] == 7


def test_a_crash_between_building_and_recording_just_builds_again(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    job._state.save_artifact = lambda *a, **k: (_ for _ in ()).throw(Crash())
    with pytest.raises(Crash):
        job.tick()
    assert FinalizerState(env.state_dir).get(10).status == CLOSED and env.store.puts == []
    assert env.finalizer().tick().actions() == [(10, "published")]


def test_an_unreadable_built_artifact_is_rebuilt_if_nothing_was_published(env, caplog):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.crash_at = 0
    with pytest.raises(Crash):
        env.finalizer().tick()
    env.store.crash_at = None
    (env.state_dir / "artifacts" / E10 / "manifest.json").write_bytes(b"{}")
    caplog.set_level(logging.ERROR)
    assert env.finalizer().tick().actions() == [(10, "published")]
    assert "building it again" in caplog.text
    check_artifact(env.store.stored(E10), public_key=env.signer.public_key)


# --------------------------------------------------------------- immutability


def test_a_finalized_epoch_in_the_store_that_is_not_ours_is_a_conflict(env, caplog):
    # Someone (another writer, an old backup) already finalized epoch 10 with other bytes.
    other = build_artifact(
        netuid=NETUID,
        epoch_index=10,
        epoch_id=E10,
        journal_rows=[],
        pool=POOL,
        pinned_block=1100,
        pinned_block_hash=env.chain.block_hash(1100),
        published_at_block=1119,
        carried_from=[],
        sources={},
        signer=env.signer,
    )
    for name in UPLOAD_ORDER:
        env.store.inner.put(f"inference/v1/{E10}/{name}", other.files[name])
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    caplog.set_level(logging.ERROR)
    result = env.finalizer().tick()

    assert not result.ok and result.actions() == [(10, "closed"), (10, "conflict")]
    assert "REFUSED" in caplog.text and "DIFFERENT content" in caplog.text
    assert (
        env.store.stored(E10) == dict(other.files) and env.store.puts == []
    )  # nothing overwritten
    assert FinalizerState(env.state_dir).get(10).status == CONFLICT

    # Its rows are not carried: the other artifact may already have paid them.
    env.head_to(1200)
    assert env.finalizer().tick().actions() == [(11, "closed"), (11, "published")]
    assert summary_of(env, 11)["carried_from"] == []


# ------------------------------------------------------------- late rule and carry


def test_an_epoch_past_its_cutoff_is_not_published_and_its_rows_carry(env, caplog):
    serve(env.journal, hotkey=ALICE, earn_pico=5_000, tokens=(10, 1))
    serve(env.journal, hotkey=BOB, earn_pico=3_000, state="abandoned")
    env.head_to(1100)
    job = env.finalizer()
    # The store is down from the epoch's end until its cutoff: first block of epoch 12
    # (1200) minus the margin (80) = 1120.
    env.store.fail_gets = 10**6
    assert job.tick().actions() == [(10, "closed"), (10, "retry")]
    env.head_to(1119)
    assert job.tick().actions() == [(10, "retry")]  # still on time, still trying

    env.store.fail_gets = 0
    env.store.fail_puts = 10**6  # the store answers reads again, but takes no writes
    env.head_to(1120)
    caplog.set_level(logging.WARNING)
    result = job.tick()
    assert result.actions() == [(10, "late")]
    assert "LATE" in caplog.text
    assert env.store.stored(E10) == {} and env.store.puts == []  # nothing, ever, for epoch 10
    assert FinalizerState(env.state_dir).get(10).status == LATE

    env.store.fail_puts = 0
    serve(env.journal, hotkey=ALICE, earn_pico=7_000, tokens=(5, 5))
    serve(env.journal, hotkey=CHARLIE, earn_pico=2_000)
    env.head_to(1200)
    assert job.tick().actions() == [(11, "closed"), (11, "published")]
    assert env.store.stored(E10) == {}  # still nothing: it is NOT published late

    summary = summary_of(env, 11)
    assert summary["carried_from"] == [E10]
    assert summary["epoch_id"] == "e00000011" and summary["pinned_block"] == 1200
    rows = {r["miner_hotkey"]: r for r in rows_of(env, 11)}
    # Alice's two epochs are one row; every row carries the publishing epoch's id.
    assert rows[ALICE]["earnings_ndollars"] == 5 + 7
    assert (rows[ALICE]["input_tokens"], rows[ALICE]["output_tokens"]) == (15, 6)
    assert rows[ALICE]["successful_requests"] == 2
    assert rows[BOB]["failed_requests"] == 1 and rows[BOB]["earnings_ndollars"] == 0
    assert rows[CHARLIE]["earnings_ndollars"] == 2
    assert {r["epoch_id"] for r in rows.values()} == {"e00000011"}
    assert summary["total_earnings_ndollars"] == 14
    state = FinalizerState(env.state_dir)
    assert state.get(10).status == CARRIED and state.get(10).published_in == 11
    assert state.get(11).carried_from == (10,)

    # ...and epoch 10 is carried once only.
    env.head_to(1300)
    job.tick()
    assert summary_of(env, 12)["carried_from"] == []
    assert summary_of(env, 12)["total_earnings_ndollars"] == 0


def test_the_cutoff_is_the_next_boundary_minus_the_margin(env):
    env.head_to(1119)  # the last block that is on time for epoch 10 (cutoff 1120)
    assert env.finalizer().tick().actions() == [(10, "closed"), (10, "published")]
    env.head_to(1220)  # exactly epoch 11's cutoff: too late
    assert env.finalizer().tick().actions() == [(11, "closed"), (11, "late")]


def test_the_default_margin_is_60_blocks():
    assert FinalizerConfig(netuid=NETUID).cutoff_margin_blocks == 60


def test_a_margin_that_leaves_no_time_is_reported_not_obeyed(env):
    env.config = FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=100)
    env.head_to(1100)
    result = env.finalizer().tick()
    assert not result.ok and result.actions() == [(10, "closed"), (10, "retry")]
    assert env.store.puts == []


def test_no_valid_pool_at_the_pinned_block_means_no_artifact_and_the_epoch_carries(env):
    """E.g. the chain's TAO/USD feed is stale at the pinned block: the reader raises on
    every attempt, the cutoff passes, the rows go out with the next epoch."""
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    env.chain.fail("pool_inputs", times=10**6)
    for head in (1100, 1110, 1119):
        env.head_to(head)
        assert (10, "retry") in job.tick().actions()
    env.head_to(1120)
    assert job.tick().actions() == [(10, "late")]
    env.chain.fail("pool_inputs", times=0)
    env.head_to(1200)
    assert job.tick().actions() == [(11, "closed"), (11, "published")]
    assert summary_of(env, 11)["carried_from"] == [E10]
    assert summary_of(env, 11)["total_earnings_ndollars"] == 5
    assert env.store.stored(E10) == {}


def test_a_late_epoch_with_no_rows_is_not_listed(env):
    late_epoch(env, 10)  # no rows
    late_epoch(env, 11, hotkey=ALICE, earn_pico=4_000)
    env.head_to(1300)
    assert env.finalizer().tick().actions() == [(12, "closed"), (12, "published")]
    assert summary_of(env, 12)["carried_from"] == ["e00000011"]


def test_downtime_across_several_epochs_keeps_the_backlog(env):
    """The control process was away for epochs 10 to 13. The backlog lands in the first
    epoch closed; the empty ones in between take no carry slot."""
    serve(env.journal, hotkey=ALICE, earn_pico=5_000)
    serve(env.journal, hotkey=BOB, earn_pico=6_000)
    env.config = FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=80, first_epoch=10)
    env.head_to(1505)  # inside epoch 15: epochs 10..14 are due, only 14 is on time
    result = env.finalizer().tick()
    assert result.actions() == [
        (10, "closed"), (11, "closed"), (12, "closed"), (13, "closed"), (14, "closed"),
        (10, "late"), (11, "late"), (12, "late"), (13, "late"), (14, "published"),
    ]  # fmt: skip
    summary = summary_of(env, 14)
    assert summary["carried_from"] == [E10]
    assert summary["total_earnings_ndollars"] == 11
    assert [k for k in env.store.puts if "_FINALIZED" in k] == ["inference/v1/e00000014/_FINALIZED"]


def test_at_most_three_epochs_are_carried_and_the_oldest_dollars_are_dropped_loudly(env, caplog):
    late_epoch(env, 10, hotkey=ALICE, earn_pico=1_000_000)
    serve(env.journal, hotkey=BOB, earn_pico=500_500)  # also epoch 11
    late_epoch(env, 11, hotkey=ALICE, earn_pico=2_000_000)
    late_epoch(env, 12, hotkey=BOB, earn_pico=4_000_000)
    late_epoch(env, 13, hotkey=ALICE, earn_pico=8_000_000)
    late_epoch(env, 14, hotkey=CHARLIE, earn_pico=16_000_000)
    assert env.store.puts == []

    serve(env.journal, hotkey=ALICE, earn_pico=32_000_000)
    env.head_to(1600)  # epoch 15 ends, and this time the job is there
    caplog.clear()
    caplog.set_level(logging.ERROR)
    result = env.finalizer().tick()

    # Five late epochs were waiting; three fit. The two OLDEST are given up.
    assert result.actions() == [(15, "closed"), (10, "dropped"), (11, "dropped"), (15, "published")]
    assert not result.ok  # a person should look
    dropped = {o.epoch_index: o.total_ndollars for o in result.outcomes if o.action == "dropped"}
    assert dropped == {10: 1_000, 11: 2_000 + 500}

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    first, second = (r.getMessage() for r in errors)
    assert "DROPPED epoch e00000010" in first and "1000 nanodollars" in first
    assert f"{ALICE}=1000" in first
    assert "DROPPED epoch e00000011" in second and "2500 nanodollars" in second
    assert f"{ALICE}=2000" in second and f"{BOB}=500" in second

    summary = summary_of(env, 15)
    assert summary["carried_from"] == ["e00000012", "e00000013", "e00000014"]  # oldest first
    assert summary["total_earnings_ndollars"] == 4_000 + 8_000 + 16_000 + 32_000
    check_artifact(env.store.stored("e00000015"), public_key=env.signer.public_key)

    state = FinalizerState(env.state_dir)
    assert [state.get(i).status for i in range(10, 16)] == [
        DROPPED, DROPPED, CARRIED, CARRIED, CARRIED, PUBLISHED,
    ]  # fmt: skip
    assert state.get(11).dropped_ndollars == 2_500
    assert state.pending_carry() == []

    # Dropped means dropped: the next artifact carries nothing.
    env.head_to(1700)
    env.finalizer().tick()
    assert summary_of(env, 16)["carried_from"] == []
    assert summary_of(env, 16)["total_earnings_ndollars"] == 0


def test_exactly_three_late_epochs_are_all_carried(env, caplog):
    late_epoch(env, 10, hotkey=ALICE, earn_pico=1_000_000)
    late_epoch(env, 11, hotkey=ALICE, earn_pico=2_000_000)
    late_epoch(env, 12, hotkey=ALICE, earn_pico=4_000_000)
    env.head_to(1400)
    caplog.set_level(logging.ERROR)
    result = env.finalizer().tick()
    assert result.ok and result.actions() == [(13, "closed"), (13, "published")]
    assert summary_of(env, 13)["carried_from"] == [E10, "e00000011", "e00000012"]
    assert summary_of(env, 13)["total_earnings_ndollars"] == 7_000
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


# --------------------------------------------------------------------- lost state


def test_a_lost_state_directory_is_refused_for_an_epoch_that_already_has_rows(env, tmp_path):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.finalizer().tick()
    env.state_dir = tmp_path / "fresh-state"  # the old one is gone
    serve(env.journal, earn_pico=7_000)
    result = env.finalizer().tick()
    assert not result.ok and result.actions() == [(10, "retry")]
    assert result.outcomes[0].detail == "close: StateError"
    assert len(env.journal.epoch_rows(10)) == 1 and env.store.puts == KEYS_10
    # With the operator's say-so the job moves on from the next epoch.
    env.config = FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=80, first_epoch=11)
    env.head_to(1200)
    assert env.finalizer().tick().actions() == [(11, "closed"), (11, "published")]
    assert summary_of(env, 11)["total_earnings_ndollars"] == 7


# ------------------------------------------------------------------------ secrets


def test_the_private_key_is_never_in_logs_results_state_or_the_store(env, caplog):
    caplog.set_level(logging.DEBUG)
    serve(env.journal, earn_pico=5_000)
    results = []
    env.head_to(1100)
    job = env.finalizer()
    env.chain.fail("pool_inputs")
    results.append(job.tick())  # a failure path
    env.store.fail_puts = 1
    results.append(job.tick())  # another
    results.append(job.tick())  # published
    late_epoch(env, 11, earn_pico=1_000)  # a late path
    env.head_to(1300)
    results.append(env.finalizer().tick())
    assert (12, "published") in results[-1].actions()

    everything = caplog.text + repr(results) + repr(job) + repr(vars(job))
    for path in list(env.state_dir.rglob("*")) + list(env.store.root.rglob("*")):
        if path.is_file():
            everything += path.read_bytes().decode("utf-8", "replace")
    secrets = secrets_of(TEST_SEED) + [base64.b64encode(TEST_SEED).decode().rstrip("=")]
    assert len(caplog.records) > 5
    for secret in secrets:
        assert secret not in everything
    # The PUBLIC identity is what does appear.
    assert env.signer.key_id in everything


def test_a_built_epoch_is_not_called_late_while_the_store_cannot_be_asked(env):
    """Whether `_FINALIZED` made it is unknown while the store is down. Calling the epoch
    late then could pay its rows twice, so the job waits."""
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    env.store.fail_gets = 10**6
    job.tick()
    assert FinalizerState(env.state_dir).get(10).status == BUILT
    env.head_to(1150)  # past the cutoff, store still down
    assert job.tick().actions() == [(10, "retry")]
    assert FinalizerState(env.state_dir).get(10).status == BUILT
    env.store.fail_gets = 0
    assert job.tick().actions() == [(10, "late")]


# ----------------------------------------------------------------- example vector

EXAMPLE_DIR = Path(__file__).parent / "fixtures" / "example_epoch"
EXAMPLE_POOL = SourcedPoolInputs(
    emission_alpha_rao=360_000_000_000,
    miner_share_ppb=410_002_288,
    mech_split_u16=13_107,
    alpha_price_tao_ppb=2_662_671,
    tao_usd_micro=183_265_960,
    sources={
        "price_alpha_spot_ppb": "2338957",
        "price_alpha_moving_ppb": "2662671",
        "price_alpha_rule": "max_spot_moving/1",
    },
)


def example_artifact(tmp_path, journal, signer) -> dict[str, bytes]:
    """One complete artifact, the cross-check vector shared with the validator lane.

    Netuid 70, epochs of 360 blocks. Epoch 26699 missed its cutoff, so epoch 26700
    (pinned block 9,612,360, published at 9,612,363) carries it.
    """
    chain = FakeChain(head=9_611_700)
    chain.set_pool_inputs(NETUID, 1, EXAMPLE_POOL, block=0)
    env = Env(
        journal=journal,
        chain=chain,
        clock=FakeEpochClock(360),
        signer=signer,
        store=RecordingPublisher(tmp_path / "example-store"),
        state_dir=tmp_path / "example-state",
        config=FinalizerConfig(netuid=NETUID),
    )
    claude, gpt = "anthropic/claude-sonnet-4.5", "openai/gpt-5"
    # Epoch 26699: one request. The job only wakes after its cutoff (9,612,300).
    serve(journal, hotkey=ALICE, product=claude, earn_pico=1_234_567_891, tokens=(1200, 340))
    env.head_to(9_612_310)
    assert env.finalizer().tick().actions() == [(26699, "closed"), (26699, "late")]
    # Epoch 26700.
    serve(journal, hotkey=ALICE, product=claude, earn_pico=2_500_000_999, tokens=(900, 100))
    serve(journal, hotkey=ALICE, product=claude, earn_pico=999, tokens=(3, 1))  # rounds to 0
    serve(
        journal,
        hotkey=ALICE,
        product=gpt,
        provider="openai",
        earn_pico=7_000_000_500,
        tokens=(5000, 800),
    )
    serve(
        journal,
        hotkey=BOB,
        product=claude,
        provider="bedrock",
        earn_pico=3_333_333_333,
        tokens=(2000, 150),
        # Settled (fully collected). It was "rejected" when a rejected row still paid;
        # a rejected row now earns nothing, and the committed vector must not drift.
        worker="w2",
    )
    serve(journal, hotkey=BOB, product=claude, provider="bedrock", state="abandoned", worker="w2")
    serve(journal, hotkey=CHARLIE, product=gpt, provider="openai", state="abandoned", worker="w3")
    env.head_to(9_612_363)
    assert env.finalizer().tick().actions() == [(26700, "closed"), (26700, "published")]
    return env.store.stored("e00026700")


def test_example_vector(tmp_path, journal, signer):
    files = example_artifact(tmp_path, journal, signer)
    assert list(files) == list(UPLOAD_ORDER)
    summary = check_artifact(files, public_key=signer.public_key, netuid=70, epoch_index=26700)
    assert summary["carried_from"] == ["e00026699"]
    assert summary["pinned_block"] == 9_612_360
    # Alice/claude: 1_234_567 (carried) + 2_500_000 + 0; Alice/gpt: 7_000_000; Bob: 3_333_333.
    assert summary["total_earnings_ndollars"] == 1_234_567 + 2_500_000 + 0 + 7_000_000 + 3_333_333
    assert summary["rows"] == 4
    assert summary["pool_alpha_rao"] == 29_520_164_736
    # The committed copy is what the validator lane tests against: it must not drift.
    for name in UPLOAD_ORDER:
        assert files[name] == (EXAMPLE_DIR / name).read_bytes(), name
    assert (EXAMPLE_DIR / "public_key.hex").read_text().strip() == signer.public_key_hex
