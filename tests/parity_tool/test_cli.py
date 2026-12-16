"""The command line: mock by default, every live flag required, the estimate printed
before any paid call, the key never shown. No test here reaches a network."""

import base64
import io
import json
import logging

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway import schemas
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.selection.parity import FileParityIndex, public_key_bytes
from tools import parity_run

from .helpers import CANDIDATE_DOC, ENTRY_DOC, FakeSupplier, RaisingSupplier, question_lines, right

AGG, HOST = SupplierClass.AGGREGATOR, SupplierClass.ATTESTED_HOST


@pytest.fixture
def files(tmp_path):
    (tmp_path / "entry.json").write_text(json.dumps(ENTRY_DOC))
    (tmp_path / "cand.json").write_text(json.dumps(CANDIDATE_DOC))
    (tmp_path / "set.jsonl").write_bytes(question_lines(100))
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    (tmp_path / "parity.key").write_text(raw.hex() + "\n")
    (tmp_path / "parity.key").chmod(0o600)
    return {"dir": tmp_path, "key": key, "raw": raw}


def base_args(f, *extra):
    d = f["dir"]
    return [
        "--entry",
        str(d / "entry.json"),
        "--candidate",
        str(d / "cand.json"),
        "--out",
        str(d / "parity"),
        "--results",
        str(d / "results.jsonl"),
        *extra,
    ]


def live_args(f, *extra, drop=()):
    d = f["dir"]
    flags = {
        "--approval-ref": ["--approval-ref", "owner-ok-2026-11-26"],
        "--max-usd": ["--max-usd", "25"],
        "--key-file": ["--key-file", str(d / "parity.key")],
    }
    out = ["--live", "--questions", str(d / "set.jsonl")]
    for name, v in flags.items():
        if name not in drop:
            out += v
    return base_args(f, *out, *extra)


class Factory:
    """Hands the tool fake suppliers and remembers that it was asked."""

    def __init__(self, pinned, cand):
        self.pinned, self.cand, self.asked = pinned, cand, 0

    def __call__(self, mode, entry, candidate):
        self.asked += 1
        return self.pinned, self.cand


def run_cli(argv, factory=None):
    out, err = io.StringIO(), io.StringIO()
    code = parity_run.main(argv, suppliers=factory, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def index(root, key):
    return FileParityIndex(root, {"k": public_key_bytes(key.public_key())}, reload_interval_s=0)


# --------------------------------------------------------------------------- mock


def test_mock_by_default_with_the_smoke_set(files):
    code, out, err = run_cli(base_args(files, "--smoke"))
    assert code == 0, err
    assert "mode=mock" in out and "SMOKE TEST, NOT AN EVALUATION" in out
    assert "verdict: mock" in out
    rec_path = next((files["dir"] / "parity").glob("**/*.json"))
    doc = json.loads(rec_path.read_text())
    schemas.validate("parity_record", doc)
    assert doc["verdict"] == "mock" and doc["sample"]["set_id"] == "smoke-test-not-an-evaluation"
    assert doc["signature"]["key_id"].startswith("mock-ephemeral:")


def test_mock_signed_with_a_key_file_is_still_refused_by_the_loader(files):
    code, out, err = run_cli(
        base_args(files, "--smoke", "--key-file", str(files["dir"] / "parity.key"), "--key-id", "k")
    )
    assert code == 0, err
    idx = index(files["dir"] / "parity", files["key"])
    doc = json.loads(next((files["dir"] / "parity").glob("**/*.json")).read_text())
    assert idx.eligible(doc["entry_request_sha256"], doc["route"]["route_id"]) is None
    assert list(idx.rejected.values()) == ["verdict is 'mock'"]


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    "drop, why",
    [
        (("--approval-ref",), "--approval-ref"),
        (("--max-usd",), "--max-usd"),
        (("--key-file",), "--key-file"),
        (("--approval-ref", "--max-usd", "--key-file"), "--approval-ref, --max-usd, --key-file"),
    ],
)
def test_live_refuses_each_missing_flag(files, drop, why):
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    code, out, err = run_cli(live_args(files, "--yes-spend", drop=drop), f)
    assert code == 2 and f"a live run needs {why}" in err
    assert f.asked == 0 and not f.pinned.touched and not f.cand.touched


@pytest.mark.parametrize("value", ["0", "-1", "abc", "1e400x", "0.0000000000001"])
def test_live_refuses_a_bad_cap(files, value):
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    argv = live_args(files, "--yes-spend", drop=("--max-usd",)) + ["--max-usd", value]
    code, _, err = run_cli(argv, f)
    assert code == 2 and "--max-usd" in err and f.asked == 0


def test_a_blank_approval_is_no_approval(files):
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    argv = live_args(files, "--yes-spend", drop=("--approval-ref",)) + ["--approval-ref", "  "]
    code, _, err = run_cli(argv, f)
    assert code == 2 and "--approval-ref" in err and f.asked == 0


