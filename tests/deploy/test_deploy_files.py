"""The files under deploy/ stay usable: the production catalog draft loads with the
gateway's own loader, and the check's units name the command and settings they should."""

from __future__ import annotations

import json
import pathlib

from fugal_gateway.catalog import load_catalog
from fugal_gateway.catalog.capabilities import contradictions, probe_spec
from fugal_gateway.contracts.types import AUTO_PRODUCT_ID, ProductKind
from fugal_gateway.control import load_model_ids
from fugal_gateway.registry.offers import upstream_model_for

DEPLOY = pathlib.Path(__file__).resolve().parents[2] / "deploy"
EXAMPLE = DEPLOY.parent / "data" / "catalog.example.json"
FIXTURES = DEPLOY.parent / "tests" / "fixtures" / "deploy"

# Every named product and its list price (picodollars per token) with the row tag naming
# its source (the catalog's note; the per-row sources are in the operator runbook. A change
# here is a price change: a new row id and hash, and a source for it.
LIST_PRICES = {
    # (row tag, input, output, cached input, cache write, 1-hour cache write); the cached
    # and write rates added 2026-12-05 (prompt caching), each from the maker's page named by
    # the tag (the catalog note quotes them). The in/out rates are those of the earlier rows.
    "openai/gpt-6-luna": ("openai-pricing-2026-12-04-lc", 100_000, 500_000, 10_000, 125_000, None),
    "openai/gpt-6.1-terra": (
        "openai-pricing-2026-12-04-lc",
        1_000_000,
        5_000_000,
        50_000,
        1_250_000,
        None,
    ),
    "openai/gpt-6.1-sol": (
        "openai-pricing-2026-12-04-lc",
        2_000_000,
        10_000_000,
        100_000,
        2_500_000,
        None,
    ),
    "openai/gpt-6.2-sol": (
        "openai-pricing-2026-12-04-lc",
        2_000_000,
        10_000_000,
        100_000,
        2_500_000,
        None,
    ),
    "openai/gpt-6.2-astra": (
        "openai-pricing-2026-12-04-lc",
        8_000_000,
        40_000_000,
        400_000,
        10_000_000,
        None,
    ),
    "openai/gpt-4o-mini": ("openrouter-list-2026-11-28", 150_000, 600_000, 75_000, None, None),
    "anthropic/claude-haiku-5.5": (
        "anthropic-pricing-2026-12-04-lc",
        100_000,
        500_000,
        10_000,
        125_000,
        200_000,
    ),
    "anthropic/claude-sonnet-5.5": (
        "anthropic-pricing-2026-12-04",
        2_000_000,
        10_000_000,
        100_000,
        2_500_000,
        4_000_000,
    ),
    "anthropic/claude-opus-5.5": (
        "anthropic-pricing-2026-12-04",
        4_000_000,
        20_000_000,
        200_000,
        5_000_000,
        8_000_000,
    ),
    "anthropic/claude-fable-5.2": (
        "anthropic-pricing-2026-12-04",
        8_000_000,
        40_000_000,
        200_000,
        10_000_000,
        16_000_000,
    ),
    "google/gemini-3.5-flash-lite": (
        "google-pricing-2026-12-04",
        300_000,
        2_500_000,
        30_000,
        None,
        None,
    ),
    "google/gemini-4-hydrogen": (
        "google-pricing-2026-12-04",
        1_500_000,
        7_500_000,
        75_000,
        None,
        None,
    ),
    # Relay image 2 (in/out read 2026-11-30 UTC; sources in the catalog note and DEPLOY 2.3)
    # DeepSeek: the OFF-PEAK (lower) official rate at all times (its peak windows exclude
    # Chinese public holidays, which its page does not list: the windows cannot be encoded).
    "deepseek/deepseek-v4.1-flash-1017": (
        "deepseek-pricing-offpeak-2026-12-05",
        150_000,
        600_000,
        3_000,
        None,
        None,
    ),
    "z-ai/glm-5.3": ("zai-pricing-2026-12-05", 1_400_000, 4_400_000, 260_000, None, None),
    "moonshotai/kimi-k3.1-pro": (
        "moonshot-pricing-2026-11-30",
        2_000_000,
        10_000_000,
        200_000,
        None,
        None,
    ),
    "x-ai/grok-4.7": ("xai-pricing-2026-12-05-lc", 2_000_000, 6_000_000, 500_000, None, None),
    # The launch catalogue (production-2026-12-08a, owner decisions 2026-12-07): each row as
    # its maker's page gave it on 2026-12-07 (quoted in an internal note
    # 2026-12/catalogue/sources/official-*-2026-12-07.md; the catalog note names them).
    "openai/gpt-5.6-sol": (
        "openai-pricing-2026-12-07-lc",
        5_000_000,
        30_000_000,
        500_000,
        6_250_000,
        None,
    ),
    "openai/gpt-5.6-terra": (
        "openai-pricing-2026-12-07-lc",
        2_000_000,
        12_000_000,
        200_000,
        2_500_000,
        None,
    ),
    "openai/gpt-5.6-luna": (
        "openai-pricing-2026-12-07-lc",
        200_000,
        1_200_000,
        20_000,
        250_000,
        None,
    ),
    "openai/gpt-5.5": ("openai-pricing-2026-12-07-lc", 5_000_000, 30_000_000, 500_000, None, None),
    "openai/gpt-5.4": ("openai-pricing-2026-12-07-lc", 2_500_000, 15_000_000, 250_000, None, None),
    "openai/gpt-5.4-mini": ("openai-pricing-2026-12-07", 750_000, 4_500_000, 75_000, None, None),
    "anthropic/claude-opus-5": (
        "anthropic-pricing-2026-12-07",
        5_000_000,
        25_000_000,
        500_000,
        6_250_000,
        10_000_000,
    ),
    "anthropic/claude-sonnet-5": (
        "anthropic-pricing-2026-12-07",
        2_000_000,
        10_000_000,
        200_000,
        2_500_000,
        4_000_000,
    ),
    "anthropic/claude-opus-4.8": (
        "anthropic-pricing-2026-12-07",
        5_000_000,
        25_000_000,
        500_000,
        6_250_000,
        10_000_000,
    ),
    "anthropic/claude-sonnet-4.6": (
        "anthropic-pricing-2026-12-07",
        3_000_000,
        15_000_000,
        300_000,
        3_750_000,
        6_000_000,
    ),
    "anthropic/claude-haiku-4.5": (
        "anthropic-pricing-2026-12-07",
        1_000_000,
        5_000_000,
        100_000,
        1_250_000,
        2_000_000,
    ),
    "google/gemini-4-neon": (
        "google-pricing-2026-12-07",
        3_000_000,
        15_000_000,
        150_000,
        None,
        None,
    ),
    # Carbon: $2 / $10 until 2026-11-30, $4 / $20 since 2026-12-01 (Google's changelog).
    "google/gemini-4-carbon": (
        "google-pricing-2026-12-07",
        4_000_000,
        20_000_000,
        200_000,
        None,
        None,
    ),
    # Doubles on 2027-01-01 (the operator runbook).
    "google/gemini-3.8-flash": (
        "google-pricing-2026-12-07",
        750_000,
        3_750_000,
        75_000,
        None,
        None,
    ),
    "google/gemini-3.1-flash-lite": (
        "google-pricing-2026-12-07",
        250_000,
        1_500_000,
        25_000,
        None,
        None,
    ),
    "google/gemini-3.1-pro-preview": (
        "google-pricing-2026-12-07-lc",
        2_000_000,
        12_000_000,
        200_000,
        None,
        None,
    ),
    "google/gemma-4-26b-a4b-it": (
        "google-vertex-pricing-2026-12-07",
        150_000,
        600_000,
        15_000,
        None,
        None,
    ),
    "x-ai/grok-4.3": ("xai-pricing-2026-12-07-lc", 1_250_000, 2_500_000, 200_000, None, None),
    "deepseek/deepseek-v4-pro-0813": (
        "deepseek-pricing-offpeak-2026-12-07",
        660_000,
        1_980_000,
        22_000,
        None,
        None,
    ),
    "moonshotai/kimi-k3": (
        "moonshot-pricing-2026-12-07",
        3_000_000,
        15_000_000,
        300_000,
        None,
        None,
    ),
    "z-ai/glm-5.4": ("zai-pricing-2026-12-07", 1_400_000, 4_400_000, 260_000, None, None),
    "z-ai/glm-5.3-flash": ("zai-pricing-2026-12-07", 150_000, 500_000, 30_000, None, None),
    # Alibaba publishes no per-model cached rate: none stated, cache reads bill at input.
    "qwen/qwen4-max": ("alibaba-pricing-2026-12-07", 1_500_000, 4_500_000, None, None, None),
    "qwen/qwen3.8-max-0902": ("alibaba-pricing-2026-12-07", 2_000_000, 6_000_000, None, None, None),
    "qwen/qwen3.8-flash": ("alibaba-pricing-2026-12-07", 150_000, 470_000, None, None, None),
    "qwen/qwen4-35b-a3b": ("alibaba-pricing-2026-12-07", 60_000, 360_000, None, None, None),
    "qwen/qwen3.8-27b": ("alibaba-pricing-2026-12-07", 500_000, 3_000_000, None, None, None),
    # production-2026-12-30a: Alibaba's International row read 2026-12-29 (no cache rate)
    "qwen/qwen3.5-27b": ("alibaba-pricing-2026-12-29", 300_000, 2_400_000, None, None, None),
    "minimax/minimax-m4": ("minimax-pricing-2026-12-07", 800_000, 3_100_000, 50_000, None, None),
    "minimax/minimax-m3.1-flash": (
        "minimax-pricing-2026-12-07",
        150_000,
        600_000,
        15_000,
        None,
        None,
    ),
    "minimax/minimax-m3": ("minimax-pricing-2026-12-07-lc", 300_000, 1_200_000, 60_000, None, None),
    "tencent/hy4-flash": ("tencent-pricing-2026-12-07", 70_000, 281_000, 3_000, None, None),
    "meta/muse-wonder": ("meta-pricing-2026-12-07", 4_000_000, 20_000_000, 200_000, None, None),
    "meta/muse-spark-1.3": ("meta-pricing-2026-12-07", 1_250_000, 4_250_000, 150_000, None, None),
    "meta/muse-ember": ("meta-pricing-2026-12-07-lc", 100_000, 500_000, 4_000, None, None),
    "mistralai/mistral-small-2603": (
        "mistral-pricing-2026-12-07",
        150_000,
        600_000,
        None,
        None,
        None,
    ),
    "amazon/ergo-1.0": (
        "aws-ergo-pricing-global-2026-12-07",
        1_000_000,
        3_000_000,
        30_000,
        1_250_000,
        None,
    ),
    # Since production-2026-12-23b (tests/deploy/test_catalogue_2026_12_23.py): an
    # obliterated model Venice hosts. NOT a maker's price: there is none, so the row is
    # Venice's public list (the tag says so).
    "obliteratus/deepseek-v4.1-flash-1214-obliterated": (
        "venice-list-2026-12-23",
        75_000,
        300_000,
        3_750,
        None,
        None,
    ),
    # Since production-2026-12-29a (tests/deploy/test_catalogue_2026_12_29.py): new products
    # at their makers' official rows (Anthropic and OpenAI read 2026-12-29; the rest as
    # quoted 2026-12-07). MiMo V2.6 Flash keeps the official row id it had in official_rows.
    "anthropic/claude-fable-5": (
        "anthropic-pricing-2026-12-29",
        10_000_000,
        50_000_000,
        1_000_000,
        12_500_000,
        20_000_000,
    ),
    "anthropic/claude-fable-5.1": (
        "anthropic-pricing-2026-12-29",
        10_000_000,
        50_000_000,
        250_000,
        12_500_000,
        20_000_000,
    ),
    "anthropic/claude-opus-5.6": (
        "anthropic-pricing-2026-12-29",
        4_000_000,
        20_000_000,
        200_000,
        5_000_000,
        8_000_000,
    ),
    "anthropic/claude-sonnet-5.6": (
        "anthropic-pricing-2026-12-29",
        2_000_000,
        10_000_000,
        100_000,
        2_500_000,
        4_000_000,
    ),
    "anthropic/claude-opus-4.7": (
        "anthropic-pricing-2026-12-29",
        5_000_000,
        25_000_000,
        500_000,
        6_250_000,
        10_000_000,
    ),
    "anthropic/claude-opus-4.6": (
        "anthropic-pricing-2026-12-29",
        5_000_000,
        25_000_000,
        500_000,
        6_250_000,
        10_000_000,
    ),
    "openai/gpt-6-astra": (
        "openai-pricing-2026-12-29-lc",
        10_000_000,
        50_000_000,
        1_000_000,
        12_500_000,
        None,
    ),
    "openai/gpt-6-sol": (
        "openai-pricing-2026-12-29-lc",
        2_000_000,
        10_000_000,
        200_000,
        2_500_000,
        None,
    ),
    "openai/gpt-6.3-astra": (
        "openai-pricing-2026-12-29-lc",
        8_000_000,
        40_000_000,
        400_000,
        10_000_000,
        None,
    ),
    "openai/gpt-5.2": ("openai-pricing-2026-12-29", 1_750_000, 14_000_000, 175_000, None, None),
    "openai/gpt-5.4-pro": (
        "openai-pricing-2026-12-29-lc",
        30_000_000,
        180_000_000,
        None,
        None,
        None,
    ),
    "openai/gpt-5.5-pro": (
        "openai-pricing-2026-12-29-lc",
        30_000_000,
        180_000_000,
        None,
        None,
        None,
    ),
    "openai/gpt-5.4-nano": ("openai-pricing-2026-12-29", 200_000, 1_250_000, 20_000, None, None),
    "z-ai/glm-5.2": ("zai-pricing-2026-12-07", 1_400_000, 4_400_000, 260_000, None, None),
    "z-ai/glm-4.7": ("zai-pricing-2026-12-07", 600_000, 2_200_000, 110_000, None, None),
    "qwen/qwen3.8-2.4t-a95b": (
        "alibaba-pricing-2026-12-07",
        2_000_000,
        6_000_000,
        None,
        None,
        None,
    ),
    "qwen/qwen3.6-35b-a3b": ("alibaba-pricing-2026-12-15", 375_000, 2_250_000, None, None, None),
    "moonshotai/kimi-k2.6": (
        "moonshot-pricing-2026-12-07",
        950_000,
        4_000_000,
        160_000,
        None,
        None,
    ),
    "tencent/hy4": ("tencent-pricing-2026-12-07", 834_000, 2_501_000, 42_000, None, None),
    "xiaomi/mimo-v2.6-flash": (
        "official/xiaomi/mimo-v2.6-flash/maker-endpoint-2026-11-18",
        140_000,
        280_000,
        2_800,
        None,
        None,
    ),
}
# How each maker caches (catalog prompt_caching): markers for Anthropic, automatic for the
# makers whose pages say so, none recorded for the rest (no caching claimed).
EXPLICIT_CACHING = {p for p in LIST_PRICES if p.startswith("anthropic/")}
NO_CACHING_CLAIMED = {
    p
    for p in LIST_PRICES
    if p.startswith(
        ("qwen/", "minimax/", "tencent/", "meta/", "mistralai/", "amazon/", "obliteratus/")
    )
} | {"google/gemma-4-26b-a4b-it", "xiaomi/mimo-v2.6-flash"}
# Sold through Venice only (production-2026-12-23b): neither OpenRouter nor SayGM lists this
# model, so a miner has no OpenRouter or SayGM id for it.
VENICE_ONLY_2026_12_23 = {"obliteratus/deepseek-v4.1-flash-1214-obliterated"}
# Since production-2026-12-29a: products whose retail is Venice's list price (no official row,
# or Venice above it and SayGM not carrying it). Their rows, read from Venice's saved list,
# are checked in tests/deploy/test_catalogue_2026_12_29.py; any official row above stays as
# the record. No caching is claimed for them.
VENICE_LIST_2026_12_29 = {
    # Owner decision 2026-12-29: Venice's unrestricted / obliterated / abliterated models.
    "venice/venice-uncensored-1.2",
    "venice/venice-uncensored-role-play",
    "venice/qwen3.6-plus-unrestricted",
    "abliteration/abliterated-model-large-v2",
    "abliteration/abliterated-model-large-flash",
    "abliteration/abliterated-model-large-flash-v2",
    "aion-labs/aion-3.0",
    "aion-labs/aion-3.0-mini",
    "aion-labs/aion-3.5",
    "aion-labs/aion-3.5-mini",
    "bytedance/seed-2.1-turbo",
    "dealignai/deepseek-v4.1-flash-1017-uncensored",
    "dealignai/deepseek-v4.1-flash-uncensored",
    "dealignai/glm-5.3-flash-uncensored",
    "deepseek/deepseek-v3.2",
    "deepseek/deepseek-v4-flash",
    "deepseek/deepseek-v4-pro-0813",
    "deepseek/deepseek-v4.1-flash-1214",
    "google/gemini-3-flash-preview",
    "google/gemini-helium",
    "google/gemma-3-27b-it",
    "google/gemma-4-26b-a4b-it",
    "google/gemma-4-31b-it",
    "meta-llama/llama-3.3-70b-instruct",
    "meta/muse-glimmer-1.5",
    "minimax/minimax-m4",
    "mistralai/mistral-5-flash",
    "mistralai/mistral-5-nano",
    "mistralai/mistral-small-3.2-24b-instruct-2506",
    "moonshotai/kimi-k3.2-flash",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "olafangensan/glm-4.7-flash-heretic",
    "openai/gpt-oss-120b",
    "qwen/qwen3-235b-a22b-instruct-2507",
    "qwen/qwen3-next-80b-a3b-instruct",
    "qwen/qwen3-vl-235b-a22b-instruct",
    "qwen/qwen3.5-35b-a3b",
    "qwen/qwen3.5-397b-a17b",
    "qwen/qwen3.6-27b",
    "qwen/qwen3.7-max",
    "qwen/qwen3.7-plus",
    "qwen/qwen3.8-flash",
    "qwen/qwen3.8-max",
    "qwen/qwen4-max",
    "thinkingmachines/inkling-2-mini",
    "x-ai/grok-4.20",
    "x-ai/grok-4.5",
    "x-ai/grok-4.6",
    "z-ai/glm-4.6",
    "z-ai/glm-5v-turbo",
}
# Products added in 29a that OpenRouter is not used for: no OpenRouter miner id (only Muse
# Ember and DeepSeek V4 Flash have OpenRouter routes).
NO_OPENROUTER_ID_2026_12_29 = (
    (VENICE_LIST_2026_12_29 - {"deepseek/deepseek-v4-flash"})
    | {p for p, row in LIST_PRICES.items() if row[0].endswith(("-2026-12-29", "-2026-12-29-lc"))}
    | {
        "z-ai/glm-5.2",
        "z-ai/glm-4.7",
        "z-ai/glm-5.4",
        "qwen/qwen3.8-2.4t-a95b",
        "qwen/qwen3.6-35b-a3b",
        "moonshotai/kimi-k2.6",
        "tencent/hy4",
        "xiaomi/mimo-v2.6-flash",
        "minimax/minimax-m3.1-flash",
    }
)

