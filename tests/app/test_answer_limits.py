"""Answer limits fit real use, are published, and say when to retry (2026-12-04).

The per-minute answer limit depends on the account (``handlers.answer.answers_per_min``):
an account that has bought credit (or a hotkey account) gets
``FUGAL_GATEWAY_RATE_LIMIT_PAID`` (600), one that has never bought credit (or whose
purchase is unknown, since 2026-12-05) ``FUGAL_GATEWAY_RATE_LIMIT_NEW`` (60), and one the
free tier alone serves ``FUGAL_GATEWAY_RATE_LIMIT`` (6, the old free chat's). Every 429
carries ``Retry-After`` (whole seconds, what the OpenAI and Anthropic SDKs wait for) and
says which limit was hit (``error.code``) and its value (``error.limit``), on both wire
shapes. The public ``/health`` publishes the limits in force."""

from __future__ import annotations

import pytest

from fugal_gateway.config import GatewayConfig
from fugal_gateway.handlers.limits import CostLimiter, RateLimiter
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_exposure import bearer, slow, together
from .test_never_purchased import starter

ERR_429 = load_fixture("error_rate_limited")
PATHS = [("/v1/chat/completions", W.chat), ("/v1/messages", W.messages)]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def small(tmp_path):
    """Limits small enough to reach: 4 a minute bought, 3 never bought, 2 free only."""
    cfg = GatewayConfig(
        rate_limit_per_min=2,
        rate_limit_new_per_min=3,
        rate_limit_paid_per_min=4,
        grace_s=0.3,
        journal_path="x",
    )
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


async def answers_until_refused(world, path, make, most: int = 10):
    """How many answers a row of requests got before the first 429, and that 429."""
    for n in range(most):
        r = await world.post(path, make())
        if r.status_code == 429:
            return n, r
        assert r.status_code == 200, r.text
    raise AssertionError("never refused")


def assert_rate_limited(r, code: str, limit: int, *, most_s: int = 60) -> int:
    assert r.status_code == 429, r.text
    assert_same_shape(r.json(), ERR_429, "429")
    err = r.json()["error"]
    assert (err["type"], err["code"], err["limit"]) == ("rate_limit_error", code, limit)
    assert r.headers["x-fugal-error-code"] == code
    retry = int(r.headers["retry-after"])  # whole seconds, as the SDKs read it
    assert 1 <= retry <= most_s
    return retry


@pytest.mark.parametrize("path, make", PATHS)
@pytest.mark.parametrize(
    "account, limit",
    [("bought", 4), ("unknown", 3), ("never_bought", 3), ("free_only", 2)],
)
async def test_each_kind_of_account_gets_its_own_limit(small, path, make, account, limit):
    if account == "bought":
        starter(small, 5_000_000, bought=True)
    elif account == "unknown":  # no purchase column: as never bought (2026-12-05)
        starter(small, 5_000_000, bought=None)
    elif account == "never_bought":
        starter(small, 5_000_000, bought=False)
    n, r = await answers_until_refused(small, path, make)
    assert n == limit
    assert_rate_limited(r, "answers_per_min", limit)
    assert str(limit) in r.json()["error"]["message"]
    assert r.headers["x-request-id"]
    # Nothing was called or billed for the refused one.
    assert len(small.rows()) == limit


async def test_a_refusal_is_not_counted_and_another_account_is_not_affected(small):
    starter(small, 5_000_000, bought=True)
    n, _ = await answers_until_refused(small, *PATHS[0])
    assert n == 4
    # Refused again, not counted: the window still holds 4.
    r = await small.post("/v1/chat/completions", W.chat())
    assert r.status_code == 429
    assert len(small.gw.user_limiter._hits["u|" + W.USER]) == 4
    async with small.client() as c:
        r = await c.post("/v1/chat/completions", json=W.chat(), headers={"x-api-key": W.API_KEY})
    assert r.status_code == 200
    await small.settle()


