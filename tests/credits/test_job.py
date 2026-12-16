from datetime import date, timedelta

import httpx
import pytest

from fugal_gateway.billing.supabase import LedgerError, SupabaseRest
from fugal_gateway.credits.grants import StakeConfig
from fugal_gateway.credits.stake import run_grant_job
from tests.fakes.chain import RAO, FakeChain
from tests.fakes.supabase import GRANT_STAKE, STAKE_SNAPSHOTS, WALLET_LINKS, FakeSupabase

DAY = date(2026, 11, 26)
NET = 70
CFG = StakeConfig(
    budget_day_micro=1_000_000, per_user_cap_micro=600_000, min_stake_rao=RAO, netuid=NET
)
A, B, C = "user-a", "user-b", "user-c"
CK_A, CK_A2, CK_B, CK_C = "ck-a", "ck-a2", "ck-b", "ck-c"


def history(sb: FakeSupabase, ck: str, rao: int, days=range(1, 7), kind="total") -> None:
    """Snapshot rows for days before DAY."""
    for i in days:
        sb.set_snapshot(ck, DAY - timedelta(days=i), rao, block=900 - i, kind=kind)


@pytest.fixture
def world():
    sb = FakeSupabase(today=DAY)
    chain = FakeChain(head=1000)
    for uid, ck, rao in ((A, CK_A, 300 * RAO), (B, CK_B, 100 * RAO)):
        sb.add_link(uid, ck)
        history(sb, ck, rao)
        chain.set_stake(NET, ck, rao, block=0)
    return sb, chain


async def run(sb, chain, cfg=CFG, day=DAY, today=DAY, transport=None):
    async with httpx.AsyncClient(transport=transport or sb.transport()) as client:
        rest = SupabaseRest(client, sb.config())
        return await run_grant_job(day=day, chain=chain, rest=rest, config=cfg, today=today)


def stored_grants(sb):
    return {k: v[0] for k, v in sb.grants.items()}


async def test_snapshot_then_grant(world):
    sb, chain = world
    res = await run(sb, chain)
    assert res.ok, res.reason
    assert res.snapshot.ok and res.snapshot.written == 2 and res.snapshot.block == 1000
    reads = [c for c in chain.calls if c[0] == "stake_alpha_rao"]
    assert reads and all(c[3] == 1000 for c in reads)  # all pinned to one finalized block
    assert sb.snapshots[(CK_A, DAY)] == (300 * RAO, 1000, "total")
    # 1_000_000 * 300/400 = 750_000, capped at 600_000; B gets 250_000
    assert res.granted == {A: 600_000, B: 250_000}
    assert res.total_stake_rao == 400 * RAO and len(res.valid_days) == 7
    micro, basis = sb.grants[(A, DAY)]
    assert micro == 600_000 and basis["stake_kind"] == "total"
    assert basis["stake_rao"] == 300 * RAO and basis["total_stake_rao"] == 400 * RAO
    assert basis["block"] == 1000 and len(basis["snapshots"]) == 7


async def test_idempotent_when_run_twice(world):
    sb, chain = world
    first = await run(sb, chain)
    chain.advance(50)
    chain.set_stake(NET, CK_A, 1, block=1040)  # stake moved after the first run
    reads_before = len(chain.calls)
    second = await run(sb, chain)
    assert second.ok and second.granted == first.granted
    assert second.snapshot.written == 0 and second.snapshot.already == 2
    assert len(chain.calls) == reads_before  # day already snapshotted: chain untouched
    assert sb.snapshots[(CK_A, DAY)] == (300 * RAO, 1000, "total")
    assert len(sb.calls_to(GRANT_STAKE)) == 4  # resent; the database keeps the first
    assert stored_grants(sb) == {(A, DAY): 600_000, (B, DAY): 250_000}


