"""The 2026-12-09 additions to the production catalogue (6 Chutes and 8 Venice routes, made
by hand on the server as production-2026-12-09a and committed as production-2026-12-09b),
and the production suppliers file that serves them: the owner's decisions of 2026-12-09,
confirmed 2026-12-10, checked on the files as shipped with the gateway's own loader, preset
rules, adapters and price board. Nothing here reaches a network.

- Chutes is a marketplace: Best price only; since 2026-12-10a only its sealed (-TEE) routes
  that are not four-bit copies (one route).
- Venice is an aggregator like OpenRouter: Direct only and Best price. Its "private" models
  (Venice runs the open weights itself) also serve Zero retention, on Venice's policy; its
  "anonymized" models (passed on to the maker) are never zero-retention.
- Venice's default system prompt is switched off on every call, whatever the buyer sends.
"""

from __future__ import annotations

import copy
import json
import os
import pathlib
from collections import Counter

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import (
    DeltaKind,
    SupplierClass,
    UpstreamRequest,
    zdr_admits_class,
)
from fugal_gateway.pricefeed import check_source, parse_source
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.select import tie_key
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec
from fugal_gateway.suppliers.openrouter import NEVER_PROVIDERS
from fugal_gateway.suppliers.rules import RequestRules
from tests.deploy.test_launch_catalogue import serves_buyers
from tests.fakes.upstream import FakeUpstream
from tools import catalog_2026_12_09 as STEP

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures" / "prices"
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
CATALOG_PATH = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json"
SUPPLIERS_PATH = ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json"
CATALOG = load_catalog(CATALOG_PATH)
ENTRIES = json.loads(SUPPLIERS_PATH.read_text())["suppliers"]
ENTRY = {e["supplier_id"]: e for e in ENTRIES}
CHUTES_LIST = json.loads((FIX / "chutes_models_2026-12-10_subset.json").read_text())["data"]
VENICE_LIST = json.loads((FIX / "venice_models_2026-12-10_subset.json").read_text())["data"]
NEW = {"chutes", "venice"}
VENICE_PRIVATE = {"google/gemma-4-26b-a4b-it", "minimax/minimax-m3"}
VENICE_PASSED_ON = {
    "anthropic/claude-opus-5",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-sonnet-5.5",
    "openai/gpt-6-luna",
    "openai/gpt-4o-mini",
}
FORCED = {"venice_parameters": {"include_venice_system_prompt": False}}


def new_routes(sid=None):
    return [r for r in CATALOG.routes if r.supplier_id in NEW and sid in (None, r.supplier_id)]


# ---- the file is the step's output -----------------------------------------------------


def test_the_step_regenerates_the_committed_catalogue_exactly():
    """The committed file less its 14 routes and this step's note is 08c; the step on 08c
    and the two public lists gives 09a (as made by hand) and then 09b, byte for byte."""
    doc = json.loads(CATALOG_PATH.read_text())
    base = copy.deepcopy(doc)
    base["routes"] = [r for r in base["routes"] if r["supplier_id"] not in NEW]
    tail = " " + STEP.NOTE_09B + " " + STEP.NOTE_10A
    assert base["note"].endswith(tail)
    base["note"] = base["note"][: -len(tail)]
    base["version"] = "production-2026-12-08c"
    assert len(base["routes"]) == 150
    a = STEP.step(base, CHUTES_LIST, VENICE_LIST)
    assert a["version"] == "production-2026-12-09a" and len(a["routes"]) == 164
    b = STEP.step_10a(STEP.step_09b(a))
    assert len(b["routes"]) == 159
    assert json.dumps(b, indent=1) + "\n" == CATALOG_PATH.read_text()


def test_counts():
    assert CATALOG.version == "production-2026-12-10a"
    assert len(CATALOG.routes) == 159
    assert Counter(r.supplier_id for r in new_routes()) == {"chutes": 1, "venice": 8}
    assert Counter(r.supplier_id for r in CATALOG.routes) == {
        "openrouter": 87,
        "cheaperinference": 38,
        "saygm": 21,
        "engy": 4,
        "chutes": 1,
        "venice": 8,
    }
    assert sum(1 for r in new_routes("venice") if r.zdr) == 2
    assert not any(r.zdr_request for r in new_routes())  # per-call restriction: OpenRouter only