@pytest.mark.parametrize("stray", [["--yes-spend"], ["--approval-ref", "x"], ["--max-usd", "5"]])
def test_live_flags_without_live_are_refused(files, stray):
    code, _, err = run_cli(base_args(files, "--smoke", *stray))
    assert code == 2 and "only mean something with --live" in err


def test_without_yes_spend_it_prints_the_estimate_and_stops(files):
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    code, out, err = run_cli(live_args(files), f)
    assert code == 2
    assert "[PAID ~$" in out and "200 calls" in out and "cap $25.00" in out
    assert "pass --yes-spend" in err
    assert not f.pinned.touched and not f.cand.touched
    assert not (files["dir"] / "parity").exists()


def test_the_real_adapters_are_never_reached_without_yes_spend(files, monkeypatch):
    """The default factory builds the REAL OpenRouter and host adapters. Without
    --yes-spend nothing may be sent; any HTTP attempt fails this test."""

    async def no_network(self, *a, **kw):
        raise AssertionError("an HTTP request was attempted")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    doc = json.loads(json.dumps(CANDIDATE_DOC))
    doc["supplier"] = {
        "supplier_id": "host-example",
        "class": "attested_host",
        "base_url": "https://llm.host-example.test/v1",
        "key_env": "PARITY_TEST_UNSET_KEY",
        "routes": [],
    }
    (files["dir"] / "cand.json").write_text(json.dumps(doc))
    code, out, err = run_cli(live_args(files))  # default factory
    assert code == 2 and "[PAID ~$" in out and "pass --yes-spend" in err


def test_live_without_a_supplier_config_is_refused(files):
    code, _, err = run_cli(live_args(files, "--yes-spend"))
    assert code == 2 and "supplier config" in err


def test_the_smoke_set_never_runs_live(files):
    argv = live_args(files, "--yes-spend")
    i = argv.index("--questions")
    argv[i : i + 2] = ["--smoke"]
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    code, _, err = run_cli(argv, f)
    assert code == 2 and "smoke" in err and f.asked == 0


def test_a_miner_candidate_without_its_relay_path_is_refused(files):
    doc = json.loads(json.dumps(CANDIDATE_DOC))
    doc["route"].update({"class": "miner", "miner_hotkey": "5" + "M" * 47})
    (files["dir"] / "cand.json").write_text(json.dumps(doc))
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(SupplierClass.MINER))
    code, _, err = run_cli(live_args(files, "--yes-spend"), f)
    assert code == 2 and "a miner candidate needs relay" in err
    assert not f.pinned.touched and not f.cand.touched
    code, _, err = run_cli(base_args(files, "--smoke"))  # mock too
    assert code == 2 and "miner" in err


def test_an_unreadable_key_file_is_refused_before_any_call(files):
    (files["dir"] / "parity.key").write_text("not a key")
    f = Factory(RaisingSupplier(AGG), RaisingSupplier(HOST))
    code, _, err = run_cli(live_args(files, "--yes-spend"), f)
    assert code == 2 and "signing key file" in err and "not a key" not in err
    assert f.asked == 0


# --------------------------------------------------------------------------- live (fakes)


def test_simulated_live_run_end_to_end_and_the_key_never_shows(files, caplog):
    caplog.set_level(logging.DEBUG)
    f = Factory(FakeSupplier(AGG, right), FakeSupplier(HOST, right))
    code, out, err = run_cli(live_args(files, "--yes-spend", "--key-id", "k"), f)
    assert code == 0, err
    assert "verdict: pass" in out and "[PAID ~$" in out
    rec_path = next((files["dir"] / "parity").glob("**/*.json"))
    doc = json.loads(rec_path.read_text())
    assert doc["verdict"] == "pass" and doc["run"]["approval_ref"] == "owner-ok-2026-11-26"
    rec = index(files["dir"] / "parity", files["key"]).eligible(
        doc["entry_request_sha256"], doc["route"]["route_id"]
    )
    assert rec is not None

    raw = files["raw"]
    secrets = {raw.hex(), raw.hex().upper(), base64.b64encode(raw).decode(), repr(raw)[2:-1]}
    seen = out + err + caplog.text + rec_path.read_text()
    seen += (files["dir"] / "results.jsonl").read_text()
    for s in secrets:
        assert s not in seen


def test_the_spend_cap_exits_3_and_writes_no_record(files):
    f = Factory(FakeSupplier(AGG, right, raw_cost="1.0"), FakeSupplier(HOST, right))
    code, out, err = run_cli(live_args(files, "--yes-spend"), f)
    assert code == 3 and "spend cap" in err and "No record written" in err
    assert not list((files["dir"] / "parity").glob("**/*.json"))
