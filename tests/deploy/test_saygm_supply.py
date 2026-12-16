"""SayGM, Cheaper Inference and Engy as Fugal-paid suppliers (owner decisions 2026-12-03):
the production suppliers file
and catalog as shipped, loaded by the real loaders, built by the real start-up code,
ordered by the real selector, and called through a fake upstream only (nothing here reaches
a network or spends anything)."""

from __future__ import annotations

import copy
import json
import os
import pathlib
import random

import pytest

from fugal_gateway import cli, labels
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.prices import row_hash_ok
from fugal_gateway.contracts.types import (
    CostSource,
    DeltaKind,
    SelectionInput,
    SupplierClass,
    TrustTier,
    UpstreamRequest,
)
from fugal_gateway.selection import DefaultSelector, FileParityIndex, HealthRegistry
from fugal_gateway.supplier_config import read_doc
from tests.fakes.upstream import FakeUpstream

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
SUPPLIERS = ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json"
CATALOG = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json"
MODEL_IDS = ROOT / "tests" / "fixtures" / "deploy" / "miner-model-ids.production-2026-12-10a.json"
MARKET_ENV = DEPLOY / "env" / "pricing.market-2026-11-28.env"

# What SayGM serves of the catalog: the five gpt-6* models, the four Claude models, both
# Gemini models, DeepSeek V4.1 Flash 1017 and Kimi K3.1 Pro. Not gpt-4o-mini or Grok 4.7
# (SayGM does not list them), not GLM 5.3 (release-precision rule, the operator runbook.
COVERED = {
    "openai/gpt-6-luna",
    "openai/gpt-6.1-terra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-fable-5.2",
    "google/gemini-3.5-flash-lite",
    "google/gemini-4-hydrogen",
    "deepseek/deepseek-v4.1-flash-1017",
    "moonshotai/kimi-k3.1-pro",
}
NOT_COVERED = {"openai/gpt-4o-mini", "x-ai/grok-4.7", "z-ai/glm-5.3"}
# Taken out after SayGM refused them in the live supplier-test --all (2026-12-03), until
# their SayGM ids are confirmed; the model-id map for miners still names them.
SAYGM_HELD = {
    "anthropic/claude-fable-5.2",
    "google/gemini-3.5-flash-lite",
    "google/gemini-4-hydrogen",
}
SAYGM_ROUTES = (COVERED - SAYGM_HELD) | {
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.5",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "anthropic/claude-opus-5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.8",
    "anthropic/claude-sonnet-4.6",
    "anthropic/claude-haiku-4.5",
}
PAID = ("saygm", "cheaperinference", "engy")
# Cheaper Inference at its zero-retention prices: not Fable (no ZDR route), GLM (precision),
# DeepSeek and Kimi (input prices read far below any other endpoint: not trusted).
# Grok taken out after the live test (about 1,200 input tokens reported for 14).
CI_COVERED = (COVERED | {"openai/gpt-4o-mini"}) - {
    "anthropic/claude-fable-5.2",
    "deepseek/deepseek-v4.1-flash-1017",
    "moonshotai/kimi-k3.1-pro",
}
ENGY_COVERED_1130 = {
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
}
CI_COVERED_1130 = CI_COVERED
# The launch catalogue (production-2026-12-08a, owner decisions 2026-12-07): the routes
# added, product -> the supplier's exact model id in its public listing read 2026-12-07
# 18:48 UTC (the research's raw files; tests/fixtures/prices/*_2026-12-07.json for SayGM
# and Engy). Left out, with reasons: the catalog note and the operator runbook
NEW_NAMED = {
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.5",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "anthropic/claude-opus-5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.8",
    "anthropic/claude-sonnet-4.6",
    "anthropic/claude-haiku-4.5",
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-3.8-flash",
    "google/gemini-3.1-flash-lite",
    "google/gemini-3.1-pro-preview",
    "google/gemma-4-26b-a4b-it",
    "x-ai/grok-4.3",
    "deepseek/deepseek-v4-pro-0813",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.4",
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
}
# SayGM: OpenAI and the older Claude models it resells, and Kimi K3 (Moonshot's own).
NEW_SAYGM = {
    "openai/gpt-5.6-sol": "gpt-5.6-sol",
    "openai/gpt-5.6-terra": "gpt-5.6-terra",
    "openai/gpt-5.6-luna": "gpt-5.6-luna",
    "openai/gpt-5.5": "gpt-5.5",
    "openai/gpt-5.4": "gpt-5.4",
    "openai/gpt-5.4-mini": "gpt-5.4-mini",
    "anthropic/claude-opus-5": "claude-opus-5",
    "anthropic/claude-sonnet-5": "claude-sonnet-5",
    "anthropic/claude-opus-4.8": "claude-opus-4-8",
    "anthropic/claude-sonnet-4.6": "claude-sonnet-4-6",
    "anthropic/claude-haiku-4.5": "claude-haiku-4-5",
}
# Cheaper Inference at its zero-retention prices.
NEW_CI = {
    "openai/gpt-5.6-sol": "gpt-5.6-sol",
    "openai/gpt-5.6-terra": "gpt-5.6-terra",
    "openai/gpt-5.6-luna": "gpt-5.6-luna",
    "openai/gpt-5.5": "gpt-5.5",
    "openai/gpt-5.4": "gpt-5.4",
    "openai/gpt-5.4-mini": "gpt-5.4-mini",
    "anthropic/claude-opus-5": "claude-opus-5",
    "anthropic/claude-sonnet-5": "claude-sonnet-5",
    "anthropic/claude-opus-4.8": "claude-opus-4.8",
    "anthropic/claude-sonnet-4.6": "claude-sonnet-4.6",
    "anthropic/claude-haiku-4.5": "claude-haiku-4.5",
    "google/gemini-4-carbon": "gemini-4-carbon",
    "google/gemini-3.8-flash": "gemini-3.8-flash",
    "google/gemini-3.1-flash-lite": "gemini-3.1-flash-lite",
    "google/gemini-3.1-pro-preview": "gemini-3.1-pro-preview",
    "google/gemma-4-26b-a4b-it": "gemma-4-26b-a4b-it",
    "deepseek/deepseek-v4-pro-0813": "deepseek-v4-pro-0813",
    "moonshotai/kimi-k3": "kimi-k3",
    "qwen/qwen4-max": "qwen4-max",
    "qwen/qwen3.8-max-0902": "qwen3.8-max-0902",
    "qwen/qwen3.8-flash": "qwen3.8-flash",
    "qwen/qwen4-35b-a3b": "qwen4-35b-a3b",
    "qwen/qwen3.8-27b": "qwen3.8-27b",
    "minimax/minimax-m3.1-flash": "minimax-m3.1-flash",
    "meta/muse-wonder": "muse-wonder-1.0",
    "meta/muse-spark-1.3": "muse-spark-1.3",
    "meta/muse-ember": "muse-ember",
}
# Engy: the open model whose price implies no reduced copy.
NEW_ENGY = {
    "z-ai/glm-5.3-flash": "glm-5.3-flash",
}
SAYGM_ROUTES_1130 = COVERED - SAYGM_HELD
CI_COVERED = CI_COVERED_1130 | set(NEW_CI)
ENGY_COVERED = ENGY_COVERED_1130 | set(NEW_ENGY)
ALL_NAMED = COVERED | NOT_COVERED | NEW_NAMED


