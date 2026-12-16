"""The parity harness: run a router entry's pinned call and a candidate supplier route on
the same graded questions, test whether their accuracy is equivalent, and write a signed
parity record. ``tools/parity_run.py`` is the command; ``docs/PARITY.md`` explains it.

Mock mode is the default and calls nothing real. A live run costs money and refuses to
start without the owner's approval reference, a spend cap and an explicit yes-spend.
"""

from .inputs import (
    CandidateRoute,
    InputError,
    RouterEntry,
    entry_request_hash,
    load_candidate,
    load_entry,
    parse_candidate,
    parse_entry,
)
from .questions import (
    ChoiceLetterGrader,
    ExactMatchGrader,
    Question,
    QuestionSet,
    QuestionSetError,
    load_question_set,
    parse_question_set,
    smoke_set,
)
from .record import build_record, load_signing_key, sign_and_write
from .runner import (
    ArmResult,
    Estimate,
    Mode,
    ParityRun,
    Refused,
    ResultsFileError,
    RunOptions,
    RunOutcome,
    SpendCapReached,
    usd_text,
)
from .stats import TostResult, paired_tost, questions_needed

__all__ = [
    "ArmResult",
    "CandidateRoute",
    "ChoiceLetterGrader",
    "Estimate",
    "ExactMatchGrader",
    "InputError",
    "Mode",
    "ParityRun",
    "Question",
    "QuestionSet",
    "QuestionSetError",
    "Refused",
    "ResultsFileError",
    "RouterEntry",
    "RunOptions",
    "RunOutcome",
    "SpendCapReached",
    "TostResult",
    "build_record",
    "entry_request_hash",
    "load_candidate",
    "load_entry",
    "load_question_set",
    "load_signing_key",
    "paired_tost",
    "parse_candidate",
    "parse_entry",
    "parse_question_set",
    "questions_needed",
    "sign_and_write",
    "smoke_set",
    "usd_text",
]
