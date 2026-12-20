"""The public feed's two rule-2 fields say what the SERVING process is charging now, not
merely what control computed: null while serve's own demand-fee switch is off or its u file
is missing or stale; else serve's u and serve's own ceiling times it."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fugal_gateway.billing.demand_fee import PPB
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.handlers import tokenomics as T

from .test_tokenomics_feed import PATH, document, feed_file, world, write  # noqa: F401


class Demand:
    def __init__(self, u: int, source: str = "file") -> None:
        self.u, self.source = u, source

    def status(self):
        return {"u_ppb": self.u if self.source == "file" else 0, "source": self.source}


def gw(demand=None, ceiling=5_000):
    return SimpleNamespace(demand=demand, pricing=PricingConfig(fee_ceiling_bps=ceiling))


def test_null_whenever_serve_charges_no_fee():
    assert T.demand_fields(gw()) == (None, None)  # serve's switch off
    for source in ("missing", "stale", "invalid"):
        assert T.demand_fields(gw(Demand(PPB, source))) == (None, None)

    class Broken:
        def status(self):
            raise OSError("disk")

    assert T.demand_fields(gw(Broken())) == (None, None)


def test_serves_own_u_and_own_ceiling():
    assert T.demand_fields(gw(Demand(PPB // 2))) == ("0.500000000", "0.250000000")
    assert T.demand_fields(gw(Demand(PPB // 2), ceiling=4_000)) == (
        "0.500000000",
        "0.200000000",
    )


def test_controls_figures_in_the_file_are_replaced(tmp_path):
    # Control computed u = 1 with a ceiling of 1/2 and wrote it.
    write(
        tmp_path / "tokenomics_live.json",
        document(buyers_pool_usage_u="1.000000000", demand_fee_share="0.500000000"),
    )
    f = feed_file(tmp_path)
    off = json.loads(f.body_with(T.demand_fields(gw())))
    assert off["buyers_pool_usage_u"] is None and off["demand_fee_share"] is None
    on = json.loads(f.body_with(T.demand_fields(gw(Demand(PPB // 4), ceiling=4_000))))
    assert (on["buyers_pool_usage_u"], on["demand_fee_share"]) == ("0.250000000", "0.100000000")
    # Memoised: the same value answers the same bytes without re-encoding.
    fields = T.demand_fields(gw(Demand(PPB // 4), ceiling=4_000))
    assert f.body_with(fields) is f.body_with(fields)


async def test_through_the_app(world, tmp_path):  # noqa: F811
    write(
        tmp_path / "tokenomics_live.json",
        document(buyers_pool_usage_u="1.000000000", demand_fee_share="0.500000000"),
    )
    world.gw.tokenomics = feed_file(tmp_path)
    body = (await world.get(PATH)).json()
    assert body["buyers_pool_usage_u"] is None and body["demand_fee_share"] is None
    world.gw.demand = Demand(PPB // 2)
    body = (await world.get(PATH)).json()
    assert (body["buyers_pool_usage_u"], body["demand_fee_share"]) == (
        "0.500000000",
        "0.250000000",
    )
