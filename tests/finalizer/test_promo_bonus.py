"""The promo bonus on miner pay (finalizer/promo.py; owner decision 2026-12-23): in the
epochs the setting names, a request a customer paid in full with bought credit earns its
miner a stated share more in the ledger. Everything else earns exactly as before."""

from __future__ import annotations

import base64
import json
from dataclasses import replace

import pytest

from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.finalizer import FinalizerConfig, check_artifact
from fugal_gateway.finalizer.artifact import aggregate, effective_earn_pico, ledger_earn_pico
from fugal_gateway.finalizer.promo import (
    BONUS_MIN_COLLECTED_MICRO,
    MAX_BONUS_BP,
    MAX_RUN_EPOCHS,
    PromoBonus,
    PromoBonusError,
    bonus_pico,
    parse_bonus,
    qualifies,
)
from fugal_gateway.finalizer.receipts import BUNDLE_ORDER, RECEIPTS, RECEIPTS_MANIFEST
from fugal_gateway.registry.ramp import RAMP_MIN_COLLECTED_MICRO

from .helpers import ALICE, BOB, NETUID, journal_row, serve

TD = "ab" * 32
DOLLAR_PICO = 10**12


def bought(earn_pico: int = DOLLAR_PICO // 1000, **change) -> dict:
    """A settled miner row a customer paid in full with bought credit ($0.001 by default)."""
    row = journal_row(earn_pico=earn_pico)
    row.update(pay_tier="paid", purchased_ever=1, stake_micro=0)
    row.update(change)
    return row


# ------------------------------------------------------------------------- the setting


def test_the_setting_is_bp_first_epoch_last_epoch():
    assert parse_bonus("") == parse_bonus(None) == parse_bonus("  ") == PromoBonus()
    assert parse_bonus("1000:27300:27579") == PromoBonus(1000, 27300, 27579)
    assert parse_bonus(" 500:7:7 ") == PromoBonus(500, 7, 7)


@pytest.mark.parametrize(
    "text",
    [
        "1000",  # no epochs: there is no bonus without an end
        "1000:5",
        "1000:5:6:7",
        "0:5:6",  # no bonus is the empty setting
        "1000:6:5",  # ends before it starts
        f"{MAX_BONUS_BP + 1}:5:6",
        "10000:5:6",  # a slip for 1000 must not double every miner's pay
        "-5:5:6",
        "10.5:5:6",
        "1000:a:6",
        "1000:5:",
        "١٠٠٠:5:6",  # digits, but not ASCII
    ],
)
def test_a_setting_that_cannot_be_used_is_refused(text):
    with pytest.raises(PromoBonusError):
        parse_bonus(text)


def test_the_largest_bonus_is_twenty_percent():
    assert parse_bonus(f"{MAX_BONUS_BP}:5:6").bp == MAX_BONUS_BP == 2_000
    with pytest.raises(PromoBonusError):
        PromoBonus(bp=MAX_BONUS_BP + 1, first_epoch=5, last_epoch=6)


def test_the_bonus_is_paid_from_the_first_epoch_through_the_last():
    b = PromoBonus(bp=1000, first_epoch=10, last_epoch=12)
    assert [b.bp_for(e) for e in (0, 9, 10, 11, 12, 13)] == [0, 0, 1000, 1000, 1000, 0]
    assert b.bp_for(None) == 1000  # an unknown epoch counts the bonus
    assert PromoBonus().bp_for(11) == PromoBonus().bp_for(None) == 0


def test_a_run_is_at_most_thirty_days_of_epochs():
    assert MAX_RUN_EPOCHS == 600
    assert parse_bonus("1000:27400:27999") == PromoBonus(1000, 27400, 27999)  # 600 epochs
    for text in ("1000:27400:28000", "1000:27400:274000"):  # 601; a digit too many
        with pytest.raises(PromoBonusError, match="run longer"):
            parse_bonus(text)


def test_the_pool_gate_counts_the_bonus_of_the_head_epoch_or_the_one_before():
    b = PromoBonus(bp=1000, first_epoch=10, last_epoch=12)
    got = [b.bp_for_open_rows(e) for e in (0, 9, 10, 12, 13, 14)]
    assert got == [0, 0, 1000, 1000, 1000, 0]  # 13: epoch 12's rows may still be open
    assert b.bp_for_open_rows(None) == 1000
    assert PromoBonus().bp_for_open_rows(11) == PromoBonus().bp_for_open_rows(None) == 0


def test_a_bonus_outside_the_limits_is_refused_whoever_asks():
    """The setting is checked when it is parsed; these are the functions under it."""
    for bad in (-1, MAX_BONUS_BP + 1, 10_000, 1000.0, True):
        with pytest.raises(PromoBonusError):
            bonus_pico(bought(), 10**9, bad)
        with pytest.raises(PromoBonusError):
            ledger_earn_pico(bought(), bad)
    with pytest.raises(PromoBonusError):
        aggregate([bought()], epoch_id="e10", epoch_index=10, bonus_bp=MAX_BONUS_BP + 1)
    assert ledger_earn_pico(bought(), MAX_BONUS_BP) == 1_200_000_000


def test_the_control_setting_is_checked_at_start():
    assert MinerConfig.from_env({}).promo_bonus == ""
    cfg = MinerConfig.from_env({"FUGAL_GATEWAY_MINER_PROMO_BONUS": "1000:10:12"})
    assert parse_bonus(cfg.promo_bonus) == PromoBonus(1000, 10, 12)
    with pytest.raises(ConfigError, match="PROMO_BONUS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_PROMO_BONUS": "10000:10:12"})


