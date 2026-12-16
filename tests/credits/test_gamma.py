"""The gamma reader: GammaSpent at one finalized block -> credit_gamma, idempotently."""

import pytest

from fugal_gateway.billing.supabase import SupabaseRest
from fugal_gateway.chain import keys
from fugal_gateway.credits.gamma import (
    UNITS_PER_GAMMA,
    CreditStatus,
    GammaConfig,
    GammaReader,
    KnownHotkeys,
)
from fugal_gateway.credits.wallet_rpc import list_wallet_hotkeys
from tests.fakes.chain import FakeChain
from tests.fakes.supabase import CREDIT_GAMMA, WALLET_ACCOUNTS, FakeSupabase

G = UNITS_PER_GAMMA
NET = 70


def addr(seed: int) -> str:
    return keys.ss58_encode(bytes([seed]) * 32)


SERVICE = addr(1)
OLD_SERVICE = addr(2)
ALICE = addr(10)
BOB = addr(11)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def sb() -> FakeSupabase:
    return FakeSupabase()


@pytest.fixture
def chain() -> FakeChain:
    return FakeChain(head=1000)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def reader(sb, chain, clock) -> GammaReader:
    cfg = GammaConfig(netuid=NET, service_hotkey=SERVICE, refresh_cooldown_s=10)
    return GammaReader(chain, SupabaseRest(sb.client(), sb.config()), cfg, clock=clock)


def only(report, customer=ALICE, service=SERVICE):
    [r] = [
        x for x in report.results if x.customer_hotkey == customer and x.service_hotkey == service
    ]
    return r


# --------------------------------------------------------------------------- crediting


async def test_increase_is_credited(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 5 * G, block=990)
    rep = await reader.run_once()
    assert rep.ok and rep.block == 1000 and rep.block_hash == chain.block_hash(1000)
    r = only(rep)
    assert r.status is CreditStatus.CREDITED and r.total_units == 5 * G
    assert r.credited_micro == 5_000_000  # known even on first sight: the database says
    assert r.balance_micro == 5_000_000 == sb.wallet_balance(ALICE)
    call = sb.calls_to(CREDIT_GAMMA)[0]
    assert call.body == {
        "p_netuid": NET,
        "p_service_hotkey": SERVICE,
        "p_customer_hotkey": ALICE,
        "p_new_total": 5 * G,
        "p_block": 1000,
    }
    assert isinstance(call.body["p_new_total"], int)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 7 * G + 250_000_000)
    chain.advance(5)
    r2 = only(await reader.run_once())
    assert r2.status is CreditStatus.CREDITED and r2.previous_units == 5 * G
    assert r2.credited_micro == 2_250_000 and sb.wallet_balance(ALICE) == 7_250_000


async def test_no_change_sends_nothing(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 3 * G)
    await reader.run_once()
    n = len(sb.calls_to(CREDIT_GAMMA))
    chain.advance(10)
    r = only(await reader.run_once())
    assert r.status is CreditStatus.UNCHANGED and r.credited_micro is None
    assert len(sb.calls_to(CREDIT_GAMMA)) == n and sb.wallet_balance(ALICE) == 3_000_000


async def test_zero_total_for_a_new_hotkey_creates_no_account(sb, reader):
    reader.known.add(ALICE)
    r = only(await reader.run_once())
    assert r.status is CreditStatus.UNCHANGED and r.total_units == 0
    assert sb.calls_to(CREDIT_GAMMA) == [] and sb.wallet_balance(ALICE) is None


async def test_lower_total_is_ignored_and_reported(sb, chain, reader, caplog):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 4 * G)
    await reader.run_once()
    chain.advance(1)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1 * G)  # e.g. the subnet was dissolved
    rep = await reader.run_once()
    r = only(rep)
    assert r.status is CreditStatus.LOWER and r.total_units == G and r.previous_units == 4 * G
    assert rep.by_status(CreditStatus.LOWER) == [r]
    assert len(sb.calls_to(CREDIT_GAMMA)) == 1 and sb.wallet_balance(ALICE) == 4_000_000
    assert "went down" in caplog.text and ALICE not in caplog.text


