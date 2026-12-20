"""The weekly burn's arithmetic and parsing (``fugal_gateway/credits/burn.py``): integers
only, never more burned than was collected, and the chain's answer read exactly.

Every sample response below is ILLUSTRATIVE, written from the services' documentation and
the subtensor source (``origin/mainnet``), not captured from a live service."""

from __future__ import annotations

import datetime as dt

import pytest

from fugal_gateway.auth.btauth import HotkeySigner
from fugal_gateway.chain.keys import ss58_decode
from fugal_gateway.credits import burn as B

OWNER = HotkeySigner.from_seed(bytes([7]) * 32).ss58  # stands for SubnetOwnerHotkey[70]
OTHER = HotkeySigner.from_seed(bytes([8]) * 32).ss58
NOW = dt.datetime(2026, 12, 19, 12, tzinfo=dt.UTC)
WINDOW = B.parse_window("2026-12-12T00:00:00Z", "2026-12-19T00:00:00Z", now=NOW)
TX = "0x" + "ab" * 32


def settlement(ref, *, bill, tier="paid", cls="miner", user="u1", at="2026-12-15T10:00:00+00:00"):
    return {
        "ref": ref,
        "user_id": user,
        "bill_micro": bill,
        "tier": tier,
        "supplier_class": cls,
        "created_at": at,
    }


# --------------------------------------------------------------------------- window


def test_the_window_is_half_open_utc_and_must_have_ended():
    w = B.parse_window("2026-12-12T00:00:00+01:00", "2026-12-19T00:00:00Z", now=NOW)
    assert w.start == dt.datetime(2026, 12, 11, 23, tzinfo=dt.UTC)
    assert w.contains(w.start) and not w.contains(w.end)
    assert not w.overlaps(w.end, w.end + dt.timedelta(days=7))  # back to back is fine
    with pytest.raises(B.BurnError, match="zone"):
        B.parse_window("2026-12-12T00:00:00", "2026-12-19T00:00:00Z", now=NOW)
    with pytest.raises(B.BurnError, match="after"):
        B.parse_window("2026-12-19T00:00:00Z", "2026-12-12T00:00:00Z", now=NOW)
    with pytest.raises(B.BurnError, match="future"):
        B.parse_window("2026-12-12T00:00:00Z", "2026-12-20T00:00:00Z", now=NOW)


# --------------------------------------------------------------------------- step 1


def test_only_card_credit_on_miner_routes_is_counted():
    rows = [
        settlement("gw:1", bill=1_000_000),  # paid, miner: counted
        settlement("gw:2", bill=250_000, tier="stake", user="u2"),  # the paid part of a split
        settlement("gw:3", bill=9_000_000, cls="aggregator"),  # Fugal's own supplier
        settlement("gw:4", bill=0, tier="stake"),  # wholly paid by the allowance
        settlement("gw:5", bill=0, tier="free"),
        settlement("gw:6", bill=70_000, cls=None),  # no class recorded: reported, not counted
    ]
    r = B.sum_miner_revenue(rows, WINDOW)
    assert (r.gross_bill_micro, r.rows, r.paid_rows, r.stake_rows) == (1_250_000, 2, 1, 1)
    assert r.users == ("u1", "u2")
    assert (r.unclassified_rows, r.unclassified_bill_micro) == (1, 70_000)


def test_a_row_outside_the_window_or_with_a_bad_amount_is_refused():
    with pytest.raises(B.BurnError, match="outside"):
        B.sum_miner_revenue([settlement("gw:1", bill=1, at="2026-12-19T00:00:00Z")], WINDOW)
    for bad in (-1, 1.5, True, "x"):
        with pytest.raises(B.BurnError):
            B.sum_miner_revenue([settlement("gw:1", bill=bad)], WINDOW)


def test_the_base_never_exceeds_what_was_collected():
    r = B.sum_miner_revenue([settlement("gw:1", bill=1_000_000)], WINDOW)
    debt = B.debt_micro([{"id": "u1", "credit_micro": -300_000}, {"id": "u9", "credit_micro": 5}])
    assert debt == 300_000
    c = B.collected_base(r, debt_bound=debt, override=None)
    assert (c.collected_micro, c.source) == (700_000, B.BASE_DEBT_BOUND)
    assert B.collected_base(r, debt_bound=5_000_000, override=None).collected_micro == 0
    o = B.collected_base(r, debt_bound=None, override=999_999)
    assert (o.collected_micro, o.debt_bound_micro, o.source) == (999_999, None, B.BASE_OVERRIDE)
    with pytest.raises(B.BurnError, match="beyond the bill"):
        B.collected_base(r, debt_bound=None, override=1_000_001)
    with pytest.raises(B.BurnError, match="not read"):
        B.collected_base(r, debt_bound=None, override=None)


