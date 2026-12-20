"""The 2026-12-13 catalogue step: production-2026-12-10a -> production-2026-12-14a.

Owner decisions of 2026-12-13 (an internal note),
as amended 2026-12-14 (the site build handoff wins: "Never above the official price"):

- The whole site resells two suppliers only: **Venice** and **SayGM**. Every product gets a
  route for each of them that carries the model at or below the maker's official price;
  every other supplier's route is removed. The router's pinned OpenRouter call
  (``fugal/auto``) is built from the pick, not from a catalogue route, and is not touched.
- **Retail is the maker's official row, on every rate** (the cap), unchanged from 10a. A
  route that would cost more than retail on any rate, at any request size (long context
  included), is not offered: the catalogue leaves it out (the loader refuses a route priced
  above retail). 2026-12-13a briefly set retail to the higher of official and Venice's list
  for 19 products; that rule is overruled (owner, 2026-12-14) and nothing of it remains.
- Products left with no route under the cap go off sale, like products neither supplier
  carries; those the router menu names keep their row in ``official_rows`` so a router pick
  of one stays capped at the maker's price.
- SayGM routes are ``reported`` (SayGM returns the call's cost) and keep its floor as the
  ordering estimate (``price``) and its route ceiling as ``shown_price`` where that ceiling
  is at or below retail (the loader refuses a shown row above retail; the bill is capped at
  retail either way), with SayGM's cache read and write rates included. Gemini through SayGM
  is allowed (owner decision): SayGM's miners serve it with their own Google keys, whose logs
  those miners can read.
- Venice routes are ``priced`` at Venice's list, every rate included. Its ``private``
  models keep ``zdr_endpoints`` (zero retention on Venice's published policy); its
  ``anonymized`` models (Claude, GPT, Gemini and others, passed on to the maker under
  Venice's account) never do.

    PYTHONPATH=. python -m tools.catalog_2026_12_13 <catalog-10a.json> <venice-models.json> \\
        <saygm-models.json> <out.json>

Nothing here calls a network. The two model lists are saved under tests/fixtures/prices/.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from decimal import ROUND_CEILING, Decimal
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from fugal_gateway.catalog.products import above_retail
from fugal_gateway.contracts.money import LongContext, PriceRow

READ = "2026-12-13"
FROM_VERSION = "production-2026-12-10a"
VERSION = "production-2026-12-14a"

# product id -> (Venice model id or None, SayGM model id or None). Matched by hand against
# both public lists (read 2026-12-13); an id here must name the same model, not a sibling.
MAP: dict[str, tuple[str | None, str | None]] = {
    "openai/gpt-6-luna": ("openai-gpt-6-luna", "gpt-6-luna"),
    "openai/gpt-6.1-terra": ("openai-gpt-61-terra", "gpt-6.1-terra"),
    "openai/gpt-6.1-sol": ("openai-gpt-61-sol", "gpt-6.1-sol"),
    "openai/gpt-6.2-sol": ("openai-gpt-62-sol", "gpt-6.2-sol"),
    "openai/gpt-6.2-astra": ("openai-gpt-62-astra", "gpt-6.2-astra"),
    "openai/gpt-4o-mini": ("openai-gpt-4o-mini-2024-07-18", None),
    "anthropic/claude-haiku-5.5": ("claude-haiku-5-5", "claude-haiku-5-5"),
    "anthropic/claude-sonnet-5.5": ("claude-sonnet-5-5", "claude-sonnet-5-5"),
    "anthropic/claude-opus-5.5": ("claude-opus-5-5", "claude-opus-5-5"),
    "anthropic/claude-fable-5.2": ("claude-fable-5-2", "claude-fable-5-2"),
    "google/gemini-3.5-flash-lite": ("gemini-3-5-flash-lite", "gemini-3.5-flash-lite"),
    "google/gemini-4-hydrogen": ("gemini-4-hydrogen", "gemini-4-hydrogen"),
    "deepseek/deepseek-v4.1-flash-1017": ("deepseek-v4-1-flash-1017", "deepseek-v4.1-flash-1017"),
    "z-ai/glm-5.3": ("z-ai-glm-5-3", "glm-5.3"),
    "moonshotai/kimi-k3.1-pro": ("kimi-k3-1-pro", "kimi-k3.1-pro"),
    "x-ai/grok-4.7": ("grok-4-7", None),
    "openai/gpt-5.6-sol": ("openai-gpt-56-sol", "gpt-5.6-sol"),
    "openai/gpt-5.6-terra": ("openai-gpt-56-terra", "gpt-5.6-terra"),
    "openai/gpt-5.6-luna": ("openai-gpt-56-luna", "gpt-5.6-luna"),
    "openai/gpt-5.5": ("openai-gpt-55", "gpt-5.5"),
    "openai/gpt-5.4": ("openai-gpt-54", "gpt-5.4"),
    "openai/gpt-5.4-mini": ("openai-gpt-54-mini", "gpt-5.4-mini"),
    "anthropic/claude-opus-5": ("claude-opus-5", "claude-opus-5"),
    "anthropic/claude-sonnet-5": ("claude-sonnet-5", "claude-sonnet-5"),
    "anthropic/claude-opus-4.8": ("claude-opus-4-8", "claude-opus-4-8"),
    "anthropic/claude-sonnet-4.6": ("claude-sonnet-4-6", "claude-sonnet-4-6"),
    "anthropic/claude-haiku-4.5": (None, "claude-haiku-4-5"),
    "google/gemini-4-neon": ("gemini-4-neon", "gemini-4-neon"),
    "google/gemini-4-carbon": ("gemini-4-carbon", "gemini-4-carbon"),
    "google/gemini-3.8-flash": ("gemini-3-8-flash", "gemini-3.8-flash"),
    "google/gemini-3.1-flash-lite": (None, "gemini-3.1-flash-lite"),
    "google/gemini-3.1-pro-preview": ("gemini-3-1-pro-preview", "gemini-3.1-pro-preview"),
    "google/gemma-4-26b-a4b-it": ("google-gemma-4-26b-a4b-it", None),
    "x-ai/grok-4.3": ("grok-4-3", None),
    "deepseek/deepseek-v4-pro-0813": ("deepseek-v4-pro-0813", None),
    "moonshotai/kimi-k3": ("kimi-k3", "kimi-k3"),
    "z-ai/glm-5.3-flash": ("z-ai-glm-5-3-flash", "glm-5.3-flash"),
    "qwen/qwen4-max": ("qwen-4-max", None),
    "qwen/qwen3.8-flash": ("qwen-3-8-flash", None),
    "qwen/qwen4-35b-a3b": ("qwen-4-35b-a3b", None),
    "qwen/qwen3.8-27b": ("qwen-3-8-27b", "qwen3.8-27b"),
    "minimax/minimax-m4": ("minimax-m4", None),
    "minimax/minimax-m3.1-flash": ("minimax-m3-1-flash", None),
    "minimax/minimax-m3": ("minimax-m3-preview", None),
    "meta/muse-wonder": ("muse-wonder", None),
    "amazon/ergo-1.0": ("amazon-ergo-1-0", "ergo-1.0"),
}
# Carried by neither supplier on 2026-12-13: removed from sale.
REMOVED = (
    "z-ai/glm-5.4",
    "qwen/qwen3.8-max-0902",
    "tencent/hy4-flash",
    "meta/muse-spark-1.3",
    "meta/muse-ember",
    "mistralai/mistral-small-2603",
)
# Carried on 2026-12-13 only by Venice, at a list above the maker's official price on some
# rate: with retail at the official price (2026-12-14) they have no route, so they go off
# sale rather than break the promise. ``step`` checks this list against the prices.
ABOVE_OFFICIAL_ONLY = (
    "x-ai/grok-4.7",
    "google/gemma-4-26b-a4b-it",
    "x-ai/grok-4.3",
    "deepseek/deepseek-v4-pro-0813",
    "qwen/qwen4-max",
    "qwen/qwen3.8-flash",
    "minimax/minimax-m4",
    "minimax/minimax-m3.1-flash",
    "meta/muse-wonder",
)
# Venice's list is above the maker's official price on some rate (read 2026-12-13): its
# route is left out. ``step`` checks this list against the prices.
VENICE_ABOVE_OFFICIAL = (
    "google/gemini-3.5-flash-lite",
    "google/gemini-4-hydrogen",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "x-ai/grok-4.7",
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-3.8-flash",
    "google/gemini-3.1-pro-preview",
    "google/gemma-4-26b-a4b-it",
    "x-ai/grok-4.3",
    "deepseek/deepseek-v4-pro-0813",
    "moonshotai/kimi-k3",
    "qwen/qwen4-max",
    "qwen/qwen3.8-flash",
    "qwen/qwen3.8-27b",
    "minimax/minimax-m4",
    "minimax/minimax-m3.1-flash",
    "meta/muse-wonder",
)
KEEP_SUPPLIERS = ("venice", "saygm")
# Off-sale products the router menu still names: their official row moves to
# ``official_rows`` (read only by the router's cap), so a pick of one stays capped.
ROUTER_ONLY = ("meta/muse-spark-1.3", "meta/muse-ember", "meta/muse-wonder")
# Off-sale menu models whose maker row cannot be an official row (it states no cached-input
# rate, which an official row needs): an exception instead, so a router pick is capped at
# its menu rates with cache reads at 0 (the safe side).
ROUTER_EXCEPTIONS = {
    "qwen/qwen4-max": (
        "off sale since production-2026-12-14a (its only supplier, Venice, lists it above the "
        "official price); Alibaba's row read 2026-12-07 ($1.50 / $4.50 per 1M) states no "
        "cached-input rate, which an official row needs, so a router pick is capped at its "
        "menu rates with cache reads at 0"
    ),
}


def pico_usd(usd_per_million: Any) -> int:
    """USD per million tokens -> picodollars per token, rounded UP."""
    d = Decimal(str(usd_per_million)) * Decimal(1_000_000)
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def pico_ndollars(ndollars_per_million: Any) -> int:
    """SayGM's nanodollars per million tokens -> picodollars per token, rounded UP."""
    d = Decimal(int(ndollars_per_million)) / Decimal(1000)
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def _usd(block: Mapping[str, Any], key: str) -> int | None:
    v = block.get(key)
    if v is None:
        return None
    return pico_usd(v["usd"] if isinstance(v, Mapping) else v)