async def test_database_ignores_a_lower_total_even_without_local_memory(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 4 * G)
    await reader.run_once()
    reader.totals = type(reader.totals)()  # a restart: local memory gone
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1 * G)
    chain.advance(1)
    await reader.run_once()
    assert sb.wallet_balance(ALICE) == 4_000_000  # credit_gamma's compare-and-set held


@pytest.mark.parametrize("method", ["finalized_head", "gamma_spent"])
async def test_chain_failure_credits_nothing(sb, chain, reader, method):
    reader.known.add(ALICE)
    reader.known.add(BOB)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1 * G)
    chain.set_gamma_spent(NET, SERVICE, BOB, 2 * G)
    if method == "finalized_head":
        chain.fail(method)
    else:
        # The first read (ALICE) succeeds and the second (BOB) fails: still nobody is
        # credited, because every read comes before any credit.
        orig, calls = chain.gamma_spent, []

        def flaky(*a):
            calls.append(a)
            if len(calls) == 2:
                raise RuntimeError("rpc dropped")
            return orig(*a)

        chain.gamma_spent = flaky
    rep = await reader.run_once()
    assert rep.error == "chain unavailable" and rep.results == () and not rep.ok
    assert sb.calls_to(CREDIT_GAMMA) == []
    rep2 = await reader.run_once()  # healed
    assert rep2.ok and sb.wallet_balance(ALICE) == 1_000_000 and sb.wallet_balance(BOB) == 2_000_000


async def test_crash_between_read_and_credit_then_rerun_credits_once(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 6 * G)
    sb.fail(CREDIT_GAMMA, 503)  # the credit never reached the database
    r = only(await reader.run_once())
    assert r.status is CreditStatus.ERROR and sb.wallet_balance(ALICE) is None
    sb.heal()
    chain.advance(1)
    r = only(await reader.run_once())
    assert r.status is CreditStatus.CREDITED and sb.wallet_balance(ALICE) == 6_000_000


async def test_lost_reply_then_rerun_credits_once(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 2 * G)
    await reader.run_once()
    chain.set_gamma_spent(NET, SERVICE, ALICE, 5 * G)
    chain.advance(1)
    sb.wallet_commit_then_timeout(CREDIT_GAMMA)  # committed, then the reply was lost
    r = only(await reader.run_once())
    assert r.status is CreditStatus.ERROR and sb.wallet_balance(ALICE) == 5_000_000
    chain.advance(1)
    r = only(await reader.run_once())  # rerun: same total, compare-and-set changes nothing
    assert r.status is CreditStatus.CREDITED and r.credited_micro == 0  # already credited
    assert sb.wallet_balance(ALICE) == 5_000_000


async def test_two_customers_at_one_block(sb, chain, reader):
    reader.known.add(ALICE)
    reader.known.add(BOB)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1 * G, block=1000)
    chain.set_gamma_spent(NET, SERVICE, BOB, 3 * G, block=1000)
    chain.set_gamma_spent(NET, SERVICE, BOB, 9 * G, block=1001)  # not finalized yet
    rep = await reader.run_once()
    reads = [c for c in chain.calls if c[0] == "gamma_spent"]
    assert {c[-1] for c in reads} == {1000}  # one block for every read
    assert only(rep, ALICE).total_units == G and only(rep, BOB).total_units == 3 * G
    assert {c.body["p_block"] for c in sb.calls_to(CREDIT_GAMMA)} == {1000}
    assert sb.wallet_balance(ALICE) == 1_000_000 and sb.wallet_balance(BOB) == 3_000_000


async def test_never_reads_beyond_the_finalized_head(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 8 * G, block=1005)
    r = only(await reader.run_once())
    assert r.status is CreditStatus.UNCHANGED and sb.wallet_balance(ALICE) is None
    chain.advance(5)
    assert only(await reader.run_once()).status is CreditStatus.CREDITED
    assert sb.wallet_balance(ALICE) == 8_000_000


