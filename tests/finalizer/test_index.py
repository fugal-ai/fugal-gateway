"""The ledger index (``inference/v1/index.json``): the published epochs, newest first, for
the site's /ledger page. Not signed, not part of any artifact; a failed write never
touches an epoch's publication."""

from __future__ import annotations

import json
import logging

import pytest

from fugal_gateway.finalizer import FinalizerState, LocalDirPublisher
from fugal_gateway.finalizer.artifact import FINALIZED
from fugal_gateway.finalizer.epoch import PUBLISHED, EpochRecord
from fugal_gateway.finalizer.job import INDEX_KEY, INDEX_MAX, index_bytes

from .helpers import NETUID, Crash, serve
from .test_job import E10, KEYS_10, late_epoch

# The site's own fixtures (fugal-web, branch site/ledger,
# scripts/tests/fixtures/ledger/index/one.json and empty.json), byte for byte.
SITE_ONE = (
    b'{"epochs":[{"epoch_id":"e00023839","epoch_index":23839}],"mechid":1,"netuid":552,'
    b'"schema":"fugal.inference.index/1"}'
)


def rec(index: int, status: str = PUBLISHED) -> EpochRecord:
    return EpochRecord(epoch_index=index, epoch_id=f"e{index:08d}", status=status)


def index_in(env) -> dict | None:
    data = env.store.inner.get(INDEX_KEY)
    return None if data is None else json.loads(data)


def test_the_bytes_are_the_sites_shape_exactly():
    assert index_bytes(552, [rec(23839)]) == SITE_ONE
    assert index_bytes(552, []) is None  # nothing published: no file (the site's "none yet")
    assert index_bytes(552, [rec(1, "late"), rec(2, "carried"), rec(3, "built")]) is None


def test_finalized_only_newest_first_each_once_and_capped():
    records = [rec(i) for i in range(INDEX_MAX + 5)] + [rec(500, "late"), rec(7)]
    doc = json.loads(index_bytes(NETUID, records))
    assert doc["schema"] == "fugal.inference.index/1"
    assert (doc["netuid"], doc["mechid"]) == (NETUID, 1)
    indexes = [e["epoch_index"] for e in doc["epochs"]]
    assert len(indexes) == INDEX_MAX == 200
    assert indexes == sorted(indexes, reverse=True) and indexes[0] == INDEX_MAX + 4
    assert 500 not in indexes and len(set(indexes)) == len(indexes)
    assert all(set(e) == {"epoch_id", "epoch_index"} for e in doc["epochs"])


def test_no_index_before_an_epoch_is_published(env):
    env.head_to(1050)
    env.finalizer().tick()
    assert index_in(env) is None and env.store.index_puts == []


def test_one_epoch_then_several_in_order_and_a_late_one_is_not_listed(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    job = env.finalizer()
    result = job.tick()
    assert result.ok and result.actions() == [(10, "closed"), (10, "published")]
    assert env.store.puts == KEYS_10  # the artifact's uploads are unchanged
    assert index_in(env)["epochs"] == [{"epoch_id": E10, "epoch_index": 10}]
    job.tick()  # nothing new: not written again
    assert len(env.store.index_puts) == 1
    env.head_to(1200)
    job.tick()
    late_epoch(env, 12, earn_pico=7_000)  # epoch 12 is late: carried, never published
    env.head_to(1400)
    env.finalizer().tick()
    listed = [e["epoch_index"] for e in index_in(env)["epochs"]]
    assert 12 not in listed and listed == sorted(listed, reverse=True)
    assert listed[:2] == [13, 11] and listed[-1] == 10
    assert FinalizerState(env.state_dir).get(12).status != PUBLISHED


def test_an_epoch_found_already_published_appears_once(env):
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.crash_after = 4  # dies right after _FINALIZED lands, before the state knew
    with pytest.raises(Crash):
        env.finalizer().tick()
    env.store.crash_after = None
    restarted = env.finalizer()
    assert restarted.tick().actions() == [(10, "already_published")]
    restarted.tick()
    assert index_in(env)["epochs"] == [{"epoch_id": E10, "epoch_index": 10}]


def test_a_failed_index_write_never_touches_the_epochs_publication(env, caplog):
    caplog.set_level(logging.WARNING)
    serve(env.journal, earn_pico=5_000)
    env.head_to(1100)
    env.store.fail_index = True
    job = env.finalizer()
    result = job.tick()
    # The tick's result is what it is without the index; the epoch is published.
    assert result.ok and result.error is None
    assert result.actions() == [(10, "closed"), (10, "published")]
    assert FINALIZED in env.store.stored(E10) and env.store.puts == KEYS_10
    assert FinalizerState(env.state_dir).get(10).status == PUBLISHED
    assert index_in(env) is None
    assert "the ledger index was not written (PublishError)" in caplog.text
    # The next tick writes it.
    env.store.fail_index = False
    assert job.tick().ok
    assert index_in(env)["epochs"] == [{"epoch_id": E10, "epoch_index": 10}]


def test_the_local_store_writes_the_index_beside_finalized_epochs(tmp_path):
    # Its "refuse after _FINALIZED" guard is per epoch directory: the index sits one level
    # up and may be replaced; each put is a whole file (temp file, fsync, rename).
    store = LocalDirPublisher(tmp_path)
    store.put(f"inference/v1/{E10}/{FINALIZED}", b"x")
    store.put(INDEX_KEY, b"one")
    store.put(INDEX_KEY, b"two")
    assert store.get(INDEX_KEY) == b"two"
    assert not list((tmp_path / "inference" / "v1").glob(".*"))  # no temp file left