def test_a_finalizer_config_takes_only_a_parsed_bonus():
    assert FinalizerConfig(netuid=NETUID).bonus == PromoBonus()
    with pytest.raises(ValueError, match="bonus"):
        FinalizerConfig(netuid=NETUID, bonus="1000:10:12")


# ------------------------------------------------------- the standing bonus (2026-12-29)


def test_the_standing_setting_is_bp_first_epoch_with_no_end():
    assert parse_bonus("", "1100:27475") == PromoBonus(standing_bp=1100, standing_first_epoch=27475)
    both = parse_bonus("1000:27195:27474", " 1100:27475 ")
    assert both == PromoBonus(1000, 27195, 27474, 1100, 27475)
    assert both.any and PromoBonus(standing_bp=5).any and not PromoBonus().any


@pytest.mark.parametrize(
    "text", ["1100", "1100:5:6", "0:5", "x:5", "1100:-5", f"{MAX_BONUS_BP + 1}:5", "1100:٥"]
)
def test_a_standing_setting_that_cannot_be_used_is_refused(text):
    with pytest.raises(PromoBonusError):
        parse_bonus("", text)


def test_the_production_handover_promo_then_standing_never_stacks():
    b = parse_bonus("1000:27195:27474", "1100:27475")
    got = [b.bp_for(e) for e in (27194, 27195, 27474, 27475, 27476, 10**9)]
    assert got == [0, 1000, 1000, 1100, 1100, 1100]
    assert b.bp_for(None) == 1100  # unknown epoch: the larger, the safe side for the gate
    # The gate, at the first standing epoch's head, still counts 27474's open rows: max.
    assert b.bp_for_open_rows(27475) == 1100
    assert b.bp_for_open_rows(27474) == 1000


def test_a_standing_bonus_that_overlaps_the_run_is_replaced_by_the_promo_in_it():
    b = PromoBonus(bp=1000, first_epoch=10, last_epoch=12, standing_bp=500, standing_first_epoch=5)
    assert [b.bp_for(e) for e in (4, 5, 9, 10, 12, 13)] == [0, 500, 500, 1000, 1000, 500]
    assert b.bp_for_open_rows(13) == 1000  # epoch 12's rows may still be open


