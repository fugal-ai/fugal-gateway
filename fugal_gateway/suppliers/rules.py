"""Per-supplier request rules: body fields and headers forced on every request, and body
fields dropped from every request.

Why: some suppliers keep or share prompts unless a flag is sent on every call (Engy's
``provider: {"zdr": true}``, Cheaper Inference's ``zdr: true`` and its
``x-ci-stream-receipt: 1`` header), and some refuse fields a model does not take (Claude's
newest models refuse ``temperature``, ``top_p`` and ``top_k``). One generic mechanism,
configured per supplier in the suppliers file, instead of a branch per supplier.

The miner relay list (``upstreams.json``, ``force_body`` per provider) uses the same merge:
the relay refuses (400 ``forced_field``) a request that sets a forced field to any other
value, so the gateway sends the forced value itself, on buyer requests and on probes.

Rules:

- ``force_body`` is applied last, by the relay's rule: a plain name fixes the field's
  whole value (``provider: {"zdr": true}`` replaces any ``provider`` object), a dotted name
  fixes one key inside a top-level object. The forced value always wins.
- ``drop_body`` names top-level fields removed before sending.
- ``force_headers`` are added to the request. They may not name a credential, content or
  hop-by-hop header: the adapter owns those.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# Headers a rule may never set: the adapter owns them, and a rule must not be a way to put
# a key in the suppliers file.
RESERVED_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-goog-api-key",
        "api-key",
        "proxy-authorization",
        "cookie",
        "content-type",
        "content-length",
        "accept",
        "host",
        "connection",
        "transfer-encoding",
        "user-agent",
    }
)
_HEADER_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Fields the adapter itself owns: a rule cannot force or drop them (that would change what
# is asked for, its output budget or how it is read back, and so its price).
OWNED_FIELDS = frozenset(
    {"model", "messages", "max_tokens", "max_completion_tokens", "stream", "contents"}
)


class RuleError(ValueError):
    """A request rule that must not be used."""


def merge_forced(body: dict[str, Any], forced: Mapping[str, Any]) -> dict[str, Any]:
    """``body`` with ``forced`` applied, the relay's own rule (``docs/INFERENCE_UPSTREAMS.md``
    "Forced body fields"); ``body`` is changed in place and returned:

    - a plain name fixes the top-level field's WHOLE value (``provider: {"zdr": true}``
      replaces any ``provider`` object the request had);
    - a dotted name (``provider.data_collection``) fixes one key inside a top-level object
      and leaves its siblings as sent (an object is added when there is none).

    ``forced`` is never aliased into the body."""
    for key, value in forced.items():
        if "." in key:
            top, inner = key.split(".", 1)
            obj = body.get(top)
            if not isinstance(obj, dict):
                obj = {}
                body[top] = obj
            obj[inner] = copy.deepcopy(value)
        else:
            body[key] = copy.deepcopy(dict(value) if isinstance(value, Mapping) else value)
    return body


def violates(body: Mapping[str, Any], forced: Mapping[str, Any]) -> list[str]:
    """Names of forced fields that ``body`` does not carry with exactly the forced value
    (empty when it honours every one). What the relay would refuse."""
    out: list[str] = []
    for key, value in forced.items():
        if "." in key:
            top, inner = key.split(".", 1)
            obj = body.get(top)
            if not isinstance(obj, Mapping) or obj.get(inner, _MISSING) != value:
                out.append(key)
        elif body.get(key, _MISSING) != value:
            out.append(key)
    return out


_MISSING = object()


@dataclass(frozen=True)
class RequestRules:
    force_body: Mapping[str, Any] = field(default_factory=dict, hash=False)
    force_headers: Mapping[str, str] = field(default_factory=dict, hash=False)
    drop_body: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.force_body, Mapping):
            raise RuleError("force_body must be an object")
        for key in self.force_body:
            top = key.split(".", 1)[0] if isinstance(key, str) else key
            if not isinstance(key, str) or not _FIELD_NAME.match(top) or top in OWNED_FIELDS:
                raise RuleError(f"force_body may not set {key!r}")
        if not isinstance(self.force_headers, Mapping):
            raise RuleError("force_headers must be an object")
        headers: dict[str, str] = {}
        for name, value in self.force_headers.items():
            low = str(name).lower()
            if not _HEADER_NAME.match(low) or low in RESERVED_HEADERS:
                raise RuleError(f"force_headers may not set {name!r}")
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                raise RuleError(f"force_headers {name!r} must be a one-line string")
            headers[low] = value
        object.__setattr__(self, "force_headers", headers)
        drop = tuple(self.drop_body)
        for key in drop:
            if not isinstance(key, str) or not _FIELD_NAME.match(key) or key in OWNED_FIELDS:
                raise RuleError(f"drop_body may not drop {key!r}")
            if key in self.force_body:
                raise RuleError(f"{key!r} is both forced and dropped")
        object.__setattr__(self, "drop_body", drop)

    @property
    def forces_zdr(self) -> bool:
        """Whether every request carries a zero-retention flag (``forces_zdr``)."""
        return forces_zdr(self.force_body)

    @property
    def empty(self) -> bool:
        return not (self.force_body or self.force_headers or self.drop_body)

    def apply_body(self, body: dict[str, Any]) -> dict[str, Any]:
        for key in self.drop_body:
            body.pop(key, None)
        return merge_forced(body, self.force_body)

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any] | None) -> RequestRules:
        """``{"force_body": {...}, "force_headers": {...}, "drop_body": [...]}``."""
        if cfg is None:
            return cls()
        if not isinstance(cfg, Mapping):
            raise RuleError("request_rules must be an object")
        extra = set(cfg) - {"force_body", "force_headers", "drop_body"}
        if extra:
            raise RuleError(f"request_rules has unknown keys {sorted(extra)}")
        drop = cfg.get("drop_body", ())
        if isinstance(drop, str) or not isinstance(drop, Sequence):
            raise RuleError("drop_body must be a list of field names")
        return cls(
            force_body=dict(cfg.get("force_body") or {}),
            force_headers=dict(cfg.get("force_headers") or {}),
            drop_body=tuple(drop),
        )


NO_RULES = RequestRules()


def forces_zdr(force_body: Mapping[str, Any]) -> bool:
    """Whether forced body fields put every request under zero data retention: a top-level
    ``zdr: true`` (Cheaper Inference) or ``zdr: true`` inside ``provider`` (Engy and
    OpenRouter-style routing: ``provider: {"zdr": true}`` or the dotted
    ``provider.zdr: true``). Nothing else counts: ``store: false`` (OpenAI) only turns off
    stored completions, and ``provider.data_collection: "deny"`` only excludes providers
    that train on prompts; neither is zero retention."""
    if force_body.get("zdr") is True or force_body.get("provider.zdr") is True:
        return True
    provider = force_body.get("provider")
    return isinstance(provider, Mapping) and provider.get("zdr") is True
