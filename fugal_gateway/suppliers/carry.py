"""Which settings of a router entry's pinned request survive the trip through a miner relay.

A router head's odds describe ONE exact call: the model, the house system prompt, the token
budget, the temperature and every other pinned field (``reasoning``, OpenRouter's
``provider`` order). A miner route may serve a router pick only if the call the gateway
sends through the relay is that call, and the parity tool may certify a miner route only
for a request it can send unchanged. This module is the one place that says what can be
carried; the selector (``DefaultSelector.router_refusal``) and the parity tool both use it,
and both refuse loudly when something cannot be carried.

What the miner path carries today, per upstream wire (``upstreams.json`` ``wire``):

- **model**: every wire (``model`` in the body; for gemini in the path).
- **system prompt**: every wire (a ``system`` message; Anthropic's top-level ``system``;
  Gemini's ``systemInstruction``).
- **token budget**: every wire, same value (``max_tokens``; ``max_completion_tokens`` for
  provider ``openai``; Gemini's ``generationConfig.maxOutputTokens``).
- **temperature**: openai and gemini as is; anthropic only in [0, 1] (Anthropic's range;
  outside it the call would differ, so it is not carried).
- **reasoning**: carried when the menu's (or buyer's) setting translates to the provider's
  own documented field and value (``translate_reasoning``; the relay's ``reasoning``
  allowlist); refused for providers that document none (chutes, straitly, saygm,
  moonmath, nearai) and for values a provider does not list.
- **other pinned fields**: only those on the relay supplier's allowlist (empty in
  production); openai passes them verbatim, anthropic maps only ``stop``, ``top_p``,
  ``top_k``, gemini only ``stop``, ``top_p``, ``top_k``, ``seed``.

``provider`` (OpenRouter's routing object) is sent whole only to an ``openrouter``
upstream, and only when the relay would send it unchanged (no ``only``/``ignore`` or other
key outside the list's allowed siblings, ``data_collection`` absent or ``deny``); for every
other upstream it is honoured by requiring the miner's provider to be one of the hosts the
entry's order names.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Fields every wire carries by its own means (above), so never "extra".
CARRIED_ALWAYS = frozenset({"model", "max_tokens"})
# Extra fields each wire's body builder maps when the caller allows them.
WIRE_EXTRAS: Mapping[str, frozenset[str]] = {
    "openai": frozenset(),  # any allowlisted field passes through verbatim
    "anthropic": frozenset({"stop", "top_p", "top_k"}),
    "gemini": frozenset({"stop", "top_p", "top_k", "seed"}),
}
# Our relay provider ids against the host names OpenRouter's provider order uses.
OPENROUTER_HOSTS: Mapping[str, frozenset[str]] = {
    "openai": frozenset({"openai"}),
    "anthropic": frozenset({"anthropic"}),
    "google": frozenset({"google", "google-ai-studio"}),
    "bedrock": frozenset({"amazon-bedrock", "bedrock"}),
    "vertex": frozenset({"google-vertex"}),
    "vertex_anthropic": frozenset({"google-vertex"}),
    "deepseek": frozenset({"deepseek"}),
    "mistral": frozenset({"mistral"}),
    "xai": frozenset({"xai", "x-ai"}),
    "zai": frozenset({"z-ai", "zai"}),
    "moonshot": frozenset({"moonshotai", "moonshot"}),
    "minimax": frozenset({"minimax"}),
    "deepinfra": frozenset({"deepinfra"}),
    "chutes": frozenset({"chutes"}),
}


# The buyer's standard generation parameters (handlers.ask.BUYER_PARAMS) each wire's body
# builder carries natively (lab run 2026-11-29: a stop sequence was dropped on the way to
# Anthropic). A parameter outside its wire's set is never dropped: the route declines the
# request (MSG_CANNOT_CARRY) and another one is tried, or the buyer is told plainly.
#   openai:    stop, top_p, presence/frequency_penalty, seed, response_format,
#              parallel_tool_calls (false)
#   anthropic: stop (as stop_sequences), top_p, top_k, parallel_tool_calls false (as
#              tool_choice.disable_parallel_tool_use)
#   gemini:    stop (stopSequences), top_p, top_k, seed, presence/frequency_penalty,
#              response_format json_object (responseMimeType application/json)
BUYER_PARAMS = frozenset(
    {
        "stop",
        "top_p",
        "top_k",
        "presence_penalty",
        "frequency_penalty",
        "seed",
        "response_format",
        "parallel_tool_calls",
    }
)
WIRE_PARAMS: Mapping[str, frozenset[str]] = {
    "openai": frozenset(
        {
            "stop",
            "top_p",
            "presence_penalty",
            "frequency_penalty",
            "seed",
            "response_format",
            "parallel_tool_calls",
        }
    ),
    "anthropic": frozenset({"stop", "top_p", "top_k", "parallel_tool_calls"}),
    "gemini": frozenset(
        {
            "stop",
            "top_p",
            "top_k",
            "seed",
            "presence_penalty",
            "frequency_penalty",
            "response_format",
        }
    ),
}


# Each wire's documented limit on stop sequences (Anthropic documents none): OpenAI "up to
# 4 sequences" (platform.openai.com/docs/api-reference/chat/create, stop); Gemini
# "stopSequences ... up to 5" (ai.google.dev/api/generate-content, GenerationConfig).
STOP_LIMITS: Mapping[str, int] = {"openai": 4, "gemini": 5}


def param_problems(wire: str, extra: Mapping[str, Any], also: Iterable[str] = ()) -> list[str]:
    """The buyer parameters in ``extra`` that ``wire`` cannot carry as asked (``also``:
    more a particular supplier carries, such as an allowlisted ``top_k``)."""
    carried = WIRE_PARAMS.get(wire, frozenset()) | frozenset(also)
    out = [k for k in sorted(extra) if k in BUYER_PARAMS and k not in carried]
    stop = extra.get("stop")
    limit = STOP_LIMITS.get(wire)
    if isinstance(stop, list) and limit is not None and len(stop) > limit:
        out.append(f"stop ({len(stop)} sequences; this provider takes up to {limit})")
    fmt = extra.get("response_format")
    if wire == "gemini" and isinstance(fmt, Mapping) and fmt.get("type") != "json_object":
        out.append(f"response_format {fmt.get('type')}")
    if wire == "anthropic" and isinstance(fmt, Mapping):
        out.append("response_format")
    return sorted(set(out))


# The most input tokens one image can cost, per maker, from each maker's documentation as
# read on 2026-11-29 (a catalog ``capabilities.image_tokens`` overrides it per model):
#   openai:    48169, gpt-4o-mini (tile method: 2833 base + 5667 per 512-px tile, at most
#              8 tiles once a high-detail image is fitted to 2048 x 2048 and its short side
#              to 768). The patch models cost up to 30,000 patches x their multiplier (1.2:
#              36000) at the default detail ``auto``; an image over 30,000 patches is
#              rejected, not resized. (https://developers.openai.com/api/docs/guides/
#              images-vision, redirected from platform.openai.com/docs/guides/images-vision)
#   anthropic: 4784, the high-resolution tier (Claude 4.7 and later: long edge 2576 px);
#              ceil(w/28) x ceil(h/28) visual tokens otherwise, 1568 on the standard tier.
#              (https://platform.claude.com/docs/en/build-with-claude/vision; the tier
#              figures were read from the page's tail through a summary, not verbatim)
#   google:    2240 at ``ultra_high`` media resolution, a per-part setting on Gemini 3
#              and 4 (https://aistudio.google.com/docs/media-resolution, redirected from
#              ai.google.dev/gemini-api/docs/media-resolution)
# A model the catalog does not price this way takes its maker's figure (its id's prefix);
# a model of no listed maker takes the largest.
IMAGE_TOKENS: Mapping[str, int] = {"openai": 48169, "anthropic": 4784, "google": 2240}
DEFAULT_IMAGE_TOKENS = max(IMAGE_TOKENS.values())


def image_tokens_per(model_id: str, capabilities: Mapping[str, Any] | None) -> int:
    """The most input tokens one image can cost on ``model_id``: its catalog
    ``image_tokens``, else its maker's documented maximum, else the largest of them."""
    per = (capabilities or {}).get("image_tokens")
    if per is not None:
        return int(per)
    return IMAGE_TOKENS.get(model_id.partition("/")[0], DEFAULT_IMAGE_TOKENS)


