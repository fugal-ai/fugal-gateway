"""The service document: how wallets and agents discover this gateway and pay it.

Format from subtensor v493 ``docs/guides/services.mdx`` ("The document"). The chain stores
only a url (``set-service``); the document at that url says what is sold, how to reach it
and how it is paid for::

    {
      "version": 1,
      "name": "...", "description": "...",              # optional
      "publishers": [{"netuid": 70, "hotkey": "5..."}],  # required with a gamma payment
      "services": [{"type": "http", "endpoint": "https://..."}, ...],
      "payments": [{"type": "gamma", "signature": "btauth/1", "balance": "https://..."}]
    }

Rules taken from the guide:

- readers skip service and payment types they do not know, and fields they do not know;
- ``name``, ``description`` and ``signature`` are optional, and so is ``publishers``
  without a ``gamma`` payment;
- ``publishers`` lists every (netuid, hotkey) whose service url may point here, including
  hotkeys it was published under before; customers spend only at listed hotkeys;
- a ``gamma`` payment's ``balance`` is the url where a hotkey reads its balance;
- serve it with ``Access-Control-Allow-Origin: *``.

Ambiguities, and what this module does:

- The prose defines an ``http`` service ("an HTTP API at ``endpoint``"); the example uses
  ``openapi`` (with ``spec``) and ``mcp``. The builder emits ``http``, plus ``openapi``
  when a spec url is given. The validator requires ``endpoint`` on all three.
- The guide does not say ``balance`` is optional, so the validator requires it on a
  ``gamma`` payment.
- No path is specified. ``SUGGESTED_PATH`` follows the guide's example url
  (``/services.json``); it is a convention, not a rule.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from fugal_gateway.auth.btauth import PROTOCOL as BTAUTH
from fugal_gateway.chain import keys

DOC_VERSION = 1
SUGGESTED_PATH = "/services.json"
CORS_HEADERS = {"Access-Control-Allow-Origin": "*"}
ENDPOINT_TYPES = frozenset({"http", "openapi", "mcp"})


class ServiceDocError(ValueError):
    """The builder was given something that would produce an invalid document."""


def _url(base: str, path: str) -> str:
    if path.startswith(("https://", "http://")):
        return path
    return base.rstrip("/") + "/" + path.lstrip("/")


def build_service_doc(
    *,
    base_url: str,
    publishers: Iterable[tuple[int, str]],
    name: str | None = "Fugal",
    description: str | None = (
        "Cost-aware LLM routing and inference over OpenAI- and Anthropic-compatible APIs, "
        "paid per call."
    ),
    api_path: str = "/v1",
    openapi_spec: str | None = None,
    balance_path: str = "/v1/wallet/balance",
    gamma: bool = True,
    x402: bool = False,
) -> dict[str, Any]:
    """The document for this gateway. ``publishers`` is (netuid, hotkey) for the current
    service hotkey and every hotkey the service was published under before. Relative
    paths are joined to ``base_url``. Raises ``ServiceDocError`` if the result would not
    validate."""
    doc: dict[str, Any] = {"version": DOC_VERSION}
    if name:
        doc["name"] = name
    if description:
        doc["description"] = description
    pubs = [{"netuid": int(n), "hotkey": hk} for n, hk in publishers]
    if pubs:
        doc["publishers"] = pubs
    services: list[dict[str, Any]] = [{"type": "http", "endpoint": _url(base_url, api_path)}]
    if openapi_spec:
        services.append(
            {
                "type": "openapi",
                "endpoint": _url(base_url, api_path),
                "spec": _url(base_url, openapi_spec),
            }
        )
    doc["services"] = services
    payments: list[dict[str, Any]] = []
    if gamma:
        payments.append(
            {"type": "gamma", "signature": BTAUTH, "balance": _url(base_url, balance_path)}
        )
    if x402:
        payments.append({"type": "x402"})
    doc["payments"] = payments
    errors = validate_service_doc(doc)
    if errors:
        raise ServiceDocError("; ".join(errors))
    return doc


# --------------------------------------------------------------------------- validator


def _is_url(v: Any) -> bool:
    if not isinstance(v, str) or not v:
        return False
    p = urlsplit(v)
    return p.scheme in ("https", "http") and bool(p.netloc)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate_service_doc(doc: Any) -> list[str]:
    """Problems with a document, as a reader following the guide would see them. An empty
    list means valid. Unknown fields and unknown service/payment types are allowed (readers
    skip them); a known type with a bad shape is an error."""
    errs: list[str] = []
    if not isinstance(doc, Mapping):
        return ["document must be a JSON object"]
    if not _is_int(doc.get("version")) or doc.get("version") != DOC_VERSION:
        errs.append(f"version must be the integer {DOC_VERSION}")
    for k in ("name", "description"):
        if k in doc and not isinstance(doc[k], str):
            errs.append(f"{k} must be a string")

    services = doc.get("services")
    if not isinstance(services, list):
        errs.append("services must be a list")
        services = []
    for i, s in enumerate(services):
        if not isinstance(s, Mapping) or not isinstance(s.get("type"), str) or not s["type"]:
            errs.append(f"services[{i}] must be an object with a string type")
            continue
        if s["type"] in ENDPOINT_TYPES and not _is_url(s.get("endpoint")):
            errs.append(f"services[{i}] ({s['type']}) needs an absolute http(s) endpoint")
        if s["type"] == "openapi" and "spec" in s and not _is_url(s["spec"]):
            errs.append(f"services[{i}].spec must be an absolute http(s) url")

    payments = doc.get("payments")
    if not isinstance(payments, list):
        errs.append("payments must be a list")
        payments = []
    has_gamma = False
    for i, p in enumerate(payments):
        if not isinstance(p, Mapping) or not isinstance(p.get("type"), str) or not p["type"]:
            errs.append(f"payments[{i}] must be an object with a string type")
            continue
        if "signature" in p and not isinstance(p["signature"], str):
            errs.append(f"payments[{i}].signature must be a string")
        if p["type"] == "gamma":
            has_gamma = True
            if not _is_url(p.get("balance")):
                errs.append(f"payments[{i}] (gamma) needs an absolute http(s) balance url")

    if "publishers" in doc or has_gamma:
        pubs = doc.get("publishers")
        if not isinstance(pubs, list) or not pubs:
            errs.append("publishers must be a non-empty list when a gamma payment is offered")
            pubs = pubs if isinstance(pubs, list) else []
        for i, pub in enumerate(pubs):
            if not isinstance(pub, Mapping):
                errs.append(f"publishers[{i}] must be an object")
                continue
            n = pub.get("netuid")
            if not _is_int(n) or n < 0 or n > 65535:
                errs.append(f"publishers[{i}].netuid must be an integer 0..65535")
            try:
                keys.ss58_decode(pub.get("hotkey"))  # type: ignore[arg-type]
            except keys.KeyError_:
                errs.append(f"publishers[{i}].hotkey must be an ss58 address")
    return errs


def lists_publisher(doc: Mapping[str, Any], netuid: int, hotkey: str) -> bool:
    """Whether a reader would accept a service published at (netuid, hotkey) pointing at
    this document: listed in ``publishers``, or ``publishers`` absent."""
    pubs = doc.get("publishers")
    if pubs is None:
        return True
    return any(
        isinstance(p, Mapping) and p.get("netuid") == netuid and p.get("hotkey") == hotkey
        for p in pubs
    )


def accepts_btauth_gamma(doc: Mapping[str, Any]) -> bool:
    """A ``gamma`` payment with ``"signature": "btauth/1"``: customers sign requests with
    the hotkey that spent, naming the service hotkey as the receiver."""
    pays: Sequence[Any] = doc.get("payments") or []
    return any(
        isinstance(p, Mapping) and p.get("type") == "gamma" and p.get("signature") == BTAUTH
        for p in pays
    )


__all__ = [
    "CORS_HEADERS",
    "DOC_VERSION",
    "SUGGESTED_PATH",
    "ServiceDocError",
    "accepts_btauth_gamma",
    "build_service_doc",
    "lists_publisher",
    "validate_service_doc",
]