# The products relay image 2 makes possible: not to be installed before image 2's real
# relay test has served each one (the operator runbook).
IMAGE_2_PRODUCTS = (
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    "x-ai/grok-4.7",
)


# Prompt-size limits: the most prompt tokens each list price holds for (the makers' pricing
# pages, read 2026-11-29; the operator runbook. Every other named model has none.
MAX_INPUT = {
    "anthropic/claude-haiku-5.5": 100_000,  # $0.10 / $0.50 up to 100,000; $0.50 / $2.50 over
    "openai/gpt-6-luna": 272_000,  # "Short context: <=272K input tokens"
    "openai/gpt-6.1-terra": 272_000,
    "openai/gpt-6.1-sol": 272_000,
    "openai/gpt-6.2-sol": 272_000,
    "openai/gpt-6.2-astra": 272_000,
    "x-ai/grok-4.7": 199_999,  # $2 / $6 under 200k prompt tokens; $4 / $12 from 200k
    # production-2026-12-08a (makers' pages read 2026-12-07): each at its long-context tier
    "openai/gpt-5.6-sol": 272_000,
    "openai/gpt-5.6-terra": 272_000,
    "openai/gpt-5.6-luna": 272_000,
    "openai/gpt-5.5": 272_000,
    "openai/gpt-5.4": 272_000,
    "google/gemini-3.1-pro-preview": 200_000,  # "prompts <= 200k tokens"
    "x-ai/grok-4.3": 199_999,
    "minimax/minimax-m3": 512_000,  # "<= 512k input tokens"
    # Back since production-2026-12-29a with the 10a product's prompt cap (its >200K tier).
    "meta/muse-ember": 200_000,
}
# Off sale since production-2026-12-13a (neither Venice nor SayGM carries them). Their list
# prices stay above as the record; muse-ember's 200K limit went with it.
REMOVED_2026_12_13 = {
    "z-ai/glm-5.4",
    "qwen/qwen3.8-max-0902",
    "tencent/hy4-flash",
    "meta/muse-spark-1.3",
    "meta/muse-ember",
    "mistralai/mistral-small-2603",
}
# Off sale since production-2026-12-14a (never above the official price): their only
# supplier, Venice, lists them above the maker's price. Their list prices and prompt limits
# stay above as the record.
OFF_SALE_2026_12_14 = {
    "x-ai/grok-4.7",
    "google/gemma-4-26b-a4b-it",
    "x-ai/grok-4.3",
    "deepseek/deepseek-v4-pro-0813",
    "qwen/qwen4-max",
    "qwen/qwen3.8-flash",
    "minimax/minimax-m4",
    "minimax/minimax-m3.1-flash",
    "meta/muse-wonder",
}
# Back on sale since production-2026-12-15a (owner decision 2026-12-15): through OpenRouter,
# which lists them at xAI's official row (tests/deploy/test_catalogue_2026_12_15.py).
BACK_ON_SALE_2026_12_15 = {"x-ai/grok-4.7", "x-ai/grok-4.3"}
# Back on sale since production-2026-12-29a at the same official rows (tools/
# catalog_2026_12_29.py): GLM-5.4 and MiniMax M3.1 Flash through Venice (and SayGM for GLM),
# Muse Ember through OpenRouter. Those back at Venice's list are in VENICE_LIST_2026_12_29.
BACK_ON_SALE_2026_12_29 = {"z-ai/glm-5.4", "minimax/minimax-m3.1-flash", "meta/muse-ember"}
OFF_SALE = (REMOVED_2026_12_13 | OFF_SALE_2026_12_14) - (
    BACK_ON_SALE_2026_12_15 | BACK_ON_SALE_2026_12_29
)