def entries() -> list[dict]:
    return copy.deepcopy(json.loads(SUPPLIERS.read_text())["suppliers"])


def saygm_entry() -> dict:
    return next(e for e in entries() if e["supplier_id"] == "saygm")


def write_key(secrets: pathlib.Path, sid: str = "saygm") -> None:
    secrets.mkdir(exist_ok=True)
    path = secrets / f"{sid}.key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, b"sk-test-not-a-real-key")
    os.close(fd)


def market_pricing() -> PricingConfig:
    env = {}
    for line in MARKET_ENV.read_text().splitlines():
        if line and not line.startswith("#"):
            k, _, v = line.partition("=")
            env[k] = v
    return PricingConfig.from_env(env)


def built(tmp_path, transport=None, keys=PAID, verified=PAID):
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for sid in keys:
        write_key(secrets, sid)
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(secrets))
    entries = [dict(e) for e in doc.entries]
    for e in entries:  # as on the box after each supplier-test passed (DEPLOY 8.2 step 7)
        e["verified_against_real_api"] = e["supplier_id"] in verified
    states: list = []
    suppliers = cli.build_suppliers(
        load_catalog(CATALOG),
        entries,
        doc.secrets_dir,
        openrouter_key_env="K",
        transport=transport,
        states=states,
    )
    return suppliers, {s.supplier_id: s for s in states}


# ---- the files ------------------------------------------------------------------------


def test_saygm_is_the_one_supplier_switched_on_with_the_owners_decision_recorded():
    e = saygm_entry()
    assert (e["class"], e["enabled"], e["permission_granted"]) == ("marketplace", True, True)
    # Flipped on the box after the 2026-12-08 live probe; committed 2026-12-10.
    assert e["verified_against_real_api"] is True
    assert e["requires_permission_note"] == "Resale permission on file."
    assert e["key_file"] == "saygm.key" and "key_env" not in e
    assert json.loads(SUPPLIERS.read_text())["secrets_dir"] == "/etc/fugal-gateway/secrets"
    assert e["cost"] == {"mode": "reported", "key": "cost"}
    assert e["request_rules"] == {"force_headers": {"x-gm-routing": "cheapest"}}
    # Chutes and Venice: switched on 2026-12-09 (owner decision, confirmed 2026-12-10).
    others = {
        x["supplier_id"]: x
        for x in entries()
        if x["supplier_id"] not in (*PAID, "chutes", "venice")
    }
    assert all(x["enabled"] is False for x in others.values())


