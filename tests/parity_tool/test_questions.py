"""Question sets, the two graders, and the built-in smoke set."""

import hashlib
import json

import pytest

from fugal_gateway.parity_tool.questions import (
    SMOKE_SET_ID,
    ChoiceLetterGrader,
    ExactMatchGrader,
    QuestionSetError,
    choice_letter,
    load_question_set,
    normalise,
    parse_question_set,
    smoke_set,
)


def line(**kw) -> bytes:
    base = {"id": "q1", "prompt": "p", "grade": {"kind": "exact", "answer": "x"}}
    base.update(kw)
    return json.dumps(base).encode() + b"\n"


@pytest.mark.parametrize(
    "answer, ok",
    [
        ("42", True),
        (" 42. ", True),
        ("**42**", True),
        ('"42"', True),
        ("４２", True),  # full-width digits, NFKC
        ("42 apples", False),
        ("The answer is 42", False),  # exact means exact: no extraction
        ("", False),
    ],
)
def test_exact_match(answer, ok):
    assert ExactMatchGrader().grade(answer, {"answer": "42"}) is ok


def test_exact_accepts_any_listed_answer_and_folds_case():
    g = ExactMatchGrader()
    assert g.grade("366 Days", {"answer": ["366", "366 days"]})
    assert g.grade("AU", {"answer": "Au"})
    assert normalise("  Hello   World!  ") == "hello world"


@pytest.mark.parametrize(
    "answer, letter",
    [
        ("C", "C"),
        ("(c)", "C"),
        ("B.", "B"),
        ("The answer is (D).", "D"),
        ("Answer: a", "A"),
        ("I think A, but on reflection the answer is B", "B"),
        ("**C**", "C"),
        ("Probably C or D", None),  # no plain choice: never guessed
        ("", None),
        ("Cat", None),
    ],
)
def test_choice_letter(answer, letter):
    assert choice_letter(answer) == letter
    assert ChoiceLetterGrader().grade(answer, {"answer": "C"}) is (letter == "C")


def test_set_sha_is_over_exact_bytes(tmp_path):
    raw = line(id="a") + line(id="b", grade={"kind": "choice", "answer": "B"})
    p = tmp_path / "s.jsonl"
    p.write_bytes(raw)
    s = load_question_set(p)
    assert s.set_id == "s" and s.sha256 == hashlib.sha256(raw).hexdigest()
    assert [q.qid for q in s.questions] == ["a", "b"]
    assert s.grader_id == "choice/1+exact/1"
    assert not s.smoke
    # One byte more is another set.
    p.write_bytes(raw + b"\n")
    assert load_question_set(p).sha256 != s.sha256


@pytest.mark.parametrize(
    "raw, why",
    [
        (b"", "empty"),
        (b"not json\n", "not JSON"),
        (line() + line(), "duplicate"),
        (line(grade={"kind": "llm-judge", "answer": "x"}), "grade.kind"),
        (line(grade={"kind": "choice", "answer": "AB"}), "letter"),
        (line(grade={"kind": "exact", "answer": []}), "answer"),
        (line(prompt=""), "prompt"),
        (line(id="bad id"), "id"),
    ],
)
def test_bad_sets_are_refused(raw, why):
    with pytest.raises(QuestionSetError, match=why):
        parse_question_set(raw, "s")


def test_smoke_set_is_labelled_and_marked():
    s = smoke_set()
    assert s.smoke and s.set_id == SMOKE_SET_ID == "smoke-test-not-an-evaluation"
    assert len(s.questions) == 8
    assert all(q.prompt.startswith("SMOKE TEST, NOT AN EVALUATION.") for q in s.questions)
    for q in s.questions:  # its own answer keys grade as right
        ans = q.rule["answer"]
        assert q.grade(ans if isinstance(ans, str) else ans[0])
