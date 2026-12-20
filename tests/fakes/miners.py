"""Stand-in miner routes for the application tests: an OpenAI-wire adapter over a
``FakeUpstream`` whose routes are ``SupplierClass.MINER`` routes (a miner hotkey, a worker
id, a maker upstream), so the answer path's miner rules (the miners-only rails, the
reservation drop, the never-purchased drop) and the run's failover can be tested in the
small app world without the whole relay loop (``tests/integration/world.py`` has that).

Nothing here is a real hotkey, price or relay; nothing reaches a network."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence

from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.types import SupplierClass, SupplierRoute
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec
from tests.fakes.upstream import FakeUpstream

# Below the world's retail row for openai/gpt-6.1-sol (1.25 / 10 per million): a miner's
# discounted row. Every one of its rates plus 5% is also below the world's lowest
# non-miner rates for it (the reseller's 0.50 / 4.00 plus 5%), so a stake allowance may pay
# it (the rate-by-rate cheapest-route guard, tokenomics v8, 2026-12-19).
MINER_PRICE = make_price_row("miner/fake/gpt-6.1-sol/v1", 400_000, 3_200_000)


class FakeMinerSupplier(OpenAICompatSupplier):
    """One fake relay worker serving ``product_id`` at ``price``. Its supplier id is also
    its worker id, so two of them are two miner routes that fail independently."""

    def __init__(
        self,
        worker: str,
        upstream: FakeUpstream,
        *,
        product_id: str,
        hotkey: str = "5FakeMinerHotkeyXXXXXXXXXXXXXXXXXXXXXXXXXXXXX",
        price=MINER_PRICE,
    ) -> None:
        super().__init__(
            supplier_id=worker,
            # Built as a host (a route of class miner must name its hotkey, which the
            # adapter's route builder does not set), then made a miner below.
            cls=SupplierClass.HOST,
            base_url=f"https://{worker}.relay.test/v1",
            key_env="HOST_API_KEY",  # set by tests/app/conftest.py
            routes=[
                RouteSpec(
                    product_id=product_id,
                    upstream_model=product_id,
                    price=price,
                    caps=frozenset({"stream", "tools"}),
                )
            ],
            transport=upstream.transport(),
            max_retries=0,
            backoff_s=0.0,
        )
        self.upstream = upstream
        self.cls = SupplierClass.MINER
        self._miner_routes = tuple(
            dataclasses.replace(
                r,
                route_id=f"miner:{worker}:openai:{product_id}",
                cls=SupplierClass.MINER,
                miner_hotkey=hotkey,
                worker_id=worker,
                upstream_class=SupplierClass.MAKER,
            )
            for r in self._routes
        )

    def routes(self) -> Sequence[SupplierRoute]:
        return self._miner_routes


def miner_answering(**kw) -> FakeUpstream:
    kw.setdefault("chunks", ["MINER-ANSWER"])
    kw.setdefault("cost_text", None)
    return FakeUpstream(**kw)
