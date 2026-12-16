from __future__ import annotations

import pytest

SECRET = "sk-test-NOT-A-REAL-KEY-7f3a9c"


@pytest.fixture
def key_env(monkeypatch):
    """A fake key in a test-only variable; returns the variable's NAME."""
    monkeypatch.setenv("G6_TEST_KEY", SECRET)
    return "G6_TEST_KEY"


class Sleeps:
    """Records the waits an adapter asks for instead of sleeping."""

    def __init__(self):
        self.waits: list[float] = []

    async def __call__(self, s: float) -> None:
        self.waits.append(s)


@pytest.fixture
def sleeps():
    return Sleeps()
