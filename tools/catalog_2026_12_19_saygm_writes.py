"""The 2026-12-19 catalogue step: production-2026-12-15d -> production-2026-12-19a.

SayGM's cache-write rates on the base tier. The 13a step (``tools/catalog_2026_12_13.py``)
read only SayGM's 5-minute write key (``cache_write_5m_per_mtok_ndollars``, which SayGM
publishes for Anthropic models), so the 8 OpenAI models SayGM lists with a single write rate
(``cache_write_per_mtok_ndollars``: 1.25 x input, OpenAI's own ratio) got rows with no base
write rate, and a row without one bills a write at the input rate (``PriceRow.write_rate``).
The 15d step added SayGM's long-context tier with the right fallback, so those rows had a
write rate above the threshold and none below it.

For every SayGM route, this step gives the ordering row (``price``) and the shown row
(``shown_price``) each write rate SayGM publishes for that model and the row does not
state yet, from the SAME list the rows were built from (``SAYGM_READ``, saved as
tests/fixtures/prices/saygm_models_2026-12-13_subset.json; the floor for ``price``, the
route ceiling for ``shown_price``). A changed row gets the suffix ``-write`` on its id and a
new hash. Nothing else changes: a row whose other rates are not that list's, or that
already states a different write rate, stops the step instead of being rewritten.

What reads the new rates (2026-12-19): the cheapest-route guard of a lock allowance
(``billing.rate_guard``, which is why it matters: Fugal's floor on these routes was the input
rate for writes), and a SayGM answer that carries no usable cost (then the call is costed on
the row, ``suppliers.base.compute_cost``) and the reported-above-row check of
``/health``. A SayGM answer's bill uses SayGM's reported cost, capped at the official row.

    PYTHONPATH=. python -m tools.catalog_2026_12_19_saygm_writes <catalog-15d.json> \\
        tests/fixtures/prices/saygm_models_2026-12-13_subset.json <out.json>

Nothing here calls a network.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import sys
from collections.abc import Iterable, Mapping
from typing import Any

from fugal_gateway.catalog.prices import price_row_from_json, price_row_to_json
from tools.catalog_2026_12_13 import above_cap, pico_ndollars, saygm_write_rates

FROM_VERSION = "production-2026-12-15d"
VERSION = "production-2026-12-19a"
SAYGM_READ = "2026-12-13"  # the SayGM list the 13a and 15d steps built the rows from
SUFFIX = "-write"

# The products whose SayGM rows gain a write rate (both rows: price and shown_price). The
# step checks it finds exactly these.
CHANGED = (
    "openai/gpt-6-luna",
    "openai/gpt-6.1-terra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "openai/gpt-5.6-sol",
    "openai/gpt-5.6-terra",
    "openai/gpt-5.6-luna",
)


def _with_writes(
    row_json: Mapping[str, Any], dims: Mapping[str, Any], where: str
) -> dict[str, Any] | None:
    """``row_json`` with each write rate ``dims`` publishes that it lacks, under a new id;
    None when it lacks none."""
    row = price_row_from_json(row_json, where=where)
    g = lambda k: None if dims.get(k) is None else pico_ndollars(dims[k])  # noqa: E731
    listed = (
        g("input_per_mtok_ndollars"),
        g("output_per_mtok_ndollars"),
        g("cache_read_per_mtok_ndollars"),
    )
    # The row must be this list's row (the same rates), so the added rate belongs with it.
    assert (row.in_pico, row.out_pico, row.cached_in_pico) == listed, (where, listed)
    write, write_1h = saygm_write_rates(dims)
    changes: dict[str, int] = {}
    for field, published in (("cache_write_pico", write), ("cache_write_1h_pico", write_1h)):
        have = getattr(row, field)
        if published is None:
            continue
        if have is None:
            changes[field] = published
        else:
            assert have == published, (where, field, have, published)  # never rewritten
    if not changes:
        return None
    new = dataclasses.replace(row, row_id=row.row_id + SUFFIX, **changes)
    return price_row_to_json(new)  # the hash recomputed from the content


def step(doc: dict[str, Any], saygm: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``doc`` (production-2026-12-15d) as production-2026-12-19a."""
    assert doc["version"] == FROM_VERSION, doc["version"]
    out = json.loads(json.dumps(doc))
    sby = {m["id"]: m for m in saygm}
    retail = {
        p["id"]: price_row_from_json(p["retail"], where=p["id"])
        for p in out["products"]
        if p.get("retail") is not None
    }
    changed: dict[str, set[str]] = {}
    for r in out["routes"]:
        if r["supplier_id"] != "saygm":
            continue
        listed = sby[r["upstream_model"]]
        blocks = (
            ("price", listed["pricing"]["dimensions"]),
            ("shown_price", ((listed.get("price_range") or {}).get("route_ceiling") or {}).get(
                "dimensions"
            )),
        )  # fmt: skip
        for key, dims in blocks:
            if key not in r:
                continue
            assert dims is not None, (r["route_id"], key)
            new = _with_writes(r[key], dims, f"{r['route_id']} {key}")
            if new is None:
                continue
            # Still at or below the official row on every rate and request size.
            above = above_cap(price_row_from_json(new), retail[r["product_id"]])
            assert above is None, (r["route_id"], key, above)
            r[key] = new
            changed.setdefault(r["product_id"], set()).add(key)
    assert set(changed) == set(CHANGED), sorted(set(changed) ^ set(CHANGED))
    assert all(v == {"price", "shown_price"} for v in changed.values()), changed
    out["version"] = VERSION
    out["note"] = out["note"] + " " + NOTE
    return out


NOTE = (
    "2026-12-19 (production-2026-12-19a, tools/catalog_2026_12_19_saygm_writes.py): the SayGM "
    "rows of "
    + ", ".join(CHANGED)
    + " (price and shown_price) take the base-tier cache-write rate SayGM publishes for them "
    f"(cache_write_per_mtok_ndollars, 1.25 x input; SayGM's list of {SAYGM_READ}, the list "
    "the rows were built from). The 13a step read only SayGM's 5-minute write key, so these "
    "rows billed a cache write at the input rate below the long-context threshold. Row ids "
    f"gain the suffix {SUFFIX}; no other rate or row changes."
)


def main(argv: list[str]) -> None:
    cat, saygm, out = argv
    doc = step(
        json.loads(pathlib.Path(cat).read_text()),
        json.loads(pathlib.Path(saygm).read_text())["data"],
    )
    pathlib.Path(out).write_text(json.dumps(doc, indent=1) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