async def test_finalized_head_going_backwards_does_nothing(sb, chain, reader):
    reader.known.add(ALICE)
    await reader.run_once()
    chain._head = 900  # noqa: SLF001 - a lagging node
    chain.set_gamma_spent(NET, SERVICE, ALICE, G, block=800)
    rep = await reader.run_once()
    assert rep.error == "finalized head went backwards" and sb.calls_to(CREDIT_GAMMA) == []


async def test_ledger_down_for_listing_credits_nothing(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, G)
    sb.fail(WALLET_ACCOUNTS, 503)
    rep = await reader.run_once()
    assert rep.error == "ledger unavailable" and sb.calls_to(CREDIT_GAMMA) == []
    assert not any(c[0] == "gamma_spent" for c in chain.calls)


async def test_customers_come_from_accounts_and_authentications(sb, chain, reader):
    sb.set_wallet_credit(BOB, 0)  # has an account row (from an earlier credit)
    reader.known.add(ALICE)  # authenticated in this process
    chain.set_gamma_spent(NET, SERVICE, ALICE, G)
    chain.set_gamma_spent(NET, SERVICE, BOB, 2 * G)
    rep = await reader.run_once()
    assert rep.customers_read == 2
    assert sb.wallet_balance(ALICE) == 1_000_000 and sb.wallet_balance(BOB) == 2_000_000


async def test_previous_service_hotkeys_are_read_too(sb, chain):
    cfg = GammaConfig(netuid=NET, service_hotkey=SERVICE, previous_service_hotkeys=(OLD_SERVICE,))
    reader = GammaReader(chain, SupabaseRest(sb.client(), sb.config()), cfg)
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, OLD_SERVICE, ALICE, 2 * G)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1 * G)
    rep = await reader.run_once()
    assert len(rep.results) == 2
    assert sb.gamma_total(NET, OLD_SERVICE, ALICE)[0] == 2 * G
    assert sb.wallet_balance(ALICE) == 3_000_000


async def test_listing_pages(sb):
    rest = SupabaseRest(sb.client(), sb.config())
    hks = sorted(addr(s) for s in range(30, 35))
    for hk in hks:
        sb.set_wallet_credit(hk, 1)
    assert await list_wallet_hotkeys(rest, page=2) == hks


# --------------------------------------------------------------------------- refresh one


async def test_refresh_one_hotkey_now(sb, chain, reader, clock):
    chain.set_gamma_spent(NET, SERVICE, ALICE, 3 * G)
    chain.set_gamma_spent(NET, SERVICE, BOB, 3 * G)
    rep = await reader.refresh_hotkey(ALICE)
    assert only(rep).status is CreditStatus.CREDITED
    assert sb.wallet_balance(ALICE) == 3_000_000 and sb.wallet_balance(BOB) is None
    assert ALICE in reader.known
    again = await reader.refresh_hotkey(ALICE)  # within the cooldown: nothing read
    assert only(again).status is CreditStatus.COOLDOWN and again.block is None
    clock.t += 10
    chain.set_gamma_spent(NET, SERVICE, ALICE, 4 * G)
    chain.advance(1)
    assert only(await reader.refresh_hotkey(ALICE)).credited_micro == 1_000_000


async def test_refresh_rejects_a_bad_address(reader):
    with pytest.raises(keys.KeyError_):
        await reader.refresh_hotkey("nope")


def test_known_hotkeys_is_bounded():
    k = KnownHotkeys(max_entries=2)
    for hk in (ALICE, BOB, SERVICE):
        k.add(hk)
    assert k.snapshot() == [BOB, SERVICE]
    k.add(BOB)
    assert k.snapshot() == [SERVICE, BOB]


