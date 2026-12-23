"""The control process with miner supply on: served-request feedback and its crash
safety, the chain reader that is chosen and guarded, the terms that reload, what the
finalizer job reports, and the registry listener."""

import asyncio
import json
import threading

import httpx
import pytest

from fugal_gateway import cli, control
from fugal_gateway.chain import substrate
from fugal_gateway.chain.reader import FINNEY_GENESIS
from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.finalizer import FakeEpochClock
from fugal_gateway.finalizer.publish import LocalDirPublisher, PublishError
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.registry import RegistryStore
from fugal_gateway.registry.store import NodeSecret, WorkerRegistration
from tests.fakes.chain import ChainDown, FakeChain
from tests.fakes.relay import FakeRelay, TestMiner
from tests.finalizer.helpers import ALICE, BOB, Crash, serve
from tests.integration.world import BLOCKS_PER_EPOCH, MODEL, NETUID, build_loop
from tests.registry.conftest import FakeResolver

from .test_miners_cli import set_terms


@pytest.fixture
async def loop(tmp_path):
    w = build_loop(tmp_path)
    yield w
    await w.aclose()


# ------------------------------------------------------------------ feedback: what counts


@pytest.mark.parametrize(
    ("row", "outcome"),
    [
        ({"state": "settled", "pricing_policy": "market"}, True),
        ({"state": "rejected", "pricing_policy": "market"}, True),  # billing refused; served
        ({"state": "settled", "pricing_policy": "unpriced"}, True),  # our price problem
        ({"state": "settled", "pricing_policy": "model_mismatch"}, False),  # another model
        ({"state": "settled", "pricing_policy": "not_delivered"}, False),  # failed midway
        ({"state": "abandoned", "abandon_reason": "The upstream model is unavailable"}, False),
        ({"state": "abandoned", "abandon_reason": "no usage"}, False),
        # The gateway's own doing: neither a success nor a failure of the miner.
        ({"state": "abandoned", "abandon_reason": "relay cancelled"}, None),
        ({"state": "abandoned", "abandon_reason": "deadline"}, None),
        ({"state": "abandoned", "abandon_reason": "internal error"}, None),
        ({"state": "abandoned", "abandon_reason": "accounting error"}, None),
        ({"state": "open"}, None),
        ({"state": "usage_known", "pricing_policy": "market"}, None),
    ],
)
def test_how_a_finished_row_counts(row, outcome):
    assert control.served_outcome(row) is outcome


def test_the_gateways_own_abandon_reasons_are_the_constants_the_run_writes():
    from fugal_gateway.handlers import run
    from fugal_gateway.ledger.journal import REASON_DEADLINE

    assert control.NOT_THE_MINERS == {
        run.RELAY_CANCELLED,
        run.ABANDON_INTERNAL,
        run.ABANDON_ACCOUNTING,
        REASON_DEADLINE,
    }


# ------------------------------------------------------------------ feedback: once each


@pytest.fixture
def parts(tmp_path):
    journal = SqliteJournal(tmp_path / "journal.sqlite")
    store = RegistryStore(tmp_path / "registry.sqlite")
    workers = {}
    for name, hotkey in (("w1", ALICE), ("w2", BOB)):
        store.invite(hotkey, 1)
        row, _ = store.register_worker(
            WorkerRegistration(
                hotkey=hotkey,
                endpoint=f"https://{name}.test",
                td_pubkey="aa" * 32,
                tls_spki_sha256="bb" * 32,
                providers=(("anthropic", ("abcdefghijkl",)),),
                accepted_terms_version="v1",
                timestamp=1,
                node_secret=NodeSecret("5e" * 32),
            ),
            f"digest-{name}",
            1,
            max_workers=8,
        )
        workers[name] = row.worker_id
    yield journal, store, workers, tmp_path / "served_feedback.json"
    journal.close()
    store.close()


def tallies(store, worker_id) -> tuple[int, int]:
    w = store.worker(worker_id)
    return (w.rel_ok, w.rel_fail)


