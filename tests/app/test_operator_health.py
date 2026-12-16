"""The operator view of ``/health``: asked from the box itself it adds the router queue,
each supplier's status, the routes out of selection and ``problems``; through the proxy
it is the contract's body, unchanged."""

from __future__ import annotations

import json

from fugal_gateway.contracts.types import PrincipalKind
from fugal_gateway.handlers.info import SETTLE_ALARM_S, problems
from tests.app import world as W

PUBLIC = {"x-forwarded-for": "203.0.113.9"}


async def test_a_revoked_key_is_a_plain_problem_and_nothing_is_charged(tmp_path):
    world = W.build_world(tmp_path, openrouter=W.answering(statuses=[401] * 10))
    try:
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 503
        await world.settle()
        local = (await world.get("/health")).json()
        assert local["status"] == "ok"  # the public status keeps its meaning (the journal)
        sup = local["suppliers"]["openrouter"]
        assert (sup["state"], sup["last_failure"], sup["last_failure_status"]) == (
            "failing",
            "auth_refused",
            401,
        )
        assert local["problems"] == [
            "Supplier openrouter refused the gateway's key; replace OPENROUTER_API_KEY or "
            "top up the account."
        ]
        assert W.OPENROUTER_KEY not in str(local)
        public = (await world.get("/health", PUBLIC)).json()
        assert "problems" not in public and "suppliers" not in public
    finally:
        await world.aclose()


async def test_a_healthy_gateway_has_no_problems(tmp_path):
    world = W.build_world(tmp_path)
    try:
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
        await world.settle()
        local = (await world.get("/health")).json()
        assert local["problems"] == []
        assert local["suppliers"]["openrouter"]["state"] == "ok"
        assert local["routes_out"] == {"open": [], "saturated": [], "suppliers_open": []}
    finally:
        await world.aclose()


async def test_a_proxy_header_from_loopback_is_the_public_view(tmp_path):
    world = W.build_world(tmp_path)
    try:
        for header in ("x-forwarded-for", "forwarded", "x-real-ip"):
            body = (await world.get("/health", {header: "203.0.113.9"})).json()
            assert "problems" not in body, header
    finally:
        await world.aclose()


def test_settlement_and_journal_problems_are_stable_sentences():
    ok = {"unsettled_stuck": 0, "oldest_unsettled_age_s": 3, "open_past_deadline": 0}
    assert problems({**ok, "reconciler": {"last_error": None}}, {}) == []
    assert problems(None, {}) == ["The request journal cannot be read."]
    late = {**ok, "oldest_unsettled_age_s": SETTLE_ALARM_S + 1, "unsettled": 2}
    later = {**late, "oldest_unsettled_age_s": SETTLE_ALARM_S + 500, "unsettled": 7}
    # The same state gives the same sentence however the counts move (alerts on change).
    assert problems(late, {}) == problems(later, {})
    assert problems(late, {})[0].startswith("Settlement is failing")
    stuck = problems({**ok, "unsettled_stuck": 3}, {})
    assert stuck[0].startswith("Settlement is failing: charges were retried")
    failed = problems({**ok, "reconciler": {"last_error": "ConnectError"}}, {})
    assert failed == ["The reconciler's last pass failed (ConnectError)."]
    sup = {"x": {"problem": "Supplier x cannot be reached."}, "y": {"problem": None}}
    assert problems(ok, sup) == ["Supplier x cannot be reached."]


async def test_router_problems_reach_health(tmp_path):
    world = W.build_world(tmp_path)
    try:
        world.gw.picks.problems = lambda: ["The router is stuck: test."]
        local = (await world.get("/health")).json()
        assert local["problems"] == ["The router is stuck: test."]
    finally:
        await world.aclose()


async def test_the_preview_has_a_budget_in_router_seconds_per_address(tmp_path):
    """Review of #4: anonymous /v1/route is limited by estimated router time, not only by
    count, so a few addresses sending long queries cannot fill the router."""
    from fugal_gateway.config import GatewayConfig

    from .test_router_share import passes_take

    cfg = GatewayConfig(rate_limit_per_min=0, route_router_s_per_min=30.0, journal_path="x")
    world = W.build_world(tmp_path, config=cfg)
    passes_take(world)  # each pass takes what it would on the production box
    try:
        # 8,000 bytes: about 21 estimated router seconds (two bytes a token, at the cap),
        # and about 20.8 s measured (English, four bytes a token); the charge is that.
        long = {"query": "x" * 7999}
        assert (await world.post("/v1/route", long)).status_code == 200
        r = await world.post("/v1/route", long)
        assert r.status_code == 429
        assert (await world.post("/v1/route", {"query": "short"})).status_code == 200
    finally:
        await world.aclose()


async def test_the_public_health_carries_no_supplier_balance(tmp_path):
    """2026-12-05: the old server's public /health showed openrouter_balance_usd. Through
    the proxy the key is there and null; asked from the box itself it has the figure. No
    supplier id, account id or per-supplier money figure is public."""
    from fugal_gateway.billing.supabase import SupabaseBilling

    world = W.build_world(tmp_path)
    try:
        billing = world.gw.billing.for_kind(PrincipalKind.SUPABASE)
        assert isinstance(billing, SupabaseBilling)

        async def balance():
            return 123_450_000_000_000  # $123.45

        billing._balance_probe = balance
        local = (await world.get("/health")).json()
        assert local["budget"]["openrouter_balance_usd"] == 123.45
        public = (await world.get("/health", PUBLIC)).json()
        assert "budget" not in public  # since 2026-12-05 no money figure is public at all
        text = json.dumps(public)
        assert "123.45" not in text
        for word in ("openrouter", "saygm", "cheaperinference", "engy", W.USER, "suppliers"):
            assert word not in text, word
        assert set(public) <= {"status", "router", "limits", "price_cap", "served"}
    finally:
        await world.aclose()
