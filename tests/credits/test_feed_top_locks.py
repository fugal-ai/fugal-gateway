"""The public tokenomics feed's largest locks (2026-12-21, optional fields ``top_locks`` and
``lockers_count``): built from the day record's chain read alone, public wallets only (never
Fugal Labs' own or the subnet owner's), at most 50, largest first then by address, summing
to at most ``public_alpha_locked``; an older day record shows neither. Fakes only."""

from __future__ import annotations

import dataclasses
import json
import random
import sqlite3

import pytest

from fugal_gateway.credits import feed as F
from fugal_gateway.credits.grants import DayRecord, build_day_record
from fugal_gateway.credits.lockstore import LockStore
from fugal_gateway.handlers import tokenomics as T
from tests.credits.test_feed import NOW, TAKEN_AT, tao
from tests.credits.test_grants import (
    CK_A,
    CK_B,
    DAY,
    LABS2,
    OWNER_CK,
    RAO,
    addr,
    lock_state,
    pool,
)

ALL_STAKED = 10**9 * RAO  # large enough that l_pub is never capped by H_pub


def record(locks, *, linked=(CK_A, CK_B), owners=None, total=ALL_STAKED) -> DayRecord:
    rec = build_day_record(
        day=DAY,
        block=1000,
        netuid=70,
        inputs=pool(),
        state=lock_state(locks=locks, total=total),
        excluded_stakes={OWNER_CK: 400 * RAO, LABS2: 100 * RAO},
        owner_coldkeys=(LABS2,),
        linked_coldkeys=linked,
        n_epochs=20,
        min_stake_rao=RAO,
        owners=owners,
    )
    return dataclasses.replace(rec, taken_at=TAKEN_AT, late_s=75)


def doc_of(rec: DayRecord) -> dict:
    return F.build_document(rec, tao(), F.NO_BURN, written_at=NOW)


def rao(text: str) -> int:
    units, _, frac = text.partition(".")
    return int(units) * RAO + int(frac)


def lockers(n: int, base: int = 1000) -> dict[str, int]:
    return {addr(f"locker-{i}"): (base + i) * RAO for i in range(n)}


# ---- shape ------------------------------------------------------------------------------


def test_zero_public_lockers():
    d = doc_of(record({OWNER_CK: 300 * RAO}))
    assert d["top_locks"] == [] and d["lockers_count"] == 0
    assert d["public_alpha_locked"] == "0.000000000"


def test_one_locker_in_the_feeds_amount_format():
    d = doc_of(record({OWNER_CK: 300 * RAO, CK_A: 100 * RAO + 7}))
    assert d["top_locks"] == [{"coldkey": CK_A, "locked_alpha": "100.000000007"}]
    assert d["lockers_count"] == 1
    assert d["top_locks"][0]["locked_alpha"] == d["public_alpha_locked"]


@pytest.mark.parametrize("n", [50, 51])
def test_fifty_and_fifty_one_lockers(n):
    locks = lockers(n)
    d = doc_of(record({OWNER_CK: 10**6 * RAO, **locks}))
    assert d["lockers_count"] == n and len(d["top_locks"]) == 50
    amounts = [rao(e["locked_alpha"]) for e in d["top_locks"]]
    assert amounts == sorted(locks.values(), reverse=True)[:50]
    total = sum(amounts)
    if n == 50:
        assert total == rao(d["public_alpha_locked"])
    else:
        assert total == rao(d["public_alpha_locked"]) - min(locks.values())


def test_fugal_labs_wallets_never_appear_even_with_the_biggest_lock():
    d = doc_of(record({OWNER_CK: 10**6 * RAO, LABS2: 10**5 * RAO, CK_A: RAO}))
    listed = [e["coldkey"] for e in d["top_locks"]]
    assert listed == [CK_A] and d["lockers_count"] == 1
    assert OWNER_CK not in json.dumps(d["top_locks"]) and LABS2 not in json.dumps(d["top_locks"])


def test_ties_are_ordered_by_address_and_zero_locks_are_left_out():
    a, b, c = sorted([addr("t1"), addr("t2"), addr("t3")])
    d = doc_of(record({c: 5 * RAO, a: 5 * RAO, b: 9 * RAO, addr("zero"): 0}))
    assert [e["coldkey"] for e in d["top_locks"]] == [b, a, c]
    assert d["lockers_count"] == 3


