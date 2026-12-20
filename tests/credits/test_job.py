"""The daily lock snapshot and grant job (credits/stake.py ``run_grant_job``): one block,
every read before any write, the day record in control's store, reruns without the chain,
recovery when the store is lost."""

import dataclasses
import hashlib
from datetime import date

import httpx
import pytest

from fugal_gateway.billing.supabase import SupabaseRest
from fugal_gateway.chain.keys import ss58_encode
from fugal_gateway.chain.reader import PoolInputs
from fugal_gateway.credits.grants import RULE_VERSION, StakeConfig, allowance_micro, midnight
from fugal_gateway.credits.lockstore import LockStore
from fugal_gateway.credits.stake import run_grant_job
from tests.fakes.chain import RAO, FakeChain
from tests.fakes.supabase import GRANT_STAKE, STAKE_SNAPSHOTS, FakeSupabase

DAY = date(2026, 12, 20)
NET = 70


def addr(name: str) -> str:
    return ss58_encode(hashlib.sha256(name.encode()).digest())


OWNER_CK, OWNER_HK, LABS2, OTHER_HK = addr("owner"), addr("owner-hk"), addr("labs2"), addr("hk2")
CK_A, CK_B, CK_C = addr("a"), addr("b"), addr("c")
A, B, C = "user-a", "user-b", "user-c"
CFG = StakeConfig(min_stake_rao=RAO, netuid=NET, owner_coldkeys=(LABS2,))
POOL = PoolInputs(
    emission_alpha_rao=360 * RAO,
    miner_share_ppb=410_002_288,
    mech_split_u16=32_767,
    alpha_price_tao_ppb=2_267_219,
    tao_usd_micro=178_791_526,
    alpha_price_spot_ppb=2_208_630,
    alpha_price_moving_ppb=2_267_219,
)
POOL_DAY_MICRO = 582_843_627  # 20 epochs of that pool at min(spot, moving)


@pytest.fixture
def world(tmp_path):
    sb = FakeSupabase(today=DAY)
    chain = FakeChain(head=1000)
    chain.set_subnet_owner(NET, coldkey=OWNER_CK, hotkey=OWNER_HK, block=0)
    chain.set_total_alpha_staked(NET, 2000 * RAO, block=0)
    chain.set_pool_inputs(NET, 1, POOL, block=0)
    chain.set_stake(NET, OWNER_CK, 900 * RAO, block=0)
    chain.set_stake(NET, LABS2, 100 * RAO, block=0)
    chain.set_lock(NET, OWNER_CK, hotkey=OWNER_HK, rao=800 * RAO, block=0)
    chain.set_lock(NET, CK_A, hotkey=OWNER_HK, rao=150 * RAO, block=0)
    chain.set_lock(NET, CK_B, hotkey=OWNER_HK, rao=50 * RAO, block=0)
    sb.add_link(A, CK_A)
    sb.add_link(B, CK_B)
    store = LockStore(str(tmp_path / "lock_records.sqlite"))
    yield sb, chain, store
    store.close()


# H_pub = 2000 - (900 + 100) = 1000 alpha; l_pub = 1000 - 800 = 200 alpha (L = 1/5)
H, L = 1000 * RAO, 200 * RAO


def expected(l_u: int) -> int:
    return allowance_micro(POOL_DAY_MICRO, l_u, H, L, min_stake_rao=RAO)


NOW = midnight(DAY) + 60  # the job's clock: a minute after 00:00 UTC


async def run(sb, chain, store, cfg=CFG, day=DAY, today=DAY, transport=None, now=NOW):
    async with httpx.AsyncClient(transport=transport or sb.transport()) as client:
        rest = SupabaseRest(client, sb.config())
        return await run_grant_job(
            day=day,
            chain=chain,
            rest=rest,
            config=cfg,
            store=store,
            n_epochs=20,
            today=today,
            clock=lambda: now,
        )


def stored_grants(sb):
    return {k: v[0] for k, v in sb.grants.items()}


