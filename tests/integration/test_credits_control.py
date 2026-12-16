"""The credit jobs in the control process, built by ``cli.build_control`` from the
environment and run by its loop: the gamma reader and the daily stake snapshot and grant.
A chain outage skips a run and is reported; nothing is credited or granted from it; the
next run does the work. The chain is a ``FakeChain`` passed in through ``control.Seams``,
the seam the miner side's tests use: nothing here can construct the real reader. (That
the jobs reach the real one through ``control.connect_chain``, and share the miner side's
reader, is ``tests/integration/test_credits_miners.py``.)"""

import asyncio
import dataclasses
from datetime import timedelta

import pytest

from fugal_gateway import cli, control
from fugal_gateway.billing.supabase import SupabaseRest
from fugal_gateway.config import CreditsConfig, GatewayConfig
from fugal_gateway.contracts.types import PayTier, Principal, PrincipalKind
from fugal_gateway.credits.grants import RAO_PER_ALPHA
from fugal_gateway.handlers.credits import JOB_GAMMA, JOB_GRANTS, StakeGrantJob
from fugal_gateway.ledger import SqliteJournal
from tests.app.test_credits_support import COLD as COLDKEY
from tests.app.test_credits_support import CUSTOMER, GAMMA, NETUID, SERVICE
from tests.fakes.chain import FakeChain
from tests.fakes.supabase import ANON_KEY, BASE_URL, GRANT_STAKE, SERVICE_KEY, FakeSupabase
from tests.ledger.helpers import amounts, make_open

USER = "00000000-0000-4000-8000-00000000a11c"


@pytest.fixture
def chain():
    return FakeChain()


@pytest.fixture
def env(tmp_path):
    return {
        "FUGAL_GATEWAY_JOURNAL": str(tmp_path / "journal.sqlite"),
        "FUGAL_GATEWAY_RECONCILE_S": "0.1",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_SERVICE_HOTKEY": SERVICE.ss58,
        "FUGAL_GATEWAY_GAMMA_READER": "1",
        "FUGAL_GATEWAY_GAMMA_INTERVAL_S": "1",
        "FUGAL_GATEWAY_STAKE_GRANTS": "1",
        "FUGAL_GATEWAY_STAKE_GRANT_CHECK_S": "1",
        "FUGAL_STAKE_BUDGET_DAY_USD": "10",
        "FUGAL_STAKE_PER_USER_CAP_USD": "0.5",
    }


def stake_history(sb: FakeSupabase, chain: FakeChain, alpha: int = 100) -> None:
    """A linked coldkey with snapshots on the three days before today: today's snapshot
    makes the fourth valid day the rule needs."""
    sb.add_link(USER, COLDKEY.ss58)
    for back in (1, 2, 3):
        sb.set_snapshot(COLDKEY.ss58, sb.today - timedelta(days=back), alpha * RAO_PER_ALPHA)
    chain.set_stake(NETUID, COLDKEY.ss58, alpha * RAO_PER_ALPHA)


async def _until(predicate, timeout=6.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


async def test_both_jobs_skip_a_chain_outage_then_do_the_work_on_the_next_run(env, chain):
    sb = FakeSupabase()
    stake_history(sb, chain)
    sb.set_wallet_credit(CUSTOMER.ss58, 0)  # a known customer (an account row)
    chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, 3 * GAMMA)
    chain.fail("gamma_spent")
    chain.fail("stake_alpha_rao")

    ctx = cli.build_control(
        GatewayConfig.from_env(env), env, http=sb.client(), seams=control.Seams(chain=chain)
    )
    assert [j.name for j in ctx.jobs.jobs] == ["reconcile", JOB_GAMMA, JOB_GRANTS]
    stop = asyncio.Event()
    task = asyncio.create_task(cli.run_control(ctx, stop))
    try:
        # The first run of each (at start-up) hits the outage: reported, nothing written.
        await _until(lambda: all(ctx.jobs.state[n].runs >= 1 for n in (JOB_GAMMA, JOB_GRANTS)))
        status = ctx.jobs.status()
        for name in (JOB_GAMMA, JOB_GRANTS):
            assert status[name]["failures"] == 1
            assert status[name]["last_error"] == "CreditJobSkipped"
        assert sb.wallet_balance(CUSTOMER.ss58) == 0
        assert sb.gamma_total(NETUID, SERVICE.ss58, CUSTOMER.ss58) is None
        assert sb.grants == {} and (COLDKEY.ss58, sb.today) not in sb.snapshots

        # The next run (one interval later) reads, credits and grants.
        await _until(lambda: all(ctx.jobs.state[n].runs >= 2 for n in (JOB_GAMMA, JOB_GRANTS)))
        await _until(lambda: (USER, sb.today) in sb.grants)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5.0)
    assert sb.wallet_balance(CUSTOMER.ss58) == 3_000_000
    assert sb.snapshots[(COLDKEY.ss58, sb.today)][0] == 100 * RAO_PER_ALPHA
    granted, basis = sb.grants[(USER, sb.today)]
    assert granted == 500_000  # min(cap $0.50, the whole $10 budget for the only holder)
    assert basis["stake_rao"] == basis["total_stake_rao"] == 100 * RAO_PER_ALPHA
    # Once a day: later runs that day sent no further grant.
    assert len(sb.calls_to(GRANT_STAKE)) == 1
    status = ctx.jobs.status()
    assert status[JOB_GAMMA]["last_error"] is None and status[JOB_GRANTS]["last_error"] is None


