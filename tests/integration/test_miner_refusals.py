"""The negative paths of the loop: who is never registered, never selected, never reached,
and what the control process refuses to be."""

from __future__ import annotations

import asyncio
import json

import pytest

from fugal_gateway import cli, control
from fugal_gateway.chain.reader import FINNEY_GENESIS
from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.finalizer import FakeEpochClock
from fugal_gateway.handlers import run as run_module
from fugal_gateway.registry import MockAttestationVerifier
from tests.app import world as W
from tests.fakes.chain import FakeChain
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import FakeResolver

from .world import BLOCKS_PER_EPOCH, MODEL, NETUID, START_BLOCK, build_loop, write_files


def snapshot_workers(loop) -> list[str]:
    doc = json.loads((loop.tmp / "miners" / "registry_snapshot.json").read_text())
    return [w["worker_id"] for w in doc["workers"]]


async def served_by(loop, n: int = 1, **kw) -> set[str]:
    out = set()
    for _ in range(n):
        r = await loop.ask(**kw)
        assert r.status_code == 200, r.text
        out.add(r.json()["fugal"]["supplier"])
    return out


# ------------------------------------------------------------------ never registered


async def test_an_uninvited_hotkey_cannot_register_or_offer(loop):
    stranger = TestMiner(seed=7)
    loop.chain.register(NETUID, stranger.address, uid=99)  # on the subnet, but not invited
    relay = loop.relay_net.add(FakeRelay(hotkey=stranger.address, endpoint="https://relay-7.test"))

    refused = await loop.register(relay, stranger)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "unknown_hotkey"
    assert (await loop.offer(miner=stranger)).status_code == 403
    assert relay.requests == []  # the relay was never even asked for its attestation

    # Invited, then un-invited before registering: refused by name.
    assert loop.cli("miners", "invite", stranger.address)[0] == 0
    code, text = loop.cli("miners", "uninvite", stranger.address)
    assert code == 0 and "invite revoked" in text
    refused = await loop.register(relay, stranger)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "not_invited")
    await loop.snapshot()
    assert snapshot_workers(loop) == []


async def test_uninviting_a_serving_miner_takes_it_out_of_the_next_snapshot(loop):
    worker_id = await loop.make_active()
    loop.paid()
    assert await served_by(loop) == {"miner"}

    assert loop.cli("miners", "uninvite", loop.miner.address)[0] == 0
    await loop.snapshot()
    assert worker_id not in snapshot_workers(loop)
    before = loop.relay_calls()
    assert await served_by(loop, 3) == {"openrouter"}
    assert loop.relay_calls() == before
    worker = (await loop.status())["workers"][0]
    assert (worker["state"], worker["reason"]) == ("suspended", "not_invited")


@pytest.mark.parametrize(
    ("honest", "reason"),
    [(True, "binding_names_another_hotkey"), (False, "report_data_mismatch")],
)
async def test_a_worker_whose_attestation_binds_another_hotkey_never_serves(
    tmp_path, honest, reason
):
    """A relay that belongs to another hotkey: its attestation names (or, when it lies
    about the name, only its report data binds) a hotkey that is not the registrant's."""
    miner = TestMiner(seed=1)
    relay = FakeRelay(hotkey=miner.address, bad_binding="hotkey", binding_honest=honest)
    loop = build_loop(tmp_path, relay=relay)
    try:
        assert loop.cli("miners", "invite", loop.miner.address)[0] == 0
        refused = await loop.register()
        assert refused.status_code == 422
        error = refused.json()["error"]
        assert error["code"] == "attestation_failed" and reason in error["message"]
        assert (await loop.offer()).status_code == 200  # an offer with no worker to serve it

        await loop.probes()  # nothing is sent to an unattested relay, node secret included
        assert [r.path for r in relay.requests] == ["/attestation/info"]
        await loop.snapshot()
        assert snapshot_workers(loop) == []
        worker = (await loop.status())["workers"][0]
        assert worker["state"] == "suspended" and reason in worker["reason"]

        loop.paid()
        assert await served_by(loop, 3) == {"openrouter"}
        assert relay.forwarded == []
    finally:
        await loop.aclose()


# ------------------------------------------------------------------ never selected


