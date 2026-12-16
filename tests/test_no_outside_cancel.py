"""Every outer deadline in the gateway, audited (load test 2026-12-07, ``httpclient.py``): an
HTTP call cancelled from outside while it waits for a connection locks the pool for good.

A new ``asyncio.wait_for`` / ``asyncio.timeout`` / ``timeout_at`` makes this test fail until
it is added below with the reason it cannot cancel an HTTP call. Around anything that makes
HTTP calls, use ``httpclient.wait_without_cancelling`` (or httpx's own timeouts) instead."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "fugal_gateway"
PATTERN = re.compile(r"asyncio\.(wait_for|timeout|timeout_at)\(")

AUDITED: dict[str, tuple[int, str]] = {
    "stream/relay.py": (
        2,
        "the supplier read's deadline once the buyer has left: supplier pools are larger than "
        "the admission cap lets calls run (httpclient.supplier_limits), so no call queues for "
        "a connection, and cancelling a body read closes its connection cleanly; and the "
        "bounded read of a complete answer's last body bytes (``Relay._drain``), a body read",
    ),
    "handlers/run.py": (
        2,
        "the run's watchdog reads the relay's queue (no HTTP); the input sample waits on a "
        "thread (SQLite)",
    ),
    "handlers/picks.py": (2, "shielded router passes and their futures (no HTTP)"),
    "ledger/reconcile.py": (1, "an Event between passes"),
    "ledger/settle.py": (
        1,
        "the usage-detail queue's join at shutdown (no HTTP; the workers then stopped call "
        "through the shielded shared client)",
    ),
    "handlers/jobs.py": (1, "an Event between job passes"),
    "registry/api.py": (1, "an Event between registry ticks"),
    "attest/service.py": (
        1,
        "the wait for one of the two quote slots (an asyncio.Semaphore; no HTTP; the quote and "
        "the TLS read run in a thread after the slot is held)",
    ),
    "handlers/admission.py": (
        1,
        "every write to the buyer (review 7 follow-up, FUGAL_GATEWAY_SEND_STALL_S): a wait on "
        "the CLIENT's socket (the server's write buffer draining), never on an HTTP client "
        "call, so it cannot leave a connection pool slot behind",
    ),
    "wire/middleware.py": (
        1,
        "the request body's deadline (review 7, FUGAL_GATEWAY_BODY_READ_S): a wait on the "
        "CLIENT's socket (ASGI receive), never on an HTTP client call, so it cannot leave a "
        "connection pool slot behind; every body reader (read_json, the btauth raw body, the "
        "registry's) goes through ``read_body``",
    ),
}


def test_every_outer_deadline_is_audited():
    found: Counter[str] = Counter()
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        for line in path.read_text().splitlines():
            if not line.lstrip().startswith("#") and PATTERN.search(line):
                found[rel] += 1
    assert dict(found) == {k: n for k, (n, _) in AUDITED.items()}


def test_the_money_and_auth_paths_wait_without_cancelling():
    for rel in ("ledger/settle.py", "handlers/credits.py", "handlers/info.py"):
        assert "wait_without_cancelling" in (ROOT / rel).read_text(), rel
