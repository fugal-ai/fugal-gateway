"""The public tokenomics feed, control's side (credits/feed.py): exact units, the document's
shape, the burned total and what it covers, the atomic write, the job's switch. Fakes only:
no chain, no database, no network."""

from __future__ import annotations

import dataclasses
import hashlib
import heapq
import json
import os
import re
from datetime import date
from types import SimpleNamespace

import pytest

from fugal_gateway.chain.keys import ss58_encode
from fugal_gateway.chain.reader import PoolInputs, SubnetTao
from fugal_gateway.config import ConfigError, CreditsConfig, TokenomicsFeedConfig
from fugal_gateway.credits import feed as F
from fugal_gateway.credits.grants import lockers_reserve, midnight
from fugal_gateway.credits.lockstore import LockStore
from fugal_gateway.finalizer import ArtifactSigner
from fugal_gateway.finalizer.artifact import (
    SUMMARY,
    build_artifact,
    pool_alpha_rao,
    pool_ndollars,
)
from fugal_gateway.finalizer.epoch import CARRIED, DROPPED, LATE, PUBLISHED
from tests.credits.test_grants import DAY, OWNER_HK, RAO, build
from tests.fakes.chain import ChainDown, FakeChain
from tests.finalizer.helpers import ALICE, BOB, NETUID, POOL, TEST_SEED, journal_row

TAKEN_AT = midnight(DAY) + 75  # 00:01:15 UTC
NOW = TAKEN_AT + 3600


def day_record(**over):
    return dataclasses.replace(build(), **{"taken_at": TAKEN_AT, "late_s": 75, **over})


def tao(block=1500, pool=265_859_470_940, emission=59_996, excess=0, fate="burn") -> SubnetTao:
    return SubnetTao(
        block=block,
        pool_tao_rao=pool,
        tao_in_emission_rao=emission,
        tao_excess_rao=excess,
        recycle_or_burn=fate,
    )


NO_BURN = F.NO_BURN


def all_keys(obj) -> list[str]:
    if isinstance(obj, dict):
        return [k for k in obj] + [k for v in obj.values() for k in all_keys(v)]
    if isinstance(obj, list):
        return [k for v in obj for k in all_keys(v)]
    return []


# ---------------------------------------------------------------------------- units


@pytest.mark.parametrize(
    ("rao", "text"),
    [
        (0, "0.000000000"),
        (1, "0.000000001"),
        (999_999_999, "0.999999999"),
        (10**9, "1.000000000"),
        (10**9 + 1, "1.000000001"),
        (21_000_000 * 10**9, "21000000.000000000"),
        (21_000_000 * 10**9 - 1, "20999999.999999999"),
        (265_859_470_940, "265.859470940"),
        (2**64 - 1, "18446744073.709551615"),  # u64::MAX rao, exact
    ],
)
def test_rao_to_whole_units_is_exact(rao, text):
    assert F.whole(rao) == text


@pytest.mark.parametrize("bad", [-1, 1.0, 0.5, True, "1", None])
def test_whole_refuses_anything_but_a_non_negative_int(bad):
    with pytest.raises(ValueError):
        F.whole(bad)


def test_whole_uses_no_float():
    # 2**53 + 1 rao is not representable as a float: the text must still be exact.
    assert F.whole(2**53 + 1) == "9007199.254740993"


@pytest.mark.parametrize(
    ("num", "den", "text"),
    [
        (0, 0, "0.000000000"),
        (0, 5, "0.000000000"),
        (1, 3, "0.333333333"),  # rounded down
        (2, 3, "0.666666666"),
        (150, 500, "0.300000000"),
        (7, 7, "1.000000000"),
        (1, 10**12, "0.000000000"),
    ],
)
def test_fractions_are_rounded_down_and_within_0_and_1(num, den, text):
    assert F.fraction(num, den) == text


def test_a_fraction_above_one_is_refused():
    with pytest.raises(ValueError):
        F.fraction(6, 5)


# ------------------------------------------------------------------------- document