def test_reader_needs_a_service_hotkey(sb, chain):
    with pytest.raises(ValueError):
        GammaReader(chain, SupabaseRest(sb.client(), sb.config()), GammaConfig())


# --------------------------------------------------------------------------- config


def test_config_from_env():
    cfg = GammaConfig.from_env(
        {
            "FUGAL_NETUID": "70",
            "FUGAL_SERVICE_HOTKEY": SERVICE,
            "FUGAL_GAMMA_PREVIOUS_HOTKEYS": f" {OLD_SERVICE} ,,{SERVICE}",
            "FUGAL_BTAUTH_MAX_AGE_S": "30",
            "FUGAL_BTAUTH_SKEW_S": "1",
        }
    )
    assert cfg.enabled and cfg.netuid == 70 and cfg.max_age_s == 30 and cfg.allowed_skew_s == 1
    assert cfg.publisher_hotkeys == (SERVICE, OLD_SERVICE)
    v = cfg.verifier()
    assert v.service_hotkey == SERVICE


def test_config_defaults_and_errors():
    cfg = GammaConfig.from_env({})
    assert not cfg.enabled and cfg.netuid == 70 and (cfg.max_age_s, cfg.allowed_skew_s) == (10, 2)
    with pytest.raises(ValueError):
        cfg.verifier()
    with pytest.raises(ValueError):
        GammaConfig.from_env({"FUGAL_SERVICE_HOTKEY": "not-ss58"})
    with pytest.raises(ValueError):
        GammaConfig.from_env({"FUGAL_NETUID": "-1"})
    with pytest.raises(ValueError):
        GammaConfig.from_env({"FUGAL_BTAUTH_MAX_AGE_S": "0"})


async def test_two_sub_microdollar_increases_credit_exactly_one_microdollar(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 600)  # 0.6 microdollars
    r1 = only(await reader.run_once())
    assert r1.status is CreditStatus.CREDITED and r1.credited_micro == 0
    assert sb.wallet_balance(ALICE) == 0
    chain.advance(1)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 1100)  # +500 units: 1.1 microdollars total
    r2 = only(await reader.run_once())
    assert r2.credited_micro == 1 and sb.wallet_balance(ALICE) == 1
    assert r1.credited_micro + r2.credited_micro == 1


async def test_credit_known_after_a_restart(sb, chain, reader):
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 4 * G)
    await reader.run_once()
    reader.totals = type(reader.totals)()  # a restart: local memory gone
    chain.set_gamma_spent(NET, SERVICE, ALICE, 4 * G + 1500)
    chain.advance(1)
    r = only(await reader.run_once())
    assert r.previous_units is None and r.credited_micro == 1
    assert sb.wallet_balance(ALICE) == 4_000_001


async def test_higher_total_at_an_older_block_is_an_error(sb, chain, reader):
    rest = reader.rest
    from fugal_gateway.credits import wallet_rpc

    await wallet_rpc.credit_gamma(
        rest,
        netuid=NET,
        service_hotkey=SERVICE,
        customer_hotkey=ALICE,
        new_total_units=G,
        block=2000,
    )
    reader.known.add(ALICE)
    chain.set_gamma_spent(NET, SERVICE, ALICE, 2 * G)
    r = only(await reader.run_once())  # finalized head 1000 < cursor block 2000
    assert r.status is CreditStatus.ERROR and r.error == "stale_block"
    assert sb.wallet_balance(ALICE) == 1_000_000


async def test_zero_total_creates_no_cursor(sb):
    from fugal_gateway.credits import wallet_rpc

    rest = SupabaseRest(sb.client(), sb.config())
    out = await wallet_rpc.credit_gamma(
        rest,
        netuid=NET,
        service_hotkey=SERVICE,
        customer_hotkey=ALICE,
        new_total_units=0,
        block=1,
    )
    assert (out.balance_micro, out.credited_micro) == (0, 0)
    assert sb.gamma_total(NET, SERVICE, ALICE) is None and sb.wallet_balance(ALICE) is None