async def test_a_ledger_outage_skips_the_gamma_run_and_credits_nothing(env, chain):
    from tests.fakes.supabase import WALLET_ACCOUNTS

    sb = FakeSupabase()
    sb.set_wallet_credit(CUSTOMER.ss58, 0)
    chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, GAMMA)
    sb.fail(WALLET_ACCOUNTS, 503)
    env = {**env, "FUGAL_GATEWAY_STAKE_GRANTS": "0"}
    ctx = cli.build_control(
        GatewayConfig.from_env(env), env, http=sb.client(), seams=control.Seams(chain=chain)
    )
    try:
        assert await ctx.jobs.run_once(JOB_GAMMA) is False
        assert ctx.jobs.status()[JOB_GAMMA]["last_error"] == "CreditJobSkipped"
        assert not [c for c in chain.calls if c[0] == "gamma_spent"]
        sb.heal()
        assert await ctx.jobs.run_once(JOB_GAMMA) is True
        assert sb.wallet_balance(CUSTOMER.ss58) == 1_000_000
        # Run again: the total has not grown, nothing more is credited.
        assert await ctx.jobs.run_once(JOB_GAMMA) is True
        assert sb.wallet_balance(CUSTOMER.ss58) == 1_000_000
    finally:
        await ctx.aclose()


async def test_the_grant_job_is_safe_to_run_again_the_same_day_in_a_new_process(env, chain):
    sb = FakeSupabase()
    stake_history(sb, chain)
    http = sb.client()
    rules = CreditsConfig.from_env(env).grants.rules
    rest = SupabaseRest(http, sb.config())
    try:
        first = StakeGrantJob(chain, rest, rules)
        await first.run()
        assert first.last.granted == {USER: 500_000}
        await first.run()  # the same day, the same process: nothing happens
        assert len(sb.calls_to(GRANT_STAKE)) == 1

        # A restarted control process (a new job) runs the day again: no new chain read
        # (the day's snapshot is stored), the same grant re-sent, the first one stands.
        chain.set_stake(NETUID, COLDKEY.ss58, 999 * RAO_PER_ALPHA)
        reads = len([c for c in chain.calls if c[0] == "stake_alpha_rao"])
        again = StakeGrantJob(chain, rest, rules)
        await again.run()
        assert len([c for c in chain.calls if c[0] == "stake_alpha_rao"]) == reads
        assert again.last.granted == {USER: 500_000}
        assert sb.grants[(USER, sb.today)][0] == 500_000
    finally:
        await http.aclose()


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("kind", ["hotkey", "stake"])
async def test_control_settles_left_over_credit_rows_only_with_the_feature_on(
    env, tmp_path, kind, on
):
    """A row the gateway made durable but did not bill. Control settles it with the
    billing it was opened under, which exists only while that feature is on; otherwise
    the row waits for it (it is not refused for good)."""
    base = make_open(kind="paid", user=USER)
    if kind == "hotkey":
        row = dataclasses.replace(
            base, principal=Principal(user_id=CUSTOMER.ss58, kind=PrincipalKind.HOTKEY)
        )
        switch = {"FUGAL_GATEWAY_HOTKEY_REQUESTS": "1"}
    else:
        row = dataclasses.replace(base, pay_tier=PayTier.STAKE)
        switch = {"FUGAL_GATEWAY_STAKE_ALLOWANCE": "1"}
    with SqliteJournal(tmp_path / "journal.sqlite") as j:
        j.open(row)
        j.usage_known(row.request_id, *amounts("paid"))

    sb = FakeSupabase()
    sb.set_wallet_credit(CUSTOMER.ss58, 5_000_000)
    sb.set_credit(USER, 5_000_000)
    sb.set_allowance(USER, 1_000)
    e = {**env, "FUGAL_GATEWAY_GAMMA_READER": "0", "FUGAL_GATEWAY_STAKE_GRANTS": "0"}
    if on:
        e.update(switch)
    ctx = cli.build_control(GatewayConfig.from_env(e), e, http=sb.client())
    ctx.reconciler._replay_after_s = 0.0
    try:
        await ctx.reconciler.run_once()
        state = ctx.journal.get(row.request_id)["state"]
    finally:
        await ctx.aclose()
    if not on:
        assert state == "usage_known"  # kept for when the feature is switched on
        assert sb.settlements == {} and sb.wallet_balance(CUSTOMER.ss58) == 5_000_000
        return
    assert state == "settled"
    if kind == "hotkey":
        assert sb.wallet_balance(CUSTOMER.ss58) < 5_000_000 and sb.settlements == {}
    else:
        s = sb.settlements["gw:" + row.request_id]
        assert s.tier == "stake" and s.stake_micro == 1_000
