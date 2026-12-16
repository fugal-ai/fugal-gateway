"""The buyer's estimate of tokens a supplier did not report (review 3, 2026-12-06).

When an answer is billed without the supplier's usage (a stream broken after text reached
the buyer, a buyer who left before the usage frame, a frame that is not credible), the bill
counts the request's TEXT and the text that reached the buyer, estimated LOW, so the bill is
never above the official price of the tokens really used. The house's cost is recorded
separately, from the relay's own (higher) estimate.

``tokens_low(text)`` is the smaller of two figures:

- the characters, each run of whitespace or of one repeated character counted once, divided
  by 4, rounded down (the reviewer's rule: four characters a token, no credit for padding);
- a count of pieces every common tokenizer spends at least one token on: words (runs of
  letters, an apostrophe inside allowed), groups of up to three digits, and CJK characters
  (Han, kana, Hangul) at two a token (Chinese-optimised tokenizers spend about one token per
  1.4 to 1.7 characters). Whitespace, punctuation and symbols count nothing.

Neither counts image or file data. English prose then comes out at about one token a word
(real tokenizers: 1.2 to 1.4), indented code at its identifiers, a run of one character at
nothing to a quarter token, base64 at about one token per letter-or-digit group.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
_DIGITS = re.compile(r"\d+")


def normalized_chars(text: str) -> int:
    """Characters, each run of whitespace or of one repeated character counted once."""
    n = 0
    prev = ""
    for c in text:
        if c == prev or (c.isspace() and prev.isspace()):
            continue
        n += 1
        prev = c
    return n


def pieces_low(text: str) -> int:
    """Words, digit groups of up to three, and CJK characters at two a token."""
    cjk = len(_CJK.findall(text))
    latin = _CJK.sub(" ", text)
    words = len(_WORD.findall(latin))
    digits = sum(-(-len(m) // 3) for m in _DIGITS.findall(latin))
    return words + digits + cjk // 2


def tokens_low(text: str) -> int:
    """A token count at or under what common tokenizers count for ``text`` (module doc)."""
    if not text:
        return 0
    return min(normalized_chars(text) // 4, pieces_low(text))


def message_text(messages: Any) -> str:
    """The TEXT a request's messages carry: string contents, text parts (any part's ``text``
    string, tool results included) and tool-call arguments, one after another. No JSON keys
    or quoting, no image or file data."""
    out: list[str] = []

    def text_of(value: Any) -> None:
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, list):
            for part in value:
                if isinstance(part, Mapping):
                    if isinstance(part.get("text"), str):
                        out.append(part["text"])
                    elif part.get("type") == "tool_result" and "content" in part:
                        text_of(part.get("content"))

    for m in messages or ():
        if not isinstance(m, Mapping):
            continue
        text_of(m.get("content"))
        for call in m.get("tool_calls") or ():
            fn = call.get("function") if isinstance(call, Mapping) else None
            args = fn.get("arguments") if isinstance(fn, Mapping) else None
            if isinstance(args, str):
                out.append(args)
    return "\n".join(out)
