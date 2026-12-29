"""The 2026-12-30 catalogue step: production-2026-12-29a -> production-2026-12-30a.

The 16-model check (owner, 2026-12-29): the 29a step skipped SayGM's 14
``-tee`` listings ("the rule skips -tee duplicates") and two Venice listings it was unsure of.
Each was checked again: is it a model the catalogue does not already sell, and does it pass
the catalogue rules (exact model, a first-hand price ceiling, a licence that allows resale)?

Candidates (``NEW``), each a model no route sold before, on SayGM's confidential (TEE)
listing, the only place it is sold, under the maker's official row read first-hand today.
Added: ``qwen/qwen3.5-27b`` (its route answered the live probe). Held: ``z-ai/glm-5.1``
(``PROBE_FAILED``: SayGM answered 503 for it; add it after a probe passes).

- ``z-ai/glm-5.1``: GLM-5.1 (zai-org/GLM-5.1, MIT), SayGM ``glm-5.1-tee``. Z.ai's pricing
  page lists GLM-5.1 at $1.4 in / $4.4 out / $0.26 cached.
- ``qwen/qwen3.5-27b``: Qwen3.5-27B (Qwen/Qwen3.5-27B, Apache-2.0), SayGM
  ``qwen3.5-27b-tee``. Alibaba Cloud Model Studio's International (Singapore) row: $0.3 in /
  $2.4 out for 0 < input <= 256K, the region the catalogue's other Qwen rows use; no cache
  rate is published for it, so none is claimed.

Not added (``NOT_ADDED``), with the reason; the step refuses to run if a listing is missing.

Miner model ids: the two products under ``saygm``, and SayGM's seven Gemini text models under
``saygm_gemini`` (relay image 4, SayGM's generateContent API), each mapped to the catalogue's
Gemini product of the same model (Google's model, SayGM's id). ``google/gemini-3.6-flash`` is
not a product (29a held it), so SayGM's ``gemini-3.6-flash`` is not mapped.

    PYTHONPATH=. python -m tools.catalog_2026_12_30 \\
        tests/fixtures/deploy/catalog.production-2026-12-29a.json \\
        tests/fixtures/deploy/miner-model-ids.production-2026-12-29a.json \\
        tests/fixtures/prices/saygm_models_2026-12-29b.json \\
        deploy/catalog.production.json deploy/miner-model-ids.production.json

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from typing import Any

from fugal_gateway.catalog.prices import price_row_to_json
from fugal_gateway.contracts.money import PriceRow
from tools.catalog_2026_12_13 import _row, above_cap, pico_usd
from tools.catalog_2026_12_29 import saygm_route

FROM_VERSION = "production-2026-12-29a"
VERSION = "production-2026-12-30a"
SAYGM_FIXTURE = "tests/fixtures/prices/saygm_models_2026-12-29b.json"
LIST_READ = "2026-12-29 ~21:57 UTC"
EVIDENCE = "an internal note, "

# pid -> (SayGM id, what it is, (row tag, in, out, cached USD per 1M), price source,
#         prompt caching claimed)
NEW: dict[str, tuple[str, str, tuple[str, str, str, str | None], str, str | None]] = {
    "z-ai/glm-5.1": (
        "glm-5.1-tee",
        "GLM-5.1 (zai-org/GLM-5.1, MIT licence)",
        ("zai-pricing-2026-12-29", "1.4", "4.4", "0.26"),
        "https://docs.z.ai/guides/overview/pricing.md, read 2026-12-29T22:07Z: "
        '"GLM-5.1 | $1.4 | $0.26 | Limited-time Free | $4.4" (the same row read '
        "2026-12-07, an internal note, "
        "official-china-labs-2026-12-07.md)",
        "automatic",
    ),
    "qwen/qwen3.5-27b": (
        "qwen3.5-27b-tee",
        "Qwen3.5-27B (Qwen/Qwen3.5-27B, Apache-2.0 licence)",
        ("alibaba-pricing-2026-12-29", "0.3", "2.4", None),
        "https://www.alibabacloud.com/help/en/model-studio/model-pricing (Singapore / "
        'International), read 2026-12-29T22:08Z: "qwen3.5-27b | International | '
        '0<Token<=256K | $0.3 | $2.4 | $2.4"; no cache rate published for it',
        None,
    ),
}

# New products whose route did not answer the live probe with the model asked for: left out
# (pid -> what the probe saw). Re-run the probe and empty this to add one.
PROBE_FAILED: dict[str, str] = {
    "z-ai/glm-5.1": (
        "SayGM answered 503 upstream_unavailable for glm-5.1-tee twice, a minute apart "
        f"(2026-12-29 ~22:45Z, {EVIDENCE}results-newroutes.jsonl)"
    ),
}

_DUP = "the same model is already sold (route {route}): skipped as a -tee duplicate"
_WEIGHTS = (
    "a modified copy (refusals removed or another variant) whose source weights SayGM does not "
    "name, so the exact model cannot be identified (the 29a rule: such a copy is other weights "
    "and needs its publisher's id)"
)
NOT_ADDED: dict[tuple[str, str], str] = {
    ("saygm", "deepseek-v4.1-flash-1214-tee"): _DUP.format(
        route="saygm:deepseek/deepseek-v4.1-flash-1214"
    ),
    ("saygm", "ergo-1.0-tee"): _DUP.format(route="saygm:amazon/ergo-1.0"),
    ("saygm", "gemma-4-26b-a4b-it-tee"): _DUP.format(route="venice:google/gemma-4-26b-a4b-it"),
    ("saygm", "glm-5.2-tee"): _DUP.format(route="saygm:z-ai/glm-5.2"),
    ("saygm", "glm-5.3-flash-tee"): _DUP.format(route="saygm:z-ai/glm-5.3-flash"),
    ("saygm", "qwen3.6-27b-tee"): _DUP.format(route="venice:qwen/qwen3.6-27b"),
    ("saygm", "qwen3.8-27b-tee"): _DUP.format(route="saygm:qwen/qwen3.8-27b"),
    ("saygm", "deepseek-v4.1-flash-1214-uncensored-tee"): _WEIGHTS,
    ("saygm", "gemma-4-31b-heretic-tee"): _WEIGHTS,
    ("saygm", "gemma-4-31b-turbo-tee"): (
        "'turbo' names a serving variant of Gemma 4 31B whose weights or quantisation SayGM "
        "does not name; google/gemma-4-31b-it is already sold through Venice"
    ),
    ("saygm", "glm-5.3-flash-uncensored-tee"): _WEIGHTS
    + " (Venice's dealignai/glm-5.3-flash-uncensored may or may not be the same weights)",
    ("saygm", "qwen3.8-27b-uncensored-tee"): _WEIGHTS,
    ("venice", "qwen3-coder-480b-a35b-instruct-turbo"): (
        "the repository Venice names (Qwen/Qwen3-Coder-480B-A35B-Instruct-Turbo) does not exist "
        "publicly (Hugging Face answers 401 for it on 2026-12-29), so the weights cannot be "
        "identified; Qwen's public 480B Coder repositories are -Instruct and -Instruct-FP8"
    ),
    ("venice", "llama-3.2-3b"): (
        "Venice names the base repository meta-llama/Llama-3.2-3B, not the instruct one it "
        "presumably serves on a chat API, so the exact model cannot be identified"
    ),
}

# SayGM's Gemini text models (relay image 4's saygm_gemini) -> the catalogue product.
SAYGM_GEMINI: dict[str, str] = {
    "google/gemini-3.1-flash-lite": "gemini-3.1-flash-lite",
    "google/gemini-3.1-pro-preview": "gemini-3.1-pro-preview",
    "google/gemini-3.5-flash-lite": "gemini-3.5-flash-lite",
    "google/gemini-3.8-flash": "gemini-3.8-flash",
    "google/gemini-4-carbon": "gemini-4-carbon",
    "google/gemini-4-hydrogen": "gemini-4-hydrogen",
    "google/gemini-4-neon": "gemini-4-neon",
}

NOTE = (
    f"2026-12-30 ({VERSION}, tools/catalog_2026_12_30.py; the 16-model check, owner "
    "2026-12-29): qwen/qwen3.5-27b added at Alibaba's official row, sold through SayGM's "
    "confidential (TEE) listing, the only supplier listing it (z-ai/glm-5.1 held: SayGM "
    "answered 503 for it at the probe); the other 14 of the 16 listings 29a skipped stay out "
    "(duplicates, or weights that cannot be identified). Miner ids: SayGM's Gemini models "
    "under saygm_gemini (relay image 4)."
)


def official_row(pid: str) -> PriceRow:
    tag, i, o, c = NEW[pid][2]
    return _row(f"retail/{pid}/{tag}", pico_usd(i), pico_usd(o), None if c is None else pico_usd(c))


def check_listing(pid: str, mid: str, model: Mapping[str, Any]) -> None:
    """A SayGM TEE listing this step may route: live, chat-shaped, text out, confidential."""
    bad = [
        text
        for flag, text in (
            ("chat.completions" not in model.get("api_shapes", ()), "not chat.completions"),
            (model.get("available") is not True, "not available"),
            (model.get("coming_soon"), "coming soon"),
            (model.get("confidential") is not True, "not the TEE listing"),
            (model["architecture"]["output_modalities"] != ["text"], "not text output"),
        )
        if flag
    ]
    if bad:
        raise SystemExit(f"{pid}: SayGM's {mid} is {bad}")


def product(pid: str, retail: PriceRow, smodel: Mapping[str, Any]) -> dict[str, Any]:
    sid, what, _, source, caching = NEW[pid]
    top = smodel.get("top_provider") or {}
    ctx = int(smodel.get("context_length") or top["context_length"])
    note = (
        f"{what}; SayGM's confidential listing {sid} (inference inside a TEE). Sold through "
        f"SayGM (SayGM's public list ({SAYGM_FIXTURE}), read {LIST_READ}). Retail is the "
        f"maker's official row: {source}"
    )
    p: dict[str, Any] = {"id": pid, "kind": "model", "retail": price_row_to_json(retail)}
    if caching:
        p["prompt_caching"] = caching
    p["caps"] = ["stream", "tools"] if smodel["capabilities"].get("tools") else ["stream"]
    if top.get("max_completion_tokens"):
        p["max_output_tokens"] = int(top["max_completion_tokens"])
    p["tools_allowance_tokens"] = 0
    p["context"] = {
        "window_tokens": None,
        "max_output_tokens": None,
        "read": "2026-12-29",
        "served_window_tokens": ctx,
        "served_note": f"SayGM's public list ({SAYGM_FIXTURE}), read {LIST_READ}: SayGM's {sid} "
        f"context_length {ctx:,} (the product's served window)",
        "missing": "the maker's context window and maximum output were not read for this step "
        "(2026-12-30); SayGM's figures are the served window and the product's "
        "max_output_tokens",
        "note": note,
    }
    return p


def step(doc: dict[str, Any], saygm: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    if doc["version"] != FROM_VERSION:
        raise SystemExit(f"this step starts from {FROM_VERSION}, not {doc['version']}")
    sby = {m["id"]: m for m in saygm}
    have = {p["id"] for p in doc["products"]}
    for (sup, mid), _why in NOT_ADDED.items():
        if sup == "saygm" and mid not in sby:
            raise SystemExit(f"SayGM no longer lists {mid}: decide again")
    out = json.loads(json.dumps(doc))
    for pid, (sid, *_rest) in NEW.items():
        if pid in PROBE_FAILED:
            continue
        if pid in have:
            raise SystemExit(f"{pid} is already a product")
        smodel = sby.get(sid)
        if smodel is None:
            raise SystemExit(f"SayGM does not list {sid}")
        check_listing(pid, sid, smodel)
        retail = official_row(pid)
        route = saygm_route(pid, sid, smodel, retail)
        # Never a route above retail on any rate (the floor; its ceiling is shown only when
        # at or below retail too).
        from fugal_gateway.catalog.prices import price_row_from_json

        floor = price_row_from_json(route["price"], where=route["route_id"])
        over = above_cap(floor, retail)
        if over is not None:
            raise SystemExit(f"{route['route_id']}: SayGM's floor is above retail ({over})")
        out["products"].append(product(pid, retail, smodel))
        out["routes"].append(route)
    for pid in SAYGM_GEMINI:
        if pid not in have:
            raise SystemExit(f"{pid} is not a product")
        gm = sby.get(SAYGM_GEMINI[pid])
        if gm is None or "generateContent" not in gm.get("api_shapes", ()):
            raise SystemExit(f"SayGM does not serve {SAYGM_GEMINI[pid]} on generateContent")
    out["version"] = VERSION
    out["note"] = out["note"] + " " + NOTE
    return out


def model_ids_step(ids: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(ids))
    for pid, (sid, *_rest) in NEW.items():
        if pid in PROBE_FAILED:
            continue
        assert pid not in out["saygm"], pid
        out["saygm"][pid] = sid
    assert "saygm_gemini" not in out
    out["saygm_gemini"] = dict(SAYGM_GEMINI)
    return out


def main(argv: list[str]) -> None:
    cat, ids, saygm, out_cat, out_ids = argv
    doc = step(
        json.loads(pathlib.Path(cat).read_text()),
        json.loads(pathlib.Path(saygm).read_text())["data"],
    )
    pathlib.Path(out_cat).write_text(json.dumps(doc, indent=1) + "\n")
    new_ids = model_ids_step(json.loads(pathlib.Path(ids).read_text()))
    pathlib.Path(out_ids).write_text(json.dumps(new_ids, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
