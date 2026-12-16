"""After joining the sealed stack (#41) with receipts (#40): the kill switch AND the receipt
code both survive (review B2). The control process's snapshot carries the billing epoch and,
with the switch off, no worker; the serving supplier is built with both the switch file and
the receipts mode."""

from __future__ import annotations

import json

from fugal_gateway.registry import supply_switch
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier

from .world import build_loop


def _snapshot(loop) -> dict:
    return json.loads((loop.tmp / "miners" / "registry_snapshot.json").read_text())


async def test_the_kill_switch_and_the_billing_epoch_are_both_in_the_snapshot(tmp_path):
    loop = build_loop(tmp_path, env={"FUGAL_GATEWAY_MINER_RECEIPTS": "required"})
    try:
        worker = await loop.make_active()
        doc = _snapshot(loop)
        assert [w["worker_id"] for w in doc["workers"]] == [worker]
        assert isinstance(doc.get("epoch_index"), int)  # receipts: the epoch to stamp
        off = supply_switch.off_path(str(loop.tmp / "miners"))
        supply_switch.switch_off(off, "drill")
        await loop.snapshot()
        doc = _snapshot(loop)
        assert doc["workers"] == [] and isinstance(doc.get("epoch_index"), int)
        supplier = next(s for s in loop.gw.suppliers.values() if isinstance(s, MinerRelaySupplier))
        assert supplier.off_path == off and supplier.receipts == "required"
        assert supplier.routes() == ()  # the switch, read by the serving side itself
        supply_switch.switch_on(off)
        await loop.snapshot()
        assert [w["worker_id"] for w in _snapshot(loop)["workers"]] == [worker]
    finally:
        await loop.aclose()
