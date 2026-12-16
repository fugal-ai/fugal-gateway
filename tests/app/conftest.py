"""Fixtures for the application tests: a gateway built from fakes, and the rule that
applies to every test here: no secret and no body text in any log line."""

from __future__ import annotations

import logging

import pytest

from tests.fakes.picker import HOUSE_PROMPT
from tests.fakes.supabase import ANON_KEY, SERVICE_KEY

from . import world as W

CANARIES = (
    SERVICE_KEY,
    ANON_KEY,
    W.TOKEN,
    W.API_KEY,
    W.OPENROUTER_KEY,
    W.RESELLER_KEY,
    "PROMPT-CANARY",
    "SYSTEM-CANARY",
    "ANSWER-CANARY",
    "CANARY",
    HOUSE_PROMPT,
    "fake house prompt",
    "Bearer ",
    "Authorization",
    # What the fake upstream puts in its error bodies: an upstream's words never reach a log.
    "insufficient_quota",
    "acct_upstream",
)


def leaked(records: list[logging.LogRecord]) -> list[str]:
    """Every (canary, logger) pair found in the formatted messages or raw arguments."""
    out = []
    for r in records:
        text = r.getMessage() + " " + repr(r.args) + " " + str(r.exc_text or "")
        if r.exc_info:
            text += " " + repr(r.exc_info[1])
        for c in CANARIES:
            if c in text:
                out.append(f"{c!r} in {r.name}: {r.getMessage()[:120]}")
    return out


@pytest.fixture(autouse=True)
def no_secret_or_body_in_logs(caplog):
    """Runs around EVERY test in tests/app: all loggers at DEBUG, and afterwards nothing
    a buyer sent, nothing a supplier answered and no credential may be in any record."""
    caplog.set_level(logging.DEBUG)
    yield
    found = leaked(caplog.records)
    assert not found, "log lines carry secrets or body text:\n  " + "\n  ".join(found)


@pytest.fixture(autouse=True)
def supplier_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", W.OPENROUTER_KEY)
    monkeypatch.setenv("CHEAPER_API_KEY", W.RESELLER_KEY)
    monkeypatch.setenv("HOST_API_KEY", W.RESELLER_KEY)
    monkeypatch.delenv("FUGAL_API_KEY", raising=False)


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


@pytest.fixture
def request_lines(caplog):
    """The request log lines emitted so far, parsed."""
    import json

    def lines() -> list[dict]:
        return [
            json.loads(r.getMessage().split(" ", 1)[1])
            for r in caplog.records
            if r.name == "fugal_gateway.request"
        ]

    return lines
