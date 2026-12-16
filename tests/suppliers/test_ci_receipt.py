"""Cheaper Inference's end-of-stream receipt (suppliers/receipts.py), with the receipt
recorded on the production server on 2026-12-03 (standard key, x-ci-stream-receipt: 1): its
cost is the call's cost; a broken promise rejects the answer; never forwarded to the buyer."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from fugal_gateway import cli
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import CostSource, UpstreamRequest
from fugal_gateway.stream.relay import Relay
from fugal_gateway.supplier_config import read_doc
from fugal_gateway.suppliers.receipts import check_cheaper_inference
from tests.fakes.upstream import FakeUpstream

ROOT = pathlib.Path(__file__).resolve().parents[2] / "deploy"
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
SNAP = pathlib.Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "deploy"

# Verbatim from the live raw call (ids elided as they were in the report).
RECORDED = {
    "type": "response.cheaper_inference.receipt",
    "object": "cheaper_inference.receipt",
    "cheaper_inference": {
        "receipt_version": 1,
        "phase": "final",
        "request_id": "…",
        "api_key_id": "…",
        "requested_model": "gpt-6-luna",
        "model_lock": {"requested": False, "enforced": False},
        "complete": True,
        "billing": {
            "status": "settled",
            "billed_cost_usd": "0.000005",
            "currency": "USD",
            "usage_known": True,
            "basis": "ledger",
            "zero_data_retention": True,
        },
        "tokens": {"input": 7, "output": 11, "cache_read": 0, "cache_write": 0, "reasoning": 0},
        "prompt_cache_mode": "passthrough",
        "techniques": [],
        "warnings": [],
    },
}
USAGE = {"prompt_tokens": 7, "completion_tokens": 11, "total_tokens": 18}


def receipt(**change) -> bytes:
    doc = copy.deepcopy(RECORDED)
    ci = doc["cheaper_inference"]
    for path, value in change.items():
        *parents, leaf = path.split("__")
        obj = ci
        for p in parents:
            obj = obj[p]
        obj[leaf] = value
    return b"data: " + json.dumps(doc, ensure_ascii=False).encode() + b"\n\n"


def adapter(tmp_path, up: FakeUpstream, zdr_state: str = ""):
    path = tmp_path / "cheaperinference.key"
    path.write_bytes(b"sk-test-not-a-real-key")
    path.chmod(0o600)
    doc = read_doc(str(SNAP / "suppliers.production-2026-12-10a.json"), secrets_dir=str(tmp_path))
    entries = [dict(e) for e in doc.entries]
    for e in entries:
        if e["supplier_id"] == "cheaperinference":
            e["verified_against_real_api"] = True
    built = cli.build_suppliers(
        load_catalog(SNAP / "catalog.production-2026-12-10a.json"),
        entries,
        doc.secrets_dir,
        openrouter_key_env="K",
        transport=up.transport(),
        zdr_state_path=zdr_state,
    )
    ci = built["cheaperinference"]
    route = next(r for r in ci.routes() if r.product_id == "openai/gpt-6-luna")
    return ci, route


async def relay(ci, route):
    req = UpstreamRequest(model="", messages=[{"role": "user", "content": "hi"}], max_tokens=16)
    r = Relay(ci, route, req, request_id="t")
    texts = [d.text async for d in r.deltas()]
    return texts, await r.result()


def test_the_recorded_receipt_states_the_cost_and_keeps_every_promise():
    v = check_cheaper_inference(RECORDED, upstream_model="gpt-6-luna", zdr=True)
    assert (v.is_receipt, v.final, v.problems, v.zdr_refuted) == (True, True, [], False)
    assert v.cost_text == "0.000005000000"


@pytest.mark.parametrize(
    "change",
    [
        {"phase": "interim"},
        {"complete": False},
        {"billing__status": "pending"},
        {"billing__currency": "EUR"},
        {"billing__billed_cost_usd": 0.000005},  # a float: never money
        {"billing__billed_cost_usd": "1e-6"},
    ],
)
def test_no_cost_unless_final_complete_settled_usd_and_a_decimal_string(change):
    doc = json.loads(receipt(**change)[len(b"data: ") :])
    v = check_cheaper_inference(doc, upstream_model="gpt-6-luna", zdr=True)
    assert v.cost_text is None


async def test_the_receipt_cost_is_the_calls_cost_and_never_reaches_the_buyer(tmp_path):
    up = FakeUpstream(chunks=["ok"], usage=USAGE, cost_text=None, tail=receipt())
    ci, route = adapter(tmp_path, up)
    assert route.zdr
    texts, res = await relay(ci, route)
    assert texts == ["ok"]  # the receipt is not forwarded
    assert res.completed and not res.model_mismatch and not res.receipt_rejected
    assert (res.cost.pico, res.cost.source) == (5_000_000, CostSource.REPORTED)
    sent = up.requests[0].headers
    assert (sent["x-ci-stream-receipt"], sent["x-ci-model-lock"], sent["x-ci-techniques"]) == (
        "1",
        "1",
        "off",
    )
    assert up.requests[0].json["zdr"] is True
    await ci.aclose()


async def test_without_a_receipt_the_call_has_no_reported_cost(tmp_path):
    up = FakeUpstream(chunks=["ok"], usage=USAGE, cost_text=None)
    ci, route = adapter(tmp_path, up)
    _, res = await relay(ci, route)
    assert res.raw_cost is None  # the "no cost reported" way: estimated on the row, bounded
    await ci.aclose()


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"requested_model": "gpt-6.1-sol"}, "requested_model"),
        ({"techniques": ["context_trim"]}, "techniques"),
        ({"billing__zero_data_retention": False}, "zero_data_retention"),
    ],
)
async def test_a_broken_promise_rejects_the_answer(tmp_path, change, problem):
    up = FakeUpstream(chunks=["ok"], usage=USAGE, cost_text=None, tail=receipt(**change))
    ci, route = adapter(tmp_path, up)
    _, res = await relay(ci, route)
    # Rejected (not billed, route counted failed: handlers/run.py), not a model mismatch.
    assert res.receipt_rejected and not res.model_mismatch
    assert res.zdr_refuted is (problem == "zero_data_retention")
    snap = ci.supplier_status.snapshot()
    assert snap["receipt_problems"] == {problem: 1} and snap["receipt_problem"]
    assert snap["last_receipt"]["problems"] == [problem]
    assert snap["last_receipt"]["model_lock"] == {"requested": False, "enforced": False}
    zdr_now = {r.zdr for r in ci.routes()}
    if problem == "zero_data_retention":  # out of Zero retention until an operator clears it
        assert zdr_now == {False} and "zdr-refuted clear" in snap["receipt_problem"]
    else:
        assert zdr_now == {True}
    await ci.aclose()


@pytest.mark.parametrize(
    "change",
    [{"requested_model": "openai/gpt-6-luna"}, {"techniques": None}, {"techniques": []}],
)
def test_equivalent_spellings_keep_the_promises(change):
    doc = json.loads(receipt(**change)[len(b"data: ") :])
    assert check_cheaper_inference(doc, upstream_model="gpt-6-luna", zdr=True).problems == []
    del doc["cheaper_inference"]["techniques"]  # absent
    assert check_cheaper_inference(doc, upstream_model="gpt-6-luna", zdr=True).problems == []


async def test_a_zero_retention_refutation_survives_a_restart_until_cleared(tmp_path):
    from fugal_gateway import cli as gw_cli
    from fugal_gateway.suppliers.zdr_state import refuted

    state = str(tmp_path / "zdr_refuted.json")
    bad = receipt(billing__zero_data_retention=False)
    up = FakeUpstream(chunks=["ok"], usage=USAGE, cost_text=None, tail=bad)
    ci, route = adapter(tmp_path, up, state)
    await relay(ci, route)
    await ci.aclose()
    assert refuted(state) == {"cheaperinference"}
    # A new process: still out of Zero retention.
    ci2, route2 = adapter(tmp_path, FakeUpstream(), state)
    assert not route2.zdr and ci2.supplier_status.snapshot()["zdr_refuted"]
    await ci2.aclose()

    class Out:
        text = ""

        def write(self, s):
            self.text += s

    out = Out()
    args = __import__("argparse").Namespace(action="clear", supplier="cheaperinference")
    assert gw_cli.cmd_zdr_refuted(args, {"FUGAL_GATEWAY_ZDR_STATE": state}, out) == 0
    assert "restart" in out.text and refuted(state) == frozenset()
    ci3, route3 = adapter(tmp_path, FakeUpstream(), state)
    assert route3.zdr
    await ci3.aclose()