async def test_retry_after_is_when_the_oldest_answer_leaves_the_window(small):
    clock = Clock()
    small.gw.user_limiter = RateLimiter(small.gw.config.answers_per_min_ceiling, clock=clock)
    starter(small, 5_000_000, bought=True)
    for _ in range(4):
        assert (await small.post("/v1/chat/completions", W.chat())).status_code == 200
        clock.t += 5  # answers at 1000, 1005, 1010, 1015
    clock.t = 1032.5
    r = await small.post("/v1/messages", W.messages())
    # The first answer (1000) leaves the window at 1060: 27.5 s from now, rounded up.
    assert assert_rate_limited(r, "answers_per_min", 4) == 28
    clock.t = 1060.0
    assert (await small.post("/v1/messages", W.messages())).status_code == 200


async def test_too_many_running_says_its_cap_and_when_to_retry(world):
    world.paid()
    slow(world)
    # A named model: nine router picks at once would meet the queued-picks cap first.
    rs = await together(world, [("/v1/messages", W.messages(model=W.MODEL), bearer())] * 9)
    statuses = sorted(r.status_code for r in rs)
    assert statuses == [200] * 8 + [429]
    (r,) = [r for r in rs if r.status_code == 429]
    assert assert_rate_limited(r, "too_many_running", 8) == 5
    assert "at most 8 at once" in r.json()["error"]["message"]


async def test_a_never_bought_account_running_cap_is_named_too(world):
    starter(world, 5_000_000, bought=False)
    slow(world)
    # A named model: the router's waiting cap would answer first for router picks.
    body = W.chat(model=W.MODEL, max_tokens=64)
    rs = await together(world, [("/v1/chat/completions", body, bearer())] * 5)
    (r,) = [r for r in rs if r.status_code == 429]
    assert_rate_limited(r, "too_many_running", 4)


async def test_the_preview_and_the_price_feed_say_their_per_address_limit(world):
    async with world.client() as c:
        for _ in range(12):
            assert (await c.post("/v1/route", json={"query": W.PROMPT})).status_code == 200
        r = await c.post("/v1/route", json={"query": W.PROMPT})
    assert_rate_limited(r, "address_per_min", 12)


async def test_failed_sign_ins_say_their_limit(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, auth_fails_per_min=2, journal_path="x")
    world = W.build_world(tmp_path, config=cfg)
    try:
        bad = {"authorization": "Bearer sk-fugal-not-a-key"}
        for _ in range(2):
            r = await world.post("/v1/chat/completions", W.chat(), headers=bad)
            assert r.status_code == 401
        r = await world.post("/v1/messages", W.messages(), headers=bad)
        assert_rate_limited(r, "auth_rate_limited", 2)
        r = await world.get("/v1/me", headers=bad)
        assert_rate_limited(r, "auth_rate_limited", 2)
    finally:
        await world.aclose()


async def test_public_health_publishes_the_limits_in_force(tmp_path):
    cfg = GatewayConfig(
        rate_limit_paid_per_min=500,
        rate_limit_new_per_min=40,
        max_running_paid=16,
        max_running_unpurchased=3,
        journal_path="x",
    )
    world = W.build_world(tmp_path, config=cfg)
    try:
        r = await world.get("/health", headers={"x-forwarded-for": "203.0.113.9"})
        assert r.json()["limits"] == {
            "answers_per_min": 500,
            "answers_per_min_new_account": 40,
            "answers_per_min_free": 6,
            "router_seconds_per_min": 24,
            "router_seconds_per_min_new_account": 12,
            "queued_picks": 2,
            "queued_picks_new_account": 1,
            "running": 16,
            "running_new_account": 3,
            "default_max_tokens": 4096,
            "max_in_flight": 128,
        }
        assert "suppliers" not in r.json()  # the public view
    finally:
        await world.aclose()


