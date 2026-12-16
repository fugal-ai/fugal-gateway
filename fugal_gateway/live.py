"""``python -m fugal_gateway.live``: the site's live data files from the gateway, for
``fugalai.com/live/*`` (Caddy serves ``/srv/fugal-web/shared/live``, the folder fugal-web's
own ``fugal-live-*`` timers write). Run every minute by the live timer;
in the sealed gateway, which has no timers, by itself with ``--every 60``.

Three files, each written whole or not at all (temporary file, fsync, rename; mode 0644),
so a failed run leaves the last good file in place:

``latency.json``
    ``{"updated_at", "window_h": 24, "min_n", "models": {<model id>: {"ttft_ms_p50",
    "tok_s_p50", "n"}}}`` from the journal's ``request_timings`` (written by the serving
    process after each completed answer that streamed text): the median time from calling
    the upstream to the first text, and the median output tokens per second after it
    (``output_tokens / (total - ttft)``), over the last 24 h. The model id is the one
    ``/v1/prices`` lists (the route's product). A model with fewer than ``min_n`` answers
    (default 20) is left out, so the site shows "-". ``tok_s_p50`` is null when no answer
    had a measurable generation time.
``stats.json``
    ``{"updated_at", "models_available", "active_suppliers", "requests_7d"}``.
    ``models_available``: models in ``/v1/prices`` with a Direct or Best price right now
    (``fugal/auto`` not counted). ``active_suppliers``: distinct suppliers that served at
    least one answer in the last 24 h (a miner counts once per hotkey; each gateway-side
    supplier once). ``requests_7d``: answers served in the last 7 days (journal rows that
    reached usage). A number that cannot be read now is null, never a guess.
``status.json``
    ``{"updated_at", "components": [{"id", "label", "state", "checked_at"}], "days":
    [{"date", "components": {<id>: uptime_pct}}]}``. Components, each checked for free:
    ``api`` (``GET /health``: up when 200 and ``status`` is ``ok``, degraded on another
    status), ``prices`` (``GET /v1/prices``: up with at least one priced model), ``router``
    (``POST /v1/route`` with a fixed short query: a local forward pass, never a model
    call; up with a non-empty ranking). Anything else (an error status, a timeout, a
    malformed answer) is down. A day's ``uptime_pct`` is the share of that UTC day's
    checks that were up or degraded (the service answered), to two decimals. 90 days are
    kept in a small state file (``--state``).

Nothing here spends money or reads a key. The journal is opened read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_OUT = "/srv/fugal-web/shared/live"
DEFAULT_JOURNAL = "/var/lib/fugal-gateway/journal.sqlite"
DEFAULT_BASE_URL = "http://127.0.0.1:8190"
DEFAULT_STATE = "/var/lib/fugal-gateway-live/status-days.json"
WINDOW_H = 24
MIN_N = 20
KEEP_DAYS = 90
TIMEOUT_S = 20.0
ROUTE_QUERY = "Status check: what is 2 + 2?"
SERVED = ("usage_known", "settled")

UP, DEGRADED, DOWN = "up", "degraded", "down"
COMPONENTS = (("api", "API"), ("prices", "Prices"), ("router", "Router"))

# (method, url, json body or None) -> (status, body bytes). Raises on a transport failure.
Http = Callable[[str, str, Any], tuple[int, bytes]]


def urllib_http(method: str, url: str, body: Any) -> tuple[int, bytes]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"accept": "application/json", "user-agent": "fugal-gateway-live"}
    if data is not None:
        headers["content-type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310
            return r.status, r.read(5_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b""


def atomic_write(path: Path, obj: Any, mode: int = 0o644) -> None:
    """The same pattern as fugal-web's ``scripts/build_chain_data.py``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(obj, separators=(",", ":"), sort_keys=True) + "\n").encode()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def open_journal(path: str) -> sqlite3.Connection:
    """Read-only. Raises ``sqlite3.Error`` when the file is missing or unreadable."""
    if not Path(path).exists():
        raise sqlite3.OperationalError("the journal file does not exist")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return row.fetchone() is not None


# --------------------------------------------------------------------------- latency


def latency(conn: sqlite3.Connection, now: float, *, window_h: int = WINDOW_H, min_n: int = MIN_N):
    since = int((now - window_h * 3600) * 1000)
    per: dict[str, list[tuple[int, int, int]]] = {}
    if _has_table(conn, "request_timings"):
        for r in conn.execute(
            "SELECT model, ttft_ms, total_ms, output_tokens FROM request_timings WHERE at_ms >= ?",
            (since,),
        ):
            per.setdefault(r["model"], []).append((r["ttft_ms"], r["total_ms"], r["output_tokens"]))
    models: dict[str, Any] = {}
    for model, rows in sorted(per.items()):
        if len(rows) < min_n:
            continue
        rates = [
            out * 1000 / (total - ttft) for ttft, total, out in rows if total > ttft and out > 0
        ]
        models[model] = {
            "ttft_ms_p50": int(round(statistics.median(r[0] for r in rows))),
            "tok_s_p50": round(statistics.median(rates), 1) if rates else None,
            "n": len(rows),
        }
    return {"updated_at": int(now), "window_h": window_h, "min_n": min_n, "models": models}