def test_cheaper_inference_and_engy_are_on_with_the_owners_decisions_and_forced_zdr():
    by_id = {x["supplier_id"]: x for x in entries()}
    ci, engy = by_id["cheaperinference"], by_id["engy"]
    for e in (ci, engy):
        assert (e["enabled"], e["permission_granted"]) == (True, True)
        assert e["verified_against_real_api"] is True and e["attestation"] == "none"
        assert e["cost"] == {"mode": "reported", "key": "cost"}
    assert ci["requires_permission_note"] == "Resale permission on file."
    assert ci["request_rules"] == {
        "force_body": {"zdr": True},
        "force_headers": {
            "x-ci-stream-receipt": "1",
            "x-ci-model-lock": "1",
            "x-ci-techniques": "off",
        },
    }
    assert ci["receipt"] == "cheaper_inference" and "receipt" not in engy
    assert engy["requires_permission_note"] == "Resale permission on file."
    assert engy["request_rules"] == {"force_body": {"provider": {"zdr": True}}}


def test_the_catalog_has_a_saygm_route_for_each_covered_product_and_no_other():
    catalog = load_catalog(CATALOG)
    ids = json.loads(MODEL_IDS.read_text())["saygm"]
    routes = {r.product_id: r for r in catalog.routes if r.supplier_id == "saygm"}
    assert set(routes) == SAYGM_ROUTES and COVERED == set(ids)
    assert not NOT_COVERED & set(routes)
    assert set(NEW_SAYGM) == SAYGM_ROUTES - SAYGM_ROUTES_1130
    for pid, r in routes.items():
        assert r.route_id == f"saygm:{pid}"
        assert r.cls is SupplierClass.MARKETPLACE and r.cost_source is CostSource.REPORTED
        assert r.price is not None and row_hash_ok(r.price), pid
        if pid in NEW_SAYGM:  # not in the miner id file: the listing's id (2026-12-07)
            assert r.upstream_model == NEW_SAYGM[pid], pid
            assert r.price.row_id == f"est/saygm/{pid}/floor-2026-12-07T1848Z", pid
        else:
            assert r.upstream_model == ids[pid], pid
            assert r.price.row_id.startswith(f"est/saygm/{pid}/floor-2026-11-30T"), pid
        retail = catalog.products[pid].retail
        # Never above list, and below it on both rates (SayGM's floor is a discount).
        assert r.price.in_pico < retail.in_pico and r.price.out_pico < retail.out_pico, pid
        assert r.price.cached_in_pico is None
    # OpenRouter still serves every named model (the fallback, and Direct only).
    assert {r.product_id for r in catalog.routes if r.supplier_id == "openrouter"} == ALL_NAMED


@pytest.mark.parametrize(
    ("sid", "cls", "covered", "tag", "new", "new_tag"),
    [
        (
            "cheaperinference",
            "reseller",
            CI_COVERED_1130,
            "zdr-markets-2026-11-30T0104Z",
            NEW_CI,
            "zdr-markets-2026-12-07T1848Z",
        ),
        (
            "engy",
            "marketplace",
            ENGY_COVERED_1130,
            "models-2026-11-30T1422Z",
            NEW_ENGY,
            "models-2026-12-07T1848Z",
        ),
    ],
)
def test_cheaper_inference_and_engy_routes_are_below_list(sid, cls, covered, tag, new, new_tag):
    catalog = load_catalog(CATALOG)
    ids = json.loads(MODEL_IDS.read_text())[sid]
    routes = {r.product_id: r for r in catalog.routes if r.supplier_id == sid}
    assert set(routes) == covered | set(new) and not covered & set(new)
    for pid, r in routes.items():
        assert (r.route_id, r.cls.value, r.cost_source) == (
            f"{sid}:{pid}",
            cls,
            CostSource.REPORTED,
        )
        assert r.upstream_model == (new[pid] if pid in new else ids[pid]), pid
        assert r.price is not None and row_hash_ok(r.price), pid
        assert r.price.row_id == f"est/{sid}/{pid}/{new_tag if pid in new else tag}", pid
        retail = catalog.products[pid].retail
        assert r.price.in_pico < retail.in_pico and r.price.out_pico < retail.out_pico, pid


def test_the_loader_refuses_an_estimate_row_above_list(tmp_path):
    from fugal_gateway.catalog import CatalogError, make_price_row, parse_catalog
    from fugal_gateway.catalog.prices import price_row_to_json

    doc = json.loads(CATALOG.read_text())
    route = next(r for r in doc["routes"] if r["route_id"] == "saygm:openai/gpt-6-luna")
    route["price"] = price_row_to_json(make_price_row("est/too-high", 100_001, 1))
    with pytest.raises(CatalogError, match="input rate is above the product's retail"):
        parse_catalog(doc)


# ---- start-up --------------------------------------------------------------------------


