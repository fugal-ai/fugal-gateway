"""A zero-retention answer whose supplier receipt refutes zero retention: it is not billed,
the route is counted failed and the supplier's routes stop being zero-retention. Since
2026-12-14 (launch gate 11, presets removed) the buyer's meta no longer carries
``zero_retention_refuted``; the operator's request record still does."""

from __future__ import annotations

import copy
import dataclasses
import json

import pytest

from tests.suppliers.test_ci_receipt import RECORDED

from . import world as W

ZDR = W.ALL_SUPPLIERS  # the world's buyer may use the reseller-turned-host for these


def receipt(zdr: bool) -> bytes:
    doc = copy.deepcopy(RECORDED)
    doc["cheaper_inference"]["requested_model"] = "gpt-6.1-sol"  # the world's upstream id
    doc["cheaper_inference"]["billing"]["zero_data_retention"] = zdr
    return b"data: " + json.dumps(doc).encode() + b"\n\n"


def metas(r) -> list[dict]:
    found = []

    def walk(v):
        if isinstance(v, dict):
            if "served_by" in v:
                found.append(v)
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    if r.headers.get("content-type", "").startswith("text/event-stream"):
        for line in r.text.splitlines():
            if line.startswith("data: {"):
                walk(json.loads(line[6:]))
    else:
        walk(r.json())
    return found


def zdr_world(tmp_path, zdr: bool):
    w = W.build_world(tmp_path, cheaper=W.answering(cost_text=None, tail=receipt(zdr)))
    ci = w.gw.suppliers["cheaper"]
    ci.receipt = "cheaper_inference"  # tests only: the world's reseller sends receipts
    # Tests only: zero-retention routes of a whitelisted class (a host), so the zdr preset
    # may use them (a reseller never is on the Zero retention whitelist, 2026-12-05).
    from fugal_gateway.contracts.types import SupplierClass

    ci.cls = SupplierClass.HOST
    ci._routes = tuple(dataclasses.replace(r, zdr=True, cls=SupplierClass.HOST) for r in ci._routes)
    w.paid()
    return w


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", W.chat(model=W.MODEL)),
        ("/v1/chat/completions", W.chat(model=W.MODEL, stream=True)),
        ("/v1/messages", W.messages(model=W.MODEL)),
        ("/v1/messages", W.messages(model=W.MODEL, stream=True)),
    ],
)
async def test_the_buyer_is_told_and_not_billed(tmp_path, path, body):
    w = zdr_world(tmp_path, zdr=False)
    try:
        r = await w.post(path, body, ZDR)
        assert r.status_code == 200, r.text
        (meta,) = metas(r)
        assert meta["supplier"] == "cheaper" and "zero_retention_refuted" not in meta
        assert meta["charge"] == 0
        (row,) = w.rows()
        assert row["bill_pico"] == 0 and row["pricing_policy"] == "receipt_rejected"
        assert w.gw.stats.anomalies["receipt_rejected"] == 1
        # Out of zero retention now: its routes no longer keep nothing (the feed shows it).
        assert not any(r.zdr for r in w.gw.suppliers["cheaper"].routes())
    finally:
        await w.aclose()


async def test_a_kept_promise_says_nothing_and_bills(tmp_path):
    w = zdr_world(tmp_path, zdr=True)
    try:
        r = await w.post("/v1/chat/completions", W.chat(model=W.MODEL), ZDR)
        (meta,) = metas(r)
        assert "zero_retention_refuted" not in meta
        (row,) = w.rows()
        assert row["bill_pico"] > 0 and row["pricing_policy"] != "receipt_rejected"
    finally:
        await w.aclose()
