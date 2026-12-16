"""Graded question sets and the graders that mark an answer right or wrong.

A question set is a JSONL file, one question per line::

    {"id": "q-0001", "prompt": "What is 6 x 7? Reply with the number only.",
     "grade": {"kind": "exact", "answer": "42"}}
    {"id": "q-0002", "prompt": "...\\nA) ...\\nB) ...\\nReply with the letter only.",
     "grade": {"kind": "choice", "answer": "B"}}

The set's identity in a parity record is the sha256 of the file's exact bytes, so a set
that is edited in any way is a different set.

Two graders, both deterministic and both free of any model call:

- ``exact``: the answer equals one of the accepted answers after normalisation (Unicode
  NFKC, case folded, whitespace collapsed, surrounding quotes, brackets and final
  punctuation removed). ``answer`` may be one string or a list of accepted strings.
- ``choice``: a multiple-choice letter (A to Z). The letter is read from an explicit
  "answer: X" / "the answer is (X)" phrase (the last one wins), or from a reply that is
  nothing but the letter. Anything else is wrong: the grader never guesses.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Protocol

SMOKE_SET_ID = "smoke-test-not-an-evaluation"
MAX_SET_BYTES = 64 * 1024 * 1024
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class QuestionSetError(ValueError):
    """A question set that cannot be used."""


# --------------------------------------------------------------------------- graders


class Grader(Protocol):
    """Marks one answer. ``grader_id`` names the grader and its version in the record."""

    grader_id: str

    def check_rule(self, rule: Mapping[str, Any]) -> None:
        """Raise QuestionSetError if ``rule`` is not one this grader can apply."""

    def grade(self, answer: str, rule: Mapping[str, Any]) -> bool: ...


_STRIP_EDGES = " \t\r\n\"'`*_()[]{}<>.,;:!?“”‘’"


def normalise(text: str) -> str:
    """The text ``exact`` compares: NFKC, case folded, whitespace collapsed, edge quotes,
    brackets and punctuation removed."""
    t = unicodedata.normalize("NFKC", text).casefold()
    t = " ".join(t.split())
    return t.strip(_STRIP_EDGES)


class ExactMatchGrader:
    grader_id = "exact/1"

    def check_rule(self, rule: Mapping[str, Any]) -> None:
        ans = rule.get("answer")
        answers = [ans] if isinstance(ans, str) else ans
        if (
            not isinstance(answers, list)
            or not answers
            or not all(isinstance(a, str) and normalise(a) for a in answers)
        ):
            raise QuestionSetError("an exact rule needs a non-empty answer or list of answers")

    def grade(self, answer: str, rule: Mapping[str, Any]) -> bool:
        ans = rule["answer"]
        accepted = {normalise(a) for a in ([ans] if isinstance(ans, str) else ans)}
        return normalise(answer) in accepted


_ANSWER_PHRASE = re.compile(
    r"\banswer\s*(?:is|:|=|-)?\s*(?:option\s*)?[\(\[]?\s*([A-Za-z])\s*[\)\]]?(?![A-Za-z])",
    re.IGNORECASE,
)
_BARE_LETTER = re.compile(r"^[\(\[]?([A-Za-z])[\)\]]?[.:]?$")


def choice_letter(answer: str) -> str | None:
    """The letter an answer chose, or None if it did not plainly choose one."""
    text = unicodedata.normalize("NFKC", answer).strip().strip("*_`")
    found = _ANSWER_PHRASE.findall(text)
    if found:
        return found[-1].upper()
    m = _BARE_LETTER.match(text)
    return m.group(1).upper() if m else None


class ChoiceLetterGrader:
    grader_id = "choice/1"

    def check_rule(self, rule: Mapping[str, Any]) -> None:
        ans = rule.get("answer")
        if not isinstance(ans, str) or not re.fullmatch(r"[A-Za-z]", ans):
            raise QuestionSetError("a choice rule needs one answer letter")

    def grade(self, answer: str, rule: Mapping[str, Any]) -> bool:
        return choice_letter(answer) == rule["answer"].upper()


GRADERS: Mapping[str, Grader] = {"exact": ExactMatchGrader(), "choice": ChoiceLetterGrader()}


# --------------------------------------------------------------------------- sets


@dataclass(frozen=True)
class Question:
    qid: str
    prompt: str
    rule: Mapping[str, Any]  # {"kind": "exact" | "choice", "answer": ...}

    @property
    def grader(self) -> Grader:
        return GRADERS[self.rule["kind"]]

    def grade(self, answer: str) -> bool:
        return self.grader.grade(answer, self.rule)


@dataclass(frozen=True)
class QuestionSet:
    set_id: str
    sha256: str  # of the file's exact bytes
    questions: Sequence[Question]
    smoke: bool = False  # the built-in example: proves the plumbing, measures nothing

    @property
    def grader_id(self) -> str:
        """Every grader the set uses, e.g. ``"choice/1+exact/1"``."""
        return "+".join(sorted({q.grader.grader_id for q in self.questions}))


def parse_question_set(raw: bytes, set_id: str, *, smoke: bool = False) -> QuestionSet:
    if len(raw) > MAX_SET_BYTES:
        raise QuestionSetError("question set is too large")
    if not _ID.match(set_id or ""):
        raise QuestionSetError("set id must be 1-128 characters of [A-Za-z0-9._:-]")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise QuestionSetError("question set is not UTF-8") from None
    questions: list[Question] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            raise QuestionSetError(f"line {lineno}: not JSON") from None
        if not isinstance(obj, dict):
            raise QuestionSetError(f"line {lineno}: not an object")
        qid, prompt, rule = obj.get("id"), obj.get("prompt"), obj.get("grade")
        if not isinstance(qid, str) or not _ID.match(qid):
            raise QuestionSetError(f"line {lineno}: id must be 1-128 of [A-Za-z0-9._:-]")
        if qid in seen:
            raise QuestionSetError(f"line {lineno}: duplicate id {qid!r}")
        if not isinstance(prompt, str) or not prompt.strip():
            raise QuestionSetError(f"line {lineno}: prompt must be non-empty text")
        if not isinstance(rule, dict) or rule.get("kind") not in GRADERS:
            raise QuestionSetError(f"line {lineno}: grade.kind must be one of {sorted(GRADERS)}")
        try:
            GRADERS[rule["kind"]].check_rule(rule)
        except QuestionSetError as e:
            raise QuestionSetError(f"line {lineno}: {e}") from None
        seen.add(qid)
        questions.append(Question(qid=qid, prompt=prompt, rule=dict(rule)))
    if not questions:
        raise QuestionSetError("question set is empty")
    return QuestionSet(
        set_id=set_id,
        sha256=hashlib.sha256(raw).hexdigest(),
        questions=tuple(questions),
        smoke=smoke,
    )


def load_question_set(path: str | Path, set_id: str | None = None) -> QuestionSet:
    p = Path(path)
    if p.stat().st_size > MAX_SET_BYTES:
        raise QuestionSetError("question set is too large")
    return parse_question_set(p.read_bytes(), set_id or p.stem)


def smoke_set() -> QuestionSet:
    """The built-in example set. A SMOKE TEST of the plumbing, not an evaluation: eight
    easy questions cannot show two routes are equivalent, and the tool refuses to spend
    money on it."""
    raw = resources.files(__package__).joinpath("smoke_set.jsonl").read_bytes()
    return parse_question_set(raw, SMOKE_SET_ID, smoke=True)