# --------------------------------------------------------------------------- step 2

# Stripe balance transactions (illustrative shape: id, object, type, currency, amount and
# fee in cents).
TXNS = [
    {"id": "txn_1", "object": "balance_transaction", "type": "charge", "currency": "usd",
     "amount": 500, "fee": 45, "net": 455, "created": 1765900000},
    {"id": "txn_2", "object": "balance_transaction", "type": "charge", "currency": "usd",
     "amount": 2000, "fee": 88, "net": 1912, "created": 1765900100},
    {"id": "txn_3", "object": "balance_transaction", "type": "payment", "currency": "usd",
     "amount": 1000, "fee": 30, "net": 970, "created": 1765900200},
    {"id": "txn_4", "object": "balance_transaction", "type": "refund", "currency": "usd",
     "amount": -500, "fee": 0, "net": -500, "created": 1765900300},
    {"id": "txn_5", "object": "balance_transaction", "type": "charge", "currency": "eur",
     "amount": 500, "fee": 40, "net": 460, "created": 1765900400},
]  # fmt: skip


def test_the_fee_ratio_is_realized_fees_over_amounts_in_integers():
    f = B.stripe_fee_ratio(TXNS, B.FEE_SOURCE_WINDOW)
    assert (f.fee, f.amount, f.charges, f.skipped_other_currency) == (163, 3500, 3, 1)
    assert f.text() == "163/3500 (about 4.65%)"
    # A fee above the amount is clamped at 1: nothing is burned, never a negative amount.
    worst = B.stripe_fee_ratio([{**TXNS[0], "fee": 900}], B.FEE_SOURCE_WINDOW)
    assert worst.numerator == worst.amount and B.net_burn_micro(1_000_000, worst) == 0


def test_with_no_charge_in_the_window_the_trailing_30_days_are_used():
    empty = B.stripe_fee_ratio([], B.FEE_SOURCE_WINDOW)
    trailing = B.stripe_fee_ratio(TXNS, B.FEE_SOURCE_TRAILING)
    assert B.pick_fee_ratio(empty, trailing) is trailing
    full = B.stripe_fee_ratio(TXNS[:1], B.FEE_SOURCE_WINDOW)
    assert B.pick_fee_ratio(full, trailing) is full
    with pytest.raises(B.BurnError, match="assume-fee-bps"):
        B.pick_fee_ratio(empty, B.stripe_fee_ratio([], B.FEE_SOURCE_TRAILING))
    a = B.assumed_fee_ratio(350)
    assert (a.numerator, a.amount, a.source) == (350, 10_000, B.FEE_SOURCE_ASSUMED)
    with pytest.raises(B.BurnError):
        B.assumed_fee_ratio(10_001)


# --------------------------------------------------------------------------- steps 3-4


def test_the_net_is_floored_and_the_tao_rounded_down():
    f = B.stripe_fee_ratio(TXNS[:1], B.FEE_SOURCE_WINDOW)  # 45 / 500 = 9%
    assert B.net_burn_micro(1_000_000, f) == 910_000
    assert B.net_burn_micro(1_000_001, f) == 910_000  # 910000.91 floored
    # floor(gross x (1 - r)) for many values: never above, never more than 1 micro below.
    for gross in (0, 1, 7, 999_999, 123_456_789):
        net = B.net_burn_micro(gross, f)
        assert net * 500 <= gross * 455 < (net + 1) * 500
    assert B.tao_rao_for(910_000, 400_000_000) == 2_275_000  # $0.91 at $400 a TAO
    assert B.tao_rao_for(1, 3) == 333_333_333  # rounded down
    with pytest.raises(B.BurnError):
        B.tao_rao_for(1, 0)


def test_the_limit_is_the_spot_price_plus_slippage_rounded_up():
    assert B.limit_price(4_000_000, 200) == 4_080_000
    assert B.limit_price(3_333_333, 200) == 3_400_000  # 3399999.66 rounded up
    assert B.limit_price(4_000_000, 0) == 4_000_000
    with pytest.raises(B.BurnError):
        B.limit_price(0, 200)


def test_money_text_is_exact():
    assert B.usd_text(12_345_678) == "12.345678" and B.usd_text(5) == "0.000005"
    assert B.tao_text(2_275_000) == "0.002275000" and B.tao_text(10**9) == "1.000000000"
    assert B.parse_usd_micro("412.5") == 412_500_000
    assert B.parse_usd_micro("1.0000005") == 1_000_000
    assert B.parse_usd_micro("1.0000005", round_up=True) == 1_000_001
    for bad in ("", "-1", "1e3", "abc", "1.2.3"):
        with pytest.raises(B.BurnError):
            B.parse_usd_micro(bad)


