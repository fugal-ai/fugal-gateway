"""The live data files (``fugal_gateway.live``) and the timing samples they are built from
(``SqliteJournal.note_timing``, written by the request path). No network: the gateway is
``tests/app/world.py``'s, the HTTP probes are fakes."""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import UTC, datetime

import pytest

from fugal_gateway import live
from fugal_gateway.ledger import SqliteJournal
from tests.app import world as W

NOW = 1_800_000_000.0


def journal(tmp_path) -> SqliteJournal:
    return SqliteJournal(tmp_path / "journal.sqlite", clock=lambda: int(NOW * 1000))


def ro(j: SqliteJournal) -> sqlite3.Connection:
    return live.open_journal(str(j.path))


# --------------------------------------------------------------------------- recording


async def test_a_streamed_paid_answer_records_its_timing(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        r = await w.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=True))
        assert r.status_code == 200
        rows = w.journal._conn.execute(  # tests only
            "SELECT request_id, model, ttft_ms, total_ms, output_tokens FROM request_timings"
        ).fetchall()
        assert len(rows) == 1
        rid, model, ttft, total, out = rows[0]
        assert model == W.MODEL
        assert 0 <= ttft <= total and out > 0
        assert w.row(rid)["state"] in ("usage_known", "settled")
    finally:
        await w.aclose()


async def test_a_failed_answer_records_no_timing(tmp_path):
    w = W.build_world(tmp_path, openrouter=W.answering(statuses=[500] * 6))
    try:
        w.paid()
        await w.post("/v1/chat/completions", W.chat(model=W.MODEL, stream=True))
        n = w.journal._conn.execute("SELECT COUNT(*) FROM request_timings").fetchone()[0]
        assert n == 0
    finally:
        await w.aclose()


def test_timings_table_is_additive_and_pruned(tmp_path):
    j = journal(tmp_path)
    j.note_timing("r1", "m", ttft_ms=100, total_ms=900, output_tokens=80)
    j.note_timing("r1", "m", ttft_ms=1, total_ms=2, output_tokens=3)  # once per request
    rows = [tuple(r) for r in j._conn.execute("SELECT ttft_ms FROM request_timings")]
    assert rows == [(100,)]
    j.close()
    # Older rows go as new ones come.
    later = SqliteJournal(tmp_path / "journal.sqlite", clock=lambda: int((NOW + 9 * 86400) * 1000))
    later.note_timing("r2", "m", ttft_ms=5, total_ms=6, output_tokens=7)
    ids = [r[0] for r in later._conn.execute("SELECT request_id FROM request_timings")]
    assert ids == ["r2"]
    later.close()


# --------------------------------------------------------------------------- latency


def test_latency_medians_and_the_minimum_sample(tmp_path):
    j = journal(tmp_path)
    for i in range(21):  # 21 samples: ttft 100..300 ms, 100 tokens over 1 s after it
        j.note_timing(
            f"a{i}", "maker/a", ttft_ms=100 + 10 * i, total_ms=1100 + 10 * i, output_tokens=100
        )
    for i in range(5):  # too few
        j.note_timing(f"b{i}", "maker/b", ttft_ms=50, total_ms=60, output_tokens=10)
    j.note_timing("c0", "maker/c", ttft_ms=50, total_ms=50, output_tokens=1)
    doc = live.latency(ro(j), NOW + 1, min_n=20)
    assert doc["window_h"] == 24 and doc["min_n"] == 20 and doc["updated_at"] == int(NOW + 1)
    assert doc["models"] == {"maker/a": {"ttft_ms_p50": 200, "tok_s_p50": 100.0, "n": 21}}
    one = live.latency(ro(j), NOW + 1, min_n=1)
    assert one["models"]["maker/c"]["tok_s_p50"] is None  # no measurable generation time
    # Outside the 24 h window: gone.
    assert live.latency(ro(j), NOW + 25 * 3600, min_n=1)["models"] == {}
    j.close()


def test_latency_on_a_journal_written_before_timings_existed(tmp_path):
    path = tmp_path / "old.sqlite"
    sqlite3.connect(path).execute("CREATE TABLE requests (x)").connection.commit()
    doc = live.latency(live.open_journal(str(path)), NOW)
    assert doc["models"] == {}


# --------------------------------------------------------------------------- stats