def test_the_production_catalog_loads_with_the_lab_and_image_2_models():
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    assert catalog.auto.id == AUTO_PRODUCT_ID
    named = [p for p in catalog.products.values() if p.kind is ProductKind.MODEL]
    assert {p.id.split("/", 1)[0] for p in named} == {
        "openai",
        "anthropic",
        "google",
        "deepseek",
        "z-ai",
        "moonshotai",
        "x-ai",  # off sale 2026-12-14a, back through OpenRouter since 2026-12-15a
        # production-2026-12-08a ("meta" off sale since 2026-12-14a)
        "qwen",
        "minimax",
        "amazon",
        "obliteratus",  # production-2026-12-23b: an obliterated model Venice hosts
        # production-2026-12-29a: the SayGM + Venice sync
        "meta",
        "xiaomi",
        "tencent",
        "dealignai",
        "olafangensan",
        "mistralai",
        "thinkingmachines",
        "bytedance",
        "aion-labs",
        "meta-llama",
        "nvidia",
        "venice",  # owner 2026-12-29: Venice's own unrestricted models
        "abliteration",
    }
    assert all(p.retail is not None and p.retail.in_pico > 0 for p in named)
    # Since production-2026-12-13a the site resells Venice (priced from its list) and SayGM
    # (cost reported) only; miners add their routes through the registry
    # (tests/deploy/test_catalogue_2026_12_13.py). Since 14b the Gemini models are back on
    # their OpenRouter routes (cost reported): SayGM rejected every Gemini request
    # (tests/deploy/test_catalogue_2026_12_14.py). Since 15a Grok is on sale again through its
    # OpenRouter routes (cost reported; tests/deploy/test_catalogue_2026_12_15.py). Since 15c
    # the opt-in zero-retention supplier openrouter-zdr (cost reported;
    # tests/deploy/test_catalogue_2026_12_15_zdr.py).
    assert {r.supplier_id for r in catalog.routes} == {
        "saygm",
        "venice",
        "openrouter",
        "openrouter-zdr",
    }
    for r in catalog.routes:
        want = "priced" if r.supplier_id == "venice" else "reported"
        assert r.cost_source.value == want, r.route_id


