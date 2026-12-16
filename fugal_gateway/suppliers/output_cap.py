"""The buyer's ``max_tokens``, enforced by the gateway on an upstream that over-delivers
(2026-12-15, the lead's 15e blocker: Venice's E2EE models ignore ``max_tokens``; the paid
probe asked for 8 output tokens and got 13, 37, 30 and 147).

``cap_output`` wraps an adapter's delta stream. It counts the output the upstream produced,
answer text and reasoning fragments alike (on the OpenAI wire ``max_tokens`` covers both),
with the gateway's own LOW token estimate (``billing.estimate.tokens_low``, the one it bills
by when a supplier's usage is missing). That estimate is at or under what common tokenizers
count, so an upstream that keeps to ``max_tokens`` is never cut. Once the estimate reaches
``max_tokens``:

- the text fragment that crosses it is cut to the longest prefix that stays within it, and
  nothing more of the answer (text, reasoning, tool calls) is passed on;
- the stream is still read to its end, so the supplier's usage frame (what it generated, and
  what we pay it for) arrives and is recorded as our cost;
- the stream ends with finish reason ``length`` (a stop-sequence end no longer applies).

What the buyer is BILLED is bounded separately, on every route (``Run._bound_billed_usage``
and, for miners, ``Run._bound_miner_usage``): output at the ``max_tokens`` sent. So the house
pays for the over-delivery (a subsidy on a subsidized route, else a sale below cost, both
recorded) and the buyer never pays for more than it asked for.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from fugal_gateway.billing.estimate import tokens_low
from fugal_gateway.contracts.types import Delta, DeltaKind

log = logging.getLogger(__name__)

FINISH_LENGTH = "length"


def _is_reasoning(d: Delta) -> bool:
    # ``suppliers.base.reasoning_delta``: a USAGE delta without counts, carrying the text.
    return d.kind is DeltaKind.USAGE and d.usage is None


class OutputCount:
    """The output produced so far, estimated low: answer text and reasoning, each counted
    over its whole text (a word split across fragments is one word)."""

    def __init__(self, max_tokens: int) -> None:
        self.max_tokens = int(max_tokens)
        self._text: list[str] = []
        self._text_len = 0
        self._reasoning: list[str] = []
        self._reasoning_len = 0
        self.capped = False

    def _within(self, text_len: int, reasoning_len: int) -> bool:
        """Cheap first: ``tokens_low`` is at most a quarter of the characters."""
        return text_len // 4 + reasoning_len // 4 <= self.max_tokens

    def _tokens(self, text: str, reasoning: str) -> int:
        return tokens_low(text) + tokens_low(reasoning)

    def add_reasoning(self, piece: str) -> bool:
        """Count a reasoning fragment; False when it takes the output past the cap."""
        self._reasoning.append(piece)
        self._reasoning_len += len(piece)
        if self._within(self._text_len, self._reasoning_len):
            return True
        if self._tokens("".join(self._text), "".join(self._reasoning)) <= self.max_tokens:
            return True
        self.capped = True
        return False

    def add_text(self, piece: str) -> str:
        """Count an answer fragment; returns what of it may be passed on (all of it, a
        prefix when it crosses the cap, "" once capped)."""
        if self.capped:
            return ""
        if self._within(self._text_len + len(piece), self._reasoning_len):
            self._text.append(piece)
            self._text_len += len(piece)
            return piece
        before, reasoning = "".join(self._text), "".join(self._reasoning)
        if self._tokens(before + piece, reasoning) <= self.max_tokens:
            self._text.append(piece)
            self._text_len += len(piece)
            return piece
        # The longest prefix within the cap (tokens_low never falls as text is added).
        lo, hi = 0, len(piece)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._tokens(before + piece[:mid], reasoning) <= self.max_tokens:
                lo = mid
            else:
                hi = mid - 1
        kept = piece[:lo]
        self._text.append(kept)
        self._text_len += len(kept)
        self.capped = True
        return kept


async def cap_output(
    source: AsyncIterator[Delta], max_tokens: int, *, route_id: str = ""
) -> AsyncIterator[Delta]:
    """``source`` with its answer cut at ``max_tokens`` (module docstring). Usage frames,
    errors and the end always pass; the stream is read to its end."""
    count = OutputCount(max_tokens)
    try:
        async for d in source:
            if d.kind is DeltaKind.TEXT:
                kept = count.add_text(d.text)
                if kept:
                    yield (
                        d
                        if kept == d.text
                        else Delta(kind=DeltaKind.TEXT, text=kept, model_echo=d.model_echo)
                    )
                continue
            if _is_reasoning(d):
                if not count.capped and count.add_reasoning(d.text):
                    yield d
                continue
            if d.kind is DeltaKind.TOOL_CALL:
                if not count.capped:
                    yield d
                continue
            if d.kind is DeltaKind.DONE and count.capped:
                log.info(
                    "route %s: the upstream went past max_tokens %d; the answer was cut there "
                    "(finish_reason length) and read to its end for its usage",
                    route_id,
                    count.max_tokens,
                )
                yield Delta(
                    kind=DeltaKind.DONE,
                    model_echo=d.model_echo,
                    finish_reason=FINISH_LENGTH,
                    stop_sequence=None,
                )
                continue
            yield d
    finally:
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            await aclose()
