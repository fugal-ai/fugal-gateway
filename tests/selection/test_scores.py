"""``selection.scores``: which heads' scores are odds, and the flat-score watch."""

from __future__ import annotations

import pytest

from fugal_gateway.selection.scores import ScoreSpread, head_protocol, scores_are_odds, why


@pytest.mark.parametrize(
    ("identity", "says", "odds"),
    [
        ({"source": "research", "format": "v2"}, True, True),
        ({"source": "research"}, False, False),
        ({"source": "subnet", "protocol": 3}, True, True),
        ({"source": "subnet", "protocol": 4}, True, True),
        ({"source": "subnet", "protocol": 5}, True, False),
        ({"source": "subnet", "protocol": 4}, False, False),
        ({"source": "subnet", "protocol": 2}, True, False),
        ({"source": "subnet", "protocol": None}, True, False),
        ({"source": "subnet", "protocol": True}, True, False),  # a bool is not a protocol
        ({"source": "subnet", "protocol": "4"}, True, False),
        ({"source": "fake", "protocol": 4}, True, False),
        ({}, True, False),
        (None, True, False),
    ],
)
def test_scores_are_odds(identity, says, odds):
    assert scores_are_odds(identity, says) is odds


def test_head_protocol_and_why():
    assert head_protocol({"protocol": 5}) == 5
    assert head_protocol({"protocol": False}) is None and head_protocol(None) is None
    v5 = why({"source": "subnet", "protocol": 5}, True)
    assert v5.startswith("A protocol 5 head is judged on its real picks")
    assert "are odds" in why({"source": "subnet", "protocol": 4}, True)
    assert "research head" in why({"source": "research"}, True)
    assert why({"source": "subnet", "protocol": 4}, False).startswith("The router does not say")
    assert why({}, True) == "The head's kind is not known to give odds."


def test_spread_counts_distinct_questions_and_forgets_the_oldest():
    s = ScoreSpread(size=5, min_questions=3, min_spread=0.05)
    assert s.snapshot() == {"questions": 0, "spread": None} and not s.flat()
    for _ in range(10):
        s.note("same question", 0.5)  # one visitor pressing the same example
    assert s.snapshot() == {"questions": 1, "spread": None} and not s.flat()
    s.note("b", 0.51)
    s.note("c", 0.52)
    assert s.snapshot() == {"questions": 3, "spread": 0.02} and s.flat()
    s.note("d", 0.9)
    assert not s.flat()
    for q in "efghi":  # five newer questions push the others out
        s.note(q, 0.3)
    assert s.snapshot() == {"questions": 5, "spread": 0.0} and s.flat()
    s.note("j", None)  # not a number: ignored
    s.note("k", True)
    assert s.snapshot()["questions"] == 5
