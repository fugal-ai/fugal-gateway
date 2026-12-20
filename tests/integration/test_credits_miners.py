"""Stake credits and gamma payments on top of miner supply, end to end, in the whole loop
of ``world.py``: the serving gateway and the control process, built by the command line's
own builders, sharing one journal and one miner state directory.

- A request paid from the stake allowance (granted by the control job from stake read on
  the chain) is served by a miner; its earning lands in the journal and in the finalizer's
  signed ledger. This is the path that lets staking pay for inference.
- A free-tier request, in the same gateway, still cannot reach a miner.
- A hotkey that just spent gamma on chain signs a request; the serving process reads the
  chain on demand, credits the account, and a miner serves it; same earning, same ledger.
- There is one chain reader: the credit jobs read through the miner side's reader (the
  same instance), and the serving process builds its reader through the same function.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import sqlite3

import httpx
import pytest

from fugal_gateway import control
from fugal_gateway.contracts.money import Usage, pico_to_nano_earning, price
from fugal_gateway.credits.grants import RAO_PER_ALPHA
from fugal_gateway.finalizer import check_artifact
from fugal_gateway.finalizer.artifact import (
    AGGREGATED,
    UPLOAD_ORDER,
    aggregate,
    effective_earn_pico,
)
from fugal_gateway.handlers.credits import JOB_GAMMA, JOB_GRANTS
from tests.app import world as W
from tests.app.test_credits_support import (
    COLD,
    CUSTOMER,
    GAMMA,
    HOTKEY_ENV,
    OTHER_TOKEN,
    OTHER_USER,
    SERVICE,
    STAKE_ENV,
    signed_headers,
    wallet_settlements,
)
from tests.fakes.chain import FakeChain
from tests.fakes.upstream import DEFAULT_USAGE
from tests.finalizer.helpers import POOL

from .world import BLOCKS_PER_EPOCH, MODEL, NETUID, START_BLOCK, build_loop

USAGE = Usage(
    input_tokens=DEFAULT_USAGE["prompt_tokens"], output_tokens=DEFAULT_USAGE["completion_tokens"]
)
CHAT = "/v1/chat/completions"
NETWORK = HOTKEY_ENV["FUGAL_GATEWAY_CHAIN_NETWORK"]
OWNER_COLDKEY = SERVICE.ss58  # any address: Fugal Labs' coldkey on the fake chain
OWNER_HOTKEY = CUSTOMER.ss58
# The miner's offer for the stake-tier tests: 70% below the retail row (0.375 / 3.00 per
# million), so every one of its rates plus 5% is below the world's lowest non-miner rates
# for the model (the reseller's 0.50 / 4.00 plus 5%) and a stake allowance may pay it (the
# rate-by-rate cheapest-route guard, tokenomics v8). The default 20% (1.00 / 8.00) is
# above them: the hotkey tests, which no guard applies to, keep it.
ALLOWANCE_DISCOUNT_BP = 7000

GRANTS_ENV = {
    **STAKE_ENV,
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
    "FUGAL_OWNER_COLDKEYS": OWNER_COLDKEY,
}
PUBLIC_ALPHA = 1_000_000  # alpha staked by everyone but Fugal Labs


async def grant_lock(loop, alpha: int = 100) -> int:
    """Lock ``alpha`` from the test user's linked coldkey to the owner hotkey, run the
    day's grant job (rule 1: a share of the day's miner pool) and return the grant."""
    from fugal_gateway.credits.grants import allowance_micro

    chain = loop.chain
    chain.set_subnet_owner(NETUID, coldkey=OWNER_COLDKEY, hotkey=OWNER_HOTKEY, block=0)
    chain.set_total_alpha_staked(NETUID, PUBLIC_ALPHA * RAO_PER_ALPHA, block=0)
    chain.set_pool_inputs(
        NETUID,
        1,
        dataclasses.replace(
            POOL,
            alpha_price_spot_ppb=POOL.alpha_price_tao_ppb,
            alpha_price_moving_ppb=POOL.alpha_price_tao_ppb,
        ),
        block=0,
    )
    chain.set_lock(NETUID, COLD.ss58, hotkey=OWNER_HOTKEY, rao=alpha * RAO_PER_ALPHA, block=0)
    loop.sb.add_link(W.USER, COLD.ss58)
    assert await loop.job(JOB_GRANTS)
    record = loop.ctx.miners.lock_day()
    assert record is not None and record.block == START_BLOCK
    granted = loop.sb.grants[(W.USER, loop.sb.today)][0]
    lock = alpha * RAO_PER_ALPHA
    assert granted == allowance_micro(
        record.pool_day_micro, lock, PUBLIC_ALPHA * RAO_PER_ALPHA, lock
    )
    assert granted > 0
    return granted


class Connects:
    """Stands where ``control.connect_chain`` is: records each call and answers with a
    guarded reader over ``chain`` (set by the test; a call before that fails)."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.chain: FakeChain | None = None

    def __call__(self, miners, blocks_per_epoch):
        self.calls.append((miners.chain_network, blocks_per_epoch))
        assert self.chain is not None, "the real chain reader was asked for in a test"
        return control.GuardedChainReader(lambda: self.chain, pool=blocks_per_epoch is not None)


