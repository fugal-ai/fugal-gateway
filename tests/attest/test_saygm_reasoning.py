"""SayGM's per-model reasoning map (deploy/suppliers.production.json, recorded 2026-12-04
UTC from the two live tests in the workspace's SAYGM-REASONING-TEST-2026-12-03.md): a
reasoning setting, a router pick's or a buyer's, is carried only on the five OpenAI models
and DeepSeek V4.1 Flash, only as ``reasoning_effort``, and only at the efforts observed to be
served for that model; ``max`` (refused by OpenAI through SayGM) on none. Other suppliers'
maps are unchanged. Nothing reaches a network."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.catalog.prices import menu_entry_row
from fugal_gateway.contracts.types import SupplierClass, UpstreamRequest
from fugal_gateway.supplier_config import SupplierConfigError, check_entry, read_doc
from fugal_gateway.suppliers.carry import REASONING_EFFORTS
from fugal_gateway.suppliers.openai_compat import OpenAICompatSupplier
from tests.attest.test_router_vetted import chosen, selector
from tests.attest.test_saygm_presets import built
from tests.deploy.test_saygm_supply import SUPPLIERS
from tests.selection.helpers import make_pick

LUNA = "openai/gpt-6-luna"
DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
KIMI = "moonshotai/kimi-k3.1-pro"
OPUS = "anthropic/claude-opus-5.5"
SONNET = "anthropic/claude-sonnet-5.5"
TERRA = "openai/gpt-6.1-terra"
SOL_61 = "openai/gpt-6.1-sol"
SOL_62 = "openai/gpt-6.2-sol"
ASTRA = "openai/gpt-6.2-astra"
# Exactly the efforts observed to be served through SayGM (rounds 1 and 2, 2026-12-04 UTC).
OBSERVED = {
    LUNA: ["none", "low", "high"],
    TERRA: ["low"],
    SOL_61: ["low"],
    SOL_62: ["low"],
    ASTRA: ["high"],
    DEEPSEEK: ["none", "high"],
}


def entry(sid):
    raw = json.loads(SUPPLIERS.read_text())
    return next(e for e in raw["suppliers"] if e["supplier_id"] == sid)


@pytest.fixture
def suppliers(tmp_path):
    return built(tmp_path, "fresh")


def route(supplier, product):
    return next(r for r in supplier.routes() if r.product_id == product)


def problems(supplier, product, effort):
    fields = {"model": product, "max_tokens": 4096, "reasoning": {"effort": effort}}
    return supplier.pick_carry_problems(route(supplier, product), fields, None)


def test_the_file_lists_only_the_tested_models_and_only_reasoning_effort():
    reasoning = entry("saygm")["reasoning"]
    assert set(reasoning) == {"models"}
    assert reasoning["models"] == {p: {"reasoning_effort": e} for p, e in OBSERVED.items()}
    assert "reasoning" not in entry("saygm").get("extra_allowlist", [])


def test_no_model_carries_max_or_an_unobserved_effort():
    for product, fields in entry("saygm")["reasoning"]["models"].items():
        assert "max" not in fields["reasoning_effort"], product
        assert "medium" not in fields["reasoning_effort"], product
        assert "xhigh" not in fields["reasoning_effort"], product


@pytest.mark.parametrize(
    "product,effort", [(p, e) for p, efforts in OBSERVED.items() for e in efforts]
)
def test_an_allowed_model_at_an_honoured_effort_is_eligible(suppliers, product, effort):
    assert problems(suppliers["saygm"], product, effort) == []


@pytest.mark.parametrize("product", [KIMI, OPUS, SONNET])
@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_a_model_off_the_list_is_refused(suppliers, product, effort):
    got = problems(suppliers["saygm"], product, effort)
    assert got and got[0].startswith("reasoning (not known to be honoured")


@pytest.mark.parametrize(
    "product,effort",
    [(LUNA, "max"), (LUNA, "xhigh"), (LUNA, "minimal"), (LUNA, "medium")]
    + [(DEEPSEEK, "max"), (DEEPSEEK, "low")]
    + [(p, e) for p in (TERRA, SOL_61, SOL_62) for e in ("none", "medium", "high", "max")]
    + [(ASTRA, "low"), (ASTRA, "medium"), (ASTRA, "max")],
)
def test_an_effort_off_the_models_list_is_refused(suppliers, product, effort):
    assert problems(suppliers["saygm"], product, effort) == ["reasoning"]


def test_an_entry_with_no_reasoning_setting_is_still_refused(suppliers):
    fields = {"model": LUNA, "max_tokens": 4096}
    got = suppliers["saygm"].pick_carry_problems(route(suppliers["saygm"], LUNA), fields, None)
    assert got and got[0].startswith("reasoning (the entry sets none")


def test_the_reasoning_object_is_never_sent_to_saygm(suppliers):
    saygm = suppliers["saygm"]
    for r in saygm.routes():
        for effort in REASONING_EFFORTS:
            for setting in ({"effort": effort}, {"enabled": True}):
                req = UpstreamRequest(
                    model=r.upstream_model,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=16,
                    extra={"reasoning": setting},
                )
                body = saygm.payload(r, req)
                assert "reasoning" not in body, (r.product_id, setting)
                carried = setting == {"effort": effort} and effort in OBSERVED.get(r.product_id, [])
                if carried:
                    assert body["reasoning_effort"] == effort
                    assert saygm.uncarried(req) == []
                else:
                    assert "reasoning_effort" not in body
                    assert "reasoning" in saygm.uncarried(req)


def test_a_buyer_reasoning_setting_on_claude_or_kimi_is_declined_by_saygm(suppliers):
    saygm = suppliers["saygm"]
    for product in (OPUS, SONNET, KIMI):
        r = route(saygm, product)
        req = UpstreamRequest(
            model=r.upstream_model,
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=16,
            extra={"reasoning": {"effort": "high"}},
        )
        assert "reasoning" in saygm.uncarried(req)


def test_selection_sends_picks_to_saygm_only_on_listed_models(tmp_path):
    def pick(product, effort):
        return make_pick(
            {"model": product, "max_tokens": 4096, "reasoning": {"effort": effort}},
            entry_id=f"{product}@{effort}",
        )

    ds_menu = menu_entry_row(f"{DEEPSEEK}@high", 300_000, 1_200_000)
    sel = selector(built(tmp_path, "fresh"), pinned_price=lambda p: ds_menu)
    assert "saygm" in chosen(sel, pick(DEEPSEEK, "high"))
    assert "saygm" not in chosen(sel, pick(DEEPSEEK, "max"))
    # A menu price far above every route, so price is never why SayGM is left out.
    dear = menu_entry_row("any@high", 10**12, 10**12)
    (tmp_path / "b").mkdir()
    sel = selector(built(tmp_path / "b", "fresh"), pinned_price=lambda p: dear)
    for product in (KIMI, OPUS, SONNET):
        assert "saygm" not in chosen(sel, pick(product, "high")), product
    for product in (TERRA, SOL_61, SOL_62, ASTRA):
        (effort,) = OBSERVED[product]
        assert "saygm" in chosen(sel, pick(product, effort)), product
        # The menu pins max on all four; OpenAI refuses it through SayGM.
        assert "saygm" not in chosen(sel, pick(product, "max")), product
    for product in (TERRA, SOL_61, SOL_62):
        assert "saygm" not in chosen(sel, pick(product, "medium")), product
        assert "saygm" not in chosen(sel, pick(product, "high")), product


def test_other_suppliers_keep_their_supplier_wide_maps(suppliers):
    for sid in ("cheaperinference", "engy"):
        s = suppliers[sid]
        assert s.reasoning_models is None
        assert s.reasoning_allowed == entry(sid)["reasoning"]
    ci = suppliers["cheaperinference"]
    assert problems(ci, LUNA, "low") == []
    assert problems(ci, LUNA, "none") == ["reasoning"]
    engy = suppliers["engy"]
    assert problems(engy, DEEPSEEK, "max") == []
    assert problems(engy, KIMI, "low") == []


def adapter(reasoning):
    return OpenAICompatSupplier(
        supplier_id="x",
        cls=SupplierClass.MARKETPLACE,
        base_url="https://x.example/v1",
        key_env="X_KEY",
        reasoning_allowed=reasoning,
        extra_allowlist=["reasoning"],
    )


def test_an_empty_model_list_carries_reasoning_on_no_model():
    a = adapter({"models": {}})
    assert a.reasoning_models == {} and a.reasoning_allowed is None
    for product in (LUNA, DEEPSEEK, None):
        # Not even through the allowlisted ``reasoning`` pass-through.
        assert a.reasoning_fields({"effort": "high"}, product) is None


def test_an_absent_model_list_keeps_the_old_rule():
    a = adapter({"reasoning_effort": ["high"]})
    assert a.reasoning_models is None
    assert a.reasoning_fields({"effort": "high"}) == {"reasoning_effort": "high"}
    assert a.reasoning_fields({"effort": "high"}, "any/model") == {"reasoning_effort": "high"}
    assert adapter(None).reasoning_fields({"effort": "low"}) == {"reasoning": {"effort": "low"}}


@pytest.mark.parametrize(
    "reasoning",
    [
        {"models": {LUNA: {"reasoning_effort": ["high"]}}, "reasoning_effort": ["low"]},
        {"models": [LUNA]},
        {"models": {LUNA: {}}},
        {"models": {"": {"reasoning_effort": ["high"]}}},
        {"models": {LUNA: ["high"]}},
        {"models": {LUNA: {"reasoning_efort": ["high"]}}},  # a typo in the field name
        {"models": {LUNA: {"reasoning_effort": ["hihg"]}}},  # a typo in the effort
        {"models": {LUNA: {"reasoning_effort": []}}},
        {"models": {LUNA: {"reasoning_effort": "high"}}},
    ],
)
def test_a_malformed_model_map_is_refused(reasoning):
    cfg = {**entry("saygm"), "reasoning": reasoning}
    with pytest.raises(SupplierConfigError, match="reasoning.models"):
        check_entry(cfg)


def test_the_production_file_still_loads(tmp_path):
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(tmp_path))
    for e in doc.entries:
        check_entry(e)
