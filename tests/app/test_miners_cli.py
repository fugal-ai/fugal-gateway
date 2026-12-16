"""``fugal-gateway miners ...``, and ``serve`` / ``control`` / ``env`` with miner supply on:
what the operator types, what is printed, and what stops a start with a sentence."""

import asyncio
import hashlib
import json

import pytest

from fugal_gateway import cli, control
from fugal_gateway.config import MINER_ENV, ConfigError, GatewayConfig, MinerConfig
from fugal_gateway.finalizer import FakeEpochClock
from fugal_gateway.registry import RegistryStore
from tests.fakes.chain import FakeChain
from tests.fakes.relay import TestMiner
from tests.fakes.supabase import SERVICE_KEY
from tests.finalizer.helpers import TEST_SEED
from tests.integration.world import BLOCKS_PER_EPOCH, START_BLOCK, write_files

from . import world as W
from .test_cli import Out

HOTKEY = TestMiner(seed=3).address


@pytest.fixture
def env(tmp_path):
    return write_files(tmp_path)


def run(env, *argv):
    out = Out()
    return cli.main(list(argv), dict(env), out), out.text


def set_terms(env, tmp_path, version="2026-11", text=None, **kw):
    path = tmp_path / f"terms-{version}.txt"
    if text is not None or not path.exists():
        path.write_text(text or f"Terms {version}. Test text only.\n")
    extra = [x for k, v in kw.items() for x in (f"--{k}", v)]
    return run(env, "miners", "terms", "--version", version, "--file", str(path), *extra)


# ------------------------------------------------------------------ invites


def test_invite_uninvite_and_list(env, tmp_path, capsys):
    assert run(env, "miners", "list") == (0, "miners: 0 known, 0 invited\n")
    code, text = run(env, "miners", "invite", HOTKEY)
    assert code == 0 and text == f"invited {HOTKEY}\n"
    assert run(env, "miners", "invite", HOTKEY)[0] == 0  # again: no harm
    code, text = run(env, "miners", "list")
    assert "1 known, 1 invited" in text and f"{HOTKEY} invited=yes terms=- uid=-" in text

    code, text = run(env, "miners", "uninvite", HOTKEY)
    assert code == 0 and "invite revoked" in text
    assert "is not on the invite list; nothing changed" in run(env, "miners", "uninvite", HOTKEY)[1]
    assert f"{HOTKEY} invited=no" in run(env, "miners", "list")[1]
    other = TestMiner(seed=4).address
    assert "nothing changed" in run(env, "miners", "uninvite", other)[1]

    # The database the control process reads is the one that was written.
    store = RegistryStore(tmp_path / "miners" / "registry.sqlite")
    try:
        assert [(m.hotkey, m.invited) for m in store.miners()] == [(HOTKEY, False)]
    finally:
        store.close()


@pytest.mark.parametrize("bad", ["not-a-hotkey", HOTKEY[:-1] + "!", "5" * 48, ""])
def test_a_malformed_hotkey_is_refused_and_nothing_is_written(env, tmp_path, capsys, bad):
    assert run(env, "miners", "invite", bad)[0] == 2
    assert "not an SS58 address" in capsys.readouterr().err
    assert run(env, "miners", "list")[1].startswith("miners: 0 known")


def test_the_commands_need_the_state_directory(env, tmp_path, capsys):
    assert run({**env, "FUGAL_GATEWAY_MINERS_DIR": ""}, "miners", "invite", HOTKEY)[0] == 2
    assert "FUGAL_GATEWAY_MINERS_DIR is not set" in capsys.readouterr().err
    gone = {**env, "FUGAL_GATEWAY_MINERS_DIR": str(tmp_path / "nowhere")}
    assert run(gone, "miners", "list")[0] == 2
    assert "does not exist" in capsys.readouterr().err
    # They do not need miner supply switched on: the operator prepares first.
    assert run({**env, "FUGAL_GATEWAY_MINERS": "0"}, "miners", "invite", HOTKEY)[0] == 0
    with pytest.raises(SystemExit):
        cli.main(["miners"], dict(env), Out())  # an action is required


def test_suspend_and_unsuspend_name_a_worker_that_exists(env, capsys):
    assert run(env, "miners", "suspend", "wk_nope")[0] == 2
    assert "there is no miner or worker 'wk_nope'" in capsys.readouterr().err
    assert run(env, "miners", "unsuspend", "wk_nope")[0] == 2


