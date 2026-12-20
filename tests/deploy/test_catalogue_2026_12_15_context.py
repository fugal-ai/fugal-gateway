"""The 2026-12-15 context-window catalogue step (``tools/catalog_2026_12_15_context.py``, 15d),
checked on its output, saved as tests/fixtures/deploy/catalog.production-2026-12-15d.json (the
input of the 2026-12-19 step, tests/deploy/test_catalogue_2026_12_19_saygm_writes.py, which is
what ships): every product on sale carries its maker's published window
and maximum output, or a null with a reason; prompt caps below the maker's limit are lifted
where every route bills the long-context tier correctly (owner approval 2026-12-15).
No network: SayGM's and OpenRouter's lists are saved under tests/fixtures/prices/."""

from __future__ import annotations

import copy
import json
import pathlib
from urllib.parse import urlparse

import pytest

from fugal_gateway.catalog import load_catalog, price_row_from_json
from tools import catalog_2026_12_15_context as STEP
from tools.catalog_2026_12_13 import above_cap

ROOT = pathlib.Path(__file__).resolve().parents[2]
CATALOG_PATH = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-15d.json"
BEFORE = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-15c.json"
PRICES = ROOT / "tests" / "fixtures" / "prices"
SAYGM = PRICES / "saygm_models_2026-12-13_subset.json"
OPENROUTER = PRICES / "openrouter_models_2026-12-15_long_context_subset.json"
ZDR = ROOT / "tests" / "fixtures" / "zdr" / "openrouter_endpoints_zdr_2026-12-15_closed.json"
CATALOG = load_catalog(CATALOG_PATH)
DOC = json.loads(CATALOG_PATH.read_text())

# The products whose maker publishes no figure for one of the two (null with a reason).
NULL_OUTPUT = {
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek/deepseek-v4.1-flash-1017:e2ee",
    "minimax/minimax-m3",
    "x-ai/grok-4.7",
    "x-ai/grok-4.3",
}

# Each maker's own documentation hosts.
MAKER_HOSTS = {
    "openai": {"developers.openai.com"},
    "anthropic": {"platform.claude.com"},
    "google": {"aistudio.google.com"},
    "x-ai": {"docs.grok.com"},
    "deepseek": {"huggingface.co", "api-docs.deepseek.com"},
    "z-ai": {"docs.z.ai"},
    "moonshotai": {"platform.kimi.ai"},
    "qwen": {"www.alibabacloud.com"},
    "minimax": {"platform.minimax.io"},
    "amazon": {"docs.aws.amazon.com"},
}


# Caps lifted to the maker's input limit (its stated maximum input, else its window).
LIFTED = {
    **{
        f"openai/{m}": 922_000
        for m in (
            "gpt-6-luna",
            "gpt-6.1-terra",
            "gpt-6.1-sol",
            "gpt-6.2-sol",
            "gpt-6.2-astra",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
        )
    },
    "openai/gpt-5.5": 1_050_000,
    "openai/gpt-5.4": 1_050_000,
    "anthropic/claude-haiku-5.5": 1_000_000,
    "google/gemini-3.1-pro-preview": 1_048_576,
    "x-ai/grok-4.7": 500_000,
    "x-ai/grok-4.3": 1_000_000,
}
# Kept, and why: Venice's MiniMax row has no long-context tier (Venice lists one flat price).
KEPT = {"minimax/minimax-m3": 512_000}


def _saygm():
    d = json.loads(SAYGM.read_text())
    return d.get("data", d) if isinstance(d, dict) else d


def _openrouter():
    return json.loads(OPENROUTER.read_text())["data"]


def _zdr():
    return json.loads(ZDR.read_text())["data"]


def _before():
    return json.loads(BEFORE.read_text())


def _step(doc=None):
    return STEP.step(_before() if doc is None else doc, _saygm(), _openrouter(), _zdr())


def test_the_step_regenerates_the_saved_15d_catalogue_exactly():
    doc = _step()
    assert json.dumps(doc, indent=1) + "\n" == CATALOG_PATH.read_text()
    assert CATALOG.version == STEP.VERSION == "production-2026-12-15d"
    assert _step() == doc  # deterministic


