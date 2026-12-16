"""The price board with supply tiers and per-class markups: a miner reselling another
account needs "Best price", and the markup the board shows is the one the bill uses."""

from __future__ import annotations

from fugal_gateway import board as B
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.types import SupplierClass

from .test_price_board import MODEL, fixture


def _board(**kw) -> B.ProductBoard:
    catalog, selector, pricing = fixture(**kw)
    return next(b for b in B.build_board(catalog, selector, pricing) if b.product_id == MODEL)


def test_a_miner_reselling_another_account_is_labelled_by_its_upstream():
    b = _board(cheap_miner_down=False, cheap_upstream=SupplierClass.RESELLER)
    cheap = next(r for r in b.routes if r.route_id.startswith("miner:wk_a"))
    assert cheap.kind.endswith("-> reseller") and cheap.upstream_class == "reseller"
    assert cheap.tier_needed == "all"
    # Presets are gone (2026-12-14): every request may use it unless its key leaves out
    # the miners' supplier id.
    assert cheap.eligible_all == "yes"
    assert b.choice_all == f"miner:wk_a:openai:{MODEL}"
    dear = next(r for r in b.routes if r.route_id.startswith("miner:wk_b"))
    assert dear.tier_needed == "direct" and dear.upstream_class == "maker"


def test_the_board_shows_the_markup_in_force_per_class():
    pricing = PricingConfig(markup_bp_by_class={SupplierClass.MAKER: 0})
    b = _board(cheap_miner_down=False, pricing=pricing)
    by = {r.supplier_id: r for r in b.routes}
    assert by["openrouter"].markup == "cost x 1.4"
    assert by["maker"].markup == "cost + 0% (capped at list)"
    assert by["cheaper"].markup == "cost + 5% (capped at list)"
    assert by["miner"].markup == "cost + 5% (capped at list)"
    # Zero markup: the buyer pays the supplier's price exactly.
    assert (by["maker"].buyer_in, by["maker"].buyer_out) == ("1", "8")
    assert by["maker"].price_source == "catalog"


def test_order_and_bill_agree_when_a_class_runs_at_zero_markup():
    """Selection's order key is the buyer charge the bill computes, at the class's own
    markup (it used to assume the default markup whatever the configuration said)."""
    base = _board(cheap_miner_down=True)
    zero = _board(
        cheap_miner_down=True,
        pricing=PricingConfig(markup_bp_by_class={SupplierClass.MAKER: 0, SupplierClass.MINER: 0}),
    )

    def amounts(b):
        return {r.supplier_id + r.route_id[-8:]: r.order_amount for r in b.routes}

    by_base = {r.route_id: r for r in base.routes}
    by_zero = {r.route_id: r for r in zero.routes}
    maker = f"maker:{MODEL}"
    # The order key is the buyer charge at the class's markup: 1M in + 1M out at 1.00/8.00.
    assert by_base[maker].order_amount == "9.45"
    assert by_zero[maker].order_amount == "9"
    assert by_zero[maker].buyer_in == "1"
    assert amounts(zero) != amounts(base)
