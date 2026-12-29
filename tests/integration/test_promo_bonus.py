"""The promo bonus from the setting to the signed ledger (finalizer/promo.py): a buyer who
has bought credit is served by a miner in an epoch the setting names, and the published
ledger pays the miner the stated share more than the journal row's earning. Outside the
named epochs the same request pays exactly its earning."""

from __future__ import annotations

import json

import pytest

from fugal_gateway import control
from fugal_gateway.contracts.money import pico_to_nano_earning
from fugal_gateway.finalizer import check_artifact
from fugal_gateway.finalizer import promo as promo_mod
from fugal_gateway.finalizer.artifact import AGGREGATED, UPLOAD_ORDER
from fugal_gateway.finalizer.promo import PromoBonus

from .world import BLOCKS_PER_EPOCH, MODEL, NETUID, build_loop

SETTING = "FUGAL_GATEWAY_MINER_PROMO_BONUS"


STANDING = "FUGAL_GATEWAY_MINER_STANDING_BONUS"


async def _served_and_published(tmp_path, setting: str, standing: str = ""):
    """One paid miner answer in epoch 2, then epoch 2's ledger. Returns (the journal row,
    the ledger's earnings in nanodollars, the control's parsed bonus)."""
    loop = build_loop(tmp_path, env={SETTING: setting, STANDING: standing})
    try:
        await loop.make_active()
        loop.paid()
        answer = await loop.ask(MODEL)
        assert answer.status_code == 200, answer.text
        meta = answer.json()["fugal"]
        assert meta["supplier"] == "miner"
        await loop.snapshot()  # the pool gate reads the open epoch with the bonus in force
        loop.chain.advance(3 * BLOCKS_PER_EPOCH - loop.chain.finalized_head().block + 5)
        assert await loop.job(control.JOB_FINALIZER)
        root = loop.tmp / "ledger" / "inference" / "v1" / "e00000002"
        files = {name: (root / name).read_bytes() for name in UPLOAD_ORDER}
        health = await loop.control_health()
        shown = health["finalizer"]["promo_bonus"]
        want = loop.ctx.miners.finalizer.config.bonus
        if want.bp:
            assert shown == {
                "bp": want.bp,
                "first_epoch": want.first_epoch,
                "last_epoch": want.last_epoch,
            }
        else:
            assert shown is None
        shown_standing = health["finalizer"]["standing_bonus"]
        if want.standing_bp:
            assert shown_standing == {
                "bp": want.standing_bp,
                "first_epoch": want.standing_first_epoch,
            }
        else:
            assert shown_standing is None
        public_key = bytes.fromhex(health["finalizer"]["public_key"])
        summary = check_artifact(files, public_key=public_key, netuid=NETUID, epoch_index=2)
        (ledger_row,) = [json.loads(line) for line in files[AGGREGATED].splitlines()]
        assert summary["total_earnings_ndollars"] == ledger_row["earnings_ndollars"]
        row = loop.row(meta["request_id"])
        return row, ledger_row["earnings_ndollars"], loop.ctx.miners.finalizer.config.bonus
    finally:
        await loop.aclose()


@pytest.fixture
def no_floor(monkeypatch):
    # The world's answer collects a fraction of a cent, under the $0.0005 floor.
    monkeypatch.setattr(promo_mod, "BONUS_MIN_COLLECTED_MICRO", 0)


async def test_an_answer_under_the_floor_earns_no_bonus_end_to_end(tmp_path):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "1000:2:2")
    assert bonus.bp_for(2) == 1000
    assert row["collected_micro"] == row["bill_micro"] < promo_mod.BONUS_MIN_COLLECTED_MICRO
    assert ledger_nd == pico_to_nano_earning(row["miner_earn_pico"]) > 0


async def test_the_snapshot_job_gives_the_pool_gate_the_head_epoch(tmp_path, monkeypatch):
    """With the epoch left out the gate would count the bonus always (the safe side), so a
    run that is over would still close the pool early: the epoch must reach it."""
    seen: list[int | None] = []
    real = control.MinerControl.pool_state

    def recording(self, now, epoch=None):
        seen.append(epoch)
        return real(self, now, epoch)

    monkeypatch.setattr(control.MinerControl, "pool_state", recording)
    loop = build_loop(tmp_path, env={SETTING: "1000:2:2"})
    try:
        await loop.make_active()
        assert seen and seen[-1] == 2  # the world's finalized head is in epoch 2
        first_written = dict(loop.ctx.miners.epoch_first_written_ms)
        assert list(first_written) == [2]  # recorded as before, once the snapshot is built
    finally:
        await loop.aclose()


async def test_an_epoch_the_setting_names_pays_the_bonus(tmp_path, no_floor):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "1000:2:2")
    assert bonus == PromoBonus(bp=1000, first_epoch=2, last_epoch=2)
    assert (row["pay_tier"], row["purchased_ever"], row["state"]) == ("paid", 1, "settled")
    assert row["collected_micro"] == row["bill_micro"] and not row["stake_micro"]
    earning = row["miner_earn_pico"]
    assert earning > 0
    assert ledger_nd == pico_to_nano_earning(earning + earning * 1000 // 10_000)
    assert ledger_nd > pico_to_nano_earning(earning)
    # The journal's own rule is untouched: the row's earning is still within its bill.
    assert earning <= row["bill_pico"]


async def test_an_epoch_the_setting_does_not_name_pays_the_earning(tmp_path, no_floor):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "1000:3:9")
    assert bonus.bp_for(2) == 0 and bonus.bp_for(3) == 1000
    assert ledger_nd == pico_to_nano_earning(row["miner_earn_pico"]) > 0


async def test_no_setting_is_no_bonus(tmp_path, no_floor):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "")
    assert bonus == PromoBonus()
    assert ledger_nd == pico_to_nano_earning(row["miner_earn_pico"]) > 0


# ------------------------------------------------------------ the standing bonus (12-29)


async def test_a_standing_bonus_pays_after_the_promo_run_ends(tmp_path, no_floor):
    # The promo ran 0..1; the standing bonus starts at 2: epoch 2 pays 1100 bp.
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "1000:0:1", "1100:2")
    assert bonus.bp_for(1) == 1000 and bonus.bp_for(2) == 1100
    earning = row["miner_earn_pico"]
    assert ledger_nd == pico_to_nano_earning(earning + earning * 1100 // 10_000)


async def test_the_promo_wins_over_the_standing_bonus_in_its_run(tmp_path, no_floor):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "1000:2:2", "1100:0")
    earning = row["miner_earn_pico"]
    assert ledger_nd == pico_to_nano_earning(earning + earning * 1000 // 10_000)


async def test_a_standing_bonus_not_yet_started_pays_nothing(tmp_path, no_floor):
    row, ledger_nd, bonus = await _served_and_published(tmp_path, "", "1100:3")
    assert ledger_nd == pico_to_nano_earning(row["miner_earn_pico"]) > 0
