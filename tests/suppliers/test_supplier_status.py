"""A dead or failing supplier is visible (suppliers/status.py): what each call records, the
error line on the first refusal, the free key check, and that no key ever shows.

On 2026-11-28 the production OpenRouter key had been revoked and nothing said so."""

from __future__ import annotations

import logging

import httpx

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import UpstreamRequest
from fugal_gateway.suppliers import OpenRouterSupplier, RouteSpec
from fugal_gateway.suppliers.openrouter import KEY_PATH
from fugal_gateway.suppliers.status import (
    AUTH_REFUSED,
    KEY_OK,
    KEY_REFUSED,
    KEY_UNKNOWN,
    OUT_OF_CREDIT,
    SupplierStatus,
    class_for_status,
)
from tests.fakes.upstream import FakeUpstream

from .conftest import SECRET

MODEL = "openai/gpt-test"


def make(transport, key_env, sleeps=None) -> OpenRouterSupplier:
    return OpenRouterSupplier(
        routes=[RouteSpec(product_id=MODEL, price=PriceRow(in_pico=100, out_pico=400))],
        key_env=key_env,
        transport=transport,
        sleep=sleeps,
        rand=lambda: 0.0,
    )


async def call(sup) -> list:
    rq = UpstreamRequest(model=MODEL, messages=[{"role": "user", "content": "hi"}], max_tokens=8)
    return [d async for d in sup.stream(sup.routes()[0], rq, request_id="req-1")]


def errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def test_statuses_map_to_classes():
    assert class_for_status(401) == AUTH_REFUSED
    assert class_for_status(402) == OUT_OF_CREDIT
    assert class_for_status(403) == "forbidden"
    assert class_for_status(429) == "rate_limited"
    assert class_for_status(503) == "upstream_error"
    for buyer in (400, 404, 413, 422, 200):
        assert class_for_status(buyer) is None


async def test_a_refused_key_is_an_error_line_once_and_a_problem_in_health(key_env, sleeps, caplog):
    up = FakeUpstream(statuses=[401, 401, 200])
    sup = make(up.transport(), key_env, sleeps)
    caplog.set_level(logging.INFO)
    await call(sup)
    snap = sup.supplier_status.snapshot()
    assert (snap["state"], snap["last_failure"], snap["last_failure_status"]) == (
        "failing",
        AUTH_REFUSED,
        401,
    )
    assert "replace G6_TEST_KEY" in snap["problem"]
    first = errors(caplog)
    assert len(first) == 1 and "refused the gateway's key" in first[0]
    assert "G6_TEST_KEY" in first[0]
    await call(sup)  # the same refusal again: no second error line
    assert len(errors(caplog)) == 1
    await call(sup)  # a new key works: the problem clears
    snap = sup.supplier_status.snapshot()
    assert snap["state"] == "ok" and snap["problem"] is None and snap["failures_in_a_row"] == 0
    text = caplog.text + str(snap)
    assert SECRET not in text and SECRET[:12] not in text


async def test_out_of_credit_and_an_unset_key_are_problems_at_once(key_env, monkeypatch):
    sup = make(FakeUpstream(statuses=[402]).transport(), key_env)
    await call(sup)
    assert sup.supplier_status.snapshot()["last_failure"] == OUT_OF_CREDIT
    assert "out of credit" in sup.supplier_status.problem()
    monkeypatch.setenv(key_env, "")
    sup = make(FakeUpstream().transport(), key_env)
    await call(sup)
    assert "has no key configured; set G6_TEST_KEY" in sup.supplier_status.problem()


async def test_an_unreachable_supplier_becomes_a_problem_after_three_calls(key_env, sleeps):
    sup = make(FakeUpstream(connect_error="refused").transport(), key_env, sleeps)
    for n in range(1, 4):
        await call(sup)  # each call retries inside the adapter, then records one failure
        snap = sup.supplier_status.snapshot()
        assert snap["last_failure"] == "unreachable" and snap["failures_in_a_row"] == n
    assert "cannot be reached: 3 or more calls in a row failed" in snap["problem"]


