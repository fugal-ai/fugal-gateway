"""The 2026-12-15 context-window catalogue step (15d): every product on sale gets a ``context``
block, its maker's published context window and maximum output, with the page and the date
they were read (owner-approved requirement, 2026-12-15); and prompt caps below the maker's
limit are lifted where billing allows (below).

For each product:

- a named model in ``DATA`` gets ``context`` = {``window_tokens`` (input and output
  together), ``max_output_tokens``, ``input_limit_tokens`` where the maker states a maximum
  input apart from the window, ``source``, ``read``}; a figure the maker does not publish is
  null with a ``missing`` reason, never guessed;
- a product id with a suffix (``<base>:e2ee`` from the E2EE step, or any later
  ``<base>:<tag>`` copy of the same model) gets its base model's block, with a note saying
  so, plus ``served_window_tokens`` where its suppliers serve less than that window
  (``SERVED``: Venice's E2EE Qwen models and its MiniMax M3), so the feed shows what a
  customer can send;
- ``fugal/auto`` gets null figures: the router picks a model per request, so the window is
  the picked model's.

A product with no entry here stops the step (a new product needs its own decision). The
figures were read from each maker's own model page on ``READ`` (OpenAI, Anthropic, Google,
xAI, DeepSeek, Z.ai, Moonshot, Qwen, MiniMax, Amazon); resellers and OpenRouter were not
used. The block is information for the public feed (``GET /v1/prices``,
``board.context_object``); the gateway enforces the product's own ``max_input_tokens`` and
``max_output_tokens``.

Chain: it is the last 2026-12-15 step (15a Grok, 15b E2EE, 15c ZDR, then this), and is
rebased and regenerated last. It reads any of ``FROM_VERSIONS`` and writes ``VERSION``.

Prompt caps (owner approval 2026-12-15): a product whose ``max_input_tokens`` sits below its
maker's input limit has it raised to that limit, where every route bills the maker's
long-context tier correctly (``lift_caps``); otherwise the cap is kept and the note says why.

    PYTHONPATH=. python -m tools.catalog_2026_12_15_context <catalog.json> \\
        tests/fixtures/prices/saygm_models_2026-12-13_subset.json \\
        tests/fixtures/prices/openrouter_models_2026-12-15_long_context_subset.json \\
        tests/fixtures/zdr/openrouter_endpoints_zdr_2026-12-15_closed.json <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json, with_extras
from fugal_gateway.contracts.money import PICO_PER_USD, LongContext, PriceRow
from fugal_gateway.contracts.types import OPT_IN_ZDR_SUPPLIER_ID as OPENROUTER_ZDR
from fugal_gateway.suppliers.zdr_watch import provider_slug
from tools.catalog_2026_12_13 import above_cap, pico_ndollars

READ = "2026-12-15"
FROM_VERSIONS = (
    "production-2026-12-14b",  # main when this step was written
    "production-2026-12-15a",  # Grok (PR #53)
    "production-2026-12-15b",  # E2EE
    "production-2026-12-15c",  # ZDR: the input of the final regeneration
)
VERSION = "production-2026-12-15d"
AUTO = "fugal/auto"
AUTO_MISSING = (
    "fugal/auto is the router: each request is answered by the model it picks, so the "
    "window and the output limit are that model's (see its row)"
)

_OA = "https://developers.openai.com/api/docs/models/"
_ANT = "https://platform.claude.com/docs/en/about-claude/models/overview"
_GOOG = "https://aistudio.google.com/docs/models/"
_XAI = "https://docs.grok.com/developers/models/"
_GEMINI4_NOTE = (
    "Google gives one unified input and output limit (1,048,576) and a default synchronous "
    "max output of 65,536 (up to 1,048,576 with long decode)"
)
_OA_INPUT_NOTE = (
    "the page states no maximum input apart from the window; 272K input tokens is a price "
    "threshold (dearer rates above it), not a limit"
)
_ANT_NOTE = (
    "1M is the default window (no beta header); max output is the synchronous Messages API's"
)


def _fig(window: int | None, out: int | None, source: str, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"window_tokens": window, "max_output_tokens": out, "source": source}
    d.update(extra)
    return d


def _openai_6(model: str) -> dict[str, Any]:
    # "1,050,000 context window ... 128,000 max output tokens ... Maximum input tokens: 922,000"
    return _fig(1_050_000, 128_000, _OA + model, input_limit_tokens=922_000)


# product id -> the maker's figures (read ``READ``). Keys: window_tokens, max_output_tokens,
# source, and optionally input_limit_tokens, missing (why a figure is null), note.
DATA: dict[str, dict[str, Any]] = {
    # OpenAI: developers.openai.com/api/docs/models/<model>
    "openai/gpt-6-luna": _openai_6("gpt-6-luna"),
    "openai/gpt-6.1-terra": _openai_6("gpt-6.1-terra"),
    "openai/gpt-6.1-sol": _openai_6("gpt-6.1-sol"),
    "openai/gpt-6.2-sol": _openai_6("gpt-6.2-sol"),
    "openai/gpt-6.2-astra": _openai_6("gpt-6.2-astra"),
    "openai/gpt-5.6-sol": _openai_6("gpt-5.6-sol"),
    "openai/gpt-5.6-terra": _openai_6("gpt-5.6-terra"),
    "openai/gpt-5.6-luna": _openai_6("gpt-5.6-luna"),
    "openai/gpt-5.5": _fig(1_050_000, 128_000, _OA + "gpt-5.5", note=_OA_INPUT_NOTE),
    "openai/gpt-5.4": _fig(1_050_000, 128_000, _OA + "gpt-5.4", note=_OA_INPUT_NOTE),
    "openai/gpt-5.4-mini": _fig(400_000, 128_000, _OA + "gpt-5.4-mini", input_limit_tokens=272_000),
    "openai/gpt-4o-mini": _fig(128_000, 16_384, _OA + "gpt-4o-mini"),
    # Anthropic: the models overview's "All models" table ("Max output: Synchronous
    # Messages API limit"); 1M is the default, no beta header (context-windows page).
    "anthropic/claude-haiku-5.5": _fig(
        1_000_000,
        128_000,
        _ANT,
        note=_ANT_NOTE + "; prompts over 100,000 tokens cost more",
    ),
    "anthropic/claude-sonnet-5.5": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-opus-5.5": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-fable-5.2": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-opus-5": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-sonnet-5": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-opus-4.8": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-sonnet-4.6": _fig(1_000_000, 128_000, _ANT, note=_ANT_NOTE),
    "anthropic/claude-haiku-4.5": _fig(200_000, 64_000, _ANT),
    # Google: aistudio.google.com/docs/models/<model> (ai.google.dev redirects there)
    "google/gemini-3.5-flash-lite": _fig(1_048_576, 65_536, _GOOG + "gemini-3.5-flash-lite"),
    "google/gemini-3.8-flash": _fig(1_048_576, 65_536, _GOOG + "gemini-3.8-flash"),
    "google/gemini-3.1-flash-lite": _fig(1_048_576, 65_536, _GOOG + "gemini-3.1-flash-lite"),
    "google/gemini-3.1-pro-preview": _fig(1_048_576, 65_536, _GOOG + "gemini-3.1-pro-preview"),
    "google/gemini-4-hydrogen": _fig(
        1_048_576, 65_536, _GOOG + "gemini-4-hydrogen", note=_GEMINI4_NOTE
    ),
    "google/gemini-4-neon": _fig(1_048_576, 65_536, _GOOG + "gemini-4-neon", note=_GEMINI4_NOTE),
    "google/gemini-4-carbon": _fig(
        1_048_576, 65_536, _GOOG + "gemini-4-carbon", note=_GEMINI4_NOTE
    ),
    # DeepSeek: the 1017 snapshot's own card. DeepSeek's API pricing page lists
    # deepseek-flash at 1M / 384K, but that endpoint now serves V4.1-Flash-1214, not 1017.
    "deepseek/deepseek-v4.1-flash-1017": _fig(
        1_000_000,
        None,
        "https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash-1017",
        missing=(
            "DeepSeek states no maximum output for the 1017 snapshot: its card gives only a "
            "recommended max_tokens of '>= 256K'; the API pricing page's 384K is for "
            "deepseek-flash, which now serves V4.1-Flash-1214 "
            "(https://api-docs.deepseek.com/quick_start/pricing)"
        ),
        note=(
            "the card's 'context_window | 1M tokens' (recommended sampling parameters), "
            "read as 1,000,000"
        ),
    ),
    # Z.ai: docs.z.ai ("1M" and "128K" read as 1,000,000 and 128,000, as written)
    "z-ai/glm-5.3": _fig(1_000_000, 128_000, "https://docs.z.ai/guides/llm/glm-5.3"),
    "z-ai/glm-5.3-flash": _fig(1_000_000, 128_000, "https://docs.z.ai/guides/llm/glm-5.3-flash"),
    # Moonshot: platform.kimi.ai quickstarts ("max_completion_tokens defaults to 131072 and
    # can be set up to 1048576"; the K3 card on Hugging Face: "Context Length 1048576")
    "moonshotai/kimi-k3.1-pro": _fig(
        1_048_576,
        1_048_576,
        "https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md",
        note=(
            "the page says a '1-million-token context window' and max_completion_tokens up "
            "to 1048576 (default 131072); K3.1 Pro is a post-trained Kimi K3, whose card "
            "gives Context Length 1048576"
        ),
    ),
    "moonshotai/kimi-k3": _fig(
        1_048_576,
        1_048_576,
        "https://platform.kimi.ai/docs/guide/kimi-k3-quickstart.md",
        note=(
            "max_completion_tokens defaults to 131072; Context Length 1048576 on the "
            "Hugging Face card"
        ),
    ),
    # Qwen: Alibaba Cloud Model Studio (the API figures)
    "qwen/qwen4-35b-a3b": _fig(
        1_000_000,
        128_000,
        "https://www.alibabacloud.com/help/en/model-studio/qwen4-35b-a3b",
        note=(
            "max output 128K without thinking, 256K with thinking; max input 991K (983K "
            "thinking); input and output cannot both reach their maximum in one request"
        ),
    ),
    "qwen/qwen3.8-27b": _fig(
        1_000_000,
        131_072,
        "https://www.alibabacloud.com/help/en/model-studio/qwen3-8-27b",
        input_limit_tokens=991_808,
        note=(
            "Model Studio's API figures; the open-weights card gives 262,144 natively, "
            "extensible to 1,000,000"
        ),
    ),
    # Not a product of its own: the base of qwen/qwen3.6-35b-a3b:e2ee (step 15b).
    "qwen/qwen3.6-35b-a3b": _fig(
        262_144,
        65_536,
        "https://www.alibabacloud.com/help/en/model-studio/qwen3-6-35b-a3b",
        input_limit_tokens=260_096,
        note="Model Studio's API figures (258,048 input in thinking mode)",
    ),
    # MiniMax
    "minimax/minimax-m3": _fig(
        1_000_000,
        None,
        "https://platform.minimax.io/docs/guides/text-generation",
        missing=(
            "MiniMax states no maximum output for MiniMax-M3 (checked its text-generation "
            "and models guides, the Anthropic-API reference, the model page, the launch "
            "blog and the Hugging Face card)"
        ),
        note=(
            "the model page: 'up to 1M tokens context window with a guaranteed minimum of "
            "512K tokens'"
        ),
    ),
    # Amazon: the Bedrock model card
    "amazon/ergo-1.0": _fig(
        1_000_000,
        131_072,
        "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-amazon-ergo-1-0.md",
        note="'Context window: 1M tokens' read as 1,000,000",
    ),
    # xAI: docs.grok.com (docs.x.ai redirects there). Products of step 15a (PR #53).
    "x-ai/grok-4.7": _fig(
        500_000,
        None,
        _XAI + "grok-4.7",
        missing=(
            "xAI states no maximum output for grok-4.7 ('No text output limit', "
            "https://docs.grok.com/developers/grok-4-7)"
        ),
        note="prompts of 200,000 tokens or more are billed at xAI's higher rate",
    ),
    "x-ai/grok-4.3": _fig(
        1_000_000,
        None,
        _XAI + "grok-4.3",
        missing=(
            "xAI states no maximum output for grok-4.3 on its model page or release notes "
            "(a general best-practices page gives only a 128,000 default when unset)"
        ),
    ),
}


_VENICE_E2EE = (
    "Venice's public model list, read 2026-12-15 (saved as "
    "tests/fixtures/prices/venice_models_e2ee_2026-12-15.json): {model} availableContextTokens "
    "{tokens:,}, below the maker's window; it is the product's only route"
)

# product id -> the most context every route of it serves, where that is below the maker's
# window (the E2EE products of step 15b, each served only by one Venice e2ee-* model).
# deepseek/deepseek-v4.1-flash-1017:e2ee and z-ai/glm-5.3-flash:e2ee serve 1,000,000: no
# entry.
SERVED: dict[str, tuple[int, str]] = {
    "qwen/qwen3.8-27b:e2ee": (
        262_144,
        _VENICE_E2EE.format(model="e2ee-qwen3-8-27b", tokens=262_144),
    ),
    "qwen/qwen3.6-35b-a3b:e2ee": (
        32_000,
        _VENICE_E2EE.format(model="e2ee-qwen3-6-35b-a3b", tokens=32_000),
    ),
    "minimax/minimax-m3": (
        524_288,
        "Venice's public model list, read 2026-12-13 (saved as "
        "tests/fixtures/prices/venice_models_2026-12-13_subset.json): minimax-m3-preview "
        "availableContextTokens 524,288, below the maker's window; it is the product's only "
        "route",
    ),
}


def context_for(pid: str, kind: str) -> dict[str, Any]:
    """The ``context`` block of one product. Raises KeyError for a product without data."""
    if kind == "auto":
        return {
            "window_tokens": None,
            "max_output_tokens": None,
            "read": READ,
            "missing": AUTO_MISSING,
        }
    if pid in DATA:
        d = dict(DATA[pid])
    else:
        base = pid.split(":", 1)[0]
        if base == pid or base not in DATA:
            raise KeyError(pid)
        d = dict(DATA[base])
        same = f"the same model as {base}: its maker's figures"
        d["note"] = f"{same}; {d['note']}" if d.get("note") else same
    out: dict[str, Any] = {
        "window_tokens": d["window_tokens"],
        "max_output_tokens": d["max_output_tokens"],
    }
    if d.get("input_limit_tokens") is not None:
        out["input_limit_tokens"] = d["input_limit_tokens"]
    out["source"] = d["source"]
    out["read"] = READ
    if pid in SERVED:
        out["served_window_tokens"], out["served_note"] = SERVED[pid]
    if d.get("missing"):
        out["missing"] = d["missing"]
    if d.get("note"):
        out["note"] = d["note"]
    return out


SAYGM_READ = "2026-12-13"  # the SayGM list the 13a step built its rows from


def _saygm_long_context(dims: Mapping[str, Any]) -> LongContext | None:
    """SayGM's published long-context rates for one model, or None."""
    if dims.get("long_context_threshold_tokens") is None:
        return None
    g = lambda k: None if dims.get(k) is None else pico_ndollars(dims[k])  # noqa: E731
    write = g("long_context_cache_write_5m_per_mtok_ndollars")
    if write is None:
        write = g("long_context_cache_write_per_mtok_ndollars")
    return LongContext(
        above_input_tokens=int(dims["long_context_threshold_tokens"]),
        rates=PriceRow(
            in_pico=g("long_context_input_per_mtok_ndollars"),
            out_pico=g("long_context_output_per_mtok_ndollars"),
            cached_in_pico=g("long_context_cache_read_per_mtok_ndollars"),
            cache_write_pico=write,
            cache_write_1h_pico=g("long_context_cache_write_1h_per_mtok_ndollars"),
        ),
    )