async def test_one_block_then_record_then_rows_then_grants(world):
    sb, chain, store = world
    res = await run(sb, chain, store)
    assert res.ok, res.reason
    assert (res.source, res.block, res.snapshot_written) == ("chain", 1000, 2)
    reads = [c for c in chain.calls if c[0] not in ("finalized_head", "genesis_hash")]
    assert reads and all(c[-1] == 1000 for c in reads)  # every read at one finalized block
    assert {c[0] for c in reads} == {"pool_inputs", "subnet_lock_state", "stake_alpha_rao"}
    rec = store.day(DAY)
    assert (rec.h_pub_rao, rec.l_pub_rao, rec.pool_day_micro) == (H, L, POOL_DAY_MICRO)
    assert rec.excluded_coldkeys == tuple(sorted({OWNER_CK, LABS2}))
    assert sb.snapshots[(CK_A, DAY)] == (150 * RAO, 1000, "locked")
    assert res.granted == {A: expected(150 * RAO), B: expected(50 * RAO)}
    assert res.granted[A] == POOL_DAY_MICRO * 150 * 800 // (1000 * 1000)
    assert sum(res.granted.values()) <= POOL_DAY_MICRO * L * (H - L) // H**2
    micro, basis = sb.grants[(A, DAY)]
    assert basis["rule"] == RULE_VERSION and basis["block"] == 1000
    assert (basis["h_pub"], basis["l_pub"], basis["l_u"]) == (H, L, 150 * RAO)
    assert basis["pool_day_micro"] == POOL_DAY_MICRO and basis["coldkeys"] == [CK_A]


async def test_a_rerun_with_a_day_record_reads_no_chain(world):
    sb, chain, store = world
    first = await run(sb, chain, store)
    chain.advance(50)
    chain.set_lock(NET, CK_A, hotkey=OWNER_HK, rao=9999 * RAO, block=1040)  # moved later
    before = list(chain.calls)
    second = await run(sb, chain, store)
    assert second.ok and second.source == "record" and second.granted == first.granted
    assert chain.calls == before  # not one chain call
    assert second.snapshot_written == 0 and sb.snapshots[(CK_A, DAY)][0] == 150 * RAO
    assert len(sb.calls_to(GRANT_STAKE)) == 4  # resent; the database keeps the first
    assert stored_grants(sb) == {(A, DAY): expected(150 * RAO), (B, DAY): expected(50 * RAO)}


@pytest.mark.parametrize(
    "method", ["finalized_head", "pool_inputs", "subnet_lock_state", "stake_alpha_rao"]
)
async def test_a_failing_read_writes_nothing_and_the_next_check_uses_a_fresh_block(world, method):
    sb, chain, store = world
    chain.fail(method)
    res = await run(sb, chain, store)
    assert not res.ok and "nothing written" in res.reason and not res.not_grantable
    assert store.day(DAY) is None and sb.snapshots == {} and sb.grants == {}
    assert not [c for c in sb.calls_to(STAKE_SNAPSHOTS) if c.method == "POST"]
    assert not sb.calls_to(GRANT_STAKE)
    chain.advance(5)
    again = await run(sb, chain, store)
    assert again.ok and again.block == 1005 and store.day(DAY).block == 1005


async def test_the_unfinished_total_alpha_backfill_writes_nothing(world):
    sb, chain, store = world
    chain.set_migration_running(True, block=0)
    res = await run(sb, chain, store)
    assert not res.ok and store.day(DAY) is None and sb.snapshots == {}


