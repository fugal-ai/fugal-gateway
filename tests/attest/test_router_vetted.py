"""Router picks (fugal/auto) bought from the cheapest VETTED supplier (owner decision
2026-12-03, docs/CONTRACTS.md 3), with FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY on: the router
still scores on list prices; only where the pick is bought changes. Nothing reaches a
network."""

from __future__ import annotations

import random

from fugal_gateway import cli
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.prices import menu_entry_row
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SelectionInput,
    TrustTier,
)
from fugal_gateway.handlers.charge import Bill, decide
from fugal_gateway.selection import DefaultSelector, FileParityIndex, HealthRegistry
from fugal_gateway.stream.relay import StreamResult
from fugal_gateway.supplier_config import read_doc
from tests.attest.test_saygm_presets import built
from tests.deploy.test_saygm_supply import CATALOG, SUPPLIERS, market_pricing, write_key
from tests.selection.helpers import make_pick

AUTO = load_catalog(CATALOG).auto
LUNA = "openai/gpt-6-luna"
# The menu (list) price the router scores and bills a luna pick against.
MENU = menu_entry_row("openai/gpt-6-luna@none", 100_000, 500_000)


def menu_price(pick):
    return MENU if pick.entry_id.startswith(LUNA + "@") else None


def selector(suppliers, *, on=True, pinned_price=menu_price):
    return DefaultSelector(
        list(suppliers.values()),
        FileParityIndex("/nonexistent-parity", {}, reload_interval_s=0),
        HealthRegistry(),
        random.Random(0),
        pricing=market_pricing(),
        pinned_price=pinned_price,
        router_vetted_supply=on,
    )


def luna_pick(**fields):
    fields.setdefault("reasoning", {"effort": "low"})
    return make_pick({"model": LUNA, "max_tokens": 4096, **fields}, entry_id=f"{LUNA}@low")


def chosen(sel, pick, tier=TrustTier.ALL, **flags):
    got = sel.select(SelectionInput(product=AUTO, pick=pick, tier=tier, **flags))
    return [r.supplier_id for r in got]


def test_a_pick_is_bought_from_the_cheapest_vetted_supplier_with_the_pinned_call_last(tmp_path):
    sel = selector(built(tmp_path, "fresh"))
    # SayGM (the cheapest) carries Luna's effort low as reasoning_effort (its per-model map,
    # 2026-12-04), then Cheaper Inference ($0.09 / $0.45), both under the menu price; the
    # pinned OpenRouter call stays as the fallback.
    assert chosen(sel, luna_pick()) == ["saygm", "cheaperinference", "openrouter"]


def test_an_entry_with_no_explicit_reasoning_stays_on_the_pinned_call(tmp_path):
    """A host's default reasoning may differ from what the router scored: a vetted route
    serves only picks whose reasoning setting is explicit and carried."""
    sel = selector(built(tmp_path, "fresh"))
    bare = make_pick({"model": LUNA, "max_tokens": 4096}, entry_id=f"{LUNA}@default")
    assert chosen(sel, bare) == ["openrouter"]


def test_off_by_default_the_pinned_call_rule_is_unchanged(tmp_path):
    assert chosen(selector(built(tmp_path, "fresh"), on=False), luna_pick()) == ["openrouter"]


def test_a_supplier_that_cannot_carry_the_picks_reasoning_is_not_used(tmp_path):
    sel = selector(built(tmp_path, "fresh"))
    pick = luna_pick(
        reasoning={"effort": "high"},
        provider={"order": ["openai"], "allow_fallbacks": False},
    )
    # Both carry reasoning_effort high on Luna. The OpenRouter provider order is not a
    # model setting: it does not refuse them.
    assert chosen(sel, pick) == ["saygm", "cheaperinference", "openrouter"]
    # An effort Cheaper Inference does not take (none): SayGM (which takes it) and the
    # pinned call only.
    assert chosen(sel, luna_pick(reasoning={"effort": "none"})) == ["saygm", "openrouter"]
    # An effort neither takes (xhigh): pinned call only.
    assert chosen(sel, luna_pick(reasoning={"effort": "xhigh"})) == ["openrouter"]


