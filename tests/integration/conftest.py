"""Fixtures for the integration tests: the loop built from fakes, the supplier keys the
adapters read at call time, and the rule that no secret or body text reaches a log."""

from __future__ import annotations

import logging

import pytest

from tests.app import world as W
from tests.app.conftest import leaked
from tests.finalizer.helpers import TEST_SEED

from .world import build_loop

NODE_SECRET = "5e" * 32  # tests.fakes.relay.FakeRelay's default node secret


@pytest.fixture(autouse=True)
def no_secret_or_body_in_logs(caplog):
    """Around every test here: nothing a buyer sent, nothing a provider answered, no
    credential, no relay node secret and no signing key material in any log record."""
    caplog.set_level(logging.DEBUG)
    yield
    found = leaked(caplog.records)
    for r in caplog.records:
        text = r.getMessage() + " " + repr(r.args)
        for secret in (NODE_SECRET, TEST_SEED.hex()):
            if secret in text:
                found.append(f"a secret in {r.name}: {r.getMessage()[:80]}")
    assert not found, "log lines carry secrets or body text:\n  " + "\n  ".join(found)


@pytest.fixture(autouse=True)
def supplier_keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", W.OPENROUTER_KEY)
    monkeypatch.setenv("CHEAPER_API_KEY", W.RESELLER_KEY)
    monkeypatch.setenv("HOST_API_KEY", W.RESELLER_KEY)
    monkeypatch.delenv("FUGAL_API_KEY", raising=False)


@pytest.fixture
async def loop(tmp_path):
    w = build_loop(tmp_path)
    yield w
    await w.aclose()
