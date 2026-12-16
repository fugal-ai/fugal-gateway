"""Model-specific rules a maker enforces that an aggregator hides (the lab run, 2026-11-29).

A catalog product may carry ``capabilities`` (catalog.schema.json), each row citing its
source and date:

- ``efforts``: the menu effort values the model accepts natively at its maker;
- ``effort_map``: a documented equivalence for a menu effort it does not accept;
- ``tools_need_effort``: the one reasoning effort the model accepts with tools;
- ``thinking``: the thinking mode it takes (``adaptive``: no budget);
- ``refuses_params``: sampling parameters the model refuses at its maker;
- ``probe``: what a capability probe needs (token cap, effort, timeout) for a model that
  thinks before its first token.

Every row is an OBSERVATION with a date (or a documented fact with the page and date), not
a guarantee: makers change what they accept. Re-verify one with ``fugal-gateway
supplier-test --with`` (docs/CONTRACTS.md section 2b, "Re-verifying a row"). A row that
contradicts itself fails start-up (``contradictions``).

One function (``resolve_reasoning``) applies the rules for both serving paths and the
parity tool, through ``suppliers.carry.relay_request_fields``. For a ROUTER pick a setting
the model does not accept and that has no documented equivalence is not carried on that
route (the pinned call serves it): never guessed. For a NAMED model the answer handler
refuses it with a 400 naming the constraint before any call.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# A probe's token cap: large enough for every listed maker. OpenAI refuses a 1-token cap on
# its reasoning models (400 "Could not finish the message because max_tokens or model
# output limit was reached", walkthrough lab 2026-11-29 03:47 UTC on gpt-6-luna,
# gpt-6.1-terra, gpt-6.2-astra); a 16-token cap answers 200. A model that thinks for long
# before its first token sets its own (``probe.max_tokens``).
DEFAULT_PROBE_MAX_TOKENS = 16
DEFAULT_PROBE_TIMEOUT_S = 30


@dataclass(frozen=True)
class Resolved:
    """A reasoning setting as the model takes it: the setting to send (None: send none),
    what was changed and why (None: nothing), or the problem when it cannot be done."""

    setting: Mapping[str, Any] | None
    applied: str | None = None
    problem: str | None = None


def resolve_reasoning(
    capabilities: Mapping[str, Any] | None,
    setting: Mapping[str, Any] | None,
    *,
    has_tools: bool,
    may_apply: bool,
) -> Resolved:
    """``setting`` (menu spelling) for a model with ``capabilities``. ``may_apply``: the
    caller (a named model whose buyer set no reasoning) lets the one valid setting be
    applied when tools need it; otherwise that is a problem."""
    caps = capabilities or {}
    need = caps.get("tools_need_effort")
    if has_tools and need:
        if setting is None:
            if may_apply:
                return Resolved({"effort": need}, applied=f"reasoning effort {need} (tools)")
            return Resolved(
                None, problem=f"with tools this model takes only reasoning effort {need}"
            )
        if setting.get("effort") != need:
            return Resolved(
                None, problem=f"with tools this model takes only reasoning effort {need}"
            )
    if setting is None:
        return Resolved(None)
    effort = setting.get("effort")
    efforts = caps.get("efforts")
    if effort is not None and efforts is not None and effort not in efforts:
        mapped = (caps.get("effort_map") or {}).get(effort)
        if mapped is None:
            accepted = ", ".join(efforts)
            return Resolved(
                None,
                problem=f"reasoning effort {effort} is not accepted by this model "
                f"(it accepts {accepted})",
            )
        return Resolved({"effort": mapped}, applied=f"reasoning effort {effort} sent as {mapped}")
    return Resolved(setting)


def refused_params(
    capabilities: Mapping[str, Any] | None, extra: Mapping[str, Any], temperature: Any
) -> list[str]:
    """The parameters a request sets that the model refuses at its maker
    (``refuses_params``; Claude Opus 5.5 and Sonnet 5.5 refuse temperature, top_p and top_k
    from documentation)."""
    refused = set((capabilities or {}).get("refuses_params") or ())
    asked = {k for k, v in extra.items() if v is not None}
    if temperature is not None:
        asked.add("temperature")
    return sorted(refused & asked)


def contradictions(capabilities: Mapping[str, Any] | None) -> list[str]:
    """What in one capability row contradicts the row itself (empty: nothing). The loader
    refuses a catalog with any: a rule the gateway would apply cannot be both."""
    caps = capabilities or {}
    out: list[str] = []
    efforts = caps.get("efforts")
    accepted = set(efforts) if efforts is not None else None
    if efforts is not None and not efforts:
        out.append("efforts is empty (no setting could be sent; leave it out instead)")
    need = caps.get("tools_need_effort")
    if need is not None and accepted is not None and need not in accepted:
        out.append(f"tools_need_effort {need} is not among efforts")
    for asked, sent in (caps.get("effort_map") or {}).items():
        if accepted is not None and asked in accepted:
            out.append(f"effort_map maps {asked}, which efforts already accepts")
        if accepted is not None and sent not in accepted:
            out.append(f"effort_map sends {asked} as {sent}, which is not among efforts")
        if asked == sent:
            out.append(f"effort_map maps {asked} to itself")
    probe = caps.get("probe") or {}
    effort = probe.get("effort")
    if effort is not None and accepted is not None and effort not in accepted:
        out.append(f"probe effort {effort} is not among efforts")
    if caps.get("thinking") is not None and accepted is not None and accepted <= {"none"}:
        out.append(f"thinking {caps['thinking']} with efforts that allow only none")
    return out


def probe_spec(capabilities: Mapping[str, Any] | None) -> dict[str, Any]:
    """What a capability probe of this model sends: ``max_tokens``, an optional
    ``effort`` and ``timeout_s``. Defaults: ``DEFAULT_PROBE_MAX_TOKENS`` (16) tokens, no
    reasoning setting, 30 s."""
    probe = (capabilities or {}).get("probe") or {}
    return {
        "max_tokens": int(probe.get("max_tokens") or DEFAULT_PROBE_MAX_TOKENS),
        "effort": probe.get("effort"),
        "timeout_s": int(probe.get("timeout_s") or DEFAULT_PROBE_TIMEOUT_S),
    }
