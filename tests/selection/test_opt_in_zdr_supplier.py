"""The opt-in zero-retention supplier (``openrouter-zdr``, 2026-12-15, owner decision: zero
retention is opt-in, not forced). Its routes are OpenRouter's zero-retention endpoints
(``zdr_request``). A key that allows every supplier is served cheapest first, as before; the
zero-retention route is one more supplier, behind any route of the same price. A key whose
supplier list allows only ``openrouter-zdr`` is served only on it, never on a retaining
route, and with it out of service on nothing."""

from __future__ import annotations

import dataclasses

from fugal_gateway.contracts.types import (
    OPT_IN_ZDR_SUPPLIER_ID,
    SelectionInput,
    SupplierClass,
    TrustTier,
)
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.select import DefaultSelector, tie_key

from .helpers import FakeSupplier, named, route
from .test_select import NoParity

PID = "anthropic/claude-sonnet-5.5"
ZDR = OPT_IN_ZDR_SUPPLIER_ID
# Retail of named(): the zero-retention route has no price row and is ordered at list.


def _zdr_route(sid: str = ZDR):
    r = route(f"{sid}:{PID}", sid, SupplierClass.AGGREGATOR, product_id=PID)
    return dataclasses.replace(r, zdr=True, zdr_request=True, zdr_providers=("amazon-bedrock",))


def _others():
    cheap = route(f"saygm:{PID}", "saygm", SupplierClass.MARKETPLACE, product_id=PID, in_pico=1)
    venice = route(f"venice:{PID}", "venice", SupplierClass.AGGREGATOR, product_id=PID, in_pico=1)
    miner = route(f"miner:w1:{PID}", "miner", SupplierClass.MINER, product_id=PID, in_pico=1)
    return cheap, venice, miner


def _selector(*routes, health=None):
    by: dict[tuple[str, SupplierClass], list] = {}
    for r in routes:
        by.setdefault((r.supplier_id, r.cls), []).append(r)
    suppliers = [FakeSupplier(sid, cls, rs) for (sid, cls), rs in by.items()]
    return DefaultSelector(suppliers, NoParity(), health or HealthRegistry())


def _input(allow=None):
    return SelectionInput(product=named(PID), pick=None, tier=TrustTier.ALL, allow_suppliers=allow)


def test_a_key_that_allows_every_supplier_is_served_cheapest_first():
    zdr = _zdr_route()
    got = [r.route_id for r in _selector(zdr, *_others()).select(_input())]
    assert got[0] != zdr.route_id  # the cheaper retaining routes come first
    assert got[-1] == zdr.route_id  # zero retention is reachable, as further failover


def test_at_an_equal_price_the_opt_in_supplier_goes_behind():
    zdr = _zdr_route()
    venice = route(f"venice:{PID}", "venice", SupplierClass.AGGREGATOR, product_id=PID)
    # Both reported, both ordered at list: the class ties, the opt-in supplier goes last.
    assert tie_key(venice) < tie_key(zdr)
    got = [r.route_id for r in _selector(zdr, venice).select(_input())]
    assert got == [venice.route_id, zdr.route_id]


def test_a_key_that_allows_only_the_zero_retention_supplier_gets_only_it():
    zdr = _zdr_route()
    sel = _selector(zdr, *_others())
    inp = _input(frozenset({ZDR}))
    assert [r.route_id for r in sel.select(inp)] == [zdr.route_id]
    for r in _others():
        assert sel.refusal(r, inp) == "not among the suppliers this API key allows"


def test_with_the_zero_retention_route_out_such_a_key_gets_nothing():
    """The watch takes the route out (the adapter stops offering it), or its circuit is
    open: never a retaining fallback for a key that allows only zero retention."""
    assert _selector(*_others()).select(_input(frozenset({ZDR}))) == []
    zdr = _zdr_route()
    health = HealthRegistry()
    health.mark_down(zdr.route_id)
    assert _selector(zdr, *_others(), health=health).select(_input(frozenset({ZDR}))) == []


def test_the_pinned_aggregators_own_zero_retention_copies_stay_internal():
    pinned_copy = _zdr_route("openrouter")
    sel = _selector(pinned_copy)
    assert sel.refusal(pinned_copy, _input()) == (
        "a zero-retention-only route serves only a zero-retention selection"
    )
    opt_in = _zdr_route()
    assert _selector(opt_in).refusal(opt_in, _input()) is None