def test_list_shows_each_providers_logging_state_and_bound_host(env):
    from fugal_gateway.registry.store import NodeSecret, RegistryStore, WorkerRegistration

    store = RegistryStore(MinerConfig.from_env(env).registry_db)
    try:
        store.invite(HOTKEY, 1)
        target = {
            "host": "us-central1-aiplatform.googleapis.com",
            "region": "us-central1",
            "project": "p1",
            "models": ["gemini-2.5-pro"],
        }
        reg = WorkerRegistration(
            hotkey=HOTKEY,
            endpoint="https://relay.test",
            td_pubkey="ab" * 32,
            tls_spki_sha256="cd" * 32,
            providers=(("openai", ("a" * 12,)), ("vertex", ("b" * 12,))),
            accepted_terms_version="3",
            timestamp=2,
            node_secret=NodeSecret("ef" * 32),
            targets={"vertex": target},
        )
        w, _ = store.register_worker(reg, "0" * 64, 2, max_workers=4)
        store.set_logging(w.worker_id, {"vertex": {"state": "enabled", "checked_at": 2}})
    finally:
        store.close()
    text = run(env, "miners", "list")[1]
    assert "    openai slots=1 logging=unknown\n" in text
    assert "    vertex slots=1 logging=enabled target=us-central1-aiplatform.googleapis.com" in text


# ------------------------------------------------------------------ terms


def test_terms_are_set_shown_and_kept_as_the_exact_bytes(env, tmp_path, capsys):
    assert run(env, "miners", "terms")[0] == 2
    assert "no miner terms are set" in capsys.readouterr().err

    text = "Miner terms.\r\nSecond line, with a tab\tand no final newline"
    code, out = set_terms(env, tmp_path, "2026-11", text, url="https://fugalai.com/miner-terms")
    digest = hashlib.sha256(text.encode()).hexdigest()
    assert code == 0 and f"version 2026-11, sha256 {digest}" in out
    code, out = run(env, "miners", "terms")
    assert code == 0 and digest in out and "https://fugalai.com/miner-terms" in out
    miners = MinerConfig.from_env(env)
    terms = control.load_terms(miners)
    assert (terms.version, terms.text_sha256) == ("2026-11", digest)
    assert terms.public() == {
        "version": "2026-11",
        "text_sha256": digest,
        "url": "https://fugalai.com/miner-terms",
    }

    # Editing the source file afterwards changes nothing: the kept copy is what counts.
    (tmp_path / "terms-2026-11.txt").write_text("something else entirely")
    assert control.load_terms(miners).text_sha256 == digest
    # A version names one text: other bytes under the same label are refused ...
    assert set_terms(env, tmp_path, "2026-11")[0] == 2
    assert "already set with another text" in capsys.readouterr().err
    assert control.load_terms(miners).text_sha256 == digest
    # ... and a new version replaces it.
    code, out = set_terms(env, tmp_path, "2026-12", "December terms.\n")
    assert code == 0 and control.load_terms(miners).version == "2026-12"
    # Going back to a version already set, with its own text, is allowed.
    assert set_terms(env, tmp_path, "2026-11", text)[0] == 0
    assert control.load_terms(miners).text_sha256 == digest


def test_terms_version_3_from_the_relay_document_needs_no_code_change(env, tmp_path):
    """The relay lane's revised miner terms (``docs/INFERENCE_MINER_TERMS.md`` of
    fugal-subnet-inference ``relay/clouds`` at 0980f2f, copied as a fixture) are
    published with the same command as any text: the hash is computed from the file's
    exact bytes, nothing is hard-coded, and a version 1 already set is replaced."""
    import pathlib

    doc = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "relay"
    doc = doc / "INFERENCE_MINER_TERMS_0980f2f.md"
    assert "version 3" in doc.read_text()
    assert set_terms(env, tmp_path, "2")[0] == 0
    code, out = run(env, "miners", "terms", "--version", "3", "--file", str(doc))
    digest = hashlib.sha256(doc.read_bytes()).hexdigest()
    assert code == 0 and f"version 3, sha256 {digest}" in out
    terms = control.load_terms(MinerConfig.from_env(env))
    assert (terms.version, terms.text_sha256) == ("3", digest)