async def test_health_limits_defaults(world):
    r = await world.get("/health")
    limits = r.json()["limits"]
    assert limits == {
        "answers_per_min": 600,
        "answers_per_min_new_account": 60,
        "answers_per_min_free": None,  # the test world turns that limit off (0)
        "router_seconds_per_min": 24,
        "router_seconds_per_min_new_account": 12,
        "queued_picks": None,  # the test world turns these off (0)
        "queued_picks_new_account": None,
        "running": 8,
        "running_new_account": 4,
        "default_max_tokens": 4096,
        "max_in_flight": 128,  # the whole gateway's (2026-12-07)
    }


def test_the_defaults_and_their_variables():
    cfg = GatewayConfig.from_env({})
    assert (cfg.rate_limit_paid_per_min, cfg.rate_limit_new_per_min) == (600, 60)
    assert (cfg.rate_limit_per_min, cfg.route_rate_limit_per_min) == (6, 12)
    assert cfg.answers_per_min_ceiling == 600
    cfg = GatewayConfig.from_env(
        {
            "FUGAL_GATEWAY_RATE_LIMIT": "6",  # production's line: the free tier only
            "FUGAL_GATEWAY_RATE_LIMIT_PAID": "900",
            "FUGAL_GATEWAY_RATE_LIMIT_NEW": "30",
        }
    )
    assert (cfg.rate_limit_per_min, cfg.rate_limit_paid_per_min) == (6, 900)
    assert cfg.rate_limit_new_per_min == 30 and cfg.route_rate_limit_per_min == 12
    off = GatewayConfig.from_env({"FUGAL_GATEWAY_RATE_LIMIT_PAID": "0"})
    assert off.answers_per_min_ceiling == 0  # checked per account only


def test_rate_limiter_retry_after():
    clock = Clock()
    lim = RateLimiter(3, clock=clock)
    for dt in (0, 10, 20):
        clock.t = 1000 + dt
        assert not lim.hit("k")
    clock.t = 1030
    assert lim.hit("k") and lim.retry_after("k") == 30  # the 1000 hit leaves at 1060
    # A lower limit for the same key: two must leave, the second at 1070.
    assert lim.blocked("k", 2) and lim.retry_after("k", 2) == 40
    assert lim.retry_after("other") == 1
    clock.t = 1060  # exactly one window later the first hit no longer counts
    assert not lim.blocked("k") and not lim.hit("k")


def test_cost_limiter_retry_after():
    clock = Clock()
    budget = CostLimiter(40.0, clock=clock)
    assert not budget.spend("k", 30.0)
    clock.t += 20
    assert not budget.spend("k", 8.0)
    # 38 spent; 10 more fits once the first 30 leaves, at 1060: 40 s from 1020.
    assert budget.spend("k", 10.0) and budget.retry_after("k", 10.0) == 40
    assert budget.retry_after("k", 1.0) == 1


async def test_the_free_figure_is_null_when_the_free_tier_is_off(tmp_path):
    """No free tier (FUGAL_FREE_DAILY_REQS=0, the launch setting): nothing to publish."""
    from fugal_gateway.billing.supabase import SupabaseBilling

    world = W.build_world(tmp_path)
    try:
        off = SupabaseBilling(
            world.http, world.sb.config(free_daily_reqs=0, free_daily_pico=0, free_monthly_pico=0)
        )
        world.gw.settler._billing._billing_for = lambda kind: off
        limits = (await world.get("/health")).json()["limits"]
        assert limits["answers_per_min_free"] is None
        assert limits["answers_per_min"] == 600
    finally:
        await world.aclose()


def test_a_paid_account_may_run_32_answers_at_once_by_default():
    """2026-12-13 (owner plan B4): agent clients run several answers at once; each still
    holds its own reservation against the balance. Was 8."""
    assert GatewayConfig().max_running_paid == 32
    assert GatewayConfig.from_env({}).max_running_paid == 32
    assert GatewayConfig.from_env({"FUGAL_GATEWAY_MAX_RUNNING_PAID": "8"}).max_running_paid == 8
