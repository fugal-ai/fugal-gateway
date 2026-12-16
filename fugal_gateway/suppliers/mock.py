"""Mock supplier for tests and offline rehearsals. Spends nothing and calls nothing.

Each call plays one ``MockScript``: text pieces and tool-call fragments, a usage frame, a
reported cost, a model echo, and failure switches. Scripts are consumed in order; the last
one repeats. Every call is recorded on ``calls``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.suppliers.base import CancelCapability

from .base import (
    BUYER_ERROR_STATUS,
    MSG_INTERRUPTED,
    RouteSpec,
    build_routes,
    compute_cost,
    error_delta,
    error_message,
    guarded,
)


@dataclass(frozen=True)
class MockScript:
    """One scripted answer.

    ``chunks``: str items become TEXT deltas, mapping items become TOOL_CALL fragments.
    ``usage``: the usage frame, sent after the chunks (None: no usage frame).
    ``raw_cost``: decimal dollar text attached to the usage frame (REPORTED routes).
    ``model_echo``: the model id the "upstream" reports; None echoes the route's model,
    ``""`` sends no echo at all.
    ``fail_status``: fail before the first byte as that HTTP status would (masked text).
    ``cut_after``: end with an ERROR after this many chunks (a mid-stream cut).
    ``delay_s``: pause before each chunk; ``usage_delay_s``: pause before the usage frame.
    """

    chunks: Sequence[str | Mapping[str, Any]] = ("Hello", " world")
    usage: Usage | None = field(default_factory=lambda: Usage(input_tokens=10, output_tokens=2))
    raw_cost: str | None = None
    model_echo: str | None = None
    finish_reason: str = "stop"
    fail_status: int | None = None
    cut_after: int | None = None
    delay_s: float = 0.0
    usage_delay_s: float = 0.0


@dataclass
class MockCall:
    route: SupplierRoute
    req: UpstreamRequest
    request_id: str


class MockSupplier:
    cancel_capability = CancelCapability(source="cannot: a test supplier")

    def __init__(
        self,
        *,
        supplier_id: str = "mock",
        cls: SupplierClass = SupplierClass.RESELLER,
        routes: Sequence[RouteSpec] = (),
        cost_source: CostSource = CostSource.PRICED,
        scripts: Sequence[MockScript] = (MockScript(),),
        host: str | None = None,
    ) -> None:
        if not scripts:
            raise ValueError("MockSupplier needs at least one script")
        self.supplier_id = supplier_id
        self.cls = cls
        self.host = host  # the upstream host it stands for (checked against parity records)
        self._routes = build_routes(supplier_id, cls, cost_source, routes, {})
        self.scripts = list(scripts)
        self.calls: list[MockCall] = []

    def routes(self) -> Sequence[SupplierRoute]:
        return self._routes

    def upstream_host(self, route: SupplierRoute) -> str | None:
        return self.host

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        return compute_cost(route, usage, raw_cost)

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        script = self.scripts[min(len(self.calls), len(self.scripts) - 1)]
        self.calls.append(MockCall(route, req, request_id))
        return guarded(
            self._play(route, script), supplier_id=self.supplier_id, route_id=route.route_id
        )

    async def _play(self, route: SupplierRoute, s: MockScript) -> AsyncIterator[Delta]:
        if s.fail_status is not None:
            retry = s.fail_status not in BUYER_ERROR_STATUS
            yield error_delta(error_message(s.fail_status), retryable=retry)
            return
        echo = route.upstream_model if s.model_echo is None else (s.model_echo or None)
        for i, chunk in enumerate(s.chunks):
            if s.cut_after is not None and i >= s.cut_after:
                yield error_delta(MSG_INTERRUPTED, retryable=i == 0)
                return
            if s.delay_s:
                await asyncio.sleep(s.delay_s)
            if isinstance(chunk, str):
                yield Delta(kind=DeltaKind.TEXT, text=chunk, model_echo=echo)
            else:
                yield Delta(kind=DeltaKind.TOOL_CALL, tool_call=dict(chunk), model_echo=echo)
        if s.cut_after is not None and s.cut_after >= len(s.chunks):
            yield error_delta(MSG_INTERRUPTED, retryable=not s.chunks)
            return
        if s.usage is not None:
            if s.usage_delay_s:
                await asyncio.sleep(s.usage_delay_s)
            yield Delta(kind=DeltaKind.USAGE, usage=s.usage, raw_cost=s.raw_cost, model_echo=echo)
        yield Delta(kind=DeltaKind.DONE, model_echo=echo, finish_reason=s.finish_reason)