FILE_PART_TYPES = frozenset({"file", "input_file", "document"})


def media_counts(messages: Iterable[Mapping[str, Any]]) -> tuple[int, int]:
    """(image parts, file or document parts) in a request's messages, at any depth (a
    tool result's own content included, 2026-12-05: an image there is counted too)."""
    images = files = 0

    def walk(content: Any, depth: int) -> None:
        nonlocal images, files
        if depth > 8 or not isinstance(content, list):
            return
        for part in content:
            if not isinstance(part, Mapping):
                continue
            kind = part.get("type")
            if kind in ("image_url", "image", "input_image"):
                images += 1
            elif kind in FILE_PART_TYPES:
                files += 1
            walk(part.get("content"), depth + 1)

    for m in messages:
        if isinstance(m, Mapping):
            walk(m.get("content"), 0)
    return images, files


def temperature_problems(wire: str, temperature: float | None) -> list[str]:
    """A temperature the wire cannot take as asked (Anthropic: 0 to 1). Never clamped."""
    if temperature is not None and wire == "anthropic" and not 0.0 <= float(temperature) <= 1.0:
        return [f"temperature {temperature} (this provider takes 0 to 1)"]
    return []


def content_problems(wire: str, messages: Iterable[Mapping[str, Any]]) -> list[str]:
    """Content parts ``wire`` cannot carry or whose cost cannot be bounded: a file or
    document part (its pages are not known before the call), and on the gemini wire an
    image given by URL (it takes inline ``data:`` images only)."""
    messages = list(messages)
    if media_counts(messages)[1]:
        return ["a file or document part (its input cannot be bounded before the call)"]
    if wire != "gemini":
        return []
    for m in messages:
        content = m.get("content") if isinstance(m, Mapping) else None
        for part in content if isinstance(content, list) else ():
            if isinstance(part, Mapping) and part.get("type") == "image_url":
                ref = part.get("image_url")
                url = ref.get("url") if isinstance(ref, Mapping) else ref
                if not (isinstance(url, str) and url.startswith("data:")):
                    return ["image by URL (this provider takes inline images only)"]
    return []