@pytest.fixture
def connects(monkeypatch):
    """Every call of ``control.connect_chain``, the one function that constructs the real
    chain reader."""
    seam = Connects()
    monkeypatch.setattr(control, "connect_chain", seam)
    return seam


def published(loop, epoch_id: str) -> dict[str, bytes]:
    root = loop.tmp / "ledger" / "inference" / "v1" / epoch_id
    return {name: (root / name).read_bytes() for name in UPLOAD_ORDER if (root / name).exists()}


async def close_epoch_2(loop) -> tuple[list[dict], dict]:
    """Move the finalized head past epoch 2's end and run the finalizer. Returns the
    published ledger's rows and its checked summary."""
    loop.chain.advance(3 * BLOCKS_PER_EPOCH - loop.chain.finalized_head().block + 5)
    assert await loop.job(control.JOB_FINALIZER)
    files = published(loop, "e00000002")
    assert set(files) == set(UPLOAD_ORDER)
    health = await loop.control_health()
    summary = check_artifact(
        files,
        public_key=bytes.fromhex(health["finalizer"]["public_key"]),
        netuid=NETUID,
        epoch_index=2,
    )
    return [json.loads(line) for line in files[AGGREGATED].splitlines()], summary


INFLATED = {"prompt_tokens": 5_000_000, "completion_tokens": 999_999, "total_tokens": 5_999_999}


async def post_as(loop, body: dict, *, hotkey: bool, extra: dict | None = None):
    """POST a chat body as the session user (bearer) or as the signing hotkey."""
    raw = json.dumps(body).encode()
    headers = signed_headers(CHAT, raw) if hotkey else {"authorization": "Bearer " + W.TOKEN}
    headers = {**headers, **(extra or {})}
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        answer = await c.post(
            CHAT, content=raw, headers={**headers, "content-type": "application/json"}
        )
    assert await loop.gw.drain(10.0)
    assert answer.status_code == 200, answer.text
    return answer.json()["fugal"]


async def inflated_miner_usage(loop, route, *, hotkey: bool, pay_tier: str):
    """The miner's relay reports far more usage than the request could have used: it is
    billed and earned at the bounds (input: the gateway's prompt estimate; output: the 4096
    sent), collected in full, the effective earning is the bounded one, and an accounting
    anomaly is recorded (not a circuit fault)."""
    from .world import PROVIDER

    upstream = loop.relay.upstreams[PROVIDER]
    honest = upstream.usage
    upstream.usage = dict(INFLATED)
    try:
        # A hotkey may use every supplier (no Direct-only default since 2026-12-14): it names
        # the miners to stay on them.
        meta = await post_as(
            loop,
            W.chat(model=MODEL, max_tokens=4096),
            hotkey=hotkey,
            extra=MINERS_ONLY if hotkey else None,
        )
    finally:
        upstream.usage = honest
    assert meta["supplier"] == "miner"
    row = loop.row(meta["request_id"])
    assert (row["state"], row["pay_tier"]) == ("settled", pay_tier)
    assert row["output_tokens"] == 4096 < INFLATED["completion_tokens"]
    assert 0 < row["input_tokens"] < INFLATED["prompt_tokens"]
    bounded = Usage(input_tokens=row["input_tokens"], output_tokens=4096)
    assert row["miner_earn_pico"] == row["cost_pico"] == price(route.price, bounded)
    assert row["bill_pico"] <= price(W.RETAIL, bounded)
    assert row["collected_micro"] == row["bill_micro"]
    assert effective_earn_pico(row) == price(route.price, bounded)
    call = loop.gw.miners.call_result(meta["request_id"])
    assert call.fault is None and call.accounting == "miner_usage_over_bound"
    return row


