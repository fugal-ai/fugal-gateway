"""The 2026-12-15 E2EE catalogue step: production-2026-12-15a -> production-2026-12-15b.

Owner decisions (owner, 2026-12-15):

1. Four NEW products, served ONLY end-to-end encrypted by Venice's ``e2ee-*`` models hosted
   by NEAR AI Cloud (never Phala), each named ``<base product id>:e2ee`` (``BASE``): the
   base model's own id, so it names the same model and snapshot, with the ``:e2ee`` suffix
   OpenRouter-style variants use (``:free``, ``:nitro``); the catalogue's id rule
   (``^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$``) admits it, and nothing parses product ids on
   ``:`` (route ids are split on it with a bound of 4 fields, the product last). The base
   products are untouched (their plaintext routes stay as they are).
2. Retail is the BASE model's official row (the cap: "never above the official price"
   stays true for buyers). Where Venice's E2EE price is above it on some rate, Fugal pays the
   difference: the route is flagged ``subsidized`` with a ``subsidy_note`` (the loader admits
   a price row above retail ONLY on such a route), within the gateway's daily subsidy
   allowance (``FUGAL_GATEWAY_SUBSIDY_DAILY_USD``, ``billing.subsidy``).
3. No tools: the product has no ``tools`` capability (both TEE operators drop tool
   definitions under E2EE, docs/VENICE_E2EE.md), so a request with tools is refused 400
   ``tools_not_supported`` before any call.
4. ``e2ee: true`` on the product: the loader admits only Venice ``e2ee-*`` routes for it,
   miners cannot offer it, and the feed marks it ``e2ee`` and ``sealed``.

Hosts: each model's attestation (``GET /api/v1/tee/attestation``, fresh nonce, verified by
the gateway's own check, ``attest.venice_e2ee.refresh``, DCAP included) read 2026-12-15
19:3x UTC names ``tee_provider: near-ai`` for all four (``HOSTS``). None is Phala; Venice's
Phala copies are the ``-p`` ids (``e2ee-glm-5-3-p``, ``e2ee-kimi-k3-1-pro-p``), not used.

Prices: Venice's public list (``tests/fixtures/prices/venice_models_e2ee_2026-12-15.json``,
read 18:03 UTC; the same figures re-read 19:39 UTC). The official rows: the base product's
retail row as it stands in the input catalogue, except Qwen 3.6 35B A3B, which is not a
product: Alibaba Model Studio's pricing page (https://www.alibabacloud.com/help/en/
model-studio/model-pricing, read 2026-12-15 19:41 UTC), International (Singapore) scope,
the reference scope of every Qwen row since 2026-12-07: "qwen3.6-35b-a3b | International |
0<Token<=256K | $0.375 | $2.25 | $2.25" (input; output non-thinking; output thinking). No
per-model cached rate is published, so none is stated (owner decision 8 of 2026-12-07, as on
every Qwen row): cache reads are capped at the input rate.

Composable: a function of its input catalogue (``FROM_VERSION``); it adds four products and
four routes and changes nothing else.

    PYTHONPATH=. python -m tools.catalog_2026_12_15_e2ee <catalog.json> \\
        <venice-models.json> <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from fugal_gateway.catalog.products import above_retail
from fugal_gateway.contracts.money import PriceRow, usd_text_to_pico
from tools.catalog_2026_12_13 import _row, _usd

# The input: catalogue 15a (Grok, tools/catalog_2026_12_15.py). The next step (ZDR, 15c)
# takes this one's output.
FROM_VERSION = "production-2026-12-15a"
VERSION = "production-2026-12-15b"
READ = "2026-12-15"
SUFFIX = ":e2ee"
APPROVAL = "owner approval 2026-12-15"

# new product id -> (base product id or None, Venice e2ee-* model id, max output tokens).
# Max output: Venice's maxCompletionTokens for the e2ee model (its list, read 2026-12-15).
BASE: dict[str, tuple[str | None, str, int]] = {
    "deepseek/deepseek-v4.1-flash-1017:e2ee": (
        "deepseek/deepseek-v4.1-flash-1017",
        "e2ee-deepseek-v4-1-flash-1017",
        8192,
    ),
    "z-ai/glm-5.3-flash:e2ee": ("z-ai/glm-5.3-flash", "e2ee-glm-5-3-flash", 32768),
    "qwen/qwen3.8-27b:e2ee": ("qwen/qwen3.8-27b", "e2ee-qwen3-8-27b", 8192),
    "qwen/qwen3.6-35b-a3b:e2ee": (None, "e2ee-qwen3-6-35b-a3b", 4096),
}

# tee_provider of each model's attestation (verified 2026-12-15, see the module docstring).
HOSTS = {
    "e2ee-deepseek-v4-1-flash-1017": "near-ai",
    "e2ee-glm-5-3-flash": "near-ai",
    "e2ee-qwen3-8-27b": "near-ai",
    "e2ee-qwen3-6-35b-a3b": "near-ai",
}
ALLOWED_HOST = "near-ai"

# The official row of a product with no base product in the catalogue (USD per million).
OFFICIAL = {
    "qwen/qwen3.6-35b-a3b:e2ee": (
        f"retail/qwen/qwen3.6-35b-a3b{SUFFIX}/alibaba-pricing-{READ}",
        "0.375",
        "2.25",
    ),
}


def _per_token(usd_per_million: str) -> int:
    pico = usd_text_to_pico(usd_per_million)
    assert pico % 1_000_000 == 0, usd_per_million
    return pico // 1_000_000


def official_row(pid: str, base: Mapping[str, Any] | None) -> PriceRow:
    """The new product's retail row: the base product's official rates under a row id of
    its own (row ids are unique in a catalogue), or the maker's row read for it."""
    if base is None:
        row_id, i, o = OFFICIAL[pid]
        return _row(row_id, _per_token(i), _per_token(o))
    src = price_row_from_json(base["retail"], where=base["id"])
    if src.long_context is not None or src.windows:
        raise SystemExit(f"{base['id']}: long-context or windowed official rates not handled")
    tag = src.row_id.rsplit("/", 1)[-1]
    return _row(
        f"retail/{pid}/{tag}",
        src.in_pico,
        src.out_pico,
        src.cached_in_pico,
        src.cache_write_pico,
        src.cache_write_1h_pico,
    )


