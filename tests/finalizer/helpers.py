"""Builders for the finalizer tests. No real key, user, price or chain."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ulid import ULID

from fugal_gateway.chain.reader import PoolInputs
from fugal_gateway.contracts import money
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    SupplierRoute,
    TrustTier,
)
from fugal_gateway.finalizer import (
    ArtifactSigner,
    EpochFinalizer,
    FakeEpochClock,
    FinalizerConfig,
    FinalizerState,
    LocalDirPublisher,
    PublishError,
)
from fugal_gateway.finalizer.artifact import UPLOAD_ORDER, epoch_prefix
from fugal_gateway.finalizer.job import INDEX_KEY
from fugal_gateway.ledger import SqliteJournal
from tests.fakes.chain import FakeChain

# The well-known development addresses: valid SS58, nobody's money.
ALICE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
CHARLIE = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"

NETUID = 70
# A test-only ed25519 seed, derived from a public string. It signs nothing real.
TEST_SEED = hashlib.sha256(b"fugal-gateway finalizer TEST key, not a secret").digest()

POOL = PoolInputs(
    emission_alpha_rao=360_000_000_000,  # 1 alpha a block for 360 blocks
    miner_share_ppb=410_000_000,
    mech_split_u16=32_768,
    alpha_price_tao_ppb=12_500_000,  # 0.0125 TAO per alpha
    tao_usd_micro=412_340_000,  # $412.34 per TAO
)


class Crash(BaseException):
    """A process death: not an Exception, so nothing in the job catches it."""


def journal_row(
    *,
    hotkey: str = ALICE,
    product: str = "anthropic/claude-x",
    provider: str = "anthropic",
    worker: str = "w1",
    earn_pico: int = 0,
    tokens: tuple[int, int] = (0, 0),
    state: str = "settled",
    request_id: str | None = None,
    collected_micro: int | None = None,
) -> dict[str, Any]:
    """A journal row as ``epoch_rows`` returns it, with only the fields the finalizer reads.
    A settled row is fully collected unless ``collected_micro`` says otherwise."""
    served = state != "abandoned"
    bill_micro = money.pico_to_micro_charge(earn_pico) if served else None
    if state == "settled":
        collected = bill_micro if collected_micro is None else collected_micro
    else:
        collected = 0 if served else None
    return {
        "bill_micro": bill_micro,
        "collected_micro": collected,
        "request_id": request_id or str(ULID()),
        "state": state,
        "miner_hotkey": hotkey,
        "product_id": product,
        "worker_id": worker,
        "route_id": f"miner:{worker}:{provider}:{product}",
        "miner_earn_pico": earn_pico if served else None,
        "input_tokens": tokens[0] if served else None,
        "output_tokens": tokens[1] if served else None,
    }


def serve(
    journal: SqliteJournal,
    *,
    hotkey: str = ALICE,
    product: str = "anthropic/claude-x",
    provider: str = "anthropic",
    worker: str = "w1",
    earn_pico: int = 1_000_000,
    tokens: tuple[int, int] = (100, 20),
    state: str = "settled",
    retail: PriceRow | None = None,
    purchased_ever: bool | None = None,
) -> str:
    """Drive a real journal row for a miner request to ``state`` by legal transitions.
    ``retail``: the official rates recorded on the row at open (none by default).
    ``purchased_ever``: whether the account had bought credit (unknown by default)."""
    rid = str(ULID())
    route = SupplierRoute(
        route_id=f"miner:{worker}:{provider}:{product}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=product,
        upstream_model=product,
        cost_source=CostSource.PRICED,
        price=PriceRow(in_pico=1, out_pico=1),
        miner_hotkey=hotkey,
        worker_id=worker,
    )
    journal.open(
        JournalOpen(
            request_id=rid,
            principal=Principal(
                user_id="00000000-0000-4000-8000-000000000001",
                kind=PrincipalKind.API_KEY,
                key_id="key-1",
                tier=TrustTier.ALL,
            ),
            product_id=product,
            route=route,
            pay_tier=PayTier.PAID,
            retail=retail,
            purchased_ever=purchased_ever,
        )
    )
    if state == "abandoned":
        journal.abandon(rid, "upstream failed before any byte")
        return rid
    journal.usage_known(
        rid,
        Usage(input_tokens=tokens[0], output_tokens=tokens[1]),
        Cost(earn_pico, CostSource.PRICED),
        Charge(
            cost_pico=earn_pico, bill_pico=earn_pico, miner_earn_pico=earn_pico, policy="market"
        ),
    )
    if state == "settled":
        journal.settled(rid, 5_000_000)
    elif state == "rejected":
        journal.rejected(rid, "account deleted")
    return rid


class RecordingPublisher:
    """A local directory that remembers every put, and can be told to fail or to die."""

    def __init__(self, root: Path) -> None:
        self.inner = LocalDirPublisher(root)
        self.root = root
        self.puts: list[str] = []
        self.fail_puts = 0  # the next N puts raise PublishError
        self.fail_gets = 0
        self.crash_at: int | None = None  # die instead of doing put number N (0-based)
        self.crash_after: int | None = None  # die right after put number N lands
        self.index_puts: list[bytes] = []  # every ledger index written, in order
        self.fail_index = False  # index puts raise PublishError

    def get(self, key: str) -> bytes | None:
        if self.fail_gets > 0:
            self.fail_gets -= 1
            raise PublishError("store down")
        return self.inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        if key == INDEX_KEY:  # the ledger index: kept apart from the artifact's uploads
            if self.fail_index:
                raise PublishError("store down for the index")
            self.inner.put(key, data)
            self.index_puts.append(data)
            return
        if self.crash_at is not None and len(self.puts) == self.crash_at:
            raise Crash
        if self.fail_puts > 0:
            self.fail_puts -= 1
            raise PublishError("store down")
        self.inner.put(key, data)
        self.puts.append(key)
        if self.crash_after is not None and len(self.puts) == self.crash_after + 1:
            raise Crash

    def stored(self, epoch_id: str) -> dict[str, bytes]:
        out = {}
        for name in UPLOAD_ORDER:
            data = self.inner.get(f"{epoch_prefix(epoch_id)}/{name}")
            if data is not None:
                out[name] = data
        return out


@dataclass
class Env:
    """Everything a finalizer needs. ``finalizer()`` builds a NEW one over the same
    journal, store and state directory, which is what a restarted process is."""

    journal: SqliteJournal
    chain: FakeChain
    clock: FakeEpochClock
    signer: ArtifactSigner
    store: RecordingPublisher
    state_dir: Path
    config: FinalizerConfig

    def finalizer(self) -> EpochFinalizer:
        return EpochFinalizer(
            self.config,
            journal=self.journal,
            chain=self.chain,
            clock=self.clock,
            signer=self.signer,
            publisher=self.store,
            state=FinalizerState(self.state_dir),
        )

    def head_to(self, block: int) -> None:
        self.chain.advance(block - self.chain._head)

    def epoch_id(self, index: int) -> str:
        return self.clock.epoch_id(index)

    def unassigned(self) -> int:
        return len(self.journal.unassigned_miner_rows(include_abandoned=True))
