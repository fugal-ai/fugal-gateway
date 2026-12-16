"""The parity tool's miner arm: one named miner route, reached through a running gateway.

A miner relay is reached only by the gateway that holds its node secret and TLS pin, so the
tool asks a gateway (any base URL: production, or a testnet gateway with the owner's own
miner) for the entry's model through its OPERATOR-ONLY parity path, restricted to miner
routes:

    POST <base_url>/v1/parity/chat/completions   (non-streamed, so the bill comes as a header)
    authorization: Bearer <key from the variable named by gateway.key_env, read per call>
    x-fugal-parity-token: <token from the variable named by gateway.parity_token_env>
    x-fugal-providers: miner                  only miner routes may serve it
    x-fugal-supply: all                       whatever the upstream's class
    {"model": <product id>, "messages": [system, user], "max_tokens": <entry's>,
     "temperature": <entry's, if set>, "stream": false,
     "fugal_pinned": <every other pinned field: reasoning, provider, ...>}

The gateway answers it as a named model whose call carries ``fugal_pinned`` as its extra,
which is exactly the extra a router pick on that route carries (``carry.pick_extra``), so
the one relay builder (``carry.relay_request_fields``) sends the miner's upstream the same
body either way. Nothing is dropped: a setting the relay path cannot carry unchanged
refuses the run first (``pick_carry_problems``), and serving refuses it the same way. The
path is 404 on a gateway with no parity token configured and 403 without the token; it is
never open to buyers.

Every answer must name the candidate route: ``fugal.meta.route_ref`` equals the first 16
hex of sha256(route id) and ``served_by`` is a miner's label (``labels.MINER_LABEL``; the
meta's ``supplier_class`` was removed on 2026-12-14). An answer from any other route
(another worker of the same miner, a lottery tie) is a FAILED call for this arm, so a
record can only pass on the named route's own answers. The cost of a call is the gateway's
``X-Fugal-Charge-USD`` header (what the owner's account was billed), read as exact decimal
text. The key is never stored, logged or printed.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx

from fugal_gateway.contracts.money import MoneyError, Usage, usd_text_to_pico
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.labels import MINER_LABEL
from fugal_gateway.suppliers.base import compute_cost, error_delta
from fugal_gateway.wire.common import route_ref

log = logging.getLogger("fugal_gateway.parity_tool")

MAX_BODY_BYTES = 8 * 1024 * 1024
H_CHARGE = "x-fugal-charge-usd"
PARITY_PATH = "/v1/parity/chat/completions"


class GatewaySupplier:
    """``Supplier`` for the parity tool's miner arm (see the module docstring)."""

    cls = SupplierClass.MINER

    def __init__(
        self,
        route: SupplierRoute,
        gateway: Mapping[str, Any],
        *,
        relay: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.supplier_id = route.supplier_id
        self._route = route
        self.base_url = str(gateway["base_url"]).rstrip("/")
        self.key_env = str(gateway["key_env"])
        self.token_env = str(gateway.get("parity_token_env") or "")
        self._ref = route_ref(route.route_id)
        self._client = httpx.AsyncClient(transport=transport, timeout=None)

    def __repr__(self) -> str:
        return f"GatewaySupplier(base_url={self.base_url!r}, route={self._route.route_id!r})"

    def routes(self) -> Sequence[SupplierRoute]:
        return (self._route,)

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        if raw_cost is not None:
            try:
                return Cost(pico=usd_text_to_pico(raw_cost), source=CostSource.REPORTED)
            except MoneyError:
                log.warning("gateway charge header is not a plain decimal; priced from the row")
        return compute_cost(dataclass_priced(route), usage, None)

    async def aclose(self) -> None:
        await self._client.aclose()

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        return self._call(route, req, request_id)

    async def _call(
        self, route: SupplierRoute, req: UpstreamRequest, request_id: str
    ) -> AsyncIterator[Delta]:
        key = os.environ.get(self.key_env, "").strip()
        token = os.environ.get(self.token_env, "").strip()
        if not key or not token:
            missing = self.key_env if not key else self.token_env
            yield error_delta(f"the gateway variable {missing} is not set", retryable=False)
            return
        body: dict[str, Any] = {
            "model": route.product_id,
            "messages": [dict(m) for m in req.messages],
            "max_tokens": req.max_tokens,
            "stream": False,
        }
        if req.temperature is not None:
            body["temperature"] = req.temperature
        # Every pinned field besides model and max_tokens, whole: the call's extra on the
        # gateway, as for a router pick (``carry.pick_extra``).
        body["fugal_pinned"] = dict(req.extra)
        headers = {
            "authorization": "Bearer " + key,
            "x-fugal-parity-token": token,
            "content-type": "application/json",
            "x-fugal-providers": route.supplier_id,
            "x-fugal-supply": "all",
        }
        del key, token
        try:
            resp = await self._client.post(
                self.base_url + PARITY_PATH,
                content=json.dumps(body).encode(),
                headers=headers,
                timeout=req.timeout_s,
            )
        except httpx.HTTPError as e:
            yield error_delta(
                f"the gateway could not be reached ({type(e).__name__})", retryable=False
            )
            return
        finally:
            headers.clear()
        if resp.status_code != 200:
            yield error_delta(f"the gateway answered HTTP {resp.status_code}", retryable=False)
            return
        if len(resp.content) > MAX_BODY_BYTES:
            yield error_delta("the gateway's answer is too large", retryable=False)
            return
        try:
            doc = resp.json()
            meta = doc["fugal"]
            content = doc["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            yield error_delta("the gateway's answer could not be read", retryable=False)
            return
        served_by = meta.get("served_by")
        if (
            not isinstance(served_by, str)
            or not served_by.startswith(MINER_LABEL)
            or meta.get("route_ref") != self._ref
        ):
            yield error_delta(
                "served by another route than the candidate (not counted for it)",
                retryable=False,
            )
            return
        echo = meta.get("worker_model") if isinstance(meta.get("worker_model"), str) else None
        if content:
            yield Delta(kind=DeltaKind.TEXT, text=content, model_echo=echo)
        tin, tout = meta.get("input_tokens"), meta.get("output_tokens")
        if isinstance(tin, int) and isinstance(tout, int) and tin >= 0 and tout >= 0:
            raw = resp.headers.get(H_CHARGE)
            yield Delta(
                kind=DeltaKind.USAGE,
                usage=Usage(input_tokens=tin, output_tokens=tout),
                raw_cost=raw.strip() if raw else None,
                model_echo=echo,
            )
        yield Delta(kind=DeltaKind.DONE, model_echo=echo, finish_reason="stop")


def dataclass_priced(route: SupplierRoute) -> SupplierRoute:
    """The route as a priced one (its row prices a call whose bill header is missing)."""
    import dataclasses

    return dataclasses.replace(route, cost_source=CostSource.PRICED)


__all__ = ["GatewaySupplier"]
