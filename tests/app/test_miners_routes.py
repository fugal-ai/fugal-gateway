"""Route id agreement: the registry writes a route id, the miner supplier serves the route
under it, the journal records it, and the finalizer reads the provider back out of it.
These tests hold the four together so they cannot drift apart."""

import pytest
from ulid import ULID

from fugal_gateway.contracts.money import PriceRow, Usage, pico_to_nano_earning, price
from fugal_gateway.contracts.types import (
    Charge,
    Cost,
    CostSource,
    JournalOpen,
    PayTier,
    Principal,
    PrincipalKind,
    SupplierClass,
    TrustTier,
)
from fugal_gateway.finalizer.artifact import UNKNOWN_PROVIDER, aggregate, provider_from_route_id
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.registry.offers import OfferRoute, route_id_for
from fugal_gateway.registry.store import NodeSecret, worker_id_for
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.fakes.relay import TestMiner
from tests.registry.conftest import T0, Clock

RETAIL = PriceRow(in_pico=100_000, out_pico=200_000, row_id="retail/x/v1", sha256="ab" * 32)
SLOT = "abcdefghijkl"

# Every shape a provider and a product id can take: the provider pattern is [a-z0-9_-],
# and a product id may itself hold slashes, dots, colons and an @.
CASES = [
    ("openai", "openai/gpt-6.1-sol"),
    ("anthropic", "anthropic/claude-haiku-4.5"),
    ("open-router_2", "example/open-8b"),
    ("deepinfra", "meta-llama/llama-4:free"),
    ("x", "vendor/model:with:colons@2026-11"),
    ("openai", "miner:looks:like:a:route"),
    ("a_b", "plain"),
]


def offer_route(worker_id: str, hotkey: str, provider: str, product: str) -> OfferRoute:
    return OfferRoute(
        route_id=route_id_for(worker_id, provider, product),
        worker_id=worker_id,
        hotkey=hotkey,
        provider=provider,
        product_id=product,
        upstream_model=product.split("/", 1)[-1],
        price=RETAIL.discounted(1500),
        discount_bp=1500,
        caps=("stream",),
    )


def write_snapshot(path, hotkey: str, endpoint: str, pairs) -> str:
    worker_id = worker_id_for(hotkey, endpoint)
    doc = snap.worker_document(
        worker_id=worker_id,
        hotkey=hotkey,
        endpoint=endpoint,
        tls_spki_sha256="cd" * 32,
        node_secret=NodeSecret("5e" * 32),
        providers={provider: (SLOT,) for provider, _ in pairs},
        routes=[offer_route(worker_id, hotkey, provider, product) for provider, product in pairs],
    )
    snap.write_snapshot(path, snap.snapshot_document([doc], written_at=T0))
    return worker_id


def journal_row(journal: SqliteJournal, route, state: str = "settled") -> dict:
    """The journal row the gateway writes for a request served on ``route``."""
    request_id = str(ULID())
    journal.open(
        JournalOpen(
            request_id=request_id,
            principal=Principal(
                user_id="00000000-0000-4000-8000-000000000001",
                kind=PrincipalKind.API_KEY,
                key_id="key-1",
                tier=TrustTier.ALL,
            ),
            product_id=route.product_id,
            route=route,
            pay_tier=PayTier.PAID,
        )
    )
    if state == "abandoned":
        journal.abandon(request_id, "upstream failed before any byte")
    else:
        usage = Usage(input_tokens=1000, output_tokens=200)
        earn = price(route.price, usage)
        journal.usage_known(
            request_id,
            usage,
            Cost(earn, CostSource.PRICED),
            Charge(cost_pico=earn, bill_pico=earn, miner_earn_pico=earn, policy="market"),
        )
        journal.settled(request_id, 1_000_000)
    return dict(journal.get(request_id))


@pytest.fixture
def journal(tmp_path):
    j = SqliteJournal(tmp_path / "journal.sqlite")
    yield j
    j.close()


def test_a_route_built_from_a_snapshot_is_read_back_by_the_finalizer(tmp_path, journal):
    """One worker offering every case at once: registry snapshot -> supplier route ->
    journal row -> the finalizer's provider, product, hotkey and worker."""
    miner = TestMiner(seed=5)
    path = tmp_path / "registry_snapshot.json"
    worker_id = write_snapshot(path, miner.address, "https://relay-5.test", CASES)
    supplier = MinerRelaySupplier(path, clock=Clock())
    routes = {(r.route_id): r for r in supplier.routes()}
    assert len(routes) == len(CASES)

    rows = []
    for provider, product in CASES:
        route = routes[route_id_for(worker_id, provider, product)]
        assert route.cls is SupplierClass.MINER and route.cost_source is CostSource.PRICED
        assert (route.product_id, route.miner_hotkey, route.worker_id) == (
            product,
            miner.address,
            worker_id,
        )
        row = journal_row(journal, route)
        # The journal row carries what the finalizer groups on ...
        assert (row["miner_hotkey"], row["worker_id"]) == (miner.address, worker_id)
        assert (row["route_id"], row["product_id"]) == (route.route_id, product)
        assert row["supplier_class"] == "miner"
        # ... and the finalizer parses the provider out of the route id, exactly.
        assert provider_from_route_id(row) == provider
        rows.append(row)

    ledger = aggregate(rows, epoch_id="e00000007", epoch_index=7)
    assert sorted((r["provider"], r["product"]) for r in ledger) == sorted(CASES)
    assert UNKNOWN_PROVIDER not in {r["provider"] for r in ledger}
    for r in ledger:
        assert r["miner_hotkey"] == miner.address and r["successful_requests"] == 1
        earned = next(x["miner_earn_pico"] for x in rows if x["product_id"] == r["product"])
        assert r["earnings_ndollars"] == pico_to_nano_earning(earned) > 0


def test_a_failed_miner_attempt_is_a_row_the_finalizer_counts_for_the_same_miner(tmp_path, journal):
    miner = TestMiner(seed=6)
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, miner.address, "https://relay-6.test", CASES[:1])
    (route,) = MinerRelaySupplier(path, clock=Clock()).routes()
    row = journal_row(journal, route, state="abandoned")
    (ledger_row,) = aggregate([row], epoch_id="e00000007", epoch_index=7)
    assert (ledger_row["miner_hotkey"], ledger_row["provider"]) == (miner.address, "openai")
    assert (ledger_row["failed_requests"], ledger_row["earnings_ndollars"]) == (1, 0)


def test_the_route_id_form_is_the_one_both_sides_document():
    worker_id = worker_id_for(TestMiner(seed=1).address, "https://relay-1.test")
    assert worker_id.startswith("wk_") and ":" not in worker_id  # nothing can shift the fields
    route_id = route_id_for(worker_id, "openai", "openai/gpt-6.1-sol")
    assert route_id == f"miner:{worker_id}:openai:openai/gpt-6.1-sol"
    # A route id of any other form is "unknown", never a wrong provider.
    for other in (f"openrouter:{worker_id}", f"miner:{worker_id}", f"miner:{worker_id}:openai:"):
        row = {"route_id": other, "worker_id": worker_id, "request_id": "r"}
        assert provider_from_route_id(row) == UNKNOWN_PROVIDER