def _openrouter_ok(listing: Mapping[str, Any] | None, retail: PriceRow, want: int) -> str | None:
    """Why OpenRouter's public listing of a model does not carry the maker's long-context
    price at or below the official row, or None when it does: its base rates at or below
    retail's, one override starting at or below retail's threshold priced at or below
    retail's long-context rates, and a context length of at least ``want``."""
    if listing is None:
        return "no OpenRouter listing saved"
    lc = retail.long_context
    assert lc is not None
    pr = listing["pricing"]
    usd = lambda v: int(Decimal(str(v)) * PICO_PER_USD)  # noqa: E731 (USD per token)
    base = (usd(pr["prompt"]), usd(pr["completion"]), usd(pr.get("input_cache_read", pr["prompt"])))
    if any(
        a > b
        for a, b in zip(base, (retail.in_pico, retail.out_pico, retail.cached_rate), strict=True)
    ):
        return "OpenRouter's base rates are above the official row"
    over = pr.get("overrides") or []
    if len(over) != 1 or int(over[0]["min_prompt_tokens"]) > lc.above_input_tokens + 1:
        return "OpenRouter lists no single long-context override at the official threshold"
    o = over[0]
    got = (usd(o["prompt"]), usd(o["completion"]), usd(o.get("input_cache_read", o["prompt"])))
    official = (lc.rates.in_pico, lc.rates.out_pico, lc.rates.cached_rate)
    if any(a > b for a, b in zip(got, official, strict=True)):
        return "OpenRouter's long-context rates are above the official long-context row"
    if int(listing.get("context_length") or 0) < want:
        return f"OpenRouter serves {listing.get('context_length')} tokens, below {want}"
    return None


