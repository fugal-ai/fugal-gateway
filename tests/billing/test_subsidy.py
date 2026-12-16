"""The daily subsidy allowance (billing/subsidy.py, owner approval 2026-12-15): the worst-case
bound, reserve / record / release, the pause at the cap, the UTC day, and the journal that
makes the day survive a restart."""

from __future__ import annotations

import datetime as dt

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig, compute_charge
from fugal_gateway.billing.subsidy import (
    SubsidyBudget,
    day_start_ms,
    next_midnight,
    subsidy_bound,
)
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.ledger import SqliteJournal

RETAIL = make_price_row("retail/x/v1", 150_000, 600_000, 3_000)  # DeepSeek's official row
VENICE = make_price_row("cost/venice/x/v1", 300_000, 1_200_000, 6_000)  # its E2EE price
ROUTE = SupplierRoute(
    "venice:x:e2ee", "venice", SupplierClass.AGGREGATOR, "x:e2ee", "e2ee-x",
    CostSource.PRICED, price=VENICE, subsidized=True,
)  # fmt: skip
MARKET = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
NOON = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.UTC).timestamp()


def charge(usage: Usage):
    return compute_charge(
        ROUTE, usage, Cost(price(VENICE, usage), CostSource.PRICED), RETAIL, PayTier.PAID, MARKET
    )


@pytest.mark.parametrize(
    "usage",
    [
        Usage(input_tokens=1000, output_tokens=500),
        Usage(input_tokens=1000, output_tokens=0, cached_tokens=900),
        Usage(input_tokens=10, output_tokens=4000),
        Usage(input_tokens=2000, output_tokens=1, cache_write_tokens=2000),
    ],
)
def test_the_subsidy_is_cost_minus_charge_and_the_bound_covers_it(usage):
    c = charge(usage)
    # The buyer pays the official price; the house pays the rest.
    assert c.bill_pico == c.official_pico <= c.cost_pico
    subsidy = c.cost_pico - c.bill_pico
    assert 0 <= subsidy <= subsidy_bound(VENICE, RETAIL, usage)


def test_the_bound_by_hand():
    # 1,000 in at the largest input gap ($0.15/M) and 500 out at $0.60/M.
    assert subsidy_bound(VENICE, RETAIL, Usage(1000, 500)) == 1000 * 150_000 + 500 * 600_000
    assert subsidy_bound(RETAIL, RETAIL, Usage(1000, 500)) == 0  # not above: nothing


class Clock:
    def __init__(self, t: float = NOON) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_reserve_record_release_and_the_pause():
    clock = Clock()
    b = SubsidyBudget(5_000_000, now=clock)
    assert b.is_open()
    assert not b.reserve("a", 1)  # nothing is held before today's spend is read
    b.load()  # no journal: today starts at 0
    assert b.reserve("a", 3_000_000) and b.held_pico() == 3_000_000
    assert not b.reserve("b", 2_000_001)  # would pass the cap
    assert b.reserve("b", 2_000_000) and not b.is_open()  # spend + held = cap: paused
    b.release("b")
    b.record(1_000_000)
    b.release("a")
    assert b.spent_today_pico() == 1_000_000 and b.held_pico() == 0 and b.is_open()
    b.record(4_000_000)
    assert not b.is_open() and not b.reserve("c", 1)
    h = b.health()
    assert h["open"] is False and h["spent_today_pico"] == 5_000_000
    assert h["resets_at"] == next_midnight(NOON)
    # A new UTC day starts from zero (re-read from the journal, here none).
    clock.t = NOON + 86_400
    b.load()
    assert b.is_open() and b.spent_today_pico() == 0


def test_no_allowance_offers_nothing():
    b = SubsidyBudget(0)
    b.load()
    assert not b.is_open() and not b.reserve("a", 0)


def test_the_day_survives_a_restart_through_the_journal(tmp_path):
    clock = Clock()
    j = SqliteJournal(tmp_path / "j.sqlite", clock=lambda: int(clock() * 1000))
    try:
        j.note_subsidy("r1", "venice:x:e2ee", 2_000_000)
        j.note_subsidy("r1", "venice:x:e2ee", 500_000)  # a second write adds
        clock.t = NOON - 86_400  # yesterday's does not count today
        j.note_subsidy("r0", "venice:x:e2ee", 9_000_000)
        clock.t = NOON
        assert j.subsidy_since(day_start_ms(NOON)) == 2_500_000
        b = SubsidyBudget(3_000_000, journal=j, now=clock)
        b.load()
        assert b.spent_today_pico() == 2_500_000
        assert b.reserve("x", 500_000) and not b.reserve("y", 1)
    finally:
        j.close()


def test_an_unreadable_journal_closes_the_routes():
    class Broken:
        def subsidy_since(self, at_ms):
            raise OSError("disk")

    b = SubsidyBudget(5_000_000, journal=Broken())
    b.load()
    assert not b.is_open() and not b.reserve("a", 1)
