"""The 2026-12-23 catalogue step: production-2026-12-21a -> production-2026-12-23b.

Owner decision (owner, 2026-12-23): sell the "obliterated" open-weight models Venice hosts:
copies of an open model with its refusal behaviour removed, published by the Hugging Face
organisation OBLITERATUS. Venice lists two. This step adds ONE of them
(``obliteratus/deepseek-v4.1-flash-1214-obliterated``) and holds the other (below).

For the product in ``NEW``:

- a NEW product, named for what it is, never for its base model: an obliterated copy is a
  different set of weights, and selling it under the base model's id would be serving a
  model other than the one named (the rule of ``tools/catalog_2026_12_21.py``);
- one route, ``venice:<pid>``, ``priced`` at Venice's public list (every rate it
  publishes), with ``zdr_endpoints`` because Venice marks it ``private`` (kept on Venice's
  published policy, not checked by us), as for Venice's other private models
  (``tools/catalog_2026_12_13.py``);
- **retail is Venice's list price on the day it was read, not a maker's official price.**
  DeepSeek does not sell this copy and its publisher sells no API we could find, so there
  is no official price for it. It is the first named product whose retail row is a host's
  list (row id ``retail/<pid>/venice-list-...``). Three things follow, and the release must
  handle each (docs/SUPPLIERS.md says how):

  1. the bill is still never above retail, but "the official price" on the price list
     means Venice's list for this product, and the site and the Terms must say so;
  2. Fugal's own route bills exactly what Venice charges (the markup is capped at retail):
     no margin;
  3. **if Venice raises its price, the price refresh holds the new price and the gateway
     keeps selling at this row, below cost** (``pricefeed`` rule 3; a ``/health`` problem
     says so), until a release raises retail or takes the product off sale. If Venice cuts
     its price the route follows, and ``list`` stays at this row.

What the step checks against Venice's list (a saved copy, no network): the model is
listed, not offline, not beta, ``private``, flagged ``uncensored``, has no deprecation,
takes tools, publishes only the rates the row carries, and its ``modelSource`` is the
Hugging Face repository named here. It writes the model's precision into the product's
context note.

The miner model-id file (``deploy/miner-model-ids.production.json``) gets the product
under ``venice`` only, with the id the site's own Venice route sends, as for every other
Venice route: a miner may offer it through Venice. It gets NO ``openrouter`` or ``saygm``
entry: neither lists this model, so there is no id to send (the first product left out of
the ``openrouter`` section, which until now named every product by its own id).

Nothing else changes in the catalogue: no other product, route, official row or exception.

**Held, not added: Venice's other one, ``obliteratus-kimi-k3-1-pro``** (a four-bit copy of
Kimi K3.1 Pro; Venice lists it ``fp4``, its card says MXFP4). Two reasons, both for the
owner:

- *Licence.* Its repository's licence (Lysios Community Model License v1.0, read
  2026-12-23) grants no commercial use; it counts "selling ... access" and "providing
  hosted inference, an API" as commercial, requires a licence signed by both Lysios
  Engineering and Venice, and lets Venice alone host commercially, for a 90-day term from
  Venice's first offer (2026-12-14). Whether reselling Venice's API needs that permission
  is a question for Venice, not one this step can settle.
- *Price.* Venice's public changelog shows its price at $2 / $10 at launch (12-14), $1 / $5
  (12-15), $2 / $10 (12-17), $1 / $5 (12-21). A retail row at the low price sells below
  cost at every rise (point 3 above). If it is added later, make its retail Kimi K3.1 Pro's
  official row ($2 / $10, cached $0.20): Venice's price has never been above it.

Known limits of the product added (docs/SUPPLIERS.md): a request that sets a reasoning
effort is refused (Venice's entry carries no reasoning map, and Venice is its only route),
so it runs at Venice's default effort.

The paid check of the new route (``tools/probe_new_routes.py``) was run on 2026-12-23 with
the owner's approval: it answered with the model asked for.

    PYTHONPATH=. python -m tools.catalog_2026_12_23 <catalog-21a.json> \\
        <miner-model-ids-21a.json> tests/fixtures/prices/venice_models_2026-12-23_subset.json \\
        <out-catalog.json> <out-miner-model-ids.json>

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from decimal import ROUND_CEILING, Decimal
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from fugal_gateway.contracts.money import PriceRow

FROM_VERSION = "production-2026-12-21a"
VERSION = "production-2026-12-23b"
READ = "2026-12-23"
VENICE_READ = "2026-12-23T19:36Z"
FIXTURE = "tests/fixtures/prices/venice_models_2026-12-23_subset.json"

# product id -> what it is. ``venice`` is Venice's model id; ``source`` the weights'
# repository (Venice's ``modelSource`` must name it); ``precision`` what Venice's list says
# (``capabilities.quantization``); ``window`` the context window the model card states, or
# None with the reason; ``base`` the model it was made from.
NEW: Mapping[str, Mapping[str, Any]] = {
    "obliteratus/deepseek-v4.1-flash-1214-obliterated": {
        "venice": "deepseek-v4-1-flash-1214-unrestricted",
        "source": "https://huggingface.co/OBLITERATUS/DeepSeek-V4.1-Flash-1214-OBLITERATED",
        "precision": "fp8",
        "window": None,
        "base": "DeepSeek V4.1 Flash 1214 (deepseek-ai/DeepSeek-V4.1-Flash-1214)",
        "card": "the card (read 2026-12-23, revision f02b60a): a finetune of "
        "deepseek-ai/DeepSeek-V4.1-Flash-1214, tagged fp8, MIT licence; it states no "
        "context window and no maximum output",
    },
}

# Venice's other obliterated model, deliberately NOT added (module docstring): the step
# refuses to run if it ever appears in NEW without this being revisited.
HELD = {"obliteratus-kimi-k3-1-pro": "licence and price swings; the owner decides"}

PRECISION_WORDS = {"fp8": "an eight-bit copy (fp8)"}

NOTE = (
    f"2026-12-23 ({VERSION}, tools/catalog_2026_12_23.py; owner decision 2026-12-23): one "
    "new product, an obliterated open-weight model Venice hosts ("
    + ", ".join(NEW)
    + "), with one Venice route priced at Venice's public list read "
    + VENICE_READ
    + ". Its retail row is Venice's list price on that day: DeepSeek does not sell this copy, "
    "so there is no official price. Venice's other obliterated model "
    "(obliteratus-kimi-k3-1-pro) is held for the owner: its licence grants no commercial use "
    "and Venice changed its price three times in a week. Nothing else changes."
)


def pico_usd(usd_per_million: Any) -> int:
    """USD per million tokens -> picodollars per token, rounded UP."""
    d = Decimal(str(usd_per_million)) * Decimal(1_000_000)
    return int(d.to_integral_value(rounding=ROUND_CEILING))


def _row(row_id: str, pricing: Mapping[str, Any]) -> PriceRow:
    """Venice's list for one model as a catalogue row, through the catalogue's own JSON
    form so the hash is the loader's. Only the three rates these two models publish."""
    extra = set(pricing) - {"input", "output", "cache_input"}
    if extra:  # a write rate or a long-context tier would need its field here
        raise SystemExit(f"{row_id}: Venice publishes rates this step does not carry: {extra}")
    row = PriceRow(
        in_pico=pico_usd(pricing["input"]["usd"]),
        out_pico=pico_usd(pricing["output"]["usd"]),
        cached_in_pico=pico_usd(pricing["cache_input"]["usd"]),
        row_id=row_id,
    )
    return price_row_from_json(price_row_to_json(row), where=row_id)