# --------------------------------------------------------------------------- stats


def models_available(prices: Any) -> int | None:
    models = prices.get("models") if isinstance(prices, Mapping) else None
    if not isinstance(models, list):
        return None
    return sum(
        1
        for m in models
        if isinstance(m, Mapping)
        and m.get("id") != "fugal/auto"
        and (m.get("direct") is not None or m.get("best") is not None)
    )


def stats(conn: sqlite3.Connection | None, prices: Any, now: float) -> dict[str, Any]:
    out: dict[str, Any] = {
        "updated_at": int(now),
        "models_available": models_available(prices),
        "active_suppliers": None,
        "requests_7d": None,
    }
    if conn is None:
        return out
    served = ",".join(f"'{s}'" for s in SERVED)
    day = int((now - 24 * 3600) * 1000)
    week = int((now - 7 * 24 * 3600) * 1000)
    out["active_suppliers"] = conn.execute(
        "SELECT COUNT(DISTINCT CASE WHEN supplier_class = 'miner' "
        "THEN 'm:' || COALESCE(miner_hotkey, worker_id, supplier_id) "
        f"ELSE 's:' || supplier_id END) FROM requests WHERE state IN ({served}) "
        "AND opened_at_ms >= ?",
        (day,),
    ).fetchone()[0]
    out["requests_7d"] = conn.execute(
        f"SELECT COUNT(*) FROM requests WHERE state IN ({served}) AND opened_at_ms >= ?",
        (week,),
    ).fetchone()[0]
    return out


# --------------------------------------------------------------------------- status


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