def lift_caps(
    out: dict[str, Any],
    saygm: Iterable[Mapping[str, Any]],
    openrouter: Iterable[Mapping[str, Any]],
    zdr_endpoints: Iterable[Mapping[str, Any]] = (),
) -> tuple[dict[str, int], dict[str, str]]:
    """Raise each prompt cap below the maker's limit to that limit, where every route of the
    product is billed at the maker's long-context tier correctly (owner approval
    2026-12-15). In place on ``out``; returns (lifted: product -> new cap, kept: product ->
    why not).

    Billing above the official long-context threshold is right on a route when:

    - a route with a price row (a priced route's cost, or a reported route's estimate and
      cost check) carries the long-context tier at the same threshold, at or below the
      official row on every rate at every size (``above_cap``); a priced route's cost and a
      miner's earning are then at the tier (``money.price_for_size``). A SayGM row without
      the tier gets it from SayGM's own list (read ``SAYGM_READ``, the 13a step's source);
    - a reported route without a row (OpenRouter) is billed at what OpenRouter reports, so
      its public listing must price the tier at or below the official row (``_openrouter_ok``);
      an ``openrouter-zdr`` route (step 15c) is served only by its allow-listed
      zero-retention endpoints, so EACH of them must (OpenRouter's zero-retention list,
      read 2026-12-15T19:39Z, the 15c step's input);
    - the bill caps at the official row at the request's size (``billing.pricing.
      official_price``, ``PriceRow.for_input``), and a miner's row is retail less its
      discount on every rate, the tier included (``PriceRow.discounted``): true for all.

    The new cap is the maker's input limit (its stated maximum input, else its window)."""
    sby = {m["id"]: m for m in saygm}
    oby = {m["id"]: m for m in openrouter}
    zdr = list(zdr_endpoints)
    lifted: dict[str, int] = {}
    kept: dict[str, str] = {}
    for p in out["products"]:
        cap = p.get("max_input_tokens")
        ctx = p.get("context") or {}
        maker = ctx.get("input_limit_tokens") or ctx.get("window_tokens")
        if cap is None or maker is None or cap >= maker:
            continue
        pid = p["id"]
        retail = price_row_from_json(p["retail"], where=pid)
        lc = retail.long_context
        assert lc is not None  # the loader requires it with a cap
        why = None
        new_rows: dict[int, dict[str, Any]] = {}
        for i, r in enumerate(out["routes"]):
            if r["product_id"] != pid or why is not None:
                continue
            if "price" not in r:
                if r["supplier_id"] == "openrouter":
                    bad = _openrouter_ok(oby.get(r["upstream_model"]), retail, maker)
                elif r["supplier_id"] == OPENROUTER_ZDR:
                    # Served only by the allow-listed zero-retention endpoints: each of them.
                    eps = [
                        e
                        for e in zdr
                        if e["model_id"] == r["upstream_model"]
                        and provider_slug(e.get("tag")) in r.get("zdr_providers", ())
                    ]
                    bad = None if eps else "no zero-retention endpoint saved"
                    for e in eps:
                        if bad is None and (got := _openrouter_ok(e, retail, maker)):
                            bad = f"endpoint {e.get('tag')}: {got}"
                else:
                    bad = "no price row"
                if bad:
                    why = f"{r['route_id']}: {bad}"
                continue
            row = price_row_from_json(r["price"], where=r["route_id"])
            if row.long_context is None and r["supplier_id"] == "saygm":
                listed = sby.get(r["upstream_model"])
                extra = _saygm_long_context(listed["pricing"]["dimensions"]) if listed else None
                if extra is not None:
                    row = with_extras(
                        dataclasses.replace(row, row_id=row.row_id + "-long-context"),
                        long_context=extra,
                    )
                    new_rows[i] = price_row_to_json(row)
            if row.long_context is None:
                why = f"{r['route_id']}'s price row has no long-context tier"
            elif row.long_context.above_input_tokens != lc.above_input_tokens:
                why = f"{r['route_id']}'s long-context threshold is not the official one"
            elif (above := above_cap(row, retail)) is not None:
                why = f"{r['route_id']} is above the official row on {above}"
        if why is not None:
            kept[pid] = why
            continue
        for i, row_json in new_rows.items():
            out["routes"][i]["price"] = row_json
        p["max_input_tokens"] = maker
        lifted[pid] = maker
    return lifted, kept


