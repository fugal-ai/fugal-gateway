"""Generic OpenAI-compatible adapter, configured per host.

One class covers resellers and hosts (Cheaper Inference, SayGM, Engy, Chutes, ...) by
configuration:

- ``base_url``: the API root; requests go to ``<base_url>/chat/completions``.
- ``key_file`` (an absolute path to a file of mode 600 holding only the key) or
  ``key_env`` (the NAME of the environment variable holding it). Read at call time and
  never stored, logged or echoed.
- ``rules``: per-supplier forced and dropped body fields and forced headers
  (``suppliers/rules.py``), e.g. a zero-retention flag on every request.
- ``max_tokens_field``: ``max_completion_tokens`` for OpenAI's own API, else
  ``max_tokens``.
- ``model_map``: product id -> the host's model id (used when a route spec gives none).
- ``extra_allowlist``: the ``req.extra`` fields this host accepts; every other one is
  dropped (names logged at debug, values never).
- ``cls``: the supplier class (``contracts.SupplierClass``: maker, cloud, host,
  attested_host, aggregator, reseller, marketplace).
- cost mode: ``CostMode.REPORTED`` with ``cost_key`` (the usage-frame key holding the
  dollar cost, parsed from raw bytes), or ``CostMode.PRICED``: token counts times the
  route's price row. Many hosts send no cost at all; PRICED needs only token counts.

Streaming asks for the usage frame with ``stream_options.include_usage`` (switch it off
with ``stream_usage_option=False`` for a host that rejects the field).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Any

from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute, UpstreamRequest
from fugal_gateway.suppliers.base import CancelCapability

from .base import OpenAICompatibleBase, RouteSpec

log = logging.getLogger("fugal_gateway.suppliers")


class CostMode(StrEnum):
    REPORTED = "reported"
    PRICED = "priced"


class OpenAICompatSupplier(OpenAICompatibleBase):
    # Cancel on disconnect (review 5): NOT declared for the resellers, marketplaces and hosts
    # on this wire (SayGM, Engy, Cheaper Inference): none documents usage of a cancelled call
    # after the fact (Cheaper Inference's receipt is end-of-stream only).
    cancel_capability = CancelCapability(
        source="cannot: no after-the-fact usage source for a cancelled call"
    )

    def __init__(
        self,
        *,
        supplier_id: str,
        cls: SupplierClass,
        base_url: str,
        key_env: str = "",
        routes: Sequence[RouteSpec] = (),
        model_map: Mapping[str, str] | None = None,
        extra_allowlist: Iterable[str] = (),
        cost_mode: CostMode | str = CostMode.PRICED,
        cost_key: str = "cost",
        stream_usage_option: bool = True,
        reasoning_allowed: Mapping[str, Any] | None = None,
        carries_cache_control: bool = False,
        **kwargs: Any,
    ) -> None:
        # Whether this host's chat-completions wire carries cache_control markers on content
        # parts (its suppliers entry's prompt_caching; suppliers/caching.py).
        self.carries_cache_control = bool(carries_cache_control)
        mode = CostMode(cost_mode)
        # The reasoning fields this host takes, in the relay list's form (``reasoning`` in
        # its suppliers entry; e.g. ``{"reasoning_effort": ["low", "medium", "high"]}``).
        # None: a buyer's or a router pick's reasoning setting is not carried.
        # Or, per model: ``{"models": {<catalog product id>: <that form>, ...}}``. Then a
        # reasoning setting is carried ONLY on the listed models, each through its own map
        # (a host whose handling was observed to differ by model, e.g. SayGM); an empty
        # ``models`` carries it on no model (``reasoning_fields``).
        reasoning = dict(reasoning_allowed or {})
        models = reasoning.pop("models", None)
        self.reasoning_allowed = reasoning or None
        self.reasoning_models: dict[str, dict[str, Any]] | None = (
            None if models is None else {str(k): dict(v) for k, v in dict(models).items()}
        )
        self.cost_mode = mode
        self.extra_allowlist = frozenset(extra_allowlist)
        super().__init__(
            supplier_id=supplier_id,
            cls=cls,
            base_url=base_url,
            key_env=key_env,
            routes=routes,
            cost_source=CostSource.REPORTED if mode is CostMode.REPORTED else CostSource.PRICED,
            cost_key=cost_key if mode is CostMode.REPORTED else None,
            model_map=model_map,
            stream_usage_option=stream_usage_option,
            **kwargs,
        )

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any], **kwargs: Any) -> OpenAICompatSupplier:
        """Build from a plain mapping (e.g. a JSON file)::

            {"supplier_id": "chutes", "class": "attested_host",
             "base_url": "https://llm.example/v1", "key_env": "CHUTES_API_KEY",
             "model_map": {"deepseek/deepseek-v4": "deepseek-ai/DeepSeek-V4"},
             "extra_allowlist": ["reasoning_effort"],
             "cost": {"mode": "priced"},            # or {"mode": "reported", "key": "cost"}
             "routes": [{"product_id": "deepseek/deepseek-v4",
                         "price": {"in_pico": 300000, "out_pico": 1200000}}]}

        Prices are integers (picodollars per token); a float is refused.
        """
        cost = cfg.get("cost") or {}
        return cls(
            supplier_id=cfg["supplier_id"],
            cls=SupplierClass(cfg["class"]),
            base_url=cfg["base_url"],
            key_env=cfg["key_env"],
            routes=[RouteSpec.from_config(r) for r in cfg.get("routes", ())],
            model_map=cfg.get("model_map"),
            extra_allowlist=cfg.get("extra_allowlist", ()),
            cost_mode=cost.get("mode", CostMode.PRICED),
            cost_key=cost.get("key", "cost"),
            stream_usage_option=cfg.get("stream_usage_option", True),
            **kwargs,
        )

    def reasoning_fields(self, value: Any, product_id: str | None = None) -> dict[str, Any] | None:
        """THE rule for a reasoning setting on this host, for buyers and router picks alike:
        translated through the supplier's ``reasoning`` map when it has one; else passed
        through as the ``reasoning`` object only when its entry allowlists ``reasoning``;
        else None: the setting cannot be carried, and the route is refused for the request
        (``uncarried``), never sent without it. An entry with a per-model map
        (``reasoning.models``) carries it only for a listed ``product_id``, through that
        model's own map, and never by pass-through."""
        from fugal_gateway.suppliers.carry import translate_reasoning

        if self.reasoning_models is not None:
            allowed = self.reasoning_models.get(product_id) if product_id else None
            if not allowed:
                return None
            native = translate_reasoning(value, wire="openai", allowed=allowed)
            return dict(native) if native else None
        if self.reasoning_allowed:
            native = translate_reasoning(value, wire="openai", allowed=self.reasoning_allowed)
            return dict(native) if native else None
        if "reasoning" in self.extra_allowlist:
            return {"reasoning": value}
        return None

    def uncarried(self, req: UpstreamRequest) -> list[str]:
        """``OpenAICompatibleBase.uncarried`` plus the reasoning rule (``reasoning_fields``):
        a reasoning setting this host cannot carry declines the call before it is made, so
        another route serves it as asked."""
        out = super().uncarried(req)
        if "reasoning" in req.extra and not self._carries_reasoning(req):
            out.append("reasoning")
        return out

    def _carries_reasoning(self, req: UpstreamRequest) -> bool:
        """Whether ``req``'s reasoning setting is carried. The request names the route's
        upstream model; with a per-model map, every product this host serves under that
        model id must carry it (one product in practice; none known: not carried)."""
        value = req.extra["reasoning"]
        if self.reasoning_models is None:
            return self.reasoning_fields(value) is not None
        products = {r.product_id for r in self._routes if r.upstream_model == req.model}
        return bool(products) and all(self.reasoning_fields(value, p) is not None for p in products)

    def pick_carry_problems(
        self, route: SupplierRoute, request_fields: Mapping[str, Any], temperature: Any
    ) -> list[str]:
        """What of a router entry's pinned request this host cannot send unchanged (for a
        vetted supplier serving router picks, docs/CONTRACTS.md 3). The entry's OpenRouter
        routing (``provider``) is not a model setting and is left out: serving the pick
        from this host instead of the pinned provider is the point. The reasoning setting
        must be EXPLICIT in the entry and carried by ``reasoning_fields`` (an entry with
        none would get this host's default, which may differ from what the router scored);
        every other field must be a parameter the wire carries or one the entry allowlists."""
        from fugal_gateway.suppliers.carry import BUYER_PARAMS, param_problems, pick_extra

        extra = {k: v for k, v in pick_extra(request_fields).items() if k != "provider"}
        problems = param_problems("openai", extra, self.extra_allowlist)
        if "reasoning" not in extra:
            problems.append("reasoning (the entry sets none; this host's default may differ)")
        elif self.reasoning_models is not None and route.product_id not in self.reasoning_models:
            problems.append("reasoning (not known to be honoured on this model by this host)")
        elif self.reasoning_fields(extra["reasoning"], route.product_id) is None:
            problems.append("reasoning")
        for key in extra:
            if key in ("reasoning",) or key in BUYER_PARAMS:
                continue
            if key not in self.extra_allowlist:
                problems.append(key)
        return problems

    def _extra_fields(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        out: dict[str, Any] = {}
        dropped = []
        from fugal_gateway.suppliers.carry import WIRE_PARAMS

        for k, v in req.extra.items():
            if k == "reasoning":
                fields = self.reasoning_fields(v, route.product_id)
                if fields is None:  # uncarried() declines such a call before it is made
                    dropped.append(k)
                else:
                    out.update(fields)
                continue
            if k in self.extra_allowlist or k in WIRE_PARAMS["openai"]:
                out[k] = v  # allowlisted, or a buyer parameter every OpenAI-wire host takes
            else:
                dropped.append(k)
        if dropped:
            log.debug("route %s: dropped extra fields %s", route.route_id, sorted(dropped))
        return out
