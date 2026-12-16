"""``billing.estimate.tokens_low`` is at or under what common tokenizers count (review 3,
2026-12-06), checked against offline emulations of their behaviour, each made
CONSERVATIVE (it counts at most as many tokens as the real tokenizer would):

- o200k-like (GPT-4o): the GPT-4o pre-tokenizer pieces (letters with one leading
  non-letter, digits in groups of up to three, punctuation runs, whitespace runs); a
  piece costs one token per 16 Latin characters (no real token is longer for prose or
  code) and one per 1.7 CJK characters.
- SentencePiece-like (Llama 2, Gemma): split at whitespace, then at every change of
  script, as SentencePiece does with ``split_by_unicode_script`` and ``split_digits`` (their
  defaults): a piece never spans letters and digits or letters and punctuation; digits one
  each; a run of letters or of punctuation one token per 16 characters, CJK one per 1.7.
  (Until 2026-12-06 a word was split only at digits, so ``ihhvSkwRba/o`` counted ONE token;
  a real SentencePiece vocabulary spends several on random base64, and the property test
  failed on base64 against that over-generous emulation, not against a real count.)
- Qwen-like Chinese: CJK at 1.7 characters a token (Chinese-optimised: 1.4 to 1.7).

Texts: English prose, code with deep indentation, CJK, long runs of one character, base64,
and mixtures."""

from __future__ import annotations

import base64
import math
import random
import re

from hypothesis import example, given, settings
from hypothesis import strategies as st

from fugal_gateway.billing.estimate import normalized_chars, pieces_low, tokens_low

_CJK = re.compile(r"[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")
# GPT-4o's pre-tokenizer, simplified to the stdlib (letters as [^\W\d_]).
_O200K = re.compile(
    r"[^\r\n\w]?[^\W\d_]+(?:'[^\W\d_]+)?|\d{1,3}| ?[^\s\w]+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+",
)


def _piece_tokens(piece: str) -> int:
    cjk = len(_CJK.findall(piece))
    rest = len(piece) - cjk
    return max(1, math.ceil(rest / 16) + math.ceil(cjk / 1.7))


def o200k_like(text: str) -> int:
    return sum(_piece_tokens(p) for p in _O200K.findall(text))


# One script per piece: a digit, a CJK run, a letter run, a punctuation/symbol run, "_".
_SCRIPT = re.compile(r"\d|" + _CJK.pattern + r"+|[^\W\d_]+|[^\w\s]+|_+")


def sentencepiece_like(text: str) -> int:
    n = 0
    for word in text.split():
        # Digits one by one (split_digits); no piece spans a change of script.
        for run in _SCRIPT.findall(word):
            n += 1 if run.isdigit() else _piece_tokens(run)
    n += len(re.findall(r"\s+", text)) // 16  # long whitespace runs cost something
    return n


def qwen_like(text: str) -> int:
    cjk = len(_CJK.findall(text))
    return math.ceil(cjk / 1.7) + o200k_like(_CJK.sub("", text)) if cjk else o200k_like(text)


TOKENIZERS = (o200k_like, sentencepiece_like, qwen_like)

WORDS = "the of and to in is it that for on with as was by this be are from at or an".split()
WORDS += "gateway supplier reservation official price token answer request balance".split()


def english(rng: random.Random, n: int) -> str:
    out = []
    for i in range(n):
        w = rng.choice(WORDS)
        out.append(w.capitalize() if i % 12 == 0 else w)
        if i % 12 == 11:
            out[-1] += "."
        elif rng.random() < 0.08:
            out[-1] += ","
    return " ".join(out)


def code(rng: random.Random, n: int) -> str:
    lines = []
    for i in range(n):
        indent = " " * (4 * rng.randint(0, 6))
        lines.append(f"{indent}if value_{i} > {rng.randint(0, 999)}:")
        lines.append(f'{indent}    total += compute(value_{i}, "{rng.choice(WORDS)}")')
    return "\n".join(lines)