def test_the_standing_control_setting_is_checked_at_start():
    assert MinerConfig.from_env({}).standing_bonus == ""
    cfg = MinerConfig.from_env({"FUGAL_GATEWAY_MINER_STANDING_BONUS": "1100:27475"})
    assert parse_bonus("", cfg.standing_bonus).standing_bp == 1100
    with pytest.raises(ConfigError, match="STANDING_BONUS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_STANDING_BONUS": "1100:1:2"})
    with pytest.raises(ConfigError, match="STANDING_BONUS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_STANDING_BONUS": "20001:1"})


def test_a_standing_epoch_pays_the_bonus_in_the_rows_and_in_the_leaves(env):
    files, a, b = _publish(env, PromoBonus(standing_bp=1100, standing_first_epoch=10))
    assert _earned(files) == {ALICE: 1_110_000, BOB: 1_000_000}
    leaves = {
        leaf["request_id"]: leaf["earnings_ndollars"]
        for leaf in map(json.loads, files[RECEIPTS].splitlines())
    }
    assert leaves == {a: 1_110_000, b: 1_000_000}
    check_artifact(files, public_key=env.signer.public_key, netuid=NETUID)


# --------------------------------------------------------------------- what qualifies


def test_a_request_paid_in_full_with_bought_credit_qualifies():
    assert qualifies(bought())


@pytest.mark.parametrize(
    "change",
    [
        {"pay_tier": "stake"},  # paid from a lock allowance
        {"pay_tier": "free"},
        {"stake_micro": 1},  # any part from a lock allowance
        {"purchased_ever": 0},  # starter credit
        {"purchased_ever": None},  # unknown: not a purchaser
        {"state": "rejected"},
        {"state": "abandoned"},
        {"collected_micro": 999},  # the buyer's credit did not cover the bill
        {"collected_micro": None},
        {"bill_micro": None},
    ],
)
def test_anything_else_does_not(change):
    row = bought(**change)
    assert not qualifies(row)
    assert bonus_pico(row, 10**9, 1000) == 0


def test_the_smallest_bill_that_qualifies_is_the_ramps_own_floor():
    assert BONUS_MIN_COLLECTED_MICRO == RAMP_MIN_COLLECTED_MICRO == 500
    assert qualifies(bought(bill_micro=500, collected_micro=500))
    assert not qualifies(bought(bill_micro=499, collected_micro=499))


def test_a_stake_micro_of_none_is_no_allowance():
    """Rows settled before the column existed carry NULL: on the paid tier that is credit."""
    assert qualifies(bought(stake_micro=None))


# ------------------------------------------------------------------------- the amount


def test_the_bonus_is_a_share_of_the_effective_earning_rounded_down():
    row = bought(earn_pico=1_000_000_009)
    assert effective_earn_pico(row) == 1_000_000_009
    assert bonus_pico(row, 1_000_000_009, 1000) == 100_000_000  # .9 of a pico is dropped
    assert ledger_earn_pico(row, 1000) == 1_100_000_009
    assert ledger_earn_pico(row, 500) == 1_050_000_009


def test_no_bonus_is_exactly_the_effective_earning():
    for row in (bought(), bought(purchased_ever=0), bought(collected_micro=400)):
        assert ledger_earn_pico(row) == ledger_earn_pico(row, 0) == effective_earn_pico(row)
    assert bonus_pico(bought(), 10**9, 0) == 0
    assert bonus_pico(bought(), 0, 1000) == 0


def test_a_row_that_earns_nothing_gets_no_bonus():
    for row in (bought(state="rejected"), bought(earn_pico=0), bought(bill_micro=None)):
        assert ledger_earn_pico(row, 1000) == 0


