"""A supplier's prompt-count convention, pinned (2026-12-05, review of 92660d3).

Whether a supplier's ``prompt_tokens`` counts its cache reads and writes is detected from
each answer's counts by default; ``FUGAL_GATEWAY_PROMPT_TOKENS`` pins it per supplier once
the paid release check has shown it. Pinned "out" closes the one case detection cannot see
(both excluded, reads no larger than the prompt: an under-count at the house's cost)."""

from __future__ import annotations

import json

import pytest

from fugal_gateway import cli
from fugal_gateway.catalog import load_catalog
from fugal_gateway.config import ConfigError, GatewayConfig
from fugal_gateway.contracts.money import Usage
from fugal_gateway.suppliers.base import usage_tokens

from . import world as W

# 1,000 prompt tokens reported, 400 read from the cache, 300 written to it.
BOTH = {
    "usage": {
        "prompt_tokens": 1_000,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 300},
    }
}


@pytest.mark.parametrize(
    "reads, writes, expected",
    [
        # Detected: everything fits in 1,000, so read as included (the fewest tokens).
        ("detect", "detect", Usage(1_000, 5, 400, 300)),
        ("in", "in", Usage(1_000, 5, 400, 300)),
        # Pinned excluded: the under-count detection cannot see is gone.
        ("out", "out", Usage(1_700, 5, 400, 300)),
        ("out", "in", Usage(1_400, 5, 400, 300)),
        ("in", "out", Usage(1_300, 5, 400, 300)),
    ],
)
def test_a_pinned_convention_reads_the_counts_as_the_supplier_means_them(reads, writes, expected):
    assert usage_tokens(BOTH, reads, writes) == expected


def test_pinned_included_never_counts_more_than_the_prompt():
    over = {"usage": {"prompt_tokens": 10, "completion_tokens": 1, "cached_tokens": 99}}
    assert usage_tokens(over, "in", "in") == Usage(10, 1, 10)
    assert usage_tokens(over) == Usage(109, 1, 99)  # detected: excluded


def test_the_setting_is_parsed_strictly():
    cfg = GatewayConfig.from_env(
        {"FUGAL_GATEWAY_PROMPT_TOKENS": "openrouter=in/out, cheaper=out/out"}
    )
    assert dict(cfg.prompt_counts) == {"openrouter": ("in", "out"), "cheaper": ("out", "out")}
    assert GatewayConfig.from_env({}).prompt_counts == ()
    for bad in ("openrouter=in", "openrouter=yes/no", "openrouter=in/out,openrouter=out/out"):
        with pytest.raises(ConfigError, match="FUGAL_GATEWAY_PROMPT_TOKENS"):
            GatewayConfig.from_env({"FUGAL_GATEWAY_PROMPT_TOKENS": bad})


def test_pinned_at_start_and_unknown_suppliers_stop_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CHEAPER_API_KEY", "x")
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    catalog = load_catalog(tmp_path / "catalog.json")
    entries = W.SUPPLIERS_DOC["suppliers"]
    built = cli.build_suppliers(
        catalog,
        entries,
        str(tmp_path),
        openrouter_key_env="K",
        prompt_counts=(("cheaper", ("out", "in")), ("openrouter", ("in", "out"))),
    )
    assert built["openrouter"].prompt_counts == ("in", "out")
    assert built["cheaper"].prompt_counts == ("out", "in")
    assert built["host"].prompt_counts == ("detect", "detect")
    with pytest.raises(ConfigError, match="not a supplier"):
        cli.build_suppliers(
            catalog,
            entries,
            str(tmp_path),
            openrouter_key_env="K",
            prompt_counts=(("nobody", ("in", "in")),),
        )


async def test_a_pinned_supplier_bills_through_the_answer_path(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        w.gw.suppliers["openrouter"].prompt_counts = ("out", "out")
        w.openrouter.usage = BOTH["usage"]
        # Long enough to tokenize to 1,700 (billed input is at most what was held).
        long = W.chat(W.PROMPT + " context" * 250)["messages"]
        r = await w.post("/v1/chat/completions", {"model": W.MODEL, "messages": long})
        assert r.status_code == 200, r.text
        row = w.rows()[-1]
        assert row["input_tokens"] == 1_700 and row["cached_tokens"] == 400
    finally:
        await w.aclose()


# Review of ce72337 (C): a pin can never raise a bill. The official-price cap is the smaller
# of the pinned and the detected readings', whatever the pin and whatever the supplier's
# real convention.

PINS = [(r, w) for r in ("detect", "in", "out") for w in ("detect", "in", "out")]


@pytest.mark.parametrize("cost_reported", [True, False])
@pytest.mark.parametrize("convention", ["includes", "excludes"])
async def test_no_pin_bills_above_the_official_price_of_the_true_usage(
    tmp_path, convention, cost_reported
):
    from fugal_gateway.billing.pricing import Policy, PricingConfig
    from fugal_gateway.contracts.types import SupplierClass

    from .test_prompt_caching import SONNET, caching_model, direct

    market = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
    w = W.build_world(tmp_path, pricing=market)
    try:
        caching_model(w, "explicit", retail=SONNET)
        w.paid(credit_micro=10**9)
        sup = w.gw.suppliers["openrouter"]
        total, reads, writes, out = 10_000, 6_000, 3_000, 100
        true_official = (
            (total - reads - writes) * SONNET.in_pico
            + reads * SONNET.cached_rate
            + writes * SONNET.write_rate
            + out * SONNET.out_pico
        )
        reported = total if convention == "includes" else total - reads - writes
        body = {
            "model": W.MODEL,
            "max_tokens": 200,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "x" * 30_000,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            ],
        }
        for pin in PINS:
            sup.prompt_counts = pin
            w.openrouter.usage = {
                "prompt_tokens": reported,
                "completion_tokens": out,
                "prompt_tokens_details": {"cached_tokens": reads, "cache_write_tokens": writes},
            }
            w.openrouter.cost_text = "%.12f" % (true_official / 1e12) if cost_reported else None
            r = await w.post("/v1/chat/completions", body, direct())
            assert r.status_code == 200, r.text
            row = w.rows()[-1]
            assert row["bill_pico"] <= true_official, (pin, convention, row["bill_pico"])
            assert row["official_pico"] <= true_official, (pin, convention)
        assert sup.prompt_count_disagreements > 0  # the wrong pins were seen and counted
    finally:
        await w.aclose()


def test_a_disagreement_is_logged_once_per_supplier_and_counted(tmp_path, caplog):
    from fugal_gateway.suppliers.openrouter import OpenRouterSupplier

    sup = OpenRouterSupplier()
    sup.prompt_counts = ("out", "out")
    for _ in range(3):
        pinned, detected = sup._usage_readings(BOTH)
        assert pinned.input_tokens == 1_700 and detected.input_tokens == 1_000
    assert sup.prompt_count_disagreements == 3
    assert sum("pinned prompt count" in m for m in caplog.messages) == 1
    sup.prompt_counts = ("in", "in")
    assert sup._usage_readings(BOTH) == (Usage(1_000, 5, 400, 300), None)  # agrees