def test_every_list_price_is_the_one_its_source_gives():
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    # The E2EE products (since 15b) carry their base model's row under their own row id;
    # tests/deploy/test_catalogue_2026_12_15_e2ee.py checks them.
    named = {
        p.id: p for p in catalog.products.values() if p.kind is ProductKind.MODEL and not p.e2ee
    }
    venice_list = VENICE_LIST_2026_12_29
    assert set(named) - venice_list == set(LIST_PRICES) - OFF_SALE - venice_list
    assert venice_list <= set(named)
    for pid in venice_list:
        assert named[pid].retail.row_id in (
            f"retail/{pid}/venice-list-2026-12-29",
            f"retail/{pid}/venice-list-high-2026-12-17",  # the highest observed (Kimi copy)
        ), pid
        assert named[pid].prompt_caching is None, pid
    for pid, (tag, pin, pout, cached, write, write_1h) in LIST_PRICES.items():
        if pid in OFF_SALE or pid in venice_list:
            continue
        # Retail is the maker's row on every rate (never above the official price); for
        # the obliterated model, which has no maker price, Venice's list.
        r = named[pid].retail
        row_id = tag if tag.startswith("official/") else f"retail/{pid}/{tag}"
        assert (r.row_id, r.in_pico, r.out_pico) == (row_id, pin, pout), pid
        assert (r.cached_in_pico, r.cache_write_pico, r.cache_write_1h_pico) == (
            cached,
            write,
            write_1h,
        ), pid
        mode = "explicit" if pid in EXPLICIT_CACHING else "automatic"
        if pid in NO_CACHING_CLAIMED:
            mode = None
        assert named[pid].prompt_caching == mode, pid