def test_linked_or_not_every_locker_is_listed_and_the_links_play_no_part():
    """Built from the chain read only: a locker no account links is listed, a linked
    wallet with no lock is not, and the snapshot's links and owners change nothing."""
    unlinked = addr("unlinked-locker")
    locks = {OWNER_CK: 300 * RAO, CK_A: 100 * RAO, unlinked: 70 * RAO}
    one = doc_of(record(locks, linked=(CK_A, CK_B), owners={CK_A: "u1", CK_B: "u2"}))
    other = doc_of(record(locks, linked=(), owners={}))
    assert one["top_locks"] == other["top_locks"]
    assert [e["coldkey"] for e in one["top_locks"]] == [CK_A, unlinked]
    assert CK_B not in json.dumps(one["top_locks"])
    assert set(one["top_locks"][0]) == {"coldkey", "locked_alpha"}  # no account, no allowance


def test_no_amount_in_dollars_and_the_forbidden_words_check_still_holds():
    d = doc_of(record({CK_A: RAO}))
    for e in d["top_locks"]:
        for k in e:
            assert not any(part in k for part in F.FORBIDDEN_KEY_PARTS)


# ---- an older day record, and the reader ---------------------------------------------


def test_an_older_day_record_shows_neither_field():
    rec = dataclasses.replace(record({CK_A: RAO}), public_locks=None)
    d = doc_of(rec)
    assert "top_locks" not in d and "lockers_count" not in d
    assert F.check_document(d) == d


def test_the_two_fields_come_together_and_are_checked():
    d = doc_of(record({CK_A: 2 * RAO, CK_B: RAO}))
    with pytest.raises(ValueError, match="together"):
        F.check_document({k: v for k, v in d.items() if k != "lockers_count"})
    bad = [dict(e) for e in d["top_locks"]][::-1]
    with pytest.raises(ValueError, match="largest first"):
        F.check_document({**d, "top_locks": bad})
    over = [{"coldkey": CK_A, "locked_alpha": "999999.000000000"}]
    with pytest.raises(ValueError, match="more than public_alpha_locked"):
        F.check_document({**d, "top_locks": over, "lockers_count": 1})
    with pytest.raises(ValueError, match="leaves out"):
        F.check_document({**d, "top_locks": d["top_locks"][:1]})


def test_locks_above_l_pub_show_no_list_and_say_so(caplog):
    """``l_pub`` is capped at ``H_pub``: if the public locks summed to more, no list, a
    log line, and every one of the 28 other fields still written."""
    rec = record({CK_A: 600 * RAO}, total=1000 * RAO)  # H_pub = 500: l_pub capped at 500
    assert rec.l_pub_rao == 500 * RAO and rec.public_locks == {CK_A: 600 * RAO}
    d = doc_of(rec)
    assert "top_locks" not in d and "lockers_count" not in d
    assert set(d) == set(F.REQUIRED_FIELDS) and len(F.REQUIRED_FIELDS) == 28
    assert any("exceed l_pub" in r.getMessage() for r in caplog.records)


def test_a_bad_entry_drops_only_the_two_fields(caplog, monkeypatch):
    """Writer: a list that fails the check (here a forced failure) is left out with a log
    line naming no wallet; the document is still built."""
    real = F._check_top_locks

    def strict(doc):
        if "top_locks" in doc and "schema" not in doc:
            raise ValueError("top_locks is not largest first")
        return real(doc)

    monkeypatch.setattr(F, "_check_top_locks", strict)
    d = doc_of(record({CK_A: 3 * RAO, CK_B: RAO}))
    assert "top_locks" not in d and set(d) == set(F.REQUIRED_FIELDS)
    lines = [r.getMessage() for r in caplog.records]
    assert any("top_locks left out (ValueError)" in m for m in lines)
    assert not any(CK_A in m or CK_B in m for m in lines)