async def test_a_stake_funded_request_is_served_by_a_miner_and_a_free_one_never_is(
    tmp_path, connects, monkeypatch
):
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        worker_id = await loop.make_active(ALLOWANCE_DISCOUNT_BP)
        (route,) = loop.gw.miners.routes()
        earning = price(route.price, USAGE)
        assert earning > 0

        # ---- the day's allowance, granted by the control job from stake on the chain,
        # read through the miner side's reader (there is no other one in this process)
        assert loop.ctx.chain is loop.ctx.miners.chain
        assert loop.ctx.credits.grants.chain is loop.ctx.miners.chain
        granted = await grant_lock(loop)
        assert ("subnet_lock_state", NETUID, START_BLOCK) in loop.chain.calls
        assert ("pool_inputs", NETUID, 1, START_BLOCK) in loop.chain.calls

        # ---- a user past the free tier, with that allowance and NO paid credit, asks for
        # the named model: the stake tier pays, and a miner serves it
        loop.sb.set_usage(W.USER, 1000, 0)
        assert loop.sb.balance(W.USER) == 0
        before = loop.relay_calls()
        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        assert loop.relay_calls() == before + 1
        assert all(u.calls == 0 for u in loop.upstreams.by_host.values())

        row = loop.row(meta["request_id"])
        assert (row["state"], row["pay_tier"]) == ("settled", "stake")
        assert (row["miner_hotkey"], row["worker_id"]) == (loop.miner.address, worker_id)
        assert (row["cost_pico"], row["miner_earn_pico"]) == (earning, earning)
        assert earning < row["bill_pico"] <= price(W.RETAIL, USAGE)
        # The whole bill came out of the allowance; no paid credit was touched.
        (settled,) = loop.sb.settlements.values()
        assert (settled.tier, settled.bill_micro) == ("stake", 0)
        assert settled.stake_micro > 0
        assert loop.sb.stake_remaining(W.USER) == granted - settled.stake_micro
        assert loop.sb.balance(W.USER) == 0
        # The stake part is always collected: the whole bill, so the whole earning.
        assert row["collected_micro"] == row["bill_micro"] == settled.stake_micro
        assert row["stake_micro"] == settled.stake_micro  # the journal records the part
        assert effective_earn_pico(row) == earning

        # ---- a free-tier user (no stake, no credit) in the same gateway: the named model
        # needs credit (402, nothing called); the router answers, never through a miner
        loop.sb.add_user(OTHER_TOKEN, OTHER_USER)
        named = await loop.ask(MODEL, headers={"authorization": "Bearer " + OTHER_TOKEN})
        assert named.status_code == 402, named.text
        assert loop.relay_calls() == before + 1
        free = await loop.ask("fugal/auto", headers={"authorization": "Bearer " + OTHER_TOKEN})
        assert free.status_code == 200, free.text
        free_meta = free.json()["fugal"]
        assert free_meta["supplier"] != "miner"
        assert loop.relay_calls() == before + 1  # the relay saw nothing of it
        free_row = loop.row(free_meta["request_id"])
        assert (free_row["pay_tier"], free_row["state"]) == ("free", "settled")
        assert free_row["miner_hotkey"] is None and free_row["miner_earn_pico"] == 0
        # ... not even when the free-tier buyer asks for miners by name.
        only = await loop.ask(
            "fugal/auto",
            headers={"authorization": "Bearer " + OTHER_TOKEN, "x-fugal-providers": "miner"},
        )
        assert only.status_code == 503 and loop.relay_calls() == before + 1

        # ---- the epoch closes: the signed ledger holds the stake-funded earning, alone
        rows, summary = await close_epoch_2(loop)
        assert rows == aggregate(
            [loop.row(meta["request_id"])], epoch_id="e00000002", epoch_index=2
        )
        (ledger_row,) = rows
        assert ledger_row["miner_hotkey"] == loop.miner.address
        assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(earning) > 0
        assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(
            effective_earn_pico(loop.row(meta["request_id"]))
        )
        assert (ledger_row["successful_requests"], ledger_row["failed_requests"]) == (1, 0)
        assert summary["total_earnings_ndollars"] == ledger_row["earnings_ndollars"]
        assert loop.row(meta["request_id"])["epoch_index"] == 2
        assert loop.row(free_meta["request_id"])["epoch_index"] is None

        # ---- the allowance never pays a router pick (tokenomics v8): with no credit the
        # router request is refused, nothing called, the allowance untouched
        stake_before = loop.sb.stake_remaining(W.USER)
        relayed = loop.relay_calls()
        called = sum(u.calls for u in loop.upstreams.by_host.values())
        router = await loop.ask("fugal/auto")
        assert router.status_code == 402, router.text
        assert router.headers["x-fugal-error-code"] == "allowance_not_for_router"
        assert loop.relay_calls() == relayed
        assert sum(u.calls for u in loop.upstreams.by_host.values()) == called
        assert loop.sb.stake_remaining(W.USER) == stake_before

        # ---- Part 1's rules on the stake tier: a miner's inflated usage is billed,
        # collected and earned at the bounds
        capped = await inflated_miner_usage(loop, route, hotkey=False, pay_tier="stake")
        assert loop.sb.stake_remaining(W.USER) == stake_before - capped["bill_micro"]
        assert loop.sb.balance(W.USER) == 0

        # ---- the control process's account: the grant job beside the miner jobs
        health = await loop.control_health()
        assert health["status"] == "ok"
        assert {JOB_GRANTS, control.JOB_FINALIZER, control.JOB_PROBE} <= set(health["jobs"])
        grant_job = health["jobs"][JOB_GRANTS]
        assert grant_job["runs"] == 1 and grant_job["last_error"] is None
        assert grant_job["last_run_at"] is not None
        assert health["credits"]["chain"] == {"shared": True}
        assert health["credits"]["stake_grants"]["done_day"] == loop.sb.today.isoformat()
        assert health["credits"]["stake_grants"]["last"]["granted_micro"] == granted
        # The only problem a test run can show: the wall clock is past 00:15 UTC, so the
        # day's snapshot (taken now) is "late".
        assert all("after 00:00 UTC" in p for p in health["credits"]["stake_grants"]["problems"])
        # Every field of the block is explained in the operations guide.
        guide = (pathlib.Path(__file__).parents[2] / "docs" / "CREDITS_OPERATIONS.md").read_text()

        def keys(node):
            for key, value in node.items() if isinstance(node, dict) else ():
                yield key
                yield from keys(value)

        for key in keys(health["credits"]["stake_grants"]):
            assert f"`{key}`" in guide or f".{key}`" in guide, key
        assert "gamma_reader" not in health["credits"]  # that job is off here
        assert connects.calls == []  # no second reader was ever asked for
    finally:
        await loop.aclose()


