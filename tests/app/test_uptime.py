"""The public uptime per model (2026-12-06, owner-approved; fugal_gateway/uptime.py):
answered over requests that reached a supplier, last 7 days, in ``/v1/prices`` only above a
sample threshold; refusals and the buyer's own disconnects never count."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from fugal_gateway import uptime as U
from fugal_gateway.handlers.run import uptime_outcome

from . import world as W

PUBLIC = {"x-forwarded-for": "203.0.113.9"}
DAY_MS = 24 * 3600 * 1000


def outcomes(world) -> list[tuple[str, int]]:
    conn = world.journal._conn
    return [
        (r[0], r[1])
        for r in conn.execute("SELECT model, answered FROM request_outcomes ORDER BY at_ms")
    ]


# ------------------------------------------------------------------ the definition


@pytest.mark.parametrize(
    "status,gone,admitted,outcome,want",
    [
        (200, False, True, "ok", True),  # answered
        (200, True, True, "ok", None),  # finished for a buyer who had left: not counted
        (503, False, True, "upstream_failed", False),  # every fallback failed
        (503, False, True, "upstream_error", False),  # a stream the supplier broke
        (503, False, True, "timeout", False),
        (503, False, True, "no_route", False),
        (500, False, True, "internal_error", False),  # the gateway's own fault counts
        (503, True, True, "upstream_failed", None),  # the buyer had left: not counted
        (499, True, True, "client_gone", None),  # the buyer's disconnect
        (400, False, True, "rejected_upstream", None),  # a refusal
        (400, False, True, "cannot_carry", None),
        (503, False, False, "journal_unavailable", None),  # no supplier called
        (None, False, False, None, None),  # 402 / 429 / 400 before any call
        (None, False, True, "cancelled", None),  # shutdown
    ],
)
def test_what_counts(status, gone, admitted, outcome, want):
    assert uptime_outcome(status, gone=gone, admitted=admitted, outcome=outcome) is want


# ------------------------------------------------------------------ recorded per request


async def test_each_request_is_recorded_once_by_its_outcome(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        # Answered on the first route.
        assert (await w.post("/v1/chat/completions", W.chat(model=W.MODEL))).status_code == 200
        # A supplier fails, the fallback answers: answered, one outcome (two journal rows).
        w.cheaper.statuses = [503]
        r = await w.post(
            "/v1/chat/completions", W.chat(model=W.MODEL), {"x-test-all-suppliers": "1"}
        )
        assert r.status_code == 200
        await w.settle()
        assert outcomes(w) == [(W.MODEL, 1), (W.MODEL, 1)]
        # Every route fails: the buyer sees a 503, one failure.
        w.cheaper.statuses = [503] * 5
        w.openrouter.statuses = [503] * 5
        r = await w.post(
            "/v1/chat/completions", W.chat(model=W.MODEL), {"x-test-all-suppliers": "1"}
        )
        assert r.status_code == 503
        await w.settle()
        assert outcomes(w)[-1] == (W.MODEL, 0) and len(outcomes(w)) == 3
        # Refused before any supplier call: nothing recorded.
        w.sb.set_credit(W.USER, 0)
        assert (await w.post("/v1/chat/completions", W.chat(model=W.MODEL))).status_code == 402
        await w.settle()
        assert len(outcomes(w)) == 3
    finally:
        await w.aclose()


async def test_a_buyer_who_leaves_is_not_counted(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        w.openrouter.chunks = ["word "] * 50
        w.openrouter.delay_s = 0.02
        w.cheaper.chunks = ["word "] * 50
        w.cheaper.delay_s = 0.02
        req = {**W.chat(model=W.MODEL), "stream": True, "max_tokens": 500}
        async with w.client() as c:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    c.post(
                        "/v1/chat/completions",
                        json=req,
                        headers={"authorization": "Bearer " + W.TOKEN},
                    ),
                    0.1,
                )
        await w.settle()
        assert outcomes(w) == []
    finally:
        await w.aclose()


async def test_an_upstream_refusal_is_not_counted(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        w.cheaper.statuses = [400] * 5
        w.openrouter.statuses = [400] * 5
        r = await w.post(
            "/v1/chat/completions", W.chat(model=W.MODEL), {"x-test-all-suppliers": "1"}
        )
        assert r.status_code == 400
        await w.settle()
        assert outcomes(w) == []
    finally:
        await w.aclose()


# ------------------------------------------------------------------ the figure


def table(rows: list[tuple[str, int, str, int]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(U_TABLE)
    conn.executemany("INSERT INTO request_outcomes VALUES (?, ?, ?, ?)", rows)
    return conn


U_TABLE = """
CREATE TABLE request_outcomes (request_id TEXT PRIMARY KEY, at_ms INTEGER NOT NULL,
  model TEXT NOT NULL, answered INTEGER NOT NULL);