def _plan(**kw) -> B.BurnPlan:
    r = B.sum_miner_revenue([settlement("gw:1", bill=1_000_000)], WINDOW)
    c = B.collected_base(r, debt_bound=0, override=None)
    f = B.stripe_fee_ratio(TXNS[:1], B.FEE_SOURCE_WINDOW)
    burn = B.net_burn_micro(c.collected_micro, f)
    fields = dict(
        window=WINDOW,
        revenue=r,
        collected=c,
        fees=f,
        burn_micro=burn,
        tao_usd_micro=400_000_000,
        tao_usd_source="--tao-usd",
        tao_rao=B.tao_rao_for(burn, 400_000_000),
        limit_rao_per_alpha=4_080_000,
        limit_source="--limit-price",
        hotkey=OWNER,
        hotkey_source="--hotkey",
    )
    fields.update(kw)
    return B.BurnPlan(**fields)


def test_the_printed_call_names_every_argument_exactly():
    plan = _plan()
    assert plan.fee_deducted_micro == 90_000
    cmd = B.btcli_command(plan)
    assert cmd.startswith("btcli stake burn --network finney --netuid 70 ")
    assert "--amount-tao 0.002275000 --limit-price 4080000 --hotkey " + OWNER in cmd
    assert B.extrinsic_arguments(plan) == [
        ("hotkey: AccountId32", OWNER),
        ("netuid: u16", "70"),
        ("amount: u64 (rao)", "2275000"),
        ("limit: Option<u64> (rao per alpha)", "Some(4080000)"),
    ]
    text = "\n".join(B.render_plan(plan))
    assert "TO BURN (USD)       $0.910000" in text and "add_stake_burn" in text
    assert "holds no key and signs nothing" in text


# --------------------------------------------------------------------------- step 5


# One block as the SDK decodes it (illustrative): extrinsic 0 the timestamp, 1 the burn;
# events in the {"extrinsic_idx", "event": {"module_id", "event_id", "attributes"}} shape.
def block(attrs, *, idx=1, extra=()):
    return B.BlockRecord(
        number=9_800_000,
        extrinsic_hashes=["0x" + "11" * 32, TX],
        events=[
            {"phase": "ApplyExtrinsic", "extrinsic_idx": 0,
             "event": {"module_id": "System", "event_id": "ExtrinsicSuccess", "attributes": {}}},
            {"phase": "ApplyExtrinsic", "extrinsic_idx": idx,
             "event": {"module_id": "SubtensorModule", "event_id": "StakeAdded",
                       "attributes": [OWNER, OWNER, 2_275_000, 560_000_000, 70, 0]}},
            {"phase": "ApplyExtrinsic", "extrinsic_idx": idx,
             "event": {"module_id": "SubtensorModule", "event_id": "AddStakeBurn",
                       "attributes": attrs}},
            *extra,
        ],
    )  # fmt: skip


NAMED = {"netuid": 70, "hotkey": OWNER, "amount": 2_275_000, "alpha": 560_000_000}


@pytest.mark.parametrize(
    "attrs",
    [
        NAMED,
        [70, OWNER, 2_275_000, 560_000_000],  # positional, the event's field order
        {**NAMED, "hotkey": "0x" + ss58_decode(OWNER).hex()},  # raw account bytes as hex
        {**NAMED, "hotkey": list(ss58_decode(OWNER))},  # ... or as a list of ints
    ],
)
def test_the_burn_event_is_found_by_its_extrinsic_hash(attrs):
    e = B.find_burn_event(block(attrs), TX.upper().replace("0X", "0x"))
    assert e == B.BurnEvent(70, OWNER, 2_275_000, 560_000_000, 1)


def test_a_phase_shaped_event_record_is_read_too():
    record = {"phase": {"ApplyExtrinsic": 1}, "module_id": "SubtensorModule",
              "event_id": "AddStakeBurn", "attributes": NAMED}  # fmt: skip
    b = B.BlockRecord(9_800_000, ["0x" + "11" * 32, TX], [record])
    assert B.find_burn_event(b, TX).alpha_rao == 560_000_000


def test_a_missing_or_failed_burn_is_refused():
    with pytest.raises(B.BurnError, match="not in block"):
        B.find_burn_event(block(NAMED), "0x" + "cd" * 32)
    with pytest.raises(B.BurnError, match="0 SubtensorModule.AddStakeBurn"):
        B.find_burn_event(block(NAMED, idx=0), TX)  # the event belongs to another extrinsic
    event = {"module_id": "SubtensorModule", "event_id": "AddStakeBurn", "attributes": NAMED}
    twice = {"extrinsic_idx": 1, "event": event}
    with pytest.raises(B.BurnError, match="2 SubtensorModule.AddStakeBurn"):
        B.find_burn_event(block(NAMED, extra=[twice]), TX)
    with pytest.raises(B.BurnError, match="32-byte"):
        B.find_burn_event(block(NAMED), "0x1234")