async def test_store_lost_is_rebuilt_at_the_stored_rows_block(world, tmp_path):
    sb, chain, store = world
    first = await run(sb, chain, store)
    chain.advance(300)
    chain.set_total_alpha_staked(NET, 50_000 * RAO, block=1200)  # the head moved on
    fresh = LockStore(str(tmp_path / "other.sqlite"))  # the store was lost
    try:
        res = await run(sb, chain, fresh)
        assert res.ok and res.source == "rebuilt" and res.block == 1000
        rebuilt, original = fresh.day(DAY), store.day(DAY)
        # The same values, read at block 1000; when it was read is estimated back from the
        # head (300 blocks of 12 s).
        assert rebuilt.taken_at == original.taken_at - 300 * 12
        assert dataclasses.replace(rebuilt, taken_at=0, late_s=0) == dataclasses.replace(
            original, taken_at=0, late_s=0
        )
        reads = [c for c in chain.calls[-6:] if c[0] != "finalized_head"]
        assert all(c[-1] == 1000 for c in reads)
        assert res.granted == first.granted
    finally:
        fresh.close()


async def test_store_lost_and_no_archive_read_is_not_grantable(world, tmp_path):
    sb, chain, store = world
    await run(sb, chain, store)
    sb.grants.clear()
    chain.fail("subnet_lock_state")
    fresh = LockStore(str(tmp_path / "other.sqlite"))
    try:
        res = await run(sb, chain, fresh)
        assert not res.ok and res.not_grantable and "archive" in res.reason
        assert fresh.day(DAY) is None and sb.grants == {}
    finally:
        fresh.close()


async def test_store_lost_and_rows_that_disagree_with_the_chain_are_not_grantable(world, tmp_path):
    sb, chain, store = world
    await run(sb, chain, store)
    sb.snapshots[(CK_A, DAY)] = (151 * RAO, 1000, "locked")
    fresh = LockStore(str(tmp_path / "other.sqlite"))
    try:
        res = await run(sb, chain, fresh)
        assert res.not_grantable and "disagree" in res.reason and fresh.day(DAY) is None
    finally:
        fresh.close()


async def test_a_crash_between_the_record_and_the_rows_finishes_from_the_record(world):
    sb, chain, store = world

    def no_rows(request: httpx.Request) -> httpx.Response:
        if request.url.path == STAKE_SNAPSHOTS and request.method == "POST":
            raise RuntimeError("process killed")
        return sb.handler(request)

    with pytest.raises(RuntimeError):
        await run(sb, chain, store, transport=httpx.MockTransport(no_rows))
    assert store.day(DAY) is not None and sb.snapshots == {}
    before = list(chain.calls)
    res = await run(sb, chain, store)
    assert res.ok and res.source == "record" and res.snapshot_written == 2
    assert chain.calls == before
    assert res.granted == {A: expected(150 * RAO), B: expected(50 * RAO)}


async def test_a_coldkey_linked_after_the_snapshot_earns_from_the_next_day(world):
    sb, chain, store = world
    first = await run(sb, chain, store)
    chain.set_lock(NET, CK_C, hotkey=OWNER_HK, rao=10 * RAO, block=1001)
    sb.add_link(C, CK_C)
    second = await run(sb, chain, store)
    assert (CK_C, DAY) not in sb.snapshots and C not in second.granted
    assert second.granted == first.granted


async def test_a_lock_pointed_at_another_hotkey_counts_zero(world):
    sb, chain, store = world
    chain.set_lock(NET, CK_B, hotkey=OTHER_HK, rao=50 * RAO, block=0)
    res = await run(sb, chain, store)
    assert sb.snapshots[(CK_B, DAY)][0] == 0 and B not in res.granted
    assert store.day(DAY).l_pub_rao == 150 * RAO  # CK_B is not in the owner-hotkey total


async def test_a_linked_fugal_wallet_earns_nothing(world):
    sb, chain, store = world
    sb.add_link(C, OWNER_CK)
    res = await run(sb, chain, store)
    assert sb.snapshots[(OWNER_CK, DAY)][0] == 800 * RAO  # recorded, never counted
    assert C not in res.granted and res.granted[A] == expected(150 * RAO)


async def test_an_address_that_is_not_ss58_is_skipped(world, caplog):
    sb, chain, store = world
    sb.add_link(C, "not-an-address")
    res = await run(sb, chain, store)
    assert res.ok and set(res.granted) == {A, B}
    assert "ignored_invalid_address=1" in caplog.text and "not-an-address" not in caplog.text