def _row(
    row_id: str,
    i: int,
    o: int,
    cached: int | None = None,
    write: int | None = None,
    write_1h: int | None = None,
    long_context: LongContext | None = None,
) -> PriceRow:
    """A row through the catalogue's own JSON form, so its hash is the loader's."""
    row = PriceRow(
        in_pico=i,
        out_pico=o,
        cached_in_pico=cached,
        row_id=row_id,
        cache_write_pico=write,
        cache_write_1h_pico=write_1h,
        long_context=long_context,
    )
    return price_row_from_json(price_row_to_json(row), where=row_id)


def venice_row(pid: str, spec: Mapping[str, Any]) -> PriceRow:
    """Venice's list for one model, every rate it publishes."""
    pr = spec["pricing"]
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
        f"est/venice/{pid}/models-{READ}",
        _usd(pr, "input"),
        _usd(pr, "output"),
        _usd(pr, "cache_input"),
        _usd(pr, "cache_write"),
        _usd(pr, "cache_write_1h"),
        lc,
    )


def saygm_write_rates(d: Mapping[str, Any], prefix: str = "") -> tuple[int | None, int | None]:
    """SayGM's published cache-write rates in one ``dimensions`` block (``prefix``
    ``"long_context_"`` for its long-context tier): (write, 1-hour write) picodollars per
    token, None where it publishes none. The write is the 5-minute write where SayGM
    publishes one (Anthropic), else its only write rate (``cache_write``: OpenAI), the same
    fallback ``tools.catalog_2026_12_15_context`` uses for the long-context tier.

    Fixed 2026-12-19: this step first read only the 5-minute key, so the 8 OpenAI models
    SayGM lists with a single ``cache_write`` rate got no base-tier write rate (their rows
    then billed writes at the input rate). The rows that shipped are corrected by
    ``tools.catalog_2026_12_19_saygm_writes``."""
    g = lambda k: None if d.get(k) is None else pico_ndollars(d[k])  # noqa: E731
    write = g(f"{prefix}cache_write_5m_per_mtok_ndollars")
    if write is None:
        write = g(f"{prefix}cache_write_per_mtok_ndollars")
    return write, g(f"{prefix}cache_write_1h_per_mtok_ndollars")


