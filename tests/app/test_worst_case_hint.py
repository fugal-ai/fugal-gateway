"""The worst-case 402 a client can act on (2026-12-04, additive).

The site's Playground sends no ``max_tokens``. For an account that has never bought credit
a router answer is then reserved at the full budget of the model picked, which can exceed
a $1 starter balance. The refusal keeps its message, whole, on both wire shapes, and adds
``error.code: "worst_case_exceeds_balance"`` (also ``X-Fugal-Error-Code``) and
``error.max_tokens_fit``: the largest ``max_tokens`` that would fit right now (0: none)."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.exposure import MSG_WORST_CASE, MSG_WORST_CASE_FULL_BUDGET
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_never_purchased import ASTRA, ASTRA_ENTRY, ASTRA_PRICES, ONE_DOLLAR, starter

ERR_402 = load_fixture("error_worst_case")


def without_max_tokens(wire: str, stream: bool, **kw):
    if wire == "openai":
        return "/v1/chat/completions", W.chat(stream=stream, **kw)
    body = W.messages(stream=stream, **kw)
    if "max_tokens" not in kw:
        del body["max_tokens"]
    return "/v1/messages", body


def worst_case_refusal(r) -> dict:
    assert r.status_code == 402, r.text
    assert_same_shape(r.json(), ERR_402, "402")
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("insufficient_credit", "worst_case_exceeds_balance")
    assert r.headers["x-fugal-error-code"] == "worst_case_exceeds_balance"
    return err


@pytest.fixture
def astra(world, monkeypatch):
    """The router picks the costliest real entry's shape: 128000 tokens at $40/M out."""
    monkeypatch.setitem(W.MENU_PRICES, ASTRA, ASTRA_PRICES)
    world.picker.entries = (*world.picker.entries, ASTRA_ENTRY)
    world.picker.always = ASTRA
    return world


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", ["openai", "anthropic"])
async def test_a_playground_request_on_a_starter_dollar_says_what_fits(astra, wire, stream):
    # On $1 a router request without max_tokens is fitted to the balance (review of
    # 2dae554): sent and held at about 17,000 tokens, served.
    starter(astra, ONE_DOLLAR)
    path, body = without_max_tokens(wire, stream)
    assert (await astra.post(path, body)).status_code == 200
    sent = astra.openrouter.requests[-1].json["max_tokens"]
    assert 12_000 <= sent < 128_000
    # On $0.10 even the entry's floor (12000) does not fit: the long explanation arrives
    # whole, the same on both wires, with what does fit.
    starter(astra, 100_000)
    calls = astra.openrouter.calls
    path, body = without_max_tokens(wire, stream)
    err = worst_case_refusal(await astra.post(path, body))
    assert err["message"] == MSG_WORST_CASE_FULL_BUDGET.format(budget=128_000, floor=12_000)
    fit = err["max_tokens_fit"]
    assert 100 < fit < 12_000
    assert astra.openrouter.calls == calls
    # The hint is exact: that many fits, one more does not.
    path, body = without_max_tokens(wire, False, max_tokens=fit + 1)
    assert worst_case_refusal(await astra.post(path, body))["max_tokens_fit"] == fit
    path, body = without_max_tokens(wire, False, max_tokens=fit)
    assert (await astra.post(path, body)).status_code == 200


async def test_a_named_model_over_the_balance_says_what_fits(world):
    starter(world, 100_000)  # $0.10
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=32_000))
    err = worst_case_refusal(r)
    assert err["message"] == MSG_WORST_CASE
    fit = err["max_tokens_fit"]
    assert 0 < fit < 32_000
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=fit))
    assert r.status_code == 200


async def test_when_nothing_fits_the_hint_is_zero(world):
    starter(world, 1)  # one micro-dollar: not even the prompt fits
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=10))
    assert worst_case_refusal(r)["max_tokens_fit"] == 0


async def test_a_buyers_router_request_over_its_bound_gets_the_hint_too(astra):
    starter(astra, 10_000, bought=True)  # $0.01
    err = worst_case_refusal(await astra.post("/v1/chat/completions", W.chat()))
    # A buyer's router request without max_tokens is held to its full budget too (review of
    # ba2fb42), and told so.
    assert "Set max_tokens" in err["message"]
    assert err["max_tokens_fit"] >= 0