def test_only_context_caps_and_saygm_long_context_rows_change():
    before = _before()
    assert DOC.get("official_rows") == before.get("official_rows")
    assert DOC.get("official_exceptions") == before.get("official_exceptions")
    assert [p["id"] for p in DOC["products"]] == [p["id"] for p in before["products"]]
    for new, old in zip(DOC["products"], before["products"], strict=True):
        rest = {k: v for k, v in new.items() if k not in ("context", "max_input_tokens")}
        assert rest == {k: v for k, v in old.items() if k != "max_input_tokens"}, new["id"]
        assert new.get("max_input_tokens") == LIFTED.get(new["id"], old.get("max_input_tokens"))
    assert [r["route_id"] for r in DOC["routes"]] == [r["route_id"] for r in before["routes"]]
    for new, old in zip(DOC["routes"], before["routes"], strict=True):
        if new == old:
            continue
        # Only a SayGM row of a lifted product: its rates as before, plus SayGM's tier.
        assert new["supplier_id"] == "saygm" and new["product_id"] in LIFTED, new["route_id"]
        assert {k: v for k, v in new.items() if k != "price"} == {
            k: v for k, v in old.items() if k != "price"
        }
        a, b = new["price"], old["price"]
        assert a["row_id"] == b["row_id"] + "-long-context"
        for k in ("in_pico", "out_pico", "cached_in_pico", "cache_write_pico"):
            assert a.get(k) == b.get(k), (new["route_id"], k)
        assert "long_context" in a and "long_context" not in b
    assert DOC["note"].startswith(before["note"])


def test_caps_are_lifted_only_where_every_route_bills_the_long_context_tier():
    assert {p: c for p, c in CATALOG.max_input_tokens.items() if p in LIFTED} == LIFTED
    assert {p: CATALOG.max_input_tokens[p] for p in KEPT} == KEPT
    listed = {m["id"]: m for m in _openrouter()}
    for pid in LIFTED:
        product = CATALOG.products[pid]
        lc = product.retail.long_context
        assert lc is not None and lc.above_input_tokens < LIFTED[pid]
        assert LIFTED[pid] == CATALOG.contexts[pid].maker_input_tokens
        for r in CATALOG.routes_for(pid):
            if r.price is None:
                # OpenRouter, billed at what it reports: its listing (or, for an opt-in
                # zero-retention route, each allow-listed endpoint) prices the tier at or
                # below the official row, from the official threshold.
                assert r.supplier_id in ("openrouter", "openrouter-zdr"), r.route_id
                if r.supplier_id == "openrouter":
                    listings = [listed[r.upstream_model]]
                else:
                    listings = [
                        e
                        for e in _zdr()
                        if e["model_id"] == r.upstream_model
                        and e["tag"].split("/", 1)[0] in r.zdr_providers
                    ]
                assert listings, r.route_id
                for e in listings:
                    assert STEP._openrouter_ok(e, product.retail, LIFTED[pid]) is None
                    over = e["pricing"]["overrides"]
                    assert len(over) == 1
                    assert over[0]["min_prompt_tokens"] <= lc.above_input_tokens + 1
                continue
            assert r.price.long_context is not None, r.route_id
            assert r.price.long_context.above_input_tokens == lc.above_input_tokens
            assert above_cap(r.price, product.retail) is None, r.route_id
    # MiniMax: its one route's row has no tier, so the cap stays.
    (mm,) = CATALOG.routes_for("minimax/minimax-m3")
    assert mm.price is not None and mm.price.long_context is None
    assert (
        "minimax/minimax-m3 (venice:minimax/minimax-m3's price row has no long-context"
        in (DOC["note"])
    )