def _dims_row(row_id: str, d: Mapping[str, Any]) -> PriceRow:
    g = lambda k: None if d.get(k) is None else pico_ndollars(d[k])  # noqa: E731
    write, write_1h = saygm_write_rates(d)
    return _row(
        row_id,
        g("input_per_mtok_ndollars"),
        g("output_per_mtok_ndollars"),
        g("cache_read_per_mtok_ndollars"),
        write,
        write_1h,
    )


def above_cap(row: PriceRow, cap: PriceRow) -> str | None:
    """The first rate on which ``row`` costs more than ``cap`` at some request size (below
    and above each long-context threshold either row has), or None: the whole route is at
    or below the cap for every request."""
    sizes = {0}
    for r in (row, cap):
        if r.long_context is not None:
            sizes.add(r.long_context.above_input_tokens + 1)
    for n in sorted(sizes):
        above = above_retail(row.for_input(n), cap.for_input(n))
        if above is not None:
            return above if n == 0 else f"{above} (above {n - 1:,} input tokens)"
    return None


def venice_route(pid: str, mid: str, spec: Mapping[str, Any]) -> dict[str, Any]:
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
        "price": price_row_to_json(venice_row(pid, spec)),
    }
    if privacy == "private":
        r["zdr_endpoints"] = True
    return r


