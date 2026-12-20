"""The credit jobs in the control process, built by ``cli.build_control`` from the
environment and run by its loop: the gamma reader and the daily stake snapshot and grant.
A chain outage skips a run and is reported; nothing is credited or granted from it; the
next run does the work. The chain is a ``FakeChain`` passed in through ``control.Seams``,
the seam the miner side's tests use: nothing here can construct the real reader. (That
the jobs reach the real one through ``control.connect_chain``, and share the miner side's
reader, is ``tests/integration/test_credits_miners.py``.)"""

import asyncio
import dataclasses

import pytest

from fugal_gateway import cli, control
from fugal_gateway.billing.supabase import SupabaseRest
from fugal_gateway.chain.reader import PoolInputs
from fugal_gateway.config import ConfigError, GatewayConfig
from fugal_gateway.contracts.types import PayTier, Principal, PrincipalKind
from fugal_gateway.credits.grants import RAO_PER_ALPHA, StakeConfig
from fugal_gateway.credits.lockstore import LockStore
from fugal_gateway.handlers.credits import JOB_GAMMA, StakeGrantJob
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
    }


OWNER_HOTKEY = SERVICE.ss58  # any address: the subnet owner's hotkey on the fake chain
POOL = PoolInputs(
    emission_alpha_rao=360 * RAO_PER_ALPHA,
    miner_share_ppb=410_002_288,
    mech_split_u16=32_767,
    alpha_price_tao_ppb=2_267_219,
    tao_usd_micro=178_791_526,
    alpha_price_spot_ppb=2_208_630,
    alpha_price_moving_ppb=2_267_219,
)


def lock_world(sb: FakeSupabase, chain: FakeChain, alpha: int = 100) -> None:
    """A subnet with 1,000 public alpha and one linked coldkey locking ``alpha`` of it to
    the owner hotkey."""
    sb.add_link(USER, COLDKEY.ss58)
    chain.set_subnet_owner(NETUID, coldkey=CUSTOMER.ss58, hotkey=OWNER_HOTKEY, block=0)
    chain.set_total_alpha_staked(NETUID, 1000 * RAO_PER_ALPHA, block=0)
    chain.set_pool_inputs(NETUID, 1, POOL, block=0)
    chain.set_lock(NETUID, COLDKEY.ss58, hotkey=OWNER_HOTKEY, rao=alpha * RAO_PER_ALPHA, block=0)


async def _until(predicate, timeout=6.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


async def test_the_gamma_job_skips_a_chain_outage_then_does_the_work_on_the_next_run(env, chain):
    sb = FakeSupabase()
    sb.set_wallet_credit(CUSTOMER.ss58, 0)  # a known customer (an account row)
    chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, 3 * GAMMA)
    chain.fail("gamma_spent")

    ctx = cli.build_control(
        GatewayConfig.from_env(env), env, http=sb.client(), seams=control.Seams(chain=chain)
    )
    assert [j.name for j in ctx.jobs.jobs] == ["reconcile", JOB_GAMMA]
    stop = asyncio.Event()
    task = asyncio.create_task(cli.run_control(ctx, stop))
    try:
        # The first run (at start-up) hits the outage: reported, nothing written.
        await _until(lambda: ctx.jobs.state[JOB_GAMMA].runs >= 1)
        status = ctx.jobs.status()
        assert status[JOB_GAMMA]["failures"] == 1
        assert status[JOB_GAMMA]["last_error"] == "CreditJobSkipped"
        assert sb.wallet_balance(CUSTOMER.ss58) == 0
        assert sb.gamma_total(NETUID, SERVICE.ss58, CUSTOMER.ss58) is None
        # The next run (one interval later) reads and credits.
        await _until(lambda: sb.wallet_balance(CUSTOMER.ss58) == 3_000_000)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5.0)
    assert ctx.jobs.status()[JOB_GAMMA]["last_error"] is None


def test_the_grant_job_needs_miner_supply(env, chain):
    """The allowance is a share of the day's miner pool, read through the miner side's
    reader: with miner supply off the control process refuses to start the job."""
    e = {**env, "FUGAL_GATEWAY_STAKE_GRANTS": "1", "FUGAL_OWNER_COLDKEYS": SERVICE.ss58}
    with pytest.raises(ConfigError, match="needs miner supply on"):
        cli.build_control(
            GatewayConfig.from_env(e),
            e,
            http=FakeSupabase().client(),
            seams=control.Seams(chain=chain),
        )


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


async def test_the_grant_job_is_safe_to_run_again_the_same_day_in_a_new_process(
    env, chain, tmp_path
):
    sb = FakeSupabase()
    lock_world(sb, chain)
    http = sb.client()
    rules = StakeConfig(netuid=NETUID, owner_coldkeys=(CUSTOMER.ss58,))
    rest = SupabaseRest(http, sb.config())
    path = str(tmp_path / "lock_records.sqlite")
    store = LockStore(path)
    try:
        first = StakeGrantJob(chain, rest, rules, store=store, n_epochs=20)
        await first.run()
        # 100 of 1,000 public alpha locked: pool x 100 x 900 / 1000^2
        expected = first.last.pool_day_micro * 100 * 900 // 1000**2
        assert first.last.granted == {USER: expected} and expected > 0
        await first.run()  # the same day, the same process: nothing happens
        assert len(sb.calls_to(GRANT_STAKE)) == 1

        # A restarted control process (a new job, the store reopened) runs the day again:
        # no chain read at all (the day record is stored), the same grant re-sent, the
        # first one stands.
        store.close()
        store = LockStore(path)
        chain.set_lock(NETUID, COLDKEY.ss58, hotkey=OWNER_HOTKEY, rao=999 * RAO_PER_ALPHA)
        calls = len(chain.calls)
        again = StakeGrantJob(chain, rest, rules, store=store, n_epochs=20)
        await again.run()
        assert len(chain.calls) == calls and again.last.source == "record"
        assert again.last.granted == {USER: expected}
        assert sb.grants[(USER, sb.today)][0] == expected
    finally:
        store.close()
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
