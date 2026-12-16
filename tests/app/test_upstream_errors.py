"""Whose fault an upstream failure is, and what it costs: a buyer's bad request is not a
supplier failure, a rate limit is not a failure, work an upstream did is journalled even
when nobody is billed, and an answer sold below cost is recorded."""

from __future__ import annotations

import pytest

from fugal_gateway.billing.pricing import Policy, PricingConfig
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.selection.health import CLOSED, OPEN
from fugal_gateway.suppliers import MSG_REJECTED, MSG_UNAVAILABLE
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .helpers import chat_frames

ERR = load_fixture("error")
ERR_429 = load_fixture("error_rate_limited")
ERR_402 = load_fixture("error_worst_case")


def expected_error(r):
    """The error fixture for this answer: a 429 and a worst-case 402 carry more fields."""
    if r.status_code == 429:
        return ERR_429
    if r.json()["error"].get("code") == "worst_case_exceeds_balance":
        return ERR_402
    return ERR


ALL = {"x-test-all-suppliers": "1"}
NAMED = W.chat(model=W.MODEL)
CHEAPER_ROUTE = f"cheaper:{W.MODEL}"
PINNED_ROUTE = f"openrouter:pinned:{W.ENTRY}"
UPSTREAM_SECRETS = ("insufficient_quota", "acct_upstream")


def error_of(r, status, type_):
    assert r.status_code == status, r.text
    assert_same_shape(r.json(), expected_error(r), "error")
    assert r.json()["error"]["type"] == type_
    assert not any(s in r.text for s in UPSTREAM_SECRETS)
    return r.json()["error"]["message"]


# --------------------------------------------------------------------------- buyer errors


@pytest.mark.parametrize("status", [400, 404, 413, 422])
async def test_a_refusal_every_route_gives_is_the_buyers_error_and_costs_nothing(world, status):
    """A reseller's refusal may be the route's (its model id, a parameter it does not take),
    so ONE other route is tried; when that one refuses too, it is the buyer's request."""
    world.paid()
    world.cheaper.statuses = [status] * 5
    world.openrouter.statuses = [status] * 5
    for _ in range(5):
        r = await world.post("/v1/chat/completions", NAMED, ALL)
        assert error_of(r, 400, "invalid_request_error") == MSG_REJECTED
        assert str(status) not in r.json()["error"]["message"]
    # One fallback per request, no penalty: both routes refused the same request, so the
    # request was the problem, and both circuits are still closed.
    assert world.cheaper.calls == 5 and world.openrouter.calls == 5
    assert world.gw.health.state(CHEAPER_ROUTE) == CLOSED
    assert {row["state"] for row in world.rows()} == {"abandoned"}
    assert world.settlements() == {}
    world.openrouter.statuses = []
    world.cheaper.statuses = []
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.json()["fugal"]["supplier"] == "cheaper"


@pytest.mark.parametrize("status", [400, 404, 422])
async def test_a_refusal_only_one_reseller_gives_falls_back_and_trips_its_circuit(world, status):
    """A wrong upstream model id on a reseller (404) or a parameter it alone refuses: the
    buyer is served by the next route, and the reseller leaves selection after the
    circuit's threshold instead of staying first forever."""
    world.paid()
    world.cheaper.statuses = [status] * 10
    for _ in range(3):
        r = await world.post("/v1/chat/completions", NAMED, ALL)
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["supplier"] == "openrouter"
    assert world.cheaper.calls == 3 and world.openrouter.calls == 3
    assert world.gw.health.state(CHEAPER_ROUTE) == OPEN
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.json()["fugal"]["supplier"] == "openrouter"
    assert world.cheaper.calls == 3  # out of selection for the cool-down


async def test_an_aggregators_refusal_is_still_the_buyers_at_once(world):
    """The pinned aggregator (and a maker) is not in ROUTE_REJECT_CLASSES: its refusal is
    the buyer's error at once, with no other route tried."""
    world.paid()
    world.openrouter.statuses = [400]
    r = await world.post("/v1/chat/completions", NAMED)  # Direct only: OpenRouter alone
    assert error_of(r, 400, "invalid_request_error") == MSG_REJECTED
    assert world.openrouter.calls == 1 and world.cheaper.calls == 0


async def test_one_free_account_cannot_close_the_routers_pinned_route(world):
    world.openrouter.statuses = [400] * 6
    for _ in range(6):
        r = await world.post("/v1/chat/completions", W.chat())
        error_of(r, 400, "invalid_request_error")
    assert world.gw.health.state(PINNED_ROUTE) == CLOSED
    r = await world.post("/v1/chat/completions", W.chat(stream=True))
    assert chat_frames(r.content)[-1]["fugal"]["meta"]["supplier"] == "openrouter"