def test_an_unverified_supplier_is_not_vetted(tmp_path):
    secrets = tmp_path / "secrets"
    for sid in ("saygm",):
        write_key(secrets, sid)
    doc = read_doc(str(SUPPLIERS), secrets_dir=str(secrets))
    entries = [{**e, "verified_against_real_api": False} for e in doc.entries]
    suppliers = cli.build_suppliers(
        load_catalog(CATALOG),
        entries,
        doc.secrets_dir,
        openrouter_key_env="K",
        allow_unverified=("saygm",),  # serves named models, but is not vetted
    )
    assert suppliers["saygm"].vetted is False
    assert chosen(selector(suppliers), luna_pick()) == ["openrouter"]


def test_a_route_above_the_menu_price_is_not_used(tmp_path):
    cheap_menu = menu_entry_row("openai/gpt-6-luna@none", 50_000, 250_000)  # under SayGM's
    sel = selector(built(tmp_path, "fresh"), pinned_price=lambda p: cheap_menu)
    assert "saygm" not in chosen(sel, luna_pick())


def test_presets_are_respected(tmp_path):
    sel = selector(built(tmp_path, "fresh"))
    pick = luna_pick()
    assert chosen(sel, pick, TrustTier.DIRECT) == ["openrouter"]
    # Zero retention is a whitelist (2026-12-05): Cheaper Inference is a reseller.
    assert chosen(sel, pick, need_zdr=True) == []
    # Verified: SayGM is attested (fresh) and carries Luna's effort low; the pinned call is
    # not attested.
    assert chosen(sel, pick, need_attested=True) == ["saygm"]
    # A Luna entry SayGM cannot carry (xhigh): no attested route.
    xhigh = luna_pick(reasoning={"effort": "xhigh"})
    assert chosen(sel, xhigh, need_attested=True) == []
    deepseek = make_pick(
        {
            "model": "deepseek/deepseek-v4.1-flash-1017",
            "max_tokens": 4096,
            "reasoning": {"effort": "none"},
        },
        entry_id="deepseek/deepseek-v4.1-flash-1017@none",
    )
    menu = menu_entry_row("deepseek/deepseek-v4.1-flash-1017@none", 300_000, 1_200_000)
    (tmp_path / "b").mkdir()
    sel = selector(built(tmp_path / "b", "fresh"), pinned_price=lambda p: menu)
    assert chosen(sel, deepseek, need_zdr=True) == []  # Engy is a marketplace


def test_a_vetted_route_bills_like_a_named_model_capped_at_the_menu_price(tmp_path):
    suppliers = built(tmp_path, "fresh")
    route = next(r for r in suppliers["saygm"].routes() if r.product_id == LUNA)
    usage = Usage(input_tokens=1000, output_tokens=1000)
    cheap = StreamResult(
        usage=usage,
        cost=Cost(pico=50_000_000, source=CostSource.REPORTED),
        raw_cost="0.00005",
        completed=True,
        accepted=True,
    )
    pricing = PricingConfig.from_env({"FUGAL_PRICING_POLICY": "aggregator=market"})
    b = decide(route, cheap, retail=MENU, pay_tier=PayTier.PAID, pricing=pricing, delivered=True)
    assert isinstance(b, Bill) and b.charge.policy == "market"
    assert b.charge.bill_pico == -(-50_000_000 * 105 // 100)  # cost + 5%
    dear = StreamResult(
        usage=usage,
        cost=Cost(pico=590_000_000, source=CostSource.REPORTED),
        raw_cost="0.00059",
        completed=True,
        accepted=True,
    )
    b = decide(route, dear, retail=MENU, pay_tier=PayTier.PAID, pricing=pricing, delivered=True)
    assert b.charge.bill_pico == price(MENU, usage)  # never above the menu (list) price
