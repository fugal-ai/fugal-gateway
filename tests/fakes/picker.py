"""A deterministic ``Picker`` for tests. No model, no torch, no network.

The same query always gives the same pick. Which entry wins is taken from a hash of the
query, so a test that wants a particular entry passes ``always=<entry id>``.

The request fields have the shape a protocol v4 menu entry gives
(``fugal.menu_v4.MenuEntry.request``): model, max_tokens, optional reasoning, and a
provider order with fallbacks off. As in fugal-core, a caller's smaller ``max_tokens`` is
honoured and a larger one is not. That cap is part of ``request_fields`` (the call sent)
but not of ``request_sha256``, which is the hash of the entry's own request: the key a
parity record is stored under.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.types import RouterPick, request_sha256

HOUSE_PROMPT = "You are Fugal (fake house prompt)."


@dataclass(frozen=True)
class FakeEntry:
    id: str
    request: Mapping[str, Any]
    est_cost_usd: float = 0.0005
    # The menu's measured mean output per call, whole tokens (RouterPick.mean_output_tokens);
    # None for an entry with no measurement (reserved at its full budget).
    mean_out_tokens: int | None = None


DEFAULT_ENTRIES: tuple[FakeEntry, ...] = (
    FakeEntry(
        "openai/gpt-6.1-sol@high",
        {
            "model": "openai/gpt-6.1-sol",
            "max_tokens": 32000,
            "reasoning": {"effort": "high"},
            "provider": {"order": ["openai"], "allow_fallbacks": False},
        },
        0.000412,
        2500,
    ),
    FakeEntry(
        "xiaomi/mimo-v2.6-flash@none",
        {
            "model": "xiaomi/mimo-v2.6-flash",
            "max_tokens": 8192,
            "provider": {"order": ["xiaomi", "deepinfra"], "allow_fallbacks": False},
        },
        0.000021,
        600,
    ),
    FakeEntry(
        "anthropic/claude-haiku-4.5@none",
        {
            "model": "anthropic/claude-haiku-4.5",
            "max_tokens": 16384,
            "provider": {"order": ["anthropic"], "allow_fallbacks": False},
        },
        0.000187,
        900,
    ),
)

# p_solve by rank, best first; longer menus repeat the last value.
P_BY_RANK = (0.8731, 0.6412, 0.4107)
LAMBDA = 1.0


@dataclass
class FakePicker:
    """Implements ``fugal_gateway.contracts.types.Picker``.

    ``calls`` records every ``pick`` and ``ranking`` call, for tests that assert the
    router was (or was not) consulted.
    """

    entries: Sequence[FakeEntry] = DEFAULT_ENTRIES
    scores_are_odds: bool = True
    # The subnet protocol the fake head declares: 4 (odds, the shape its entries mimic);
    # 5 for a head whose scores only order the models; None for an identity that says none.
    protocol: int | None = 4
    always: str | None = None
    timeout_s: float = 180.0
    calls: list[tuple[str, str]] = field(default_factory=list)

    @property
    def identity(self) -> Mapping[str, Any]:
        return {
            "source": "subnet",
            "head_sha256": "0" * 64,
            "models": len(self.entries),
            "scores_are_odds": self.scores_are_odds,
            "protocol": self.protocol,
        }

    def _ranked(self, query: str) -> list[FakeEntry]:
        entries = list(self.entries)
        if self.always is not None:
            first = next(e for e in entries if e.id == self.always)
            return [first] + [e for e in entries if e is not first]
        shift = hashlib.sha256(query.encode()).digest()[0] % len(entries)
        return entries[shift:] + entries[:shift]

    @staticmethod
    def _p(rank: int) -> float:
        return P_BY_RANK[min(rank, len(P_BY_RANK) - 1)]

    def pick(self, query: str, *, max_tokens: int | None, client_system: str | None) -> RouterPick:
        self.calls.append(("pick", query))
        ranked = self._ranked(query)
        first = ranked[0]
        entry_request = copy.deepcopy(dict(first.request))
        request = copy.deepcopy(entry_request)
        if (
            isinstance(max_tokens, int)
            and not isinstance(max_tokens, bool)
            and 0 < max_tokens < request["max_tokens"]
        ):
            request["max_tokens"] = max_tokens
        cs = (client_system or "").strip()
        return RouterPick(
            entry_id=first.id,
            request_fields=request,
            request_sha256=request_sha256(entry_request),  # the entry's own, never a capped call
            p_solve=self._p(0),
            ranked=tuple(e.id for e in ranked[:3]),
            scores_are_odds=self.scores_are_odds,
            system_prompt=HOUSE_PROMPT + ("\n\n" + cs if cs else ""),
            timeout_s=self.timeout_s,
            temperature=None,
            alternatives=tuple(e.id for e in ranked[1:3]),
            mean_output_tokens=first.mean_out_tokens,
        )

    def entry_request(self, entry_id: str) -> Mapping[str, Any] | None:
        """The entry's own pinned request (what ``request_sha256`` hashes), or None for an
        unknown entry. The shape ``DefaultSelector(entry_request=...)`` takes."""
        for e in self.entries:
            if e.id == entry_id:
                return copy.deepcopy(dict(e.request))
        return None

    def ranking(self, query: str) -> Sequence[Mapping[str, Any]]:
        self.calls.append(("ranking", query))
        return [
            {
                "model": e.id,
                "p_solve": round(self._p(i), 4),
                "est_cost_usd": round(e.est_cost_usd, 6),
                "utility": round(self._p(i) - LAMBDA * e.est_cost_usd, 4),
            }
            for i, e in enumerate(self._ranked(query))
        ]