async def test_a_suspended_worker_is_never_selected(loop):
    worker_id = await loop.make_active()
    loop.paid()
    assert await served_by(loop) == {"miner"}

    code, text = loop.cli("miners", "suspend", worker_id, "--note", "under review")
    assert code == 0 and "suspended" in text
    await loop.snapshot()
    assert snapshot_workers(loop) == []
    before = loop.relay_calls()
    assert await served_by(loop, 5) == {"openrouter"}
    assert loop.relay_calls() == before
    assert (await loop.serve_health())["miners"]["routes"] == 0
    worker = (await loop.status())["workers"][0]
    assert (worker["state"], worker["reason"]) == ("suspended", "suspended_by_operator")

    # The suspension is on the hotkey, and the operator's list says which kind it is.
    code, listing = loop.cli("miners", "list")
    assert code == 0 and "operator_suspended=yes (under review)" in listing
    assert f"{worker_id} " in listing and "suspended=operator(hotkey)" in listing

    # Lifted (by hotkey this time): back on probation, and not served until it has
    # passed the checks again.
    code, text = loop.cli("miners", "unsuspend", loop.miner.address)
    assert code == 0 and "un-suspended" in text
    assert "operator_suspended=no" in loop.cli("miners", "list")[1]
    await loop.snapshot()
    assert snapshot_workers(loop) == []
    await loop.probes()
    await loop.snapshot()
    assert snapshot_workers(loop) == [worker_id]
    assert await served_by(loop) == {"miner"}


async def test_a_stale_snapshot_serves_no_miner(loop):
    """The control process stops writing: past the age limit the serving process drops
    every miner route by itself, and says so in /health."""
    await loop.make_active()
    loop.paid()
    assert await served_by(loop) == {"miner"}
    loop.clock.advance(loop.miners.snapshot_max_age_s + 1)
    before = loop.relay_calls()
    assert await served_by(loop, 2) == {"openrouter"}
    assert loop.relay_calls() == before
    health = (await loop.serve_health())["miners"]
    assert (health["snapshot"], health["routes"]) == ("stale", 0)


# ------------------------------------------------------------------ never reached


async def test_a_free_tier_request_never_reaches_a_miner(loop):
    """The free tier is the router only (stage 1): a named model without credit is a 402
    before any supplier is called, and the router's answer stays on its pinned route."""
    await loop.make_active()
    assert (await loop.serve_health())["miners"]["routes"] == 1
    before = loop.relay_calls()
    refused = await loop.ask(MODEL)  # the buyer has free answers left today, no credit
    assert refused.status_code == 402, refused.text
    assert refused.json()["error"]["type"] == "insufficient_credit"
    answer = await loop.ask("fugal/auto")
    assert answer.status_code == 200, answer.text
    meta = answer.json()["fugal"]
    assert meta["supplier"] != "miner"
    assert loop.relay_calls() == before
    row = loop.row(meta["request_id"])
    assert row["pay_tier"] == "free" and row["miner_hotkey"] is None and row["worker_id"] is None

    loop.paid()  # the same buyer, paying: now the miner is chosen
    assert await served_by(loop) == {"miner"}


async def test_without_a_worst_case_reservation_no_request_reaches_a_miner(loop):
    """A miner route is used only by a request whose plan holds a worst-case reservation
    at the miner's retail bill. A paid buyer whose balance does not cover the worst case
    is refused before any supplier is called; no miner is ever handed the work."""
    await loop.make_active()
    loop.paid(credit_micro=10_000)  # $0.01: under a 4096-token answer's worst case (~$0.06)
    before = loop.relay_calls()
    answer = await loop.ask(MODEL)
    assert answer.status_code == 402, answer.text
    assert answer.json()["error"]["type"] == "insufficient_credit"
    assert loop.relay_calls() == before
    assert loop.gw.exposure.reserved_pico(W.USER) == 0
    assert loop.ctx.journal.unassigned_miner_rows(include_abandoned=True) == []


