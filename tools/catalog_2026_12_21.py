"""The 2026-12-21 catalogue step: production-2026-12-19a -> production-2026-12-21a.

SayGM's public model list (``GET https://api.saygm.com/v1/models``, read 2026-12-21 03:35
UTC, no key; saved whole as tests/fixtures/prices/saygm_models_2026-12-21.json) no longer
lists four of the upstream ids our SayGM routes send. The 2026-12-19 read had already left
them out. In production a miner's SayGM provider check asked for one of them
(``claude-haiku-5-5``), SayGM answered 503, and all 27 of the miner's SayGM offers were
held back until the stale ones were withdrawn by hand.

So, for exactly the four products in ``GONE``:

- the route ``saygm:<pid>`` is removed, so Fugal's own traffic never tries a route SayGM
  does not serve (the same treatment as the seven Gemini routes in
  ``tools/catalog_2026_12_14.py``; put a route back in a later step once SayGM lists the
  model again);
- the ``saygm`` entry of each is removed from the miner model-id file
  (``deploy/miner-model-ids.production.json``, ``FUGAL_GATEWAY_MINER_MODEL_IDS``), so the
  gateway has no SayGM model id for them: a miner's SayGM offer of one is refused at
  evaluation as ``no_catalog_model_id_for_provider`` and makes no route.

The products, their retail rows and every other route (Venice, OpenRouter) stay exactly as
they are. No product is mapped to a differently named SayGM model (``claude-fable-5`` is
not ``claude-fable-5.2``): serving a model other than the one named is a correctness
failure. No product is added and no price is invented.

    PYTHONPATH=. python -m tools.catalog_2026_12_21 <catalog-19a.json> \\
        <miner-model-ids-19a.json> tests/fixtures/prices/saygm_models_2026-12-21.json \\
        <out-catalog.json> <out-miner-model-ids.json>

Nothing here calls a network.
"""

from __future__ import annotations

import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from typing import Any

FROM_VERSION = "production-2026-12-19a"
VERSION = "production-2026-12-21a"
SAYGM_READ = "2026-12-21T03:35Z"

# product id -> the SayGM upstream id SayGM no longer lists. The step checks that these are
# exactly the SayGM ids missing from the list.
GONE: Mapping[str, str] = {
    "anthropic/claude-haiku-5.5": "claude-haiku-5-5",
    "anthropic/claude-sonnet-5.5": "claude-sonnet-5-5",
    "anthropic/claude-fable-5.2": "claude-fable-5-2",
    "anthropic/claude-sonnet-4.6": "claude-sonnet-4-6",
}

NOTE = (
    "2026-12-21 (production-2026-12-21a, tools/catalog_2026_12_21.py): SayGM's public model "
    f"list read {SAYGM_READ} (and already on 2026-12-19) no longer lists "
    + ", ".join(sorted(GONE.values()))
    + ", so the SayGM routes of "
    + ", ".join(GONE)
    + " are removed (a miner's SayGM provider check on claude-haiku-5-5 answered 503 in "
    "production). The products and their other routes are unchanged; the SayGM entries of "
    "the four are removed from the miner model-id file too, so a miner cannot offer them "
    "through SayGM. A later step puts a route back once SayGM lists the model again."
)


def saygm_ids(listing: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(str(m["id"]) for m in listing)


def step(doc: dict[str, Any], listed: frozenset[str]) -> dict[str, Any]:
    """``doc`` (production-2026-12-19a) as production-2026-12-21a."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    out = json.loads(json.dumps(doc))
    missing = {
        r["product_id"]: r["upstream_model"]
        for r in out["routes"]
        if r["supplier_id"] == "saygm" and r["upstream_model"] not in listed
    }
    assert missing == dict(GONE), sorted(set(missing.items()) ^ set(GONE.items()))
    out["routes"] = [
        r for r in out["routes"] if not (r["supplier_id"] == "saygm" and r["product_id"] in GONE)
    ]
    for pid in GONE:  # every product keeps at least one route: it stays on sale
        assert any(r["product_id"] == pid for r in out["routes"]), pid
    out["version"] = VERSION
    out["note"] = out["note"] + " " + NOTE
    return out


def model_ids_step(ids: dict[str, Any], listed: frozenset[str]) -> dict[str, Any]:
    """The miner model-id file without a SayGM id SayGM no longer lists (exactly ``GONE``);
    every other entry, and the order of the rest, unchanged."""
    out = json.loads(json.dumps(ids))
    saygm = out["saygm"]
    missing = {pid: mid for pid, mid in saygm.items() if mid not in listed}
    assert missing == dict(GONE), sorted(set(missing.items()) ^ set(GONE.items()))
    out["saygm"] = {pid: mid for pid, mid in saygm.items() if pid not in GONE}
    return out


def main(argv: list[str]) -> None:
    cat, ids, saygm, out_cat, out_ids = argv
    listed = saygm_ids(json.loads(pathlib.Path(saygm).read_text())["data"])
    doc = step(json.loads(pathlib.Path(cat).read_text()), listed)
    pathlib.Path(out_cat).write_text(json.dumps(doc, indent=1) + "\n")
    new_ids = model_ids_step(json.loads(pathlib.Path(ids).read_text()), listed)
    pathlib.Path(out_ids).write_text(json.dumps(new_ids, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