def check_listing(pid: str, what: Mapping[str, Any], model: Mapping[str, Any]) -> None:
    """What must be true of Venice's entry for the product to be sold as described."""
    spec, mid = model["model_spec"], what["venice"]
    caps = spec["capabilities"]
    problems = [
        text
        for bad, text in (
            (model["id"] != mid, "another id"),
            (spec.get("offline"), "offline"),
            (spec.get("betaModel"), "a beta model"),
            (spec.get("privacy") != "private", f"privacy {spec.get('privacy')!r}"),
            (spec.get("uncensored") is not True, "not flagged uncensored"),
            ("deprecation" in spec, "deprecated"),
            (spec.get("modelSource") != what["source"], "another source repository"),
            (caps.get("quantization") != what["precision"], "another precision"),
            (caps.get("supportsFunctionCalling") is not True, "no tools"),
            (caps.get("supportsE2EE") is not False, "an end-to-end encrypted model"),
        )
        if bad
    ]
    if problems:
        raise SystemExit(f"{pid}: Venice's entry {mid} is not as expected: {problems}")


def product(pid: str, what: Mapping[str, Any], model: Mapping[str, Any]) -> dict[str, Any]:
    spec = model["model_spec"]
    served, out = int(spec["availableContextTokens"]), int(spec["maxCompletionTokens"])
    words = PRECISION_WORDS[what["precision"]]
    note = (
        f"an obliterated copy (refusal behaviour removed) of {what['base']}, published by "
        f"OBLITERATUS; {words}; {what['card']}. Sold through Venice: on 2026-12-23 neither "
        "OpenRouter's nor SayGM's public list had this model (SayGM lists a differently named "
        f"uncensored copy, not checked to be these weights). Retail is Venice's list price "
        f"({FIXTURE}, read {VENICE_READ}): DeepSeek does not sell this copy, so there is no "
        "official price"
    )
    context: dict[str, Any] = {
        "window_tokens": what["window"],
        "max_output_tokens": None,
        "source": what["source"],
        "read": READ,
        "missing": "the model card states no maximum output; Venice's list gives "
        f"maxCompletionTokens {out:,} for its copy (the product's max_output_tokens)"
        if what["window"] is not None
        else "the model card states neither a context window nor a maximum output; Venice's "
        f"list gives availableContextTokens {served:,} and maxCompletionTokens {out:,} for "
        "its copy (served_window_tokens and the product's max_output_tokens)",
        "note": note,
    }
    if what["window"] is None:
        context["served_window_tokens"] = served
        context["served_note"] = (
            f"Venice's public model list, read {VENICE_READ} (saved as {FIXTURE}): "
            f"{what['venice']} availableContextTokens {served:,}; it is the product's only "
            "route"
        )
    elif served != what["window"]:
        raise SystemExit(f"{pid}: Venice serves {served:,}, the card says {what['window']:,}")
    return {
        "id": pid,
        "kind": "model",
        "retail": price_row_to_json(_row(f"retail/{pid}/venice-list-{READ}", spec["pricing"])),
        "caps": ["stream", "tools"],
        "max_output_tokens": out,
        "tools_allowance_tokens": 0,
        "context": context,
    }