async def test_a_buyer_covering_the_worst_case_is_served_by_a_miner_one_who_cannot_is_not(
    tmp_path, monkeypatch
):
    """End to end, the exposure component deciding miner supply: three paid buyers of the
    same model, restricted to the miner, or the miner and a reseller (whose bill is below
    retail).

    - $5 of credit covers the worst case at retail: the miner serves (miner only allowed),
      and the request held a reservation of at least the miner's retail bill while it ran;
      with the reseller allowed too, the miner stays in the plan.
    - $0.03 covers the reseller's worst case (~$0.017) but not retail (~$0.041): the miner
      is dropped and the reseller serves; the relay is never called.
    - $0.01 covers neither: refused 402, nothing called."""
    loop = build_loop(tmp_path, env={"CHEAPER_API_KEY": "rs-test-not-a-key"})
    try:
        await loop.make_active()
        miner_only = {"x-fugal-providers": "miner"}
        both = {"x-fugal-providers": "miner,reseller", "x-test-all-suppliers": "1"}
        seen: list[tuple[bool, int, tuple[str, ...]]] = []
        original = run_module.Run.start

        def start(self):
            seen.append(
                (
                    self.plan.holds_reservation,
                    self.plan.hold.reserved_pico,
                    tuple(r.cls.value for r in self.plan.routes),
                )
            )
            original(self)

        monkeypatch.setattr(run_module.Run, "start", start)
        loop.paid(credit_micro=5_000_000)
        served = await loop.ask(MODEL, headers=miner_only)
        assert served.status_code == 200, served.text
        meta = served.json()["fugal"]
        assert meta["supplier"] == "miner"
        holds, reserved, classes = seen[-1]
        assert holds and "miner" in classes
        row = loop.row(meta["request_id"])
        retail = W.RETAIL
        usage_out = 4096  # no max_tokens sent: the gateway's default budget
        assert reserved >= usage_out * retail.out_pico  # at least the retail output
        assert row["miner_hotkey"] == loop.miner.address
        # With the reseller allowed too, the plan keeps the miner as a route (the reseller,
        # cheaper, is tried first): the reservation covers both.
        assert (await loop.ask(MODEL, headers=both)).status_code == 200
        assert seen[-1][0] and set(seen[-1][2]) == {"reseller", "miner"}

        loop.paid(credit_micro=30_000)
        before = loop.relay_calls()
        middle = await loop.ask(MODEL, headers=both)
        assert middle.status_code == 200, middle.text
        meta = middle.json()["fugal"]
        assert meta["supplier"] == "cheaper"
        assert seen[-1][2] == ("reseller",)
        assert loop.relay_calls() == before

        loop.paid(credit_micro=10_000)
        poor = await loop.ask(MODEL, headers=both)
        assert poor.status_code == 402, poor.text
        assert loop.relay_calls() == before
        assert len(seen) == 3  # the refused request never reached a Run
        assert loop.gw.exposure.reserved_pico(W.USER) == 0
    finally:
        await loop.aclose()


async def test_fugal_auto_never_reaches_a_miner(loop):
    """The router picks the very model the miner offers; the call still stays on the
    pinned route, because no parity record says the miner's route is that call."""
    await loop.make_active()
    loop.paid()
    before = loop.relay_calls()
    for _ in range(3):
        answer = await loop.ask("fugal/auto")
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["worker_model"] == MODEL  # the model the miner sells
        assert meta["supplier"] == "openrouter"
        row = loop.row(meta["request_id"])
        assert row["route_pinned"] == 1 and row["miner_hotkey"] is None
    assert loop.relay_calls() == before
    assert await served_by(loop) == {"miner"}  # the named model, same buyer


# ------------------------------------------------------------------ never on mainnet


def seams(chain) -> control.Seams:
    return control.Seams(
        chain=chain,
        epoch_clock=FakeEpochClock(BLOCKS_PER_EPOCH),
        resolver=FakeResolver(),
    )