def test_the_plan_round_trips_and_a_bad_one_is_refused():
    plan = _plan()
    line = next(x for x in B.render_plan(plan) if x.startswith("PLAN-JSON "))
    planned = B.parse_plan(line)
    assert planned == B.parse_plan(B.plan_json(plan))
    assert (planned.gross_bill_micro, planned.stripe_fee_deducted_micro) == (1_000_000, 90_000)
    assert (planned.usd_burned_micro, planned.tao_rao, planned.hotkey) == (
        910_000,
        2_275_000,
        OWNER,
    )
    import json

    bad = json.loads(B.plan_json(plan))
    for change in ({"schema": "x"}, {"usd_burned_micro": 910_001}, {"hotkey": "nope"}):
        with pytest.raises(B.BurnError):
            B.parse_plan(json.dumps({**bad, **change}))


def test_the_batch_row_holds_the_planned_dollars_and_the_chain_amounts():
    planned = B.parse_plan(B.plan_json(_plan()))
    event = B.find_burn_event(block(NAMED), TX)
    row = B.batch_row(planned, event, block=9_800_000, tx_hash=TX, owner_hotkey=OWNER)
    assert row == {
        "window_from": "2026-12-12T00:00:00Z",
        "window_to": "2026-12-19T00:00:00Z",
        "gross_bill_micro": 1_000_000,
        "stripe_fee_deducted_micro": 90_000,
        "usd_burned_micro": 910_000,
        "tao_swapped_rao": 2_275_000,
        "alpha_burned_rao": 560_000_000,
        "block_number": 9_800_000,
        "extrinsic_hash": TX,
    }
    # alpha_burn_batches' check constraint (fugal-web tok/1-schema).
    assert row["stripe_fee_deducted_micro"] <= row["gross_bill_micro"]
    assert row["usd_burned_micro"] <= row["gross_bill_micro"] - row["stripe_fee_deducted_micro"]
    # Less TAO than planned is recorded as spent; more is refused.
    less = B.BurnEvent(70, OWNER, 2_000_000, 1, 1)
    assert (
        B.batch_row(planned, less, block=1, tx_hash=TX, owner_hotkey=OWNER)["tao_swapped_rao"]
        == 2_000_000
    )
    with pytest.raises(B.BurnError, match="more than the planned"):
        B.batch_row(planned, B.BurnEvent(70, OWNER, 2_275_001, 1, 1), block=1, tx_hash=TX,
                    owner_hotkey=OWNER)  # fmt: skip
    with pytest.raises(B.BurnError, match="owner hotkey"):
        B.batch_row(planned, event, block=1, tx_hash=TX, owner_hotkey=OTHER)
    with pytest.raises(B.BurnError, match="netuid 71"):
        B.batch_row(planned, B.BurnEvent(71, OWNER, 1, 1, 1), block=1, tx_hash=TX,
                    owner_hotkey=OWNER)  # fmt: skip


def test_refunds_and_disputes_are_counted_and_taken_off_the_base():
    dispute = {"type": "adjustment", "reporting_category": "dispute", "currency": "usd",
               "amount": -250}  # fmt: skip
    won = {**dispute, "reporting_category": "dispute_reversal", "amount": 250}
    other = {"type": "adjustment", "reporting_category": "other_adjustment",
             "currency": "usd", "amount": -999}  # fmt: skip
    assert B.stripe_refunds_micro([*TXNS, dispute, won, other]) == (7_500_000, 2)
    r = B.sum_miner_revenue([settlement("gw:1", bill=10_000_000)], WINDOW)
    c = B.collected_base(r, debt_bound=1_000_000, override=None, refunds_micro=7_500_000)
    assert (c.collected_micro, c.refunds_micro) == (1_500_000, 7_500_000)
    o = B.collected_base(r, debt_bound=None, override=5_000_000, refunds_micro=7_500_000)
    assert o.collected_micro == 0


def test_recorded_batches_that_overlap_are_found():
    batches = [
        {"window_from": "2026-12-05T00:00:00+00:00", "window_to": "2026-12-12T00:00:00+00:00"},
        {"window_from": "2026-12-18T00:00:00+00:00", "window_to": "2026-12-25T00:00:00+00:00"},
    ]
    assert B.overlapping(WINDOW, batches) == [batches[1]]
