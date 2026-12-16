"""The starter credit (fugal-web 2026-12-04) through the whole gateway: the journal records
whether the account had ever bought credit when the request was admitted
(``account_state.purchased_ever``), and nothing a buyer is charged, nothing selected and
nothing reserved depends on it."""

from __future__ import annotations

import pytest

from . import world as W


async def _paid_answer(world, *, bought: bool | None):
    """One paid answer from W.USER with $1 of credit. ``bought`` None: a database without
    the column."""
    world.paid(credit_micro=1_000_000)
    world.sb.purchased_column = bought is not None
    world.sb.purchased = {W.USER} if bought else set()
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    row = world.row(r.json()["fugal"]["request_id"])
    settle = world.settlements()["gw:" + row["request_id"]]
    return row, settle


@pytest.mark.parametrize(("bought", "stored"), [(True, 1), (False, 0), (None, None)])
async def test_the_journal_records_the_purchase_fact_at_admission(world, bought, stored):
    row, _ = await _paid_answer(world, bought=bought)
    assert (row["state"], row["pay_tier"]) == ("settled", "paid")
    # A database without the column is unknown (NULL): no paying customer either.
    assert row["purchased_ever"] == stored


async def test_the_charge_and_route_do_not_depend_on_it(tmp_path, request_lines):
    """A starter-only account and a buyer are charged the same and served by the same
    route."""
    seen = []
    for bought in (True, False):
        (tmp_path / str(bought)).mkdir()
        world = W.build_world(tmp_path / str(bought))
        try:
            row, settle = await _paid_answer(world, bought=bought)
        finally:
            await world.aclose()
        seen.append(
            (
                row["route_id"],
                row["pricing_policy"],
                row["cost_pico"],
                row["bill_pico"],
                row["collected_micro"],
                settle.cost_micro,
                settle.bill_micro,
                settle.tier,
            )
        )
    assert seen[0] == seen[1]
    # Since the review of b6625cb the reservation is the same too: every account is held
    # to the full worst case, input at one token per byte (it once differed).
    reserved = [line["reserved_pico"] for line in request_lines() if "reserved_pico" in line]
    assert len(reserved) == 2 and 0 < reserved[0] == reserved[1]


async def test_a_free_answer_records_it_too(world):
    world.sb.purchased_column = True
    world.sb.purchased = {W.USER}
    r = await world.post("/v1/chat/completions", W.chat())
    row = world.row(r.json()["fugal"]["request_id"])
    assert (row["pay_tier"], row["purchased_ever"]) == ("free", 1)