def test_with_their_key_files_the_three_are_built_and_pass_the_start_checks(tmp_path):
    suppliers, states = built(tmp_path)
    assert set(suppliers) == {"openrouter", *PAID}  # every other supplier stays off
    for sid, covered in (("cheaperinference", CI_COVERED), ("engy", ENGY_COVERED)):
        assert states[sid].enabled and states[sid].verified
        routes = suppliers[sid].routes()
        assert {r.product_id for r in routes} == covered
        assert all(r.zdr and not r.attested for r in routes), sid  # forced zero retention
    assert suppliers["cheaperinference"].rules.force_headers == {
        "x-ci-stream-receipt": "1",
        "x-ci-model-lock": "1",
        "x-ci-techniques": "off",
    }
    assert states["saygm"].enabled and states["saygm"].verified
    assert not states["chutes"].enabled and states["chutes"].reason.startswith("no key file")
    adapter = suppliers["saygm"]
    assert adapter.cls is SupplierClass.MARKETPLACE and adapter.cost_source is CostSource.REPORTED
    assert adapter.rules.force_headers == {"x-gm-routing": "cheapest"}
    assert {r.product_id for r in adapter.routes()} == SAYGM_ROUTES
    assert not any(r.zdr or r.attested for r in adapter.routes())


def test_without_its_key_file_saygm_is_off_and_the_gateway_still_starts(tmp_path):
    (tmp_path / "secrets").mkdir()
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(tmp_path / "secrets"))
    states: list = []
    suppliers = cli.build_suppliers(
        load_catalog(CATALOG),
        list(doc.entries),
        doc.secrets_dir,
        openrouter_key_env="K",
        states=states,
    )
    assert set(suppliers) == {"openrouter"}
    for sid in PAID:
        (st,) = [s for s in states if s.supplier_id == sid]
        assert not st.enabled and st.reason.startswith("no key file"), sid


def test_the_new_catalog_without_a_suppliers_file_stops_the_start():
    """Why DEPLOY 8.2 installs the suppliers file before (or with) this catalog."""
    from fugal_gateway.config import ConfigError

    with pytest.raises(ConfigError, match="no connection"):
        cli.build_suppliers(load_catalog(CATALOG), [], "/nonexistent", openrouter_key_env="K")


# ---- selection -------------------------------------------------------------------------


