"""The suppliers file: how to reach each gateway-side supplier, and whether it is on.

One JSON file (``FUGAL_GATEWAY_SUPPLIERS``)::

    {"secrets_dir": "/etc/fugal-gateway/secrets",
     "suppliers": [ {<entry>}, ... ]}

An entry::

    {"supplier_id": "engy",                  # same id as the relay's provider id
     "class": "host",                        # contracts.SupplierClass, never "miner"
     "enabled": false,                       # the operator's switch (see "On or off")
     "base_url": "https://api.engy.ai/v1",
     "wire": "openai",                       # openai | anthropic | gemini
     "key_file": "engy.key",                 # under secrets_dir, mode 600; or "key_env"
     "cost": {"mode": "reported", "key": "cost"},   # or {"mode": "priced"}
     "markup": "class",                      # the class's markup (FUGAL_BILL_MARKUP_BP_BY_CLASS)
     "request_rules": {"force_body": {"provider": {"zdr": true}}},
     "max_tokens_field": "max_tokens",       # or max_completion_tokens (OpenAI direct)
     "extra_allowlist": [], "model_map": {}, "stream_usage_option": true,
     "price_source": {...},                  # optional: the price refresh (pricefeed.py)
     "balance_source": {...},                # optional: the supplier watch (suppliers/watch.py)
     "requires_permission_note": "...",      # resellers: written resale permission needed
     "permission_granted": false,            # the second switch such a supplier needs
     "verified_against_real_api": false,     # true only after supplier-test passed
     "attestation": "none",                  # ATTESTATION_KINDS: "none" or "saygm-tdx"
     "notes": "..."}

It never holds a key or a price. Keys live one per file under ``secrets_dir`` (mode 600,
owned by the gateway's user); prices come from the catalog (and the price refresh).

On or off
---------
A supplier is built (offered to selection) only when ALL of these hold:

1. ``enabled`` is true (an entry without the key is a pre-2026-11-28 entry and is on);
2. for every ``reseller`` and ``marketplace`` (and any entry with a
   ``requires_permission_note``): ``permission_granted`` is true as well, so supply that
   resells other people's accounts stays off even with its key in place until the owner
   records the written permission;
3. its key file exists, is a regular file, and is readable by its owner only;
4. a supplier that reports its own cost (``cost.mode: reported``) has
   ``verified_against_real_api: true``, i.e. ``fugal-gateway supplier-test`` passed against
   the real API (which checks the cost field and its unit), unless its id is in
   ``FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS`` (an explicit, logged override). Unverified,
   it can still be supplier-tested (the test builds its adapter directly).

Otherwise it is off, with a plain reason (``SupplierState.reason``), and its catalog routes
are left out (logged once at start), so routes can be staged before a key exists. An entry
that is on but broken (a key file readable by others, a bad wire) stops the start.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.suppliers.base import RouteSpec, key_file_problem
from fugal_gateway.suppliers.native import NativeWireSupplier
from fugal_gateway.suppliers.openai_compat import CostMode, OpenAICompatSupplier
from fugal_gateway.suppliers.rules import RequestRules, RuleError

DEFAULT_SECRETS_DIR = "/etc/fugal-gateway/secrets"
WIRES = ("openai", "anthropic", "gemini")
ENTRY_KEYS = frozenset(
    {
        "supplier_id",
        "class",
        "enabled",
        "base_url",
        "wire",
        "key_file",
        "key_env",
        "cost",
        "markup",
        "request_rules",
        "max_tokens_field",
        "extra_allowlist",
        "model_map",
        "stream_usage_option",
        "price_source",
        "balance_source",
        "requires_permission_note",
        "permission_granted",
        "verified_against_real_api",
        "attestation",
        "receipt",
        "reasoning",
        "prompt_caching",
        "notes",
    }
)


def _carries_cache_control(cfg: Mapping[str, Any]) -> bool:
    """Whether an OpenAI-wire supplier's entry says its chat-completions wire carries
    ``cache_control`` markers on content parts (``prompt_caching: {"cache_control": true}``,
    set only from the supplier's documentation or a recorded call; default false: markers
    are removed before the call, never sent where they are not known to work)."""
    pc = cfg.get("prompt_caching")
    if pc is None:
        return False
    if not isinstance(pc, Mapping) or set(pc) - {"cache_control", "source"}:
        raise SupplierConfigError(
            f"supplier {cfg.get('supplier_id')!r}: prompt_caching takes cache_control "
            "(true/false) and source"
        )
    return pc.get("cache_control") is True


# How the gateway checks a supplier's own attestation before its routes count as
# ``attested`` (the Verified preset; docs/CONTRACTS.md 3b). "none": never attested.
# "saygm-tdx": the gateway verifies SayGM's TDX gateway itself (fugal_gateway/attest/saygm.py,
# docs/SAYGM_ATTESTATION.md); for the saygm supplier only. A kind exists here only together
# with its verifier, so a file cannot claim an attestation nothing checks.
ATTESTATION_KINDS = ("none", "saygm-tdx")
ATTESTATION_SUPPLIER = {"saygm-tdx": "saygm"}
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _host(url: Any) -> str | None:
    try:
        return httpx.URL(url).host.lower() if isinstance(url, str) else None
    except (httpx.InvalidURL, ValueError):
        return None


class SupplierConfigError(ValueError):
    """An entry that must not be used. The message never holds a key."""


@dataclass(frozen=True)
class SuppliersDoc:
    entries: tuple[Mapping[str, Any], ...]
    secrets_dir: str = DEFAULT_SECRETS_DIR


@dataclass(frozen=True)
class SupplierState:
    supplier_id: str
    cls: str
    enabled: bool
    reason: str  # "on", or why it is off
    verified: bool
    key_path: str | None


def parse_doc(doc: Any, *, secrets_dir: str | None = None) -> SuppliersDoc:
    rows = doc.get("suppliers") if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise SupplierConfigError('FUGAL_GATEWAY_SUPPLIERS wants {"suppliers": [ {...}, ... ]}')
    extra = set(doc) - {"suppliers", "secrets_dir", "note", "notes", "schema", "version"}
    if extra:
        raise SupplierConfigError(f"the suppliers file has unknown keys {sorted(extra)}")
    sdir = secrets_dir or doc.get("secrets_dir") or DEFAULT_SECRETS_DIR
    if not isinstance(sdir, str) or not os.path.isabs(sdir):
        raise SupplierConfigError("secrets_dir must be an absolute path")
    return SuppliersDoc(tuple(rows), sdir)


def read_doc(path: str, *, secrets_dir: str | None = None) -> SuppliersDoc:
    """Read and check the file (``secrets_dir`` from the environment wins over the file's)."""
    if not path:
        return SuppliersDoc((), secrets_dir or DEFAULT_SECRETS_DIR)
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise SupplierConfigError(
            f"cannot read FUGAL_GATEWAY_SUPPLIERS ({type(e).__name__})"
        ) from None
    except ValueError:
        raise SupplierConfigError("FUGAL_GATEWAY_SUPPLIERS is not JSON") from None
    return parse_doc(doc, secrets_dir=secrets_dir)


def _key_path(cfg: Mapping[str, Any], secrets_dir: str) -> str | None:
    name = cfg.get("key_file")
    if name is None:
        return None
    if not isinstance(name, str) or not name or "\x00" in name:
        raise SupplierConfigError(f"supplier {cfg.get('supplier_id')!r}: bad key_file")
    path = name if os.path.isabs(name) else os.path.join(secrets_dir, name)
    real_dir = os.path.realpath(secrets_dir)
    if not os.path.isabs(name) and not os.path.realpath(path).startswith(real_dir + os.sep):
        raise SupplierConfigError(
            f"supplier {cfg.get('supplier_id')!r}: key_file must stay inside secrets_dir"
        )
    return path


def check_entry(cfg: Mapping[str, Any]) -> None:
    """Shape checks that do not depend on the key being present."""
    sid = cfg.get("supplier_id")
    if not isinstance(sid, str) or not _ID.match(sid):
        raise SupplierConfigError(f"bad supplier_id {sid!r} (lower case, digits, - and _)")
    if "routes" in cfg:
        raise SupplierConfigError(f"supplier {sid!r}: routes come from the catalog, not this file")
    extra = set(cfg) - ENTRY_KEYS
    if extra:
        raise SupplierConfigError(f"supplier {sid!r}: unknown keys {sorted(extra)}")
    try:
        cls = SupplierClass(cfg.get("class"))
    except ValueError:
        raise SupplierConfigError(f"supplier {sid!r}: unknown class {cfg.get('class')!r}") from None
    if cls is SupplierClass.MINER:
        raise SupplierConfigError(f"supplier {sid!r}: miner routes come from the registry")
    if cfg.get("wire", "openai") not in WIRES:
        raise SupplierConfigError(f"supplier {sid!r}: wire must be one of {WIRES}")
    if ("key_file" in cfg) == ("key_env" in cfg):
        raise SupplierConfigError(f"supplier {sid!r}: give exactly one of key_file, key_env")
    for flag in ("enabled", "permission_granted", "verified_against_real_api"):
        if flag in cfg and not isinstance(cfg[flag], bool):
            raise SupplierConfigError(f"supplier {sid!r}: {flag} must be true or false")
    kind = cfg.get("attestation", "none")
    if kind not in ATTESTATION_KINDS:
        raise SupplierConfigError(
            f"supplier {sid!r}: attestation must be one of {ATTESTATION_KINDS} (a kind "
            "exists only with its verifier)"
        )
    if kind in ATTESTATION_SUPPLIER and ATTESTATION_SUPPLIER[kind] != sid:
        raise SupplierConfigError(
            f"supplier {sid!r}: attestation {kind!r} checks {ATTESTATION_SUPPLIER[kind]!r} only"
        )
    from fugal_gateway.suppliers.receipts import RECEIPT_KINDS

    reasoning = cfg.get("reasoning")
    if reasoning is not None and (
        not isinstance(reasoning, dict) or cfg.get("wire", "openai") != "openai"
    ):
        raise SupplierConfigError(
            f"supplier {sid!r}: reasoning must be an object (the relay list's form), OpenAI "
            "wire only"
        )
    if reasoning is not None and "models" in reasoning:
        models = reasoning["models"]
        if (
            len(reasoning) != 1
            or not isinstance(models, dict)
            or not all(isinstance(k, str) and k.strip() for k in models)
            or not all(isinstance(v, dict) and v for v in models.values())
        ):
            raise SupplierConfigError(
                f"supplier {sid!r}: reasoning.models must be the map's only key, mapping "
                "catalog product ids to non-empty reasoning maps"
            )
        from fugal_gateway.suppliers.carry import OPENAI_REASONING_FIELDS, REASONING_EFFORTS

        for product, fields in models.items():
            efforts = [fields[f] for f in ("reasoning_effort", "reasoning.effort") if f in fields]
            if not OPENAI_REASONING_FIELDS & fields.keys() or not all(
                isinstance(e, list) and e and set(e) <= set(REASONING_EFFORTS) for e in efforts
            ):
                raise SupplierConfigError(
                    f"supplier {sid!r}: reasoning.models[{product!r}] must name a field the "
                    f"OpenAI wire sends ({sorted(OPENAI_REASONING_FIELDS)}), each effort list "
                    f"non-empty and within {REASONING_EFFORTS}"
                )
    receipt = cfg.get("receipt")
    if receipt is not None and (
        receipt not in RECEIPT_KINDS or cfg.get("wire", "openai") != "openai"
    ):
        raise SupplierConfigError(
            f"supplier {sid!r}: receipt must be one of {RECEIPT_KINDS} (OpenAI wire only)"
        )
    if cfg.get("balance_source") is not None:
        from fugal_gateway.suppliers.watch import BalanceSourceError, check_balance_source

        try:
            check_balance_source(cfg["balance_source"])
        except BalanceSourceError as e:
            raise SupplierConfigError(f"supplier {sid!r}: {e}") from None
    # A source that is sent the supplier's key must be on the supplier's own host: a typo
    # in its URL must never send the key anywhere else.
    keyed = {"balance_source": cfg.get("balance_source")}
    src = cfg.get("price_source")
    if isinstance(src, dict) and src.get("auth") == "key":
        keyed["price_source"] = src
    for name, value in keyed.items():
        if isinstance(value, dict) and _host(value.get("url")) != _host(cfg.get("base_url")):
            raise SupplierConfigError(
                f"supplier {sid!r}: {name} url must be on base_url's host "
                f"({_host(cfg.get('base_url'))}): it is sent the supplier's key"
            )
    note = cfg.get("requires_permission_note")
    if note is not None and (not isinstance(note, str) or not note.strip()):
        raise SupplierConfigError(f"supplier {sid!r}: requires_permission_note must be text")
    if cfg.get("markup", "class") != "class":
        raise SupplierConfigError(
            f"supplier {sid!r}: markup is set per class (FUGAL_BILL_MARKUP_BP_BY_CLASS); "
            'the only value here is "class"'
        )
    base = cfg.get("base_url")
    if not isinstance(base, str) or not base.startswith("https://"):
        raise SupplierConfigError(f"supplier {sid!r}: base_url must be an https:// URL")
    try:
        RequestRules.from_config(cfg.get("request_rules"))
    except RuleError as e:
        raise SupplierConfigError(f"supplier {sid!r}: {e}") from None
    cost = cfg.get("cost") or {}
    if not isinstance(cost, dict) or cost.get("mode", "priced") not in ("priced", "reported"):
        raise SupplierConfigError(f"supplier {sid!r}: cost.mode must be priced or reported")
    if cfg.get("wire", "openai") != "openai" and cost.get("mode", "priced") != "priced":
        raise SupplierConfigError(f"supplier {sid!r}: a native wire is priced (reports no cost)")


# Classes that sell someone else's accounts: they need permission_granted to be switched
# on, whatever else the entry says (a note explains why; the gate follows the class).
PERMISSION_CLASSES = frozenset({SupplierClass.RESELLER, SupplierClass.MARKETPLACE})


def needs_permission(cfg: Mapping[str, Any]) -> bool:
    """Whether the entry needs ``permission_granted``: every reseller and marketplace, and
    any entry that carries a ``requires_permission_note``."""
    try:
        cls = SupplierClass(cfg.get("class"))
    except ValueError:
        return True
    return cls in PERMISSION_CLASSES or bool(cfg.get("requires_permission_note"))


def state(
    cfg: Mapping[str, Any], secrets_dir: str, *, allow_unverified: Collection[str] = ()
) -> SupplierState:
    """Whether the entry is on, and why not (see the module docstring). Raises
    ``SupplierConfigError`` for an entry that is malformed, or on but broken.
    ``allow_unverified``: supplier ids that may serve unverified (the env override)."""
    check_entry(cfg)
    sid, cls = cfg["supplier_id"], cfg["class"]
    verified = bool(cfg.get("verified_against_real_api", False))
    path = _key_path(cfg, secrets_dir)

    def off(reason: str) -> SupplierState:
        return SupplierState(sid, cls, False, reason, verified, path)

    if not cfg.get("enabled", True):
        return off("disabled in the suppliers file (enabled: false)")
    if needs_permission(cfg) and cfg.get("permission_granted", False) is not True:
        return off("awaiting written resale permission (permission_granted: false)")
    from fugal_gateway import sealed_bundle

    sealed = sealed_bundle.supplier_key(sid)
    if sealed is not None:
        # The sealed bundle is installed: it is the only place a key comes from.
        if not sealed:
            return off("no key for it in the sealed bundle")
    elif path is not None:
        problem = key_file_problem(path)
        if problem == "no key file":
            return off(f"no key file ({path})")
        if problem is not None:
            raise SupplierConfigError(f"supplier {sid!r}: {problem}")
    reported = (cfg.get("cost") or {}).get("mode", "priced") == "reported"
    if reported and not verified and sid not in allow_unverified:
        return off(
            "reports its own cost but has not passed supplier-test against the real API "
            "(verified_against_real_api: false; FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS "
            "overrides)"
        )
    return SupplierState(sid, cls, True, "on", verified, path)


def build_adapter(
    cfg: Mapping[str, Any],
    routes: Sequence[RouteSpec],
    *,
    secrets_dir: str,
    transport: httpx.AsyncBaseTransport | None = None,
    prices: Any = None,
    attested_transport: httpx.AsyncBaseTransport | None = None,
    e2ee_status: Any = None,
) -> OpenAICompatSupplier | NativeWireSupplier:
    """The adapter for an entry that is on. Raises ``SupplierConfigError``. Venice's adapter
    (``suppliers/venice_e2ee.py``) serves its ``e2ee-*`` routes end-to-end encrypted, and
    only while ``e2ee_status`` (``attest.venice_e2ee.StatusReader``) holds a fresh key for
    the model; an ``e2ee-*`` route of any other supplier is refused."""
    check_entry(cfg)
    sid = cfg["supplier_id"]
    cost = cfg.get("cost") or {}
    key_path = _key_path(cfg, secrets_dir)
    common: dict[str, Any] = {
        "supplier_id": sid,
        "cls": SupplierClass(cfg["class"]),
        "base_url": cfg["base_url"],
        "key_env": cfg.get("key_env", ""),
        "key_file": key_path,
        "routes": routes,
        "model_map": cfg.get("model_map"),
        "extra_allowlist": cfg.get("extra_allowlist", ()),
        "rules": RequestRules.from_config(cfg.get("request_rules")),
        "transport": transport,
        "prices": prices,
        "attested_transport": attested_transport,
    }
    from fugal_gateway.attest.venice_e2ee import MODEL_PREFIX
    from fugal_gateway.attest.venice_e2ee import SUPPLIER_ID as E2EE_SUPPLIER

    e2ee_routes = [r for r in routes if str(r.upstream_model or "").startswith(MODEL_PREFIX)] + [
        r
        for r in routes
        if r.upstream_model is None
        and str((cfg.get("model_map") or {}).get(r.product_id, "")).startswith(MODEL_PREFIX)
    ]
    if e2ee_routes and (sid != E2EE_SUPPLIER or cfg.get("wire", "openai") != "openai"):
        raise SupplierConfigError(
            f"supplier {sid!r}: {MODEL_PREFIX}* models are served end-to-end encrypted, by "
            f"the {E2EE_SUPPLIER} adapter only"
        )
    try:
        wire = cfg.get("wire", "openai")
        if wire == "openai":
            cls_ = OpenAICompatSupplier
            if sid == E2EE_SUPPLIER:
                from fugal_gateway.suppliers.venice_e2ee import VeniceSupplier

                cls_ = VeniceSupplier
                common["e2ee_status"] = e2ee_status
            return cls_(
                **common,
                cost_mode=CostMode(cost.get("mode", CostMode.PRICED)),
                cost_key=cost.get("key", "cost"),
                stream_usage_option=bool(cfg.get("stream_usage_option", True)),
                max_tokens_field=cfg.get("max_tokens_field", "max_tokens"),
                receipt=cfg.get("receipt"),
                reasoning_allowed=cfg.get("reasoning"),
                carries_cache_control=_carries_cache_control(cfg),
            )
        native = NativeWireSupplier(wire=wire, **common, cost_mode="priced")
        # Anthropic's own Messages API takes cache_control; Gemini's has no such field.
        native.carries_cache_control = wire == "anthropic"
        return native
    except (KeyError, ValueError, TypeError, AttributeError) as e:
        # A priced route without a price row lands here too (SupplierRoute refuses it).
        raise SupplierConfigError(
            f"supplier {sid!r}: the connection or its catalog routes are not usable "
            f"({type(e).__name__})"
        ) from None