def test_terms_refusals(env, tmp_path, capsys):
    assert run(env, "miners", "terms", "--version", "v1")[0] == 2
    assert "needs both --version and --file" in capsys.readouterr().err
    assert run(env, "miners", "terms", "--version", "v1", "--file", str(tmp_path / "no"))[0] == 2
    assert "cannot read the terms text file" in capsys.readouterr().err
    assert set_terms(env, tmp_path, "bad version!")[0] == 2
    assert set_terms(env, tmp_path, "v1", "   \n")[0] == 2
    assert "empty" in capsys.readouterr().err


def test_a_kept_terms_text_that_was_tampered_with_is_refused(env, tmp_path):
    assert set_terms(env, tmp_path, "v1")[0] == 0
    miners = MinerConfig.from_env(env)
    (tmp_path / "miners" / "terms" / "v1.txt").write_text("quietly different")
    with pytest.raises(ConfigError, match="has changed since it was set"):
        control.load_terms(miners)
    (tmp_path / "miners" / "terms.json").write_text("{")
    with pytest.raises(ConfigError, match="unreadable"):
        control.load_terms(miners)


# ------------------------------------------------------------------ the ledger key


def test_ledger_key_prints_the_public_half_only(env, tmp_path, capsys):
    code, text = run(env, "miners", "ledger-key")
    assert code == 0
    signer = control.build_signer(MinerConfig.from_env(env))
    assert signer.key_id in text and signer.public_key_hex in text
    assert TEST_SEED.hex() not in text and "pin this in the subnet release" in text
    assert run({**env, "FUGAL_GATEWAY_LEDGER_KEY_FILE": ""}, "miners", "ledger-key")[0] == 2
    assert "FUGAL_GATEWAY_LEDGER_KEY_FILE is not set" in capsys.readouterr().err
    (tmp_path / "bad.key").write_text("not a key")
    bad = {**env, "FUGAL_GATEWAY_LEDGER_KEY_FILE": str(tmp_path / "bad.key")}
    assert run(bad, "miners", "ledger-key")[0] == 2
    assert "not a key" not in capsys.readouterr().err  # the content is never echoed


# ------------------------------------------------------------------ env and serve


def test_env_lists_every_miner_variable():
    code, text = run({}, "env")
    assert code == 0
    for name in MINER_ENV:
        assert name in text, name
    assert "docs/MINERS_OPERATIONS.md" in text