def test_each_finished_row_is_counted_once_per_worker(parts):
    journal, store, workers, path = parts
    for _ in range(3):
        serve(journal, hotkey=ALICE, worker=workers["w1"])
    serve(journal, hotkey=ALICE, worker=workers["w1"], state="rejected")
    serve(journal, hotkey=ALICE, worker=workers["w1"], state="abandoned")
    serve(journal, hotkey=BOB, worker=workers["w2"])
    feedback = control.ServedFeedback(journal, store, path)
    assert feedback.run_once() == 6
    assert tallies(store, workers["w1"]) == (4, 1) and tallies(store, workers["w2"]) == (1, 0)
    assert feedback.run_once() == 0  # nothing new: nothing counted again
    assert tallies(store, workers["w1"]) == (4, 1)
    serve(journal, hotkey=BOB, worker=workers["w2"], state="abandoned")
    assert feedback.run_once() == 1
    assert tallies(store, workers["w2"]) == (1, 1)
    assert feedback.view()["served"] == 5 and feedback.view()["failed"] == 2
    assert feedback.window == 7


def test_a_deep_discount_counts_like_any_other_answer(parts):
    """2026-12-23: the price of an answer no longer decides whether it counts. Until then a
    served row billed more than 50% below retail added nothing to the worker's served count."""
    journal, store, workers, path = parts
    # Official rates of $1,000 a million tokens: the 120 tokens are worth 120,000,000,000
    # picodollars at retail and are billed 1,000,000, a discount of more than 99.99%.
    dear = PriceRow(in_pico=1_000_000_000, out_pico=1_000_000_000)
    rid = serve(journal, hotkey=ALICE, worker=workers["w1"], retail=dear)
    serve(journal, hotkey=ALICE, worker=workers["w1"], state="abandoned", retail=dear)
    (row,) = [r for r in journal.unassigned_miner_rows() if r["request_id"] == rid]
    assert row["retail_in_pico"] == 1_000_000_000 and row["bill_pico"] == 1_000_000
    feedback = control.ServedFeedback(journal, store, path)
    assert feedback.run_once() == 2
    assert tallies(store, workers["w1"]) == (1, 1)
    assert not hasattr(control, "deep_discount")


def test_a_restart_counts_nothing_twice(parts):
    journal, store, workers, path = parts
    for _ in range(4):
        serve(journal, hotkey=ALICE, worker=workers["w1"])
    assert control.ServedFeedback(journal, store, path).run_once() == 4
    restarted = control.ServedFeedback(journal, store, path)  # the cursor file is its memory
    assert restarted.window == 4 and restarted.run_once() == 0
    assert tallies(store, workers["w1"]) == (4, 0)
    assert json.loads(path.read_text())["v"] == 1


def test_a_crash_between_counting_and_saving_recounts_at_most_one_batch(parts, monkeypatch):
    """The tallies and the cursor are two files. Dying between them loses nothing and
    counts at most one batch a second time: never more, however many rows were waiting."""
    journal, store, workers, path = parts
    for _ in range(7):
        serve(journal, hotkey=ALICE, worker=workers["w1"])
    feedback = control.ServedFeedback(journal, store, path, batch=3)
    saves = []
    real_save = control.ServedFeedback._save

    def dying_save(self, counted):
        if len(saves) == 1:  # the second batch is counted, and its save never lands
            raise Crash
        saves.append(len(counted))
        real_save(self, counted)

    monkeypatch.setattr(control.ServedFeedback, "_save", dying_save)
    with pytest.raises(Crash):
        feedback.run_once()
    assert tallies(store, workers["w1"]) == (6, 0)  # two batches counted, one saved
    monkeypatch.undo()

    restarted = control.ServedFeedback(journal, store, path, batch=3)
    assert restarted.window == 3
    assert restarted.run_once() == 4  # the lost batch again (3), and the last row
    ok, fail = tallies(store, workers["w1"])
    assert (ok, fail) == (10, 0) and ok - 7 == 3  # exactly one batch over, no row missing
    assert restarted.run_once() == 0