def relay_extra_fields(extra: Mapping[str, Any], extra_allowlist: Iterable[str]) -> dict[str, Any]:
    """The extra fields of a request that serving sends through a relay: those on the relay
    supplier's allowlist. THE one filter: ``MinerRelaySupplier`` builds every relay body with
    it, and the parity tool computes with it what serving would send for an entry."""
    allow = frozenset(extra_allowlist)
    return {k: v for k, v in extra.items() if k in allow}


def pick_extra(request_fields: Mapping[str, Any]) -> dict[str, Any]:
    """The extra fields of a router entry's pinned request: everything but what every wire
    carries by its own means. THE one formula: serving a router pick (``handlers/answer``)
    and the parity tool's miner arm both send exactly this."""
    return {k: v for k, v in request_fields.items() if k not in CARRIED_ALWAYS}


def pick_carry_problems(
    *,
    wire: str,
    provider: str,
    request_fields: Mapping[str, Any],
    temperature: float | None,
    extra_allowlist: Iterable[str] = (),
    reasoning_allowed: Mapping[str, Any] | None = None,
    force_body: Mapping[str, Any] | None = None,
    force_siblings: Mapping[str, Iterable[str]] | None = None,
    capabilities: Mapping[str, Any] | None = None,
) -> list[str]:
    """The settings of ``request_fields`` (the entry's own pinned request) that the miner
    path for ``provider`` on ``wire`` cannot carry unchanged. Empty when it carries all.
    The problems are those of ``relay_request_fields`` (the builder serving uses) on the
    entry's ``pick_extra``, plus the temperature range of the anthropic wire."""
    _, _, problems = relay_request_fields(
        pick_extra(request_fields),
        wire=wire,
        provider=provider,
        reasoning_allowed=reasoning_allowed or {},
        extra_allowlist=extra_allowlist,
        force_body=force_body,
        force_siblings=force_siblings,
        capabilities=capabilities,
    )
    if temperature is not None and wire == "anthropic" and not 0.0 <= float(temperature) <= 1.0:
        problems.append(f"temperature {temperature} (Anthropic takes 0 to 1)")
    if capabilities is not None:
        from fugal_gateway.catalog.capabilities import refused_params

        problems += [
            f"{p} (this model refuses it)" for p in refused_params(capabilities, {}, temperature)
        ]
    return problems


# --------------------------------------------------------------------------- reasoning

REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# The fields translate_reasoning reads from an OpenAI-wire map. A map naming none of them
# carries nothing, so a config that does (a typo) is refused when it is loaded.
OPENAI_REASONING_FIELDS = frozenset(
    {"reasoning_effort", "reasoning.effort", "reasoning.enabled", "thinking.type"}
)


def _allowed(allowed: Mapping[str, Any], name: str, value: Any) -> bool:
    rule = allowed.get(name)
    if isinstance(rule, list):
        return value in rule
    if isinstance(rule, Mapping) and isinstance(value, int) and not isinstance(value, bool):
        lo, hi = rule.get("min"), rule.get("max")
        return (lo is None or value >= lo) and (hi is None or value <= hi)
    return False


def translate_reasoning(
    setting: Any, *, wire: str, allowed: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The provider-native body fields for a menu entry's (or a buyer's) ``reasoning``
    setting, by the relay doc's mapping (docs/INFERENCE_UPSTREAMS.md "Reasoning settings"),
    checked against the provider's own documented fields and values (``allowed``: the
    ``reasoning`` object of its ``upstreams.json`` entry). None when it cannot be carried
    unchanged; the caller then refuses the route for that request.

    - ``{"effort": E}``: openai wire ``reasoning_effort: E`` (else ``reasoning.effort: E``,
      OpenRouter's own spelling); anthropic wire ``output_config.effort: E``; gemini wire
      ``generationConfig.thinkingConfig.thinkingLevel: upper(E)``.
    - ``{"enabled": true}``: openai wire ``reasoning.enabled: true`` (else
      ``thinking.type: "enabled"``); anthropic ``thinking.type: "adaptive"``; gemini
      ``thinkingBudget: -1`` (dynamic).
    """
    if not isinstance(setting, Mapping) or len(setting) != 1:
        return None
    ((key, value),) = setting.items()
    if key == "effort" and value in REASONING_EFFORTS:
        if wire == "openai":
            if _allowed(allowed, "reasoning_effort", value):
                return {"reasoning_effort": value}
            if _allowed(allowed, "reasoning.effort", value):
                return {"reasoning": {"effort": value}}
            return None
        if wire == "anthropic":
            if _allowed(allowed, "output_config.effort", value):
                return {"output_config": {"effort": value}}
            return None
        if wire == "gemini":
            level = str(value).upper()
            if _allowed(allowed, "generationConfig.thinkingConfig.thinkingLevel", level):
                return {"generationConfig": {"thinkingConfig": {"thinkingLevel": level}}}
            return None
        return None
    if key == "enabled" and value is True:
        if wire == "openai":
            if _allowed(allowed, "reasoning.enabled", True):
                return {"reasoning": {"enabled": True}}
            if _allowed(allowed, "thinking.type", "enabled"):
                return {"thinking": {"type": "enabled"}}
            return None
        if wire == "anthropic":
            if _allowed(allowed, "thinking.type", "adaptive"):
                return {"thinking": {"type": "adaptive"}}
            return None
        if wire == "gemini":
            if _allowed(allowed, "generationConfig.thinkingConfig.thinkingBudget", -1):
                return {"generationConfig": {"thinkingConfig": {"thinkingBudget": -1}}}
            return None
    return None


def deep_merge(body: dict[str, Any], fields: Mapping[str, Any]) -> dict[str, Any]:
    """``fields`` merged into ``body`` object by object (a reasoning field inside
    ``generationConfig`` keeps the token cap beside it)."""
    for k, v in fields.items():
        if isinstance(v, Mapping) and isinstance(body.get(k), dict):
            deep_merge(body[k], v)
        else:
            body[k] = dict(v) if isinstance(v, Mapping) else v
    return body


def relay_request_fields(
    extra: Mapping[str, Any],
    *,
    wire: str,
    provider: str,
    reasoning_allowed: Mapping[str, Any],
    extra_allowlist: Iterable[str],
    force_body: Mapping[str, Any] | None = None,
    force_siblings: Mapping[str, Iterable[str]] | None = None,
    capabilities: Mapping[str, Any] | None = None,
    has_tools: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """THE builder of what a relay request carries besides the standard fields, used by
    serving (``MinerRelaySupplier``) for router picks and named models alike, and by the
    parity tool's checks: (fields for the body builder's ``extra``, provider-native fields
    to merge into the built body, settings that cannot be carried unchanged). A caller with
    any problem must not make the call: nothing is ever dropped silently.

    - ``reasoning``: translated to the provider's own field (``translate_reasoning``).
    - ``provider`` (OpenRouter's routing object): to an ``openrouter`` upstream it goes on
      whole, but only with keys the relay's list allows beside the forced one
      (``force_siblings["provider"]``; ``only`` and ``ignore`` are not among them) and with
      ``data_collection`` absent or equal to the forced value; anything else is a problem
      (the relay would refuse it or change it). To any other upstream it is not sent, and
      its ``order`` must name the miner's provider.
    - the buyer's generation parameters (``BUYER_PARAMS``): carried when the wire carries
      them (``WIRE_PARAMS``), else a problem.
    - ``capabilities`` (the model's catalog row, ``catalog.capabilities``): the reasoning
      setting must be one the model accepts natively (or has a documented equivalence),
      and tools may need one particular setting; otherwise a problem (never a guess).
    - any other field: carried only if allowlisted and the wire maps it.
    """
    if wire not in WIRE_EXTRAS:
        return {}, {}, [f"the {wire!r} wire"]
    problems: list[str] = param_problems(wire, extra)
    native: dict[str, Any] = {}
    allow = frozenset(extra_allowlist)
    passed: dict[str, Any] = {}
    if capabilities is not None:
        from fugal_gateway.catalog.capabilities import resolve_reasoning

        setting = extra.get("reasoning")
        resolved = resolve_reasoning(
            capabilities,
            setting if isinstance(setting, Mapping) else None,
            has_tools=has_tools,
            may_apply=False,
        )
        if resolved.problem is not None:
            problems.append(resolved.problem)
        elif resolved.setting is not None:
            extra = {**extra, "reasoning": dict(resolved.setting)}
        from fugal_gateway.catalog.capabilities import refused_params

        problems += [
            f"{p} (this model refuses it)"
            for p in refused_params(
                capabilities, {k: v for k, v in extra.items() if k in BUYER_PARAMS}, None
            )
        ]
    for key, value in extra.items():
        if key in BUYER_PARAMS:
            if key in WIRE_PARAMS.get(wire, frozenset()):
                passed[key] = value
            continue
        if key == "reasoning":
            translated = translate_reasoning(value, wire=wire, allowed=reasoning_allowed)
            if translated is None:
                problems.append("reasoning")
            else:
                native.update(translated)
        elif key == "provider":
            if provider == "openrouter":
                problems += _openrouter_routing_problems(value, force_body, force_siblings)
                if isinstance(value, Mapping):
                    native["provider"] = dict(value)
            else:
                order = value.get("order") if isinstance(value, Mapping) else None
                if order:
                    hosts = {str(h).lower() for h in order if isinstance(h, str)}
                    mine = OPENROUTER_HOSTS.get(provider, frozenset({provider}))
                    if not hosts & mine:
                        problems.append(
                            f"provider order {sorted(hosts)} (the miner calls {provider})"
                        )
        elif key in allow and (wire == "openai" or key in WIRE_EXTRAS[wire]):
            passed[key] = value
        else:
            problems.append(key)
    return passed, native, problems


def _openrouter_routing_problems(
    value: Any,
    force_body: Mapping[str, Any] | None,
    force_siblings: Mapping[str, Iterable[str]] | None,
) -> list[str]:
    if not isinstance(value, Mapping):
        return ["provider (not an object)"]
    if force_siblings is None or "provider" not in force_siblings:
        return ["provider (the relay list's OpenRouter routing rule is not known here)"]
    allowed = frozenset(force_siblings["provider"])
    forced = (force_body or {}).get("provider.data_collection")
    out = []
    for k, v in value.items():
        if k == "data_collection":
            if forced is not None and v != forced:
                out.append(f"provider.data_collection {v!r} (the relay forces {forced!r})")
        elif k not in allowed:
            out.append(f"provider.{k} (refused by the relay for an OpenRouter upstream)")
    return out


def cap_present(wire: str, body: Mapping[str, Any], token_field: str = "max_tokens") -> bool:
    """Whether a relay body carries an output cap: every provider bounds reasoning by it."""

    def positive(v: Any) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    if wire == "gemini":
        cfg = body.get("generationConfig")
        return isinstance(cfg, Mapping) and positive(cfg.get("maxOutputTokens"))
    if wire == "anthropic":
        return positive(body.get("max_tokens"))
    return positive(body.get(token_field))
