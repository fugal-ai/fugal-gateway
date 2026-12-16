"""Zero retention judges a miner route by its upstream's class in the BEHIND-A-MINER column
of ``SUPPLY_TIERS`` (review of b7b439c, finding D). Behind a miner an aggregator is the
miner's own account, whose routing the gateway cannot see: it never serves Zero retention
(nor Direct only), however the route's ``zdr`` property reads. The gateway's own aggregator
(its zero-retention routes, judged by the gateway-side column) is unaffected. Since
2026-12-14 the whitelist is internal (``ZDR_CLASSES``; presets were removed): it applies to a
selection with ``need_zdr``, which no buyer input sets."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.contracts.types import (
    SUPPLY_TIERS,
    ZDR_CLASSES,
    ZDR_CLASSES_BEHIND_MINER,
    SelectionInput,
    SupplierClass,
    TrustTier,
    tier_needed,
    zdr_admits_class,
)
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.select import DefaultSelector

from .helpers import FakeSupplier, named, route
from .test_select import NoParity

UPSTREAMS = [c for c in SupplierClass if c is not SupplierClass.MINER]
ADMITTED_BEHIND_MINER = {
    SupplierClass.MAKER,
    SupplierClass.CLOUD,
    SupplierClass.HOST,
    SupplierClass.ATTESTED_HOST,
}


def _miner(upstream: SupplierClass | None):
    r = route("miner:w1:p:m/a", "miner", SupplierClass.MINER, in_pico=1, upstream_class=upstream)
    return dataclasses.replace(r, zdr=True)


@pytest.mark.parametrize("upstream", [*UPSTREAMS, None])
def test_a_miner_route_under_zero_retention_by_upstream_class(upstream):
    r = _miner(upstream)
    want = upstream in ADMITTED_BEHIND_MINER
    assert zdr_admits_class(r) is want
    assert (tier_needed(r) is TrustTier.DIRECT) is want
    sel = DefaultSelector(
        [FakeSupplier("miner", SupplierClass.MINER, [r])], NoParity(), HealthRegistry()
    )
    got = sel.select(SelectionInput(product=named(), pick=None, tier=TrustTier.ALL, need_zdr=True))
    assert (r in got) is want


def test_the_gateways_own_aggregator_is_judged_by_the_gateway_column():
    own = dataclasses.replace(
        route("openrouter:zdr:m/a", "openrouter", SupplierClass.AGGREGATOR), zdr=True
    )
    assert zdr_admits_class(own)
    assert not zdr_admits_class(_miner(SupplierClass.AGGREGATOR))


def test_the_behind_miner_whitelist_is_the_behind_miner_column():
    direct = {c for c, t in SUPPLY_TIERS.items() if t.behind_miner is TrustTier.DIRECT}
    assert ZDR_CLASSES_BEHIND_MINER == direct == ADMITTED_BEHIND_MINER
    assert SupplierClass.AGGREGATOR in ZDR_CLASSES
    assert SupplierClass.AGGREGATOR not in ZDR_CLASSES_BEHIND_MINER
    assert SupplierClass.RESELLER not in ZDR_CLASSES
    assert SupplierClass.MARKETPLACE not in ZDR_CLASSES