def test_the_mock_verifier_is_refused_on_mainnets_genesis(tmp_path, capsys, monkeypatch):
    env = write_files(tmp_path)
    assert (
        cli.main(["miners", "terms", "--version", "v1", "--file", str(tmp_path / "terms.txt")], env)
        == 0
    )
    from fugal_gateway.config import GatewayConfig

    config, miners = GatewayConfig.from_env(env), MinerConfig.from_env(env)
    mainnet = FakeChain(genesis=FINNEY_GENESIS, head=START_BLOCK)

    # 1. The verifier itself.
    with pytest.raises(Exception, match="finney"):
        MockAttestationVerifier(mainnet)
    # 2. The control process, however the reader got there.
    with pytest.raises(ConfigError, match="mock attestation refuses to run against finney"):
        cli.build_control(config, env, miners=miners, seams=seams(mainnet))
    assert not (tmp_path / "miners" / "registry.sqlite").exists()  # nothing was opened
    # 3. A genesis written without the 0x prefix, or in capitals, is the same chain.
    for spelling in (FINNEY_GENESIS.upper().replace("0X", "0x"), FINNEY_GENESIS[2:]):
        with pytest.raises(ConfigError, match="finney"):
            cli.build_control(config, env, miners=miners, seams=seams(FakeChain(genesis=spelling)))
    # 4. A chain that cannot say what it is gives no mock either.
    silent = FakeChain(head=START_BLOCK)
    silent.fail("genesis_hash", times=99)
    with pytest.raises(Exception):  # noqa: B017 - any refusal will do; none is a verifier
        cli.build_control(config, env, miners=miners, seams=seams(silent))
    # 5. The command line: the real reader's connection reports mainnet's genesis.
    real = {**env, "FUGAL_GATEWAY_CHAIN": "substrate", "FUGAL_EPOCH_INTERVAL": "4320"}
    monkeypatch.setattr(control, "subnet_epoch_clock", lambda m: FakeEpochClock(BLOCKS_PER_EPOCH))
    monkeypatch.setattr(
        control, "connect_chain", lambda m, bpe: control.GuardedChainReader(lambda: mainnet)
    )
    local = {**real, "FUGAL_GATEWAY_CHAIN_NETWORK": "ws://127.0.0.1:9944"}
    assert cli.main(["control", "--check"], local) == 2
    assert "mock attestation refuses to run against finney" in capsys.readouterr().err
    # 6. And a network setting that names mainnet is refused before anything connects.
    for network in ("finney", "", "archive", "wss://entrypoint-finney.opentensor.ai:443"):
        named = {**real, "FUGAL_GATEWAY_CHAIN_NETWORK": network}
        assert cli.main(["control", "--check"], named) == 2
        assert "mock is refused on mainnet" in capsys.readouterr().err
    # The positive control: the same configuration on a chain that is not mainnet starts.
    ctx = cli.build_control(config, env, miners=miners, seams=seams(FakeChain(head=START_BLOCK)))
    assert ctx.miners.registry.verifier.mock is True
    asyncio.run(ctx.aclose())


# ------------------------------------------------------------------ one job failing


async def test_one_control_job_raising_does_not_stop_the_others(loop, monkeypatch):
    await loop.make_active()

    async def broken(now):
        raise RuntimeError("relay-1.test said something that must not be logged: CANARY")

    monkeypatch.setattr(loop.ctx.miners.registry, "refresh_attestations", broken)
    before = {name: s.runs for name, s in loop.ctx.jobs.state.items()}
    loop.ctx.jobs.start()
    try:
        for _ in range(200):
            await asyncio.sleep(0.02)
            state = loop.ctx.jobs.state
            if all(
                state[name].runs >= before[name] + 2
                for name in before
                if name != control.JOB_SNAPSHOT
            ):
                break
    finally:
        await loop.ctx.jobs.stop()

    health = await loop.control_health()
    jobs = health["jobs"]
    assert jobs[control.JOB_ATTEST]["last_error"] == "RuntimeError"
    assert jobs[control.JOB_ATTEST]["failures"] >= 2
    for name in before:
        assert jobs[name]["runs"] >= before[name] + (1 if name == control.JOB_SNAPSHOT else 2)
        assert jobs[name]["last_run_at"] is not None and jobs[name]["last_run_age_s"] is not None
        if name != control.JOB_ATTEST:
            assert (jobs[name]["failures"], jobs[name]["last_error"]) == (0, None), name
    assert health["status"] == "degraded"  # one job is failing, and /health says which
    # The worker the failing job could not re-attest is still served: its last verdict
    # stands until it is too old.
    loop.paid()
    await loop.snapshot()
    assert await served_by(loop) == {"miner"}

    # The job recovers by itself at its next pass.
    monkeypatch.undo()
    assert await loop.job(control.JOB_ATTEST)
    assert (await loop.control_health())["status"] == "ok"
