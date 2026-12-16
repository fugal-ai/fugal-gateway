"""``GET /v1/prices`` never shows a price above the official price printed beside it.

The site tells a reader to ask the price list for "any price above the official one" and
says ``[]`` means there is none (fugal-web ``/trust``). On 2026-12-10 that check returned 34
rows: the input price of each of the 16 models with long-context official rates, exactly
5% over, under every preset the aggregator served. The board priced "one million input
tokens" as ONE request, which is above every long-context threshold, so the billing code
capped it at the long-context rate, not at the list price the feed shows. Bills were not
affected (each is capped at the official price of the tokens it used).

A feed figure is a rate: it is capped at the short-context official rate, the feed's own
``list``."""

from __future__ import annotations

from fugal_gateway import board as B
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.catalog.prices import with_extras
from fugal_gateway.contracts.money import LongContext, PriceRow
from fugal_gateway.contracts.types import SupplierClass
from tests.app import world as W
from tests.deploy.test_catalogue_2026_12_09 import CATALOG, _boards

MARKET = PricingConfig.from_env(
    {"FUGAL_PRICING_POLICY": "aggregator=market", "FUGAL_BILL_MARKUP_BP": "500"}
)


def above_official(feed) -> list[str]:
    """The site's published check, as it is printed on /verify: every price whose input or
    output is above the model's list price (``price``, ``price_max``, the deprecated
    ``best``, and each supplier's own ``price`` and ``price_max``)."""
    bad = []
    for m in feed:
        lst = m["list"]
        if not lst:
            continue
        sides = [(p, m[p]) for p in ("price", "price_max", "best") if m.get(p)]
        sides += [(f"supplier {e['id']}", e["price"]) for e in m["suppliers"]]
        sides += [(f"supplier {e['id']} max", e["price_max"]) for e in m["suppliers"]]
        for name, side in sides:
            if side["in"] is None or side["out"] is None:
                continue
            if side["in"] > lst["in"] or side["out"] > lst["out"]:
                shown, official = f"{side['in']}/{side['out']}", f"{lst['in']}/{lst['out']}"
                bad.append(f"{m['id']} {name}: {shown} > {official}")
    return bad


def test_no_price_in_the_production_feed_is_above_its_official_price(tmp_path):
    boards = _boards(tmp_path)
    feed = B.price_feed(list(boards.values()), CATALOG)
    long_context = [m["id"] for m in feed if "long_context_above_tokens" in m and m["price"]]
    assert len(long_context) >= 16  # the models the fault showed on are in the feed, priced
    assert above_official(feed) == []


def test_a_rate_is_capped_at_the_short_context_official_rate():
    """An aggregator route with no price row of its own on a model whose long-context
    rates are twice its list price: list plus 5% is capped at the list price, per million
    input tokens as per million output tokens."""
    dearer = PriceRow(in_pico=W.RETAIL.in_pico * 2, out_pico=W.RETAIL.out_pico * 2)
    retail = with_extras(W.RETAIL, long_context=LongContext(100_000, dearer))
    product = type("P", (), {"retail": retail})()
    route = type("R", (), {"price": None, "cls": SupplierClass.AGGREGATOR, "route_id": "r"})()
    bi, bo, _ = B._buyer(route, product, MARKET)
    assert bi == W.RETAIL.in_pico * 1_000_000
    assert bo == W.RETAIL.out_pico * 1_000_000


def test_a_supplier_below_the_official_price_still_shows_its_own_rate_plus_the_fee():
    dearer = PriceRow(in_pico=W.RETAIL.in_pico * 2, out_pico=W.RETAIL.out_pico * 2)
    retail = with_extras(W.RETAIL, long_context=LongContext(100_000, dearer))
    product = type("P", (), {"retail": retail})()
    cheap = PriceRow(in_pico=W.RETAIL.in_pico // 2, out_pico=W.RETAIL.out_pico // 2)
    route = type("R", (), {"price": cheap, "cls": SupplierClass.RESELLER, "route_id": "r"})()
    bi, bo, _ = B._buyer(route, product, MARKET)
    assert bi == cheap.in_pico * 1_000_000 * 105 // 100
    assert bo == cheap.out_pico * 1_000_000 * 105 // 100
