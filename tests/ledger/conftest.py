from __future__ import annotations

import pytest

from fugal_gateway.ledger import SqliteJournal

from .fake_billing import FileBilling
from .helpers import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "journal.sqlite"


@pytest.fixture
def journal(db_path, clock):
    j = SqliteJournal(db_path, clock=clock)
    yield j
    j.close()


@pytest.fixture
def billing(tmp_path) -> FileBilling:
    return FileBilling(tmp_path / "billing.sqlite")