def test_serve_check_with_miner_supply_on(env, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    code, text = run({**env, "OPENROUTER_API_KEY": W.OPENROUTER_KEY}, "serve", "--check")
    assert code == 0
    assert "miner supply: ON" in text and "registry_snapshot.json" in text
    assert "suppliers: cheaper, host, miner, openrouter" in text
    assert "PRIVATE" not in text and SERVICE_KEY not in text
    # No snapshot exists yet: that is a state, not a start-up failure.

    assert run({**env, "FUGAL_GATEWAY_MINERS_DIR": ""}, "serve", "--check")[0] == 2
    assert "FUGAL_GATEWAY_MINERS_DIR is not set" in capsys.readouterr().err
    (tmp_path / "upstreams.json").write_text("{}")
    bad = {**env, "FUGAL_GATEWAY_RELAY_UPSTREAMS": str(tmp_path / "upstreams.json")}
    assert run(bad, "serve", "--check")[0] == 2
    assert "FUGAL_GATEWAY_RELAY_UPSTREAMS: upstreams.json" in capsys.readouterr().err


def test_a_catalog_supplier_named_miner_is_refused(env, tmp_path):
    doc = W.catalog_doc()
    doc["routes"][1]["supplier_id"] = "miner"
    (tmp_path / "catalog.json").write_text(json.dumps(doc))
    suppliers = json.loads(json.dumps(W.SUPPLIERS_DOC))
    suppliers["suppliers"][0]["supplier_id"] = "miner"
    (tmp_path / "suppliers.json").write_text(json.dumps(suppliers))
    with pytest.raises(ConfigError, match="the miner supply's own"):
        cli.build_gateway(
            GatewayConfig.from_env(env),
            env,
            picker=W.PricedPicker(always=W.ENTRY),
            miners=MinerConfig.from_env(env),
        )


# ------------------------------------------------------------------ control


@pytest.fixture
def chain_seam(monkeypatch):
    """What the command line would connect to, replaced: a clock and a local chain."""
    chain = FakeChain(head=START_BLOCK)
    calls = []

    def connect(miners, blocks_per_epoch):
        calls.append((miners.chain_network, blocks_per_epoch))
        return control.GuardedChainReader(lambda: chain)

    monkeypatch.setattr(control, "subnet_epoch_clock", lambda m: FakeEpochClock(BLOCKS_PER_EPOCH))
    monkeypatch.setattr(control, "connect_chain", connect)
    return calls


def real_chain(env):
    return {
        **env,
        "FUGAL_GATEWAY_CHAIN": "substrate",
        "FUGAL_GATEWAY_CHAIN_NETWORK": "ws://127.0.0.1:9944",
        "FUGAL_EPOCH_INTERVAL": "4320",
    }


def test_control_check_with_miner_supply_on(env, tmp_path, chain_seam):
    assert set_terms(env, tmp_path)[0] == 0
    code, text = run(real_chain(env), "control", "--check")
    assert code == 0, text
    assert (
        "jobs: reconcile, registry-terms, registry-approved, registry-chain, registry-attest, "
        "registry-probe, "
        "registry-snapshot, miner-feedback, finalizer" in text
    )
    assert "registry API on http://127.0.0.1:8091" in text and "behind the reverse proxy" in text
    assert "attestation: MOCK" in text and "NOT verified" in text
    assert "network ws://127.0.0.1:9944" in text and f"{BLOCKS_PER_EPOCH} blocks per epoch" in text
    signer = control.build_signer(MinerConfig.from_env(env))
    assert f"public key {signer.public_key_hex}" in text and "terms: version 2026-11" in text
    assert TEST_SEED.hex() not in text and SERVICE_KEY not in text
    # The reader was asked for by network, with the epoch clock's own epoch length.
    assert chain_seam == [("ws://127.0.0.1:9944", BLOCKS_PER_EPOCH)]
    # --check built everything and ran nothing: no snapshot, nothing published.
    assert not (tmp_path / "miners" / "registry_snapshot.json").exists()
    assert list((tmp_path / "ledger").iterdir()) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"FUGAL_GATEWAY_CHAIN": "fake"}, "FUGAL_GATEWAY_CHAIN=fake is for tests"),
        ({"FUGAL_GATEWAY_CATALOG": ""}, "FUGAL_GATEWAY_CATALOG is not set"),
        ({"FUGAL_GATEWAY_MINERS_DIR": ""}, "FUGAL_GATEWAY_MINERS_DIR is not set"),
        ({"FUGAL_GATEWAY_LEDGER_KEY_FILE": ""}, "FUGAL_GATEWAY_LEDGER_KEY_FILE is not set"),
        ({"FUGAL_GATEWAY_LEDGER_DIR": ""}, "no place to publish the epoch ledger"),
        ({"FUGAL_GATEWAY_LEDGER_DIR": "/nonexistent/ledger"}, "is not a writable directory"),
        (
            {"FUGAL_GATEWAY_LEDGER_S3_BUCKET": "ledger", "FUGAL_GATEWAY_LEDGER_S3_ENDPOINT": "x"},
            "not both",
        ),
        ({"FUGAL_GATEWAY_REGISTRY_PORT": "8090"}, "needs a listener of its own"),
        ({"FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS": "360"}, "leaves no time to publish"),
        ({"FUGAL_GATEWAY_ATTESTATION": "real"}, "FUGAL_GATEWAY_RELAY_APPROVED is not set"),
        ({"FUGAL_GATEWAY_RELAY_UPSTREAMS": "/nonexistent.json"}, "RELAY_UPSTREAMS"),
    ],
)
def test_control_refuses_to_start_with_a_sentence(
    env, tmp_path, chain_seam, capsys, change, message
):
    assert set_terms(env, tmp_path)[0] == 0
    assert run({**real_chain(env), **change}, "control", "--check")[0] == 2
    err = capsys.readouterr().err
    assert message in err and "Traceback" not in err


def test_control_without_terms_says_how_to_set_them(env, chain_seam, capsys):
    assert run(real_chain(env), "control", "--check")[0] == 2
    assert "fugal-gateway miners terms --version" in capsys.readouterr().err


