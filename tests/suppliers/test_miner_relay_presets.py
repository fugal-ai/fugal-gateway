"""Miner routes' preset properties, set once where the snapshot becomes routes:
``attested`` only from relays whose TEE attestation is real (never under mock
attestation), and ``zdr`` only from such a relay whose provider logging is
``verified_off`` or whose upstream is forced to zero retention."""

from __future__ import annotations

from fugal_gateway.registry.probes import ProbePlan, ProviderWire
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.suppliers.test_miner_relay_helpers import (
    T0,
    Clock,
    make_relay,
    worker_doc,
    write,
)


def snapshot(tmp_path, logging_state: str | None):
    relay = make_relay(1)
    doc = worker_doc(relay, "wk_1")
    if logging_state is not None:
        for p in doc["providers"]:
            p["logging"] = {"state": logging_state, "checked_at": T0}
    path = tmp_path / "registry_snapshot.json"
    write(path, [doc])
    return path


def only_route(supplier):
    (route,) = supplier.routes()
    return route


def test_routes_from_a_really_attested_relay_are_attested(tmp_path):
    path = snapshot(tmp_path, None)
    assert only_route(MinerRelaySupplier(path, clock=Clock(), attested=True)).attested is True
    # The default, and what serve passes under FUGAL_GATEWAY_ATTESTATION=mock: not attested.
    assert only_route(MinerRelaySupplier(path, clock=Clock())).attested is False


def test_zdr_needs_logging_verified_off_from_an_attested_relay(tmp_path):
    for state, want in (
        ("verified_off", True),
        ("unknown", False),
        ("not_verifiable", False),
        (None, False),
    ):
        path = snapshot(tmp_path, state)
        route = only_route(MinerRelaySupplier(path, clock=Clock(), attested=True))
        assert route.zdr is want, state
    path = snapshot(tmp_path, "verified_off")
    assert only_route(MinerRelaySupplier(path, clock=Clock())).zdr is False  # mock: unproven


def test_an_upstream_forced_to_zero_retention_is_zdr(tmp_path):
    path = snapshot(tmp_path, None)
    plan = ProbePlan(wires={"openai": ProviderWire(force_body={"provider": {"zdr": True}})})
    route = only_route(MinerRelaySupplier(path, clock=Clock(), attested=True, plan=plan))
    assert route.zdr is True
    plan = ProbePlan(wires={"openai": ProviderWire(force_body={"store": False})})
    route = only_route(MinerRelaySupplier(path, clock=Clock(), attested=True, plan=plan))
    assert route.zdr is False


def test_the_upstream_provider_is_named_for_the_public_label(tmp_path):
    supplier = MinerRelaySupplier(snapshot(tmp_path, None), clock=Clock(), attested=True)
    assert supplier.upstream_provider(only_route(supplier)) == "openai"


async def test_a_zdr_route_whose_logging_is_no_longer_verified_off_is_not_called(tmp_path):
    from fugal_gateway.contracts.types import DeltaKind
    from tests.suppliers.test_miner_relay_helpers import Net, collect, request

    relay = make_relay(1)
    net = Net(relay)
    path = tmp_path / "registry_snapshot.json"

    def publish(state: str) -> None:
        doc = worker_doc(relay, "wk_1")
        for p in doc["providers"]:
            p["logging"] = {"state": state, "checked_at": T0}
        write(path, [doc])

    publish("verified_off")
    supplier = MinerRelaySupplier(
        path, clock=Clock(), attested=True, transport_factory=net.factory, td_keys={}.get
    )
    (route,) = supplier.routes()
    assert route.zdr is True
    for state in ("unknown", "not_verifiable"):
        publish(state)  # the relay's report changed after the route was selected
        deltas = await collect(supplier, route, request())
        assert [(d.kind, d.retryable) for d in deltas] == [(DeltaKind.ERROR, True)], state
        assert relay.requests == []
    publish("verified_off")
    deltas = await collect(supplier, route, request())
    assert deltas[-1].kind is DeltaKind.DONE and len(relay.requests) == 1