def test_the_document_has_exactly_the_site_fields_with_their_types():
    r = day_record()
    doc = F.build_document(r, tao(), NO_BURN, written_at=NOW)
    assert set(F.FIELDS) <= set(doc)
    assert doc["as_of_block"] == r.block == 1000 and type(doc["as_of_block"]) is int
    assert doc["as_of_utc"] == "2026-12-20T00:01:15Z"
    assert doc["owner_hotkey"] == r.owner_hotkey == OWNER_HK
    assert doc["total_alpha_staked"] == "1000.000000000"
    assert doc["public_alpha"] == "500.000000000"  # less the excluded wallets' 500
    assert doc["public_alpha_locked"] == "150.000000000"  # less the owner's own 300
    assert doc["public_locked_share"] == "0.300000000"
    assert doc["daily_pool_alpha"] == F.whole(r.pool_day_rao)
    reserve = lockers_reserve(r.pool_day_rao, r.h_pub_rao, r.l_pub_rao)
    assert reserve == r.pool_day_rao * 21 // 100  # L(1 - L) = 0.3 x 0.7
    assert doc["daily_lockers_share_alpha"] == F.whole(reserve)
    assert doc["pool_tao"] == "265.859470940"
    assert doc["tao_in_last_block"] == "0.000059996"
    assert doc["tao_buying_alpha_last_block"] == "0.000000000"
    assert doc["tao_in_per_day_projection"] == F.whole(59_996 * 7200) == "0.431971200"
    assert doc["tao_as_of_block"] == 1500
    assert doc["day_is_current"] is True  # written on the record's own UTC day
    assert doc["unearned_alpha_fate"] == "burn"
    assert doc["burned_epochs_unreadable"] == 0
    assert list(doc) == [k for k in doc if k in F.KNOWN_FIELDS]
    # Every field but the grant minimum, which needs grants_on (test_feed_allowance_min.py).
    assert set(doc) == set(F.KNOWN_FIELDS) - {F.ALLOWANCE_MIN_FIELD}
    assert doc["buyers_pool_usage_u"] is None and doc["demand_fee_share"] is None
    assert doc["alpha_burned_unearned_total"] == "0.000000000"
    assert doc["burned_since_epoch"] is None and doc["burned_epochs_counted"] == 0
    assert (doc["schema"], doc["netuid"], doc["day"]) == (F.SCHEMA, 70, "2026-12-20")
    assert doc["written_at_utc"] == "2026-12-20T01:01:15Z"
    for f in F.AMOUNT_FIELDS + F.SHARE_FIELDS:
        assert isinstance(doc[f], str) and re.fullmatch(r"\d+\.\d{9}", doc[f]), f
    # It survives the trip through JSON unchanged (no float anywhere).
    assert json.loads(json.dumps(doc)) == doc
    assert not any(isinstance(v, float) for v in doc.values())


def test_no_key_names_a_price_or_a_dollar_amount():
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    for key in all_keys(doc):
        for part in ("usd", "price", "dollar", "micro"):
            assert part not in key.lower(), key
    # the writer's check refuses a document that has one, at any depth
    for bad in ({**doc, "alpha_price_usd": "1"}, {**doc, "x": {"pool_micro": 1}}):
        with pytest.raises(ValueError, match="price or dollar"):
            F.check_document(bad)
    # and any undocumented field; the serving side drops unknown keys first
    with pytest.raises(ValueError, match="undocumented"):
        F.check_document({**doc, "extra": 1})
    assert F.known_fields({**doc, "alpha_price_usd": "1", "extra": 1}) == doc


def test_the_projection_adds_the_tao_the_chain_uses_to_buy_alpha():
    doc = F.build_document(
        day_record(), tao(emission=59_996, excess=493_987), NO_BURN, written_at=NOW
    )
    assert doc["tao_in_last_block"] == "0.000059996"  # SubnetTaoInEmission alone
    assert doc["tao_buying_alpha_last_block"] == "0.000493987"  # SubnetExcessTao
    assert doc["tao_in_per_day_projection"] == F.whole((59_996 + 493_987) * 7200)


