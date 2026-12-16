"""The 2026-12-09 catalogue step: production-2026-12-08c plus 6 Chutes and 8 Venice routes.

The launch catalogue (08a..08c) was built by a script kept with the research notes
(an internal note). The
2026-12-09 additions were made by hand on the production server; this step reproduces them
exactly from the two suppliers' public model lists, so the routes in
``deploy/catalog.production.json`` can be regenerated and checked
(tests/deploy/test_catalogue_2026_12_09.py).

    PYTHONPATH=. python -m tools.catalog_2026_12_09 <catalog-08c.json> <chutes-models.json> \\
        <venice-models.json> <out.json>

writes production-2026-12-10a (09b with Chutes reduced to its sealed 8-bit route);
``step_09b`` gives 09b (09a, the file as made by hand, plus its note), and ``step`` alone
09a, byte for byte.

Rules (owner decisions of 2026-12-09, confirmed 2026-12-10):

- Chutes is a ``marketplace`` (Best price only). Each route is the Chutes model id
  (``-TEE`` where Chutes runs the model in a confidential VM, plain where it does not) at
  its listed ``pricing.prompt`` / ``pricing.completion``, rounded up to whole picodollars.
- Venice is an ``aggregator`` (Direct only, like OpenRouter). Its models marked
  ``model_spec.privacy: "private"`` (Venice runs the open weights itself and says it keeps
  nothing) get ``zdr_endpoints: true``: on a supplier other than OpenRouter that marks the
  route zero-retention by the supplier's policy (it also serves Best price and Direct only;
  docs/CONTRACTS.md 3b); its
  ``"anonymized"`` models (Venice passes the request on to the maker) are plain routes and
  never zero-retention. The zero-retention property of a Venice route rests on Venice's
  published policy for private models: the gateway cannot see inside it.
- Every route is priced at or below the product's official row (checked by the tests).

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from decimal import ROUND_CEILING, Decimal
from typing import Any

from fugal_gateway.catalog.prices import make_price_row, price_row_to_json

READ = "2026-12-09"

# (product id, Chutes model id), in the order the routes were added.
CHUTES = (
    ("google/gemma-4-26b-a4b-it", "google/gemma-4-26B-A4B-it-TEE"),
    ("qwen/qwen3.8-27b", "Qwen/Qwen3.8-27B-TEE"),
    ("qwen/qwen4-35b-a3b", "Qwen/Qwen4-35B-A3B-TEE"),
    ("moonshotai/kimi-k3", "moonshotai/Kimi-K3-TEE"),
    ("z-ai/glm-5.3", "zai-org/GLM-5.3"),
    ("qwen/qwen3.8-max-0902", "Qwen/Qwen3.8-Max-0902"),
)
# (product id, Venice model id), in the order the routes were added.
VENICE = (
    ("google/gemma-4-26b-a4b-it", "google-gemma-4-26b-a4b-it"),
    ("anthropic/claude-opus-5", "claude-opus-5"),
    ("anthropic/claude-opus-5.5", "claude-opus-5-5"),
    ("anthropic/claude-sonnet-5", "claude-sonnet-5"),
    ("anthropic/claude-sonnet-5.5", "claude-sonnet-5-5"),
    ("openai/gpt-6-luna", "openai-gpt-6-luna"),
    ("openai/gpt-4o-mini", "openai-gpt-4o-mini-2024-07-18"),
    ("minimax/minimax-m3", "minimax-m3-preview"),
)


def pico(usd_per_million: Any) -> int:
    """USD per million tokens -> picodollars per token, rounded UP (never under-state a cost)."""
    d = Decimal(str(usd_per_million)) * Decimal(1_000_000)
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def _est(sid: str, pid: str, i: Any, o: Any) -> dict[str, Any]:
    return price_row_to_json(make_price_row(f"est/{sid}/{pid}/models-{READ}", pico(i), pico(o)))


def chutes_routes(listing: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id = {m["id"]: m for m in listing}
    out = []
    for pid, mid in CHUTES:
        p = by_id[mid]["pricing"]
        out.append(
            {
                "route_id": f"chutes:{pid}",
                "supplier_id": "chutes",
                "class": "marketplace",
                "product_id": pid,
                "upstream_model": mid,
                "cost_source": "priced",
                "price": _est("chutes", pid, p["prompt"], p["completion"]),
            }
        )
    return out


def venice_routes(listing: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id = {m["id"]: m for m in listing}
    out = []
    for pid, mid in VENICE:
        spec = by_id[mid]["model_spec"]
        privacy = spec["privacy"]
        if privacy not in ("private", "anonymized"):
            raise SystemExit(f"venice {mid}: unknown privacy {privacy!r}")
        pr = spec["pricing"]
        r: dict[str, Any] = {
            "route_id": f"venice:{pid}",
            "supplier_id": "venice",
            "class": "aggregator",
            "product_id": pid,
            "upstream_model": mid,
            "cost_source": "priced",
            "price": _est("venice", pid, pr["input"]["usd"], pr["output"]["usd"]),
        }
        if privacy == "private":
            r["zdr_endpoints"] = True
        out.append(r)
    return out


def step(
    doc: dict[str, Any],
    chutes: Iterable[Mapping[str, Any]],
    venice: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """``doc`` (production-2026-12-08c) with the 14 routes appended, version 2026-12-09a.
    The note is left to the caller (the production file's note is written by hand)."""
    assert doc["version"] == "production-2026-12-08c", doc["version"]
    have = {r["route_id"] for r in doc["routes"]}
    new = chutes_routes(chutes) + venice_routes(venice)
    for r in new:
        assert r["route_id"] not in have, r["route_id"]
        assert r["product_id"] in {p["id"] for p in doc["products"]}, r["product_id"]
    doc["routes"] = list(doc["routes"]) + new
    doc["version"] = "production-2026-12-09a"
    return doc


NOTE_09B = (
    "2026-12-09 (production-2026-12-09a, made by hand on the production server; committed "
    "2026-12-10 as production-2026-12-09b, which adds only this note; tools/catalog_2026_12_09.py "
    "regenerates its routes from 08c and the two public model lists): 14 routes, owner "
    "decisions of 2026-12-09 confirmed 2026-12-10, which replace decision 3 of 2026-12-07 "
    "('Chutes and Venice are not suppliers'). Chutes (marketplace, Best price only): 6 routes "
    "at its listed prices (llm.chutes.ai/v1/models, read 2026-12-09); four are Chutes '-TEE' "
    "models run in confidential VMs and quantised (Gemma 4 26B fp4, Qwen3.8 27B fp8, Qwen4 35B "
    "A3B fp4, Kimi K3 mxfp4), two are not TEE (GLM 5.3 as zai-org/GLM-5.3, Qwen3.8 Max 0902 as "
    "Qwen/Qwen3.8-Max-0902) and are served by hosts Chutes does not name. Venice (aggregator, "
    "Direct only like OpenRouter): 8 routes at its listed prices (api.venice.ai/api/v1/models, "
    "read 2026-12-09). Its two models Venice marks 'private' (Gemma 4 26B; MiniMax M3, sold by "
    "Venice as minimax-m3-preview) carry zdr_endpoints: they serve Best price, Direct only "
    "and Zero retention. For Venice that flag adds nothing to the request: the "
    "zero-retention claim rests on Venice's "
    "published policy that it runs private models itself and keeps nothing, which we cannot "
    "inspect (the same limit as OpenRouter's zero-retention endpoints, there narrowed by the "
    "watch's allow-list). Its six 'anonymized' models (Claude Opus 5, Opus 5.5, Sonnet 5, "
    "Sonnet 5.5, GPT-6 Luna, GPT-4o mini) are passed on to their maker and are never "
    "zero-retention routes. Venice's default system prompt is turned off on every call by the "
    "suppliers file's request rule (venice_parameters.include_venice_system_prompt false). "
    "OpenRouter's zdr_providers allow-lists still never name Chutes or Venice, and plain "
    "OpenRouter routes tell OpenRouter to ignore both: we buy from them directly. Every route "
    "is at or below its product's official row."
)


def step_09b(doc: dict[str, Any]) -> dict[str, Any]:
    """09a -> 09b: the same routes, this step's note added."""
    assert doc["version"] == "production-2026-12-09a", doc["version"]
    doc["version"] = "production-2026-12-09b"
    doc["note"] = doc["note"] + " " + NOTE_09B
    return doc


# Owner decision of 2026-12-10 (privacy first; reduced four-bit copies are not sold under
# the full model's name, 8-bit is accepted): Chutes keeps only a sealed (confidential
# compute, "-TEE") route that is not a four-bit copy. Quantisation from Chutes' own list
# (llm.chutes.ai/v1/models, field "quantization", read 2026-12-10).
CHUTES_KEEP = ("qwen/qwen3.8-27b",)
NOTE_10A = (
    "2026-12-10 (production-2026-12-10a; owner decision 2026-12-10: Chutes only where its own "
    "list marks the model confidential_compute true ('-TEE') AND it is not a four-bit copy; "
    "reduced four-bit copies are not sold under the full model's name, 8-bit is accepted). "
    "Chutes keeps one route, qwen/qwen3.8-27b as Qwen/Qwen3.8-27B-TEE (quantization fp8 in "
    "Chutes' list, root Qwen/Qwen3.8-27B-FP8). Removed: chutes:z-ai/glm-5.3 and "
    "chutes:qwen/qwen3.8-max-0902 (confidential_compute false, hosts Chutes does not name), "
    "chutes:google/gemma-4-26b-a4b-it (TEE, nvfp4), chutes:qwen/qwen4-35b-a3b (TEE, nvfp4) and "
    "chutes:moonshotai/kimi-k3 (TEE, mxfp4). The upstream id does not show the quantisation; "
    "this note and Chutes' list do. All five products stay on sale through their other "
    "suppliers. 159 routes."
)


def step_10a(doc: dict[str, Any]) -> dict[str, Any]:
    """09b -> 10a: Chutes reduced to its sealed 8-bit route."""
    assert doc["version"] == "production-2026-12-09b", doc["version"]
    drop = {
        r["route_id"]
        for r in doc["routes"]
        if r["supplier_id"] == "chutes" and r["product_id"] not in CHUTES_KEEP
    }
    assert len(drop) == 5, drop
    doc["routes"] = [r for r in doc["routes"] if r["route_id"] not in drop]
    doc["version"] = "production-2026-12-10a"
    doc["note"] = doc["note"] + " " + NOTE_10A
    return doc


def main(argv: list[str]) -> None:
    cat, chutes, venice, out = argv
    doc = json.loads(pathlib.Path(cat).read_text())
    doc = step(
        doc,
        json.loads(pathlib.Path(chutes).read_text())["data"],
        json.loads(pathlib.Path(venice).read_text())["data"],
    )
    doc = step_10a(step_09b(doc))
    pathlib.Path(out).write_text(json.dumps(doc, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
