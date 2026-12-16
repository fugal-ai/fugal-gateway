"""A fake TD for the carry-over tests: a real journal, registry and finalizer under a
temporary "encrypted volume", mock quotes, and the mock peer check. No hardware, no key
that signs anything real, no network."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from fugal_gateway.attest.sealed import MockQuoteSource
from fugal_gateway.carryover import gate, handoff, peers
from fugal_gateway.finalizer import (
    ArtifactSigner,
    EpochFinalizer,
    FakeEpochClock,
    FinalizerConfig,
    FinalizerState,
    LocalDirPublisher,
)
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.registry import NodeSecret, RegistryStore
from fugal_gateway.registry.store import WorkerRegistration
from tests.fakes.chain import FakeChain
from tests.fakes.relay import TestMiner
from tests.finalizer.helpers import NETUID, POOL, TEST_SEED
from tests.ledger.helpers import FakeClock

# Test-only keys from public strings. They sign nothing real.
PEERS_SEED = hashlib.sha256(b"fugal-gateway carryover peers TEST key, not a secret").digest()
OTHER_SEED = hashlib.sha256(b"fugal-gateway carryover OTHER test key").digest()
HK = TestMiner(seed=1).address
NODE_SECRET = "5e" * 32
T0 = 1_797_000_000
ENTRY = "11" * 32 + ":" + "22" * 32


def signer(seed: bytes = PEERS_SEED) -> ArtifactSigner:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return ArtifactSigner(Ed25519PrivateKey.from_private_bytes(seed))


def peers_doc(now: int = T0, seed: bytes = PEERS_SEED, network: str = "test") -> bytes:
    return peers.sign(
        signer(seed), [ENTRY], now - 60, now + 86400, note="rehearsal", network=network
    )


def ledger_signer() -> ArtifactSigner:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return ArtifactSigner(Ed25519PrivateKey.from_private_bytes(TEST_SEED))


@dataclass
class TD:
    """One gateway TD's encrypted volume and its attest service's carry-over."""

    root: Path
    carry: handoff.Carryover

    @property
    def journal_path(self) -> Path:
        return self.root / "journal" / "journal.sqlite"

    def journal(self) -> SqliteJournal:
        return SqliteJournal(self.journal_path, clock=FakeClock())

    def registry(self) -> RegistryStore:
        return RegistryStore(self.root / "miners" / "registry.sqlite")

    def finalizer(self, journal, chain, first_epoch=None) -> EpochFinalizer:
        return EpochFinalizer(
            FinalizerConfig(netuid=NETUID, cutoff_margin_blocks=80, first_epoch=first_epoch),
            journal=journal,
            chain=chain,
            clock=FakeEpochClock(100),
            signer=ledger_signer(),
            publisher=LocalDirPublisher(self.root / "ledger"),
            state=FinalizerState(self.root / "miners" / "finalizer"),
        )

    def park(self) -> None:
        """What serve and control do when the gate is closed: write their park files."""
        for p in gate.WRITERS:
            try:
                gate.wait_until_live(self.root, p, max_wait_s=0, sleep=lambda _s: None)
            except gate.GateError:
                pass


def make_td(tmp_path: Path, name: str, *, clock=lambda: T0, verifier=None) -> TD:
    root = tmp_path / name
    for d in ("journal", "miners", "ledger", "state", "heads", "data"):
        (root / d).mkdir(parents=True, exist_ok=True)
    c = handoff.Carryover(
        root,
        quote=MockQuoteSource().quote,
        verifier=verifier or handoff.MockPeerVerifier(),
        peers_pubkey=signer().public_key_hex,
        network="test",
        ledger_public_key=lambda: ledger_signer().public_key,
        now=clock,
    )
    return TD(root, c)


def chain(head: int = 1050) -> FakeChain:
    c = FakeChain(head=head)
    c.set_pool_inputs(NETUID, 1, POOL, block=0)
    return c


def register_miner(store: RegistryStore) -> str:
    store.invite(HK, T0)
    row, _ = store.register_worker(
        WorkerRegistration(
            hotkey=HK,
            endpoint="https://relay-1.test",
            td_pubkey="a1" * 32,
            tls_spki_sha256="b2" * 32,
            providers=(("openai", ("aaaaaaaaaaaa",)),),
            accepted_terms_version="v1",
            timestamp=T0,
            node_secret=NodeSecret(NODE_SECRET),
        ),
        "d1",
        T0,
        max_workers=8,
    )
    return row.worker_id


class FakeHardware:
    """Stands in for TDX: a quote is a MAC under a key only this object holds, over the
    image the TD runs and its report_data. The verifier checks the MAC, the image against
    the peers list and the binding, as the real one checks Intel's signature, the measured
    image and report_data. An attacker without the key cannot make a quote."""

    def __init__(self) -> None:
        import secrets as _s

        self._key = _s.token_bytes(32)

    def source(self, image: str = ENTRY):
        import hmac as _h
        import json as _j

        def quote(report_data: bytes) -> bytes:
            body = {"image": image, "rd": report_data.hex()}
            mac = _h.new(self._key, _j.dumps(body, sort_keys=True).encode(), "sha256").hexdigest()
            return _j.dumps({**body, "mac": mac}).encode()

        return quote

    def verifier(self):
        hw = self

        class V:
            mock = False

            def check(self, blob, expected, entries):
                import hmac as _h
                import json as _j

                try:
                    doc = _j.loads(blob)
                    body = {"image": doc["image"], "rd": doc["rd"]}
                    mac = _h.new(
                        hw._key, _j.dumps(body, sort_keys=True).encode(), "sha256"
                    ).hexdigest()
                except (ValueError, KeyError, TypeError):
                    raise handoff.CarryoverError("bad quote", 403) from None
                if not _h.compare_digest(mac, doc.get("mac", "")):
                    raise handoff.CarryoverError("not signed by the hardware", 403)
                if doc["image"] not in entries:
                    raise handoff.CarryoverError("image not on the peers list", 403)
                if doc["rd"] != expected.hex():
                    raise handoff.CarryoverError("report_data mismatch", 403)
                return doc["image"]

        return V()


def make_hw_td(tmp_path: Path, name: str, hw: FakeHardware, image: str = ENTRY, clock=lambda: T0):
    td = make_td(tmp_path, name, clock=clock, verifier=hw.verifier())
    td.carry.quote = hw.source(image)
    return td
