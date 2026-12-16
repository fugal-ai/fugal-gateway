"""Native wires for gateway-side suppliers: Anthropic Messages and Google Gemini.

NOT YET RUN AGAINST THE REAL APIs. The body builders and readers are the same
``wire/outbound_anthropic.py`` and ``wire/outbound_gemini.py`` the miner relay path uses
(tested against recorded shapes, never against a live key); this adapter adds only the
URL, the auth header and the shared retry, masking and accounting of
``OpenAICompatibleBase``. A supplier entry using it says so (``verified_against_real_api:
false``) until ``fugal-gateway supplier-test`` passes against the real API.

Why native rather than each maker's OpenAI-compatibility layer:

- **Anthropic.** Anthropic documents its OpenAI layer as "not considered a long-term or
  production-ready solution", with prompt caching unsupported and the ``usage`` detail
  fields always empty (so cached tokens could never be priced). The native Messages API
  reports cache reads and writes; ``outbound_anthropic`` already converts both ways.
  Automatic prompt caching (a top-level ``cache_control``) is NOT switched on: Anthropic
  bills a cache write above the plain input rate and the gateway's ``Usage`` has no field
  for it, so a priced route would under-count its cost on every write. Turning it on is a
  ``request_rules.force_body`` entry once a cache-write price rule exists (an owner
  decision; see docs/SUPPLIERS.md).
- **Google.** The OpenAI layer is "still in beta". The native ``generateContent`` reports
  usage on every answer (``usageMetadata``: prompt, cached and thinking tokens), and
  ``outbound_gemini`` is the code the relay path already uses for the same host, so both
  paths read Google's answers one way. The extra code is this one small class.

Auth: Anthropic takes ``x-api-key`` plus ``anthropic-version``; Gemini takes
``x-goog-api-key``. Request rules (forced and dropped fields) apply to the native body.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute, UpstreamRequest
from fugal_gateway.suppliers.base import CancelCapability
from fugal_gateway.wire import outbound_anthropic, outbound_gemini

from .base import OpenAICompatibleBase, RouteSpec

log = logging.getLogger("fugal_gateway.suppliers")

WIRES = ("anthropic", "gemini")
_AUTH = {"anthropic": "x-api-key", "gemini": "x-goog-api-key"}


class NativeWireSupplier(OpenAICompatibleBase):
    # Cancel on disconnect (review 5): NOT declared: the makers' native wires give no usage
    # for a cancelled call after the fact in anything recorded here.
    cancel_capability = CancelCapability(
        source="cannot: no after-the-fact usage source for a cancelled call"
    )
    """A supplier speaking Anthropic Messages (``wire="anthropic"``, requests to
    ``<base_url>/messages``) or Gemini (``wire="gemini"``, requests to
    ``<base_url>/models/<model>:generateContent`` or ``:streamGenerateContent?alt=sse``)."""

    def __init__(
        self,
        *,
        wire: str,
        supplier_id: str,
        cls: SupplierClass,
        base_url: str,
        key_env: str = "",
        routes: Sequence[RouteSpec] = (),
        model_map: Mapping[str, str] | None = None,
        extra_allowlist: Iterable[str] = (),
        cost_mode: str = "priced",
        cost_key: str = "cost",
        **kwargs: Any,
    ) -> None:
        if wire not in WIRES:
            raise ValueError(f"wire must be one of {WIRES}")
        if kwargs.get("max_tokens_field", "max_tokens") != "max_tokens":
            raise ValueError("max_tokens_field applies to the openai wire only")
        if str(cost_mode) != "priced":
            # The outbound readers carry no reported cost: a native route is priced.
            raise ValueError("a native-wire supplier reports no cost: use cost mode priced")
        self.wire = wire
        self.extra_allowlist = frozenset(extra_allowlist)
        kwargs.pop("stream_usage_option", None)
        super().__init__(
            supplier_id=supplier_id,
            cls=cls,
            base_url=base_url,
            key_env=key_env,
            routes=routes,
            cost_source=CostSource.PRICED,
            cost_key=None,
            model_map=model_map,
            stream_usage_option=False,
            auth_header=_AUTH[wire],
            auth_scheme="",
            **kwargs,
        )
        self.cost_mode = "priced"
        if wire == "gemini":
            for r in self._routes:
                if outbound_gemini.call_model(r.upstream_model) is None:
                    raise ValueError(f"route {r.route_id}: not a Gemini model id")

    def _filtered(self, req: UpstreamRequest) -> UpstreamRequest:
        from fugal_gateway.suppliers.carry import WIRE_PARAMS

        allow = self.extra_allowlist | WIRE_PARAMS[self.wire]
        if self.wire == "anthropic" and self.carries_cache_control:
            allow = allow | {"cache_control"}  # Anthropic's automatic caching field
        return dataclasses.replace(req, extra={k: v for k, v in req.extra.items() if k in allow})

    def uncarried(self, req: UpstreamRequest) -> list[str]:
        from fugal_gateway.suppliers.carry import (
            content_problems,
            param_problems,
            temperature_problems,
        )

        return (
            param_problems(self.wire, req.extra, self.extra_allowlist)
            + content_problems(self.wire, req.messages)
            + temperature_problems(self.wire, req.temperature)
            + self.dropped_by_rules(req)
        )

    def _prepare(
        self, route: SupplierRoute, req: UpstreamRequest
    ) -> tuple[str, bytes, dict[str, str], Callable[[], Any] | None]:
        from fugal_gateway.suppliers.caching import for_adapter

        sub = self._filtered(for_adapter(req, self.carries_cache_control))
        if self.wire == "anthropic":
            body = outbound_anthropic.messages_body(route.upstream_model, sub)
            body = self.rules.apply_body(body)
            return (
                f"{self.base_url}/messages",
                json.dumps(body).encode(),
                outbound_anthropic.request_headers(),
                outbound_anthropic.AnthropicReader,
            )
        model = outbound_gemini.call_model(route.upstream_model)
        if model is None:
            raise ValueError(f"route {route.route_id}: not a Gemini model id that fits a path")
        body = self.rules.apply_body(outbound_gemini.generate_body(sub))
        method = (
            outbound_gemini.STREAM_METHOD + outbound_gemini.STREAM_QUERY
            if req.stream
            else outbound_gemini.WHOLE_METHOD
        )
        return (
            f"{self.base_url}/models/{model}{method}",
            json.dumps(body).encode(),
            {},
            lambda: outbound_gemini.GeminiReader(id_prefix="fugal"),
        )