def step(
    doc: dict[str, Any],
    saygm: Iterable[Mapping[str, Any]] = (),
    openrouter: Iterable[Mapping[str, Any]] = (),
    zdr_endpoints: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """``doc`` (any of ``FROM_VERSIONS``) as ``VERSION``: every product with its context,
    and the prompt caps lifted where billing allows (``lift_caps``; ``saygm``: SayGM's list
    of ``SAYGM_READ``, ``openrouter``: OpenRouter's public listing of ``READ``)."""
    assert doc["version"] in FROM_VERSIONS, doc["version"]
    out = json.loads(json.dumps(doc))
    unknown = []
    nulls = []
    for p in out["products"]:
        p.pop("context", None)
        try:
            p["context"] = context_for(p["id"], p["kind"])
        except KeyError:
            unknown.append(p["id"])
            continue
        if p["kind"] != "auto" and "missing" in p["context"]:
            nulls.append(p["id"])
    if unknown:
        raise SystemExit(
            "no context data for: " + ", ".join(unknown) + " (add each to DATA from its "
            "maker's own page, or a null with a missing reason)"
        )
    lifted, kept = lift_caps(out, saygm, openrouter, zdr_endpoints)
    out["version"] = VERSION
    out["note"] = (
        str(out.get("note", ""))
        + f" {READ} ({VERSION}, tools/catalog_2026_12_15_context.py, owner-approved "
        "requirement 2026-12-15): every product carries its maker's published context "
        "window and maximum output (context: window_tokens, max_output_tokens, "
        "input_limit_tokens where stated, source page, read date), shown in GET /v1/prices. "
        "No figure published by the maker, so null with a reason: "
        + (", ".join(nulls) if nulls else "none")
        + ". Prompt caps raised to the maker's input limit (owner approval 2026-12-15), "
        "where every route bills the maker's long-context tier at or below the official "
        "row: "
        + (", ".join(f"{k} {v}" for k, v in lifted.items()) or "none")
        + f" (SayGM rows given the long-context tier of SayGM's {SAYGM_READ} list; "
        "OpenRouter's public listing and zero-retention endpoint list read 2026-12-15). "
        "Kept: " + ("; ".join(f"{k} ({v})" for k, v in kept.items()) or "none") + "."
    )
    return out


def main(argv: list[str]) -> None:
    if len(argv) != 5:
        raise SystemExit(__doc__)
    src, saygm_path, openrouter_path, zdr_path, dst = (pathlib.Path(a) for a in argv)
    saygm = json.loads(saygm_path.read_text())
    openrouter = json.loads(openrouter_path.read_text())["data"]
    zdr = json.loads(zdr_path.read_text())["data"]
    out = step(
        json.loads(src.read_text()),
        saygm.get("data", saygm) if isinstance(saygm, dict) else saygm,
        openrouter,
        zdr,
    )
    dst.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {dst} ({out['version']})")


if __name__ == "__main__":
    main(sys.argv[1:])