def test_each_new_route_is_the_listing_id_at_the_listing_price_and_at_or_below_list():
    """The production price source of each supplier (what the price refresh reads) finds
    every route's model in the saved public list and gives the route's own row; and every
    added route is at or below its product's official row on both rates."""
    for sid, listing in (("chutes", CHUTES_LIST), ("venice", VENICE_LIST)):
        src = check_source(ENTRY[sid]["price_source"])
        got = parse_source(json.dumps({"data": listing}).encode(), src)
        routes = new_routes(sid)
        assert {r.upstream_model for r in routes} <= {m["id"] for m in listing}
        for r in routes:
            i, o, _ = got[r.upstream_model]
            assert (r.price.in_pico, r.price.out_pico) == (i, o), r.route_id
            retail = CATALOG.products[r.product_id].retail
            assert r.price.in_pico <= retail.in_pico, r.route_id
            assert r.price.out_pico <= retail.out_pico, r.route_id


# ---- classes and route properties (presets were removed on 2026-12-14) ------------------


def test_classes_follow_the_suppliers_file():
    assert ENTRY["chutes"]["class"] == "marketplace" and ENTRY["venice"]["class"] == "aggregator"
    for r in new_routes():
        assert r.cls is SupplierClass(ENTRY[r.supplier_id]["class"]), r.route_id


def test_chutes_routes_are_plain():
    for r in new_routes("chutes"):
        assert serves_buyers(r), r.route_id
        assert not r.zdr and not r.zdr_request and not r.attested, r.route_id


def test_no_marketplace_or_reseller_route_is_on_the_zero_retention_whitelist():
    for r in CATALOG.routes:
        if r.cls in (SupplierClass.MARKETPLACE, SupplierClass.RESELLER):
            assert not zdr_admits_class(r), r.route_id


def test_venice_private_models_also_serve_zero_retention_and_passed_on_ones_never():
    by_privacy = {m["id"]: m["model_spec"]["privacy"] for m in VENICE_LIST}
    for r in new_routes("venice"):
        private = by_privacy[r.upstream_model] == "private"
        assert (r.product_id in VENICE_PRIVATE) is private, r.route_id
        assert r.zdr is private and not r.zdr_request, r.route_id
        assert r.zdr_providers == (), r.route_id  # no allow-list: the claim is Venice's policy
        assert serves_buyers(r) and zdr_admits_class(r), r.route_id
        if not private:
            assert r.product_id in VENICE_PASSED_ON


def test_a_direct_only_price_tie_with_openrouter_goes_to_openrouter_every_time():
    """Both are aggregators: an exact tie on the order amount is broken by route id, so
    OpenRouter's route comes first, deterministically (``tie_key``)."""
    for pid in VENICE_PASSED_ON:
        ven = next(r for r in new_routes("venice") if r.product_id == pid)
        orr = next(
            r
            for r in CATALOG.routes
            if r.supplier_id == "openrouter" and r.product_id == pid and not r.zdr_request
        )
        assert tie_key(orr) < tie_key(ven), pid


def test_openrouter_is_told_to_ignore_both_and_no_allow_list_names_them():
    assert set(NEVER_PROVIDERS) == NEW
    for r in CATALOG.routes:
        assert not NEW & set(r.zdr_providers), r.route_id


# ---- connections and the request rule ----------------------------------------------------


def _key(secrets: pathlib.Path, sid: str) -> None:
    path = secrets / f"{sid}.key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, b"sk-test-not-a-real-key")
    os.close(fd)


