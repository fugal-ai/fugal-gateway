"""What the house absorbs for accounts that never bought credit is bounded (2026-12-05,
review of ba2fb42, item 4): a per-account brake (FUGAL_GATEWAY_UNPURCHASED_ABSORB_LIMIT_USD,
default $0.05) that survives restarts, an operator /health line over a window, and an
honest reservation when reasoning is on (a family's reasoning output floor)."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.handlers import answer as answer_module
from fugal_gateway.handlers.info import pricing_problems
from fugal_gateway.ledger import SqliteJournal

from . import world as W
from .test_never_purchased import reservations, starter
from .test_prompt_caching import MARKET, caching_model, direct

RETAIL = make_price_row("retail/x", 2_000_000, 10_000_000)  # $2 / $10 per million
BODY = {"model": W.MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]}


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)
    yield w
    await w.aclose()


def bills_far_above(world, out: int = 2_000) -> None:
    """The supplier bills 2,000 output tokens for a request sent max_tokens 1 (its
    reasoning, counted outside the limit): about $0.02 above the reservation each time."""
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": out}
    world.openrouter.cost_text = "%.12f" % ((10 * 2_000_000 + out * 10_000_000) / 1e12)


async def test_the_brake_stops_a_never_bought_account_and_survives_a_restart(world, tmp_path):
    starter(world, 1_000_000, bought=False)
    bills_far_above(world)
    codes = []
    for _ in range(5):
        r = await world.post("/v1/chat/completions", BODY, direct())
        codes.append(r.status_code)
    assert codes[:3] == [200, 200, 200] and codes[-1] == 402, codes
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("insufficient_credit", "starter_allowance_used")
    assert "add credit" in err["message"] and "starter credit" in err["message"]
    assert world.sb.balance(W.USER) >= 0
    absorbed = await world.gw.absorbed_total(W.USER)
    assert absorbed >= world.gw.config.unpurchased_absorb_limit_pico
    # A restart: the running total is read back from the journal.
    world.gw._absorbed.clear()
    with SqliteJournal(tmp_path / "journal.sqlite") as journal:
        assert journal.absorbed_total(W.USER) == absorbed
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 402 and r.json()["error"]["code"] == "starter_allowance_used"
    # Buying credit lifts it: a purchaser is not braked (and is billed what it used).
    world.sb.purchased.add(W.USER)
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 200, r.text


async def test_the_operator_sees_absorbed_excess_over_the_window(world):
    world.gw.config = __import__("dataclasses").replace(
        world.gw.config,
        absorbed_problem_pico=10_000_000_000,  # $0.01
    )
    starter(world, 1_000_000, bought=False)
    assert not any("absorbed" in p for p in pricing_problems(world.gw))
    bills_far_above(world)
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 200
    assert any("The house absorbed" in p for p in pricing_problems(world.gw))


@pytest.mark.parametrize(
    "reasoning, floored",
    [
        ({"effort": "high"}, True),
        ({"enabled": True}, True),
        ({"effort": "none"}, False),
        (None, False),
    ],
)
async def test_reasoning_on_reserves_the_familys_output_floor(
    world, monkeypatch, reasoning, floored
):
    """Anthropic's floor (2048) applied to the test model's family for the test: with
    reasoning on, max_tokens 1 is reserved at the floor."""
    monkeypatch.setitem(answer_module.REASONING_OUTPUT_FLOOR, W.MODEL.partition("/")[0], 2048)
    seen = reservations(monkeypatch)
    starter(world, 1_000_000, bought=False)
    body = {**BODY, **({"reasoning": reasoning} if reasoning else {})}
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    reserved_out = (seen[-1].hold.reserved_pico - 0) // 10_000_000
    assert (reserved_out >= 2048) is floored, reserved_out


def test_the_floors_on_record():
    assert answer_module.REASONING_OUTPUT_FLOOR == {"anthropic": 2048}
    assert answer_module.reasoning_output_floor("anthropic/claude-sonnet-5.5", {"effort": "low"})
    assert answer_module.reasoning_output_floor("openai/gpt-6.1-sol", {"effort": "high"}) == 0
    assert answer_module.reasoning_output_floor("anthropic/claude-sonnet-5.5", None) == 0


# The brake cannot be outrun and fails closed (review of b6625cb).


async def test_after_any_absorbed_excess_a_never_bought_account_runs_one_at_a_time(world):
    from .test_exposure import bearer, together
    from .test_never_purchased import slow

    starter(world, 1_000_000, bought=False)
    bills_far_above(world)
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 200
    first = await world.gw.absorbed_total(W.USER)
    assert 0 < first < world.gw.config.unpurchased_absorb_limit_pico
    slow(world)
    rs = await together(world, [("/v1/chat/completions", BODY, {**bearer(), **direct()})] * 4)
    codes = sorted(x.status_code for x in rs)
    assert codes == [200, 429, 429, 429], codes  # one paid request at a time now
    # So the house absorbs at most the limit plus one request's excess from here on.
    for _ in range(6):
        await world.post("/v1/chat/completions", BODY, direct())
    total = await world.gw.absorbed_total(W.USER)
    assert total < world.gw.config.unpurchased_absorb_limit_pico + 2 * first
    assert world.sb.balance(W.USER) >= 0


async def test_an_unreadable_absorbed_total_is_a_retryable_503_never_zero(world, monkeypatch):
    starter(world, 1_000_000, bought=False)
    world.gw._absorbed.clear()

    def broken(account):
        raise OSError("disk gone")

    monkeypatch.setattr(world.gw.journal, "absorbed_total", broken)
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 503, r.text
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("service_error", "absorbed_unreadable")
    assert world.openrouter.calls == 0 and world.rows() == []
    # A purchaser is never braked, so never asked about it.
    world.sb.purchased.add(W.USER)
    assert (await world.post("/v1/chat/completions", BODY, direct())).status_code == 200


async def test_a_purchaser_is_unaffected_by_the_brake(world):
    from .test_exposure import bearer, together
    from .test_never_purchased import slow

    starter(world, 1_000_000, bought=True)
    bills_far_above(world)
    await world.post("/v1/chat/completions", BODY, direct())
    slow(world)
    rs = await together(world, [("/v1/chat/completions", BODY, {**bearer(), **direct()})] * 4)
    assert all(x.status_code == 200 for x in rs)


# A free request admission turns into a paid one is braked too (final review of 8834e32:
# the check ran only for requests paid from the start, so a never-bought account with free
# answers left and its absorbed total far over the limit was served paid answers).


def free_left_and_braked(world, *, used: int = 19, factor: int = 10) -> None:
    world.sb.set_credit(W.USER, 5_000_000)
    world.sb.purchased_column = True
    world.sb.purchased = set()
    world.sb.set_usage(W.USER, used, 0)
    world.gw._absorbed[W.USER] = world.gw.config.unpurchased_absorb_limit_pico * factor


@pytest.fixture
async def plain(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("used", [0, 19])
async def test_a_free_request_turned_paid_is_braked(plain, monkeypatch, stream, used):
    from .test_exposure import bearer, together
    from .test_never_purchased import slow

    seen = reservations(monkeypatch)
    free_left_and_braked(plain, used=used)
    # A free router request is sent and counted at most the free cap (release 17b); a
    # large cap keeps each one's estimate above the free tier's room, so the second is
    # turned paid, as this test needs.
    ex = plain.gw.exposure
    ex.limits = dataclasses.replace(ex.limits, free_max_tokens=32000)
    slow(plain, 0.3)
    named = {**BODY, "max_tokens": 64, "stream": stream}
    rs = await together(
        plain,
        [
            ("/v1/chat/completions", W.chat(stream=stream), bearer()),
            ("/v1/chat/completions", W.chat(stream=stream), bearer()),
            ("/v1/chat/completions", named, bearer()),
        ],
    )
    # Only free answers are served; every request that would be paid is refused 402 (a
    # third at once may meet the free tier's running cap first: 429).
    served = [p for p in seen if p.hold.admitted]
    assert all(p.pay_tier.value == "free" for p in served), [p.pay_tier for p in served]
    for r in rs:
        if r.status_code == 402:
            assert "starter_allowance_used" in r.text
        elif r.status_code != 200:
            assert r.status_code == 429 and "too_many_running" in r.text, r.text
    assert sum(r.status_code == 402 for r in rs) >= 1
    assert sum(r.status_code == 200 for r in rs) <= 1
    assert all(q.json["model"] != "x" for q in plain.openrouter.requests)
    assert plain.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_free_request_turned_paid_with_an_unreadable_total_is_a_503(plain, monkeypatch):
    from .test_exposure import bearer, together
    from .test_never_purchased import slow

    free_left_and_braked(plain)
    plain.gw._absorbed.clear()

    def broken(account):
        raise OSError("disk gone")

    monkeypatch.setattr(plain.gw.journal, "absorbed_total", broken)
    slow(plain, 0.3)
    rs = await together(plain, [("/v1/chat/completions", W.chat(), bearer())] * 2)
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 503], [r.text for r in rs]  # the free one served, the paid one not
    (bad,) = [r for r in rs if r.status_code == 503]
    assert bad.json()["error"]["code"] == "absorbed_unreadable"
    assert plain.openrouter.calls == 1


# The brake counts everything the house absorbs (2026-12-06, launch rehearsal B10a): a
# supplier's cost above the bill, whatever the reason, not only a bill above the reservation.


def costs_far_above_official(world, cost: str = "0.300000") -> None:
    """The supplier reports the tokens the request could use and a cost far above their
    official price (B10a: $0.30 for a request officially worth 94 micro-dollars)."""
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 1}
    world.openrouter.cost_text = cost


async def test_a_cost_above_the_official_price_trips_the_brake(world):
    starter(world, 1_000_000, bought=False)
    costs_far_above_official(world)
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 200, r.text
    (row,) = world.rows()
    official = 10 * 2_000_000 + 1 * 10_000_000
    assert row["bill_pico"] == official  # the customer: the official price, as before
    assert row["cost_pico"] == 300_000_000_000
    absorbed = await world.gw.absorbed_total(W.USER)
    # What the house paid above the bill, less the tolerance (max(1 micro-dollar, r x billed),
    # r = 1; review 2): the brake counts nearly all of it.
    assert absorbed == 300_000_000_000 - official - max(1_000_000, official)
    assert absorbed >= world.gw.config.unpurchased_absorb_limit_pico
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "starter_allowance_used"
    assert world.openrouter.calls == 1  # the refused request reached no supplier
    assert world.sb.balance(W.USER) >= 0


async def test_small_costs_above_the_bill_add_up_to_the_limit(world):
    """$0.02 above the official price each time: served until the total reaches $0.05."""
    starter(world, 1_000_000, bought=False)
    costs_far_above_official(world, "0.020030")
    codes = []
    for _ in range(5):
        codes.append((await world.post("/v1/chat/completions", BODY, direct())).status_code)
    assert codes == [200, 200, 200, 402, 402], codes
    total = await world.gw.absorbed_total(W.USER)
    limit = world.gw.config.unpurchased_absorb_limit_pico
    assert limit <= total < limit + 20_030_000_000


async def test_a_purchaser_paying_the_official_price_is_never_braked(world):
    starter(world, 1_000_000, bought=True)
    costs_far_above_official(world)
    for _ in range(3):
        r = await world.post("/v1/chat/completions", BODY, direct())
        assert r.status_code == 200
    assert world.gw._absorbed.get(W.USER, 0) == 0
    assert all(row["bill_pico"] == 30_000_000 for row in world.rows())


async def test_an_honest_cost_absorbs_nothing(world):
    """Cost within the official price: billed cost plus the markup (capped), nothing
    absorbed, no one-at-a-time rule."""
    starter(world, 1_000_000, bought=False)
    costs_far_above_official(world, "0.000020")
    for _ in range(3):
        assert (await world.post("/v1/chat/completions", BODY, direct())).status_code == 200
    assert await world.gw.absorbed_total(W.USER) == 0


# Review 2 (2026-12-06), F3 and F6: the brake counts only what is above a tolerance
# (max(1 micro-dollar, r x billed), r = 1) and nothing a supplier's own fault caused; the
# operator /health still sees every amount.


async def test_f3_a_picodollar_of_rounding_never_serialises_a_starter(world):
    from .test_exposure import bearer, slow

    starter(world, 1_000_000, bought=False)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 1}
    world.openrouter.cost_text = "0.000030000001"  # one picodollar above the official price
    r = await world.post("/v1/chat/completions", BODY, direct())
    assert r.status_code == 200
    assert await world.gw.absorbed_total(W.USER) == 0  # under the tolerance: not counted
    assert world.gw.absorbed_in_window(3600) == 1  # the operator still sees it
    slow(world, 0.3)
    import asyncio

    async with world.client() as c:
        rs = await asyncio.gather(
            *(
                c.post("/v1/chat/completions", json=BODY, headers={**bearer(), **direct()})
                for _ in range(4)
            )
        )
    await world.settle()
    assert [x.status_code for x in rs] == [200] * 4


async def test_f6_a_supplier_at_twice_the_list_price_never_trips_the_brake(world):
    starter(world, 1_000_000, bought=False)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 1}
    world.openrouter.cost_text = "0.000060"  # twice the official price of the usage
    codes = [
        (await world.post("/v1/chat/completions", BODY, direct())).status_code for _ in range(30)
    ]
    assert codes == [200] * 30
    assert await world.gw.absorbed_total(W.USER) == 0
    assert world.gw.absorbed_in_window(3600) == 30 * 30_000_000


async def test_f6_three_times_the_list_counts_only_above_the_tolerance(world):
    starter(world, 1_000_000, bought=False)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 1}
    world.openrouter.cost_text = "0.000090"  # 3x: 60 micro absorbed, 30 over the tolerance
    await world.post("/v1/chat/completions", BODY, direct())
    assert await world.gw.absorbed_total(W.USER) == 30_000_000


@pytest.mark.parametrize(
    "fault",
    ["model_mismatch", "zero_with_content", "accepted_then_failed"],
)
async def test_supplier_faults_the_buyer_cannot_cause_are_not_counted(world, fault):
    """A wrong model echoed (enforced), content with an explicit zero report, a call the
    supplier accepted and then failed before the buyer saw a byte: the house pays (/health
    sees it), the account's brake does not."""
    import dataclasses

    starter(world, 1_000_000, bought=False)
    world.openrouter.usage = {"prompt_tokens": 10, "completion_tokens": 1}
    world.openrouter.cost_text = "0.300000"
    if fault == "model_mismatch":
        world.gw.config = dataclasses.replace(world.gw.config, enforce_model_echo=True)
        world.openrouter.model_echo = "someone/else"
    elif fault == "zero_with_content":
        world.openrouter.usage = {"prompt_tokens": 0, "completion_tokens": 0}
        world.openrouter.cost_text = "0"
    else:
        world.openrouter.cut_after = 0
        world.openrouter.send_usage = True
    await world.post("/v1/chat/completions", BODY, direct())
    row = world.rows()[0]
    assert row["bill_pico"] == 0
    assert await world.gw.absorbed_total(W.USER) == 0
    if fault != "zero_with_content":  # its cost is an estimate the house may owe
        assert world.gw.absorbed_in_window(3600) > 0


