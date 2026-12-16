"""The router's safety floor: a new head is served only if it does at least as well as the
served one on our own labelled test set (2026-12-17, for Season 2).

With the follower on, the head the SN70 champion follower lands is loaded beside the served
one and swapped in by the in-process reload (head_reload.py) after its checks. The floor adds
one: before the swap, both routers pick on a FIXED labelled test set baked into the image
(held-out questions from the launch router's data, each with which menu entries answered it
right), and the candidate is served only if its score is at least the incumbent's. Otherwise
the incumbent keeps serving, the candidate is not tried again while the pointer names it, and
the operator ``/health`` says why (``problems``, and ``head_reload.floor``).

- **The set** is a JSONL file, one question per line:
  ``{"qid": str, "text": str, "labels": {"<entry id>": 0 or 1, ...}}``, named by
  ``FUGAL_GATEWAY_ROUTER_FLOOR`` with its sha256 in ``FUGAL_GATEWAY_ROUTER_FLOOR_SHA256``
  (both in the measured compose, so the attestation pins the set). A file whose bytes are not
  that hash stops ``serve``.
- **The score** is the share of questions whose pick (the first row of the router's own
  ranking, ``POST /v1/route``'s order) is labelled right. A pick of an entry the set has no
  label for counts as wrong and is counted (``unlabelled``): a head that routes to models we
  cannot check does not pass on them. Ties pass (candidate >= incumbent).
- **What it costs**: one router pass per question per head, in the reload's thread, each
  pass behind the router's own lock (live picks interleave). The incumbent's score is kept
  per head, so each new candidate costs one pass per question.
- **Off** when unset (every head that passes head_reload's checks is served, as before), and
  inert beside a pinned head (pinned_head.py: nothing is reloaded).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any

from fugal_gateway.config import ConfigError

FLOOR_ENV = "FUGAL_GATEWAY_ROUTER_FLOOR"
FLOOR_SHA_ENV = "FUGAL_GATEWAY_ROUTER_FLOOR_SHA256"
MAX_BYTES = 16 << 20
MAX_ITEMS = 5000
HEX = re.compile(r"[0-9a-f]{64}")


class FloorError(ValueError):
    """A test set that cannot be used."""


@dataclass(frozen=True)
class Item:
    qid: str
    text: str
    labels: Mapping[str, float]


def parse(data: bytes) -> list[Item]:
    items: list[Item] = []
    seen: set[str] = set()
    for n, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise FloorError(f"line {n} is not JSON") from None
        if not isinstance(row, dict) or set(row) != {"qid", "text", "labels"}:
            raise FloorError(f"line {n}: a row is {{qid, text, labels}}")
        qid, text, labels = row["qid"], row["text"], row["labels"]
        if not isinstance(qid, str) or not qid or qid in seen:
            raise FloorError(f"line {n}: qid must be a unique nonempty string")
        if not isinstance(text, str) or not text.strip():
            raise FloorError(f"line {n}: text must be a nonempty string")
        if not isinstance(labels, dict) or not labels:
            raise FloorError(f"line {n}: labels must name at least one entry")
        for k, v in labels.items():
            if not isinstance(k, str) or not k or isinstance(v, bool) or v not in (0, 1):
                raise FloorError(f"line {n}: each label is an entry id -> 0 or 1")
        seen.add(qid)
        items.append(Item(qid, text, {k: float(v) for k, v in labels.items()}))
    if not items:
        raise FloorError("the test set is empty")
    if len(items) > MAX_ITEMS:
        raise FloorError(f"the test set has more than {MAX_ITEMS} questions")
    return items


def load(path: str, sha256: str) -> tuple[list[Item], str]:
    if not HEX.fullmatch(sha256 or ""):
        raise FloorError(f"{FLOOR_SHA_ENV} must be 64 lowercase hex")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        raise FloorError(f"cannot read {path} ({type(e).__name__})") from None
    if len(data) > MAX_BYTES:
        raise FloorError(f"{path} is larger than {MAX_BYTES} bytes")
    got = hashlib.sha256(data).hexdigest()
    if got != sha256:
        raise FloorError(f"{path} has sha256 {got[:16]}..., the compose names {sha256[:16]}...")
    return parse(data), got


def score(ranking: Callable[[str], Sequence[Mapping[str, Any]]], items: Sequence[Item]) -> dict:
    """One head's score on the set (blocking: one router pass per question)."""
    right = unlabelled = 0
    for it in items:
        rows = ranking(it.text)
        pick = str(rows[0]["model"]) if rows else ""
        if pick not in it.labels:
            unlabelled += 1
        elif it.labels[pick] >= 1:
            right += 1
    n = len(items)
    return {"n": n, "right": right, "accuracy": round(right / n, 6), "unlabelled": unlabelled}


class RouterFloor:
    def __init__(self, items: Sequence[Item], set_sha256: str) -> None:
        self.items = list(items)
        self.set_sha256 = set_sha256
        self.scores: dict[str, dict] = {}  # head sha256 -> score
        self.last: dict[str, Any] | None = None

    async def _score(self, picker: Any) -> dict:
        head = str((picker.identity or {}).get("head_sha256"))
        if head not in self.scores:
            self.scores[head] = await asyncio.to_thread(score, picker.ranking, self.items)
        return self.scores[head]

    async def judge(self, candidate: Any, incumbent: Any) -> str | None:
        """None when the candidate may be served (its score >= the incumbent's); else why
        not, for the operator."""
        cand = await self._score(candidate)
        inc = await self._score(incumbent)
        ok = cand["accuracy"] >= inc["accuracy"]
        c_head = str((candidate.identity or {}).get("head_sha256"))
        i_head = str((incumbent.identity or {}).get("head_sha256"))
        self.last = {
            "candidate": c_head,
            "incumbent": i_head,
            "candidate_score": cand,
            "incumbent_score": inc,
            "passed": ok,
        }
        if ok:
            return None
        return (
            f"below the safety floor: {cand['accuracy'] * 100:.1f}% right on our "
            f"{cand['n']}-question test set ({cand['unlabelled']} picks unlabelled) against "
            f"{inc['accuracy'] * 100:.1f}% for the served head {i_head[:16]}"
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "set_sha256": self.set_sha256,
            "questions": len(self.items),
            "scores": {h[:16]: s for h, s in self.scores.items()},
            "last": self.last,
        }


def from_env(env: Mapping[str, str] | MutableMapping[str, str]) -> RouterFloor | None:
    path = (env.get(FLOOR_ENV) or "").strip()
    sha = (env.get(FLOOR_SHA_ENV) or "").strip().lower()
    if not path:
        if sha:
            raise ConfigError(f"{FLOOR_SHA_ENV} is set without {FLOOR_ENV}")
        return None
    if not sha:
        raise ConfigError(f"{FLOOR_ENV} needs {FLOOR_SHA_ENV} (the test set's sha256)")
    try:
        items, got = load(path, sha)
    except FloorError as e:
        raise ConfigError(f"{FLOOR_ENV}: {e}") from None
    return RouterFloor(items, got)


__all__ = [
    "FLOOR_ENV",
    "FLOOR_SHA_ENV",
    "FloorError",
    "Item",
    "RouterFloor",
    "from_env",
    "load",
    "parse",
    "score",
]
