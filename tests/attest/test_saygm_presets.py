"""SayGM under each preset, built from the production files (deploy/), with the
attestation status file fresh, stale or absent. Verified depends on the check; Best price,
Direct only and Zero retention never do. Nothing reaches a network."""

from __future__ import annotations

import random

import pytest

from fugal_gateway import cli
from fugal_gateway.attest.saygm import AttestedPinTransport, next_status, write_status
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import DeltaKind, SelectionInput, TrustTier, UpstreamRequest
from fugal_gateway.handlers.run import Plan
from fugal_gateway.selection import DefaultSelector, FileParityIndex, HealthRegistry
from fugal_gateway.supplier_config import read_doc
from tests.attest.test_saygm import HOST, ok_verdict
from tests.deploy.test_saygm_supply import (
    ALL_NAMED,
    BEST,
    CATALOG,
    PAID,
    SAYGM_ROUTES,
    SUPPLIERS,
    market_pricing,
    write_key,
)
from tests.fakes.upstream import FakeUpstream


def built(tmp_path, status: str, transport=None):
    """status: "fresh" (verified just now), "stale" (verified 20 minutes ago), "none"."""
    secrets = tmp_path / "secrets"
    for sid in PAID:
        write_key(secrets, sid)
    path = str(tmp_path / "saygm_attestation.json")
    if status != "none":
        import time

        at = int(time.time()) - (0 if status == "fresh" else 1200)
        write_status(path, next_status(None, ok_verdict(), HOST, at))
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(secrets))
    entries = [dict(e) for e in doc.entries]
    for e in entries:  # as on the box after each supplier-test passed (DEPLOY 8.2 step 7)
        e["verified_against_real_api"] = True
    return cli.build_suppliers(
        load_catalog(CATALOG),
        entries,
        doc.secrets_dir,
        openrouter_key_env="K",
        transport=transport,
        saygm_attestation_path=path,
    )


def selector(suppliers):
    return DefaultSelector(
        list(suppliers.values()),
        FileParityIndex("/nonexistent-parity", {}, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
        pricing=market_pricing(),
    )


def pick(sel, pid, **kw):
    product = load_catalog(CATALOG).products[pid]
    return sel.select(SelectionInput(product=product, pick=None, tier=TrustTier.ALL, **kw))


def test_the_production_saygm_entry_is_wired_to_the_gate(tmp_path):
    saygm = built(tmp_path, "fresh")["saygm"]
    assert isinstance(saygm._attested_transport, AttestedPinTransport)
    assert saygm._transport is None  # its normal line is the ordinary one
    assert all(r.attested and r.attested_by == "saygm-tdx" for r in saygm.routes())


def test_fresh_verified_serves_saygm_and_best_is_unchanged(tmp_path):
    sel = selector(built(tmp_path, "fresh"))
    for pid in sorted(ALL_NAMED):
        verified = pick(sel, pid, need_attested=True)
        want = {"saygm"} if pid in SAYGM_ROUTES else set()
        assert {r.supplier_id for r in verified} == want, pid
        assert pick(sel, pid)[0].supplier_id == BEST[pid], pid


@pytest.mark.parametrize("status", ["stale", "none"])
def test_without_a_fresh_check_verified_refuses_saygm_and_best_still_serves_it(tmp_path, status):
    sel = selector(built(tmp_path, status))
    for pid in sorted(ALL_NAMED):
        assert not pick(sel, pid, need_attested=True), pid
        assert pick(sel, pid)[0].supplier_id == BEST[pid], pid  # Best price as before
        zdr = pick(sel, pid, need_zdr=True)
        assert "saygm" not in {r.supplier_id for r in zdr}  # unchanged: SayGM is not zdr


@pytest.mark.parametrize("status", ["fresh", "stale", "none"])
async def test_best_price_calls_go_out_on_the_normal_line_whatever_the_status(tmp_path, status):
    up = FakeUpstream(cost_text="0.000003", model_echo="gpt-6-luna")
    saygm = built(tmp_path, status, transport=up.transport())["saygm"]
    route = next(r for r in saygm.routes() if r.product_id == "openai/gpt-6-luna")
    req = UpstreamRequest(
        model="openai/gpt-6-luna", messages=[{"role": "user", "content": "hi"}], max_tokens=8
    )
    try:
        kinds = [d.kind async for d in saygm.stream(route, req, request_id="t")]
    finally:
        await saygm.aclose()
    assert DeltaKind.DONE in kinds and DeltaKind.ERROR not in kinds
    assert up.calls == 1


def test_no_plan_asks_for_the_attested_line_since_presets_were_removed():
    """Until 2026-12-14 only a Verified request was sent on SayGM's attested line. Presets
    are gone (launch gate 11): no buyer input asks for it, so every request takes the normal
    connection; the attested line stays for an internal ``need_attested`` selection."""
    plan = Plan(
        request_id="r",
        stream=True,
        principal=None,
        pay_tier=None,
        product=None,
        pick=None,
        routes=(),
        retail=None,
        final_model="m",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        temperature=None,
        tools=None,
        tool_choice=None,
        extra={},
        timeout_s=10.0,
    )
    route = load_catalog(CATALOG).routes[0]
    assert plan.upstream_request(route).need_attested is False
