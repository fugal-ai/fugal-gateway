"""Prompt-cache markers on the way out (2026-12-05; docs/WEB_CONTRACT.md "Prompt caching").

A buyer's ``cache_control`` markers ride in the internal (OpenAI-shaped) messages: on text
and image parts, on a tool result's text parts, and on the system message's parts. Whether
they reach a supplier is decided per call by ``UpstreamRequest.cache_control``:

- None: the request is sent exactly as built (a router pick: its bytes never change);
- ``"keep"``: a named model whose maker caches by marker; an adapter whose wire carries
  markers (``carries_cache_control``) sends them as given, ``ttl`` included; any other
  removes them;
- ``"strip"``: a named model whose maker caches automatically (or is not recorded): every
  marker is removed (the maker's API has no such field; OpenAI's refuses unknown ones).

A removed marker changes nothing generated: it only says what to cache.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from fugal_gateway.contracts.types import UpstreamRequest

KEEP = "keep"
STRIP = "strip"
TOP_LEVEL = "cache_control"  # Anthropic's automatic caching: one top-level field


def _part(p: Any) -> Any:
    return {k: v for k, v in p.items() if k != TOP_LEVEL} if isinstance(p, Mapping) else p


def strip_message(m: Mapping[str, Any]) -> dict[str, Any]:
    """A message without its markers: only where a marker can sit (2026-12-05, review of
    89ca858): on the message itself and on each of its content parts. Nothing inside a
    part's own values (a tool call's arguments, a JSON schema) is touched."""
    out = {k: v for k, v in m.items() if k != TOP_LEVEL}
    content = out.get("content")
    if isinstance(content, list):
        out["content"] = [_part(p) for p in content]
    return out


def strip_tool(t: Mapping[str, Any]) -> dict[str, Any]:
    """A tool definition without its marker (the definition's own ``cache_control``); its
    ``function`` and ``parameters`` (a JSON schema, whose properties may be NAMED
    cache_control) are left exactly as given."""
    return {k: v for k, v in t.items() if k != TOP_LEVEL}


def has_markers(messages: Sequence[Any]) -> bool:
    from fugal_gateway.wire.anthropic import has_cache_control

    return has_cache_control(list(messages))


def for_adapter(req: UpstreamRequest, carries: bool) -> UpstreamRequest:
    """``req`` as an adapter that does (``carries``) or does not carry markers sends it."""
    mode = req.cache_control
    if mode is None or (mode == KEEP and carries):
        return req
    extra = {k: v for k, v in req.extra.items() if k != TOP_LEVEL}
    return dataclasses.replace(
        req,
        messages=[strip_message(m) for m in req.messages],
        tools=None if req.tools is None else [strip_tool(t) for t in req.tools],
        extra=extra,
    )
