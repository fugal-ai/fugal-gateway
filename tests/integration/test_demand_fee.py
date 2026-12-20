"""Rule 2 of tokenomics v8 end to end, in the whole loop of ``world.py`` (the serving gateway
and the control process built by the command line's own builders, one journal, one miner
state directory): a card buyer's miner answer is settled; when control closes the epoch it
records the buyers' earnings, computes u and writes it; the serving process freezes that u
on the next request and bills the fee. The demand fee alone never touches miner supply:
the snapshot stays version 4 (no lockers' and buyers' switches)."""

from __future__ import annotations

import json
import pathlib

from fugal_gateway.billing.demand_fee import PPB, fee_pico
from fugal_gateway.contracts.money import apply_markup
from fugal_gateway.credits import demand as D

from .test_credits_miners import close_epoch_2
from .world import MODEL, build_loop

FEE_ENV = {"FUGAL_GATEWAY_DEMAND_FEE": "1"}


async def test_control_measures_u_and_serve_bills_it_on_the_next_request(tmp_path):
    loop = build_loop(tmp_path, env=FEE_ENV)
    try:
        miners = loop.ctx.miners
        # The switch opens the lock records but not the pool's two switches.
        assert miners.lock_store is not None and miners.stake_switches is False
        assert miners.demand is not None and loop.gw.demand is not None
        await loop.make_active()
        snapshot = json.loads(pathlib.Path(miners.miners.snapshot_path).read_text())
        assert snapshot["version"] == 4 and "buyers_open" not in snapshot.get("pool", {})

        loop.paid()
        first = await loop.ask(MODEL)
        assert first.status_code == 200, first.text
        row1 = loop.row(first.json()["fugal"]["request_id"])
        assert row1["supplier_class"] == "miner" and row1["pay_tier"] == "paid"
        # No file from control yet: admitted with u = 0, today's bill exactly.
        assert row1["demand_u_ppb"] == 0
        base1 = min(row1["official_pico"], apply_markup(row1["cost_pico"], row1["markup_bp"]))
        assert row1["bill_pico"] == base1

        await close_epoch_2(loop)
        rec = miners.lock_store.epoch(2)
        assert rec is not None and rec.buyers_earned_ndollars > 0
        assert rec.lockers_reserve_ndollars == 0  # no lock: no day record, no reserve
        path = D.demand_path(miners.miners.state_dir)
        doc = json.loads(pathlib.Path(path).read_text())
        assert 0 < doc["u_ppb"] <= PPB and doc["through_epoch"] == 2
        assert doc["u_ppb"] == miners.demand.u_ppb()
        health = await loop.control_health()
        assert health["demand_fee"]["u_ppb"] == doc["u_ppb"]
        assert health["demand_fee"]["last_error"] is None

        loop.gw.demand._at = None  # serve's 30 s read cache: read the new file now
        second = await loop.ask(MODEL)
        assert second.status_code == 200, second.text
        row2 = loop.row(second.json()["fugal"]["request_id"])
        assert row2["demand_u_ppb"] == doc["u_ppb"]
        base2 = min(row2["official_pico"], apply_markup(row2["cost_pico"], row2["markup_bp"]))
        fee = fee_pico(base2, row2["official_pico"], doc["u_ppb"], 5_000)
        assert row2["bill_pico"] == base2 + fee
        assert row2["miner_earn_pico"] == row1["miner_earn_pico"]
    finally:
        await loop.aclose()


async def test_without_the_switch_control_writes_no_demand_file(tmp_path):
    loop = build_loop(tmp_path)
    try:
        miners = loop.ctx.miners
        assert miners.demand is None and loop.gw.demand is None
        assert not pathlib.Path(D.demand_path(miners.miners.state_dir)).exists()
        assert "demand_fee" not in await loop.control_health()
        loop.paid()
        await loop.make_active()
        r = await loop.ask(MODEL)
        assert r.status_code == 200, r.text
        assert loop.row(r.json()["fugal"]["request_id"])["demand_u_ppb"] is None
    finally:
        await loop.aclose()
