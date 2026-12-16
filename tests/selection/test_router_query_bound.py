"""The router query is cut before the router tokenises it, to a length that keeps every
token the router reads (selection/router_pick.bound_router_query)."""

import glob
import os
import random

import pytest

from fugal_gateway.selection.router_pick import (
    ROUTER_QUERY_MARGIN_TOKENS,
    ROUTER_TOKEN_MAX_CHARS,
    CorePicker,
    bound_router_query,
)

LIMIT = (2048 + ROUTER_QUERY_MARGIN_TOKENS) * ROUTER_TOKEN_MAX_CHARS


def test_short_queries_and_routers_without_a_cap_are_untouched():
    assert bound_router_query("hello", 2048) == "hello"
    q = "x" * (LIMIT + 10)
    assert bound_router_query(q, None) is q
    assert bound_router_query(q, True) is q
    assert bound_router_query(q, 0) is q
    assert bound_router_query(q, 2048) == "x" * LIMIT
    assert bound_router_query("x" * LIMIT, 2048) == "x" * LIMIT


class _Router:
    identity = {"input_cap_tokens": 2048}
    models = ("m",)
    mean_cost = (0.001,)
    lam = 1.0

    def __init__(self):
        self.seen = []

    def route(self, query, with_odds=False):
        self.seen.append(len(query))
        return (["m"], [0.5], [0.5]) if with_odds else (["m"], [0.5])


def test_the_picker_hands_the_router_the_bounded_query():
    r = _Router()
    picker = CorePicker(r, compose_system=lambda s: s or "")
    picker.ranking("y" * (16 * 1024 * 1024))
    assert r.seen == [LIMIT]


def _tokenizer_files():
    named = os.environ.get("FUGAL_TEST_TOKENIZERS")
    if named:
        return [p for p in named.split(os.pathsep) if p]
    hub = os.path.expanduser("~/.cache/huggingface/hub")
    return sorted(
        glob.glob(f"{hub}/models--Qwen--Qwen3.5-0.8B/snapshots/*/tokenizer.json")
        + glob.glob(f"{hub}/models--Qwen--Qwen3-0.6B/snapshots/*/tokenizer.json")
    )


@pytest.mark.parametrize("path", _tokenizer_files() or [None])
def test_the_cut_keeps_every_token_the_router_reads(path):
    """With the real tokenizer (skipped where it is not installed): the vocabulary's longest
    token is at most ROUTER_TOKEN_MAX_CHARS bytes, and the first 2,048 token ids of
    adversarial queries are identical cut or not."""
    if path is None:
        pytest.skip("no Qwen tokenizer.json here (set FUGAL_TEST_TOKENIZERS)")
    tokenizers = pytest.importorskip("tokenizers")
    import json

    with open(path, encoding="utf-8") as f:
        vocab = json.load(f)["model"]["vocab"]
    assert max(len(k) for k in vocab) <= ROUTER_TOKEN_MAX_CHARS  # byte-level: 1 char = 1 byte
    tok = tokenizers.Tokenizer.from_file(path)
    rng = random.Random(7)
    cjk = "".join(chr(rng.randint(0x4E00, 0x9FFF)) for _ in range(LIMIT + 1000))
    cases = [
        "a" * (3 * LIMIT),
        " " * (3 * LIMIT),
        "\n" * (3 * LIMIT),
        "= " * LIMIT,
        "7" * (2 * LIMIT),
        cjk,
        "\U0001f600" * (LIMIT + 10),
        " ".join(
            rng.choice(["the", "router", "supercalifragilistic", "naïve"]) for _ in range(LIMIT)
        ),
    ]
    for q in cases:
        full = tok.encode("system: x\nuser: " + q).ids[:2048]
        cut = tok.encode("system: x\nuser: " + bound_router_query(q, 2048)).ids
        assert len(cut) >= 2048 and cut[:2048] == full