def test_the_epoch_interval_must_be_set_and_the_subnet_package_installed(env, tmp_path, capsys):
    """Unpatched: this environment has no subnet package, so the real epoch clock cannot
    load, and the control process says so instead of starting with a guess."""
    assert set_terms(env, tmp_path)[0] == 0
    unset = {k: v for k, v in real_chain(env).items() if k != "FUGAL_EPOCH_INTERVAL"}
    assert run(unset, "control", "--check")[0] == 2
    err = capsys.readouterr().err
    assert "FUGAL_EPOCH_INTERVAL is not set" in err and "exactly as the validators" in err
    assert run(real_chain(env), "control", "--check")[0] == 2
    assert "needs the subnet package (fugal_subnet)" in capsys.readouterr().err


def test_s3_storage_is_built_from_the_environment_without_keeping_the_secret(env):
    s3 = {
        **{k: v for k, v in env.items() if k != "FUGAL_GATEWAY_LEDGER_DIR"},
        "FUGAL_GATEWAY_LEDGER_S3_ENDPOINT": "https://s3.example.test",
        "FUGAL_GATEWAY_LEDGER_S3_BUCKET": "fugal-ledger",
        "FUGAL_GATEWAY_LEDGER_S3_REGION": "auto",
        "FUGAL_GATEWAY_LEDGER_S3_PREFIX": "sn70/",
        "FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID": "AKIA-CANARY",
        "FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY": "CANARY-SECRET",
    }
    miners = MinerConfig.from_env(s3)
    publisher = control.build_publisher(miners, s3)
    assert "fugal-ledger" in repr(publisher) and "CANARY" not in repr(publisher) + repr(miners)
    del s3["FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY"]
    with pytest.raises(ConfigError, match="epoch ledger storage"):
        control.build_publisher(miners, s3)


def test_a_fake_chain_cannot_be_asked_for_from_the_command_line(env, tmp_path, monkeypatch):
    """``FUGAL_GATEWAY_CHAIN=fake`` only works with a reader a test passes in."""
    assert set_terms(env, tmp_path)[0] == 0
    monkeypatch.setattr(control, "subnet_epoch_clock", lambda m: FakeEpochClock(BLOCKS_PER_EPOCH))
    config, miners = GatewayConfig.from_env(env), MinerConfig.from_env(env)
    assert miners.chain == "fake"
    with pytest.raises(ConfigError, match="for tests"):
        cli.build_control(config, env, miners=miners)
    ctx = cli.build_control(
        config,
        env,
        miners=miners,
        seams=control.Seams(chain=FakeChain(), epoch_clock=FakeEpochClock(BLOCKS_PER_EPOCH)),
    )
    assert ctx.miners is not None
    asyncio.run(ctx.aclose())


def test_a_damaged_registry_database_stops_the_start_with_a_sentence(
    env, tmp_path, chain_seam, capsys
):
    assert set_terms(env, tmp_path)[0] == 0
    (tmp_path / "miners" / "registry.sqlite").write_bytes(b"this is not a database" * 100)
    assert run(real_chain(env), "control", "--check")[0] == 2
    err = capsys.readouterr().err
    assert "the registry database" in err and "cannot be opened" in err
    assert run(env, "miners", "list")[0] == 2
    assert "cannot be opened" in capsys.readouterr().err


# ------------------------------------------------------------------ the operator's guide


def test_the_operations_guide_names_every_variable_subcommand_and_job():
    import pathlib

    guide = (pathlib.Path(__file__).parents[2] / "docs" / "MINERS_OPERATIONS.md").read_text()
    for name in MINER_ENV:
        assert f"`{name}`" in guide, name
    parser = cli.build_parser()
    miners = next(
        a for a in parser._subparsers._group_actions[0].choices.items() if a[0] == "miners"
    )[1]
    for action in miners._subparsers._group_actions[0].choices:
        assert f"fugal-gateway miners {action}" in guide, action
    for job in (
        control.JOB_TERMS,
        control.JOB_CHAIN,
        control.JOB_ATTEST,
        control.JOB_PROBE,
        control.JOB_SNAPSHOT,
        control.JOB_FEEDBACK,
        control.JOB_FINALIZER,
    ):
        assert f"`{job}`" in guide, job
    for error in ("FinalizerRetrying", "FinalizerConflict", "FinalizerDroppedEarnings"):
        assert error in guide and hasattr(control, error)
    assert str(control.FEEDBACK_BATCH) in guide and str(control.ATTENTION_WINDOW_EPOCHS) in guide