def test_a_bad_entry_in_the_file_does_not_take_the_feed_down(tmp_path):
    """Serving side: a file whose top_locks fails the check is served without the two
    fields, never 404."""
    d = doc_of(record({CK_A: 3 * RAO, CK_B: RAO}))
    bad = {**d, "top_locks": d["top_locks"][::-1]}
    path = tmp_path / F.FILENAME
    path.write_text(json.dumps(bad))
    body = T.FeedFile(str(path), wall=lambda: NOW + 60).body()
    assert body is not None
    served = json.loads(body)
    assert "top_locks" not in served and "lockers_count" not in served
    assert served["public_alpha_locked"] == d["public_alpha_locked"]


def _served(tmp_path, doc) -> dict | None:
    F.write_document(str(tmp_path / F.FILENAME), doc)
    f = T.FeedFile(str(tmp_path / F.FILENAME), wall=lambda: NOW + 60)
    body = f.body()
    return None if body is None else json.loads(body)


def test_the_serving_side_passes_the_fields_and_still_serves_an_old_file(tmp_path):
    d = doc_of(record({CK_A: 3 * RAO, CK_B: RAO}))
    served = _served(tmp_path, d)
    assert served["top_locks"] == d["top_locks"] and served["lockers_count"] == 2
    old = doc_of(dataclasses.replace(record({CK_A: RAO}), public_locks=None))
    (tmp_path / "old").mkdir()
    served = _served(tmp_path / "old", old)
    assert served is not None and "top_locks" not in served


def test_a_reader_that_does_not_know_the_fields_drops_them(tmp_path):
    """What an older serving process does with the new file (``known_fields`` with its own
    list): the two fields are dropped and the rest still checks."""
    d = doc_of(record({CK_A: RAO}))
    older = {k: d[k] for k in F.REQUIRED_FIELDS}
    assert set(F.known_fields(d)) == set(d)
    assert F.check_document(older) == older


# ---- the store -------------------------------------------------------------------------


def test_the_store_keeps_the_public_locks_apart_and_an_older_build_still_reads(tmp_path):
    path = str(tmp_path / "lock_records.sqlite")
    store = LockStore(path)
    rec = record({OWNER_CK: 300 * RAO, CK_A: 100 * RAO, addr("x"): 5 * RAO})
    stored = store.put_day(rec)
    assert dict(stored.public_locks) == {CK_A: 100 * RAO, addr("x"): 5 * RAO}
    assert dict(store.latest_day().public_locks) == dict(stored.public_locks)
    # The record's own text is what it was (no new key): a build before this one, whose
    # DayRecord has no such field, reads it with cls(**d).
    text = sqlite3.connect(path).execute("SELECT record FROM lock_days").fetchone()[0]
    assert "public_locks" not in json.loads(text)
    # The first write stands for both: a later read of the same day changes nothing.
    again = dataclasses.replace(rec, public_locks={CK_B: RAO})
    assert dict(store.put_day(again).public_locks) == dict(stored.public_locks)
    store.close()


def test_a_record_stored_by_an_older_build_has_no_public_locks(tmp_path):
    path = str(tmp_path / "lock_records.sqlite")
    store = LockStore(path)
    rec = dataclasses.replace(record({CK_A: RAO}), public_locks=None)
    assert store.put_day(rec).public_locks is None
    assert "top_locks" not in doc_of(store.latest_day())
    store.close()


# ---- property ------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_the_list_never_sums_above_public_alpha_locked(seed):
    rng = random.Random(seed)
    n = rng.choice([0, 1, 2, 49, 50, 51, 80, rng.randrange(0, 120)])
    locks = {
        addr(f"p{seed}-{i}"): rng.choice([0, 1, RAO, rng.randrange(1, 10**6 * RAO)])
        for i in range(n)
    }
    if rng.random() < 0.5:
        # Ties on purpose.
        locks.update({addr(f"tie{seed}-{i}"): 7 * RAO for i in range(rng.randrange(0, 5))})
    locks[OWNER_CK] = rng.randrange(0, 10**7 * RAO)
    d = doc_of(record(locks))
    total = sum(rao(e["locked_alpha"]) for e in d["top_locks"])
    public = rao(d["public_alpha_locked"])
    assert total <= public
    positive = sum(1 for ck, v in locks.items() if v > 0 and ck != OWNER_CK)
    assert d["lockers_count"] == positive
    if d["lockers_count"] <= F.TOP_LOCKS_MAX:
        assert total == public
    order = [(-rao(e["locked_alpha"]), e["coldkey"]) for e in d["top_locks"]]
    assert order == sorted(order)