def _built(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for e in ENTRIES:
        if e["enabled"]:
            _key(secrets, e["supplier_id"])
    return cli.build_suppliers(CATALOG, ENTRIES, str(secrets), openrouter_key_env="K")


def test_every_routes_supplier_has_a_connection_with_its_keys_in_place(tmp_path):
    built = _built(tmp_path)
    assert set(built) == {"openrouter", "saygm", "engy", "cheaperinference", "chutes", "venice"}
    assert {r.supplier_id for r in CATALOG.routes} <= set(built)
    venice = built["venice"]
    assert isinstance(venice, OpenAICompatSupplier)
    assert dict(venice.rules.force_body) == FORCED
    assert not venice.rules.forces_zdr  # the flag sends nothing about retention
    assert {r.route_id for r in venice.routes()} == {r.route_id for r in new_routes("venice")}


def _venice(up, key_env, allow=()):
    return OpenAICompatSupplier(
        supplier_id="venice",
        cls=SupplierClass.AGGREGATOR,
        base_url=ENTRY["venice"]["base_url"],
        key_env=key_env,
        routes=[
            RouteSpec(
                product_id="anthropic/claude-sonnet-5",
                upstream_model="claude-sonnet-5",
                price=next(
                    r for r in new_routes("venice") if r.upstream_model == "claude-sonnet-5"
                ).price,
            )
        ],
        extra_allowlist=allow,
        rules=RequestRules.from_config(ENTRY["venice"]["request_rules"]),
        transport=up.transport(),
        max_retries=0,
    )


async def test_venice_gets_its_system_prompt_switched_off_on_every_call(monkeypatch):
    monkeypatch.setenv("G6_VENICE_TEST_KEY", "sk-test-not-a-real-key")
    req = UpstreamRequest(
        model="claude-sonnet-5", messages=[{"role": "user", "content": "hi"}], max_tokens=8
    )
    up = FakeUpstream()
    sup = _venice(up, "G6_VENICE_TEST_KEY")
    out = [d async for d in sup.stream(sup.routes()[0], req, request_id="r")]
    assert out[-1].kind is DeltaKind.DONE
    assert up.requests[0].json["venice_parameters"] == FORCED["venice_parameters"]


async def test_a_buyers_own_venice_parameters_never_win(monkeypatch):
    """Even if an operator let the field through (``extra_allowlist``), the forced value
    replaces the buyer's whole object: no system prompt, and no other Venice switch."""
    monkeypatch.setenv("G6_VENICE_TEST_KEY", "sk-test-not-a-real-key")
    req = UpstreamRequest(
        model="claude-sonnet-5",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        extra={
            "venice_parameters": {"include_venice_system_prompt": True, "enable_web_search": "on"}
        },
    )
    for allow in ((), ("venice_parameters",)):
        up = FakeUpstream()
        sup = _venice(up, "G6_VENICE_TEST_KEY", allow)
        out = [d async for d in sup.stream(sup.routes()[0], req, request_id="r")]
        assert out[-1].kind is DeltaKind.DONE, allow
        assert up.requests[0].json["venice_parameters"] == FORCED["venice_parameters"], allow


# ---- the public price feed -------------------------------------------------------------


def _boards(tmp_path):
    built = _built(tmp_path)
    # One OpenRouter zero-retention route in service (a fresh watch reading), the rest out.
    orr = built["openrouter"]
    zr = next(r for r in orr.zdr_candidates() if r.product_id == "anthropic/claude-haiku-5.5")
    orr.set_zdr_reading({}, {zr.route_id: zr.zdr_providers}, fresh_until=float("inf"))
    pricing = PricingConfig.from_env(
        {"FUGAL_PRICING_POLICY": "aggregator=market", "FUGAL_BILL_MARKUP_BP": "500"}
    )
    selector = cli.make_selector(built, cli.NoParity(), HealthRegistry(), pricing)
    return {b.product_id: b for b in B.build_board(CATALOG, selector, pricing)}


def _entries(board, sid):
    return [e for e in B.feed_suppliers(board) if e["id"] == sid]


def test_the_feeds_keeps_nothing_follows_each_route(tmp_path):
    """``/v1/prices`` ``suppliers[]`` (2026-12-14): Venice keeps nothing exactly on its two
    private models; Chutes never claims it; OpenRouter's zero-retention-only route serves no
    buyer, so it never makes an OpenRouter entry keep nothing."""
    boards = _boards(tmp_path)
    for pid in VENICE_PRIVATE | VENICE_PASSED_ON:
        (entry,) = _entries(boards[pid], "venice")
        assert entry["keeps_nothing"] is (pid in VENICE_PRIVATE), pid
    for r in new_routes("chutes"):
        assert [e["keeps_nothing"] for e in _entries(boards[r.product_id], "chutes")] == [False]
    for pid, b in boards.items():
        assert not any(rid.startswith("openrouter:zdr:") for rid in b.order_all), pid
        for e in _entries(b, "openrouter"):
            assert e["keeps_nothing"] is False, pid


FOUR_BIT = {"fp4", "nvfp4", "mxfp4", "int4", "awq", "gptq"}


def test_every_chutes_route_is_sealed_and_not_a_four_bit_copy():
    """Owner decision 2026-12-10: Chutes only where its own list says the model runs in a
    confidential VM (-TEE, confidential_compute true) and it is not a four-bit copy (the id
    does not show the quantisation; the list's "quantization" field and the note do)."""
    listed = {m["id"]: m for m in CHUTES_LIST}
    routes = new_routes("chutes")
    assert [r.product_id for r in routes] == list(STEP.CHUTES_KEEP)
    for r in routes:
        m = listed[r.upstream_model]
        assert r.upstream_model.endswith("-TEE") and m["confidential_compute"] is True
        assert m["quantization"].lower() not in FOUR_BIT, r.route_id
        assert f"{m['quantization']} in Chutes' list" in CATALOG.note, r.route_id
    for pid in (
        "z-ai/glm-5.3",
        "qwen/qwen3.8-max-0902",
        "google/gemma-4-26b-a4b-it",
        "qwen/qwen4-35b-a3b",
        "moonshotai/kimi-k3",
    ):
        assert any(r.product_id == pid for r in CATALOG.routes), pid  # still on sale