def test_an_unreadable_cursor_starts_empty_and_says_so(parts, caplog):
    journal, store, workers, path = parts
    serve(journal, hotkey=ALICE, worker=workers["w1"])
    assert control.ServedFeedback(journal, store, path).run_once() == 1
    path.write_text("{ not json")
    again = control.ServedFeedback(journal, store, path)
    assert again.window == 0 and "cursor file is unreadable" in caplog.text
    assert again.run_once() == 1  # bounded by the rows still waiting for their epoch
    assert tallies(store, workers["w1"]) == (2, 0)


def test_rows_leave_the_window_when_their_epoch_closes_and_none_leaves_uncounted(parts):
    journal, store, workers, path = parts
    feedback = control.ServedFeedback(journal, store, path)
    through = control.FeedbackJournal(journal, feedback)
    first = [serve(journal, hotkey=ALICE, worker=workers["w1"]) for _ in range(2)]
    assert feedback.run_once() == 2
    # Finished after the last timed pass and closed straight away: the pass that runs
    # in front of the assignment still counts it.
    late = serve(journal, hotkey=ALICE, worker=workers["w1"])
    ids = [r["request_id"] for r in through.unassigned_miner_rows(include_abandoned=True)]
    assert sorted(ids) == sorted([*first, late])
    assert through.assign_epoch(5, ids) == 3
    assert tallies(store, workers["w1"]) == (3, 0)
    assert len(through.epoch_rows(5)) == 3
    assert feedback.run_once() == 0 and feedback.window == 0  # the window is empty again
    assert json.loads(path.read_text())["counted"] == []
    assert tallies(store, workers["w1"]) == (3, 0)


def test_the_ledger_never_waits_for_the_tallies(parts, caplog):
    """A feedback pass that fails does not stop an epoch from closing."""
    journal, store, workers, path = parts
    feedback = control.ServedFeedback(journal, store, path)
    rid = serve(journal, hotkey=ALICE, worker=workers["w1"])
    store.close()  # the registry database is gone
    through = control.FeedbackJournal(journal, feedback)
    assert through.assign_epoch(9, [rid]) == 1
    assert journal.get(rid)["epoch_index"] == 9
    assert "may go uncounted" in caplog.text


def test_a_row_for_a_worker_the_registry_does_not_know_is_harmless(parts):
    journal, store, workers, path = parts
    serve(journal, hotkey=ALICE, worker="wk_gone")
    feedback = control.ServedFeedback(journal, store, path)
    assert feedback.run_once() == 1 and feedback.run_once() == 0
    assert tallies(store, workers["w1"]) == (0, 0)