def probe(http: Http, base_url: str) -> tuple[dict[str, str], Any]:
    """Each component's state, and the ``/v1/prices`` body (for ``stats``) or None."""
    base = base_url.rstrip("/")
    states: dict[str, str] = {}
    prices = None

    def call(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        try:
            status, raw = http(method, base + path, body)
        except Exception:  # noqa: BLE001 - not answering is "down"
            return 0, None
        return status, _json(raw)

    status, doc = call("GET", "/health")
    if status == 200 and isinstance(doc, Mapping):
        states["api"] = UP if doc.get("status") == "ok" else DEGRADED
    else:
        states["api"] = DOWN

    status, doc = call("GET", "/v1/prices")
    if status == 200 and isinstance(doc, Mapping) and isinstance(doc.get("models"), list):
        prices = doc
        states["prices"] = UP if models_available(doc) else DEGRADED
    elif status == 429:
        states["prices"] = DEGRADED
    else:
        states["prices"] = DOWN

    status, doc = call("POST", "/v1/route", {"query": ROUTE_QUERY})
    if status == 200 and isinstance(doc, Mapping):
        ranked = doc.get("ranked")
        states["router"] = UP if isinstance(ranked, list) and ranked else DEGRADED
    elif status == 429:
        states["router"] = DEGRADED
    else:
        states["router"] = DOWN
    return states, prices


def load_days(path: Path) -> dict[str, dict[str, list[int]]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    days = doc.get("days") if isinstance(doc, Mapping) else None
    if not isinstance(days, Mapping):
        return {}
    out: dict[str, dict[str, list[int]]] = {}
    for day, comps in days.items():
        if not isinstance(comps, Mapping):
            continue
        good = {
            k: [int(v[0]), int(v[1])]
            for k, v in comps.items()
            if isinstance(v, list) and len(v) == 2 and all(isinstance(x, int) for x in v)
        }
        out[str(day)] = good
    return out


def status(
    states: Mapping[str, str],
    days: dict[str, dict[str, list[int]]],
    now: float,
    *,
    keep_days: int = KEEP_DAYS,
) -> dict[str, Any]:
    """Add this run's checks to ``days`` (in place; pruned to ``keep_days``) and build the
    file."""
    today = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
    bucket = days.setdefault(today, {})
    for cid, _ in COMPONENTS:
        counts = bucket.setdefault(cid, [0, 0])
        counts[1] += 1
        if states.get(cid) in (UP, DEGRADED):
            counts[0] += 1
    for old in sorted(days)[:-keep_days]:
        del days[old]
    return {
        "updated_at": int(now),
        "components": [
            {"id": cid, "label": label, "state": states.get(cid, DOWN), "checked_at": int(now)}
            for cid, label in COMPONENTS
        ],
        "days": [
            {
                "date": day,
                "components": {
                    cid: round(100 * c[0] / c[1], 2) for cid, c in sorted(comps.items()) if c[1]
                },
            }
            for day, comps in sorted(days.items())
        ],
    }


# --------------------------------------------------------------------------- main


def run(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    http: Http = urllib_http,
    clock: Callable[[], float] = time.time,
    out: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    max_rounds: int | None = None,
) -> int:
    """Write the files once (the systemd timer's way), or with ``--every SECONDS`` (or
    ``FUGAL_LIVE_EVERY_S``) keep writing them, one round every that many seconds, for as
    long as the process runs: the sealed gateway's ``live`` container, which has no timer
    (docs/SEALED_GATEWAY_DESIGN.md 1). A failed round is reported and the loop goes on, so
    the last good files stay in place as with the timer. ``max_rounds`` is for tests."""
    out = out or sys.stdout
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(
        prog="python -m fugal_gateway.live", description="Write the site's live gateway files."
    )
    p.add_argument("--out", default=env.get("FUGAL_LIVE_DIR") or DEFAULT_OUT)
    p.add_argument("--journal", default=env.get("FUGAL_GATEWAY_JOURNAL") or DEFAULT_JOURNAL)
    p.add_argument("--base-url", default=env.get("FUGAL_LIVE_BASE_URL") or DEFAULT_BASE_URL)
    p.add_argument("--state", default=env.get("FUGAL_LIVE_STATE") or DEFAULT_STATE)
    p.add_argument("--min-n", type=int, default=int(env.get("FUGAL_LIVE_MIN_N") or MIN_N))
    p.add_argument(
        "--only", choices=("status", "latency", "stats"), action="append", help="repeatable"
    )
    p.add_argument(
        "--every",
        type=float,
        default=float(env.get("FUGAL_LIVE_EVERY_S") or 0),
        help="seconds between rounds; 0 (the default) writes once and exits",
    )
    args = p.parse_args(argv)
    if args.every != args.every or args.every < 0 or (0 < args.every < 10):
        p.error("--every must be 0 (once) or at least 10 seconds")
    if args.every == 0:
        return run_once(args, http=http, clock=clock, out=out)
    rounds = 0
    while max_rounds is None or rounds < max_rounds:
        started = time.monotonic()
        try:
            code = run_once(args, http=http, clock=clock, out=out)
        except Exception as e:  # noqa: BLE001 - one bad round must not end the loop
            print(f"problem: round failed ({type(e).__name__})", file=sys.stderr)
            code = 1
        rounds += 1
        if code:
            print("problem: this round kept the last good file(s)", file=sys.stderr)
        if max_rounds is not None and rounds >= max_rounds:
            break
        sleep(max(0.0, args.every - (time.monotonic() - started)))
    return 0


def run_once(args: argparse.Namespace, *, http: Http, clock: Callable[[], float], out: Any) -> int:
    """One round: the files ``args`` asks for. 1 when any could not be written."""
    which = set(args.only or ("status", "latency", "stats"))
    dest = Path(args.out)
    now = clock()
    failed: list[str] = []

    states, prices = probe(http, args.base_url) if which & {"status", "stats"} else ({}, None)
    if "status" in which:
        state_path = Path(args.state)
        days = load_days(state_path)
        doc = status(states, days, now)
        atomic_write(state_path, {"version": 1, "days": days}, mode=0o600)
        atomic_write(dest / "status.json", doc)
        print(
            "status.json: " + ", ".join(f"{c['id']} {c['state']}" for c in doc["components"]),
            file=out,
        )

    conn = None
    if which & {"latency", "stats"}:
        try:
            conn = open_journal(args.journal)
        except sqlite3.Error as e:
            failed.append(f"journal unreadable ({type(e).__name__})")
    try:
        if "latency" in which and conn is not None:
            try:
                doc = latency(conn, now, min_n=args.min_n)
                atomic_write(dest / "latency.json", doc)
                print(f"latency.json: {len(doc['models'])} models with n >= {args.min_n}", file=out)
            except sqlite3.Error as e:
                failed.append(f"latency ({type(e).__name__})")
        if "stats" in which and conn is not None:  # unreadable journal: keep the last file
            try:
                doc = stats(conn, prices, now)
            except sqlite3.Error as e:
                failed.append(f"stats ({type(e).__name__})")
            else:
                atomic_write(dest / "stats.json", doc)
                print(
                    f"stats.json: models {doc['models_available']}, suppliers "
                    f"{doc['active_suppliers']}, requests_7d {doc['requests_7d']}",
                    file=out,
                )
    finally:
        if conn is not None:
            conn.close()
    for f in failed:
        print(f"problem: {f}", file=sys.stderr)
    return 1 if failed else 0


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