def saygm_route(pid: str, mid: str, model: Mapping[str, Any]) -> dict[str, Any]:
    pricing = model["pricing"]
    floor = _dims_row(f"est/saygm/{pid}/floor-{READ}", pricing["dimensions"])
    ceiling = (model.get("price_range") or {}).get("route_ceiling")
    r: dict[str, Any] = {
        "route_id": f"saygm:{pid}",
        "supplier_id": "saygm",
        "class": "marketplace",
        "product_id": pid,
        "upstream_model": mid,
        "cost_source": "reported",
        "price": price_row_to_json(floor),
    }
    if ceiling is not None:
        shown = _dims_row(f"shown/saygm/{pid}/route-ceiling-{READ}", ceiling["dimensions"])
        r["shown_price"] = price_row_to_json(shown)
    return r


def step(
    doc: dict[str, Any],
    venice: Iterable[Mapping[str, Any]],
    saygm: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """``doc`` (production-2026-12-10a) as production-2026-12-14a."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    vby = {m["id"]: m for m in venice}
    sby = {m["id"]: m for m in saygm}
    models = {p["id"]: p for p in doc["products"] if p["kind"] == "model"}
    assert set(models) == set(MAP) | set(REMOVED), sorted(set(models) ^ (set(MAP) | set(REMOVED)))
    routes = []
    venice_above = set()
    for pid, (vid, sid) in MAP.items():
        assert vid or sid, pid
        # Retail is the maker's official row (the cap): a route above it is not offered.
        cap = price_row_from_json(models[pid]["retail"], where=pid)
        if vid is not None:
            r = venice_route(pid, vid, vby[vid]["model_spec"])
            if above_cap(price_row_from_json(r["price"], where=pid), cap) is None:
                routes.append(r)
            else:
                venice_above.add(pid)
        if sid is not None:
            r = saygm_route(pid, sid, sby[sid])
            if above_cap(price_row_from_json(r["price"], where=pid), cap) is None:
                shown = r.get("shown_price")
                if shown is not None and above_cap(price_row_from_json(shown), cap):
                    del r["shown_price"]  # the ceiling is above list: shown at the floor
                routes.append(r)
    assert venice_above == set(VENICE_ABOVE_OFFICIAL), sorted(
        venice_above ^ set(VENICE_ABOVE_OFFICIAL)
    )
    routed = {r["product_id"] for r in routes}
    off_sale = set(MAP) - routed
    assert off_sale == set(ABOVE_OFFICIAL_ONLY), sorted(off_sale ^ set(ABOVE_OFFICIAL_ONLY))
    products = []
    official_rows = list(doc.get("official_rows", ()))
    exceptions = dict(doc.get("official_exceptions", {}))
    for p in doc["products"]:
        if p["id"] in REMOVED or p["id"] in off_sale:
            if p["id"] in ROUTER_EXCEPTIONS:
                assert p["id"] not in exceptions, p["id"]
                exceptions[p["id"]] = ROUTER_EXCEPTIONS[p["id"]]
            if p["id"] in ROUTER_ONLY:
                why = (
                    "neither Venice nor SayGM carries it"
                    if p["id"] in REMOVED
                    else "its only supplier, Venice, lists it above the official price"
                )
                official_rows.append(
                    {
                        "model": p["id"],
                        "retail": p["retail"],
                        "source": (
                            f"the product's own retail row in {FROM_VERSION} (read first-hand "
                            f"2026-12-07); the product was removed from sale ({why}) but the "
                            "router menu names it"
                        ),
                    }
                )
            continue
        products.append(p)
    doc = dict(doc)
    doc["products"] = products
    doc["routes"] = routes
    doc["official_rows"] = official_rows
    doc["official_exceptions"] = exceptions
    doc["version"] = VERSION
    doc["note"] = doc["note"] + " " + NOTE
    return doc


NOTE = (
    "2026-12-14 (production-2026-12-14a; owner decisions 2026-12-13, "
    "an internal note, as amended "
    "2026-12-14 by the site build handoff: never above the official price; "
    "tools/catalog_2026_12_13.py regenerates it from 10a and the two public lists saved under "
    "tests/fixtures/prices/*_2026-12-13_subset.json): the site resells Venice and SayGM only. "
    "Retail is the maker's official row on every rate, as in 10a (the cap). Every product has "
    "a route for each of the two that carries it at or below retail on every rate and request "
    "size; a route above it is left out, and every other supplier's route is removed (the "
    "router's pinned call is built from the pick, not from a route). SayGM routes are reported "
    "(SayGM returns the cost, and the bill is capped at retail), ordered by its floor, shown at "
    "its route ceiling where that is at or below retail, cache rates included; its Gemini "
    "models are served by SayGM's miners with their own Google keys, whose logs those miners "
    "can read (allowed, labelled). Venice's private models keep zdr_endpoints (Venice's "
    "published policy); its anonymized models are passed on to the maker under Venice's "
    "account. Venice routes left out, its list above the official price: "
    + ", ".join(VENICE_ABOVE_OFFICIAL)
    + ". Removed from sale, no route at or below the official price: "
    + ", ".join(ABOVE_OFFICIAL_ONLY)
    + ". Removed, carried by neither: "
    + ", ".join(REMOVED)
    + "."
)


def main(argv: list[str]) -> None:
    cat, venice, saygm, out = argv
    doc = json.loads(pathlib.Path(cat).read_text())
    doc = step(
        doc,
        json.loads(pathlib.Path(venice).read_text())["data"],
        json.loads(pathlib.Path(saygm).read_text())["data"],
    )
    pathlib.Path(out).write_text(json.dumps(doc, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