async def test_below_the_minimum_lock_earns_nothing(world):
    sb, chain, store = world
    chain.set_lock(NET, CK_B, hotkey=OWNER_HK, rao=RAO - 1, block=0)
    res = await run(sb, chain, store)
    assert B not in res.granted and A in res.granted


async def test_without_owner_coldkeys_nothing_is_read_or_granted(world):
    sb, chain, store = world
    res = await run(sb, chain, store, cfg=StakeConfig(netuid=NET))
    assert not res.ok and "FUGAL_OWNER_COLDKEYS" in res.reason
    assert chain.calls == [] and store.day(DAY) is None


async def test_a_past_day_without_a_record_is_not_snapshotted(world):
    sb, chain, store = world
    res = await run(sb, chain, store, day=date(2026, 12, 19))
    assert not res.ok and "only today's" in res.reason and chain.calls == []


async def test_a_failed_grant_call_is_retried_by_the_next_run(world):
    sb, chain, store = world
    sent = []

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_STAKE:
            sent.append(1)
            if len(sent) == 1:
                return httpx.Response(503, json={"message": "down"})
        return sb.handler(request)

    first = await run(sb, chain, store, transport=httpx.MockTransport(flaky))
    assert not first.ok and len(first.failed) == 1
    second = await run(sb, chain, store)
    assert second.ok and set(stored_grants(sb)) == {(A, DAY), (B, DAY)}


async def test_no_linked_wallet_still_stores_the_day_record(world):
    sb, chain, store = world
    sb.links.clear()
    res = await run(sb, chain, store)
    assert res.ok and res.granted == {} and store.day(DAY).l_pub_rao == L


# ------------------------------------------------------------------- who is granted


async def test_a_coldkey_moved_to_another_account_after_the_snapshot_is_not_granted_twice(world):
    """A granted; A's coldkey is unlinked and linked to D after the snapshot; a rerun (a
    restart, a failed grant call) grants D nothing for the day, and the day's total stays
    within pool x L(1 - L)."""
    sb, chain, store = world
    first = await run(sb, chain, store)
    assert first.granted[A] == expected(150 * RAO)
    sb.links[CK_A] = ("user-d", "", "")  # A's coldkey now belongs to D
    second = await run(sb, chain, store)
    assert second.ok and "user-d" not in second.granted and A not in second.granted
    assert second.dropped_links == 1 and second.granted == {B: expected(50 * RAO)}
    assert set(stored_grants(sb)) == {(A, DAY), (B, DAY)}
    assert sum(stored_grants(sb).values()) <= POOL_DAY_MICRO * L * (H - L) // H**2