def test_saygm_rows_take_saygms_own_long_context_rates():
    sby = {m["id"]: m["pricing"]["dimensions"] for m in _saygm()}
    seen = 0
    for r in DOC["routes"]:
        if r["supplier_id"] != "saygm" or r["product_id"] not in LIFTED:
            continue
        row = price_row_from_json(r["price"], where=r["route_id"])
        dims = sby[r["upstream_model"]]
        assert row.long_context.above_input_tokens == dims["long_context_threshold_tokens"]
        want = STEP.pico_ndollars(dims["long_context_input_per_mtok_ndollars"])
        assert row.long_context.rates.in_pico == want
        seen += 1
    assert seen == 11  # the eight gpt-6/5.6, gpt-5.5, gpt-5.4 and Claude Haiku 5.5


def test_every_product_on_sale_has_figures_or_a_null_with_a_reason():
    on_sale = {r.product_id for r in CATALOG.routes} | {"fugal/auto"}
    assert on_sale == set(CATALOG.products)
    nulls = set()
    for pid in on_sale:
        c = CATALOG.contexts[pid]
        assert c.read == STEP.READ
        if pid == "fugal/auto":
            assert c.window_tokens is None and c.max_output_tokens is None and c.missing
            continue
        assert c.window_tokens is not None, pid  # every maker publishes a window
        if c.max_output_tokens is None:
            assert c.missing, pid
            nulls.add(pid)
        else:
            assert c.missing is None, pid
    assert nulls == NULL_OUTPUT & on_sale


def test_every_source_is_the_makers_own_page():
    for pid, d in STEP.DATA.items():
        host = urlparse(d["source"]).hostname
        assert d["source"].startswith("https://"), pid
        assert host in MAKER_HOSTS[pid.split("/", 1)[0]], (pid, host)


def test_served_windows_are_venices_where_below_the_makers():
    venice = json.loads(
        (ROOT / "tests/fixtures/prices/venice_models_e2ee_2026-12-15.json").read_text()
    )
    served = {m["id"]: m["model_spec"]["availableContextTokens"] for m in venice["data"]}
    e2ee = [p for p in CATALOG.products if p.endswith(":e2ee")]
    assert e2ee  # the 15b products
    for pid in e2ee:
        (route,) = CATALOG.routes_for(pid)
        window = served[route.upstream_model]
        c = CATALOG.contexts[pid]
        base = CATALOG.contexts.get(pid.split(":", 1)[0])
        if base is not None:
            assert (c.window_tokens, c.max_output_tokens) == (
                base.window_tokens,
                base.max_output_tokens,
            )
        if window < c.window_tokens:
            assert c.served_window_tokens == window, pid
            assert route.upstream_model in c.served_note
        else:
            assert c.served_window_tokens is None, pid
    assert CATALOG.contexts["qwen/qwen3.6-35b-a3b:e2ee"].served_window_tokens == 32_000


def test_a_suffixed_copy_takes_its_base_models_figures():
    doc = _before()
    base = next(p for p in doc["products"] if p["id"] == "z-ai/glm-5.3")
    copy_ = copy.deepcopy(base)
    copy_["id"] = "z-ai/glm-5.3:e2ee"
    doc["products"].append(copy_)
    out = {p["id"]: p for p in _step(doc)["products"]}
    got, want = out["z-ai/glm-5.3:e2ee"]["context"], out["z-ai/glm-5.3"]["context"]
    assert got["window_tokens"] == want["window_tokens"] == 1_000_000
    assert got["max_output_tokens"] == want["max_output_tokens"]
    assert got["source"] == want["source"]
    assert "the same model as z-ai/glm-5.3" in got["note"]


def test_a_product_without_data_stops_the_step():
    doc = _before()
    doc["products"].append({"id": "new/model", "kind": "model"})
    with pytest.raises(SystemExit, match="new/model"):
        _step(doc)
    doc = _before()
    doc["version"] = "production-2026-12-01a"
    with pytest.raises(AssertionError):
        _step(doc)


def test_where_the_catalogue_cap_is_below_the_makers_input_limit():
    lower = {
        pid
        for pid, cap in CATALOG.max_input_tokens.items()
        if cap < CATALOG.contexts[pid].maker_input_tokens
    }
    assert lower == set(KEPT)
