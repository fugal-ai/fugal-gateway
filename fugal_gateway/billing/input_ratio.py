"""The aggregate input control for miner routes (reviews of PR #10, 2026-11-29).

Per worker and model, the ratio of the input tokens its relay reported to the gateway's
own conservative estimate for the same requests. In the menu sweep every honest row was
at or below 1 (worst 0.873) except a model with a hidden preamble, which is what a catalog
allowance is for. The samples are durable (the journal's ``input_samples``), so a restart
of either process keeps the rolling counts.

A diagnostic only: shown in the operator view and on the board, and a ``/health`` problem
when, with at least ``MIN_SAMPLES`` requests in the last hour, a worker's ratio is

- above 1 on a model with no allowance (the bound is 1.25 x the estimate there, so a ratio
  persistently near it is itself the signal);
- more than ``PEER_FACTOR`` times its peers' median ratio on the model; or, with no peer,
  more than ``PEER_FACTOR`` times the model's own ratio across all workers over the last
  ``HISTORY_S`` (with at least ``HISTORY_MIN_SAMPLES`` there).

It never bills or penalises anything by itself (the per-request bound does that)."""

from __future__ import annotations

import logging
import statistics
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger("fugal_gateway.input_ratio")

WINDOW_S = 3600
MIN_SAMPLES = 5
PEER_FACTOR = 2.0
HISTORY_S = 24 * 3600
HISTORY_MIN_SAMPLES = 20


class _MemoryStore:
    """The samples in memory (tests; a gateway without a journal that keeps them)."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._rows: list[tuple[str, str, int, int, int, int]] = []

    def note_input_sample(
        self, request_id, worker_id, product_id, *, reported, estimate, allowance
    ):
        at = int(self._clock() * 1000)
        self._rows.append((worker_id, product_id, at, reported, estimate, allowance))

    def input_sample_totals(self, since_ms, *, by_worker=True):
        out: dict[tuple, dict[str, Any]] = {}
        for w, p, at, rep, est, allow in self._rows:
            if at < since_ms:
                continue
            key = (w, p) if by_worker else (p,)
            row = out.setdefault(
                key,
                {
                    "worker_id": w,
                    "product_id": p,
                    "samples": 0,
                    "reported": 0,
                    "estimate": 0,
                    "allowance": 0,
                },
            )
            row["samples"] += 1
            row["reported"] += rep
            row["estimate"] += est
            row["allowance"] = max(row["allowance"], allow)
        return [out[k] for k in sorted(out)]


class InputRatios:
    def __init__(
        self,
        journal: Any = None,
        *,
        window_s: float = WINDOW_S,
        min_samples: int = MIN_SAMPLES,
        peer_factor: float = PEER_FACTOR,
        history_s: float = HISTORY_S,
        history_min_samples: int = HISTORY_MIN_SAMPLES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        has = journal is not None and callable(getattr(journal, "input_sample_totals", None))
        self._store = journal if has else _MemoryStore(clock)
        self.window_s, self.min_samples, self.peer_factor = window_s, min_samples, peer_factor
        self.history_s, self.history_min = history_s, history_min_samples
        self._clock = clock

    def record(
        self,
        worker_id: str,
        product_id: str,
        *,
        reported: int,
        estimate: int,
        allowance: int,
        request_id: str = "",
    ) -> None:
        if estimate <= 0 or reported < 0:
            return
        self._store.note_input_sample(
            request_id or f"{worker_id}:{product_id}:{self._clock()}",
            worker_id,
            product_id,
            reported=int(reported),
            estimate=int(estimate),
            allowance=int(allowance),
        )

    def _since(self, seconds: float) -> int:
        return int((self._clock() - seconds) * 1000)

    def _window(self) -> list[dict[str, Any]]:
        try:
            return list(self._store.input_sample_totals(self._since(self.window_s)))
        except Exception as e:
            log.error("input samples unavailable (%s)", type(e).__name__)
            return []

    def ratio(self, worker_id: str, product_id: str) -> float | None:
        for r in self._window():
            if (r["worker_id"], r["product_id"]) == (worker_id, product_id) and r["estimate"]:
                return round(r["reported"] / r["estimate"], 3)
        return None

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {**r, "ratio": round(r["reported"] / r["estimate"], 3)}
            for r in self._window()
            if r["estimate"]
        ]

    def _history(self) -> dict[str, dict[str, Any]]:
        try:
            rows = self._store.input_sample_totals(self._since(self.history_s), by_worker=False)
        except Exception as e:
            log.error("input history unavailable (%s)", type(e).__name__)
            return {}
        return {h["product_id"]: h for h in rows}

    def problems(self) -> list[str]:
        win = [r for r in self.snapshot() if r["samples"] >= self.min_samples]
        history: dict[str, dict[str, Any]] | None = None
        out = []
        for r in win:
            w, p, ratio = r["worker_id"], r["product_id"], r["ratio"]
            peers = [x["ratio"] for x in win if x["product_id"] == p and x["worker_id"] != w]
            if not r["allowance"] and ratio > 1.0:
                out.append(
                    f"Miner worker {w} reports more input than the gateway's own estimate on "
                    f"{p}, a model with no input allowance: check the worker, or whether the "
                    "model adds a hidden preamble (catalog input_allowance_tokens)."
                )
            elif peers and ratio > self.peer_factor * statistics.median(peers):
                out.append(
                    f"Miner worker {w} reports far more input than other workers on {p}: "
                    "check the worker."
                )
            elif not peers:
                if history is None:
                    history = self._history()
                h = history.get(p)
                if h and h["samples"] >= self.history_min and h["estimate"]:
                    if ratio > self.peer_factor * (h["reported"] / h["estimate"]):
                        out.append(
                            f"Miner worker {w} reports far more input on {p} than that model "
                            "has averaged over the last day: check the worker."
                        )
        return out