"""
NOW = 1_800_000_000.0
NOW_MS = int(NOW * 1000)


def test_the_ratio_the_threshold_and_the_window():
    rows = [(f"a{i}", NOW_MS - 3 * DAY_MS, "m/a", 0 if i < 3 else 1) for i in range(250)]
    rows += [(f"b{i}", NOW_MS - DAY_MS, "m/b", 1) for i in range(99)]  # one short
    rows += [(f"c{i}", NOW_MS - 8 * DAY_MS, "m/c", 1) for i in range(500)]  # outside
    rows += [(f"x{i}", NOW_MS - DAY_MS, "not/listed", 1) for i in range(500)]
    got = U.compute(table(rows), now=NOW, min_requests=100, products={"m/a", "m/b", "m/c"})
    assert set(got) == {"m/a"}
    a = got["m/a"]
    assert set(a) == set(U.PUBLIC_KEYS)
    assert a["ratio"] == 0.988  # 247/250 = 0.988 exactly
    assert a["requests"] == 250
    assert a["window_s"] == 7 * 24 * 3600
    assert a["since"] == int(NOW) - 7 * 24 * 3600  # rows older than the window exist
    assert a["as_of"] == int(NOW)
    # One more request for m/b reaches the threshold.
    rows.append(("b99", NOW_MS - DAY_MS, "m/b", 0))
    got = U.compute(table(rows), now=NOW, min_requests=100, products={"m/a", "m/b"})
    assert got["m/b"]["ratio"] == 0.99 and got["m/b"]["requests"] == 100


def test_the_ratio_is_rounded_down_and_the_count_to_two_figures():
    rows = [(f"a{i}", NOW_MS - DAY_MS, "m/a", 0 if i == 0 else 1) for i in range(1234)]
    got = U.compute(table(rows), now=NOW, min_requests=100, products={"m/a"})["m/a"]
    assert got["ratio"] == 0.999  # 1233/1234 = 0.99918...: down, never up to 1.0
    assert got["requests"] == 1200
    assert U.ratio_down(2, 3) == 0.666


def test_a_young_window_says_when_it_started():
    rows = [(f"a{i}", NOW_MS - 2 * DAY_MS + i, "m/a", 1) for i in range(100)]
    got = U.compute(table(rows), now=NOW, min_requests=100, products={"m/a"})["m/a"]
    assert got["since"] == (NOW_MS - 2 * DAY_MS) // 1000
    assert got["ratio"] == 1.0


def test_an_empty_window_or_no_table_publishes_nothing():
    assert U.compute(table([]), now=NOW, min_requests=100, products={"m/a"}) == {}
    assert U.compute(sqlite3.connect(":memory:"), now=NOW, min_requests=100, products={"m"}) == {}


def test_the_threshold_has_a_floor():
    with pytest.raises(ValueError):
        U.ModelUptime("x", W_catalog(), interval_s=60, min_requests=5)


def W_catalog():
    from fugal_gateway.catalog import parse_catalog

    return parse_catalog(json.loads(json.dumps(W.catalog_doc())))


# ------------------------------------------------------------------ cached, public


async def test_published_in_the_feed_from_the_cache_and_nothing_else(tmp_path, monkeypatch):
    w = W.build_world(tmp_path)
    try:
        now = [NOW]
        up = U.ModelUptime(
            w.gw.config.journal_path,
            w.gw.catalog,
            interval_s=60,
            min_requests=20,
            clock=lambda: now[0],
        )
        w.gw.uptime = up
        conn = w.journal._conn
        conn.executemany(
            "INSERT INTO request_outcomes VALUES (?, ?, ?, ?)",
            [(f"r{i}", NOW_MS - 1000, W.MODEL, 0 if i == 0 else 1) for i in range(40)],
        )
        conn.commit()
        feed = (await w.get("/v1/prices", PUBLIC)).json()
        assert all("uptime" not in m for m in feed["models"])  # no pass yet
        await up.run_once()
        calls = []
        real = up._compute
        monkeypatch.setattr(up, "_compute", lambda: calls.append(1) or real())
        w.gw._prices_cache = None
        feed = (await w.get("/v1/prices", PUBLIC)).json()
        assert calls == []  # the feed reads the cache, never the journal
        rows = {m["id"]: m for m in feed["models"]}
        assert rows[W.MODEL]["uptime"] == {
            "ratio": 0.975,
            "requests": 40,
            "window_s": 604_800,
            "since": NOW_MS // 1000 - 1,
            "as_of": int(NOW),
        }
        assert sum("uptime" in m for m in feed["models"]) == 1
        text = json.dumps(rows[W.MODEL]["uptime"])
        for private in ("openrouter", "cheaper", W.USER, "route", "supplier", "cost", "pico"):
            assert private not in text
        # The public /health keeps its fixed keys.
        health = (await w.get("/health", PUBLIC)).json()
        assert "uptime" not in json.dumps(health)
        # Stale after STALE_PASSES intervals without a good pass; a failed pass is a problem.
        monkeypatch.setattr(up, "_compute", lambda: 1 / 0)
        now[0] += 60
        with pytest.raises(ZeroDivisionError):
            await up.run_once()
        assert up.get(W.MODEL) is not None
        assert any("uptime per model" in p for p in (await w.get("/health")).json()["problems"])
        now[0] += 3 * 60
        assert up.get(W.MODEL) is None
    finally:
        await w.aclose()


def test_the_switch_and_the_threshold_are_read_and_bounded():
    from fugal_gateway.config import ConfigError, GatewayConfig

    off = GatewayConfig.from_env({})
    assert off.uptime_s == 0 and off.uptime_min_requests == U.DEFAULT_MIN_REQUESTS == 100
    on = GatewayConfig.from_env(
        {"FUGAL_GATEWAY_UPTIME_S": "300", "FUGAL_GATEWAY_UPTIME_MIN_REQUESTS": "200"}
    )
    assert (on.uptime_s, on.uptime_min_requests) == (300, 200)
    for env in ({"FUGAL_GATEWAY_UPTIME_S": "30"}, {"FUGAL_GATEWAY_UPTIME_MIN_REQUESTS": "5"}):
        with pytest.raises(ConfigError):
            GatewayConfig.from_env(env)
