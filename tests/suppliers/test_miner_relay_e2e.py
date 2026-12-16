"""End to end: the real registry writes the snapshot, the miner relay supplier serves it,
and the real ``DefaultSelector`` chooses. Fake relays and a fake chain; nothing leaves the
process."""

from __future__ import annotations

import random

import pytest

from fugal_gateway.contracts.types import (
    DeltaKind,
    ParityRecord,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    TrustTier,
    request_sha256,
)
from fugal_gateway.registry.attest import PinnedTransport
from fugal_gateway.registry.netcheck import CheckedAddressBackend
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.select import DefaultSelector
from fugal_gateway.suppliers.miner_relay import F_PRIVATE_ADDRESS, MinerRelaySupplier
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import NETUID, PRODUCT, build_world
from tests.selection.helpers import FakeSupplier, make_pick
from tests.suppliers.test_miner_relay_helpers import Net, collect, request
from tests.suppliers.test_miner_relay_net import NoDial


class NoParity:
    def __init__(self, allow: set[str] = frozenset()) -> None:
        self.allow = set(allow)

    def eligible(self, entry_request_sha256, route_id):
        if route_id not in self.allow:
            return None
        return ParityRecord(
            record_id="rec-1",
            entry_id="example/open-8b@default",
            entry_request_sha256=entry_request_sha256,
            route_id=route_id,
            verdict="pass",
            key_id="parity-test-1",
        )


@pytest.fixture
def world(tmp_path):
    w = build_world(tmp_path)
    yield w
    w.store.close()


async def two_workers(world, discount_a: int, discount_b: int):
    miner_b = TestMiner(seed=2)
    world.chain.register(NETUID, miner_b.address, uid=12)
    world.registry.invite(miner_b.address)
    relay_b = world.net.add(
        FakeRelay(hotkey=miner_b.address, endpoint="https://relay-2.test", node_secret="6f" * 32)
    )
    wid_a = await world.make_active(discount_bp=discount_a)
    wid_b = await world.make_active(relay_b, miner_b, discount_bp=discount_b)
    # make_active ran more probe rounds for B; give A the same so both are healthy now.
    await world.probes(1)
    world.registry.write_snapshot()
    return {wid_a: world.relay, wid_b: relay_b}


def serving(world, relays, *, extra=(), parity=None, rng=None, health=None, factory=None):
    net = Net(*relays.values())
    supplier = MinerRelaySupplier(
        world.snapshot_path,
        clock=world.clock,
        transport_factory=factory or net.factory,
        # The approved upstream list names the fake relay's provider as a maker.
        plan=ProbePlan(classes={"openai": SupplierClass.MAKER}),
    )
    selector = DefaultSelector(
        [supplier, *extra],
        parity or NoParity(),
        health or HealthRegistry(),
        rng=rng,
        # A menu price at the catalog's list price: a miner route is at or below it.
        pinned_price=lambda pick: world.catalog.product(PRODUCT).retail,
    )
    return supplier, selector


def named(world) -> Product:
    return world.catalog.product(PRODUCT)


async def test_the_cheaper_worker_is_called(world):
    relays = await two_workers(world, discount_a=500, discount_b=2000)
    supplier, selector = serving(world, relays)
    routes = selector.select(SelectionInput(product=named(world), pick=None, tier=TrustTier.DIRECT))
    assert len(routes) == 2
    cheap = next(w for w, r in relays.items() if r.endpoint == "https://relay-2.test")
    assert routes[0].worker_id == cheap
    before = {w: len(r.forwarded) for w, r in relays.items()}
    deltas = await collect(supplier, routes[0], request())
    assert deltas[-1].kind is DeltaKind.DONE
    after = {w: len(r.forwarded) for w, r in relays.items()}
    assert {w for w in relays if after[w] > before[w]} == {cheap}


