"""The public served totals (2026-12-05; fugal_gateway/served.py): answers a customer was
charged for and their tokens, from the journal, on a timer; absent when off or unknown."""

from __future__ import annotations

import datetime as dt

from fugal_gateway.served import ServedTotals

from . import world as W

PUBLIC = {"x-forwarded-for": "203.0.113.9"}


async def served_world(tmp_path):
    w = W.build_world(tmp_path)
    w.gw.served = ServedTotals(w.gw.config.journal_path, interval_s=60)
    return w


async def test_only_settled_billed_answers_count(tmp_path):
    w = await served_world(tmp_path)
    try:
        await w.gw.served.run_once()
        assert "served" not in (await w.get("/health", PUBLIC)).json()  # nothing yet: absent
        free = await w.post("/v1/chat/completions", W.chat())  # a free-tier answer: bill 0
        assert free.status_code == 200
        refused = await w.post("/v1/chat/completions", W.chat(model=W.MODEL))  # needs credit
        assert refused.status_code == 402
        w.paid()
        w.cheaper.statuses = [503]  # a lost attempt first (unbilled), then the answer
        paid = await w.post(
            "/v1/chat/completions", W.chat(model=W.MODEL), {"x-test-all-suppliers": "1"}
        )
        assert paid.status_code == 200
        also = await w.post("/v1/messages", W.messages())
        assert also.status_code == 200
        await w.settle()
        billed = [r for r in w.rows() if r["state"] == "settled" and r["bill_pico"] > 0]
        assert len(billed) == 2 and len(w.rows()) > 2
        await w.gw.served.run_once()
        body = (await w.get("/health", PUBLIC)).json()
        served = body["served"]
        assert served["requests"] == 2
        assert served["tokens"] == sum(r["input_tokens"] + r["output_tokens"] for r in billed)
        first = min(r["settled_at_ms"] for r in billed)
        assert served["since"] == dt.datetime.fromtimestamp(first / 1000, dt.UTC).date().isoformat()
        assert isinstance(served["as_of"], int)
        assert set(served) == {"tokens", "requests", "since", "as_of"}
        # A restart recomputes the same totals from the journal.
        again = ServedTotals(w.gw.config.journal_path, interval_s=60)
        await again.run_once()
        assert {k: v for k, v in again.public().items() if k != "as_of"} == {
            k: v for k, v in served.items() if k != "as_of"
        }
    finally:
        await w.aclose()


async def test_absent_when_off_or_stale_and_never_smaller(tmp_path, monkeypatch):
    w = W.build_world(tmp_path)  # off: no served object
    try:
        w.paid()
        assert (await w.post("/v1/chat/completions", W.chat(model=W.MODEL))).status_code == 200
        await w.settle()
        assert "served" not in (await w.get("/health", PUBLIC)).json()
        now = [1_000_000.0]
        totals = ServedTotals(w.gw.config.journal_path, interval_s=60, clock=lambda: now[0])
        w.gw.served = totals
        await totals.run_once()
        assert totals.public()["requests"] == 1
        # A pass that reads less keeps the published figures and says so.
        monkeypatch.setattr(totals, "_compute", lambda: (0, 0, None))
        await totals.run_once()  # within the interval: not even computed
        assert totals.public()["requests"] == 1 and not totals.problems()
        now[0] += 60
        await totals.run_once()
        assert totals.public()["requests"] == 1
        assert any("lower" in p for p in totals.problems())
        assert any("lower" in p for p in (await w.get("/health")).json()["problems"])

        # A failing pass: the last figures stay for three intervals, then the key goes.
        def broken():
            raise OSError("gone")

        monkeypatch.setattr(totals, "_compute", broken)
        now[0] += 60
        try:
            await totals.run_once()
        except OSError:
            pass
        assert totals.public() is not None
        now[0] += 121
        assert totals.public() is None
        assert "served" not in (await w.get("/health", PUBLIC)).json()
    finally:
        await w.aclose()


def test_the_setting():
    from fugal_gateway.config import ConfigError, GatewayConfig

    assert GatewayConfig.from_env({}).served_s == 0
    assert GatewayConfig.from_env({"FUGAL_GATEWAY_SERVED_S": "300"}).served_s == 300
    try:
        GatewayConfig.from_env({"FUGAL_GATEWAY_SERVED_S": "5"})
    except ConfigError:
        pass
    else:
        raise AssertionError("a value under 60 must stop the start")


def test_the_public_figures_are_rounded_down_to_two_significant_figures():
    """Review of b7b439c, finding G: the public totals cannot be used as a traffic meter."""
    from fugal_gateway.served import two_significant

    assert [two_significant(n) for n in (0, 7, 99, 100, 123, 1_999, 123_456_789)] == [
        0,
        7,
        99,
        100,
        120,
        1_900,
        120_000_000,
    ]
    t = ServedTotals("unused", interval_s=60, clock=lambda: 1000.0)
    t._figures = {"tokens": 123_456, "requests": 4_567, "since": "2026-11-28", "as_of": 1000}
    assert t.public() == {
        "tokens": 120_000,
        "requests": 4_500,
        "since": "2026-11-28",
        "as_of": 1000,
    }
    assert t.exact()["tokens"] == 123_456