async def test_a_buyer_error_says_nothing_about_the_supplier(key_env):
    sup = make(FakeUpstream(statuses=[400]).transport(), key_env)
    await call(sup)
    snap = sup.supplier_status.snapshot()
    assert snap["last_failure"] is None and snap["problem"] is None


def key_endpoint(status: int, seen: list):
    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        return httpx.Response(status, json={"data": {"limit": None, "usage": 0}})

    return httpx.MockTransport(handler)


async def test_the_key_check_uses_the_free_key_endpoint(key_env, caplog):
    seen: list = []
    sup = make(key_endpoint(200, seen), key_env)
    assert await sup.check_key() == KEY_OK
    assert seen == [("GET", "https://openrouter.ai/api/v1" + KEY_PATH)]  # never inference
    snap = sup.supplier_status.snapshot()
    assert snap["key_check"] == KEY_OK and snap["state"] == "ok"

    caplog.set_level(logging.INFO)
    for status, cls in ((401, AUTH_REFUSED), (402, OUT_OF_CREDIT)):
        sup = make(key_endpoint(status, []), key_env)
        assert await sup.check_key() == KEY_REFUSED
        snap = sup.supplier_status.snapshot()
        assert snap["key_check"] == KEY_REFUSED and snap["state"] == "failing"
        assert "(key check)" in snap["problem"]
        assert sup.supplier_status.key_failure == cls
    assert len(errors(caplog)) == 2
    assert SECRET not in caplog.text


async def test_a_key_check_that_cannot_complete_proves_nothing(key_env):
    sup = make(key_endpoint(500, []), key_env)
    assert await sup.check_key() == KEY_UNKNOWN
    assert sup.supplier_status.problem() is None

    async def boom(request):
        raise httpx.ConnectError("no network", request=request)

    sup = make(httpx.MockTransport(boom), key_env)
    assert await sup.check_key() == KEY_UNKNOWN
    assert sup.supplier_status.problem() is None


def test_a_good_key_check_after_a_refused_call_clears_the_problem():
    now = [100.0]
    st = SupplierStatus("openrouter", "FUGAL_API_KEY", clock=lambda: now[0])
    st.failure(AUTH_REFUSED, 401)
    assert st.problem() is not None
    now[0] = 200.0
    st.key_check(KEY_OK)  # the key was replaced and the service restarted... or fixed
    assert st.problem() is None
    now[0] = 300.0
    st.key_check(KEY_REFUSED, AUTH_REFUSED, 401)
    assert st.problem() is not None
    now[0] = 400.0
    st.success()  # a later call worked: the call is newer than the check
    assert st.problem() is None


def test_intermittent_failures_do_not_flap():
    """Review of #4: three failures in a row raise a problem; it does not clear on one
    lucky success, only after RECOVER_AFTER successes in a row or a quiet period."""
    from fugal_gateway.suppliers.status import QUIET_S, RECOVER_AFTER, UPSTREAM_ERROR

    now = [0.0]
    st = SupplierStatus("cheaper", "CHEAPER_API_KEY", clock=lambda: now[0])
    for _ in range(3):
        st.failure(UPSTREAM_ERROR, 503)
    assert st.problem() is not None
    for _ in range(5):  # alternating success and failure: the problem stays up
        now[0] += 10
        st.success()
        assert st.problem() is not None
        st.failure(UPSTREAM_ERROR, 503)
    for _ in range(RECOVER_AFTER - 1):
        now[0] += 10
        st.success()
        assert st.problem() is not None
    st.success()
    assert st.problem() is None
    # Or: one success after a quiet period with no failure.
    for _ in range(3):
        st.failure("rate_limited", 429)
    assert st.problem() is not None
    now[0] += QUIET_S + 1
    st.success()
    assert st.problem() is None


def test_a_buyers_refused_prompt_is_not_a_supplier_problem():
    st = SupplierStatus("openrouter", "FUGAL_API_KEY")
    for _ in range(10):
        st.failure("forbidden", 403)
    snap = st.snapshot()
    assert snap["problem"] is None and snap["failures_in_a_row"] == 0
    assert snap["last_failure"] == "forbidden"  # shown, not counted
    st.failure(AUTH_REFUSED, 401)
    st.failure("forbidden", 403)  # does not hide the refused key
    assert "refused the gateway's key" in st.problem()