async def test_stats_counts_served_answers_and_suppliers(tmp_path):
    w = W.build_world(tmp_path)
    try:
        w.paid()
        for _ in range(3):
            await w.post("/v1/chat/completions", W.chat(model=W.MODEL))
        prices = {
            "models": [
                {"id": "fugal/auto", "direct": None, "best": None},
                {"id": "a/x", "direct": {"in": 1}, "best": None},
                {"id": "a/y", "direct": None, "best": {"in": 1}},
                {"id": "a/z", "direct": None, "best": None},
            ]
        }
        now = datetime.now(UTC).timestamp()
        doc = live.stats(live.open_journal(str(w.journal.path)), prices, now)
        assert doc == {
            "updated_at": int(now),
            "models_available": 2,
            "active_suppliers": 1,
            "requests_7d": 3,
        }
        later = live.stats(live.open_journal(str(w.journal.path)), None, now + 8 * 86400)
        assert later["requests_7d"] == 0 and later["models_available"] is None
    finally:
        await w.aclose()


# --------------------------------------------------------------------------- status


class FakeHttp:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, method, url, body):
        self.calls.append((method, url, body))
        path = url.split("8190", 1)[1]
        ans = self.answers.get(path)
        if isinstance(ans, Exception):
            raise ans
        status, doc = ans
        return status, json.dumps(doc).encode()


HEALTHY = {
    "/health": (200, {"status": "ok"}),
    "/v1/prices": (200, {"models": [{"id": "a/x", "direct": {"in": 1}, "best": None}]}),
    "/v1/route": (200, {"ranked": [{"model": "a/x"}]}),
}


def test_probe_states():
    states, prices = live.probe(FakeHttp(HEALTHY), "http://127.0.0.1:8190")
    assert states == {"api": "up", "prices": "up", "router": "up"}
    assert prices["models"][0]["id"] == "a/x"
    bad = FakeHttp(
        {
            "/health": (200, {"status": "degraded"}),
            "/v1/prices": (503, {}),
            "/v1/route": TimeoutError("slow"),
        }
    )
    states, prices = live.probe(bad, "http://127.0.0.1:8190")
    assert states == {"api": "degraded", "prices": "down", "router": "down"}
    assert prices is None


def test_the_router_probe_is_free_and_fixed():
    http = FakeHttp(HEALTHY)
    live.probe(http, "http://127.0.0.1:8190")
    (route,) = [c for c in http.calls if c[1].endswith("/v1/route")]
    assert route[0] == "POST" and route[2] == {"query": live.ROUTE_QUERY}
    assert not any("/chat/completions" in c[1] or "/messages" in c[1] for c in http.calls)


def test_daily_uptime_and_ninety_days_kept():
    days: dict = {}
    t = NOW
    for state in ("up", "up", "down", "degraded"):
        doc = live.status({"api": state, "prices": "up", "router": "down"}, days, t)
        t += 60
    today = datetime.fromtimestamp(NOW, UTC).strftime("%Y-%m-%d")
    assert doc["days"] == [
        {"date": today, "components": {"api": 75.0, "prices": 100.0, "router": 0.0}}
    ]
    assert [c["id"] for c in doc["components"]] == ["api", "prices", "router"]
    assert doc["components"][0] == {
        "id": "api",
        "label": "API",
        "state": "degraded",
        "checked_at": int(t - 60),
    }
    for d in range(100):
        live.status({"api": "up"}, days, NOW + d * 86400)
    assert len(days) == 90


def test_run_writes_three_files_atomically_and_keeps_state(tmp_path):
    j = journal(tmp_path)
    for i in range(20):
        j.note_timing(f"a{i}", "maker/a", ttft_ms=100, total_ms=600, output_tokens=50)
    j.close()
    out_dir, state = tmp_path / "live", tmp_path / "state" / "days.json"
    args = [
        "--out",
        str(out_dir),
        "--journal",
        str(tmp_path / "journal.sqlite"),
        "--base-url",
        "http://127.0.0.1:8190",
        "--state",
        str(state),
    ]
    rc = live.run(args, {}, http=FakeHttp(HEALTHY), clock=lambda: NOW + 5, out=io.StringIO())
    assert rc == 0
    assert sorted(p.name for p in out_dir.iterdir()) == [
        "latency.json",
        "stats.json",
        "status.json",
    ]
    lat = json.loads((out_dir / "latency.json").read_text())
    assert lat["models"]["maker/a"] == {"ttft_ms_p50": 100, "tok_s_p50": 100.0, "n": 20}
    st = json.loads((out_dir / "status.json").read_text())
    assert {c["state"] for c in st["components"]} == {"up"}
    assert (out_dir / "status.json").stat().st_mode & 0o777 == 0o644
    rc = live.run(args, {}, http=FakeHttp(HEALTHY), clock=lambda: NOW + 65, out=io.StringIO())
    st = json.loads((out_dir / "status.json").read_text())
    assert json.loads(state.read_text())["days"][st["days"][0]["date"]]["api"] == [2, 2]


