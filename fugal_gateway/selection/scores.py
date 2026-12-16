"""Whether the served head's scores are chances of a right answer, or only an order.

A head's number per model (``p_solve``) is a sigmoid, so it always looks like a
probability. It is one only when the head was trained and judged as one:

- a research head (fugal-core ``format`` v1/v2, identity ``source: "research"``) is fit on
  graded answers with a log-loss objective;
- a subnet head of protocol 3 or 4 won its seat on the Brier score of its odds
  (fugal-subnet ``docs/INVARIANTS.md``: "I3 — the seat goes to honest, sharp odds (v3)",
  and "Rule A, the odds test" for v4).

Protocol 5 judges a head on its real picks only, accuracy against cost on RouterArena's
formula. fugal-subnet ``docs/MINER_GUIDE.md`` ("Moving to protocol v5"): "Prediction odds
no longer decide anything; they are only how your head picks." A v5 head's numbers order
the models and nothing more: the live champion of 2026-12-04 scored twenty very different
questions between 0.48 and 0.50.

fugal-core still reports ``scores_are_odds: true`` for a v5 head (``fugal/router.py``,
``scores_are_odds``: every protocol in ``menu_v4.MENU_PROTOCOLS = (4, 5)`` is taken as
odds). So the gateway does not take the router's word alone: the router's answer is a
ceiling, and the head's identity must also place it in a kind known to be odds. Anything
the rule cannot place (an unknown source, a missing protocol, a protocol not listed here,
v6 included until someone checks it) is not odds.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

SOURCE_RESEARCH = "research"
SOURCE_SUBNET = "subnet"
# Subnet protocols whose seat was decided on the odds themselves (Brier score).
ODDS_PROTOCOLS = frozenset({3, 4})


def head_protocol(identity: Mapping[str, Any] | None) -> int | None:
    """The served head's subnet protocol from its identity, or None (a research head, or
    an identity that does not say)."""
    value = (identity or {}).get("protocol")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def scores_are_odds(identity: Mapping[str, Any] | None, router_says: Any) -> bool:
    """True only when the router says so AND the head is of a kind whose scores were
    judged as odds: a research head, or a subnet head of protocol 3 or 4."""
    if not router_says:
        return False
    source = (identity or {}).get("source")
    if source == SOURCE_RESEARCH:
        return True
    if source == SOURCE_SUBNET:
        return head_protocol(identity) in ODDS_PROTOCOLS
    return False


def why(identity: Mapping[str, Any] | None, router_says: Any) -> str:
    """One plain sentence for the operator: why the scores are, or are not, odds."""
    source = (identity or {}).get("source")
    protocol = head_protocol(identity)
    if scores_are_odds(identity, router_says):
        if source == SOURCE_RESEARCH:
            return "A research head, fit on graded answers: its scores are odds."
        return f"A protocol {protocol} head won its seat on its odds: its scores are odds."
    if not router_says:
        return "The router does not say its scores are odds."
    if source == SOURCE_SUBNET and protocol is not None and protocol >= 5:
        return (
            f"A protocol {protocol} head is judged on its real picks, not on its scores: "
            "they order the models and are not chances of a right answer."
        )
    if source == SOURCE_SUBNET:
        return f"A subnet head of protocol {protocol} was not judged on its odds."
    return "The head's kind is not known to give odds."


class ScoreSpread:
    """The top pick's score over the last previews of distinct questions.

    A head whose scores are odds gives very different chances to "capital of Australia"
    and to a hard proof. When the last ``min_questions`` or more distinct questions all
    scored their top pick within ``min_spread`` of each other, the scores are not acting
    as odds whatever the head declares. Questions are kept as a hash, in memory only; a
    repeated question counts once (its latest score), so one visitor pressing the same
    example cannot raise the alarm.
    """

    def __init__(
        self, *, size: int = 50, min_questions: int = 20, min_spread: float = 0.05
    ) -> None:
        self.size = size
        self.min_questions = min_questions
        self.min_spread = min_spread
        self._top: OrderedDict[bytes, float] = OrderedDict()

    def note(self, query: str, top: Any) -> None:
        if isinstance(top, bool) or not isinstance(top, int | float):
            return
        key = hashlib.sha256(query.encode("utf-8", "replace")).digest()
        self._top.pop(key, None)
        self._top[key] = float(top)
        while len(self._top) > self.size:
            self._top.popitem(last=False)

    def snapshot(self) -> dict[str, Any]:
        """``questions``: distinct questions held; ``spread``: max minus min of their top
        scores (None below two)."""
        values = list(self._top.values())
        spread = round(max(values) - min(values), 4) if len(values) >= 2 else None
        return {"questions": len(values), "spread": spread}

    def flat(self) -> bool:
        snap = self.snapshot()
        return (
            snap["questions"] >= self.min_questions
            and snap["spread"] is not None
            and snap["spread"] < self.min_spread
        )