async def test_the_hint_counts_a_reservation_another_request_holds(world):
    """While another request of the account holds $0.20 of a $0.40 balance, the hint is
    what fits in the $0.20 left: that many is admitted, one more is not. (32000 output
    tokens of the model cost about $0.45, so the request fits neither way.)"""
    from fugal_gateway.billing.allowance import AccountState, LedgerReadings
    from fugal_gateway.contracts.money import micro_to_pico
    from fugal_gateway.contracts.types import PayTier

    starter(world, 400_000, bought=True)
    body = W.chat(model=W.MODEL, max_tokens=32_000)
    alone = worst_case_refusal(await world.post("/v1/chat/completions", body))["max_tokens_fit"]
    ex = world.gw.exposure
    reading = LedgerReadings(
        account=AccountState(400_000, 1000, 0, purchased_ever=True),
        platform=None,
        limits=world.sb.config().limits,
    )
    other = ex.enter(W.USER, PayTier.PAID, readings=reading)
    ex.admit(
        other,
        readings=reading,
        read_at=ex.now(),
        worst_cost_pico=1,
        worst_bill_pico=micro_to_pico(200_000),
    )
    try:
        fit = worst_case_refusal(await world.post("/v1/chat/completions", body))["max_tokens_fit"]
        assert 0 < fit < alone
        over = W.chat(model=W.MODEL, max_tokens=fit + 1)
        assert worst_case_refusal(await world.post("/v1/chat/completions", over))
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=fit))
        assert r.status_code == 200, r.text
    finally:
        other.release(bill_pico=0)


async def test_two_at_once_on_sixty_cents_the_reservation_binds_not_the_running_cap(world):
    """A never-bought account with $0.60: a full-budget router answer reserves about
    $0.45; of two sent together the second is fitted to the $0.15 left (about 10,700
    tokens, above the entry's 10000 floor) and served; the balance never goes below
    zero (review of 2dae554: it was refused)."""
    from .test_exposure import bearer, slow, together
    from .test_never_purchased import full_budget_answers

    starter(world, 600_000)
    full_budget_answers(world)
    slow(world)
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 2)
    assert [r.status_code for r in rs] == [200, 200]
    sent = sorted(q.json["max_tokens"] for q in world.openrouter.requests[-2:])
    # Each an even share of what the balance leaves (review of 394b210): $0.60 / 4, then
    # $0.45 / 3: about 10,700 tokens each, above the entry's 10000 floor.
    # The first, alone, gets the full budget (it fits, review of b6625cb); the second its
    # share of the $0.15 left, which is under the floor, so the floor (10000), which fits.
    assert sent == [10_000, 32_000]
    await world.settle()
    assert world.sb.balance(W.USER) >= 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_named_model_without_max_tokens_is_fitted_to_the_balance_not_cut_at_4096(
    world,
):
    """2026-12-13 (owner plan, buyer fix B3): a named model without max_tokens is sent up to
    its whole ceiling (32000 here), fitted down to the account's share of its balance, never
    below 4096; the answer says what was applied. Below even 4096: 402 with the hint."""
    starter(world, 50_000_000, bought=True)  # $50: the whole ceiling fits
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert r.status_code == 200, r.text
    assert world.openrouter.requests[-1].json["max_tokens"] == 32_000
    starter(world, 150_000, bought=True)  # $0.15: some, not all, of the ceiling fits
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["max_tokens"]
    assert 4096 <= sent < 32_000
    assert r.json()["fugal"]["max_tokens_applied"] == sent
    starter(world, 1_000, bought=True)  # $0.001: not even the floor fits
    err = worst_case_refusal(await world.post("/v1/chat/completions", W.chat(model=W.MODEL)))
    assert err["message"] == MSG_WORST_CASE_FULL_BUDGET.format(budget=32_000, floor=4096)
    assert 0 <= err["max_tokens_fit"] < 4096