def test_gemini_3_8_flash_is_in_the_launch_catalogue_at_its_price_until_2027():
    """Owner 2026-11-29 held it for the next batch; the owner's launch catalogue of
    2026-12-07 adds it, at Google's price "through December 31, 2026": the row must change
    on 2027-01-01 ($1.50 / $7.50, cached $0.15), a dated change the catalog cannot express
    (the operator runbook)."""
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    # Google's row is the product's retail row (since 14a again: never above the official
    # price; Venice's dearer list, $0.9375 / $4.6875, is not offered).
    r = catalog.products["google/gemini-3.8-flash"].retail
    assert (r.in_pico, r.out_pico, r.cached_in_pico) == (750_000, 3_750_000, 75_000)
    assert r.windows == ()  # no dated rates in the row


def test_each_prompt_size_limit_is_the_one_its_price_page_gives():
    """MAX_INPUT is each price page's size; since production-2026-12-15d (owner approval
    2026-12-15) it is where the long-context rates start, and the prompt cap is lifted to
    the maker's input limit where every route bills those rates
    (tests/deploy/test_catalogue_2026_12_15_context.py)."""
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    on_sale = {pid: n for pid, n in MAX_INPUT.items() if pid not in OFF_SALE}
    assert set(catalog.max_input_tokens) == set(on_sale)
    for pid, n in on_sale.items():
        assert catalog.products[pid].retail.long_context.above_input_tokens == n, pid
        assert catalog.max_input_tokens[pid] >= n, pid


