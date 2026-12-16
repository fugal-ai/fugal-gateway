"""The 2026-12-15 zero-retention catalogue step: an OPT-IN zero-data-retention supplier for
closed models (Claude, GPT, Gemini, Grok), at or below the maker's official price.
production-2026-12-15b -> production-2026-12-15c.

Owner decisions (owner, 2026-12-15): closed models can be bought through zero-data-retention
routes whose price stays at or below the maker's official price; zero retention is OPT-IN,
not forced. So every route a product has today stays, default routing stays cheapest first,
and the zero-retention routes come as their own supplier, ``openrouter-zdr`` ("OpenRouter
(zero retention)", ``contracts.types.OPT_IN_ZDR_SUPPLIER_ID``): a buyer opts in with an API
key whose supplier list allows only it. A closed product with no such route keeps what it
has and is never shown as zero-retention.

Which routes qualify, and why only OpenRouter's:

- OpenRouter's zero-retention endpoints. Each route ``openrouter-zdr:<id>`` (catalog
  ``zdr_endpoints`` + ``zdr_providers``: every call sends ``provider.zdr`` and
  ``provider.only``) is served only while the zero-retention watch
  (``suppliers/zdr_watch.py``, ``FUGAL_GATEWAY_ZDR_WATCH_S``) keeps a fresh reading of
  OpenRouter's public list on which at least one allow-listed provider reports no safety
  retention and every endpoint at or below the official price in force. If the reading goes
  stale, only these routes go out of service.
- Venice: NOT for these models. Its list marks every Claude, GPT and Gemini model
  ``model_spec.privacy: "anonymized"`` (api.venice.ai/api/v1/models, read 2026-12-15), and
  Venice's privacy page says of that mode: "you should assume the provider is storing your
  content" and "The model provider processes your prompt under its own retention and
  privacy policies. Venice does not control this layer." (venice.ai/privacy, read
  2026-12-15; docs.venice.ai/overview/privacy: "the provider may still see the prompt").
- SayGM: NOT for these models. "Frontier models are closed models reached through an
  upstream provider" and "Do not claim ... that SayGM changes the provider's retention or
  training policy" (docs.saygm.com/security/privacy/, read 2026-12-15); its privacy policy:
  "The TEE description above does not extend to a provider's handling after content
  reaches it" (saygm.com/privacy-policy). It is also a marketplace, which is not on the
  zero-retention class whitelist (owner decision 2026-12-05, ``contracts.types.ZDR_CLASSES``).

So for each closed product (``board.is_closed_model``) this step judges OpenRouter's list
(read 2026-12-15, ``tests/fixtures/zdr/openrouter_endpoints_zdr_2026-12-15_closed.json``) by
the watch's OWN rule (``zdr_watch.verdicts``) against the product's official row:

- at least one provider qualifies: the route ``openrouter-zdr:<id>`` is ADDED after the
  product's own routes, allow-listed to the providers that qualify, ``reported`` (billed at
  what OpenRouter reports, capped at the official price), with no price row of its own;
  nothing else of the product changes;
- none qualifies: the product is left exactly as it is, and the report says why.

    PYTHONPATH=. python -m tools.catalog_2026_12_15_zdr <catalog.json> <zdr-listing.json> \\
        <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from fugal_gateway.board import is_closed_model
from fugal_gateway.catalog.prices import price_row_from_json
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    OPT_IN_ZDR_SUPPLIER_ID,
    CostSource,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.suppliers.zdr_watch import read_listing, verdicts

FROM_VERSION = "production-2026-12-15b"
VERSION = "production-2026-12-15c"
READ = "2026-12-15"
# When the listing was read: the official row in force then is what each provider is
# compared against (closed products carry no time windows; the step refuses one that does).
READ_AT = dt.datetime(2026, 12, 15, 19, 39, 19, tzinfo=dt.UTC)
SUPPLIER = OPT_IN_ZDR_SUPPLIER_ID


def route_id(pid: str) -> str:
    return f"{SUPPLIER}:{pid}"


def zdr_route(pid: str, providers: Sequence[str]) -> dict[str, Any]:
    return {
        "route_id": route_id(pid),
        "supplier_id": SUPPLIER,
        "class": "aggregator",
        "product_id": pid,
        "upstream_model": pid,
        "cost_source": "reported",
        "zdr_endpoints": True,
        "zdr_providers": sorted(providers),
    }


def _official(pid: str, p: Mapping[str, Any]) -> PriceRow:
    row = price_row_from_json(p["retail"], where=pid)
    if row.windows:
        raise SystemExit(f"{pid}: the official row has time windows; not handled by this step")
    return row.in_force(READ_AT).for_input(0)


def _per_m(pico: int | None) -> str:
    return "-" if pico is None else f"${pico / 1_000_000:g}"


def step(
    doc: dict[str, Any], listing: bytes | str, *, from_version: str = FROM_VERSION
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(the new catalogue, one report line per closed product)."""
    assert doc["version"] == from_version, (doc["version"], from_version)
    out = json.loads(json.dumps(doc))
    assert not any(r["supplier_id"] == SUPPLIER for r in out["routes"]), "already applied"
    closed = {
        p["id"]: p for p in out["products"] if p.get("kind") == "model" and is_closed_model(p["id"])
    }
    entries = read_listing(listing, set(closed))
    official = {pid: _official(pid, p) for pid, p in closed.items()}
    probes = [
        SupplierRoute(
            route_id=route_id(pid),
            supplier_id=SUPPLIER,
            cls=SupplierClass.AGGREGATOR,
            product_id=pid,
            upstream_model=pid,
            cost_source=CostSource.REPORTED,
            zdr=True,
            zdr_request=True,
        )
        for pid in closed
    ]
    found = verdicts(probes, entries, lambda r: official[r.product_id])
    report: list[dict[str, Any]] = []
    added: list[str] = []
    for pid in sorted(closed):
        off = official[pid]
        why, keep = found[route_id(pid)]
        line: dict[str, Any] = {
            "product": pid,
            "zero_retention": why is None,
            "official": {
                "in": _per_m(off.in_pico),
                "out": _per_m(off.out_pico),
                "cached_in": _per_m(off.cached_in_pico),
            },
            "routes_kept": sorted(r["route_id"] for r in out["routes"] if r["product_id"] == pid),
        }
        report.append(line)
        if why is not None:
            line["why"] = why
            continue
        eps = [e for e in entries if e["model_id"] == pid and e["provider"] in keep]
        line["providers"] = list(keep)
        line["zdr_price"] = {
            "in": _per_m(max(e["in_pico"] for e in eps)),
            "out": _per_m(max(e["out_pico"] for e in eps)),
        }
        # The new route goes right after the product's own routes (a small diff).
        last = max(i for i, r in enumerate(out["routes"]) if r["product_id"] == pid)
        out["routes"].insert(last + 1, zdr_route(pid, keep))
        added.append(pid)
    out["version"] = VERSION
    none = [line["product"] for line in report if not line["zero_retention"]]
    out["note"] = (
        str(out.get("note", ""))
        + f" {READ} ({VERSION}, tools/catalog_2026_12_15_zdr.py, owner decisions 2026-12-15: "
        "closed models through zero-data-retention routes at or below the official price, "
        f"OPT-IN): the supplier {SUPPLIER} (OpenRouter's zero-retention endpoints, route "
        f"{SUPPLIER}:<id>, allow-listed to the providers OpenRouter's public list of {READ} "
        "shows with no safety retention and at or below the official price; served only while "
        "the zero-retention watch keeps a fresh reading) is ADDED for: "
        f"{', '.join(added) or 'none'}. Every other route stays; a key opts in by allowing "
        f"only {SUPPLIER}. No zero-retention route at or below the official price, never shown "
        f"as zero-retention: {', '.join(none) or 'none'}. Venice (anonymized for these models) "
        "and SayGM (the upstream provider's own retention applies) are not zero-retention for "
        "closed models."
    )
    return out, report


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        raise SystemExit(__doc__)
    src, listing_path, dst = (pathlib.Path(a) for a in argv)
    doc = json.loads(src.read_text())
    out, report = step(doc, listing_path.read_bytes())
    for line in report:
        print(json.dumps(line))
    dst.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {dst} ({out['version']})")


if __name__ == "__main__":
    main(sys.argv[1:])
