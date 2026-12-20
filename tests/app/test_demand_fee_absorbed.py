"""What the house absorbs for a never-bought account (``Run._held_to_reservation``) is
measured against the bill WITHOUT the demand fee (rule 2): an uncollected fee is margin
given up, never a house loss, so it never trips the brake sooner and never inflates the
/health absorbed figures."""

from __future__ import annotations

from types import SimpleNamespace

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier, PrincipalKind
from fugal_gateway.handlers.charge import Bill
from fugal_gateway.handlers.run import PICO_PER_MICRO, Run

COST, FEE_FREE, FEE = 40 * PICO_PER_MICRO, 50 * PICO_PER_MICRO, 30 * PICO_PER_MICRO


def stand_in(reserved: int):
    notes: list = []
    run = SimpleNamespace(
        plan=SimpleNamespace(
            purchased_ever=False,
            pay_tier=PayTier.PAID,
            hold=SimpleNamespace(reserved_pico=reserved, admitted=True),
            principal=SimpleNamespace(kind=PrincipalKind.SUPABASE),
        ),
        _billed_pico=0,
        _absorbed_full=0,
        record={},
        gw=SimpleNamespace(note_anomaly=lambda *a: notes.append(a)),
        brake_counts=lambda attempt, decision: True,
    )
    run._note_over = lambda *a: Run._note_over(run, *a)
    return run, notes


def decision(fee: int) -> Bill:
    bill = FEE_FREE + fee
    return Bill(
        usage=Usage(input_tokens=10, output_tokens=10),
        cost=Cost(COST, CostSource.REPORTED),
        charge=Charge(cost_pico=COST, bill_pico=bill, policy="market"),
        fee_pico=fee,
    )


def held(reserved: int, fee: int):
    run, notes = stand_in(reserved)
    out, counted = Run._held_to_reservation(
        run, SimpleNamespace(journal_id="r1"), SimpleNamespace(route_id="x:1"), decision(fee)
    )
    return run, out, counted


def test_a_held_back_fee_is_not_absorbed():
    # The reservation covers the fee-free bill but not the fee: billed 60 of 80.
    run, out, counted = held(60 * PICO_PER_MICRO, FEE)
    assert out.charge.bill_pico == 60 * PICO_PER_MICRO
    assert counted == 0 and run._absorbed_full == 0
    assert "absorbed_pico" not in run.record
    assert out.fee_pico <= out.charge.bill_pico


def test_a_real_loss_below_the_fee_free_bill_is_still_absorbed():
    # Billed 20: the house is short of its cost (40) by 20 and of the fee-free bill by 30.
    run, out, counted = held(20 * PICO_PER_MICRO, FEE)
    assert run._absorbed_full == FEE_FREE - 20 * PICO_PER_MICRO
    # Without a fee the same hold absorbs the same amount: the fee adds nothing to it.
    run0, _, counted0 = held(20 * PICO_PER_MICRO, 0)
    assert run0._absorbed_full == run._absorbed_full and counted0 == counted


def _all_or_nothing(reserved: int, fee: int):
    """A hotkey wallet (settles in full or not at all): its bill is held to the reservation
    and the excess recorded, fee part apart."""
    notes: list = []
    run = SimpleNamespace(
        plan=SimpleNamespace(
            purchased_ever=True,
            pay_tier=PayTier.PAID,
            hold=SimpleNamespace(reserved_pico=reserved, admitted=True),
            principal=SimpleNamespace(kind=PrincipalKind.HOTKEY),
        ),
        _billed_pico=0,
        _absorbed_full=0,
        record={},
        gw=SimpleNamespace(note_anomaly=lambda *a: notes.append(a)),
        brake_counts=lambda attempt, decision: True,
    )
    run._note_over = lambda *a: Run._note_over(run, *a)
    out, counted = Run._held_to_reservation(
        run, SimpleNamespace(journal_id="r1"), SimpleNamespace(route_id="x:1"), decision(fee)
    )
    return run, out, notes


def test_an_all_or_nothing_account_holding_back_only_the_fee_absorbs_nothing():
    run, out, notes = _all_or_nothing(60 * PICO_PER_MICRO, FEE)
    assert out.charge.bill_pico == 60 * PICO_PER_MICRO
    assert run.record == {"over_reservation_fee_pico": 20 * PICO_PER_MICRO}
    assert notes == []


def test_an_all_or_nothing_account_absorbs_only_the_fee_free_excess():
    run, out, notes = _all_or_nothing(40 * PICO_PER_MICRO, FEE)
    assert run.record["over_reservation_fee_pico"] == FEE
    assert run.record["over_reservation_pico"] == 10 * PICO_PER_MICRO  # 50 fee-free - 40
    assert notes == [("bill_over_reservation", 10 * PICO_PER_MICRO)]
    # Without a fee the same excess is all absorbed, as before.
    run0, _, notes0 = _all_or_nothing(40 * PICO_PER_MICRO, 0)
    assert run0.record == {"over_reservation_pico": 10 * PICO_PER_MICRO}
