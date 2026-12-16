from __future__ import annotations

import pytest

from fugal_gateway.finalizer import ArtifactSigner, FakeEpochClock, FinalizerConfig
from fugal_gateway.ledger import SqliteJournal
from tests.fakes.chain import FakeChain
from tests.ledger.helpers import FakeClock

from .helpers import NETUID, POOL, TEST_SEED, Env, RecordingPublisher


@pytest.fixture
def journal(tmp_path):
    j = SqliteJournal(tmp_path / "journal.sqlite", clock=FakeClock())
    yield j
    j.close()


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "artifact.key"
    path.write_bytes(TEST_SEED)
    path.chmod(0o600)
    return path


@pytest.fixture
def signer(key_file):
    return ArtifactSigner.from_file(key_file)


@pytest.fixture
def env(tmp_path, journal, signer) -> Env:
    """Epochs of 100 blocks, the finalized head in epoch 10. With a margin of 80, epoch
    E (pinned block 100 * (E + 1)) can be published while the head is below pinned + 20."""
    chain = FakeChain(head=1050)
    chain.set_pool_inputs(NETUID, 1, POOL, block=0)
    return Env(
        journal=journal,
        chain=chain,
        clock=FakeEpochClock(100),
        signer=signer,
        store=RecordingPublisher(tmp_path / "store"),
        state_dir=tmp_path / "state",
        config=FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=80),
    )