@pytest.mark.parametrize(
    "note, gone, timed_out, counts",
    [
        ("ok", False, False, True),
        ("ok", True, False, True),  # a disconnect billed on an estimate
        ("not_delivered", False, False, False),  # the supplier failed after accepting
        ("not_delivered", True, False, True),  # the buyer left (cancel and resend)
        ("not_delivered", False, True, True),  # the answer ran to the attempt's time cap
        ("model_mismatch", True, False, False),
        ("receipt_rejected", False, False, False),
        ("supplier_zero_with_content", False, False, False),
        ("unpriced", False, False, False),
        ("relay_cut", False, False, False),
        ("stream_cut", False, False, False),
        ("miner_row_above_list", False, False, True),
    ],
)
def test_the_brake_classifies_every_outcome(note, gone, timed_out, counts):
    """What the buyer can cause counts toward its brake; a supplier's fault does not."""
    import types

    from fugal_gateway.handlers.run import Run

    run = types.SimpleNamespace(_gone=gone)
    attempt = types.SimpleNamespace(timed_out=timed_out)
    decision = types.SimpleNamespace(note=note)
    assert Run.brake_counts(run, attempt, decision) is counts


def test_a_bill_above_the_cost_held_to_the_reservation_counts_from_the_bill():
    """The house's loss is the larger of cost and computed bill, less what is billed: a bill
    of 300 micro held to a 10 micro reservation on a 200 micro cost absorbs 290 (not 190),
    and the brake counts 290 - max(1, 10) = 280."""
    import types

    from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier
    from fugal_gateway.handlers.charge import Bill
    from fugal_gateway.handlers.run import Run

    run = Run.__new__(Run)
    run.plan = types.SimpleNamespace(
        purchased_ever=False,
        pay_tier=PayTier.PAID,
        hold=types.SimpleNamespace(admitted=True, reserved_pico=10_000_000),
    )
    run.record = {}
    run.gw = types.SimpleNamespace(note_anomaly=lambda *a: None)
    run._billed_pico = 0
    run._absorbed_full = 0
    run._gone = False
    decision = Bill(
        usage=__import__("fugal_gateway.contracts.money", fromlist=["Usage"]).Usage(1, 1),
        cost=Cost(200_000_000, CostSource.REPORTED),
        charge=Charge(
            cost_pico=200_000_000, bill_pico=300_000_000, miner_earn_pico=0, policy="market"
        ),
    )
    attempt = types.SimpleNamespace(journal_id="j", timed_out=False)
    route = types.SimpleNamespace(route_id="r")
    held, counted = run._held_to_reservation(attempt, route, decision)
    assert held.charge.bill_pico == 10_000_000
    assert run._absorbed_full == 290_000_000
    assert counted == 280_000_000