def test_recycled_alpha_is_never_called_burned():
    burned = F.BurnedTotal(5 * RAO, 1, 3, 3, 0, 0)
    doc = F.build_document(day_record(), tao(fate="recycle"), burned, written_at=NOW)
    assert doc["alpha_burned_unearned_total"] is None
    assert doc["unearned_alpha_fate"] == "recycle"
    with pytest.raises(ValueError):
        F.check_document({**doc, "alpha_burned_unearned_total": "5.000000000"})
    burn = F.build_document(day_record(), tao(), burned, written_at=NOW)
    assert burn["alpha_burned_unearned_total"] == "5.000000000"
    for bad in (
        {**burn, "alpha_burned_unearned_total": None},
        {**burn, "unearned_alpha_fate": "x"},
    ):
        with pytest.raises(ValueError):
            F.check_document(bad)


def test_an_older_day_is_labelled_not_current():
    # written the next UTC day, from the 2026-12-20 record
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW + 86400)
    assert doc["day"] == "2026-12-20" and doc["day_is_current"] is False
    assert doc["public_alpha"] == "500.000000000"  # that day's figures, labelled by day


def test_shares_stay_within_0_and_1_at_the_extremes():
    r = day_record()
    nobody = dataclasses.replace(r, l_pub_rao=0)
    everyone = dataclasses.replace(r, l_pub_rao=r.h_pub_rao)
    empty = dataclasses.replace(r, h_pub_rao=0, l_pub_rao=0)
    for rec, share, reserve in (
        (nobody, "0.000000000", "0.000000000"),
        (everyone, "1.000000000", "0.000000000"),  # L(1 - L) = 0 at L = 1
        (empty, "0.000000000", "0.000000000"),
    ):
        doc = F.build_document(rec, tao(), NO_BURN, written_at=NOW)
        assert doc["public_locked_share"] == share
        assert doc["daily_lockers_share_alpha"] == reserve


def test_a_record_without_its_read_time_is_dated_at_its_midnight():
    doc = F.build_document(day_record(taken_at=0), tao(), NO_BURN, written_at=NOW)
    assert doc["as_of_utc"] == "2026-12-20T00:00:00Z"


@pytest.mark.parametrize(
    "change",
    [
        {"as_of_block": -1},
        {"as_of_block": True},
        {"as_of_utc": "2026-12-20 00:01:15"},
        {"owner_hotkey": "not-an-address"},
        {"pool_tao": 265.85},
        {"pool_tao": "265.85"},
        {"total_alpha_staked": "-1.000000000"},
        {"public_locked_share": "1.000000001"},
        {"public_locked_share": "2.000000000"},
        {"buyers_pool_usage_u": "1.500000000"},
        {"schema": "something/else"},
        {"day_is_current": "yes"},
        {"tao_buying_alpha_last_block": None},
        {"burned_epochs_unreadable": -1},
    ],
)
def test_check_document_refuses_a_wrong_type(change):
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    with pytest.raises(ValueError):
        F.check_document({**doc, **change})


def test_check_document_refuses_a_missing_field():
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    for f in F.REQUIRED_FIELDS:  # an optional field missing is not refused (its own tests)
        with pytest.raises(ValueError):
            F.check_document({k: v for k, v in doc.items() if k != f})


def test_the_later_shares_may_be_filled_by_g4():
    doc = F.build_document(day_record(), tao(), NO_BURN, written_at=NOW)
    assert F.check_document({**doc, "buyers_pool_usage_u": "0.250000000"})


# --------------------------------------------------------------------------- burned


@pytest.fixture
def signer(tmp_path):
    path = tmp_path / "artifact.key"
    path.write_bytes(TEST_SEED)
    path.chmod(0o600)
    return ArtifactSigner.from_file(path)


def artifact(signer, index: int, earn_pico: list[int], pool=POOL, hotkeys=None) -> dict:
    hotkeys = hotkeys or (ALICE, BOB)
    rows = [
        journal_row(hotkey=hotkeys[i % len(hotkeys)], earn_pico=e) for i, e in enumerate(earn_pico)
    ]
    return dict(
        build_artifact(
            netuid=NETUID,
            epoch_index=index,
            epoch_id=f"e{index:08d}",
            journal_rows=rows,
            pool=pool,
            pinned_block=100 * (index + 1),
            pinned_block_hash="0x" + "ab" * 32,
            published_at_block=100 * (index + 1) + 3,
            carried_from=[],
            sources={"earnings": "test journal"},
            signer=signer,
        ).files
    )