async def test_link_removed_between_runs_cannot_change_the_total(world):
    sb, chain = world
    sb.add_link(C, CK_C)
    history(sb, CK_C, 600 * RAO)
    chain.set_stake(NET, CK_C, 600 * RAO, block=0)
    sent = []

    def crash_after_first_grant(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_STAKE:
            sent.append(1)
            if len(sent) == 2:
                raise RuntimeError("process killed")
        return sb.handler(request)

    with pytest.raises(RuntimeError):
        await run(sb, chain, transport=httpx.MockTransport(crash_after_first_grant))
    assert stored_grants(sb) == {(A, DAY): 300_000}  # 1_000_000 * 300/1000
    del sb.links[CK_C]  # C unlinks before the rerun
    res = await run(sb, chain)
    assert res.ok and res.total_stake_rao == 1000 * RAO  # C stays in the denominator
    assert C not in res.granted
    assert stored_grants(sb) == {(A, DAY): 300_000, (B, DAY): 100_000}
    assert sum(stored_grants(sb).values()) <= CFG.budget_day_micro


async def test_link_added_after_the_days_snapshot_earns_nothing_that_day(world):
    sb, chain = world
    first = await run(sb, chain)
    sb.add_link(C, CK_C)
    history(sb, CK_C, 10_000 * RAO)  # long history, but no row for today
    chain.set_stake(NET, CK_C, 10_000 * RAO, block=0)
    second = await run(sb, chain)
    assert (CK_C, DAY) not in sb.snapshots  # the day is not snapshotted twice
    assert C not in second.granted and second.granted == first.granted


async def test_crash_midway_then_resume(world):
    sb, chain = world
    sent = []

    def crashing(request: httpx.Request) -> httpx.Response:
        if request.url.path == GRANT_STAKE:
            sent.append(1)
            if len(sent) == 2:
                raise RuntimeError("process killed")
        return sb.handler(request)

    with pytest.raises(RuntimeError):
        await run(sb, chain, transport=httpx.MockTransport(crashing))
    assert len(sb.grants) == 1
    res = await run(sb, chain)
    assert res.ok and res.granted == {A: 600_000, B: 250_000}
    assert stored_grants(sb) == {(A, DAY): 600_000, (B, DAY): 250_000}


async def test_first_grant_stands_and_the_result_reports_it(world):
    sb, chain = world
    sb.grants[(A, DAY)] = (123, {})  # granted earlier with another amount
    res = await run(sb, chain)
    assert res.granted[A] == 123 and stored_grants(sb)[(A, DAY)] == 123


async def test_chain_failure_grants_nothing(world):
    sb, chain = world
    chain.fail("stake_alpha_rao")
    res = await run(sb, chain)
    assert not res.ok and "chain read failed" in res.reason and "nothing granted" in res.reason
    assert sb.grants == {} and (CK_A, DAY) not in sb.snapshots
    assert sb.calls_to(GRANT_STAKE) == []
    chain.fail("finalized_head")
    res = await run(sb, chain)
    assert not res.ok and sb.grants == {}


class FailsOnSecondRead(FakeChain):
    def stake_alpha_rao(self, netuid, coldkey, block):
        if sum(1 for c in self.calls if c[0] == "stake_alpha_rao") == 1:
            raise TimeoutError("rpc timeout")
        return super().stake_alpha_rao(netuid, coldkey, block)


async def test_partial_chain_failure_writes_no_snapshot(world):
    sb, _ = world
    chain = FailsOnSecondRead(head=1000)
    res = await run(sb, chain)
    assert [c[0] for c in chain.calls].count("stake_alpha_rao") == 1  # first read succeeded
    assert not res.ok and "TimeoutError" in res.reason
    assert not any(day == DAY for (_, day) in sb.snapshots) and sb.grants == {}


async def test_snapshot_outage_days_are_skipped_not_zero(world):
    sb, chain = world
    for ck in (CK_A, CK_B):  # the job did not run 2 and 4 days ago
        for i in (2, 4):
            del sb.snapshots[(ck, DAY - timedelta(days=i))]
    res = await run(sb, chain)
    assert res.ok and res.granted == {A: 600_000, B: 250_000}
    assert res.skipped_days == [DAY - timedelta(days=4), DAY - timedelta(days=2)]
    assert sb.grants[(A, DAY)][1]["skipped_days"] == [
        (DAY - timedelta(days=4)).isoformat(),
        (DAY - timedelta(days=2)).isoformat(),
    ]


async def test_too_few_snapshot_days_grants_nothing(world):
    sb, chain = world
    for ck in (CK_A, CK_B):
        for i in (1, 2, 3, 4):
            del sb.snapshots[(ck, DAY - timedelta(days=i))]
    res = await run(sb, chain)  # today + days 5, 6 = 3 valid days
    assert not res.ok and "only 3 of 7 days have snapshots (need 4)" in res.reason
    assert sb.grants == {}


async def test_coldkey_missing_on_a_day_others_have_counts_zero(world):
    sb, chain = world
    del sb.snapshots[(CK_B, DAY - timedelta(days=3))]  # A has a row that day, B does not
    res = await run(sb, chain)
    assert res.granted == {A: 600_000}  # B: 0; total 300 -> A capped
    assert res.total_stake_rao == 300 * RAO


async def test_supabase_down_raises_before_granting(world):
    sb, chain = world
    sb.fail(WALLET_LINKS, 503)
    with pytest.raises(LedgerError):
        await run(sb, chain)
    assert sb.grants == {}


async def test_grant_call_failure_is_reported_and_rerun_finishes(world):
    sb, chain = world
    sb.fail(GRANT_STAKE, 503)
    res = await run(sb, chain)
    assert not res.ok and sorted(res.failed) == [A, B] and "rerun" in res.reason
    sb.heal()
    res = await run(sb, chain)
    assert res.ok and len(sb.grants) == 2


async def test_one_day_spike_earns_nothing(world):
    sb, chain = world
    sb.add_link(C, CK_C)  # no history at all
    chain.set_stake(NET, CK_C, 1_000_000 * RAO, block=999)  # borrowed today
    res = await run(sb, chain)
    assert C not in res.granted and res.qualifying == 2
    assert res.granted == {A: 600_000, B: 250_000}


async def test_threshold_keeps_small_holders_in_the_denominator(world):
    sb, chain = world
    cfg = StakeConfig(
        budget_day_micro=1_000_000, per_user_cap_micro=1_000_000, min_stake_rao=200 * RAO
    )
    res = await run(sb, chain, cfg=cfg)
    assert res.granted == {A: 750_000}  # B below threshold, but 400 is still the total


async def test_nobody_qualifies(world):
    sb, chain = world
    cfg = StakeConfig(
        budget_day_micro=1_000_000, per_user_cap_micro=600_000, min_stake_rao=10_000 * RAO
    )
    res = await run(sb, chain, cfg=cfg)
    assert res.ok and res.granted == {} and res.reason == "no user qualifies"


def locked_cfg():
    return StakeConfig(
        budget_day_micro=1_000_000,
        per_user_cap_micro=1_000_000,
        min_stake_rao=RAO,
        locked_only=True,
        netuid=NET,
    )


async def test_locked_only_switch_counts_only_locked_stake():
    sb = FakeSupabase(today=DAY)
    chain = FakeChain(head=1000)
    for uid, ck, locked in ((A, CK_A, 0), (B, CK_B, 100 * RAO)):
        sb.add_link(uid, ck)
        history(sb, ck, locked, kind="locked")
        chain.set_stake(NET, ck, 500 * RAO, block=0)
        chain.set_locked(NET, ck, locked, block=0)
    res = await run(sb, chain, cfg=locked_cfg())
    assert [c[0] for c in chain.calls if c[0].endswith("alpha_rao")] == ["locked_alpha_rao"] * 2
    assert sb.snapshots[(CK_B, DAY)][2] == "locked"
    assert res.granted == {B: 1_000_000}
    assert sb.grants[(B, DAY)][1]["stake_kind"] == "locked"


async def test_flipping_the_switch_refuses_a_mixed_window(world):
    sb, chain = world  # six days of total-stake history
    res = await run(sb, chain, cfg=locked_cfg())  # today's snapshot is locked-only
    assert sb.snapshots[(CK_A, DAY)][2] == "locked"
    assert not res.ok and "mixes total and locked-only" in res.reason
    assert sb.grants == {}


async def test_past_day_uses_stored_snapshots_and_never_reads_the_chain(world):
    sb, chain = world
    past = DAY - timedelta(days=1)
    for ck, rao in ((CK_A, 300 * RAO), (CK_B, 100 * RAO)):
        sb.set_snapshot(ck, past - timedelta(days=6), rao)
    res = await run(sb, chain, day=past)
    assert chain.calls == [] and res.snapshot is None
    assert res.granted == {A: 600_000, B: 250_000}


async def test_past_day_without_snapshots_grants_nothing(world):
    sb, chain = world
    res = await run(sb, chain, day=DAY - timedelta(days=30))
    assert not res.ok and "no snapshot" in res.reason and sb.grants == {}


async def test_disabled_pilot_does_nothing(world):
    sb, chain = world
    res = await run(sb, chain, cfg=StakeConfig())
    assert not res.ok and "disabled" in res.reason
    assert sb.calls == [] and chain.calls == []


async def test_coldkey_linked_to_two_users_counts_for_neither(world):
    sb, chain = world

    def doubled(request: httpx.Request) -> httpx.Response:
        if request.url.path == WALLET_LINKS:
            rows = [
                {"user_id": A, "coldkey": CK_A},
                {"user_id": C, "coldkey": CK_A},
                {"user_id": B, "coldkey": CK_B},
            ]
            return httpx.Response(200, json=rows)
        return sb.handler(request)

    res = await run(sb, chain, transport=httpx.MockTransport(doubled))
    assert res.shared_coldkeys == [CK_A]
    assert res.granted == {B: 250_000}  # CK_A stays in the denominator


async def test_concurrent_snapshot_insert_first_write_wins(world):
    sb, chain = world

    def racing(request: httpx.Request) -> httpx.Response:
        if request.url.path == STAKE_SNAPSHOTS and request.method == "POST":
            sb.set_snapshot(CK_A, DAY, 300 * RAO, block=990)  # another run got there first
            sb.set_snapshot(CK_B, DAY, 100 * RAO, block=990)
        return sb.handler(request)

    res = await run(sb, chain, transport=httpx.MockTransport(racing))
    assert res.ok and res.snapshot.written == 0 and "another run" in res.snapshot.reason
    assert sb.grants[(A, DAY)][1]["block"] == 990
