"""The 2026-12-29 catalogue step: production-2026-12-23b -> production-2026-12-29a.

Owner decisions (2026-12-29; an internal plan, sections 1b and 2):

**A. Two named router-menu products.**

1. ``meta/muse-ember`` is put back on sale: its retail is the row that already sat in
   ``official_rows`` (Meta's price read 2026-12-07, long-context tier above 200k), moved into
   the product; one route, ``openrouter:meta/muse-ember`` (cost reported; a plain OpenRouter
   route sends ``provider.max_price`` = retail). Neither Venice nor SayGM lists it, so it is
   not on mechanism 1 (no Venice or SayGM miner id).
2. ``deepseek/deepseek-v4-flash`` is a new product: Venice's ``deepseek-v4-flash``
   (``modelSource`` deepseek-ai/DeepSeek-V4-Flash, the weights OpenRouter calls "DeepSeek V4
   Flash 0423"), NOT SayGM's ``deepseek-v4-flash-0731`` (a later revision, which DeepSeek
   retired on 2026-09-10). DeepSeek sells no API for these weights (its legacy id is served by
   V4.1 Flash 1017), so retail is **Venice's list price** (row ``venice-list-2026-12-29``, the
   12-23 obliterated precedent). Routes ``venice:`` (priced at the list, zero retention on
   Venice's policy) and ``openrouter:`` (reported). It leaves ``official_exceptions``.

**B. Full SayGM + Venice text-model sync.** Every text/chat model live on either list (read
2026-12-29 19:57-20:00 UTC, no key; saved whole under tests/fixtures/prices/*_2026-12-29.json)
is accounted for exactly once: it is a route that already exists, a route added here, a model
of an existing product whose list price is above that product's retail (``ABOVE_RETAIL``), or
skipped with its reason (``SKIP``). The step refuses to run if any listed model is in none of
these, so a model that appears later forces a decision.

- Exact model and revision only. A copy with refusals removed (uncensored, heretic,
  abliterated) is other weights and gets its own product id, named for its publisher, never
  the base id. The same model from both suppliers is one product.
- Retail (the ceiling): the maker's official row where one was read first-hand and a
  supplier is at or below it (``OFFICIAL``; rows read 2026-12-29 from Anthropic's and
  OpenAI's pricing pages are saved under
  an internal note, the
  2026-12-07 rows are quoted in an internal note).
  Where only Venice sells it, or Venice is above the official price and SayGM does not carry
  it: **Venice's list price** (``VENICE_LIST``, row ``retail/<pid>/venice-list-2026-12-29``),
  and the product's note says "Venice list price". The 12-23 consequences apply: no margin on
  Fugal's own Venice route, and a Venice price rise sells below cost until a release.
  No price is invented: a model with no first-hand official row that Venice does not sell is
  skipped.
- **Existing products keep their retail.** Where Venice lists an existing product above its
  official row (Gemini, Grok, GLM 5.3, Kimi K3), no route is added and the price is not
  raised: raising an on-sale product's retail would raise what its current buyers pay
  (``ABOVE_RETAIL``; an owner decision if wanted).
- Never a route above retail on any rate at any request size (checked); a route's cost row is
  at or below retail, so Fugal never sells below its cost at the read.
- SayGM routes are ``reported``, ordered by SayGM's floor (long-context tier and write rates
  included), shown at its route ceiling where that is at or below retail. Venice routes are
  ``priced`` at its list (every rate), with ``zdr_endpoints`` for its ``private`` models.
- SayGM's Gemini models are blocked: their ``api_shapes`` lack ``chat.completions`` and the
  gateway's ``saygm`` supplier and the miner relay speak ``/v1/chat/completions`` only (the
  2026-12-14 paid probe failed 7/7; release-2026-12-14/probe-8d1c585.txt).
- Every product added or put back goes into ``deploy/miner-model-ids.production.json``
  under ``venice`` and/or ``saygm`` with the id the site's own route sends (and under
  ``openrouter`` only where the catalogue has an OpenRouter route for it).
- ``PROBE_FAILED``: new routes that did not answer the paid probe (tools/probe_new_routes.py)
  with the model asked for; they are removed, and a product left with no route. Empty: the
  2026-12-29 run 2 (live keys, 20:3x-20:41Z) saw all 90 new routes answer 200 with the model
  asked for (run 1 used dead keys and tested nothing).

    PYTHONPATH=. python -m tools.catalog_2026_12_29 \\
        tests/fixtures/deploy/catalog.production-2026-12-23b.json \\
        tests/fixtures/deploy/miner-model-ids.production-2026-12-23b.json \\
        tests/fixtures/prices/venice_models_2026-12-29.json \\
        tests/fixtures/prices/saygm_models_2026-12-29.json \\
        tests/fixtures/deploy/catalog.production-2026-12-10a.json \\
        deploy/catalog.production.json deploy/miner-model-ids.production.json

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from fugal_gateway.contracts.money import LongContext, PriceRow
from tools.catalog_2026_12_13 import _row, above_cap, pico_ndollars, pico_usd, saygm_write_rates
from tools.catalog_2026_12_15_context import _saygm_long_context

FROM_VERSION = "production-2026-12-23b"
VERSION = "production-2026-12-29a"
READ = "2026-12-29"
LISTS_READ = "2026-12-29 19:57-20:00 UTC"
VENICE_FIXTURE = "tests/fixtures/prices/venice_models_2026-12-29.json"
SAYGM_FIXTURE = "tests/fixtures/prices/saygm_models_2026-12-29.json"
OFFICIAL_DIR = "an internal note, "
SOURCES_1207 = "an internal note, "

_ANT_PRICING = "https://platform.claude.com/docs/en/about-claude/pricing"
_ANT_MODELS = "https://platform.claude.com/docs/en/about-claude/models/overview"
_OA_PRICING = "https://developers.openai.com/api/docs/pricing"
_OA_MODEL = "https://developers.openai.com/api/docs/models/"
_ANT_READ = (
    f"read 2026-12-29T20:09Z ({OFFICIAL_DIR}anthropic-pricing-2026-12-29T2009Z.md; context "
    "from the models overview, anthropic-models-overview-2026-12-29T2010Z.md)"
)
_OA_READ = f"read 2026-12-29T20:09Z ({OFFICIAL_DIR}openai-pricing-2026-12-29T2009Z.md)"
_TOOLS_NOTE = (
    "Anthropic adds a hidden tool-use system prompt when tools are present; the bound is "
    "1024, as for the other Claude rows (the pricing page's largest Tool use figure, Claude "
    "Opus 4.7's 804 for any/tool, x 1.25, rounded up; the page read 2026-12-29 still lists "
    "804 as its largest)"
)

# --------------------------------------------------------------------------- official rows
# pid -> the maker's row: (tag, in, out, cached, write, write_1h, long_context, source).
# Dollars per million; long_context = (above_input_tokens, in, out, cached, write, write_1h).
LC = tuple[int, Any, Any, Any, Any, Any]
OFFICIAL: dict[str, tuple[str, Any, Any, Any, Any, Any, LC | None, str]] = {
    "anthropic/claude-fable-5": (
        "anthropic-pricing-2026-12-29",
        10,
        50,
        1,
        12.5,
        20,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    "anthropic/claude-fable-5.1": (
        "anthropic-pricing-2026-12-29",
        10,
        50,
        0.25,
        12.5,
        20,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    "anthropic/claude-opus-5.6": (
        "anthropic-pricing-2026-12-29",
        4,
        20,
        0.2,
        5,
        8,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    "anthropic/claude-sonnet-5.6": (
        "anthropic-pricing-2026-12-29",
        2,
        10,
        0.1,
        2.5,
        4,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    "anthropic/claude-opus-4.7": (
        "anthropic-pricing-2026-12-29",
        5,
        25,
        0.5,
        6.25,
        10,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    "anthropic/claude-opus-4.6": (
        "anthropic-pricing-2026-12-29",
        5,
        25,
        0.5,
        6.25,
        10,
        None,
        f"{_ANT_PRICING}, {_ANT_READ}",
    ),
    # OpenAI: the 30-minute write is the write rate (as the other GPT-6 rows); the 12-hour
    # write is not carried (no route bills one).
    "openai/gpt-6-astra": (
        "openai-pricing-2026-12-29-lc",
        10,
        50,
        1,
        12.5,
        None,
        (272_000, 20, 75, 2, 25, None),
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    "openai/gpt-6-sol": (
        "openai-pricing-2026-12-29-lc",
        2,
        10,
        0.2,
        2.5,
        None,
        (272_000, 4, 15, 0.4, 5, None),
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    "openai/gpt-6.3-astra": (
        "openai-pricing-2026-12-29-lc",
        8,
        40,
        0.4,
        10,
        None,
        (272_000, 16, 60, 0.8, 20, None),
        f"{_OA_PRICING} and {_OA_MODEL}gpt-6.3-astra, {_OA_READ}",
    ),
    "openai/gpt-5.2": (
        "openai-pricing-2026-12-29",
        1.75,
        14,
        0.175,
        None,
        None,
        None,
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    # No cached-input discount ("-" on the page): no cached rate stated.
    "openai/gpt-5.4-pro": (
        "openai-pricing-2026-12-29-lc",
        30,
        180,
        None,
        None,
        None,
        (272_000, 60, 270, None, None, None),
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    "openai/gpt-5.5-pro": (
        "openai-pricing-2026-12-29-lc",
        30,
        180,
        None,
        None,
        None,
        (272_000, 60, 270, None, None, None),
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    "openai/gpt-5.4-nano": (
        "openai-pricing-2026-12-29",
        0.2,
        1.25,
        0.02,
        None,
        None,
        None,
        f"{_OA_PRICING}, {_OA_READ}",
    ),
    "z-ai/glm-5.2": (
        "zai-pricing-2026-12-07",
        1.4,
        4.4,
        0.26,
        None,
        None,
        None,
        f"https://docs.z.ai/guides/overview/pricing, read 2026-12-07 19:00 UTC "
        f"({SOURCES_1207}official-china-labs-2026-12-07.md)",
    ),
    "z-ai/glm-4.7": (
        "zai-pricing-2026-12-07",
        0.6,
        2.2,
        0.11,
        None,
        None,
        None,
        f"https://docs.z.ai/guides/overview/pricing, read 2026-12-07 19:00 UTC "
        f"({SOURCES_1207}official-china-labs-2026-12-07.md)",
    ),
    # Alibaba publishes no cached rate for this model ("see the console"): none stated.
    "qwen/qwen3.8-2.4t-a95b": (
        "alibaba-pricing-2026-12-07",
        2,
        6,
        None,
        None,
        None,
        None,
        f"https://www.alibabacloud.com/help/en/model-studio/model-pricing (Singapore "
        f"International), read 2026-12-07 19:08 UTC "
        f"({SOURCES_1207}official-china-labs-2026-12-07.md)",
    ),
    "qwen/qwen3.6-35b-a3b": (
        "alibaba-pricing-2026-12-15",
        0.375,
        2.25,
        None,
        None,
        None,
        None,
        "the row of the product's E2EE copy qwen/qwen3.6-35b-a3b:e2ee (Alibaba Model Studio, "
        "read 2026-12-15, tests/fixtures/prices/alibaba_qwen3.6-35b-a3b_2026-12-15.json)",
    ),
    "moonshotai/kimi-k2.6": (
        "moonshot-pricing-2026-12-07",
        0.95,
        4,
        0.16,
        None,
        None,
        None,
        f"https://platform.kimi.ai/docs/pricing/chat, read 2026-12-07 18:56 UTC "
        f"({SOURCES_1207}official-china-labs-2026-12-07.md); Moonshot plans to retire the K2 "
        "series at the end of December 2026",
    ),
    # Tencent's list price; until 2026-12-31 it settles at 50% of it (a promo, not the cap).
    "tencent/hy4": (
        "tencent-pricing-2026-12-07",
        0.834,
        2.501,
        0.042,
        None,
        None,
        None,
        f"https://www.tencentcloud.com/document/product/1300/78937, read 2026-12-07 19:30 UTC "
        f"through a page-to-text reader, two reads agreeing ({SOURCES_1207}"
        "official-china-labs-2026-12-07.md)",
    ),
}
# Official rows already in the catalogue: from the 10a fixture's product (off sale since 14a),
# or moved out of ``official_rows`` (the router's cap) into the product.
OFFICIAL_FROM_10A = ("z-ai/glm-5.4", "minimax/minimax-m3.1-flash")
OFFICIAL_MOVED = ("meta/muse-ember", "xiaomi/mimo-v2.6-flash")

# --------------------------------------------------------------------------- the products
# pid -> (Venice id, SayGM id, what it is). Retail: OFFICIAL / OFFICIAL_FROM_10A /
# OFFICIAL_MOVED, else Venice's list (VENICE_LIST must then hold it).
NEW: dict[str, tuple[str | None, str | None, str]] = {
    "meta/muse-ember": (None, None, "Meta's Muse Ember"),
    "deepseek/deepseek-v4-flash": (
        "deepseek-v4-flash",
        None,
        "DeepSeek V4 Flash (deepseek-ai/DeepSeek-V4-Flash, the 0423 weights)",
    ),
    "anthropic/claude-fable-5": ("claude-fable-5", "claude-fable-5", "Claude Fable 5"),
    "anthropic/claude-fable-5.1": ("claude-fable-5-1", "claude-fable-5-1", "Claude Fable 5.1"),
    "anthropic/claude-opus-5.6": ("claude-opus-5-6", "claude-opus-5-6", "Claude Opus 5.6"),
    "anthropic/claude-sonnet-5.6": ("claude-sonnet-5-6", "claude-sonnet-5-6", "Claude Sonnet 5.6"),
    "anthropic/claude-opus-4.7": ("claude-opus-4-7", "claude-opus-4-7", "Claude Opus 4.7"),
    "anthropic/claude-opus-4.6": ("claude-opus-4-6", None, "Claude Opus 4.6"),
    "openai/gpt-6-astra": ("openai-gpt-6-astra", "gpt-6-astra", "GPT-6 Astra"),
    "openai/gpt-6-sol": ("openai-gpt-6-sol", "gpt-6-sol", "GPT-6 Sol"),
    "openai/gpt-6.3-astra": ("openai-gpt-63-astra", "gpt-6.3-astra", "GPT-6.3 Astra"),
    "openai/gpt-5.2": ("openai-gpt-52", None, "GPT-5.2"),
    "openai/gpt-5.4-pro": ("openai-gpt-54-pro", None, "GPT-5.4 Pro"),
    "openai/gpt-5.5-pro": ("openai-gpt-55-pro", None, "GPT-5.5 Pro"),
    "openai/gpt-5.4-nano": (None, "gpt-5.4-nano", "GPT-5.4 nano (OpenAI marks it deprecated)"),
    "z-ai/glm-5.4": ("z-ai-glm-5-4", "glm-5.4", "GLM-5.4"),
    "z-ai/glm-5.2": ("zai-org-glm-5-2", "glm-5.2", "GLM-5.2 (zai-org/GLM-5.2)"),
    "z-ai/glm-4.7": ("zai-org-glm-4.7", None, "GLM-4.7 (zai-org/GLM-4.7)"),
    "qwen/qwen3.8-2.4t-a95b": ("qwen-3-8-2-4t-a95b", None, "Qwen3.8 2.4T A95B"),
    "qwen/qwen3.6-35b-a3b": (None, "qwen3.6-35b-a3b", "Qwen3.6 35B A3B"),
    "moonshotai/kimi-k2.6": ("kimi-k2-6", None, "Kimi K2.6 (moonshotai/Kimi-K2.6)"),
    "minimax/minimax-m3.1-flash": ("minimax-m3-1-flash", None, "MiniMax M3.1 Flash"),
    "xiaomi/mimo-v2.6-flash": ("xiaomi-mimo-v2-6-flash", None, "Xiaomi MiMo V2.6 Flash"),
    "tencent/hy4": ("hy4", None, "Tencent Hy4 (tencent/Hy4)"),
    # Venice's list price is the ceiling (no first-hand official row, or Venice above it).
    "deepseek/deepseek-v4.1-flash-1214": (
        "deepseek-v4-1-flash-1214",
        "deepseek-v4.1-flash-1214",
        "DeepSeek V4.1 Flash 1214 (deepseek-ai/DeepSeek-V4.1-Flash-1214)",
    ),
    "deepseek/deepseek-v3.2": ("deepseek-v3.2", None, "DeepSeek V3.2"),
    "deepseek/deepseek-v4-pro-0813": ("deepseek-v4-pro-0813", None, "DeepSeek V4 Pro 0813"),
    "dealignai/deepseek-v4.1-flash-uncensored": (
        "deepseek-v4-1-flash-uncensored",
        None,
        "an uncensored copy of DeepSeek V4.1 Flash published by dealignai "
        "(dealignai/DeepSeek-V4.1-Flash-UNCENSORED-FP8, MIT)",
    ),
    "dealignai/deepseek-v4.1-flash-1017-uncensored": (
        "deepseek-v4-1-flash-1017-uncensored",
        None,
        "an uncensored copy of DeepSeek V4.1 Flash 1017 published by dealignai "
        "(dealignai/DeepSeek-V4.1-Flash-1017-UNCENSORED-FP8, MIT)",
    ),
    "dealignai/glm-5.3-flash-uncensored": (
        "glm-5-3-flash-uncensored",
        None,
        "an uncensored copy of GLM-5.3-Flash published by dealignai "
        "(dealignai/GLM-5.3-Flash-UNCENSORED-FP8, MIT)",
    ),
    "olafangensan/glm-4.7-flash-heretic": (
        "olafangensan-glm-4.7-flash-heretic",
        None,
        "a 'heretic' (refusals removed) copy of GLM-4.7-Flash published by Olafangensan "
        "(Olafangensan/GLM-4.7-Flash-heretic, MIT)",
    ),
    # Owner decision 2026-12-29 ("add the obliterated and unrestricted"): Venice's
    # unrestricted, obliterated and abliterated models, resold through Venice's API under
    # Venice's terms (as the obliterated DeepSeek of 12-23). Each named for what it is.
    "venice/venice-uncensored-1.2": (
        "venice-uncensored-1-2",
        None,
        "Venice Unrestricted 1.2, Venice's own uncensored model (Venice names "
        "cognitivecomputations/Dolphin-Mistral-24B-Venice-Edition; that repository was not "
        "readable on 2026-12-29, so its licence was not checked by us)",
    ),
    "venice/venice-uncensored-role-play": (
        "venice-uncensored-role-play",
        None,
        "Venice Role Play Unrestricted, an uncensored role-play model Venice hosts (Venice "
        "names dphnAI/24B-3.2-RP-K2-final, a gated repository; licence not checked by us)",
    ),
    "venice/qwen3.6-plus-unrestricted": (
        "qwen-3-6-plus",
        None,
        "Venice's 'Qwen 3.6 Plus Unrestricted': an unrestricted variant of Alibaba's Qwen3.6 "
        "Plus that Venice serves; Venice does not say whether it is other weights or a "
        "setting over Alibaba's model, so it is not sold as Qwen3.6 Plus",
    ),
    "abliteration/abliterated-model-large-v2": (
        "abliteration-abliterated-model-large-v2",
        None,
        "Abliterated Large V2, a model with refusals removed published by abliteration.ai "
        "(docs.abliteration.ai; no published licence or base model)",
    ),
    "abliteration/abliterated-model-large-flash": (
        "abliteration-abliterated-model-large-flash",
        None,
        "Abliterated Large Flash, a model with refusals removed published by abliteration.ai "
        "(docs.abliteration.ai; no published licence or base model)",
    ),
    "abliteration/abliterated-model-large-flash-v2": (
        "abliteration-abliterated-model-large-flash-v2",
        None,
        "Abliterated Large Flash v2, a model with refusals removed published by "
        "abliteration.ai (docs.abliteration.ai; no published licence or base model)",
    ),
    "z-ai/glm-5v-turbo": ("z-ai-glm-5v-turbo", None, "GLM-5V-Turbo"),
    "z-ai/glm-4.6": ("zai-org-glm-4.6", None, "GLM-4.6 (zai-org/GLM-4.6)"),
    "google/gemini-helium": ("gemini-helium", None, "Gemini Helium"),
    "google/gemini-3-flash-preview": ("gemini-3-flash-preview", None, "Gemini 3 Flash Preview"),
    "google/gemma-4-26b-a4b-it": ("google-gemma-4-26b-a4b-it", None, "Gemma 4 26B A4B it"),
    "google/gemma-4-31b-it": ("google-gemma-4-31b-it", None, "Gemma 4 31B it"),
    "google/gemma-3-27b-it": ("google-gemma-3-27b-it", None, "Gemma 3 27B it"),
    "qwen/qwen4-max": ("qwen-4-max", None, "Qwen4 Max"),
    "qwen/qwen3.8-max": ("qwen-3-8-max", None, "Qwen3.8 Max"),
    "qwen/qwen3.8-flash": ("qwen-3-8-flash", None, "Qwen3.8 Flash"),
    "qwen/qwen3.7-max": ("qwen-3-7-max", None, "Qwen3.7 Max"),
    "qwen/qwen3.7-plus": ("qwen-3-7-plus", None, "Qwen3.7 Plus"),
    "qwen/qwen3.6-27b": ("qwen3-6-27b", None, "Qwen3.6 27B (Qwen/Qwen3.6-27B-FP8)"),
    "qwen/qwen3.5-397b-a17b": ("qwen3-5-397b-a17b", None, "Qwen3.5 397B A17B"),
    "qwen/qwen3.5-35b-a3b": ("qwen3-5-35b-a3b", None, "Qwen3.5 35B A3B"),
    "qwen/qwen3-235b-a22b-instruct-2507": (
        "qwen3-235b-a22b-instruct-2507",
        None,
        "Qwen3 235B A22B Instruct 2507 (Qwen/Qwen3-235B-A22B-Instruct-2507-FP8)",
    ),
    "qwen/qwen3-next-80b-a3b-instruct": ("qwen3-next-80b", None, "Qwen3 Next 80B A3B Instruct"),
    "qwen/qwen3-vl-235b-a22b-instruct": ("qwen3-vl-235b-a22b", None, "Qwen3 VL 235B A22B Instruct"),
    "x-ai/grok-4.5": ("grok-4-5", None, "Grok 4.5"),
    "x-ai/grok-4.6": ("grok-4-6", None, "Grok 4.6"),
    "x-ai/grok-4.20": ("grok-4-20", None, "Grok 4.20"),
    "mistralai/mistral-5-flash": (
        "mistral-5-flash",
        None,
        "Mistral 5 Flash (Venice names mistralai/NemoChonk-Flash-422B-A24B-Preview)",
    ),
    "mistralai/mistral-5-nano": (
        "mistral-5-nano",
        None,
        "Mistral 5 Nano (Venice names mistralai/NemoChonk-Nano-95B-A7B-Preview)",
    ),
    "mistralai/mistral-small-3.2-24b-instruct-2506": (
        "mistral-small-3-2-24b-instruct",
        None,
        "Mistral Small 3.2 24B Instruct 2506",
    ),
    "openai/gpt-oss-120b": ("openai-gpt-oss-120b", None, "gpt-oss-120b (open weights)"),
    "moonshotai/kimi-k3.2-flash": ("kimi-k3-2-flash", None, "Kimi K3.2 Flash"),
    "thinkingmachines/inkling-2-mini": ("inkling-2-mini", None, "Inkling 2 Mini"),
    "bytedance/seed-2.1-turbo": ("seed-2-1-turbo", None, "Seed 2.1 Turbo (Dola-Seed-2.1)"),
    "aion-labs/aion-3.0": ("aion-labs-aion-3-0", None, "AionLabs Aion 3.0"),
    "aion-labs/aion-3.0-mini": ("aion-labs-aion-3-0-mini", None, "AionLabs Aion 3.0 Mini"),
    "aion-labs/aion-3.5": ("aion-labs-aion-3-5", None, "AionLabs Aion 3.5"),
    "aion-labs/aion-3.5-mini": ("aion-labs-aion-3-5-mini", None, "AionLabs Aion 3.5 Mini"),
    "meta-llama/llama-3.3-70b-instruct": ("llama-3.3-70b", None, "Llama 3.3 70B Instruct"),
    "meta/muse-glimmer-1.5": ("muse-glimmer-1-5", None, "Muse Glimmer 1.5 30B"),
    "minimax/minimax-m4": ("minimax-m4", None, "MiniMax M4"),
    "nvidia/nemotron-3.5-lightning-30b-a3b": (
        "nvidia-nemotron-3-5-lightning-30b-a3b",
        None,
        "NVIDIA Nemotron 3.5 Lightning 30B A3B",
    ),
    "nvidia/nemotron-3.5-super-vl-120b-a12b": (
        "nvidia-nemotron-3-5-super-vl-120b-a12b",
        None,
        "NVIDIA Nemotron 3.5 Super VL 120B A12B",
    ),
}
# Venice's list is the ceiling: pid -> why (the maker's official row where one was read and
# Venice is above it, else why there is none).
_NOAPI = "the maker sells no API for these weights (none found)"
VENICE_LIST: dict[str, str] = {
    "deepseek/deepseek-v4-flash": (
        "DeepSeek sells no API for these weights: its legacy deepseek-v4-flash id is served by "
        "V4.1 Flash 1017 (official-china-labs-2026-12-07.md)"
    ),
    "deepseek/deepseek-v4.1-flash-1214": (
        "no first-hand DeepSeek row for the 1214 revision (DeepSeek's deepseek-flash was "
        "V4.1 Flash 1017 when read on 2026-12-07)"
    ),
    "deepseek/deepseek-v3.2": "DeepSeek no longer sells V3.2 (its page, read 2026-12-07)",
    "deepseek/deepseek-v4-pro-0813": (
        "Venice is above DeepSeek's deepseek-v4-pro (peak $1.32 / $3.96, off-peak $0.66 / "
        "$1.98, read 2026-12-07) and SayGM does not carry it"
    ),
    "dealignai/deepseek-v4.1-flash-uncensored": _NOAPI,
    "dealignai/deepseek-v4.1-flash-1017-uncensored": _NOAPI,
    "dealignai/glm-5.3-flash-uncensored": _NOAPI,
    "olafangensan/glm-4.7-flash-heretic": _NOAPI,
    "venice/venice-uncensored-1.2": "Venice's own model: no maker sells it elsewhere",
    "venice/venice-uncensored-role-play": "only Venice serves it; no maker API found",
    "venice/qwen3.6-plus-unrestricted": (
        "Venice's unrestricted variant: Alibaba sells no such model, so it has no official price"
    ),
    "abliteration/abliterated-model-large-v2": _NOAPI,
    "abliteration/abliterated-model-large-flash": _NOAPI,
    "abliteration/abliterated-model-large-flash-v2": _NOAPI,
    "z-ai/glm-5v-turbo": "not on Z.ai's pricing page when read on 2026-12-07",
    "z-ai/glm-4.6": "not on Z.ai's pricing page when read on 2026-12-07",
    "google/gemini-helium": (
        "Venice is above Google's price ($1.50 input, Gemini API pricing page read "
        "2026-12-29T20:15Z) and SayGM's Gemini routes are blocked"
    ),
    "google/gemini-3-flash-preview": (
        "Venice is above Google's price ($0.50 input, Gemini API pricing page read "
        "2026-12-29T20:15Z) and SayGM does not list it"
    ),
    "google/gemma-4-26b-a4b-it": (
        "Venice's cached rate is above Vertex AI's Gemma 4 26B row ($0.15 / $0.60, cached "
        "$0.015, read 2026-12-07) and SayGM lists it only as a TEE copy"
    ),
    "google/gemma-4-31b-it": "Google sells no paid API for it (free tier only, 2026-12-07)",
    "google/gemma-3-27b-it": _NOAPI,
    "qwen/qwen4-max": (
        "Venice is above Alibaba's row ($1.50 / $4.50, read 2026-12-07) and SayGM does not carry it"
    ),
    "qwen/qwen3.8-max": (
        "Venice is above Alibaba's qwen3.8-max row ($2 / $6, read 2026-12-07) and SayGM does "
        "not carry it"
    ),
    "qwen/qwen3.8-flash": (
        "Venice is above Alibaba's row ($0.15 / $0.47, read 2026-12-07) and SayGM does not carry it"
    ),
    "qwen/qwen3.7-max": "not on Alibaba's pricing page when read on 2026-12-07",
    "qwen/qwen3.7-plus": (
        "Venice is above Alibaba's row ($0.40 / $1.60 up to 256K, read 2026-12-07) and SayGM "
        "does not carry it"
    ),
    "qwen/qwen3.6-27b": "not on Alibaba's pricing page when read on 2026-12-07",
    "qwen/qwen3.5-397b-a17b": (
        "Venice is above Alibaba's row ($0.60 / $3.60, read 2026-12-07) and SayGM does not carry it"
    ),
    "qwen/qwen3.5-35b-a3b": "not on Alibaba's pricing page when read on 2026-12-07",
    "qwen/qwen3-235b-a22b-instruct-2507": "not on Alibaba's pricing page when read on 2026-12-07",
    "qwen/qwen3-next-80b-a3b-instruct": "not on Alibaba's pricing page when read on 2026-12-07",
    "qwen/qwen3-vl-235b-a22b-instruct": "not on Alibaba's pricing page when read on 2026-12-07",
    "x-ai/grok-4.5": (
        "Venice is above xAI's row ($2 / $6, cached $0.30, read 2026-12-07) and SayGM does not "
        "carry it"
    ),
    "x-ai/grok-4.6": (
        "Venice is above xAI's row ($2 / $6, cached $0.50, read 2026-12-07) and SayGM does not "
        "carry it"
    ),
    "x-ai/grok-4.20": (
        "Venice is above xAI's row ($1.25 / $2.50, cached $0.20, read 2026-12-07) and SayGM "
        "does not carry it"
    ),
    "mistralai/mistral-5-flash": "not on Mistral's pricing page when read on 2026-12-07",
    "mistralai/mistral-5-nano": "not on Mistral's pricing page when read on 2026-12-07",
    "mistralai/mistral-small-3.2-24b-instruct-2506": (
        "not on Mistral's pricing page when read on 2026-12-07 (Mistral Small 4 is)"
    ),
    "openai/gpt-oss-120b": "OpenAI does not host it (2026-12-07)",
    "moonshotai/kimi-k3.2-flash": "not on Moonshot's pricing page when read on 2026-12-07",
    "thinkingmachines/inkling-2-mini": (
        "Venice's cached rate is above Thinking Machines' Tinker sampling price ($0.15 / "
        "$0.50, cached $0.015, read 2026-12-07; not on its serverless API) and SayGM does not "
        "carry it"
    ),
    "bytedance/seed-2.1-turbo": (
        "Venice is above BytePlus's dola-seed-2-1-turbo-260628 row ($0.50 / $2.50, read "
        "2026-12-07) and SayGM does not carry it"
    ),
    "aion-labs/aion-3.0": "no AionLabs price was read for this step",
    "aion-labs/aion-3.0-mini": "no AionLabs price was read for this step",
    "aion-labs/aion-3.5": "no AionLabs price was read for this step",
    "aion-labs/aion-3.5-mini": "no AionLabs price was read for this step",
    "meta-llama/llama-3.3-70b-instruct": "Meta sells no API for it (2026-12-07)",
    "meta/muse-glimmer-1.5": "Meta sells no API for Muse Glimmer (2026-12-07)",
    "minimax/minimax-m4": (
        "Venice is above MiniMax's row ($0.80 / $3.10, cached $0.05, read 2026-12-07) and "
        "SayGM does not carry it"
    ),
    "nvidia/nemotron-3.5-lightning-30b-a3b": "NVIDIA sells no paid per-token API (2026-12-07)",
    "nvidia/nemotron-3.5-super-vl-120b-a12b": "NVIDIA sells no paid per-token API (2026-12-07)",
}
# Plain OpenRouter routes (cost reported; max_price = retail): the two router-menu products.
OPENROUTER = ("meta/muse-ember", "deepseek/deepseek-v4-flash")
OPENROUTER_FIXTURES = {
    "meta/muse-ember": "tests/fixtures/prices/openrouter_endpoints_muse-ember_2026-12-29.json",
    "deepseek/deepseek-v4-flash": (
        "tests/fixtures/prices/openrouter_endpoints_deepseek-v4-flash_2026-12-29.json"
    ),
}
# Router-menu ids whose exception goes: they are products now.
EXCEPTIONS_GONE = (
    "deepseek/deepseek-v4-flash",
    "openai/gpt-oss-120b",
    "qwen/qwen4-max",
    "google/gemma-4-31b-it",
)

# Existing products: a supplier that now lists the model (again), at or below retail.
NEW_ROUTES_EXISTING: dict[tuple[str, str], str] = {
    ("saygm", "anthropic/claude-haiku-5.5"): "claude-haiku-5-5",
    ("saygm", "anthropic/claude-sonnet-5.5"): "claude-sonnet-5-5",
    ("saygm", "anthropic/claude-fable-5.2"): "claude-fable-5-2",
}

# Maker figures for the context block: pid -> (window, max output, input limit, source,
# read, note). Products not here get null figures with the supplier lists' served window.
_ANT_CTX = (1_000_000, 128_000, None, _ANT_MODELS, READ, "1M is the default window; max output "
            "is the synchronous Messages API's")  # fmt: skip
_OA6 = (1_050_000, 128_000, 922_000)
_ZAI = "https://docs.z.ai/guides/llm/"
MAKER_CONTEXT: dict[str, tuple[int, int, int | None, str, str, str | None]] = {
    "anthropic/claude-fable-5": _ANT_CTX,
    "anthropic/claude-fable-5.1": _ANT_CTX,
    "anthropic/claude-opus-5.6": _ANT_CTX,
    "anthropic/claude-sonnet-5.6": _ANT_CTX,
    "anthropic/claude-opus-4.7": _ANT_CTX,
    "anthropic/claude-opus-4.6": _ANT_CTX,
    "openai/gpt-6.3-astra": (*_OA6, f"{_OA_MODEL}gpt-6.3-astra", READ, None),
    "openai/gpt-6-astra": (
        *_OA6,
        f"{_OA_MODEL}gpt-6-astra",
        "2026-12-07",
        f"figures as quoted in {SOURCES_1207}official-us-labs-2026-12-07.md",
    ),
    "openai/gpt-6-sol": (
        *_OA6,
        f"{_OA_MODEL}gpt-6-sol",
        "2026-12-07",
        f"figures as quoted in {SOURCES_1207}official-us-labs-2026-12-07.md",
    ),
    "openai/gpt-5.5-pro": (
        1_050_000,
        128_000,
        None,
        f"{_OA_MODEL}gpt-5.5-pro",
        "2026-12-07",
        f"figures as quoted in {SOURCES_1207}official-us-labs-2026-12-07.md; OpenAI serves it "
        "on its Responses API only",
    ),
    "openai/gpt-5.4-nano": (
        400_000,
        128_000,
        272_000,
        f"{_OA_MODEL}gpt-5.4-nano",
        "2026-12-07",
        f"figures as quoted in {SOURCES_1207}official-us-labs-2026-12-07.md; OpenAI marks the "
        "model deprecated",
    ),
    "z-ai/glm-5.4": (1_000_000, 128_000, None, f"{_ZAI}glm-5.4", "2026-12-07", None),
    "z-ai/glm-5.2": (1_000_000, 128_000, None, f"{_ZAI}glm-5.2", "2026-12-07", None),
    "xiaomi/mimo-v2.6-flash": (
        1_000_000,
        128_000,
        None,
        "https://mimo.mi.com/models/en-US/mimo-v2.6-flash",
        "2026-12-07",
        None,
    ),
    "qwen/qwen3.6-35b-a3b": (
        262_144,
        65_536,
        260_096,
        "https://www.alibabacloud.com/help/en/model-studio/qwen3-6-35b-a3b",
        "2026-12-15",
        "the figures of the product's E2EE copy (Model Studio's API figures)",
    ),
}  # fmt: skip

# --------------------------------------------------------------------------- not sold
# Existing products a supplier lists above their retail on some rate: no route, retail kept.
ABOVE_RETAIL: dict[tuple[str, str], str] = {
    ("venice", "gemini-4-carbon"): "google/gemini-4-carbon",
    ("venice", "gemini-4-neon"): "google/gemini-4-neon",
    ("venice", "gemini-4-hydrogen"): "google/gemini-4-hydrogen",
    ("venice", "gemini-3-8-flash"): "google/gemini-3.8-flash",
    ("venice", "gemini-3-5-flash-lite"): "google/gemini-3.5-flash-lite",
    ("venice", "gemini-3-1-pro-preview"): "google/gemini-3.1-pro-preview",
    ("venice", "z-ai-glm-5-3"): "z-ai/glm-5.3",
    ("venice", "kimi-k3"): "moonshotai/kimi-k3",
    ("venice", "grok-4-3"): "x-ai/grok-4.3",
    ("venice", "grok-4-7"): "x-ai/grok-4.7",
}

_TEE = (
    "a TEE ('-tee', confidential) listing: the rule skips -tee duplicates, and SayGM names no "
    "source repository to match its weights"
)
_GEMINI = (
    "blocked: SayGM's api_shapes lack chat.completions (generateContent only); the gateway's "
    "saygm supplier and the miner relay speak /v1/chat/completions only (the 2026-12-14 "
    "probe failed 7/7)"
)
_NONTEXT = "not a text model (image, audio or video output)"
_FAST = "a faster, dearer serving mode of a model already listed: skipped as a duplicate"
_PROMODE = (
    "Venice's 'pro' reasoning mode of a model already listed ('the same underlying model ... "
    "served with reasoning.mode set to pro'), not an OpenAI model with its own price"
)
_E2EE = "an end-to-end encrypted variant not already in the catalogue: skipped"
SKIP: dict[tuple[str, str], str] = {
    **{
        ("saygm", m): _NONTEXT
        for m in (
            "gemini-3-pro-image",
            "gemini-3.1-flash-image",
            "gemini-3.1-flash-lite-image",
            "gemini-nano-banana-2.1",
            "gemini-nano-banana-3",
            "gemini-3.8-flash-lite-tts",
            "gemini-3.8-flash-tts",
            "google/veo-3.1-fast",
            "minimax/h3",
        )
    },
    **{
        ("saygm", m): _GEMINI
        for m in (
            "gemini-3.1-flash-lite",
            "gemini-3.1-pro-preview",
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.8-flash",
            "gemini-4-carbon",
            "gemini-4-hydrogen",
            "gemini-4-neon",
        )
    },
    **{
        ("saygm", m): _TEE
        for m in (
            "deepseek-v4.1-flash-1214-tee",
            "deepseek-v4.1-flash-1214-uncensored-tee",
            "ergo-1.0-tee",
            "gemma-4-26b-a4b-it-tee",
            "gemma-4-31b-heretic-tee",
            "gemma-4-31b-turbo-tee",
            "glm-5.1-tee",
            "glm-5.2-tee",
            "glm-5.3-flash-tee",
            "glm-5.3-flash-uncensored-tee",
            "qwen3.5-27b-tee",
            "qwen3.6-27b-tee",
            "qwen3.8-27b-tee",
            "qwen3.8-27b-uncensored-tee",
        )
    },
    ("saygm", "gpt-5.5-pro"): "api_shapes lack chat.completions (responses only)",
    ("saygm", "deepseek-v4-flash-0731"): (
        "an old snapshot: DeepSeek retired V4 Flash 0731 on 2026-09-10 (and it is not the "
        "router menu's deepseek-v4-flash weights)"
    ),
    ("saygm", "deepseek-v4.1-flash"): (
        "revision unclear (not -1017 or -1214); DeepSeek sells no API under this id and Venice "
        "does not list it, so no price ceiling can be set"
    ),
    (
        "saygm",
        "gpt-oss-20b",
    ): "no official price (OpenAI does not host it) and Venice does not sell it",
    ("venice", "gemini-4-argon"): (
        "deprecated: Google routes it to Gemini 4 Carbon since 2026-12-15 (the owner left it out)"
    ),
    ("venice", "gemini-3-5-flash"): "deprecated: Google routes it to Gemini 3.6 Flash",
    ("venice", "gemini-3-7-flash"): "deprecated: Google routes it to Gemini 3.8 Flash",
    ("venice", "gemini-3-6-flash"): (
        "Google doubles its price on 2027-01-01 ($0.75 -> $1.50 input); a ceiling at Venice's "
        "list read today would sell below cost within days if Venice follows: add after the rise"
    ),
    ("venice", "claude-opus-4-5"): "Venice marks it deprecated",
    ("venice", "openai-gpt-53-codex"): "Venice marks it deprecated",
    ("venice", "openai-gpt-4o-2024-11-20"): "Venice marks it deprecated",
    ("venice", "qwen-3-8-27b"): "Venice marks it beta",
    ("venice", "qwen3-6-35b-a3b"): "Venice marks it beta (the product is sold through SayGM)",
    ("venice", "grok-4-20-multi-agent"): "xAI calls it beta and Venice lists no tool use",
    **{
        ("venice", m): _E2EE
        for m in (
            "e2ee-gemma-4-26b-a4b-uncensored-p",
            "e2ee-glm-5-3-p",
            "e2ee-kimi-k3-1-pro-p",
            "e2ee-qwen-2-5-7b-p",
            "e2ee-qwen3-vl-30b-a3b-p",
            "e2ee-deepseek-v4-1-flash-1017-abliterated",
        )
    },
    **{
        ("venice", m): _FAST
        for m in (
            "claude-opus-5-fast",
            "claude-opus-5-5-fast",
            "kimi-k3-1-pro-highspeed",
            "kimi-k3-fast-api",
            "openai-gpt-61-sol-ultrafast",
            "deepseek-v4-1-flash-1017-ultrafast",
            "deepseek-v4-flash-0731-fast",
        )
    },
    **{
        ("venice", m): _PROMODE
        for m in (
            "openai-gpt-56-luna-pro",
            "openai-gpt-56-terra-pro",
            "openai-gpt-56-sol-pro",
            "openai-gpt-6-astra-pro",
            "openai-gpt-62-astra-pro",
            "openai-gpt-62-sol-pro",
        )
    },
    ("venice", "deepseek-v4-flash-0731"): (
        "an old snapshot: DeepSeek retired V4 Flash 0731 on 2026-09-10"
    ),
    ("venice", "obliteratus-kimi-k3-1-pro"): (
        "held (owner, 2026-12-29): its licence (Lysios Community Model License v1.0) grants no "
        "commercial use; off until Lysios and Venice give permission. If added, cap it at the "
        "highest Venice list observed, $2 / $10, cached $0.20 (Venice swung $1 / $5 <-> $2 / $10)"
    ),
    ("venice", "muse-wonder"): (
        "held: the router menu names it with Meta's official row ($4 / $20); a product at "
        "Venice's list ($5 / $25) would raise the router's cap for it above Meta's price"
    ),
    ("venice", "muse-spark-open"): (
        "held: its licence (Muse Model License, a gated repository) was not readable"
    ),
    **{
        ("venice", m): (
            "held: third-party weights Venice hosts with no published licence "
            "(docs.abliteration.ai): the 12-23 licence rule"
        )
        for m in ("arlen-1",)
    },
    ("venice", "qwen3-coder-480b-a35b-instruct-turbo"): (
        "unsure: the repository Venice names (Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo) is "
        "not public, so the weights cannot be identified"
    ),
    ("venice", "llama-3.2-3b"): (
        "unsure: Venice names the base (not instruct) repository meta-llama/Llama-3.2-3B"
    ),
}

# Routes the paid probe did not see answer with the model asked for: removed (route id ->
# what the probe printed). Empty: run 2 of 2026-12-29 (today's keys) saw all 90 new routes
# answer 200 with the model asked for; run 1 (dead keys, 401 on every call) tested nothing
# (an internal note).
PROBE_FAILED: dict[str, str] = {}

NOTE = (
    f"2026-12-29 ({VERSION}, tools/catalog_2026_12_29.py; owner decisions 2026-12-29): "
    "meta/muse-ember back on sale through OpenRouter at its official row (moved out of "
    "official_rows); deepseek/deepseek-v4-flash added at Venice's list price (Venice and "
    "OpenRouter routes); and a full sync of every text model live on SayGM and Venice (lists "
    f"read {LISTS_READ}, saved as {VENICE_FIXTURE} and {SAYGM_FIXTURE}): each listed model is "
    "an existing route, a new route, above an existing product's retail (retail kept), or "
    "skipped with its reason (the tool's SKIP). Retail is the maker's official row where one "
    "was read first-hand and a supplier is at or below it; otherwise Venice's list price (row "
    "venice-list-2026-12-29, labelled 'Venice list price'). No route is above retail. Each "
    "new route had one paid probe (tools/probe_new_routes.py) on 2026-12-29: all 90 answered "
    "with the model asked for. Owner decision 2026-12-29: Venice's unrestricted, obliterated "
    "and abliterated models are sold too (Venice's API, Venice's terms), named for what they "
    "are; the obliterated Kimi K3.1 Pro stays held (its licence grants no commercial use)."
)


# --------------------------------------------------------------------------- rows


def _lc(t: LC | None) -> LongContext | None:
    if t is None:
        return None
    above, i, o, c, w, w1 = t
    p = lambda v: None if v is None else pico_usd(v)  # noqa: E731
    return LongContext(
        above_input_tokens=above,
        rates=PriceRow(
            in_pico=p(i), out_pico=p(o), cached_in_pico=p(c), cache_write_pico=p(w),
            cache_write_1h_pico=p(w1),
        ),
    )  # fmt: skip


def official_row(pid: str) -> PriceRow:
    tag, i, o, c, w, w1, lc, _ = OFFICIAL[pid]
    p = lambda v: None if v is None else pico_usd(v)  # noqa: E731
    return _row(f"retail/{pid}/{tag}", p(i), p(o), p(c), p(w), p(w1), _lc(lc))


def _usd(block: Mapping[str, Any], key: str) -> int | None:
    v = block.get(key)
    return None if v is None else pico_usd(v["usd"])


def venice_row(row_id: str, spec: Mapping[str, Any]) -> PriceRow:
    """Venice's list for one model, every rate it publishes (its ``extended`` tier as the
    long-context rates)."""
    pr = spec["pricing"]
    extra = set(pr) - {
        "input",
        "output",
        "cache_input",
        "cache_write",
        "cache_write_1h",
        "extended",
    }
    if extra:
        raise SystemExit(f"{row_id}: Venice publishes rates this step does not carry: {extra}")
    lc = None
    ext = pr.get("extended")
    if ext:
        lc = LongContext(
            above_input_tokens=int(ext["context_token_threshold"]),
            rates=PriceRow(
                in_pico=_usd(ext, "input"),
                out_pico=_usd(ext, "output"),
                cached_in_pico=_usd(ext, "cache_input"),
                cache_write_pico=_usd(ext, "cache_write"),
                cache_write_1h_pico=_usd(ext, "cache_write_1h"),
            ),
        )
    return _row(
        row_id,
        _usd(pr, "input"),
        _usd(pr, "output"),
        _usd(pr, "cache_input"),
        _usd(pr, "cache_write"),
        _usd(pr, "cache_write_1h"),
        lc,
    )


def saygm_row(row_id: str, dims: Mapping[str, Any], *, long_context: bool = True) -> PriceRow:
    g = lambda k: None if dims.get(k) is None else pico_ndollars(dims[k])  # noqa: E731
    write, write_1h = saygm_write_rates(dims)
    return _row(
        row_id,
        g("input_per_mtok_ndollars"),
        g("output_per_mtok_ndollars"),
        g("cache_read_per_mtok_ndollars"),
        write,
        write_1h,
        _saygm_long_context(dims) if long_context else None,
    )


# --------------------------------------------------------------------------- routes


def _without_low_lc_write(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """``spec`` without a long-context cache write priced below the long-context input
    (Qwen 3.6 Plus Unrestricted: $0.39 vs $1.25), which a product without automatic caching
    may not carry and a refreshed row would not keep: a write is then costed and capped at
    the long-context input rate (above Venice's price: the safe side)."""
    ext = (spec.get("pricing") or {}).get("extended") or {}
    write, inp = ext.get("cache_write"), ext.get("input")
    if not write or not inp or float(write["usd"]) >= float(inp["usd"]):
        return spec
    out = json.loads(json.dumps(spec))
    out["pricing"]["extended"].pop("cache_write", None)
    out["pricing"]["extended"].pop("cache_write_1h", None)
    return out


def venice_route(pid: str, mid: str, model: Mapping[str, Any]) -> dict[str, Any]:
    spec = _without_low_lc_write(model["model_spec"])
    privacy = spec["privacy"]
    if privacy not in ("private", "anonymized"):
        raise SystemExit(f"venice {mid}: unknown privacy {privacy!r}")
    r: dict[str, Any] = {
        "route_id": f"venice:{pid}",
        "supplier_id": "venice",
        "class": "aggregator",
        "product_id": pid,
        "upstream_model": mid,
        "cost_source": "priced",
        "price": price_row_to_json(venice_row(f"est/venice/{pid}/models-{READ}", spec)),
    }
    if privacy == "private":
        r["zdr_endpoints"] = True
    return r


def saygm_route(pid: str, mid: str, model: Mapping[str, Any], cap: PriceRow) -> dict[str, Any]:
    floor = saygm_row(f"est/saygm/{pid}/floor-{READ}", model["pricing"]["dimensions"])
    r: dict[str, Any] = {
        "route_id": f"saygm:{pid}",
        "supplier_id": "saygm",
        "class": "marketplace",
        "product_id": pid,
        "upstream_model": mid,
        "cost_source": "reported",
        "price": price_row_to_json(floor),
    }
    ceiling = (model.get("price_range") or {}).get("route_ceiling")
    if ceiling is not None:
        shown = saygm_row(
            f"shown/saygm/{pid}/route-ceiling-{READ}", ceiling["dimensions"], long_context=False
        )
        if above_cap(shown, cap) is None:  # else shown at the floor (the bill is capped anyway)
            r["shown_price"] = price_row_to_json(shown)
    return r


def openrouter_route(pid: str) -> dict[str, Any]:
    return {
        "route_id": f"openrouter:{pid}",
        "supplier_id": "openrouter",
        "class": "aggregator",
        "product_id": pid,
        "upstream_model": pid,
        "cost_source": "reported",
    }


# --------------------------------------------------------------------------- products


def check_venice(pid: str, mid: str, model: Mapping[str, Any]) -> None:
    spec = model["model_spec"]
    caps = spec["capabilities"]
    bad = [
        text
        for flag, text in (
            (model.get("type") not in (None, "text"), "not a text model"),
            (spec.get("offline"), "offline"),
            (spec.get("betaModel"), "beta"),
            ("deprecation" in spec, "deprecated"),
            (caps.get("supportsE2EE"), "end-to-end encrypted"),
        )
        if flag
    ]
    if bad:
        raise SystemExit(f"{pid}: Venice's {mid} is {bad}")


def check_saygm(pid: str, mid: str, model: Mapping[str, Any]) -> None:
    bad = [
        text
        for flag, text in (
            ("chat.completions" not in model.get("api_shapes", ()), "not chat.completions"),
            (model.get("available") is not True, "not available"),
            (model.get("coming_soon"), "coming soon"),
            (model.get("confidential"), "a TEE listing"),
            (model["architecture"]["output_modalities"] != ["text"], "not text output"),
        )
        if flag
    ]
    if bad:
        raise SystemExit(f"{pid}: SayGM's {mid} is {bad}")


def _retail(
    pid: str,
    vmodel: Mapping[str, Any] | None,
    before10a: Mapping[str, Any],
    official_rows: Mapping[str, Any],
) -> tuple[PriceRow, str]:
    """(retail row, where it comes from)."""
    if pid in OFFICIAL:
        return official_row(pid), "official"
    if pid in OFFICIAL_FROM_10A:
        return price_row_from_json(before10a[pid]["retail"], where=pid), "official"
    if pid in OFFICIAL_MOVED:
        return price_row_from_json(official_rows[pid]["retail"], where=pid), "official"
    assert pid in VENICE_LIST, pid
    assert vmodel is not None, pid
    if pid in VENICE_HIGH:
        i, o, c, tag = VENICE_HIGH[pid]
        return _row(f"retail/{pid}/{tag}", pico_usd(i), pico_usd(o), pico_usd(c)), "venice-list"
    row = venice_row(
        f"retail/{pid}/venice-list-{READ}", _without_low_lc_write(vmodel["model_spec"])
    )
    return row, "venice-list"


# A ceiling above today's Venice list, for a model whose Venice price swings: the highest
# Venice list observed (pid -> in, out, cached USD per 1M, row tag). VENICE_LIST says why.
# Empty since the owner dropped the obliterated Kimi copy (2026-12-29); it would be
#   "obliteratus/kimi-k3.1-pro-obliterated": ("2", "10", "0.2", "venice-list-high-2026-12-17")
VENICE_HIGH: dict[str, tuple[str, str, str, str]] = {}


def _maker(pid: str) -> str:
    return pid.split("/", 1)[0]


def product(
    pid: str,
    retail: PriceRow,
    kind: str,
    vmodel: Mapping[str, Any] | None,
    smodel: Mapping[str, Any] | None,
    before10a: Mapping[str, Any],
    official_rows: Mapping[str, Any],
    openrouter: Mapping[str, Any] | None,
) -> dict[str, Any]:
    vid, sid, what = NEW[pid]
    tools: list[bool] = []
    served: list[tuple[int, str]] = []
    outs: list[int] = []
    if vmodel is not None:
        spec = vmodel["model_spec"]
        tools.append(spec["capabilities"].get("supportsFunctionCalling") is True)
        served.append(
            (int(spec["availableContextTokens"]), f"Venice's {vid} availableContextTokens")
        )
        outs.append(int(spec["maxCompletionTokens"]))
    if smodel is not None:
        tools.append(smodel["capabilities"].get("tools") is True)
        top = smodel.get("top_provider") or {}
        ctx = smodel.get("context_length") or top.get("context_length")
        if ctx:
            served.append((int(ctx), f"SayGM's {sid} context_length"))
        if top.get("max_completion_tokens"):
            outs.append(int(top["max_completion_tokens"]))
    if openrouter is not None:
        eps = openrouter["data"]["endpoints"]
        tools.append(True)
        served.append(
            (
                min(int(e["context_length"]) for e in eps),
                f"OpenRouter's {pid} endpoints' smallest context_length",
            )
        )
        outs.append(min(int(e["max_completion_tokens"]) for e in eps))
    lists = []
    if vmodel is not None:
        lists.append(f"Venice's public list ({VENICE_FIXTURE})")
    if smodel is not None:
        lists.append(f"SayGM's public list ({SAYGM_FIXTURE})")
    if openrouter is not None:
        lists.append(f"OpenRouter's public endpoint list ({OPENROUTER_FIXTURES[pid]})")
    where = " and ".join(lists) + f", read {LISTS_READ}"
    if kind == "venice-list":
        price_note = (
            f"Retail is the Venice list price read {LISTS_READ} ({VENICE_FIXTURE}), not a "
            f"maker's official price: {VENICE_LIST[pid]}"
        )
    elif pid in OFFICIAL:
        price_note = f"Retail is the maker's official row: {OFFICIAL[pid][7]}"
    elif pid in OFFICIAL_FROM_10A:
        price_note = (
            "Retail is the maker's official row of the product's earlier listing "
            "(production-2026-12-10a, read first-hand 2026-12-07)"
        )
    else:
        price_note = (
            "Retail is the maker's official row that sat in official_rows (the router's cap) "
            f"until this step: {official_rows[pid]['source']}"
        )
    precision = ""
    if vmodel is not None:
        q = vmodel["model_spec"]["capabilities"].get("quantization")
        if q and q != "not-available":
            precision = f"; Venice lists its copy as {q}"
    note = (
        f"{what}{precision}. Sold through "
        + ", ".join(
            x
            for x, on in (("Venice", vid), ("SayGM", sid), ("OpenRouter", pid in OPENROUTER))
            if on
        )
        + f" ({where}). {price_note}"
    )
    window = out_max = inp = None
    source = read = mnote = None
    if pid in MAKER_CONTEXT:
        window, out_max, inp, source, read, mnote = MAKER_CONTEXT[pid]
    elif vmodel is not None and vmodel["model_spec"].get("modelSource"):
        source = vmodel["model_spec"]["modelSource"]
    context: dict[str, Any] = {"window_tokens": window, "max_output_tokens": out_max}
    if inp is not None:
        context["input_limit_tokens"] = inp
    if source:
        context["source"] = source
    context["read"] = read or READ
    least = min(served) if served else None
    sendable = inp if inp is not None else window
    if least is not None and (sendable is None or least[0] < sendable):
        context["served_window_tokens"] = least[0]
        context["served_note"] = (
            f"{where}: " + "; ".join(f"{t} {n:,}" for n, t in served) + " (the smallest is the "
            "product's served window)"
        )
    if window is None or out_max is None:
        context["missing"] = (
            "the maker's context window and maximum output were not read for this step "
            "(2026-12-29 sync); the supplier lists' figures are the served window and the "
            "product's max_output_tokens"
        )
    context["note"] = note if mnote is None else f"{mnote}. {note}"
    p: dict[str, Any] = {"id": pid, "kind": "model", "retail": price_row_to_json(retail)}
    if kind == "official":
        mode = {"anthropic": "explicit", "openai": "automatic", "z-ai": "automatic",
                "moonshotai": "automatic"}.get(_maker(pid))  # fmt: skip
        if pid == "meta/muse-ember" or _maker(pid) in ("qwen", "minimax", "tencent", "xiaomi"):
            mode = None  # no caching claimed, as for these makers' other rows
        if mode:
            p["prompt_caching"] = mode
    p["caps"] = ["stream", "tools"] if tools and all(tools) else ["stream"]
    limits = outs + ([out_max] if out_max else [])
    if limits:
        p["max_output_tokens"] = min(limits)
    if pid == "meta/muse-ember":  # the 10a product's prompt cap: its long-context tier
        p["max_input_tokens"] = before10a[pid]["max_input_tokens"]
    if _maker(pid) == "anthropic":
        p["tools_allowance_tokens"] = 1024
        p["tools_allowance_note"] = _TOOLS_NOTE
    else:
        p["tools_allowance_tokens"] = 0
    p["context"] = context
    return p


# --------------------------------------------------------------------------- the step


def step(
    doc: dict[str, Any],
    venice: Iterable[Mapping[str, Any]],
    saygm: Iterable[Mapping[str, Any]],
    before10a: Mapping[str, Any],
    openrouter: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """``doc`` (production-2026-12-23b) as production-2026-12-29a."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    out = json.loads(json.dumps(doc))
    vby = {str(m["id"]): m for m in venice}
    sby = {str(m["id"]): m for m in saygm}
    p10 = {p["id"]: p for p in before10a["products"]}
    official_rows = {o["model"]: o for o in out["official_rows"]}
    have = {p["id"]: p for p in out["products"]}
    routed = {(r["supplier_id"], r["upstream_model"]) for r in out["routes"]}
    assert set(VENICE_LIST) <= set(NEW), sorted(set(VENICE_LIST) - set(NEW))

    # Every listed model is accounted for exactly once.
    claimed: dict[tuple[str, str], str] = {}

    def claim(key: tuple[str, str], what: str) -> None:
        assert key not in claimed, (key, claimed[key], what)
        claimed[key] = what

    for key in routed:
        if key[0] in ("venice", "saygm"):
            claim(key, "existing route")
    for pid, (vid, sid, _) in NEW.items():
        if vid:
            claim(("venice", vid), pid)
        if sid:
            claim(("saygm", sid), pid)
    for (sup, pid), mid in NEW_ROUTES_EXISTING.items():
        claim((sup, mid), pid)
    for key in ABOVE_RETAIL:
        claim(key, "above retail")
    for key in SKIP:
        claim(key, "skipped")
    listed = {("venice", m) for m in vby} | {("saygm", m) for m in sby}
    unclaimed = sorted(listed - set(claimed))
    assert not unclaimed, f"listed but not decided: {unclaimed}"
    gone = sorted(k for k in set(claimed) - listed if claimed[k] != "existing route")
    assert not gone, f"decided but not listed: {gone}"

    # Existing products above which a supplier lists them: proven, not assumed.
    for (sup, mid), pid in ABOVE_RETAIL.items():
        cap = price_row_from_json(have[pid]["retail"], where=pid)
        row = venice_row("x", vby[mid]["model_spec"]) if sup == "venice" else None
        assert row is not None and above_cap(row, cap), (pid, mid)

    new_products: list[dict[str, Any]] = []
    new_routes: list[dict[str, Any]] = []
    for pid, (vid, sid, _) in NEW.items():
        assert pid not in have, pid
        vmodel = vby[vid] if vid else None
        smodel = sby[sid] if sid else None
        if vmodel is not None:
            check_venice(pid, vid, vmodel)
        if smodel is not None:
            check_saygm(pid, sid, smodel)
        retail, kind = _retail(pid, vmodel, p10, official_rows)
        routes = []
        if vmodel is not None:
            r = venice_route(pid, vid, vmodel)
            above = above_cap(price_row_from_json(r["price"], where=pid), retail)
            assert above is None, (pid, "venice", above)
            routes.append(r)
        if smodel is not None:
            r = saygm_route(pid, sid, smodel, retail)
            above = above_cap(price_row_from_json(r["price"], where=pid), retail)
            assert above is None, (pid, "saygm", above)
            routes.append(r)
        if pid in OPENROUTER:
            routes.append(openrouter_route(pid))
        routes = [r for r in routes if r["route_id"] not in PROBE_FAILED]
        if not routes:
            continue  # nothing answered: not put on sale
        orl = openrouter.get(pid) if pid in OPENROUTER else None
        new_products.append(product(pid, retail, kind, vmodel, smodel, p10, official_rows, orl))
        new_routes += routes
    for (sup, pid), mid in NEW_ROUTES_EXISTING.items():
        assert sup == "saygm", sup
        smodel = sby[mid]
        check_saygm(pid, mid, smodel)
        cap = price_row_from_json(have[pid]["retail"], where=pid)
        r = saygm_route(pid, mid, smodel, cap)
        above = above_cap(price_row_from_json(r["price"], where=pid), cap)
        assert above is None, (pid, above)
        assert not any(x["route_id"] == r["route_id"] for x in out["routes"]), r["route_id"]
        if r["route_id"] not in PROBE_FAILED:
            new_routes.append(r)
    assert set(PROBE_FAILED) <= {r["route_id"] for r in new_routes} | {
        f"{s}:{p}" for p in NEW for s in ("venice", "saygm", "openrouter")
    } | {f"{s}:{p}" for (s, p) in NEW_ROUTES_EXISTING}, PROBE_FAILED

    sold = {p["id"] for p in new_products}
    out["products"] += new_products
    out["routes"] += new_routes
    out["official_rows"] = [o for o in out["official_rows"] if o["model"] not in sold]
    for pid in OFFICIAL_MOVED:
        assert pid in official_rows, pid
    for mid in EXCEPTIONS_GONE:
        if mid in sold:
            del out["official_exceptions"][mid]
    out["version"] = VERSION
    out["note"] = out["note"] + " " + NOTE
    return out


def model_ids_step(ids: dict[str, Any], doc: Mapping[str, Any]) -> dict[str, Any]:
    """The miner model-id file with every product added here (and every new route of an
    existing product) under the supplier whose route the catalogue has, with the id that
    route sends; ``openrouter`` only where the catalogue has a plain OpenRouter route."""
    out = json.loads(json.dumps(ids))
    added = {p for p in NEW}
    for r in doc["routes"]:
        pid, sup = r["product_id"], r["supplier_id"]
        if pid in added or (sup, pid) in NEW_ROUTES_EXISTING:
            if sup not in ("venice", "saygm", "openrouter"):
                continue
            assert pid not in out[sup], (sup, pid)
            out[sup][pid] = r["upstream_model"]
    return out


def main(argv: list[str]) -> None:
    cat, ids, venice, saygm, fixture10a, out_cat, out_ids = argv
    root = pathlib.Path(__file__).resolve().parents[1]
    openrouter = {
        pid: json.loads((root / path).read_text()) for pid, path in OPENROUTER_FIXTURES.items()
    }
    doc = step(
        json.loads(pathlib.Path(cat).read_text()),
        json.loads(pathlib.Path(venice).read_text())["data"],
        json.loads(pathlib.Path(saygm).read_text())["data"],
        json.loads(pathlib.Path(fixture10a).read_text()),
        openrouter,
    )
    pathlib.Path(out_cat).write_text(json.dumps(doc, indent=1) + "\n")
    new_ids = model_ids_step(json.loads(pathlib.Path(ids).read_text()), doc)
    pathlib.Path(out_ids).write_text(json.dumps(new_ids, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