def test_feedback_is_safe_from_two_threads(parts):
    journal, store, workers, path = parts
    for _ in range(20):
        serve(journal, hotkey=ALICE, worker=workers["w1"])
    feedback = control.ServedFeedback(journal, store, path, batch=4)
    threads = [threading.Thread(target=feedback.run_once) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert tallies(store, workers["w1"]) == (20, 0)


# ------------------------------------------------------------------ the chain reader


def test_the_real_reader_is_chosen_by_configuration_and_never_built_in_a_test(monkeypatch):
    """``substrate`` (the default) asks ``SubstrateChainReader.connect`` for the configured
    network with the epoch clock's epoch length. The connect here is a stand-in: the real
    one needs the bittensor SDK and a node, and no test reaches it."""
    asked = []
    local = FakeChain()

    def connect(network="finney", **kwargs):
        asked.append((network, kwargs))
        return local

    monkeypatch.setattr(substrate.SubstrateChainReader, "connect", staticmethod(connect))
    miners = MinerConfig.from_env({"FUGAL_GATEWAY_CHAIN_NETWORK": "ws://127.0.0.1:9944"})
    assert miners.chain == "substrate"
    reader = control.connect_chain(miners, 360)
    assert asked == [("ws://127.0.0.1:9944", {"blocks_per_epoch": 360})]
    assert isinstance(reader, control.GuardedChainReader)
    assert reader.finalized_head().block == local.finalized_head().block
    assert MinerConfig.from_env({}).chain_network == "finney"  # production's default


def test_without_the_sdk_the_real_reader_fails_with_a_sentence():
    """Unpatched, in this environment: bittensor is not installed, so nothing connects."""
    with pytest.raises(ConfigError, match="cannot read the chain at FUGAL_GATEWAY_CHAIN_NETWORK"):
        control.connect_chain(MinerConfig(chain_network="ws://127.0.0.1:9"), 360)


async def test_a_reader_passed_in_is_used_and_the_real_one_is_not_built(tmp_path, monkeypatch):
    def never(*a, **kw):
        raise AssertionError("the real chain reader was constructed in a test")

    monkeypatch.setattr(substrate.SubstrateChainReader, "connect", staticmethod(never))
    monkeypatch.setattr(substrate.SubstrateChainReader, "__init__", never)
    monkeypatch.setattr(control, "connect_chain", never)
    loop = build_loop(tmp_path)
    try:
        assert isinstance(loop.ctx.miners.chain, control.GuardedChainReader)
        assert loop.ctx.miners.registry.chain is loop.ctx.miners.chain
        await loop.make_active()
        assert await loop.job(control.JOB_CHAIN) and await loop.job(control.JOB_FINALIZER)
        assert ("finalized_head",) in loop.chain.calls
    finally:
        await loop.aclose()


def test_the_guarded_reader_reconnects_after_a_failure_and_only_to_the_same_chain():
    chains = [FakeChain(head=10), FakeChain(head=20), FakeChain(genesis=FINNEY_GENESIS)]
    made = []

    def connect():
        made.append(chains[len(made)])
        return made[-1]

    reader = control.GuardedChainReader(connect)
    assert reader.finalized_head().block == 10 and len(made) == 1
    chains[0].fail("finalized_head")
    with pytest.raises(ChainDown):
        reader.finalized_head()
    assert reader.finalized_head().block == 20 and reader.reconnects == 1  # a new connection
    assert reader.genesis_hash() == chains[0].genesis_hash()
    # The next connection lands on another network: refused, every time it is tried.
    chains[1].fail("uid_of")
    with pytest.raises(ChainDown):
        reader.uid_of(NETUID, ALICE, 5)
    for _ in range(2):
        chains.append(FakeChain(genesis=FINNEY_GENESIS))
        with pytest.raises(ConfigError, match="another genesis hash"):
            reader.finalized_head()


def test_a_data_gap_is_not_a_connection_failure():
    chain = FakeChain()
    made = []

    def connect():
        made.append(1)
        return chain

    reader = control.GuardedChainReader(connect, keep=(ChainDown,))
    with pytest.raises(ChainDown):  # no pool inputs were set at that block
        reader.pool_inputs(NETUID, 1, 100)
    assert reader.block_hash(5) == chain.block_hash(5) and len(made) == 1


def test_the_guarded_reader_serialises_calls():
    """One socket: two threads never read at once."""
    inside, overlaps = [], []

    class Slow(FakeChain):
        def uid_of(self, netuid, hotkey, block):
            inside.append(1)
            if len(inside) > 1:
                overlaps.append(1)
            threading.Event().wait(0.005)
            inside.pop()
            return 1

    reader = control.GuardedChainReader(lambda: Slow())
    threads = [threading.Thread(target=reader.uid_of, args=(NETUID, ALICE, 1)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert overlaps == []


def test_the_epoch_clock_must_report_its_epoch_length():
    class NoLength:
        pass

    with pytest.raises(ConfigError, match="usable epoch length"):
        control.blocks_per_epoch_of(NoLength())


# ------------------------------------------------------------------ terms while running


async def test_new_terms_take_effect_without_a_restart(loop, tmp_path):
    await loop.make_active()
    assert (await loop.status())["workers"][0]["state"] == "active"
    assert await loop.job(control.JOB_TERMS)  # nothing changed: nothing to do

    assert set_terms(loop.env, tmp_path, "2026-12", "December terms.\n")[0] == 0
    assert await loop.job(control.JOB_TERMS)
    terms = (await loop.registry_call("GET", "/registry/v1/terms")).json()
    assert terms["version"] == "2026-12"
    worker = (await loop.status())["workers"][0]
    assert (worker["state"], worker["reason"]) == ("suspended", "terms_not_accepted")
    await loop.snapshot()
    loop.paid()
    assert (await loop.ask(MODEL)).json()["fugal"]["supplier"] == "openrouter"
    assert (await loop.control_health())["registry"]["terms_version"] == "2026-12"


async def test_a_broken_terms_pointer_keeps_the_old_terms_and_shows_in_health(loop, tmp_path):
    (tmp_path / "miners" / "terms.json").write_text("{ half a file")
    assert await loop.job(control.JOB_TERMS) is False
    health = await loop.control_health()
    assert health["jobs"][control.JOB_TERMS]["last_error"] == "ConfigError"
    assert health["status"] == "degraded" and health["registry"]["terms_version"] == "2026-11"


# ------------------------------------------------------------------ the finalizer job


async def served_once(loop) -> str:
    await loop.make_active()
    loop.paid()
    meta = (await loop.ask(MODEL)).json()["fugal"]
    assert meta["supplier"] == "miner"
    return meta["request_id"]


def to_block(loop, block: int) -> None:
    loop.chain.advance(block - loop.chain.finalized_head().block)


async def test_a_step_that_fails_is_retried_and_reported(loop, monkeypatch):
    await served_once(loop)
    to_block(loop, 3 * BLOCKS_PER_EPOCH + 5)

    def down(self, key, data):
        raise PublishError("storage is down")

    monkeypatch.setattr(LocalDirPublisher, "put", down)
    assert await loop.job(control.JOB_FINALIZER) is False
    health = await loop.control_health()
    assert health["jobs"][control.JOB_FINALIZER]["last_error"] == "FinalizerRetrying"
    assert health["status"] == "degraded"
    assert health["finalizer"]["open"] == ["e00000002"]
    assert health["finalizer"]["last_tick"]["actions"][-1] == ["e00000002", "retry"]

    monkeypatch.undo()  # storage is back: the same bytes go up at the next tick
    assert await loop.job(control.JOB_FINALIZER)
    health = await loop.control_health()
    assert health["status"] == "ok" and health["finalizer"]["last_published"] == 2
    assert health["finalizer"]["open"] == []


async def test_a_late_epoch_is_reported_until_its_rows_are_carried(loop):
    rid = await served_once(loop)
    # The control process was down across the whole publishing window of epoch 2.
    to_block(loop, 4 * BLOCKS_PER_EPOCH - 10)  # past the cutoff (boundary of 4, less 60)
    assert await loop.job(control.JOB_FINALIZER)  # late is an outcome, not a failure
    health = await loop.control_health()
    assert health["finalizer"]["late_waiting"] == ["e00000002"]
    assert health["status"] == "degraded"  # a person should know money is waiting
    assert ["e00000002", "late"] in health["finalizer"]["last_tick"]["actions"]
    assert not (loop.tmp / "ledger" / "inference" / "v1" / "e00000002").exists()

    to_block(loop, 4 * BLOCKS_PER_EPOCH + 5)  # epoch 3 ends: its ledger carries epoch 2
    assert await loop.job(control.JOB_FINALIZER)
    health = await loop.control_health()
    assert health["finalizer"]["late_waiting"] == [] and health["status"] == "ok"
    summary = json.loads(
        (loop.tmp / "ledger" / "inference" / "v1" / "e00000003" / "epoch_summary.json").read_text()
    )
    assert summary["carried_from"] == ["e00000002"] and summary["rows"] == 1
    assert loop.row(rid)["epoch_index"] == 2


async def test_a_conflicting_epoch_is_reported_and_nothing_is_overwritten(loop):
    await served_once(loop)
    to_block(loop, 3 * BLOCKS_PER_EPOCH + 5)
    other = loop.tmp / "ledger" / "inference" / "v1" / "e00000002"
    other.mkdir(parents=True)
    (other / "_FINALIZED").write_bytes(b"ab" * 32)  # somebody else's finalized ledger

    assert await loop.job(control.JOB_FINALIZER) is False
    health = await loop.control_health()
    assert health["jobs"][control.JOB_FINALIZER]["last_error"] == "FinalizerConflict"
    assert health["finalizer"]["conflict"] == ["e00000002"] and health["status"] == "degraded"
    assert (other / "_FINALIZED").read_bytes() == b"ab" * 32
    assert sorted(p.name for p in other.iterdir()) == ["_FINALIZED"]
    # The next tick has nothing to retry, but the epoch stays on the list for a person.
    assert await loop.job(control.JOB_FINALIZER)
    health = await loop.control_health()
    assert health["jobs"][control.JOB_FINALIZER]["last_error"] is None
    assert health["finalizer"]["conflict"] == ["e00000002"] and health["status"] == "degraded"


async def test_a_chain_that_cannot_be_read_is_a_retry_not_a_crash(loop):
    loop.chain.fail("finalized_head", times=1)
    assert await loop.job(control.JOB_FINALIZER) is False
    health = await loop.control_health()
    assert health["jobs"][control.JOB_FINALIZER]["last_error"] == "FinalizerRetrying"
    assert health["finalizer"]["last_tick"] == {
        "ok": False,
        "head_block": None,
        "error": "ChainDown",
        "actions": [],
    }
    assert await loop.job(control.JOB_FINALIZER)
    assert (await loop.control_health())["chain"]["reconnects"] == 1


# ------------------------------------------------------------------ the registry API


async def test_the_control_app_is_the_registry_api_and_health_and_no_admin_route(loop):
    terms = await loop.registry_call("GET", "/registry/v1/terms")
    assert terms.status_code == 200 and terms.json()["version"] == "2026-11"
    health = await loop.control_health()
    assert set(health) == {
        "status",
        "jobs",
        "journal",
        "registry",
        "feedback",
        "ramp",
        "finalizer",
        "chain",
    }
    assert health["chain"] == {
        "reader": "fake",
        "network": "finney",
        "genesis": loop.chain.genesis_hash(),
        "reconnects": 0,
    }
    assert health["registry"]["snapshot"] is None and health["journal"]["open"] == 0
    for path in ("/", "/registry/v1/invites", "/registry/v1/workers/suspend", "/admin"):
        for method in ("GET", "POST", "DELETE"):
            r = await loop.registry_call(method, path)
            assert r.status_code in (404, 405), (method, path)
            assert set(r.json()["error"]) == {"message", "type"}
    # Nothing in /health is a secret.
    text = json.dumps(health)
    assert loop.relay.node_secret not in text and "relay-1.test" not in text


async def test_every_health_field_is_explained_in_the_operations_guide(loop):
    import pathlib

    guide = (pathlib.Path(__file__).parents[2] / "docs" / "MINERS_OPERATIONS.md").read_text()
    await loop.make_active()
    assert await loop.job(control.JOB_FINALIZER)
    health = await loop.control_health()
    for block in ("registry", "feedback", "finalizer", "chain"):
        for key in health[block]:
            assert f"`{key}`" in guide or f"{block}.{key}" in guide, f"{block}.{key}"
    for key in next(iter(health["jobs"].values())):
        assert f"`{key}`" in guide, key
    for key in (await loop.serve_health())["miners"]:
        assert f"`{key}`" in guide, key


async def test_a_new_signing_key_resigns_what_was_built_but_not_yet_published(loop, monkeypatch):
    """Key rotation, as the operations guide describes it: published epochs are
    untouched; an epoch built under the old key and not yet out is built again."""
    import hashlib

    from fugal_gateway.finalizer import check_artifact
    from fugal_gateway.finalizer.artifact import UPLOAD_ORDER

    assert await loop.job(control.JOB_FINALIZER)  # epoch 1: published under the old key
    await served_once(loop)
    old_key = bytes.fromhex((await loop.control_health())["finalizer"]["public_key"])
    to_block(loop, 3 * BLOCKS_PER_EPOCH + 5)

    def down(self, key, data):
        raise PublishError("storage is down")

    monkeypatch.setattr(LocalDirPublisher, "put", down)
    assert await loop.job(control.JOB_FINALIZER) is False  # epoch 2: built, not uploaded
    monkeypatch.undo()

    new_key_file = loop.tmp / "ledger-new.key"
    new_key_file.write_bytes(hashlib.sha256(b"a second TEST key, not a secret").digest())
    new_key_file.chmod(0o600)
    env = {**loop.env, "FUGAL_GATEWAY_LEDGER_KEY_FILE": str(new_key_file)}
    await loop.ctx.aclose()
    loop.ctx = cli.build_control(
        loop.config,
        env,
        http=loop.sb.client(),
        miners=MinerConfig.from_env(env),
        seams=control.Seams(
            chain=loop.chain,
            epoch_clock=FakeEpochClock(BLOCKS_PER_EPOCH),
            relay_http=loop.relay_net,
            resolver=FakeResolver(),
            clock=loop.clock,
        ),
    )
    assert await loop.job(control.JOB_FINALIZER)
    new_key = bytes.fromhex((await loop.control_health())["finalizer"]["public_key"])
    assert new_key != old_key

    def files(epoch_id):
        root = loop.tmp / "ledger" / "inference" / "v1" / epoch_id
        return {name: (root / name).read_bytes() for name in UPLOAD_ORDER}

    assert check_artifact(files("e00000001"), public_key=old_key)["rows"] == 0
    assert check_artifact(files("e00000002"), public_key=new_key)["rows"] == 1
    with pytest.raises(Exception, match="does not verify"):
        check_artifact(files("e00000002"), public_key=old_key)


async def test_the_proxys_client_address_header_reaches_the_registry(tmp_path):
    loop = build_loop(tmp_path, env={"FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER": "X-Forwarded-For"})
    try:
        assert loop.ctx.miners.registry.config.client_address_header == "x-forwarded-for"
    finally:
        await loop.aclose()


async def test_run_control_serves_the_registry_api_on_its_own_loopback_listener(tmp_path):
    """The one test with a real socket: loopback, an ephemeral port, this process only."""
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    loop = build_loop(tmp_path, env={"FUGAL_GATEWAY_REGISTRY_PORT": str(port)})
    stop = asyncio.Event()
    task = asyncio.create_task(cli.run_control(loop.ctx, stop))
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if loop.ctx.listener is not None and loop.ctx.listener._server is not None:
                if loop.ctx.listener._server.started:
                    break
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(base_url=base, trust_env=False) as c:
            terms = await c.get("/registry/v1/terms")
            assert terms.status_code == 200 and terms.json()["version"] == "2026-11"
            unknown = await c.get(f"/registry/v1/miners/{TestMiner(seed=9).address}")
            assert unknown.status_code == 404
            for _ in range(100):
                health = (await c.get("/health")).json()
                if all(j["runs"] >= 1 for j in health["jobs"].values()):
                    break
                await asyncio.sleep(0.02)
        assert health["status"] == "ok", health["jobs"]
        assert all(j["last_error"] is None for j in health["jobs"].values())
        assert (tmp_path / "miners" / "registry_snapshot.json").exists()

        # The buyer API's port is a different socket: a second listener there is refused.
        taken = control.RegistryListener(loop.ctx.miners.app, "127.0.0.1", port)
        with pytest.raises(ConfigError, match="cannot bind the registry API"):
            await taken.start(asyncio.Event())
    finally:
        stop.set()
        await asyncio.wait_for(task, 10.0)
    assert loop.ctx.listener._task is None
    with pytest.raises(httpx.TransportError):
        async with httpx.AsyncClient(trust_env=False) as c:
            await c.get(f"http://127.0.0.1:{port}/health")
    await loop.gw.aclose()
    for c in loop.clients:
        await c.aclose()


async def test_a_second_worker_of_the_same_miner_joins_the_snapshot(loop):
    await loop.make_active()
    second = loop.relay_net.add(
        FakeRelay(hotkey=loop.miner.address, endpoint="https://relay-2.test", node_secret="6f" * 32)
    )
    loop.serve_net.add(second)
    assert (await loop.register(second)).status_code == 200
    await loop.probes()
    await loop.snapshot()
    assert (await loop.serve_health())["miners"]["workers"] == 2
    assert (await loop.control_health())["registry"]["workers"]["active"] == 2
