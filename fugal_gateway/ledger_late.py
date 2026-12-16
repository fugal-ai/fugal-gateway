"""The late-ledger watch behind ``fugal-gateway check --ledger <base url>``.

Mechanism 1 pays miners from one signed ledger per epoch (docs/CONTRACTS.md section 8),
published at ``<base>/<epoch_id>/`` with ``_FINALIZED`` written last, and listed newest first
in ``<base>/index.json``. The finalizer publishes epoch E from the first block of E+1 until
``FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS`` (60) before E+2 starts; a validator burns the epoch
about 35 blocks before E+2 starts. A ledger that misses that window burns every miner's pay
for the epoch, so this check says so while there is still time to act.

How late is judged. Nothing in the published files carries a wall-clock time (the manifest
holds only ``published_at_block``, and reading a block's time needs the chain), so the check
keeps its own clock in ``--state``: the time at which it first saw the current newest
finalized epoch. A new ledger is due one epoch (360 blocks, 12 s each: 72 minutes) after the
last. The ledger is LATE when the newest finalized epoch has stood for ``late_after_epochs``
epochs (default 1.5: 108 minutes), that is about 36 minutes after the next ledger was due and
about 24 minutes before the finalizer's cutoff. The age is counted from when this check first
saw the epoch, which is at most one timer interval (10 minutes) after the publication, so the
alert comes between 108 and 118 minutes after the last publication. A fresh state has no
history: its first sighting counts as age 0, so an already-late ledger is announced about 108
minutes after the first run, not at once.

One sentence per problem, no changing number in it (``check.alert_text`` alerts on a change of
the set): "late" while the newest finalized epoch stands still, and "unreadable" when the index
or the ``_FINALIZED`` marker cannot be read on ``unreadable_runs`` runs in a row. A recovery is
announced when the set empties. Standard library only; the requests are public GETs and free.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_BASE = "https://fugalai.com/ledger/inference/v1"
BLOCK_S = 12
BLOCKS_PER_EPOCH = 360
EPOCH_S = BLOCK_S * BLOCKS_PER_EPOCH  # 4320 s: 72 minutes
DEFAULT_LATE_AFTER_EPOCHS = 1.5
DEFAULT_UNREADABLE_RUNS = 3
DEFAULT_TIMEOUT_S = 10.0
MARKER_TRIES = 3  # newest epochs whose _FINALIZED is asked for before giving up
MAX_BODY = 1_000_000

# (method, url, headers, body or None, timeout_s) -> (HTTP status, body bytes). Raises on a
# transport failure or a timeout. Same shape as ``outside.Http``.
Http = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]


@dataclass(frozen=True)
class Observation:
    """What one run saw: the newest finalized epoch, or why it could not tell."""

    newest: int | None
    newest_id: str | None = None
    error: str | None = None


def read_newest(base: str, http: Http, timeout_s: float = DEFAULT_TIMEOUT_S) -> Observation:
    """The newest epoch of the index whose ``_FINALIZED`` marker answers 200."""
    base = base.rstrip("/")
    headers = {"accept": "application/json"}
    try:
        status, body = http("GET", f"{base}/index.json", headers, None, timeout_s)
    except Exception as e:  # noqa: BLE001 - reported by class, never by text
        return Observation(
            None, error=f"the ledger index could not be fetched ({type(e).__name__})"
        )
    if status != 200:
        return Observation(None, error=f"the ledger index answered HTTP {status}")
    try:
        doc = json.loads(body)
        rows = doc["epochs"]
        epochs = [(int(r["epoch_index"]), str(r["epoch_id"])) for r in rows]
    except (ValueError, KeyError, TypeError):
        return Observation(None, error="the ledger index is not in its published shape")
    if not epochs:
        return Observation(None, error="the ledger index lists no epoch")
    epochs.sort(reverse=True)  # the index is newest first; do not rely on it
    for index, epoch_id in epochs[:MARKER_TRIES]:
        try:
            status, _ = http("GET", f"{base}/{epoch_id}/_FINALIZED", headers, None, timeout_s)
        except Exception as e:  # noqa: BLE001
            return Observation(
                None, error=f"a ledger marker could not be fetched ({type(e).__name__})"
            )
        if status == 200:
            return Observation(index, epoch_id)
    return Observation(None, error="no newest epoch of the index has its _FINALIZED marker")


def late_sentence(newest_id: str, newest: int, late_after_s: float) -> str:
    next_id = f"e{newest + 1:08d}"
    minutes = round(late_after_s / 60)
    return (
        f"The mechanism-1 ledger is late: the newest finalized epoch is {newest_id} and no "
        f"newer one has been published for over {minutes} minutes (a ledger is due every "
        f"{EPOCH_S // 60}). If {next_id} is not published before the finalizer's cutoff, every "
        "miner's pay for it burns."
    )


def unreadable_sentence(why: str) -> str:
    return f"The ledger cannot be read: {why}; the lateness of the ledger is not known."


def judge(
    obs: Observation,
    state: Mapping[str, Any],
    now: float,
    *,
    late_after_s: float,
    unreadable_runs: int = DEFAULT_UNREADABLE_RUNS,
) -> tuple[list[str], dict[str, Any]]:
    """(problem sentences, the ledger part of the next state)."""
    newest = state.get("newest")
    first_seen = state.get("first_seen")
    bad_runs = state.get("unreadable", 0)
    newest = newest if isinstance(newest, int) else None
    first_seen = float(first_seen) if isinstance(first_seen, int | float) else None
    bad_runs = bad_runs if isinstance(bad_runs, int) and bad_runs >= 0 else 0

    problems: list[str] = []
    if obs.newest is None:
        bad_runs += 1
        if bad_runs >= max(1, unreadable_runs):
            problems.append(unreadable_sentence(obs.error or "unknown"))
        # The standing clock is kept: an unreadable run says nothing about the epoch.
        return problems, {"newest": newest, "first_seen": first_seen, "unreadable": bad_runs}

    if newest != obs.newest or first_seen is None:
        newest, first_seen = obs.newest, now  # a new ledger: its clock starts at this sighting
    elif first_seen > now:  # the clock went back: start again rather than guess
        first_seen = now
    if now - first_seen >= late_after_s:
        problems.append(late_sentence(obs.newest_id or f"e{newest:08d}", newest, late_after_s))
    return problems, {"newest": newest, "first_seen": first_seen, "unreadable": 0}