def test_under_one_micro_dollar_never_counts_even_on_a_tiny_bill():
    """The tolerance's 1 micro-dollar floor (kills mutant N02): a bill of 0.5 micro-dollar
    on a 1.2 micro-dollar cost absorbs 0.7, which is under 1 micro-dollar: not counted
    (r x billed alone, 0.5, would count 0.2)."""
    import types

    from fugal_gateway.contracts.money import Usage
    from fugal_gateway.contracts.types import Charge, Cost, CostSource, PayTier
    from fugal_gateway.handlers.charge import Bill
    from fugal_gateway.handlers.run import Run

    run = Run.__new__(Run)
    run.plan = types.SimpleNamespace(
        purchased_ever=False,
        pay_tier=PayTier.PAID,
        hold=types.SimpleNamespace(admitted=True, reserved_pico=10_000_000),
    )
    run.record = {}
    run.gw = types.SimpleNamespace(note_anomaly=lambda *a: None)
    run._billed_pico = 0
    run._absorbed_full = 0
    run._gone = False
    decision = Bill(
        usage=Usage(1, 1),
        cost=Cost(1_200_000, CostSource.REPORTED),
        charge=Charge(cost_pico=1_200_000, bill_pico=500_000, miner_earn_pico=0, policy="market"),
    )
    attempt = types.SimpleNamespace(journal_id="j", timed_out=False, supplier_broke=False)
    _, counted = run._held_to_reservation(attempt, types.SimpleNamespace(route_id="r"), decision)
    assert run._absorbed_full == 700_000 and counted == 0