def test_the_lab_capability_rows_are_the_ones_contracts_2b_gives():
    prod = load_catalog(DEPLOY / "catalog.production.json").products
    example = load_catalog(EXAMPLE).products
    # Haiku: the observed row, the same as the example catalog's.
    pid = "anthropic/claude-haiku-5.5"
    mine = {k: v for k, v in prod[pid].capabilities.items() if k != "source"}
    theirs = {k: v for k, v in example[pid].capabilities.items() if k != "source"}
    assert mine == theirs, pid
    haiku = prod["anthropic/claude-haiku-5.5"].capabilities
    assert haiku["thinking"] == "adaptive"
    assert set(haiku["refuses_params"]) == {"temperature", "top_p", "top_k"}
    for pid in ("anthropic/claude-sonnet-5.5", "anthropic/claude-opus-5.5"):
        assert set(prod[pid].capabilities["refuses_params"]) == {"temperature", "top_p", "top_k"}
    # Gemini 4 Hydrogen thinks about 100-125 tokens before it answers (walkthrough run2,
    # 2026-11-29): its probe gets room for that; no effort was observed, so none is set.
    hydrogen = prod["google/gemini-4-hydrogen"].capabilities
    assert probe_spec(hydrogen) == {"max_tokens": 512, "effort": None, "timeout_s": 60}
    assert set(hydrogen) == {"probe", "source"}
    # No row was observed for these: none is claimed.
    for pid in ("anthropic/claude-fable-5.2", "google/gemini-3.5-flash-lite"):
        assert not prod[pid].capabilities, pid
    # Image-2 products: documented rows, each saying it is not observed yet. Every one
    # thinks before it answers, so its probe has room; no probe effort, as the Straitly,
    # SayGM and Chutes relay entries carry no reasoning setting.
    assert prod["deepseek/deepseek-v4.1-flash-1017"].capabilities["efforts"] == [
        "none",
        "low",
        "high",
        "max",
    ]
    assert prod["moonshotai/kimi-k3.1-pro"].capabilities["efforts"] == ["low", "high", "max"]
    assert "efforts" not in prod["z-ai/glm-5.3"].capabilities
    for pid in set(IMAGE_2_PRODUCTS) - OFF_SALE:
        caps = prod[pid].capabilities
        assert probe_spec(caps)["effort"] is None and probe_spec(caps)["max_tokens"] >= 512, pid
        assert "Not observed" in caps["source"], pid
    for p in prod.values():
        assert contradictions(p.capabilities) == [], p.id
        if p.capabilities:
            assert "2026-11-" in p.capabilities["source"], p.id


# Owner decision D2 (2026-12-14): miners resell through these relay providers only.
MINER_PROVIDERS = {"venice", "saygm", "openrouter"}

# Venice entries with no route of the site's own (owner-approved 2026-12-16): Gemini and
# Grok, so OpenRouter can come off miner routes without losing them. Ids read from
# Venice's public model list (GET /api/v1/models, no key) on 2026-12-16 06:51 UTC.
VENICE_MINER_ONLY = {
    "google/gemini-3.1-pro-preview",
    "google/gemini-3.5-flash-lite",
    "google/gemini-3.8-flash",
    "google/gemini-4-carbon",
    "google/gemini-4-hydrogen",
    "google/gemini-4-neon",
    "x-ai/grok-4.3",
    "x-ai/grok-4.7",
}


