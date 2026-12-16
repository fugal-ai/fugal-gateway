"""The 2026-12-15 catalogue step: production-2026-12-14b -> production-2026-12-15a.

Owner decision (owner, 2026-12-15): put Grok on sale through OpenRouter at the official
price, like Gemini in production-2026-12-14b.

Why: catalogue 14a (``tools/catalog_2026_12_13.py``, ``ABOVE_OFFICIAL_ONLY``) took the two
xAI products off sale because their only Venice/SayGM supplier, Venice, lists them above
xAI's official price, and 14b (``tools/catalog_2026_12_14.py``) kept them off. OpenRouter
lists both at exactly xAI's official row (public ``GET https://openrouter.ai/api/v1/models``,
no key, read 2026-12-15 16:43 UTC; the subset is saved as
``tests/fixtures/prices/openrouter_models_2026-12-15_xai_subset.json``), long-context rates
above 200,000 prompt tokens included.

So, for exactly the two products in ``GROK``:

- the product entry is copied from production-2026-12-10a unchanged, byte for byte (the last
  catalogue that sold it), into its 10a place in the product list. Its retail row is xAI's
  official row (``retail/x-ai/<id>/xai-pricing-...``), the cap, as on every other product;
- the route ``openrouter:<pid>`` is copied from production-2026-12-10a unchanged, byte for
  byte, so the route id is the one production served until 14a. It is ``reported`` (billed at
  what OpenRouter reports, capped at retail), with no price row of its own, so the loader
  accepts it under the cap, and the OpenRouter adapter sends the official row as
  ``provider.max_price`` (which keeps OpenRouter off xAI's priority endpoints, at twice the
  official row). It goes right after the routes of the product before it in 10a's order.

Nothing else changes: the 10a zero-retention route ``openrouter:zdr:x-ai/grok-4.7`` stays
out (as Gemini's did in 14b), there is no Venice or SayGM Grok route (Venice is above the
official price, SayGM does not list Grok), and every other product, route, official row and
exception is 14b's. OpenRouter needs no suppliers-file entry: the gateway builds it in from
the environment key (``cli.build_suppliers``, ``openrouter_key_env``).

    PYTHONPATH=. python -m tools.catalog_2026_12_15 <catalog-14b.json> <catalog-10a.json> \\
        <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

FROM_VERSION = "production-2026-12-14b"
OPENROUTER_FROM = "production-2026-12-10a"
VERSION = "production-2026-12-15a"

GROK = (
    "x-ai/grok-4.7",
    "x-ai/grok-4.3",
)

NOTE = (
    "2026-12-15 (production-2026-12-15a; owner decision 2026-12-15: put Grok on sale through "
    "OpenRouter at the official price, like Gemini in 14b; tools/catalog_2026_12_15.py "
    "regenerates it from 14b and 10a): OpenRouter lists both xAI products at xAI's official "
    "row (read 2026-12-15), so they are sold again with their 10a product entry (retail = "
    "xAI's official row) and their 10a route openrouter:<id> (unchanged: reported, billed at "
    "what OpenRouter reports, capped at retail): "
    + ", ".join(GROK)
    + ". The 10a zero-retention Grok route stays out. Nothing else changes."
)


def step(doc: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
    """``doc`` (production-2026-12-14b) as production-2026-12-15a, with the Grok products
    and their OpenRouter routes of ``before`` (production-2026-12-10a)."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    assert before["version"] == OPENROUTER_FROM, before["version"]
    have = {p["id"] for p in doc["products"]}
    assert not set(GROK) & have, sorted(set(GROK) & have)
    assert not any(r["product_id"] in GROK for r in doc["routes"])
    assert not any(o["model"] in GROK for o in doc.get("official_rows", ()))
    assert not set(GROK) & set(doc.get("official_exceptions", {}))
    order = [p["id"] for p in before["products"]]
    old_products = {p["id"]: p for p in before["products"]}
    old_routes = {r["route_id"]: r for r in before["routes"]}

    products = list(doc["products"])
    routes = list(doc["routes"])
    for pid in GROK:
        p = old_products[pid]
        assert p["kind"] == "model", pid
        # Retail is the maker's official row: xAI's.
        assert p["retail"]["row_id"].startswith(f"retail/{pid}/xai-pricing-"), p["retail"]
        r = old_routes[f"openrouter:{pid}"]
        assert r["supplier_id"] == "openrouter" and r["product_id"] == pid, r
        assert r["upstream_model"] == pid and r["cost_source"] == "reported", r
        assert "price" not in r and "shown_price" not in r and not r.get("zdr_endpoints"), r
        # Its 10a place: after the nearest product before it in 10a's order that is here.
        prev = next(
            q for q in reversed(order[: order.index(pid)]) if q in {x["id"] for x in products}
        )
        products.insert([x["id"] for x in products].index(prev) + 1, p)
        # Its route: after the routes of the nearest product before it that has a route.
        routed = {x["product_id"] for x in routes}
        prev = next(q for q in reversed(order[: order.index(pid)]) if q in routed)
        last = max(i for i, x in enumerate(routes) if x["product_id"] == prev)
        routes.insert(last + 1, r)
    doc = dict(doc)
    doc["products"] = products
    doc["routes"] = routes
    doc["version"] = VERSION
    doc["note"] = doc["note"] + " " + NOTE
    return doc


def main(argv: list[str]) -> None:
    cat, before, out = argv
    doc = step(
        json.loads(pathlib.Path(cat).read_text()),
        json.loads(pathlib.Path(before).read_text()),
    )
    pathlib.Path(out).write_text(json.dumps(doc, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