def test_a_row_whose_earning_was_withheld_gets_no_bonus():
    """The receipts step zeroes ``miner_earn_pico`` on a row without a receipt."""
    row = bought()
    row["miner_earn_pico"] = 0
    assert ledger_earn_pico(row, 1000) == 0


def test_the_rows_add_the_bonus_before_rounding_to_a_nanodollar_per_request():
    # 1,500 pico at 10%: 1,650 pico -> 1 nanodollar each; two requests -> 2, not 3.
    small = [bought(earn_pico=1_500, bill_micro=1000, collected_micro=1000) for _ in range(2)]
    (row,) = aggregate(small, epoch_id="e10", epoch_index=10, bonus_bp=1000)
    assert row["earnings_ndollars"] == 2
    # 9,500 pico at 10%: 10,450 pico -> 10 nanodollars (9 without the bonus).
    edge = [bought(earn_pico=9_500, bill_micro=1000, collected_micro=1000)]
    assert aggregate(edge, epoch_id="e10", epoch_index=10)[0]["earnings_ndollars"] == 9
    (row,) = aggregate(edge, epoch_id="e10", epoch_index=10, bonus_bp=1000)
    assert row["earnings_ndollars"] == 10


def test_only_qualifying_requests_in_a_group_carry_the_bonus():
    rows = [
        bought(),  # $0.001 -> $0.0011
        bought(purchased_ever=0),  # starter credit: $0.001
        bought(pay_tier="stake", stake_micro=1000),  # a lock allowance: $0.001
        bought(state="rejected"),  # served, but billing refused the charge: unpaid
    ]
    (row,) = aggregate(rows, epoch_id="e10", epoch_index=10, bonus_bp=1000)
    assert row["earnings_ndollars"] == 1_100_000 + 1_000_000 + 1_000_000
    assert row["successful_requests"] == 4
    (plain,) = aggregate(rows, epoch_id="e10", epoch_index=10)
    assert plain["earnings_ndollars"] == 3_000_000
    # Counts and tokens are the same with and without a bonus.
    assert {k: v for k, v in row.items() if k != "earnings_ndollars"} == {
        k: v for k, v in plain.items() if k != "earnings_ndollars"
    }


# ---------------------------------------------------------------- a whole epoch's ledger


def _receipt(journal, rid, stamp, hotkey):
    journal.record_receipt(
        rid,
        epoch_stamp=stamp,
        miner_hotkey=hotkey,
        td_pubkey=TD,
        payload_b64=base64.b64encode(f"payload-{rid}".encode()).decode(),
        signature_b64=base64.b64encode(b"s" * 64).decode(),
    )