async def test_equal_discounts_share_the_work_across_seeds(world):
    relays = await two_workers(world, discount_a=1000, discount_b=1000)
    firsts = set()
    for seed in range(40):
        _supplier, selector = serving(world, relays, rng=random.Random(seed))
        routes = selector.select(
            SelectionInput(product=named(world), pick=None, tier=TrustTier.DIRECT)
        )
        firsts.add(routes[0].worker_id)
    assert firsts == set(relays)


async def test_a_suspended_or_stale_worker_is_never_selected(world):
    relays = await two_workers(world, discount_a=500, discount_b=2000)
    supplier, selector = serving(world, relays)
    inp = SelectionInput(product=named(world), pick=None, tier=TrustTier.DIRECT)
    suspended = next(w for w, r in relays.items() if r.endpoint == "https://relay-2.test")
    world.registry.suspend_worker(suspended)
    world.clock.advance(1)
    world.registry.write_snapshot()
    for _ in range(10):
        assert suspended not in {r.worker_id for r in selector.select(inp)}
    assert len(selector.select(inp)) == 1
    # The control process stops writing: past the age limit no worker is selected.
    world.clock.advance(supplier.max_age_s + 1)
    assert selector.select(inp) == []


async def test_a_free_tier_request_never_reaches_a_miner(world):
    relays = await two_workers(world, discount_a=500, discount_b=2000)
    _supplier, selector = serving(world, relays)
    inp = SelectionInput(product=named(world), pick=None, tier=TrustTier.ALL, free_tier=True)
    assert selector.select(inp) == []
    paid = SelectionInput(product=named(world), pick=None, tier=TrustTier.ALL)
    assert len(selector.select(paid)) == 2  # the same routes, for a paying buyer


async def test_auto_never_reaches_a_miner_without_a_parity_record(world):
    relays = await two_workers(world, discount_a=500, discount_b=2000)
    aggregator = FakeSupplier("openrouter", SupplierClass.AGGREGATOR)
    fields = {"model": PRODUCT, "max_tokens": 256}
    pick = make_pick(fields, entry_id="example/open-8b@default")
    assert pick.request_sha256 == request_sha256(fields)
    auto = Product(id="fugal/auto", kind=ProductKind.AUTO)
    inp = SelectionInput(product=auto, pick=pick, tier=TrustTier.ALL)

    _supplier, selector = serving(world, relays, extra=[aggregator])
    routes = selector.select(inp)
    assert [r.cls for r in routes] == [SupplierClass.AGGREGATOR]  # the pinned call only

    # Positive control: with a passing record for one worker's route, that route joins.
    supplier, _ = serving(world, relays)
    miner_route = supplier.routes()[0]
    _supplier, selector = serving(
        world, relays, extra=[aggregator], parity=NoParity({miner_route.route_id})
    )
    routes = selector.select(inp)
    assert miner_route.route_id in {r.route_id for r in routes}
    assert {r.route_id for r in routes if r.cls is SupplierClass.MINER} == {miner_route.route_id}


async def test_a_name_that_turns_private_after_registration_is_refused(world):
    """Registered while the name answered public (the registry checked it); the name now
    answers 10.x, and the supplier's connect-time check refuses before dialling."""
    wid = await world.make_active(discount_bp=1000)
    world.registry.write_snapshot()
    assert world.resolver.calls  # the registration resolved the name
    world.resolver.answers["relay-1.test"] = ["10.20.30.40"]

    def factory(worker):
        backend = CheckedAddressBackend(resolver=world.resolver, inner=NoDial())
        return PinnedTransport(worker.tls_spki_sha256, network_backend=backend)

    supplier, selector = serving(world, {wid: world.relay}, factory=factory)
    (route,) = selector.select(
        SelectionInput(product=named(world), pick=None, tier=TrustTier.DIRECT)
    )
    deltas = await collect(supplier, route, request(), request_id="rq")
    assert deltas[0].kind is DeltaKind.ERROR
    assert supplier.call_result("rq").fault == F_PRIVATE_ADDRESS
    await supplier.aclose()