async def test_a_refusal_in_a_stream_is_an_error_frame(world):
    world.openrouter.statuses = [400]
    r = await world.post("/v1/chat/completions", W.chat(stream=True))
    frames = chat_frames(r.content)
    assert frames[-1]["error"] == {"message": MSG_REJECTED, "type": "invalid_request_error"}


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_an_account_error_upstream_is_our_fault_masked_and_penalised(world, status):
    world.openrouter.statuses = [status] * 3
    for _ in range(3):
        r = await world.post("/v1/chat/completions", W.chat())
        assert error_of(r, 503, "service_error") == MSG_UNAVAILABLE
    assert world.gw.health.state(PINNED_ROUTE) == OPEN


# --------------------------------------------------------------------------- rate limits


async def test_an_upstream_rate_limit_marks_the_route_saturated_not_failed(world):
    world.paid()
    world.cheaper.statuses = [429] * 5
    for _ in range(5):
        r = await world.post("/v1/chat/completions", NAMED, ALL)
        assert r.status_code == 200 and r.json()["fugal"]["supplier"] == "openrouter"
    health = world.gw.health
    assert health.saturated(CHEAPER_ROUTE) and health.state(CHEAPER_ROUTE) == CLOSED
    # Saturated sorts last: while the mark lasts the dearer route is asked first.
    assert world.cheaper.calls < 5
    # With nowhere else to go the buyer gets the masked 503, never a 429 of ours.
    world.openrouter.statuses = [429]
    world.openrouter.requests.clear()
    r = await world.post("/v1/chat/completions", W.chat())
    assert error_of(r, 503, "service_error") == MSG_UNAVAILABLE
    assert health.saturated(PINNED_ROUTE) and health.state(PINNED_ROUTE) == CLOSED


# --------------------------------------------------------------------------- work done


async def test_reasoning_then_a_cut_journals_the_cost_and_falls_back(world):
    world.paid()
    world.cheaper.reasoning = ["thinking-hard " * 40]
    world.cheaper.cut_after = 0  # cut after the reasoning, before any content
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.status_code == 200 and "thinking-hard" not in r.text
    assert r.json()["choices"][0]["message"]["content"] == "".join(W.ANSWER)
    first, second = world.rows()
    # The reseller did work and charges for it: its row keeps the cost, unbilled.
    assert (first["route_id"], first["state"], first["pricing_policy"]) == (
        CHEAPER_ROUTE,
        "settled",
        "not_delivered",
    )
    assert first["bill_pico"] == 0 and first["cost_pico"] > 0 and first["estimated"] == 1
    assert first["output_tokens"] >= 100  # the reasoning counted as output
    assert (second["route_id"], second["state"]) == (f"openrouter:{W.MODEL}", "settled")
    assert r.json()["fugal"]["request_id"] == second["request_id"]
    assert world.sb.balance(W.USER) == 5_000_000 - 577  # billed once, for the answer


async def test_an_accepted_call_that_produced_nothing_still_journals_its_cost(world):
    world.paid()
    world.cheaper.cut_after = 0  # 200, then the connection drops before any content
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.status_code == 200
    first, second = world.rows()
    assert (first["state"], first["pricing_policy"], first["bill_pico"]) == (
        "settled",
        "not_delivered",
        0,
    )
    assert first["cost_pico"] > 0 and first["output_tokens"] == 0  # the prompt, estimated
    assert second["state"] == "settled"


async def test_a_failure_before_the_upstream_accepted_costs_nothing(world):
    world.paid()
    world.cheaper.statuses = [503]
    await world.post("/v1/chat/completions", NAMED, ALL)
    first, _ = world.rows()
    assert first["state"] == "abandoned"


# --------------------------------------------------------------------------- below cost


async def test_an_answer_billed_below_its_cost_is_recorded(world, request_lines):
    world.paid()
    world.gw.pricing = PricingConfig(policy_by_class={SupplierClass.AGGREGATOR: Policy.MARKET})
    r = await world.post("/v1/chat/completions", NAMED)  # direct tier: OpenRouter
    assert r.status_code == 200
    (row,) = world.rows()
    retail = 12 * 1_250_000 + 5 * 10_000_000  # the fake's usage at the catalog's retail
    assert (row["cost_pico"], row["bill_pico"]) == (412_000_000, retail)
    (line,) = request_lines()
    assert line["shortfall_pico"] == 412_000_000 - retail
    anomalies = (await world.get("/health")).json()["budget"]["anomalies"]
    assert anomalies["below_cost"] == 1 and anomalies["below_cost_usd"] == 0.000347