def test_a_miner_route_gets_each_providers_exact_model_id():
    """Only the D2 providers are mapped. Venice's and SayGM's ids are the ones the site's
    own routes of those suppliers send (catalogue production-2026-12-15a); OpenRouter's are
    the product ids, as on the site's own OpenRouter routes. The registry's model check
    confirms each against the miner's own provider listing before an offer serves."""
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    ids = load_model_ids(str(DEPLOY / "miner-model-ids.production.json"))
    doc = json.loads((DEPLOY / "miner-model-ids.production.json").read_text())
    # saygm_gemini since production-2026-12-30a: SayGM's Gemini models (relay image 4).
    assert set(doc) == MINER_PROVIDERS | {"saygm_gemini"}
    expect = {
        ("venice", "anthropic/claude-haiku-5.5"): "claude-haiku-5-5",
        ("venice", "openai/gpt-6.1-terra"): "openai-gpt-61-terra",
        ("venice", "moonshotai/kimi-k3.1-pro"): "kimi-k3-1-pro",
        ("venice", "google/gemini-3.5-flash-lite"): "gemini-3-5-flash-lite",
        ("venice", "google/gemini-3.1-pro-preview"): "gemini-3-1-pro-preview",
        ("venice", "x-ai/grok-4.7"): "grok-4-7",
        ("venice", "x-ai/grok-4.3"): "grok-4-3",
        ("saygm", "anthropic/claude-opus-5.5"): "claude-opus-5-5",
        # Since 21a SayGM no longer listed claude-fable-5-2; 29a puts it back (SayGM lists it).
        ("saygm", "anthropic/claude-fable-5.2"): "claude-fable-5-2",
        ("venice", "deepseek/deepseek-v4-flash"): "deepseek-v4-flash",
        ("saygm", "deepseek/deepseek-v4.1-flash-1214"): "deepseek-v4.1-flash-1214",
        ("venice", "meta/muse-ember"): None,  # OpenRouter only: not on mechanism 1
        ("saygm", "meta/muse-ember"): None,
        ("openrouter", "meta/muse-ember"): "meta/muse-ember",
        ("saygm", "openai/gpt-6.1-terra"): "gpt-6.1-terra",
        ("openrouter", "google/gemini-4-hydrogen"): "google/gemini-4-hydrogen",
        ("openrouter", "anthropic/claude-sonnet-5.5"): "anthropic/claude-sonnet-5.5",
    }
    for (provider, pid), model in expect.items():
        assert upstream_model_for(catalog, provider, pid, ids) == model, pid
    # Every entry names a product on sale, and never the router itself.
    assert {pid for rows in doc.values() for pid in rows} <= set(catalog.products)
    assert AUTO_PRODUCT_ID not in {pid for rows in doc.values() for pid in rows}
    # The same id the site's own route of that supplier sends, wherever there is one.
    for r in catalog.routes:
        if r.supplier_id in doc and r.product_id in doc[r.supplier_id]:
            assert doc[r.supplier_id][r.product_id] == r.upstream_model, r.route_id
    # An E2EE product (since 15b) is never a miner's to offer (registry.offers): it has no
    # entry, and the registry refuses an offer of it whatever the file says.
    e2ee = {pid for pid, p in catalog.products.items() if p.e2ee}
    assert e2ee and not e2ee & {pid for rows in doc.values() for pid in rows}
    for provider in ("venice", "saygm"):
        site = {r.product_id for r in catalog.routes if r.supplier_id == provider}
        extra = VENICE_MINER_ONLY if provider == "venice" else set()
        assert set(doc[provider]) == (site - e2ee) | extra, provider
    # Venice has no Gemini or Grok route on the site, so these are miner-only entries
    # (owner-approved 2026-12-16): each is a model Venice's public list names.
    assert not VENICE_MINER_ONLY & {
        r.product_id for r in catalog.routes if r.supplier_id == "venice"
    }
    assert set(doc["openrouter"]) == (
        set(catalog.products)
        - {AUTO_PRODUCT_ID}
        - e2ee
        - VENICE_ONLY_2026_12_23
        - NO_OPENROUTER_ID_2026_12_29
    )
    assert not VENICE_ONLY_2026_12_23 & set(doc["saygm"])
    assert all(pid == model for pid, model in doc["openrouter"].items())


def _known_relay_providers() -> set[str]:
    """Every provider id any relay image fixture, the supplier file or the earlier miner id
    file has named."""
    names: set[str] = set()
    for f in (DEPLOY.parent / "tests" / "fixtures" / "relay").glob("upstreams_*.json"):
        names |= {u["provider"] for u in json.loads(f.read_text())["upstreams"]}
    suppliers = json.loads((DEPLOY / "suppliers.production.json").read_text())["suppliers"]
    names |= {s["supplier_id"] for s in suppliers}
    old = FIXTURES / "miner-model-ids.production-2026-12-10a.json"
    names |= set(json.loads(old.read_text()))
    return names


def test_without_the_id_file_the_default_rule_sends_anthropic_a_dotted_id():
    """Why the file is not optional: the default rule (product id without its prefix) gives
    ``claude-haiku-5.5``, which Anthropic does not list, so the offer's model check fails."""
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    for pid in LIST_PRICES:
        if pid.startswith("anthropic/") and "." in pid:
            assert "." in upstream_model_for(catalog, "anthropic", pid, {}), pid