def test_an_unreadable_journal_keeps_the_last_files_and_still_writes_status(tmp_path):
    out_dir = tmp_path / "live"
    out_dir.mkdir()
    (out_dir / "latency.json").write_text('{"last": "good"}')
    (out_dir / "stats.json").write_text('{"last": "good"}')
    args = [
        "--out",
        str(out_dir),
        "--journal",
        str(tmp_path / "missing.sqlite"),
        "--state",
        str(tmp_path / "days.json"),
    ]
    rc = live.run(args, {}, http=FakeHttp(HEALTHY), clock=lambda: NOW, out=io.StringIO())
    assert rc == 1
    assert json.loads((out_dir / "latency.json").read_text()) == {"last": "good"}
    assert json.loads((out_dir / "stats.json").read_text()) == {"last": "good"}
    assert (out_dir / "status.json").exists()


@pytest.mark.parametrize("only", ["status", "latency", "stats"])
def test_only_one_file(tmp_path, only):
    journal(tmp_path).close()
    out_dir = tmp_path / "live"
    args = [
        "--out",
        str(out_dir),
        "--journal",
        str(tmp_path / "journal.sqlite"),
        "--state",
        str(tmp_path / "d.json"),
        "--only",
        only,
    ]
    assert live.run(args, {}, http=FakeHttp(HEALTHY), clock=lambda: NOW, out=io.StringIO()) == 0
    assert [p.name for p in out_dir.iterdir()] == [f"{only}.json"]


def test_every_keeps_writing_and_a_failed_round_does_not_end_the_loop(tmp_path):
    # The sealed gateway's live container has no timer: it runs this loop instead.
    journal(tmp_path).close()
    out_dir = tmp_path / "live"
    args = [
        "--out",
        str(out_dir),
        "--journal",
        str(tmp_path / "journal.sqlite"),
        "--state",
        str(tmp_path / "d.json"),
        "--every",
        "60",
    ]
    naps, clock = [], [NOW]

    def sleep(s):
        naps.append(s)
        clock[0] += 60
        # Between rounds the journal goes away: the next round fails and keeps the files.
        (tmp_path / "journal.sqlite").unlink(missing_ok=True)

    rc = live.run(
        args,
        {},
        http=FakeHttp(HEALTHY),
        clock=lambda: clock[0],
        out=io.StringIO(),
        sleep=sleep,
        max_rounds=3,
    )
    assert rc == 0 and len(naps) == 2 and all(0 <= n <= 60 for n in naps)
    st = json.loads((out_dir / "status.json").read_text())
    assert json.loads((tmp_path / "d.json").read_text())["days"][st["days"][0]["date"]]["api"] == [
        3,
        3,
    ]
    assert (out_dir / "stats.json").exists()  # the first round's file stays in place


def test_every_from_the_environment_and_its_floor(tmp_path):
    journal(tmp_path).close()
    base = [
        "--out",
        str(tmp_path / "o"),
        "--journal",
        str(tmp_path / "journal.sqlite"),
        "--state",
        str(tmp_path / "d.json"),
    ]
    rounds = []
    rc = live.run(
        base,
        {"FUGAL_LIVE_EVERY_S": "30"},
        http=FakeHttp(HEALTHY),
        clock=lambda: NOW,
        out=io.StringIO(),
        sleep=rounds.append,
        max_rounds=2,
    )
    assert rc == 0 and len(rounds) == 1
    for bad in ("5", "-1", "nan"):
        with pytest.raises(SystemExit):
            live.run([*base, "--every", bad], {}, http=FakeHttp(HEALTHY), out=io.StringIO())