def route(pid: str, what: Mapping[str, Any], model: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "route_id": f"venice:{pid}",
        "supplier_id": "venice",
        "class": "aggregator",
        "product_id": pid,
        "upstream_model": what["venice"],
        "cost_source": "priced",
        "price": price_row_to_json(
            _row(f"est/venice/{pid}/models-{READ}", model["model_spec"]["pricing"])
        ),
        "zdr_endpoints": True,
    }


def step(doc: dict[str, Any], listing: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``doc`` (production-2026-12-21a) as production-2026-12-23b."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    out = json.loads(json.dumps(doc))
    listed = {str(m["id"]): m for m in listing}
    have = {p["id"] for p in out["products"]}
    used = {r["upstream_model"] for r in out["routes"] if r["supplier_id"] == "venice"}
    for pid, what in NEW.items():
        assert pid not in have, pid
        if what["venice"] in HELD:
            raise SystemExit(f"{pid}: {what['venice']} is held: {HELD[what['venice']]}")
        assert what["venice"] not in used, what["venice"]  # no product already sells it
        model = listed.get(what["venice"])
        if model is None:
            raise SystemExit(f"{pid}: Venice's list has no {what['venice']}")
        check_listing(pid, what, model)
        out["products"].append(product(pid, what, model))
        out["routes"].append(route(pid, what, model))
    out["version"] = VERSION
    out["note"] = out["note"] + " " + NOTE
    return out


def model_ids_step(ids: dict[str, Any]) -> dict[str, Any]:
    """The miner model-id file with the new product under ``venice`` (appended); every
    other provider's section, and the rest of Venice's, unchanged."""
    out = json.loads(json.dumps(ids))
    for pid, what in NEW.items():
        for provider, rows in out.items():
            assert pid not in rows, (provider, pid)
        out["venice"][pid] = what["venice"]
    return out


def main(argv: list[str]) -> None:
    cat, ids, venice, out_cat, out_ids = argv
    listing = json.loads(pathlib.Path(venice).read_text())["data"]
    doc = step(json.loads(pathlib.Path(cat).read_text()), listing)
    pathlib.Path(out_cat).write_text(json.dumps(doc, indent=1) + "\n")
    new_ids = model_ids_step(json.loads(pathlib.Path(ids).read_text()))
    pathlib.Path(out_ids).write_text(json.dumps(new_ids, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
