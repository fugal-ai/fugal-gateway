"""Every router-menu model has an official price row, or is on the documented exceptions
list (2026-12-06, owner's decision): a router answer's official-price cap and its hold use
the catalog's official row (a named product's retail, or ``official_rows`` for a menu model
that is not sold by name), combined per class with the menu entry's price, the lower
winning. Without a row a pick is capped at its menu rates with cache reads at 0.

When the menu gains a model, this test fails until it gets a row (from a trustworthy
in-repo source, cited) or an entry here saying what is missing."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from fugal_gateway.app import Gateway
from fugal_gateway.catalog import CatalogError, make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.catalog.prices import menu_entry_row

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "deploy" / "catalog.production.json"
# The router menu the catalog was checked against: the subnet's public menu at epoch 26640
# (fugal-core tests/fixtures/v5/real, copied 2026-11-26). Replace it with a newer reveal
# when one is taken; the test then lists what is new.
MENU = ROOT / "tests" / "fixtures" / "menu" / "menu-dbc51dcd79fd3d1f.json"

# Menu models with no official row, and why, live in the catalog (``official_exceptions``,
# 2026-12-06): the operator check reads them for the LIVE menu too.
# Since production-2026-12-08a (owner decisions 2026-12-07) Gemini 3.8 Flash, Gemini 4
# Carbon and Neon, Qwen4 Max and the three Muse models are named products: their official
# rows are the products' retail rows (read first-hand 2026-12-07).
NAMED_SINCE_2026_12_08 = {
    "google/gemini-3.8-flash",
    "google/gemini-4-carbon",
    "google/gemini-4-neon",
    "qwen/qwen4-max",
    "meta/muse-wonder",
    "meta/muse-spark-1.3",
    "meta/muse-ember",
}
# Off sale since production-2026-12-13a (carried by neither Venice nor SayGM).
REMOVED_2026_12_13 = {"meta/muse-spark-1.3", "meta/muse-ember"}
# Off sale since production-2026-12-14a (never above the official price: their only
# supplier, Venice, lists them above the maker's). Muse Wonder's row moved to official_rows;
# Qwen4 Max's row states no cached rate, so it is an exception again.
OFF_SALE_2026_12_14 = {"meta/muse-wonder", "qwen/qwen4-max"}
# Back on sale since production-2026-12-29a (tools/catalog_2026_12_29.py): Muse Ember through
# OpenRouter at its official row (moved out of official_rows), Qwen4 Max at Venice's list.
BACK_2026_12_29 = {"meta/muse-ember", "qwen/qwen4-max"}
OFF_SALE = (REMOVED_2026_12_13 | OFF_SALE_2026_12_14) - BACK_2026_12_29
# Since production-2026-12-29a Qwen4 Max, DeepSeek V4 Flash, Gemma 4 31B and gpt-oss-120b
# are named products at Venice's list price (no official row): their exceptions went.
EXPECTED_EXCEPTIONS = {
    "google/gemini-4-argon",  # deprecated, routes to Carbon from 2026-12-15
    "openai/gpt-6.2-sol-pro",  # not on any OpenAI API page
    "deepseek/deepseek-v4-pro",
    "ibm-granite/granite-4.2-8b",
}


def menu_models() -> set[str]:
    doc = json.loads(MENU.read_text())
    return {e["model"] for e in doc["entries"]}


def production():
    return parse_catalog(json.loads(CATALOG.read_text()))


def test_every_menu_model_has_an_official_row_or_a_reason():
    cat = production()
    priced = set(cat.products) | set(cat.official_rows)
    missing = sorted(m for m in menu_models() if not cat.menu_model_covered(m))
    assert not missing, f"menu models with no official row and no documented reason: {missing}"
    stale = sorted(m for m in cat.official_exceptions if m in priced and m in cat.official_rows)
    assert not stale, f"exceptions that now have a row (remove them): {stale}"
    assert set(cat.official_exceptions) == EXPECTED_EXCEPTIONS
    assert all(len(why) > 20 for why in cat.official_exceptions.values())
    assert cat.version == "production-2026-12-30a"
    # Since 13a the two Muse models neither Venice nor SayGM carries are off sale, and since
    # 14a Muse Wonder and Qwen4 Max (only Venice, above the maker's price); the Muse rows
    # moved to official_rows, so a router pick of one stays capped.
    assert NAMED_SINCE_2026_12_08 - OFF_SALE <= set(cat.products)
    assert not OFF_SALE & set(cat.products)
    assert NAMED_SINCE_2026_12_08 <= menu_models()
    assert OFF_SALE <= set(cat.official_rows)


def test_official_rows_are_not_sold_by_name():
    cat = production()
    assert set(cat.official_rows).isdisjoint(cat.products)
    assert all(r.cached_in_pico is not None for r in cat.official_rows.values())
    # Review 2: the two promotion prices are not official rows.
    assert "google/gemini-3.8-flash" not in cat.official_rows
    assert "qwen/qwen4-max" not in cat.official_rows
    # A menu model that is a named product has no official row of its own (the loader
    # refuses one): the product's retail row is its cap.
    assert not (NAMED_SINCE_2026_12_08 - OFF_SALE) & set(cat.official_rows)
    # Since 29a MiMo V2.6 Flash and Muse Ember are named products (their rows moved).
    assert set(cat.official_rows) == {"xiaomi/mimo-v2.6-pro", *OFF_SALE}
    # F5: the measured preamble of gpt-6.2-sol-pro (menu sweep 2026-11-29).
    assert cat.official_allowances == {"openai/gpt-6.2-sol-pro": 2048}


def test_an_official_row_needs_a_cached_rate_and_cannot_shadow_a_product():
    doc = json.loads(CATALOG.read_text())
    row = make_price_row("official/x/no-cache", 1_000_000, 2_000_000)
    bad = {
        **doc,
        "official_rows": [{"model": "x/y", "retail": price_row_to_json(row), "source": "t"}],
    }
    with pytest.raises(CatalogError, match="cached-input"):
        parse_catalog(bad)
    row = make_price_row("official/dup", 1_000_000, 2_000_000, 100_000)
    dup = {
        **doc,
        "official_rows": [
            {"model": "openai/gpt-6.1-sol", "retail": price_row_to_json(row), "source": "t"}
        ],
    }
    with pytest.raises(CatalogError, match="already priced"):
        parse_catalog(dup)


def _cap(cat, entry_id: str, model: str, menu_in: int, menu_out: int):
    stub = types.SimpleNamespace(
        catalog=cat, entry_retail=lambda pick: menu_entry_row(entry_id, menu_in, menu_out)
    )
    pick = types.SimpleNamespace(entry_id=entry_id, request_fields={"model": model})
    return Gateway.router_cap(stub, pick)


def test_a_newly_covered_model_is_capped_at_its_official_cached_rate():
    cat = production()
    # The menu's own price for MiMo V2.6 Flash at epoch 26640: $0.14 / $0.28.
    cap = _cap(cat, "xiaomi/mimo-v2.6-flash@low", "xiaomi/mimo-v2.6-flash", 140_000, 280_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (140_000, 280_000, 2_800)
    # Lower menu rates no longer lower the cap (owner decision 2026-12-29): the official row.
    cap = _cap(cat, "xiaomi/mimo-v2.6-flash@low", "xiaomi/mimo-v2.6-flash", 100_000, 300_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (140_000, 280_000, 2_800)
    # Since 29a gpt-oss-120b is a named product at Venice's list: no longer an exception,
    # so its cap is that row (the official row wins over the menu since 2026-12-29).
    cap = _cap(cat, "openai/gpt-oss-120b@high", "openai/gpt-oss-120b", 50_000, 250_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (70_000, 300_000, None)
    # An exception keeps the old rule: menu rates, cache reads at 0.
    cap = _cap(cat, "deepseek/deepseek-v4-pro@high", "deepseek/deepseek-v4-pro", 50_000, 250_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (50_000, 250_000, 0)


def test_the_operator_check_names_a_live_menu_model_with_neither():
    from fugal_gateway.handlers.info import menu_coverage_problems

    cat = production()
    gw = types.SimpleNamespace(
        catalog=cat,
        picker=types.SimpleNamespace(
            menu_models=lambda: frozenset({"xiaomi/mimo-v2.6-flash", "openai/gpt-oss-120b"})
        ),
    )
    assert menu_coverage_problems(gw) == []
    gw.picker = types.SimpleNamespace(
        menu_models=lambda: frozenset({"xiaomi/mimo-v2.6-flash", "newco/brand-new-1"})
    )
    (problem,) = menu_coverage_problems(gw)
    assert "newco/brand-new-1" in problem and "mimo" not in problem
    gw.picker = types.SimpleNamespace()  # a picker that cannot say: no claim
    assert menu_coverage_problems(gw) == []


def test_a_menu_model_named_since_2026_12_08_is_capped_at_its_product_row():
    """A router pick of a menu model that became a named product takes the product's
    official row (lower menu rates still win per class): its retail row, the maker's price
    on every rate (since 14a again; Venice's dearer list for Gemini 4 Carbon, $5/$25, is not
    offered). Qwen4 Max, off sale since 14a, is an exception again: its maker row states no
    cached rate, so a pick is capped at its menu rates with cache reads at 0 (from 2026-12-08
    to 14a, as a named product, its cache reads were capped at the lower input rate). Since
    29a it is a named product again, at Venice's list price."""
    cat = production()
    cap = _cap(cat, "google/gemini-4-carbon@high", "google/gemini-4-carbon", 5_000_000, 25_000_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (4_000_000, 20_000_000, 200_000)
    # Since 29a Qwen4 Max is a named product again, at Venice's list ($1.875 / $5.625, cached
    # $0.09375), and since 2026-12-29 a pick is capped at the product row, not the lower
    # menu rates: so above the menu (and above Alibaba's own $1.50 / $4.50, owner option a).
    cap = _cap(cat, "qwen/qwen4-max@high", "qwen/qwen4-max", 1_425_000, 4_275_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (1_875_000, 5_625_000, 93_750)
    assert cat.products["google/gemini-4-carbon"].retail.in_pico == 4_000_000
    # Muse Wonder (off sale since 14a) keeps its product row as its official row.
    wonder = cat.official_rows["meta/muse-wonder"]
    assert wonder.row_id.startswith("retail/meta/muse-wonder/")
    # Muse Ember (off sale since 13a, its row now in official_rows) keeps its >200K tier.
    cap = _cap(cat, "meta/muse-ember@high", "meta/muse-ember", 100_000, 500_000)
    assert cap.long_context is not None and cap.long_context.above_input_tokens == 200_000
    # Still exceptions: menu rates, cache reads at 0.
    cap = _cap(cat, "openai/gpt-6.2-sol-pro@high", "openai/gpt-6.2-sol-pro", 2_000_000, 10_000_000)
    assert (cap.in_pico, cap.out_pico, cap.cached_in_pico) == (2_000_000, 10_000_000, 0)
