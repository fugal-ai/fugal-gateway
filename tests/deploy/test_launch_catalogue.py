"""The launch catalogue (production-2026-12-08a, the owner's decisions of 2026-12-07, now
production-2026-12-09b with the Chutes and Venice routes of 2026-12-09): the invariants the
52-model file must keep, checked on the file as shipped with the gateway's own loader and
preset rules. The 2026-12-09 routes have their own checks in test_catalogue_2026_12_09.py.
Nothing here reaches a network.

Sources of the build: an internal note
(CATALOGUE-RESEARCH-2026-12-07.md, BUILD-NOTES-2026-12-07.md, sources/)."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
from collections import Counter
from decimal import ROUND_CEILING, Decimal

import pytest

from fugal_gateway.catalog import load_catalog
from fugal_gateway.contracts.types import (
    ZDR_CLASSES,
    ProductKind,
    SupplierClass,
    zdr_admits_class,
)
from fugal_gateway.suppliers.zdr_watch import read_listing, verdicts

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
FIX = ROOT / "tests" / "fixtures"
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
CATALOG = load_catalog(
    ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json"
)
SUPPLIERS = json.loads(
    (ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json").read_text()
)["suppliers"]
NAMED = {pid: p for pid, p in CATALOG.products.items() if p.kind is ProductKind.MODEL}

# CATALOGUE-RESEARCH-2026-12-07.md Part 4a, the 53 the owner approved (decision 1), less
# Mistral Large 4, which he took off before release (2026-12-07): see OFF below.
LAUNCH_52 = {
    "openai/gpt-6.2-astra",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.1-terra",
    "openai/gpt-6-luna",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.5",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-4o-mini",
    "anthropic/claude-fable-5.2",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-opus-5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.8",
    "anthropic/claude-sonnet-4.6",
    "anthropic/claude-haiku-4.5",
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-4-hydrogen",
    "google/gemini-3.8-flash",
    "google/gemini-3.5-flash-lite",
    "google/gemini-3.1-flash-lite",
    "google/gemini-3.1-pro-preview",
    "x-ai/grok-4.7",
    "x-ai/grok-4.3",
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4-pro-0813",
    "moonshotai/kimi-k3.1-pro",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.4",
    "z-ai/glm-5.3",
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-max",
    "qwen/qwen3.8-max-0902",
    "qwen/qwen3.8-flash",
    "qwen/qwen4-35b-a3b",
    "qwen/qwen3.8-27b",
    "minimax/minimax-m4",
    "minimax/minimax-m3.1-flash",
    "minimax/minimax-m3",
    "tencent/hy4-flash",
    "meta/muse-wonder",
    "meta/muse-spark-1.3",
    "meta/muse-ember",
    "mistralai/mistral-small-2603",
    "amazon/ergo-1.0",
    "google/gemma-4-26b-a4b-it",
}
# The 6 only available at the official price, through the aggregator (decision 2: they lose
# about 5% per request; accepted).
AT_OFFICIAL = {
    "anthropic/claude-fable-5.2",
    "meta/muse-wonder",
    "x-ai/grok-4.7",
    "x-ai/grok-4.3",
    "minimax/minimax-m4",
    "mistralai/mistral-small-2603",
}
# Taken off by the owner on 2026-12-07: its only supplier charges about 30% more than the
# lower of its maker's two published prices, so every call would sell below cost.
OFF = "mistralai/mistral-large-4-0"
# Part 4c: open-weight models with no maker price stay off (decision 4).
PART_4C = {
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "google/gemma-4-31b-it",
    "meta/muse-spark-open",
    "meta/muse-glimmer-30b",
    "meta-llama/llama-4-maverick",
    "meta-llama/llama-4-scout",
    "meta-llama/llama-3.3-70b-instruct",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "nvidia/nemotron-3.5-super-vl",
    "thinkingmachines/inkling-2-mini",
    "deepseek/deepseek-v4-flash-0731",
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4.1-flash",
    "deepseek/deepseek-v3.2",
    "minimax/minimax-m2.7",
    "qwen/qwen3.6-35b-a3b",
    "qwen/qwen3.6-27b",
}
# Part 4b, blocked or without an official price (decision 9): never named.
BLOCKED = {
    "anthropic/claude-mythos-5.2",
    "openai/gpt-6.2-sol-pro",
    "openai/gpt-6.2-astra-pro",
    "openai/gpt-6.1-sol-pro",
    "openai/gpt-6.1-terra-pro",
    "openai/gpt-6-luna-pro",
    "openai/gpt-5.6-cyber",
    "openai/gpt-4.1-nano",
    "google/gemini-3.7-flash",
    "google/gemini-3.5-flash",
    "z-ai/glm-5.3-prime",
    "cohere/command-a-plus",
    "google/gemini-4-argon",
}
# The suppliers integrated today, and the class each is (deploy/suppliers.production.json;
# OpenRouter is built in).
INTEGRATED = {
    "openrouter": SupplierClass.AGGREGATOR,
    "saygm": SupplierClass.MARKETPLACE,
    "cheaperinference": SupplierClass.RESELLER,
    "engy": SupplierClass.MARKETPLACE,
    # Owner decisions of 2026-12-09 (confirmed 2026-12-10), replacing decision 3 of
    # 2026-12-07: Chutes for Best price only, Venice as an aggregator like OpenRouter.
    "chutes": SupplierClass.MARKETPLACE,
    "venice": SupplierClass.AGGREGATOR,
}
# Bought from directly, so OpenRouter is never asked to route to them (NEVER_PROVIDERS) and
# no zero-retention allow-list names them.
BOUGHT_DIRECTLY = {"chutes", "venice"}


def serves_buyers(route) -> bool:
    """Whether a catalog route serves buyer requests (2026-12-14, presets removed: every
    route but an OpenRouter zero-retention-only route, which only a selection that needs zero
    retention may use, and no buyer input asks for one)."""
    return not route.zdr_request


def test_the_named_catalogue_is_the_52_the_owner_approved():
    assert CATALOG.version == "production-2026-12-10a"
    assert set(NAMED) == LAUNCH_52 and len(LAUNCH_52) == 52


def test_mistral_large_4_is_not_sold():
    assert OFF not in CATALOG.products
    assert not any(
        r.product_id == OFF or "mistral-large" in r.upstream_model for r in CATALOG.routes
    )


def test_every_named_product_has_an_official_row_naming_its_source():
    for pid, p in NAMED.items():
        r = p.retail
        assert r is not None and r.in_pico > 0 and r.out_pico > 0, pid
        # retail/<product>/<maker page tag>: the note names the page each tag stands for.
        assert r.row_id.startswith(f"retail/{pid}/"), pid
        tag = r.row_id.rsplit("/", 1)[1]
        assert re.fullmatch(r"[a-z]+(-[a-z]+)*-(\d{4}-\d{2}-\d{2})(-lc)?", tag), pid
        assert "pricing" in tag or tag.startswith("openrouter-list-"), pid
        assert re.search(r"\d{4}-\d{2}-\d{2}", tag).group(0) in CATALOG.note, pid
        assert p.tools_allowance_tokens is not None, pid


def test_no_route_to_a_supplier_outside_the_integrated_set():
    assert {r.supplier_id for r in CATALOG.routes} == set(INTEGRATED)
    for r in CATALOG.routes:
        assert not BOUGHT_DIRECTLY & set(r.zdr_providers), r.route_id


def test_every_routes_class_matches_its_supplier():
    by_file = {e["supplier_id"]: SupplierClass(e["class"]) for e in SUPPLIERS}
    for r in CATALOG.routes:
        assert r.cls is INTEGRATED[r.supplier_id], r.route_id
        if r.supplier_id in by_file:
            assert r.cls is by_file[r.supplier_id], r.route_id


def test_no_marketplace_or_reseller_route_is_on_the_zero_retention_whitelist():
    assert SupplierClass.MARKETPLACE not in ZDR_CLASSES
    assert SupplierClass.RESELLER not in ZDR_CLASSES
    resold = [
        r for r in CATALOG.routes if r.cls in (SupplierClass.MARKETPLACE, SupplierClass.RESELLER)
    ]
    assert resold
    for r in resold:
        assert not zdr_admits_class(r), r.route_id
        assert not r.zdr_request, r.route_id  # zero-retention routes are the aggregator's
    for r in CATALOG.routes:
        if r.zdr_request:
            assert r.cls is SupplierClass.AGGREGATOR, r.route_id
            # OpenRouter's zero-retention routes carry the watch's allow-list; Venice's rest
            # on its policy for its "private" models (test_catalogue_2026_12_09.py).
            assert bool(r.zdr_providers) is (r.supplier_id == "openrouter"), r.route_id
            assert not serves_buyers(r), r.route_id


def test_no_two_buyer_routes_serve_the_same_model_from_the_same_supplier():
    seen = Counter((r.product_id, r.supplier_id) for r in CATALOG.routes if serves_buyers(r))
    assert [k for k, n in seen.items() if n > 1] == []
    # Every named model has a route a buyer can be served on (OpenRouter at least).
    for pid in NAMED:
        assert any(r.product_id == pid and serves_buyers(r) for r in CATALOG.routes), pid


def test_the_seven_at_official_models_are_present_and_served_by_the_aggregator():
    assert AT_OFFICIAL <= set(NAMED)
    for pid in AT_OFFICIAL:
        suppliers = {r.supplier_id for r in CATALOG.routes if r.product_id == pid}
        assert "openrouter" in suppliers, pid
    # Muse Wonder is the one with a reseller route after all (Cheaper Inference lists
    # muse-wonder-1.0, which the research's matrix missed); the other six: OpenRouter only.
    for pid in AT_OFFICIAL - {"meta/muse-wonder"}:
        assert {r.supplier_id for r in CATALOG.routes if r.product_id == pid} == {"openrouter"}


def test_part_4c_and_blocked_ids_are_not_named_and_have_no_route():
    for pid in PART_4C | BLOCKED:
        assert pid not in CATALOG.products, pid
        assert all(r.product_id != pid for r in CATALOG.routes), pid
    # The router menu can still pick some of them: each has a documented reason.
    for pid in ("openai/gpt-oss-120b", "google/gemma-4-31b-it", "openai/gpt-6.2-sol-pro"):
        assert pid in CATALOG.official_exceptions, pid


def test_qwen_rows_state_no_cached_rate_so_cache_reads_bill_at_input():
    """Decision 8: Alibaba publishes no per-model cached rate for these; the row states none,
    which the money code reads as 'cached input at the input rate' (PriceRow.cached_rate)."""
    for pid in (
        "qwen/qwen4-max",
        "qwen/qwen3.8-max-0902",
        "qwen/qwen3.8-flash",
        "qwen/qwen4-35b-a3b",
        "qwen/qwen3.8-27b",
    ):
        r = NAMED[pid].retail
        assert r.cached_in_pico is None and r.cached_rate == r.in_pico, pid
        assert NAMED[pid].prompt_caching is None, pid  # no caching claimed


def test_the_owners_price_rules():
    # Decision 6: DeepSeek at its off-peak (lower) rate.
    for pid, (i, o, c) in {
        "deepseek/deepseek-v4.1-flash-1017": (150_000, 600_000, 3_000),
        "deepseek/deepseek-v4-pro-0813": (660_000, 1_980_000, 22_000),
    }.items():
        r = NAMED[pid].retail
        assert (r.in_pico, r.out_pico, r.cached_in_pico) == (i, o, c), pid
        assert "offpeak" in r.row_id, pid
    # Decision 10: Gemini 4 Carbon at its price since 2026-12-01.
    r = NAMED["google/gemini-4-carbon"].retail
    assert (r.in_pico, r.out_pico, r.cached_in_pico) == (4_000_000, 20_000_000, 200_000)


def test_every_long_context_product_is_limited_at_its_threshold():
    for pid, p in NAMED.items():
        lc = p.retail.long_context
        if lc is None:
            assert pid not in CATALOG.max_input_tokens, pid
            continue
        assert CATALOG.max_input_tokens[pid] == lc.above_input_tokens, pid
        assert p.retail.row_id.endswith("-lc"), pid


def _pico(usd_per_million) -> int:
    """USD per million tokens -> picodollars per token, rounded up (as the build did)."""
    d = Decimal(str(usd_per_million)) * Decimal(1_000_000)
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def test_each_new_resold_route_is_the_listing_id_at_the_listing_price():
    """SayGM and Engy: their public /v1/models of 2026-12-07; Cheaper Inference: its public
    /markets page of the same read (a subset fixture). Each new route's id is listed there,
    its estimate is the listed price rounded up, and Cheaper Inference's is its
    zero-retention price (the gateway forces zdr: true)."""
    saygm = {
        m["id"]: m
        for m in json.loads((FIX / "prices/saygm_models_2026-12-07.json").read_text())["data"]
    }
    engy = {
        m["id"]: m
        for m in json.loads((FIX / "prices/engy_models_2026-12-07.json").read_text())["data"]
    }
    ci = json.loads((FIX / "prices/cheaperinference_markets_2026-12-07_subset.json").read_text())[
        "models"
    ]
    new = [r for r in CATALOG.routes if r.price is not None and "2026-12-07" in r.price.row_id]
    assert Counter(r.supplier_id for r in new) == {"saygm": 11, "cheaperinference": 27, "engy": 1}
    for r in new:
        if r.supplier_id == "saygm":
            m = saygm[r.upstream_model]
            assert m["available"] and not m["confidential"], r.route_id
            dims = m["price_range"]["floor"]["dimensions"]
            want = (
                _pico(Decimal(dims["input_per_mtok_ndollars"]) / 10**9),
                _pico(Decimal(dims["output_per_mtok_ndollars"]) / 10**9),
            )
        elif r.supplier_id == "engy":
            p = engy[r.upstream_model]["pricing"]
            want = (
                _pico(Decimal(p["prompt"]) * 10**6),
                _pico(Decimal(p["completion"]) * 10**6),
            )
        else:
            z = ci[r.upstream_model]["zdr"]
            assert z["route"] == "core", r.route_id
            want = (_pico(z["ourInputPerM"]), _pico(z["ourOutputPerM"]))
        assert (r.price.in_pico, r.price.out_pico) == want, r.route_id


@pytest.mark.parametrize(
    ("ci_id", "why"),
    [
        ("mistral-large-4", "not sold"),  # the product is off the catalogue (OFF above)
        ("minimax-m4", "no zdr"),
        ("claude-fable-5.2", "no zdr"),
    ],
)
def test_cheaper_inference_ids_left_out_for_a_listing_reason(ci_id, why):
    ci = json.loads((FIX / "prices/cheaperinference_markets_2026-12-07_subset.json").read_text())[
        "models"
    ]
    assert ci_id in ci
    assert all(
        r.upstream_model != ci_id for r in CATALOG.routes if r.supplier_id == "cheaperinference"
    )
    z = ci[ci_id]["zdr"]
    if why == "no zdr":
        assert z is None or z.get("ourInputPerM") is None
    else:
        assert OFF not in NAMED


def test_precision_rule_exclusions_from_review_8():
    """Review 8, finding 7: the four new resold routes priced below every full-precision
    endpoint of an open-weight model (Ergo 1.0 included: open-weight bf16) are excluded,
    while all four models stay on sale."""
    route_ids = {r.route_id for r in CATALOG.routes}
    for excluded in (
        "saygm:moonshotai/kimi-k3",
        "engy:qwen/qwen4-35b-a3b",
        "cheaperinference:z-ai/glm-5.4",
        "cheaperinference:amazon/ergo-1.0",
    ):
        assert excluded not in route_ids
    for pid in ("moonshotai/kimi-k3", "qwen/qwen4-35b-a3b", "z-ai/glm-5.4", "amazon/ergo-1.0"):
        assert pid in NAMED


def test_new_zero_retention_routes_are_the_watchs_rule_on_the_2026_12_07_list():
    """The zero-retention watch (suppliers/zdr_watch.py) on OpenRouter's list of 2026-12-07
    (derived fixture: the research's summary of it) keeps exactly each new route's
    allow-list, Chutes and Venice never on one."""
    entries = read_listing(
        (FIX / "zdr/openrouter_endpoints_zdr_2026-12-07_derived.json").read_text()
    )
    when = dt.datetime(2026, 12, 7, 18, 52, tzinfo=dt.UTC)
    old = {
        "anthropic/claude-haiku-5.5",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
        "deepseek/deepseek-v4.1-flash-1017",
        "z-ai/glm-5.3",
        "moonshotai/kimi-k3.1-pro",
        "x-ai/grok-4.7",
    }
    routes = [
        r
        for r in CATALOG.routes
        if r.zdr_request and r.supplier_id == "openrouter" and r.product_id not in old
    ]
    assert len(routes) == 28
    found = verdicts(
        routes, entries, lambda r: CATALOG.products[r.product_id].retail.in_force(when).for_input(0)
    )
    for r in routes:
        assert found[r.route_id] == (None, r.zdr_providers), r.route_id
    # The OpenAI models: Azure only (OpenAI's own endpoints report safety retention).
    for r in routes:
        if r.product_id.startswith("openai/"):
            assert r.zdr_providers == ("azure",), r.route_id
    # No zero-retention route where every listed endpoint retains or charges above list.
    for pid in (
        "google/gemini-4-carbon",
        "meta/muse-wonder",
        "x-ai/grok-4.3",
        "anthropic/claude-fable-5.2",
    ):
        assert not any(r.zdr_request and r.product_id == pid for r in CATALOG.routes), pid
