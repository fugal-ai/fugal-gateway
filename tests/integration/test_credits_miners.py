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

import json
from datetime import timedelta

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

from .world import BLOCKS_PER_EPOCH, MODEL, NETUID, START_BLOCK, build_loop

USAGE = Usage(
    input_tokens=DEFAULT_USAGE["prompt_tokens"], output_tokens=DEFAULT_USAGE["completion_tokens"]
)
CHAT = "/v1/chat/completions"
NETWORK = HOTKEY_ENV["FUGAL_GATEWAY_CHAIN_NETWORK"]
GRANTS_ENV = {
    **STAKE_ENV,
    "FUGAL_GATEWAY_STAKE_GRANTS": "1",
    "FUGAL_STAKE_BUDGET_DAY_USD": "10",
    "FUGAL_STAKE_PER_USER_CAP_USD": "0.5",
}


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


async def router_budget_and_reservation(loop, monkeypatch, *, hotkey: bool, pay_tier: str):
    """A router request without max_tokens: sent with the entry's own budget (32000) and
    reserved at that full budget (since the review of ba2fb42 every account is admitted on
    the full worst case; it was the entry's statistical bound, 10000) against what this
    account can pay; settled and collected in full."""
    from fugal_gateway.billing.exposure import whole_micro, worst_case
    from fugal_gateway.handlers import run as run_module

    plans = []
    original = run_module.Run.start

    def start(self):
        plans.append((self.plan, self.plan.hold.reserved_pico))
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    before = loop.upstreams.by_host["openrouter.ai"].calls
    meta = await post_as(loop, W.chat(), hotkey=hotkey)
    monkeypatch.setattr(run_module.Run, "start", original)
    ((plan, reserved),) = plans
    # The entry's budget (32000), or its even share of what this account can pay (review
    # of 394b210), at least the entry's floor (10000).
    assert 10_000 <= plan.max_tokens <= 32_000 and plan.pay_tier.value == pay_tier
    sent = loop.upstreams.by_host["openrouter.ai"].requests[-1].json
    assert loop.upstreams.by_host["openrouter.ai"].calls == before + 1
    assert sent["max_tokens"] == plan.max_tokens  # what is sent is what is held
    usage = Usage(input_tokens=plan.reserved_input_tokens, output_tokens=plan.max_tokens)
    assert reserved == whole_micro(worst_case(plan.routes, plan.retail, usage, loop.gw.pricing)[1])
    assert reserved > 0
    row = loop.row(meta["request_id"])
    assert (row["state"], row["pay_tier"]) == ("settled", pay_tier)
    assert row["collected_micro"] == row["bill_micro"]
    assert loop.gw.exposure.reserved_pico(plan.hold.account) == 0
    return row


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
        worker_id = await loop.make_active()
        (route,) = loop.gw.miners.routes()
        earning = price(route.price, USAGE)
        assert earning > 0

        # ---- the day's allowance, granted by the control job from stake on the chain,
        # read through the miner side's reader (there is no other one in this process)
        assert loop.ctx.chain is loop.ctx.miners.chain
        assert loop.ctx.credits.grants.chain is loop.ctx.miners.chain
        loop.sb.add_link(W.USER, COLD.ss58)
        for back in (1, 2, 3):
            loop.sb.set_snapshot(
                COLD.ss58, loop.sb.today - timedelta(days=back), 100 * RAO_PER_ALPHA
            )
        loop.chain.set_stake(NETUID, COLD.ss58, 100 * RAO_PER_ALPHA)
        assert await loop.job(JOB_GRANTS)
        assert loop.sb.grants[(W.USER, loop.sb.today)][0] == 500_000
        assert ("stake_alpha_rao", NETUID, COLD.ss58, START_BLOCK) in loop.chain.calls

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
        assert loop.sb.stake_remaining(W.USER) == 500_000 - settled.stake_micro
        assert loop.sb.balance(W.USER) == 0
        # The stake part is always collected: the whole bill, so the whole earning.
        assert row["collected_micro"] == row["bill_micro"] == settled.stake_micro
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

        # ---- Part 1's rules on the stake tier: a router request is sent its entry's own
        # budget and reserved at the statistical bound against the allowance; a miner's
        # inflated usage is billed, collected and earned at the bounds
        stake_before = loop.sb.stake_remaining(W.USER)
        router_row = await router_budget_and_reservation(
            loop, monkeypatch, hotkey=False, pay_tier="stake"
        )
        capped = await inflated_miner_usage(loop, route, hotkey=False, pay_tier="stake")
        assert loop.sb.stake_remaining(W.USER) == (
            stake_before - router_row["bill_micro"] - capped["bill_micro"]
        )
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
        assert health["credits"]["stake_grants"]["last"]["granted_micro"] == 500_000
        assert "gamma_reader" not in health["credits"]  # that job is off here
        assert connects.calls == []  # no second reader was ever asked for
    finally:
        await loop.aclose()


MINERS_ONLY = {"x-fugal-providers": "miner"}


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

        # ---- Part 1's rules on a hotkey account: the router request is reserved at the
        # statistical bound against the wallet; inflated miner usage is capped
        router_row = await router_budget_and_reservation(
            loop, monkeypatch, hotkey=True, pay_tier="paid"
        )
        capped = await inflated_miner_usage(loop, route, hotkey=True, pay_tier="paid")
        assert loop.sb.wallet_balance(CUSTOMER.ss58) == (
            2_000_000 - billed - router_row["bill_micro"] - capped["bill_micro"]
        )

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
    """Stake allowance 20 micro left, credit $0.10: the worst case fits at admission. By
    settlement the credit has been spent down to 10 micro elsewhere. The stake part (20)
    is collected whole; of the paid part only the 10 micro the credit still held; the
    miner's effective earning in the signed ledger is scaled by (20 + 10) / bill."""
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        await loop.make_active()
        (route,) = loop.gw.miners.routes()
        earning = price(route.price, USAGE)
        loop.sb.add_link(W.USER, COLD.ss58)
        for back in (1, 2, 3):
            loop.sb.set_snapshot(
                COLD.ss58, loop.sb.today - timedelta(days=back), 100 * RAO_PER_ALPHA
            )
        loop.chain.set_stake(NETUID, COLD.ss58, 100 * RAO_PER_ALPHA)
        assert await loop.job(JOB_GRANTS)
        loop.sb.stake_spent[(W.USER, loop.sb.today)] = 500_000 - 20
        loop.sb.set_usage(W.USER, 1000, 0)
        loop.sb.set_credit(W.USER, 100_000)
        spent_elsewhere(loop, monkeypatch, False, lambda sb: sb.set_credit(W.USER, 10))

        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        row = loop.row(meta["request_id"])
        assert (row["state"], row["pay_tier"]) == ("settled", "stake")
        bill = row["bill_micro"]
        (settled,) = loop.sb.settlements.values()
        assert (settled.stake_micro, settled.bill_micro) == (20, bill - 20)
        assert row["balance_micro"] == 10 - (bill - 20) < 0  # the paid part ran into debt
        assert row["collected_micro"] == 20 + 10 < bill
        effective = effective_earn_pico(row)
        assert effective == earning * 30 // bill < earning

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
        await loop.make_active()
        loop.sb.add_link(W.USER, COLD.ss58)
        for back in (1, 2, 3):
            loop.sb.set_snapshot(
                COLD.ss58, loop.sb.today - timedelta(days=back), 100 * RAO_PER_ALPHA
            )
        loop.chain.set_stake(NETUID, COLD.ss58, 100 * RAO_PER_ALPHA)
        assert await loop.job(JOB_GRANTS)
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