def selector(tmp_path, pricing: PricingConfig):
    suppliers, _ = built(tmp_path)
    return DefaultSelector(
        list(suppliers.values()),
        FileParityIndex(tmp_path / "parity", {}, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
        pricing=pricing,
    )


# Who serves each product first, per preset, with all three keys in place (the cheapest
# expected charge for 1M input + 1M output tokens among the eligible routes).
BEST = {
    **{pid: "saygm" for pid in SAYGM_ROUTES},  # SayGM's floor beats CI's ZDR price
    "openai/gpt-4o-mini": "cheaperinference",
    "google/gemini-3.5-flash-lite": "cheaperinference",
    "google/gemini-4-hydrogen": "cheaperinference",
    "anthropic/claude-fable-5.2": "openrouter",
    "x-ai/grok-4.7": "openrouter",
    "deepseek/deepseek-v4.1-flash-1017": "engy",  # $0.30 vs SayGM's $0.68
    "z-ai/glm-5.3": "engy",
    "moonshotai/kimi-k3.1-pro": "engy",  # $6.24 vs SayGM's $7.42
    # production-2026-12-08a: the cheapest estimate row (1M in + 1M out), OpenRouter at list
    "openai/gpt-5.6-sol": "saygm",
    "openai/gpt-5.6-terra": "saygm",
    "openai/gpt-5.6-luna": "saygm",
    "openai/gpt-5.5": "saygm",
    "openai/gpt-5.4": "saygm",
    "openai/gpt-5.4-mini": "saygm",
    "anthropic/claude-opus-5": "saygm",
    "anthropic/claude-sonnet-5": "saygm",
    "anthropic/claude-opus-4.8": "saygm",
    "anthropic/claude-sonnet-4.6": "saygm",
    "anthropic/claude-haiku-4.5": "saygm",
    "google/gemini-4-neon": "openrouter",
    "google/gemini-4-carbon": "cheaperinference",
    "google/gemini-3.8-flash": "cheaperinference",
    "google/gemini-3.1-flash-lite": "cheaperinference",
    "google/gemini-3.1-pro-preview": "cheaperinference",
    "google/gemma-4-26b-a4b-it": "cheaperinference",
    "x-ai/grok-4.3": "openrouter",
    "deepseek/deepseek-v4-pro-0813": "cheaperinference",
    "moonshotai/kimi-k3": "cheaperinference",
    "z-ai/glm-5.4": "openrouter",
    "z-ai/glm-5.3-flash": "engy",
    "qwen/qwen4-max": "cheaperinference",
    "qwen/qwen3.8-max-0902": "cheaperinference",
    "qwen/qwen3.8-flash": "cheaperinference",
    "qwen/qwen4-35b-a3b": "cheaperinference",
    "qwen/qwen3.8-27b": "cheaperinference",
    "minimax/minimax-m4": "openrouter",
    "minimax/minimax-m3.1-flash": "cheaperinference",
    "minimax/minimax-m3": "openrouter",
    "tencent/hy4-flash": "openrouter",
    "meta/muse-wonder": "cheaperinference",
    "meta/muse-spark-1.3": "cheaperinference",
    "meta/muse-ember": "cheaperinference",
    "mistralai/mistral-small-2603": "openrouter",
    "amazon/ergo-1.0": "openrouter",
}
ZDR = {
    **{pid: "cheaperinference" for pid in CI_COVERED},
    **{pid: "engy" for pid in ENGY_COVERED},
}


@pytest.mark.parametrize("pricing", ["market", "cutover-day"])
def test_best_price_picks_the_cheapest_and_direct_excludes_all_three(tmp_path, pricing):
    sel = selector(tmp_path, market_pricing() if pricing == "market" else PricingConfig())
    catalog = load_catalog(CATALOG)
    for pid in sorted(ALL_NAMED):
        product = catalog.products[pid]
        best = sel.select(SelectionInput(product=product, pick=None, tier=TrustTier.ALL))
        direct = sel.select(SelectionInput(product=product, pick=None, tier=TrustTier.DIRECT))
        assert best[0].supplier_id == BEST[pid], (pid, [r.route_id for r in best])
        assert best[-1].supplier_id == "openrouter", pid  # list price: dearest
        # Direct only (resellers and marketplaces need Best price): OpenRouter alone.
        assert [r.supplier_id for r in direct] == ["openrouter"], pid


# The aggregator's zero-retention routes (2026-12-05, owner decision: the direct aggregator
# is acceptable on its zero-data-retention endpoints only): the products whose endpoints in
# OpenRouter's public ZDR list (read 2026-12-05) all report no safety retention.
AGGREGATOR_ZDR = {
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    "x-ai/grok-4.7",
    # production-2026-12-08a: by the zero-retention watch's rule on OpenRouter's list of
    # 2026-12-07 (tests/deploy/test_launch_catalogue.py); the OpenAI models through Azure only
    "openai/gpt-6-luna",
    "openai/gpt-6.1-terra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "openai/gpt-4o-mini",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
    "openai/gpt-5.5",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "anthropic/claude-opus-5",
    "anthropic/claude-sonnet-5",
    "anthropic/claude-opus-4.8",
    "anthropic/claude-sonnet-4.6",
    "anthropic/claude-haiku-4.5",
    "google/gemma-4-26b-a4b-it",
    "moonshotai/kimi-k3",
    "z-ai/glm-5.4",
    "z-ai/glm-5.3-flash",
    "qwen/qwen4-35b-a3b",
    "qwen/qwen3.8-27b",
    "minimax/minimax-m3.1-flash",
    "minimax/minimax-m3",
    "tencent/hy4-flash",
    "mistralai/mistral-small-2603",
    "amazon/ergo-1.0",
}


def test_zero_retention_is_the_aggregators_zdr_routes_and_verified_has_none(tmp_path):
    """With a fresh good reading of the zero-retention watch (it fails closed without one:
    tests/app/test_aggregator_zdr.py). Zero retention is a whitelist of supplier classes
    (``PRESET_CLASSES``; resold supply
    is not on it), so Cheaper Inference's and Engy's forced zero-retention routes serve Best
    price only. Since 2026-12-05 the aggregator's zero-retention routes serve it, for the
    seven products above, and serve nothing else."""
    suppliers, _ = built(tmp_path)
    sup = suppliers["openrouter"]
    sup.set_zdr_reading(
        {}, {r.route_id: r.zdr_providers for r in sup.zdr_candidates()}, fresh_until=float("inf")
    )
    sel = DefaultSelector(
        list(suppliers.values()),
        FileParityIndex(tmp_path / "parity", {}, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
        pricing=market_pricing(),
    )
    catalog = load_catalog(CATALOG)
    zdr_flagged = set()
    for pid in sorted(ALL_NAMED):
        product = catalog.products[pid]
        zdr = sel.select(
            SelectionInput(product=product, pick=None, tier=TrustTier.ALL, need_zdr=True)
        )
        want = [f"openrouter:zdr:{pid}"] if pid in AGGREGATOR_ZDR else []
        assert [r.route_id for r in zdr] == want, pid
        assert all(r.zdr_request and r.cls.value == "aggregator" for r in zdr)
        best = sel.select(SelectionInput(product=product, pick=None, tier=TrustTier.ALL))
        assert not any(r.zdr_request for r in best), pid  # Zero retention only
        zdr_flagged |= {r.supplier_id for r in best if r.zdr}
        if pid in ZDR:  # the route that served Zero retention before still serves Best
            assert ZDR[pid] in {r.supplier_id for r in best}, pid
        # Built without the SayGM status file: nothing gateway-side is attested
        # (tests/attest/test_saygm_presets.py covers SayGM with a fresh check).
        verified = sel.select(
            SelectionInput(product=product, pick=None, tier=TrustTier.ALL, need_attested=True)
        )
        assert not verified, pid
    assert zdr_flagged == {"cheaperinference", "engy"}  # zero retention, but resold
    assert len(AGGREGATOR_ZDR) == 35 and len(ALL_NAMED) == 52


def test_kimi_zero_retention_goes_to_engy_and_best_price_too(tmp_path):
    sel = selector(tmp_path, market_pricing())
    product = load_catalog(CATALOG).products["moonshotai/kimi-k3.1-pro"]
    best = sel.select(SelectionInput(product=product, pick=None, tier=TrustTier.ALL))
    assert [r.supplier_id for r in best] == ["engy", "saygm", "openrouter"]


# ---- the wire ----------------------------------------------------------------------------


async def test_the_routing_header_and_the_model_id_go_out_on_every_request(tmp_path):
    up = FakeUpstream(cost_text="0.000003", model_echo="gpt-6-luna")
    suppliers, _ = built(tmp_path, transport=up.transport())
    adapter = suppliers["saygm"]
    route = next(r for r in adapter.routes() if r.product_id == "openai/gpt-6-luna")
    try:
        for stream in (True, False):
            req = UpstreamRequest(
                model="openai/gpt-6-luna",
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=8,
                stream=stream,
            )
            kinds = [d.kind async for d in adapter.stream(route, req, request_id="t")]
            assert DeltaKind.DONE in kinds and DeltaKind.ERROR not in kinds
    finally:
        await adapter.aclose()
    assert up.calls == 2
    for sent in up.requests:
        assert sent.url == "https://api.saygm.com/v1/chat/completions"
        assert sent.headers["x-gm-routing"] == "cheapest"
        assert sent.headers["authorization"].startswith("Bearer ")
        assert sent.json["model"] == "gpt-6-luna"
    # Settlement uses the reported cost, not the estimate row.
    from fugal_gateway.contracts.money import Usage

    cost = adapter.cost(route, Usage(input_tokens=10, output_tokens=5), "0.000003")
    assert (cost.source, cost.pico) == (CostSource.REPORTED, 3_000_000)


# ---- served_by -------------------------------------------------------------------------


def test_served_by_names_the_company_never_an_id():
    assert labels.served_by("saygm", SupplierClass.MARKETPLACE, "saygm:x/y") == "SayGM"
    assert labels.served_by("openrouter", SupplierClass.AGGREGATOR, "openrouter:x") == (
        "OpenRouter"
    )
    hotkey = "5" + "C" * 47
    miner = labels.served_by("miner", SupplierClass.MINER, f"miner:wk_{hotkey}:openai:x/y")
    assert miner == "Independent operator (TEE) via OpenAI" and hotkey not in miner


def test_saygm_declares_the_gateway_side_check(tmp_path):
    """SayGM attests its own gateway (TDX) and the gateway checks it (saygm-tdx,
    docs/SAYGM_ATTESTATION.md). An unknown kind, or the kind on another supplier, is
    refused: a file cannot claim an attestation nothing checks."""
    from fugal_gateway.supplier_config import SupplierConfigError, state

    e = saygm_entry()
    assert e["attestation"] == "saygm-tdx"
    write_key(tmp_path)
    assert state(e, str(tmp_path), allow_unverified=("saygm",)).enabled
    with pytest.raises(SupplierConfigError, match="attestation must be one of"):
        state({**e, "attestation": "saygm_tdx"}, str(tmp_path))
    with pytest.raises(SupplierConfigError, match="checks 'saygm' only"):
        state({**e, "supplier_id": "engy", "attestation": "saygm-tdx"}, str(tmp_path))
    bare = {k: v for k, v in e.items() if k != "attestation"}
    assert state(bare, str(tmp_path), allow_unverified=("saygm",)).enabled


def test_a_reported_cost_supplier_serves_only_once_verified_or_by_the_override(tmp_path):
    """With verified_against_real_api: false none of the three serves, even with its key in
    place, until its supplier-test passed and the flag was set; the env override
    FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS lets named ones serve."""
    suppliers, states = built(tmp_path, verified=())
    assert set(suppliers) == {"openrouter"}
    for sid in PAID:
        assert not states[sid].enabled and "supplier-test" in states[sid].reason, sid
    secrets = tmp_path / "secrets"
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(secrets))
    unverified = [{**e, "verified_against_real_api": False} for e in doc.entries]
    served = cli.build_suppliers(
        load_catalog(CATALOG),
        unverified,
        doc.secrets_dir,
        openrouter_key_env="K",
        allow_unverified=("engy",),
    )
    assert set(served) == {"openrouter", "engy"}


def test_the_override_is_read_from_the_environment():
    from fugal_gateway.config import GatewayConfig

    env = {"FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS": " saygm, engy ,"}
    assert GatewayConfig.from_env(env).allow_unverified_suppliers == {"saygm", "engy"}
    assert GatewayConfig.from_env({}).allow_unverified_suppliers == frozenset()


# ---- what is shown versus how routes are ordered (second review, E1) --------------------

# The Best-price order of every named product, cheapest first, exactly as before the shown
# figures existed: SayGM's ORDERING row is its floor, what a call is usually billed.
BEST_ORDER = {
    "openai/gpt-6-luna": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-6.1-terra": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-6.1-sol": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-6.2-sol": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-6.2-astra": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-4o-mini": ["cheaperinference", "openrouter"],
    "anthropic/claude-haiku-5.5": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-sonnet-5.5": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-opus-5.5": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-fable-5.2": ["openrouter"],
    "google/gemini-3.5-flash-lite": ["cheaperinference", "openrouter"],
    "google/gemini-4-hydrogen": ["cheaperinference", "openrouter"],
    "deepseek/deepseek-v4.1-flash-1017": ["engy", "saygm", "openrouter"],
    "z-ai/glm-5.3": ["engy", "openrouter"],
    "moonshotai/kimi-k3.1-pro": ["engy", "saygm", "openrouter"],
    "x-ai/grok-4.7": ["openrouter"],
    # production-2026-12-08a: by estimate row (1M in + 1M out), OpenRouter at list
    "openai/gpt-5.6-sol": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-5.6-terra": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-5.6-luna": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-5.5": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-5.4": ["saygm", "cheaperinference", "openrouter"],
    "openai/gpt-5.4-mini": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-opus-5": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-sonnet-5": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-opus-4.8": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-sonnet-4.6": ["saygm", "cheaperinference", "openrouter"],
    "anthropic/claude-haiku-4.5": ["saygm", "cheaperinference", "openrouter"],
    "google/gemini-4-neon": ["openrouter"],
    "google/gemini-4-carbon": ["cheaperinference", "openrouter"],
    "google/gemini-3.8-flash": ["cheaperinference", "openrouter"],
    "google/gemini-3.1-flash-lite": ["cheaperinference", "openrouter"],
    "google/gemini-3.1-pro-preview": ["cheaperinference", "openrouter"],
    "google/gemma-4-26b-a4b-it": ["cheaperinference", "openrouter"],
    "x-ai/grok-4.3": ["openrouter"],
    "deepseek/deepseek-v4-pro-0813": ["cheaperinference", "openrouter"],
    "moonshotai/kimi-k3": ["cheaperinference", "openrouter"],
    "z-ai/glm-5.4": ["openrouter"],
    "z-ai/glm-5.3-flash": ["engy", "openrouter"],
    "qwen/qwen4-max": ["cheaperinference", "openrouter"],
    "qwen/qwen3.8-max-0902": ["cheaperinference", "openrouter"],
    "qwen/qwen3.8-flash": ["cheaperinference", "openrouter"],
    "qwen/qwen4-35b-a3b": ["cheaperinference", "openrouter"],
    "qwen/qwen3.8-27b": ["cheaperinference", "openrouter"],
    "minimax/minimax-m4": ["openrouter"],
    "minimax/minimax-m3.1-flash": ["cheaperinference", "openrouter"],
    "minimax/minimax-m3": ["openrouter"],
    "tencent/hy4-flash": ["openrouter"],
    "meta/muse-wonder": ["cheaperinference", "openrouter"],
    "meta/muse-spark-1.3": ["cheaperinference", "openrouter"],
    "meta/muse-ember": ["cheaperinference", "openrouter"],
    "mistralai/mistral-small-2603": ["openrouter"],
    "amazon/ergo-1.0": ["openrouter"],
}


@pytest.mark.parametrize("pricing", ["market", "cutover-day"])
def test_the_best_price_order_is_the_order_before_the_shown_figures(tmp_path, pricing):
    sel = selector(tmp_path, market_pricing() if pricing == "market" else PricingConfig())
    catalog = load_catalog(CATALOG)
    assert set(BEST_ORDER) == ALL_NAMED
    for pid, want in BEST_ORDER.items():
        best = sel.select(
            SelectionInput(product=catalog.products[pid], pick=None, tier=TrustTier.ALL)
        )
        assert [r.supplier_id for r in best] == want, pid


def test_the_feed_shows_saygms_floor_as_typical_and_its_highest_current_offer_as_max(
    tmp_path,
):
    """2026-12-15, seventh entry (owner-approved): the feed's ``price`` is the TYPICAL
    charge. Without measured figures that is SayGM's floor (the offer its cheapest routing
    takes, the row selection orders by) plus the fee; its highest current offer plus the fee
    is ``price_max``. Until then the feed showed the highest offer as the price."""
    from fugal_gateway import board as B

    sel = selector(tmp_path, market_pricing())
    catalog = load_catalog(CATALOG)

    def shown_for(route_id):
        row = catalog.shown_prices.get(route_id)
        return None if row is None else (row, None)

    boards = B.build_board(catalog, sel, market_pricing(), shown_for=shown_for)
    feed = {m["id"]: m for m in B.price_feed(boards, catalog)}
    luna = feed["openai/gpt-6-luna"]
    board = next(b for b in boards if b.product_id == "openai/gpt-6-luna")
    assert board.choice_all == "saygm:openai/gpt-6-luna"  # ordered by the floor
    # Typical: the floor ($0.0515 / $0.2575 per million) + 5%, rounded up per token.
    assert (luna["price"]["in"], luna["price"]["out"]) == (0.054075, 0.270375)
    assert (luna["best"]["in"], luna["best"]["out"]) == (0.054075, 0.270375)
    assert luna["price"]["estimated"] is True and luna["best"]["estimated"] is True
    assert luna["price_basis"] == "estimate" and luna["price_measured"] is None
    # Max: the ceiling ($0.08652 / $0.4326 per million) + 5%, rounded up per token.
    assert (luna["price_max"]["in"], luna["price_max"]["out"]) == (0.090846, 0.45423)
    saygm = next(e for e in luna["suppliers"] if e["id"] == "saygm")
    assert (saygm["price"]["in"], saygm["price"]["out"]) == (0.054075, 0.270375)
    assert (saygm["price_max"]["in"], saygm["price_max"]["out"]) == (0.090846, 0.45423)
    assert saygm["price_basis"] == "estimate"
    # Cheaper Inference has no shown figure: its posted row is typical; it reports its cost
    # after the call, so only the official price bounds its bill (the max).
    ci = next(e for e in luna["suppliers"] if e["id"] == "cheaperinference")
    assert (ci["price"]["in"], ci["price"]["out"]) == (0.0945, 0.4725)
    assert (ci["price_max"]["in"], ci["price_max"]["out"]) == (0.1, 0.5)
    assert ci["price_basis"] == "estimate"
    # The board's own buyer figures (the CLI) stay the ordering row's.
    line = next(r for r in board.routes if r.route_id == "saygm:openai/gpt-6-luna")
    assert (line.buyer_in, line.buyer_out) == ("0.054075", "0.270375")


def test_shown_rows_validate_like_any_row(tmp_path):
    from fugal_gateway.catalog import CatalogError, parse_catalog

    doc = json.loads(CATALOG.read_text())
    route = next(r for r in doc["routes"] if r["route_id"] == "saygm:openai/gpt-6-luna")
    assert row_hash_ok(load_catalog(CATALOG).shown_prices["saygm:openai/gpt-6-luna"])
    for broken, why in (
        ({**route["shown_price"], "in_pico": route["shown_price"]["in_pico"] + 1}, "sha256"),
        ({**route["shown_price"], "row_id": "x"}, "sha256"),
    ):
        bad = copy.deepcopy(doc)
        next(r for r in bad["routes"] if r["route_id"] == route["route_id"])["shown_price"] = broken
        with pytest.raises(CatalogError, match=why):
            parse_catalog(bad)
    from fugal_gateway.catalog.prices import make_price_row, price_row_to_json

    above = copy.deepcopy(doc)
    r = next(r for r in above["routes"] if r["route_id"] == route["route_id"])
    r["shown_price"] = price_row_to_json(make_price_row("shown/x", 100_001, 1))
    with pytest.raises(CatalogError, match="shown input rate is above"):
        parse_catalog(above)
    orphan = copy.deepcopy(doc)
    r = next(r for r in orphan["routes"] if r["route_id"] == route["route_id"])
    del r["price"]
    with pytest.raises(CatalogError, match="needs a price"):
        parse_catalog(orphan)


def test_the_feed_takes_a_refreshed_shown_row_over_the_catalogs(tmp_path):
    from types import SimpleNamespace

    from fugal_gateway.catalog.prices import make_price_row, price_row_to_json
    from fugal_gateway.handlers.info import _shown_for
    from fugal_gateway.pricefeed import PriceBook

    catalog = load_catalog(CATALOG)
    rid = "saygm:openai/gpt-6-luna"
    gw = SimpleNamespace(catalog=catalog, prices=None)
    assert _shown_for(gw)(rid) == (catalog.shown_prices[rid], None)
    assert _shown_for(gw)("cheaperinference:openai/gpt-6-luna") is None
    refreshed = make_price_row("refresh/x", 90_000, 450_000)
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {
                    rid + "#shown": {"applied": price_row_to_json(refreshed), "confirmed_at": 7}
                },
                "problems": [],
            }
        )
    )
    gw.prices = PriceBook(str(path), catalog)
    assert _shown_for(gw)(rid) == (refreshed, 7)
    # A refreshed shown row above list is refused by the book like any row.
    path.write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {
                    rid + "#shown": {
                        "applied": price_row_to_json(make_price_row("refresh/y", 200_000, 1)),
                        "confirmed_at": 8,
                    }
                },
                "problems": [],
            }
        )
    )
    gw.prices = PriceBook(str(path), catalog)
    assert _shown_for(gw)(rid) == (catalog.shown_prices[rid], None)