def cjk(rng: random.Random, n: int) -> str:
    return "".join(rng.choice("日本語のテキスト中文文本한국어") for _ in range(n))


def runs(rng: random.Random, n: int) -> str:
    return rng.choice([" ", "=", "a", "-", "\n", "0"]) * n


def b64(rng: random.Random, n: int) -> str:
    return base64.b64encode(rng.randbytes(n)).decode()


KINDS = (english, code, cjk, runs, b64)


def test_each_kind_at_or_under_every_tokenizer():
    rng = random.Random(61206)
    for kind in KINDS:
        for n in (1, 3, 10, 100, 1_000, 5_000):
            text = kind(rng, n)
            est = tokens_low(text)
            for tok in TOKENIZERS:
                assert est <= tok(text), (kind.__name__, n, tok.__name__, est, tok(text))


# Deterministic (review 6): a fixed seed and no example database, so every run checks the
# same cases; the base64 mixtures that failed against the old emulation are pinned below.
@settings(max_examples=300, deadline=None, derandomize=True, database=None)
@given(
    st.lists(st.tuples(st.sampled_from(range(len(KINDS))), st.integers(1, 400)), max_size=6),
    st.integers(0, 2**32),
)
@example(parts=[(4, 223)], seed=4236)
@example(parts=[(4, 147)], seed=8086)
@example(parts=[(3, 272), (4, 167)], seed=17935)
@example(parts=[(4, 93)], seed=40349)
def test_mixtures_at_or_under_every_tokenizer(parts, seed):
    rng = random.Random(seed)
    text = "\n".join(KINDS[k](rng, n) for k, n in parts)
    est = tokens_low(text)
    for tok in TOKENIZERS:
        assert est <= tok(text), (tok.__name__, est, tok(text))


@settings(max_examples=300, deadline=None, derandomize=True, database=None)
@given(st.text(max_size=400))
def test_any_text_at_or_under_the_o200k_like_count(text):
    assert tokens_low(text) <= o200k_like(text)


def test_the_rule_on_record():
    assert normalized_chars("a    b\n\n\nc====d") == 7  # "a b\nc=d"
    assert tokens_low(" " * 10_000) == 0
    assert tokens_low("=" * 10_000) == 0
    assert tokens_low("a" * 10_000) == 0  # one character, one run: min(1 // 4, 1)
    assert pieces_low("Hello, world 12345") == 2 + 2
    assert tokens_low("日本語のテキスト" * 500) == 1_000


# Base64 strings the old emulation counted at fewer tokens than ``tokens_low`` (review 6).
# A real SentencePiece or o200k vocabulary spends a token per 2 to 3 characters of random
# base64; ``tokens_low`` stays at or under four characters a token and one per letter run.
B64_SEEN = [
    "vm+fYqxMCcKCBufjVZSqazQvXQo6XkhC+rQo9w==",
    "ihhvSkwRba/o",
    "b/geePTHAHvVZfFI",
    "BGoJuTtarq/gz2PJSvM5xEBMReEU7pTnsWO1JkI=",
    "ASgDYpsd/dbZ/DCVlFe+Lnts4Ddzj/8=",
]


def test_base64_cases_on_record():
    for text in B64_SEEN:
        est = tokens_low(text)
        assert est <= normalized_chars(text) // 4
        for tok in TOKENIZERS:
            assert est <= tok(text), (text, tok.__name__, est, tok(text))
    assert sentencepiece_like("ihhvSkwRba/o") == 3  # ihhvSkwRba | / | o
    assert tokens_low("ihhvSkwRba/o") == 2


def test_base64_seeded_sweep():
    """2,000 random base64 strings of 1 to 300 bytes, a fixed seed."""
    rng = random.Random(20261206)
    for _ in range(2_000):
        text = b64(rng, rng.randint(1, 300))
        est = tokens_low(text)
        for tok in TOKENIZERS:
            assert est <= tok(text), (text, tok.__name__, est, tok(text))