def e2ee_row(pid: str, spec: Mapping[str, Any]) -> PriceRow:
    pr = spec["pricing"]
    if pr.get("extended"):
        raise SystemExit(f"{pid}: Venice lists long-context rates; not handled by this step")
    return _row(
        f"est/venice/{pid}/e2ee-models-{READ}",
        _usd(pr, "input"),
        _usd(pr, "output"),
        _usd(pr, "cache_input"),
        _usd(pr, "cache_write"),
        _usd(pr, "cache_write_1h"),
    )


def _per_m(pico: int | None) -> str:
    return "-" if pico is None else f"${pico / 1_000_000:g}"


def _rates(row: PriceRow) -> dict[str, str]:
    return {
        "in": _per_m(row.in_pico),
        "out": _per_m(row.out_pico),
        "cached_in": _per_m(row.cached_in_pico),
    }


def step(
    doc: dict[str, Any], venice: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(the new catalogue, one report line per new product)."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    out = json.loads(json.dumps(doc))
    specs = {m["id"]: m.get("model_spec") or {} for m in venice}
    products = {p["id"]: p for p in out["products"]}
    assert not set(BASE) & set(products), sorted(set(BASE) & set(products))
    report: list[dict[str, Any]] = []
    new_products: list[dict[str, Any]] = []
    new_routes: list[dict[str, Any]] = []
    for pid, (base_id, mid, max_out) in BASE.items():
        if HOSTS[mid] != ALLOWED_HOST:
            raise SystemExit(f"{mid} is hosted by {HOSTS[mid]}, not {ALLOWED_HOST}: dropped")
        spec = specs.get(mid) or {}
        caps = spec.get("capabilities") or {}
        if not caps.get("supportsE2EE") or not caps.get("supportsTeeAttestation"):
            raise SystemExit(f"{mid} is not listed with E2EE and TEE attestation")
        if spec.get("privacy") != "private":
            raise SystemExit(f"{mid}: privacy {spec.get('privacy')!r}, not private")
        base = products[base_id] if base_id is not None else None
        retail = official_row(pid, base)
        cost = e2ee_row(pid, spec)
        above = above_retail(cost, retail)
        product: dict[str, Any] = {
            "id": pid,
            "kind": "model",
            "retail": price_row_to_json(retail),
            "caps": ["stream"],
            "max_output_tokens": max_out,
            "tools_allowance_tokens": 0,
            "e2ee": True,
        }
        if base is not None and base.get("prompt_caching"):
            product["prompt_caching"] = base["prompt_caching"]
        route: dict[str, Any] = {
            "route_id": f"venice:{pid}",
            "supplier_id": "venice",
            "class": "aggregator",
            "product_id": pid,
            "upstream_model": mid,
            "cost_source": "priced",
            "price": price_row_to_json(cost),
            "zdr_endpoints": True,
        }
        if above is not None:
            route["subsidized"] = True
            route["subsidy_note"] = (
                f"{APPROVAL}: E2EE products sell at the base model's official price and "
                f"Fugal pays Venice's E2EE premium (above retail on {above}), within "
                "FUGAL_GATEWAY_SUBSIDY_DAILY_USD (tools/catalog_2026_12_15_e2ee.py)"
            )
        new_products.append(product)
        new_routes.append(route)
        report.append(
            {
                "product": pid,
                "base": base_id,
                "venice_model": mid,
                "tee_provider": HOSTS[mid],
                "retail": _rates(retail),
                "venice_e2ee": _rates(cost),
                "subsidized": above is not None,
                "above_on": above,
            }
        )
    # Each new product right after its base product (or, without one, at the end); its
    # route after the base product's routes (or at the end).
    plist = list(out["products"])
    rlist = list(out["routes"])
    for product, route in zip(new_products, new_routes, strict=True):
        base_id = BASE[product["id"]][0]
        ids = [p["id"] for p in plist]
        plist.insert(ids.index(base_id) + 1 if base_id in ids else len(plist), product)
        at = [i for i, r in enumerate(rlist) if r["product_id"] == base_id]
        rlist.insert(at[-1] + 1 if at else len(rlist), route)
    out["products"] = plist
    out["routes"] = rlist
    out["version"] = VERSION
    out["note"] = str(out.get("note", "")) + " " + note(report)
    return out, report


def note(report: list[dict[str, Any]]) -> str:
    subsidized = [r["product"] for r in report if r["subsidized"]]
    return (
        f"{READ} ({VERSION}, tools/catalog_2026_12_15_e2ee.py, {APPROVAL}): four products "
        "served ONLY end-to-end encrypted through Venice's e2ee-* models hosted by NEAR AI "
        "Cloud (each model's attestation names tee_provider near-ai; never Phala), each "
        "'<base>:e2ee' (e2ee: true; no tools capability; miners cannot offer it): "
        + ", ".join(r["product"] for r in report)
        + ". Retail is the base model's official row (Qwen 3.6 35B A3B, not a product: "
        "Alibaba Model Studio's International price read 2026-12-15, $0.375 / $2.25, no "
        "cached rate published). Venice's E2EE price (its public list, read 2026-12-15) is "
        "above that row on some rate for "
        + (", ".join(subsidized) if subsidized else "none")
        + ": those routes are subsidized (the buyer pays at most retail; Fugal pays the "
        "difference within FUGAL_GATEWAY_SUBSIDY_DAILY_USD, after which the product pauses "
        "until 00:00 UTC). Each is offered only while the control process's attestation of "
        "its model is under 15 minutes old (docs/VENICE_E2EE.md)."
    )


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        raise SystemExit(__doc__)
    src, venice_path, dst = (pathlib.Path(a) for a in argv)
    doc = json.loads(src.read_text())
    venice = json.loads(venice_path.read_text())["data"]
    out, report = step(doc, venice)
    for line in report:
        print(json.dumps(line))
    dst.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {dst} ({out['version']})")


if __name__ == "__main__":
    main(sys.argv[1:])