async def test_a_deleted_account_s_coldkey_relinked_elsewhere_earns_nothing_that_day(world):
    sb, chain, store = world
    sent = []

    def lose_a(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_STAKE and b"user-a" in request.content:
            sent.append(1)
            return httpx.Response(503, json={"message": "down"})
        return sb.handler(request)

    first = await run(sb, chain, store, transport=httpx.MockTransport(lose_a))
    assert first.failed == [A] and (A, DAY) not in sb.grants
    del sb.links[CK_A]  # A's account is deleted...
    sb.add_link("user-d", CK_A)  # ...and the coldkey linked to D
    second = await run(sb, chain, store)
    assert second.ok and "user-d" not in second.granted and A not in second.granted
    assert set(stored_grants(sb)) == {(B, DAY)}


async def test_the_snapshot_records_who_owned_each_coldkey_and_how_late_it_was(world):
    sb, chain, store = world
    await run(sb, chain, store, now=midnight(DAY) + 1234)
    rec = store.day(DAY)
    assert dict(rec.owners) == {CK_A: A, CK_B: B}
    assert rec.taken_at == midnight(DAY) + 1234 and rec.late_s == 1234


async def test_the_subnet_owner_missing_from_the_setting_is_reported(world):
    sb, chain, store = world
    res = await run(sb, chain, store)
    assert res.subnet_owner_configured is False  # CFG names LABS2 only
    cfg = StakeConfig(min_stake_rao=RAO, netuid=NET, owner_coldkeys=(LABS2, OWNER_CK))
    store2_res = await run(sb, chain, store, cfg=cfg)
    assert store2_res.subnet_owner_configured is True
    assert store.day(DAY).excluded_coldkeys == tuple(sorted({OWNER_CK, LABS2}))


async def test_rows_that_are_not_the_records_mark_the_day_refused(world):
    sb, chain, store = world
    await run(sb, chain, store)
    sb.snapshots[(CK_A, DAY)] = (150 * RAO, 999, "locked")  # another block
    res = await run(sb, chain, store)
    assert res.not_grantable and store.refused(DAY)
    assert store.usable_day(DAY) is None and store.latest_day() is None
    again = await run(sb, chain, store)  # stays refused, says why
    assert again.not_grantable and again.reason == store.refused(DAY)


def _iso(unix: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(unix, UTC).isoformat()


async def test_a_rebuilt_record_never_grants_a_link_made_after_the_snapshot(world, tmp_path):
    """Control's store is lost after the day's grants went out; meanwhile CK_B moved from
    B to a new account C. The rebuilt record takes who owns each coldkey from the links at
    the rebuild, so C would be granted CK_B's lock for a day it was not linked at the
    snapshot (B already was). C's link was verified after the snapshot: never granted for
    the day (2026-12-19)."""
    sb, chain, store = world
    first = await run(sb, chain, store)
    assert set(first.granted) == {A, B}
    sb.links.pop(CK_B)
    sb.add_link(C, CK_B, verified_at=_iso(NOW + 30))  # after the snapshot (taken at NOW)
    chain.advance(300)
    fresh = LockStore(str(tmp_path / "other.sqlite"))
    try:
        res = await run(sb, chain, fresh, now=NOW + 3600)
        assert res.ok and res.source == "rebuilt"
        assert fresh.day(DAY).owners[CK_B] == C  # the rebuild's view of the links
        assert C not in res.granted and (C, DAY) not in sb.grants
        assert res.dropped_links == 1
        # A link of C verified before the snapshot would have counted.
        sb.add_link(C, CK_B, verified_at=_iso(NOW - 600))
        again = await run(sb, chain, fresh, now=NOW + 3600)
        assert C in again.granted
    finally:
        fresh.close()


def test_granted_links_drops_links_verified_after_the_snapshot():
    from fugal_gateway.credits.grants import granted_links

    rec = dataclasses.replace(_record_for_links(), owners={CK_A: A, CK_B: B}, taken_at=NOW)
    links = [(A, CK_A), (B, CK_B)]
    assert granted_links(rec, links) == {A: [CK_A], B: [CK_B]}  # the rule off
    at = {(A, CK_A): NOW, (B, CK_B): NOW + 1}
    assert granted_links(rec, links, at) == {A: [CK_A]}
    assert granted_links(rec, links, {(A, CK_A): None, (B, CK_B): NOW}) == {B: [CK_B]}


def _record_for_links():
    from fugal_gateway.credits.grants import DayRecord

    return DayRecord(
        day=DAY,
        block=1,
        netuid=NET,
        rule=RULE_VERSION,
        subnet_owner_coldkey=OWNER_CK,
        owner_hotkey=OWNER_HK,
        excluded_coldkeys=(OWNER_CK,),
        total_alpha_staked_rao=0,
        excluded_stake_rao=0,
        total_owner_locked_rao=0,
        excluded_locked_rao=0,
        h_pub_rao=0,
        l_pub_rao=0,
        epochs_per_day=20,
        pool_day_rao=0,
        alpha_price_spot_ppb=0,
        alpha_price_moving_ppb=0,
        alpha_price_ppb=0,
        tao_usd_micro=0,
        pool_day_micro=0,
        min_stake_rao=0,
    )
