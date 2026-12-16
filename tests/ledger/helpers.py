"""Shared builders for the ledger tests. Nothing here is a real key, user or price."""

from __future__ import annotations

from ulid import ULID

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

USER = "00000000-0000-4000-8000-000000000001"
MINER_HOTKEY = "5" + "G" * 47  # the shape of an ss58 address, not a real one
KINDS = ("paid", "free", "miner")

RETAIL = PriceRow(
    in_pico=3_000_000, out_pico=15_000_000, cached_in_pico=300_000, row_id="row-7", sha256="ab" * 32
)

# Deliberately not multiples of a microdollar, so the boundary rounding shows.
COST_PICO = 1_234_567_891  # -> 1235 micro (rounded up)
BILL_PICO = 1_728_395_048  # -> 1729 micro (rounded up)
COST_MICRO = 1235
BILL_MICRO = 1729
USAGE = Usage(input_tokens=1200, output_tokens=340, cached_tokens=200)


def new_id() -> str:
    return str(ULID())


def principal(user: str = USER) -> Principal:
    return Principal(user_id=user, kind=PrincipalKind.API_KEY, key_id="key-1", tier=TrustTier.ALL)


def aggregator_route() -> SupplierRoute:
    return SupplierRoute(
        route_id="openrouter:model-a",
        supplier_id="openrouter",
        cls=SupplierClass.AGGREGATOR,
        product_id="vendor/model-a",
        upstream_model="vendor/model-a",
        cost_source=CostSource.REPORTED,
        pinned=True,
    )


def miner_route(hotkey: str = MINER_HOTKEY, worker: str = "worker-1") -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:{worker}:model-a",
        supplier_id=f"miner:{worker}",
        cls=SupplierClass.MINER,
        product_id="vendor/model-a",
        upstream_model="vendor/model-a",
        cost_source=CostSource.PRICED,
        price=RETAIL.discounted(1000),
        miner_hotkey=hotkey,
        worker_id=worker,
    )


def make_open(request_id: str | None = None, kind: str = "paid", user: str = USER) -> JournalOpen:
    """`kind` is one of KINDS: a paid aggregator call, a free-tier call, a paid miner call."""
    return JournalOpen(
        request_id=request_id or new_id(),
        principal=principal(user),
        product_id="vendor/model-a",
        route=miner_route() if kind == "miner" else aggregator_route(),
        pay_tier=PayTier.FREE if kind == "free" else PayTier.PAID,
        entry_id="vendor/model-a@high" if kind != "miner" else None,
        retail=RETAIL,
    )


def amounts(
    kind: str = "paid", *, cost_pico: int = COST_PICO, bill_pico: int = BILL_PICO
) -> tuple[Usage, Cost, Charge]:
    """Usage, cost and charge that are legal for a row of this kind."""
    if kind == "free":
        return (
            USAGE,
            Cost(cost_pico, CostSource.REPORTED),
            Charge(cost_pico=cost_pico, bill_pico=0, policy="free"),
        )
    if kind == "miner":
        return (
            USAGE,
            Cost(cost_pico, CostSource.PRICED),
            Charge(
                cost_pico=cost_pico, bill_pico=bill_pico, miner_earn_pico=cost_pico, policy="market"
            ),
        )
    return (
        USAGE,
        Cost(cost_pico, CostSource.REPORTED),
        Charge(cost_pico=cost_pico, bill_pico=bill_pico, policy="legacy_margin"),
    )


class FakeClock:
    """Unix milliseconds that only move when a test says so."""

    def __init__(self, start_ms: int = 1_800_000_000_000) -> None:
        self.ms = start_ms

    def __call__(self) -> int:
        return self.ms

    def advance(self, seconds: float) -> None:
        self.ms += int(seconds * 1000)