MINERS_ONLY = {"x-fugal-providers": "miner"}


class BrokenLockStore:
    """A lock store whose every read and write fails as a broken SQLite file would."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        return fail


async def test_a_failing_lock_store_never_touches_the_finalizers_outcome(tmp_path, connects):
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active(ALLOWANCE_DISCOUNT_BP)
        await grant_lock(loop)
        loop.sb.set_usage(W.USER, 1000, 0)
        assert (await loop.ask(MODEL)).status_code == 200
        loop.ctx.miners.lock_store = BrokenLockStore()
        rows, summary = await close_epoch_2(loop)  # the finalizer job still succeeds
        assert summary["rows"] == 1 and rows[0]["earnings_ndollars"] > 0
        health = await loop.control_health()
        assert health["jobs"][control.JOB_FINALIZER]["last_error"] is None
        tick = health["finalizer"]["last_tick"]
        assert tick["ok"] is True and tick["error"] is None
        assert ["e00000002", "published"] in tick["actions"]
        assert health["lock_records"] == {"last_error": "OperationalError"}
        assert loop.ctx.miners.lock_day() is None  # "no record", not a failure
    finally:
        await loop.aclose()


async def test_miner_supply_without_a_stake_feature_opens_no_lock_records(tmp_path, connects):
    loop = build_loop(tmp_path)
    try:
        miners = loop.ctx.miners
        assert miners.lock_store is None and miners.lock_day() is None
        assert not pathlib.Path(miners.miners.lock_records_path).exists()
        assert miners.record_lock_epochs() == 0
        assert "lock_records" not in await loop.control_health()
    finally:
        await loop.aclose()


async def test_a_published_epoch_gets_its_lock_record(tmp_path, connects):
    """After the finalizer publishes an epoch, control records its pool, the day's L in
    force at its last block, the lockers' reserve, and the miner earnings split by payer
    (the allowance part is the lockers'). Once per epoch."""
    from fugal_gateway.credits.grants import lockers_reserve

    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active(ALLOWANCE_DISCOUNT_BP)
        await grant_lock(loop)
        loop.sb.set_usage(W.USER, 1000, 0)
        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        row = loop.row(answer.json()["fugal"]["request_id"])
        assert row["pay_tier"] == "stake" and row["stake_micro"] == row["bill_micro"]
        rows, summary = await close_epoch_2(loop)
        store = loop.ctx.miners.lock_store
        rec = store.epoch(2)
        assert rec is not None
        day = loop.ctx.miners.lock_day()
        assert rec.end_block == 3 * BLOCKS_PER_EPOCH - 1
        assert rec.epoch_pool_ndollars == summary["pool_ndollars"]
        assert (rec.l_numerator, rec.l_denominator) == (day.l_numerator, day.l_denominator)
        assert rec.day == loop.sb.today.isoformat()
        assert rec.lockers_reserve_ndollars == lockers_reserve(
            summary["pool_ndollars"], day.h_pub_rao, day.l_pub_rao
        )
        assert rec.lockers_earned_ndollars == effective_earn_pico(row) // 1000
        assert rec.buyers_earned_ndollars == 0 and rec.rows == 1
        assert summary["total_earnings_ndollars"] == rec.lockers_earned_ndollars
        # Idempotent: the next tick writes nothing new.
        assert loop.ctx.miners.record_lock_epochs() == 0 and store.epoch(2) == rec
    finally:
        await loop.aclose()


async def test_a_hotkey_paying_with_gamma_is_served_by_a_miner(tmp_path, connects, monkeypatch):
    chain = FakeChain(head=START_BLOCK)
    connects.chain = chain
    # ``substrate``: the serving process is given no reader, so it must build its own the
    # way the command line would. (The control process still gets the test's chain.)
    env = {**HOTKEY_ENV, "FUGAL_GATEWAY_GAMMA_READER": "1", "FUGAL_GATEWAY_CHAIN": "substrate"}
    loop = build_loop(tmp_path, chain=chain, env=env)
    try:
        worker_id = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        earning = price(route.price, USAGE)
        # Building both processes connected nothing: the control process reads through
        # the miner side's reader, and the serving process has not read yet.
        assert connects.calls == []
        assert loop.ctx.credits.gamma.reader.chain is loop.ctx.miners.chain

        # ---- a hotkey nobody has seen spends 2 gamma at our service hotkey, then signs
        # a request for the named model
        chain.set_gamma_spent(NETUID, SERVICE.ss58, CUSTOMER.ss58, 2 * GAMMA)
        assert loop.sb.wallet_balance(CUSTOMER.ss58) is None
        raw = json.dumps(W.chat(model=MODEL, max_tokens=4096)).encode()
        before = loop.relay_calls()
        transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            # A hotkey may use every supplier (2026-12-14: no Direct-only default any
            # more), so this request names the miners to stay on them.
            answer = await c.post(
                CHAT, content=raw, headers={**signed_headers(CHAT, raw), **MINERS_ONLY}
            )
        assert await loop.gw.drain(10.0)
        assert answer.status_code == 200, answer.text
        # The serving process built its reader through the same function, once, with no
        # epoch length (it has no epoch clock), and read the spend at the finalized head.
        assert connects.calls == [(NETWORK, None)]
        assert ("gamma_spent", NETUID, SERVICE.ss58, CUSTOMER.ss58, START_BLOCK) in chain.calls

        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        assert loop.relay_calls() == before + 1
        assert all(u.calls == 0 for u in loop.upstreams.by_host.values())
        # The relay got the miner's own provider key and nothing of the buyer's signature.
        sent = loop.relay.forwarded[-1].headers
        assert not any(k.lower().startswith("x-bittensor-") for k in sent)

        row = loop.row(meta["request_id"])
        assert (row["state"], row["pay_tier"]) == ("settled", "paid")
        assert (row["miner_hotkey"], row["worker_id"]) == (loop.miner.address, worker_id)
        assert (row["cost_pico"], row["miner_earn_pico"]) == (earning, earning)
        assert earning < row["bill_pico"] <= price(W.RETAIL, USAGE)
        # Billed once, to the hotkey's gamma-funded account, not to the Supabase ledger.
        ((_, _, billed),) = wallet_settlements(loop.sb).values()
        assert billed > 0 and loop.sb.wallet_balance(CUSTOMER.ss58) == 2_000_000 - billed
        assert loop.sb.settlements == {}
        # A wallet settle collects in full or is refused: here, in full.
        assert row["collected_micro"] == row["bill_micro"] == billed
        assert effective_earn_pico(row) == earning

        # ---- the control process's gamma reader, through the miner side's reader: the
        # total it reads is the one already credited, so nothing is credited twice
        assert await loop.job(JOB_GAMMA)
        assert loop.sb.wallet_balance(CUSTOMER.ss58) == 2_000_000 - billed
        assert connects.calls == [(NETWORK, None)]  # still only the serving process's

        # ---- the epoch closes: the hotkey-funded earning is in the signed ledger
        rows, summary = await close_epoch_2(loop)
        (ledger_row,) = rows
        assert ledger_row["miner_hotkey"] == loop.miner.address
        assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(earning) > 0
        assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(
            effective_earn_pico(loop.row(meta["request_id"]))
        )
        assert summary["total_earnings_ndollars"] == ledger_row["earnings_ndollars"]
        assert loop.row(meta["request_id"])["epoch_index"] == 2

        # ---- a hotkey is served by miners only (tokenomics v8): its router request is
        # refused before the router runs (400), nothing charged
        raw = json.dumps(W.chat()).encode()
        relayed = loop.relay_calls()
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            router = await c.post(CHAT, content=raw, headers=signed_headers(CHAT, raw))
        assert await loop.gw.drain(10.0)
        assert router.status_code == 400, router.text
        assert router.headers["x-fugal-error-code"] == "router_not_for_hotkey"
        assert loop.relay_calls() == relayed
        assert all(u.calls == 0 for u in loop.upstreams.by_host.values())
        assert loop.sb.wallet_balance(CUSTOMER.ss58) == 2_000_000 - billed

        # ---- Part 1's rules on a hotkey account: inflated miner usage is capped
        capped = await inflated_miner_usage(loop, route, hotkey=True, pay_tier="paid")
        assert loop.sb.wallet_balance(CUSTOMER.ss58) == 2_000_000 - billed - capped["bill_micro"]

        health = await loop.control_health()
        assert health["status"] == "ok"
        gamma_job = health["jobs"][JOB_GAMMA]
        assert gamma_job["runs"] == 1 and gamma_job["last_error"] is None
        assert gamma_job["last_run_at"] is not None
        assert health["credits"]["gamma_reader"]["customers_read"] == 1
        assert health["credits"]["gamma_reader"]["skipped"] is None
        # No hotkey, user or secret in the control answer.
        text = json.dumps(health)
        assert CUSTOMER.ss58 not in text and SERVICE.ss58 not in text
    finally:
        await loop.aclose()


async def test_a_credit_job_that_fails_shows_beside_the_miner_jobs(tmp_path, connects):
    env = {"FUGAL_GATEWAY_GAMMA_READER": "1", "FUGAL_SERVICE_HOTKEY": SERVICE.ss58}
    loop = build_loop(tmp_path, env=env)
    try:
        loop.sb.set_wallet_credit(CUSTOMER.ss58, 0)  # a known customer
        loop.chain.fail("gamma_spent")
        assert await loop.job(JOB_GAMMA) is False
        health = await loop.control_health()
        assert health["status"] == "degraded"
        assert health["jobs"][JOB_GAMMA]["last_error"] == "CreditJobSkipped"
        assert health["jobs"][JOB_GAMMA]["last_run_at"] is not None
        assert health["credits"]["gamma_reader"]["skipped"] == "chain unavailable"
        # The miner side's reader took the failure and reconnected, to the same chain.
        assert await loop.job(JOB_GAMMA)
        health = await loop.control_health()
        assert health["status"] == "ok" and health["chain"]["reconnects"] == 1
        assert health["jobs"][JOB_GAMMA]["last_error"] is None
        assert connects.calls == []
    finally:
        await loop.aclose()


# --------------------------------------------------------------------- partial payment


def spent_elsewhere(loop, monkeypatch, wallet: bool, take) -> None:
    """Between the request's admission and its settlement, the account is spent down by
    something outside this process (the site's old server, a second process): ``take``
    edits the fake's balances once, just before the settlement reaches the fake."""
    from tests.fakes import supabase as fake

    sb, done = loop.sb, []
    if wallet:
        original = fake._settle_wallet

        def settle_wallet(self, body):
            if not done:
                done.append(1)
                take(self)
            return original(self, body)

        monkeypatch.setattr(fake, "_settle_wallet", settle_wallet)
    else:
        original_settle = sb._settle

        def settle(body):
            if not done:
                done.append(1)
                take(sb)
            return original_settle(body)

        monkeypatch.setattr(sb, "_settle", settle)


async def test_a_stake_funded_buyer_who_can_only_partly_pay_earns_the_miner_part(
    tmp_path, connects, monkeypatch
):
    """Stake allowance 5 micro left, credit $0.10: the worst case fits at admission. By
    settlement the credit has been spent down to 2 micro elsewhere. The stake part (5)
    is collected whole; of the paid part only the 2 micro the credit still held; the
    miner's effective earning in the signed ledger is scaled by (5 + 2) / bill."""
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active(ALLOWANCE_DISCOUNT_BP)
        (route,) = loop.gw.miners.routes()
        earning = price(route.price, USAGE)
        granted = await grant_lock(loop)
        loop.sb.stake_spent[(W.USER, loop.sb.today)] = granted - 5
        loop.sb.set_usage(W.USER, 1000, 0)
        loop.sb.set_credit(W.USER, 100_000)
        spent_elsewhere(loop, monkeypatch, False, lambda sb: sb.set_credit(W.USER, 2))

        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        row = loop.row(meta["request_id"])
        assert (row["state"], row["pay_tier"]) == ("settled", "stake")
        bill = row["bill_micro"]
        (settled,) = loop.sb.settlements.values()
        assert (settled.stake_micro, settled.bill_micro) == (5, bill - 5)
        assert row["balance_micro"] == 2 - (bill - 5) < 0  # the paid part ran into debt
        assert row["collected_micro"] == 5 + 2 < bill
        effective = effective_earn_pico(row)
        assert effective == earning * 7 // bill < earning

        rows, summary = await close_epoch_2(loop)
        (ledger_row,) = rows
        assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(effective)
        assert ledger_row["earnings_ndollars"] < pico_to_nano_earning(earning)
        assert summary["total_earnings_ndollars"] == ledger_row["earnings_ndollars"]
    finally:
        await loop.aclose()


async def test_a_hotkey_whose_wallet_is_drained_mid_request_pays_the_miner_nothing(
    tmp_path, connects, monkeypatch
):
    """A wallet settle collects in full or is refused. The wallet is emptied elsewhere
    between admission and settlement: billing refuses (insufficient_credit), the row is
    REJECTED, and the miner's effective earning, and the signed ledger's, is 0."""
    chain = FakeChain(head=START_BLOCK)
    connects.chain = chain
    env = {**HOTKEY_ENV, "FUGAL_GATEWAY_GAMMA_READER": "1", "FUGAL_GATEWAY_CHAIN": "substrate"}
    loop = build_loop(tmp_path, chain=chain, env=env)
    try:
        await loop.make_active()
        loop.sb.set_wallet_credit(CUSTOMER.ss58, 2_000_000)
        spent_elsewhere(loop, monkeypatch, True, lambda sb: sb.set_wallet_credit(CUSTOMER.ss58, 1))
        raw = json.dumps(W.chat(model=MODEL, max_tokens=4096)).encode()
        transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            # A hotkey may use every supplier (2026-12-14: no Direct-only default any
            # more), so this request names the miners to stay on them.
            answer = await c.post(
                CHAT, content=raw, headers={**signed_headers(CHAT, raw), **MINERS_ONLY}
            )
        assert await loop.gw.drain(10.0)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        row = loop.row(meta["request_id"])
        assert row["state"] == "rejected" and row["collected_micro"] == 0
        assert effective_earn_pico(row) == 0
        rows, summary = await close_epoch_2(loop)
        assert summary["total_earnings_ndollars"] == 0
        assert all(r["earnings_ndollars"] == 0 for r in rows)
    finally:
        await loop.aclose()


async def test_a_free_tier_holder_naming_a_model_is_paid_from_the_stake_allowance(
    tmp_path, connects
):
    """Free answers left today, no credit, a stake allowance: the router stays free (and
    never reaches a miner), and the named model is paid from the allowance, by a miner."""
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active(ALLOWANCE_DISCOUNT_BP)
        await grant_lock(loop)
        assert loop.sb.balance(W.USER) == 0
        before = loop.relay_calls()
        auto = await loop.ask("fugal/auto")
        assert auto.status_code == 200, auto.text
        assert loop.row(auto.json()["fugal"]["request_id"])["pay_tier"] == "free"
        assert loop.relay_calls() == before
        named = await loop.ask(MODEL)
        assert named.status_code == 200, named.text
        meta = named.json()["fugal"]
        assert meta["supplier"] == "miner"
        row = loop.row(meta["request_id"])
        assert (row["pay_tier"], row["state"]) == ("stake", "settled")
        assert row["collected_micro"] == row["bill_micro"]
    finally:
        await loop.aclose()


async def test_the_snapshot_carries_the_two_switches_only_with_a_stake_feature_on(
    tmp_path, connects
):
    """Tokenomics v8: with the lock records open, control writes version 5 with
    ``lockers_open`` and ``buyers_open`` (and their amounts in /health); with no stake
    feature, version 4 exactly as before, which every serving build reads."""
    from fugal_gateway.registry import snapshot as snap

    for env, version in ((GRANTS_ENV, snap.VERSION), (None, snap.VERSION_ONE_POOL_GATE)):
        sub = tmp_path / str(version)
        sub.mkdir()
        loop = build_loop(sub, env=env) if env else build_loop(sub)
        try:
            await loop.make_active()
            await loop.snapshot()
            doc = json.loads(pathlib.Path(loop.ctx.miners.miners.snapshot_path).read_text())
            assert doc["version"] == version
            health = (await loop.control_health())["registry"]["snapshot"]["pool"]
            if env:
                assert set(doc["pool"]) == {"open", "fill_bp", "lockers_open", "buyers_open"}
                assert doc["pool"]["lockers_open"] == doc["pool"]["open"]
                assert {"lockers_nd", "buyers_nd", "reserve_nd"} <= set(health)
                loaded = snap.load_snapshot(
                    loop.ctx.miners.miners.snapshot_path, now=doc["written_at"]
                )
                assert (loaded.lockers_open, loaded.buyers_open) == (
                    doc["pool"]["lockers_open"],
                    doc["pool"]["buyers_open"],
                )
            else:
                assert set(doc.get("pool") or {}) <= {"open", "fill_bp"}
        finally:
            await loop.aclose()
