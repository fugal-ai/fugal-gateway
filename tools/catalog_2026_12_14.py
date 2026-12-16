"""The 2026-12-14 catalogue step: production-2026-12-14a -> production-2026-12-14b.

Owner decision (2026-12-14): "keep Gemini on OpenRouter and release".

Why: catalogue 14a (``tools/catalog_2026_12_13.py``) sells the seven Gemini products only
through SayGM (Venice's Gemini list is above the maker's official price, so its routes were
left out). The paid route probe of 2026-12-14 (``tools/probe_new_routes.py`` at commit
8d1c585, owner-approved; evidence in the workspace repo,
`an internal note`) found SayGM
rejects every Gemini request, 7 of 7 ("The model provider on this route rejected the
request"). Releasing 14a as built would take every Gemini model off sale.

So, for exactly the seven products in ``GEMINI``:

- the route ``openrouter:<pid>`` is copied from production-2026-12-10a unchanged, byte for
  byte: the same route id production serves today, so the route probe treats it as not new.
  It is ``reported`` (billed at what OpenRouter reports, capped at retail), with no price row
  of its own, so the loader accepts it under the cap;
- the ``saygm:<pid>`` route is removed (it fails). Put it back in a later step once SayGM
  serves Gemini (a fresh probe passes).

Nothing else changes: retail stays the maker's official row; Gemma 4 stays off sale; the
OpenRouter zero-retention route and the Cheaper Inference routes of 10a stay out; every other
route is 14a's. OpenRouter needs no suppliers-file entry: the gateway builds it in from the
environment key (``cli.build_suppliers``, ``openrouter_key_env``).

    PYTHONPATH=. python -m tools.catalog_2026_12_14 <catalog-14a.json> <catalog-10a.json> \\
        <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

FROM_VERSION = "production-2026-12-14a"
OPENROUTER_FROM = "production-2026-12-10a"
VERSION = "production-2026-12-14b"

GEMINI = (
    "google/gemini-3.5-flash-lite",
    "google/gemini-4-hydrogen",
    "google/gemini-4-neon",
    "google/gemini-4-carbon",
    "google/gemini-3.8-flash",
    "google/gemini-3.1-flash-lite",
    "google/gemini-3.1-pro-preview",
)

NOTE = (
    "2026-12-14 (production-2026-12-14b; owner decision 2026-12-14: keep Gemini on "
    "OpenRouter and release; tools/catalog_2026_12_14.py regenerates it from 14a and 10a): "
    "the paid route probe of 2026-12-14 found SayGM rejects every Gemini request (7 of 7), so "
    "the seven Gemini products are sold through their 10a route openrouter:<id> again "
    "(unchanged: reported, billed at what OpenRouter reports, capped at retail) and their "
    "SayGM routes are removed until SayGM serves Gemini (a later step puts them back): "
    + ", ".join(GEMINI)
    + ". Nothing else changes."
)


def step(doc: dict[str, Any], before: dict[str, Any]) -> dict[str, Any]:
    """``doc`` (production-2026-12-14a) as production-2026-12-14b, with the OpenRouter
    Gemini routes of ``before`` (production-2026-12-10a)."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    assert before["version"] == OPENROUTER_FROM, before["version"]
    products = {p["id"] for p in doc["products"]}
    assert set(GEMINI) <= products, sorted(set(GEMINI) - products)
    old = {r["route_id"]: r for r in before["routes"]}
    routes = []
    replaced = set()
    for r in doc["routes"]:
        pid = r["product_id"]
        if pid in GEMINI:
            # 14a sells each Gemini product through SayGM only: its place in the list goes
            # to the 10a OpenRouter route, copied unchanged.
            assert r["route_id"] == f"saygm:{pid}", r["route_id"]
            o = old[f"openrouter:{pid}"]
            assert o["supplier_id"] == "openrouter" and o["product_id"] == pid, o
            routes.append(o)
            replaced.add(pid)
            continue
        routes.append(r)
    assert replaced == set(GEMINI), sorted(set(GEMINI) ^ replaced)
    doc = dict(doc)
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
