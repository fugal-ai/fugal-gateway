"""Pick once per conversation (``fugal/auto``, 2026-12-17).

A conversation's later turns reuse the router's FIRST pick instead of running the router
again. Two reasons, both measured in the launch router's work (2026-12-16):

- Provider prompt caches belong to one model. Switching models mid-conversation pays full
  input price on the whole history and loses the cache the first model wrote.
- The head reads the latest user message only (its first 2,048 tokens), which says little
  about a follow-up turn ("thanks, and shorter?"); the first message is what it was fit on.

The key is ``handlers.answer.conversation_key``: a hash of the account, the product, and the
buyer's ``prompt_cache_key`` when it sent one, else the system prompt, the tools and the first
user message (never content: a hash, kept in memory only). So it is per account by
construction, and a new conversation (another first message) picks fresh.

- **What is reused**: the entry, its scores and ranking (``p_solve``, ``ranked``,
  ``alternatives``) from the first pass. The call sent is rebuilt for THIS turn by the
  picker (``CorePicker.repick``: the entry's own pinned request with this turn's smaller
  ``max_tokens``, this turn's composed system prompt and temperature), with no forward pass.
  A picker that cannot rebuild a call gets no reuse.
- **Bounded**: at most ``max_entries`` conversations (least recently used dropped first),
  each kept ``ttl_s`` after its LAST use (a conversation idle for longer picks fresh).
- **Never across heads**: each entry records the head that made it (its sha256); after a
  head change the next turn picks fresh.
- **Nothing persists**: in memory only, lost at a restart or a release (the next turn then
  picks fresh). Not part of the hand-off.

Off (``ttl_s`` 0, the default): every turn runs the router, as before.
``FUGAL_GATEWAY_STICKY_PICK_S`` / ``FUGAL_GATEWAY_STICKY_PICK_MAX``. ``status()`` is the
``sticky_picks`` block of the operator ``/health``.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class _Held:
    head: str | None
    pick: Any
    last_used: float


class StickyPicks:
    def __init__(
        self,
        ttl_s: float = 0.0,
        max_entries: int = 20_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_s = max(0.0, float(ttl_s))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._held: OrderedDict[str, _Held] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.expired = 0

    @property
    def enabled(self) -> bool:
        return self.ttl_s > 0

    def get(self, key: str | None, head: str | None) -> Any:
        """The pick this conversation was first given, or None (off, unknown, expired, or
        made by another head). A hit counts as a use: the conversation's time restarts."""
        if not self.enabled or not key:
            return None
        held = self._held.get(key)
        now = self._clock()
        if held is None:
            self.misses += 1
            return None
        if now - held.last_used > self.ttl_s or held.head != head:
            del self._held[key]
            self.expired += 1
            self.misses += 1
            return None
        held.last_used = now
        self._held.move_to_end(key)
        self.hits += 1
        return held.pick

    def put(self, key: str | None, head: str | None, pick: Any) -> None:
        """Remember a fresh pick for its conversation (a no-op when off or keyless)."""
        if not self.enabled or not key or pick is None:
            return
        self._held[key] = _Held(head, pick, self._clock())
        self._held.move_to_end(key)
        while len(self._held) > self.max_entries:
            self._held.popitem(last=False)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "ttl_s": self.ttl_s,
            "max_entries": self.max_entries,
            "entries": len(self._held),
            "hits": self.hits,
            "misses": self.misses,
            "expired": self.expired,
        }