def test_the_control_env_block_accepts_only_the_d2_providers():
    from fugal_gateway.config import MinerConfig

    env = (DEPLOY / "env" / "control.miners.env").read_text()
    lines = [x for x in env.splitlines() if x and not x.startswith("#")]
    settings = dict(x.split("=", 1) for x in lines)
    assert set(settings) == {
        "FUGAL_GATEWAY_MINER_MODEL_IDS",
        "FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS",
        "FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS",
        "FUGAL_GATEWAY_MINER_RECEIPTS",
        "FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION",
    }
    assert settings["FUGAL_GATEWAY_MINER_MODEL_IDS"] == "/etc/fugal-gateway/miner-model-ids.json"
    cfg = MinerConfig.from_env(settings)
    assert set(cfg.accepted_providers) == MINER_PROVIDERS
    assert (cfg.receipts, cfg.min_relay_version) == ("required", "2.0.0")
    # The refused list (what a build without the allow list reads) names every other
    # provider ever listed, and none of the D2 ones.
    assert not MINER_PROVIDERS & set(cfg.refused_providers)
    assert set(cfg.refused_providers) == _known_relay_providers() - MINER_PROVIDERS
    # The install line it gives copies the reviewed file to the path it names.
    assert "deploy/miner-model-ids.production.json /etc/fugal-gateway/miner-model-ids.json" in env


def test_openai_reasoning_rows_probe_with_a_setting_that_lets_them_finish():
    """Testnet rehearsal R3 (2026-12-03): gpt-6-luna's 16-token probe with no reasoning
    setting got 400 (it reasoned through the cap); effort none answers in 6 tokens. The
    miner probe through the OpenAI relay entry must send that setting."""
    import json as _json

    from fugal_gateway.catalog.capabilities import probe_spec
    from fugal_gateway.registry.probes import ProbePlan

    catalog = load_catalog(DEPLOY / "catalog.production.json")
    relay = DEPLOY.parent / "tests" / "fixtures" / "relay" / "upstreams_clouds_0980f2f.json"
    plan = ProbePlan.from_upstreams(_json.loads(relay.read_text()))
    want = {
        "openai/gpt-6-luna": ("none", 16),
        "openai/gpt-6.1-terra": ("none", 16),
        "openai/gpt-6.1-sol": ("low", 256),
        "openai/gpt-6.2-sol": ("low", 256),
        "openai/gpt-6.2-astra": ("low", 256),
    }
    for pid, (effort, cap) in want.items():
        spec = probe_spec(catalog.products[pid].capabilities)
        assert (spec["effort"], spec["max_tokens"]) == (effort, cap), pid
        _, _, body = plan.wire_for("openai").chat_request(pid.split("/", 1)[1], probe=spec)
        assert body.get("reasoning_effort") == effort, (pid, body)
    # Not a reasoning model: the default probe.
    assert probe_spec(catalog.products["openai/gpt-4o-mini"].capabilities)["effort"] is None


def test_the_cached_rates_match_saygms_published_retail():
    """Cross-check (2026-12-05): SayGM's keyless /v1/models (2026-12-04) carries each
    model's published retail price, cache reads and writes included; every model it lists
    has the same cached and write rates as the catalog's retail row."""
    fixture = DEPLOY.parent / "tests/fixtures/prices/saygm_models_2026-12-04.json"
    raw = json.loads(fixture.read_text())
    ids = load_model_ids(str(DEPLOY / "miner-model-ids.production.json"))
    catalog = load_catalog(DEPLOY / "catalog.production.json")
    by_id = {d["id"]: d["price_range"]["ceiling"]["dimensions"] for d in raw["data"]}
    checked = 0
    for pid, p in catalog.products.items():
        if p.retail is None:
            continue
        model = upstream_model_for(catalog, "saygm", pid, ids)
        dims = by_id.get(model)
        if dims is None or pid.startswith("deepseek/"):
            continue  # DeepSeek: SayGM publishes its peak price; the catalog caps off-peak
        r = p.retail

        def nd(key: str, dims=dims) -> int | None:
            v = dims.get(key)
            return None if v is None else v // 1000  # nano-dollars per Mtok -> pico per token

        assert (nd("input_per_mtok_ndollars"), nd("output_per_mtok_ndollars")) == (
            r.in_pico,
            r.out_pico,
        ), pid
        assert nd("cache_read_per_mtok_ndollars") == r.cached_in_pico, pid
        write = nd("cache_write_5m_per_mtok_ndollars") or nd("cache_write_per_mtok_ndollars")
        assert write == r.cache_write_pico, pid
        assert nd("cache_write_1h_per_mtok_ndollars") == r.cache_write_1h_pico, pid
        if dims.get("long_context_threshold_tokens") is not None:
            lc = r.long_context
            assert lc is not None and lc.above_input_tokens == dims["long_context_threshold_tokens"]
            assert (lc.rates.in_pico, lc.rates.out_pico, lc.rates.cached_in_pico) == (
                nd("long_context_input_per_mtok_ndollars"),
                nd("long_context_output_per_mtok_ndollars"),
                nd("long_context_cache_read_per_mtok_ndollars"),
            ), pid
            lw = nd("long_context_cache_write_5m_per_mtok_ndollars") or nd(
                "long_context_cache_write_per_mtok_ndollars"
            )
            assert lc.rates.cache_write_pico == lw, pid
        checked += 1
    # 7 since 21a: claude-haiku-5.5's SayGM id is gone (SayGM no longer lists it).
    assert checked >= 7