def _publish(env, bonus: PromoBonus):
    """Epoch 10 with one bought-credit request (ALICE) and one starter-credit request
    (BOB), each $0.001 and each with a receipt, published under ``bonus``."""
    env.config = replace(env.config, bonus=bonus)
    j = env.journal
    a = serve(j, hotkey=ALICE, earn_pico=DOLLAR_PICO // 1000, purchased_ever=True)
    b = serve(j, hotkey=BOB, earn_pico=DOLLAR_PICO // 1000, purchased_ever=False)
    _receipt(j, a, 10, ALICE)
    _receipt(j, b, 10, BOB)
    fin = env.finalizer()
    fin.receipts_bundle = True
    fin.relays_for = lambda pairs: {}
    env.head_to(1100)
    result = fin.tick()
    assert result.ok, result.actions()
    files = env.store.stored(env.epoch_id(10))
    for name in BUNDLE_ORDER:
        files[name] = env.store.get(f"inference/v1/{env.epoch_id(10)}/{name}")
    return files, a, b


def _earned(files) -> dict[str, int]:
    rows = [json.loads(x) for x in files["aggregated.jsonl"].splitlines()]
    return {r["miner_hotkey"]: r["earnings_ndollars"] for r in rows}


def test_an_epoch_in_the_run_pays_the_bonus_in_the_rows_and_in_the_leaves(env):
    files, a, b = _publish(env, PromoBonus(bp=1000, first_epoch=10, last_epoch=10))
    summary = check_artifact(files, public_key=env.signer.public_key, netuid=NETUID)
    assert _earned(files) == {ALICE: 1_100_000, BOB: 1_000_000}
    assert summary["total_earnings_ndollars"] == 2_100_000
    leaves = {
        leaf["request_id"]: leaf["earnings_ndollars"]
        for leaf in map(json.loads, files[RECEIPTS].splitlines())
    }
    assert leaves == {a: 1_100_000, b: 1_000_000}
    # What the validator holds each miner to: its leaves' sum is its rows' sum.
    miners = {m["miner_hotkey"]: m for m in json.loads(files[RECEIPTS_MANIFEST])["miners"]}
    assert {h: m["earnings_ndollars"] for h, m in miners.items()} == _earned(files)


@pytest.mark.parametrize(
    "bonus",
    [
        PromoBonus(),
        PromoBonus(bp=1000, first_epoch=11, last_epoch=20),  # not started
        PromoBonus(bp=1000, first_epoch=1, last_epoch=9),  # over
    ],
)
def test_an_epoch_outside_the_run_pays_what_it_always_did(env, bonus):
    files, a, b = _publish(env, bonus)
    assert _earned(files) == {ALICE: 1_000_000, BOB: 1_000_000}
    leaves = [json.loads(x)["earnings_ndollars"] for x in files[RECEIPTS].splitlines()]
    assert leaves == [1_000_000, 1_000_000]


def test_without_receipts_the_bonus_is_paid_the_same_way(env):
    env.config = replace(env.config, bonus=PromoBonus(bp=500, first_epoch=10, last_epoch=10))
    serve(env.journal, hotkey=ALICE, earn_pico=DOLLAR_PICO // 1000, purchased_ever=True)
    serve(env.journal, hotkey=BOB, earn_pico=DOLLAR_PICO // 1000)  # purchase unknown
    env.head_to(1100)
    assert env.finalizer().tick().ok
    assert _earned(env.store.stored(env.epoch_id(10))) == {ALICE: 1_050_000, BOB: 1_000_000}


# ----------------------------------------------------------------------- late epochs


def _late_then_carried(env, bonus: PromoBonus) -> dict[str, int]:
    """Epoch 10's request (ALICE) misses its cutoff and is carried into epoch 11's ledger
    with epoch 11's own request (BOB). Both are bought-credit requests of $0.001."""
    env.config = replace(env.config, bonus=bonus)
    serve(env.journal, hotkey=ALICE, earn_pico=DOLLAR_PICO // 1000, purchased_ever=True)
    env.head_to(1150)  # past epoch 10's cutoff (1120) before the job ever runs
    job = env.finalizer()
    assert (10, "late") in job.tick().actions()
    serve(env.journal, hotkey=BOB, earn_pico=DOLLAR_PICO // 1000, purchased_ever=True)
    env.head_to(1200)
    assert job.tick().ok
    files = env.store.stored(env.epoch_id(11))
    assert json.loads(files["epoch_summary.json"])["carried_from"] == [env.epoch_id(10)]
    return _earned(files)


def test_a_late_epoch_takes_the_bonus_of_the_ledger_that_pays_it(env):
    # The run starts at 11: epoch 10's carried request is paid with the bonus too.
    got = _late_then_carried(env, PromoBonus(bp=1000, first_epoch=11, last_epoch=11))
    assert got == {ALICE: 1_100_000, BOB: 1_100_000}


def test_a_late_last_epoch_of_a_run_is_paid_without_the_bonus(env):
    # The run ended at 10: carried into 11's ledger, its request earns no bonus.
    got = _late_then_carried(env, PromoBonus(bp=1000, first_epoch=10, last_epoch=10))
    assert got == {ALICE: 1_000_000, BOB: 1_000_000}
