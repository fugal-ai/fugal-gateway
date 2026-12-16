"""Run by tests/ledger/test_compat_with_main.py with the PREVIOUS build's ``fugal_gateway``
first on the path: open a journal written by this build and operate it. Prints JSON.
Standard library plus whatever that build imports; no network."""

from __future__ import annotations

import json
import sys

from ulid import ULID

import fugal_gateway
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.ledger.journal import SCHEMA_VERSION, SqliteJournal

path, existing = sys.argv[1], sys.argv[2:]
out: dict = {"module": fugal_gateway.__file__, "schema_version": SCHEMA_VERSION}
retail = PriceRow(in_pico=3_000_000, out_pico=15_000_000, row_id="row-7", sha256="ab" * 32)
who = Principal(user_id="u-old", kind=PrincipalKind.API_KEY, key_id="k", tier=TrustTier.ALL)
miner = SupplierRoute(
    route_id="miner:w9:m",
    supplier_id="miner",
    cls=SupplierClass.MINER,
    product_id="vendor/model-a",
    upstream_model="vendor/model-a",
    cost_source=CostSource.PRICED,
    price=retail.discounted(1000),
    miner_hotkey="5" + "H" * 47,
    worker_id="w9",
)
usage = Usage(input_tokens=100, output_tokens=10)
j = SqliteJournal(path)
try:
    # The rows this build wrote are readable, in every state.
    out["existing_states"] = sorted({j.get(r)["state"] for r in existing})
    # The old build writes its own rows: open -> usage_known -> settled, and an abandon.
    ids = [str(ULID()) for _ in range(3)]
    for rid in ids:
        j.open(JournalOpen(rid, who, "vendor/model-a", miner, PayTier.PAID, retail=retail))
    earn = 1_000_000
    j.usage_known(
        ids[0],
        usage,
        Cost(earn, CostSource.PRICED),
        Charge(cost_pico=earn, bill_pico=earn, miner_earn_pico=earn, policy="market"),
    )
    j.begin_billing(ids[0])
    j.settled(ids[0], 5_000)
    j.abandon(ids[1], "test")
    j.usage_known(
        ids[2],
        usage,
        Cost(earn, CostSource.PRICED),
        Charge(cost_pico=earn, bill_pico=earn, miner_earn_pico=earn, policy="market"),
    )
    j.rejected(ids[2], "test")
    out["new_states"] = [j.get(r)["state"] for r in ids]
    out["unsettled"] = len(j.unsettled(0))
    out["expired"] = len(j.expire_open())
    out["counts"] = {k: v for k, v in j.counts().items() if isinstance(v, int)}
    rows = j.unassigned_miner_rows()
    out["unassigned"] = len(rows)
    n = j.assign_epoch(7, [r["request_id"] for r in rows])
    out["assigned"] = n
    out["epoch_rows"] = len(j.epoch_rows(7))
    out["new_ids"] = ids
finally:
    j.close()
print(json.dumps(out))