POOL_ALPHA = pool_alpha_rao(POOL.emission_alpha_rao, POOL.miner_share_ppb, POOL.mech_split_u16)
POOL_ND = pool_ndollars(POOL_ALPHA, POOL.alpha_price_tao_ppb, POOL.tao_usd_micro)
LATER = 100  # an epoch long after every test epoch: all of them are past the lag


def test_the_pool_used_here_is_large_enough_to_show_rounding():
    assert POOL_ALPHA > 10**9 and POOL_ND > 10**6


def ledger(records, files):
    return F.BurnLedger(
        lambda: [SimpleNamespace(epoch_index=i, status=s) for i, s in records],
        lambda i: files.get(i),
    )


def validator_weights(earnings: dict[int, int], denominator: int, burn_uid: int) -> dict:
    """An independent copy of the validator's ``ledger_scorer.weights``
    (fugal-subnet ``fugal_subnet/inference/ledger_scorer.py``), floors, excess and all."""
    earned = {u: a for u, a in earnings.items() if a}
    out = {u: max(1, 65535 * a // denominator) for u, a in earned.items()}
    excess = sum(out.values()) - 65535
    if excess > 0:
        heap = [(-w, earned[u], -u) for u, w in out.items()]
        heapq.heapify(heap)
        for _ in range(excess):
            neg, amount, mu = heapq.heappop(heap)
            heapq.heappush(heap, (neg + 1, amount, mu))
        out = {-mu: -neg for neg, _a, mu in heap}
    burn = 65535 - sum(out.values())
    if burn:
        out[burn_uid] = out.get(burn_uid, 0) + burn
    assert sum(out.values()) == 65535
    return out


def validator_burned_rao(summary, by_hotkey, registered) -> int:
    uid = {h: i + 1 for i, h in enumerate(sorted(registered))}
    by_uid = {uid[h]: e for h, e in by_hotkey.items() if h in uid and e > 0}
    d = max(summary["pool_ndollars"], summary["total_earnings_ndollars"])
    w = validator_weights(by_uid, d, burn_uid=0)
    return summary["pool_alpha_rao"] * w.get(0, 0) // 65535


def summary_of(files):
    return json.loads(files[SUMMARY])


def test_burn_parts_is_the_validators_rule():
    assert F.burn_parts({}, 0) == 65535 and F.burn_parts({"a": 0}, 400) == 65535
    assert F.burn_parts({"a": 100}, 400) == 65535 - 16383  # 65535 x 100 // 400
    assert F.burn_parts({"a": 1}, 10**12) == 65534  # at least 1 part to an earner
    assert F.burn_parts({"a": 400}, 400) == 0
    many = {str(i): 1 for i in range(70_000)}  # floors past 65535: nothing burns
    assert F.burn_parts(many, 10**12) == 0
    with pytest.raises(ValueError):
        F.burn_parts({"a": 5}, 4)


def test_the_reviewers_case_never_overstates_the_burn(signer):
    """20 earners at $0.0001 each, a pool of about $50 and 82 alpha: the dollar ratio says
    99.996 % burns, the validator's floors give each earner a whole part (20 of 65535), so
    it burns 99.969 %. The feed must not exceed what the validator burns."""
    pool = PoolInputs(
        emission_alpha_rao=82 * RAO,
        miner_share_ppb=10**9,
        mech_split_u16=65535,
        alpha_price_tao_ppb=1_524_390,
        tao_usd_micro=400_000_000,
    )
    hotkeys = [ss58_encode(hashlib.sha256(f"earner-{i}".encode()).digest()) for i in range(20)]
    files = artifact(signer, 7, [10**8] * 20, pool=pool, hotkeys=hotkeys)  # $0.0001 = 1e8 pico
    summary = summary_of(files)
    assert summary["pool_alpha_rao"] == 82 * RAO
    assert 49_999_000_000 < summary["pool_ndollars"] <= 50 * 10**9
    by_hotkey = F.earnings_by_hotkey(files)
    assert sorted(by_hotkey.values()) == [100_000] * 20
    feed = F.unearned_alpha_rao(summary, by_hotkey)
    validator = validator_burned_rao(summary, by_hotkey, registered=hotkeys)
    assert feed == validator == 82 * RAO * (65535 - 20) // 65535
    dollar_ratio = 82 * RAO * (summary["pool_ndollars"] - 2_000_000) // summary["pool_ndollars"]
    assert feed < dollar_ratio  # the old formula overstated it
    # an earner without a UID: its part burns too, so the validator burns more, never less
    assert validator_burned_rao(summary, by_hotkey, registered=hotkeys[1:]) > feed
    got = ledger([(7, PUBLISHED)], {7: files}).total(LATER)
    assert got.rao == feed


def test_the_feed_matches_the_validator_on_mixed_epochs(signer):
    cases = [[], [1_234_567_000, 999], [POOL_ND * 1000 * 2], [5 * 10**9, 7 * 10**9, 1]]
    for i, earn in enumerate(cases):
        files = artifact(signer, 10 + i, earn)
        summary, by_hotkey = summary_of(files), F.earnings_by_hotkey(files)
        assert F.unearned_alpha_rao(summary, by_hotkey) == validator_burned_rao(
            summary, by_hotkey, registered=(ALICE, BOB)
        )
    # nobody earned: the whole pool; earned twice the pool: nothing
    assert F.unearned_alpha_rao(summary_of(artifact(signer, 1, [])), {}) == POOL_ALPHA
    files = artifact(signer, 2, [POOL_ND * 1000 * 2])
    assert F.unearned_alpha_rao(summary_of(files), F.earnings_by_hotkey(files)) == 0


def test_the_burned_total_sums_the_published_epochs_and_says_which(signer):
    files = {
        4: artifact(signer, 4, []),  # nobody earned: the whole pool
        5: artifact(signer, 5, [1_234_567_000, 999]),
        8: artifact(signer, 8, [POOL_ND * 1000 * 2]),  # earned twice the pool: none
    }
    records = [(4, PUBLISHED), (5, PUBLISHED), (6, LATE), (7, CARRIED), (8, PUBLISHED)]
    got = ledger(records, files).total(LATER)
    s5 = summary_of(files[5])
    expected_5 = POOL_ALPHA * F.burn_parts(F.earnings_by_hotkey(files[5]), s5["pool_ndollars"])
    assert got.rao == POOL_ALPHA + expected_5 // 65535 + 0
    assert (got.since_epoch, got.through_epoch) == (4, 8)
    assert (got.counted, got.uncounted, got.unreadable) == (3, 2, 0)  # 6, 7: no artifact
    doc = F.build_document(day_record(), tao(), got, written_at=NOW)
    assert doc["alpha_burned_unearned_total"] == F.whole(got.rao)
    assert (doc["burned_since_epoch"], doc["burned_through_epoch"]) == (4, 8)
    assert (doc["burned_epochs_counted"], doc["burned_epochs_uncounted"]) == (3, 2)


def test_an_epoch_counts_only_once_its_weights_can_have_been_set(signer):
    files = {i: artifact(signer, i, []) for i in (4, 5, 6)}
    burn = ledger([(4, PUBLISHED), (5, PUBLISHED), (6, PUBLISHED)], files)
    # epoch 7 is running: 6's ledger is scored during 7, so 6 may not have burned yet
    got = burn.total(7)
    assert (got.since_epoch, got.through_epoch, got.counted) == (4, 5, 2)
    assert got.rao == 2 * POOL_ALPHA
    assert burn.total(8).through_epoch == 6
    assert burn.total(5) == F.NO_BURN


def test_a_gap_in_the_records_counts_as_uncounted(signer):
    files = {1: artifact(signer, 1, []), 4: artifact(signer, 4, [])}
    got = ledger([(1, PUBLISHED), (3, DROPPED), (4, PUBLISHED)], files).total(LATER)
    assert (got.counted, got.uncounted, got.rao) == (2, 2, 2 * POOL_ALPHA)


def test_each_artifact_is_read_once(signer):
    files = {4: artifact(signer, 4, [])}
    reads = []

    def files_of(i):
        reads.append(i)
        return files.get(i)

    records = [(4, PUBLISHED)]
    burn = F.BurnLedger(
        lambda: [SimpleNamespace(epoch_index=i, status=s) for i, s in records], files_of
    )
    burn.total(LATER)
    burn.total(LATER)
    assert reads == [4]
    files[5] = artifact(signer, 5, [])
    records.append((5, PUBLISHED))
    assert burn.total(LATER).counted == 2 and reads == [4, 5]


def test_an_unreadable_artifact_is_left_out_and_said_so(signer):
    good = artifact(signer, 4, [])
    broken = dict(artifact(signer, 5, []))
    broken[SUMMARY] = broken[SUMMARY].replace(b'"rows":0', b'"rows":1')
    files = {4: good, 5: broken, 7: artifact(signer, 7, [])}
    burn = ledger([(4, PUBLISHED), (5, PUBLISHED), (6, PUBLISHED), (7, PUBLISHED)], files)
    got = burn.total(LATER)  # 5 is damaged, 6 has no files at all
    assert (got.counted, got.unreadable, got.uncounted) == (2, 2, 0)
    assert (got.since_epoch, got.through_epoch) == (4, 7)
    assert got.rao == 2 * POOL_ALPHA  # 4 and 7 only
    doc = F.build_document(day_record(), tao(), got, written_at=NOW)
    assert doc["burned_epochs_unreadable"] == 2
    # repaired later: counted from then on
    files[5], files[6] = artifact(signer, 5, []), artifact(signer, 6, [])
    assert burn.total(LATER) == F.BurnedTotal(4 * POOL_ALPHA, 4, 7, 4, 0, 0)


def test_records_that_cannot_be_listed_twice_stop_the_build():
    calls = []

    def records():
        calls.append(1)
        raise RuntimeError("dictionary changed size during iteration")

    with pytest.raises(F.BurnSourceUnreadable):
        F.BurnLedger(records, lambda i: None).total(LATER)
    assert len(calls) == 2


def test_no_published_epoch_is_a_zero_with_no_range():
    got = ledger([(3, LATE)], {}).total(LATER)
    assert got == F.BurnedTotal(0, None, None, 0, 0, 0)


# --------------------------------------------------------------------------- writer


def fake_chain(head=1500) -> FakeChain:
    chain = FakeChain(head=head)
    chain.set_subnet_tao(70, pool_rao=265_859_470_940, in_emission_rao=59_996, block=0)
    return chain


def epoch_of(block: int) -> int:
    return block // 100


def writer(tmp_path, *, day=None, chain=None, burned=None, clock=lambda: NOW):
    rec = day_record() if day is None else day
    return F.FeedWriter(
        chain=chain or fake_chain(),
        lock_day=lambda: None if rec is False else rec,
        burned=burned or ledger([], {}),
        epoch_of=epoch_of,
        path=str(tmp_path / F.FILENAME),
        clock=clock,
    )


def test_the_writer_writes_the_document_atomically(tmp_path, monkeypatch):
    w = writer(tmp_path)
    doc = w.run_once()
    path = tmp_path / F.FILENAME
    assert json.loads(path.read_bytes()) == doc
    assert doc["tao_as_of_block"] == 1500  # read at the finalized head
    assert ("subnet_tao", 70, 1500) in w.chain.calls
    # No temporary file is left behind; a crash in the middle leaves the old file whole.
    assert sorted(os.listdir(tmp_path)) == [F.FILENAME]
    old = path.read_bytes()

    def crash(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", crash)
    w.chain.advance(10)
    with pytest.raises(OSError):
        w.run_once()
    assert path.read_bytes() == old
    assert sorted(os.listdir(tmp_path)) == [F.FILENAME]


def test_no_day_record_writes_nothing(tmp_path):
    w = writer(tmp_path, day=False)
    with pytest.raises(F.NoDayRecord):
        w.run_once()
    assert not (tmp_path / F.FILENAME).exists()
    assert w.chain.calls == []  # nothing read either


def test_a_failed_tao_read_keeps_the_last_reading_with_its_own_block(tmp_path):
    w = writer(tmp_path)
    w.run_once()
    w.chain.advance(25)
    w.chain.fail("subnet_tao")
    doc = w.run_once()
    assert doc["tao_as_of_block"] == 1500 and doc["pool_tao"] == "265.859470940"
    w.chain.set_subnet_tao(70, pool_rao=300 * RAO, in_emission_rao=1)
    doc = w.run_once()
    assert doc["tao_as_of_block"] == 1525 and doc["pool_tao"] == "300.000000000"


def test_with_no_tao_reading_yet_nothing_is_written(tmp_path):
    w = writer(tmp_path)
    w.chain.fail("finalized_head")
    with pytest.raises(F.SubnetTaoUnavailable):
        w.run_once()
    assert not (tmp_path / F.FILENAME).exists()


def test_an_unreadable_artifact_does_not_stop_the_feed(tmp_path, signer):
    files = {4: artifact(signer, 4, [])}
    records = [(4, PUBLISHED)]
    w = writer(tmp_path, burned=ledger(records, files))  # head 1500: epoch 15
    first = w.run_once()
    assert first["burned_epochs_counted"] == 1
    records.append((5, PUBLISHED))  # published, but its files cannot be read
    doc = w.run_once()
    assert json.loads((tmp_path / F.FILENAME).read_bytes()) == doc
    assert (doc["burned_epochs_counted"], doc["burned_epochs_unreadable"]) == (1, 1)
    assert doc["alpha_burned_unearned_total"] == first["alpha_burned_unearned_total"]
    assert doc["burned_through_epoch"] == 5


def test_the_lag_follows_the_tao_reads_block(tmp_path, signer):
    files = {i: artifact(signer, i, []) for i in (13, 14)}
    w = writer(tmp_path, burned=ledger([(13, PUBLISHED), (14, PUBLISHED)], files))
    assert w.run_once()["burned_through_epoch"] == 13  # head 1500 is in epoch 15
    w.chain.advance(100)
    assert w.run_once()["burned_through_epoch"] == 14


def test_the_lockers_share_is_controls_reserve_for_the_same_record(tmp_path):
    """The feed's daily_lockers_share_alpha and the reserve control's pool switches hold
    back (control.MinerControl._todays_reserve) come from the same function of the same
    day record: for the same pool they are the same number."""
    from fugal_gateway.control import MinerControl

    for l_pub in (0, 1, 150 * RAO, 333 * RAO + 7, 500 * RAO):
        rec = day_record(day=date(2026, 12, 20), l_pub_rao=l_pub)
        store = LockStore(str(tmp_path / f"lock_records_{l_pub}.sqlite"))
        try:
            store.put_day(rec)
            doc = F.build_document(rec, tao(), NO_BURN, written_at=NOW)
            control = MinerControl._todays_reserve(
                SimpleNamespace(lock_store=store), rec.pool_day_rao, NOW
            )
            assert doc["daily_lockers_share_alpha"] == F.whole(control)
            assert (
                control
                == rec.reserve(rec.pool_day_rao)
                == lockers_reserve(rec.pool_day_rao, rec.h_pub_rao, rec.l_pub_rao)
            )
        finally:
            store.close()


def test_the_newest_usable_day_record_is_shown_with_its_own_block(tmp_path):
    store = LockStore(str(tmp_path / "lock_records.sqlite"))
    try:
        old = day_record()
        store.put_day(old)
        today = dataclasses.replace(
            old, day=date(2026, 12, 21), block=8200, taken_at=TAKEN_AT + 86400
        )
        store.put_day(today)
        store.mark_refused(today.day, "test: not grantable")
        w = F.FeedWriter(
            chain=fake_chain(),
            lock_day=store.latest_day,
            burned=ledger([], {}),
            epoch_of=epoch_of,
            path=str(tmp_path / F.FILENAME),
            clock=lambda: TAKEN_AT + 86400 + 60,  # 2026-12-21 00:02:15
        )
        doc = w.run_once()
        # today's record was refused: yesterday's is shown, dated as yesterday's block,
        # and labelled as not today's
        assert (doc["day"], doc["as_of_block"]) == ("2026-12-20", 1000)
        assert doc["as_of_utc"] == "2026-12-20T00:01:15Z"
        assert doc["day_is_current"] is False
    finally:
        store.close()


# ------------------------------------------------------------------------ the switch


FEED_ON = {
    "FUGAL_GATEWAY_TOKENOMICS_FEED": "1",
    "FUGAL_GATEWAY_MINERS": "1",
    "FUGAL_GATEWAY_MINERS_DIR": "/var/lib/fugal-gateway/miners",
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
}


def test_the_switch_is_off_by_default():
    assert TokenomicsFeedConfig.from_env({}) == TokenomicsFeedConfig()
    assert CreditsConfig.from_env({}).feed.enabled is False
    assert TokenomicsFeedConfig.from_env({}).problems("control") == []


def test_on_it_needs_miner_supply_and_in_control_the_grant_job():
    assert TokenomicsFeedConfig.from_env(FEED_ON).problems("control") == []
    assert TokenomicsFeedConfig.from_env(FEED_ON).problems("serve") == []
    no_grants = {**FEED_ON, "FUGAL_GATEWAY_STAKE_GRANTS": "0"}
    (p,) = TokenomicsFeedConfig.from_env(no_grants).problems("control")
    assert "FUGAL_GATEWAY_STAKE_GRANTS" in p
    assert TokenomicsFeedConfig.from_env(no_grants).problems("serve") == []
    for missing in ("FUGAL_GATEWAY_MINERS", "FUGAL_GATEWAY_MINERS_DIR"):
        env = {k: v for k, v in FEED_ON.items() if k != missing}
        for process in ("serve", "control"):
            problems = TokenomicsFeedConfig.from_env(env).problems(process)
            assert any("FUGAL_GATEWAY_MINERS=1" in p for p in problems), (missing, process)


def test_the_start_up_check_names_the_feed_problem():
    env = {"FUGAL_GATEWAY_TOKENOMICS_FEED": "1"}
    with pytest.raises(ConfigError, match="TOKENOMICS_FEED"):
        CreditsConfig.from_env(env).check("serve")


def test_off_the_control_job_is_not_made(tmp_path):
    ctx = SimpleNamespace(env={}, miners=None)
    assert F.feed_jobs(ctx) == []


def test_on_without_the_lock_records_the_job_refuses_to_start(tmp_path):
    env = {**FEED_ON, "FUGAL_GATEWAY_MINERS_DIR": str(tmp_path)}
    with pytest.raises(ConfigError):
        F.feed_jobs(SimpleNamespace(env=env, miners=None))
    with pytest.raises(ConfigError):
        F.feed_jobs(SimpleNamespace(env=env, miners=SimpleNamespace(lock_store=None)))


async def test_on_the_job_writes_from_the_miner_side(tmp_path):
    env = {**FEED_ON, "FUGAL_GATEWAY_MINERS_DIR": str(tmp_path)}
    rec = day_record()
    miners = SimpleNamespace(
        chain=fake_chain(),
        lock_store=object(),
        lock_day=lambda: rec,
        finalizer_state=SimpleNamespace(records=lambda: []),
        finalizer=SimpleNamespace(
            artifact_files=lambda i: None, _clock=SimpleNamespace(epoch_index_for_block=epoch_of)
        ),
        miners=SimpleNamespace(state_dir=str(tmp_path)),
    )
    (job,) = F.feed_jobs(SimpleNamespace(env=env, miners=miners))
    assert (job.name, job.interval_s, job.run_at_start) == (F.JOB_FEED, 30.0, True)
    await job.run()
    doc = json.loads((tmp_path / F.FILENAME).read_bytes())
    assert doc["as_of_block"] == rec.block and doc["tao_as_of_block"] == 1500


def test_the_fake_chain_reports_a_missing_subnet_tao():
    with pytest.raises(ChainDown):
        FakeChain().subnet_tao(70, 1000)
