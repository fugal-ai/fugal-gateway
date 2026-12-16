"""The baked supplier list: the only suppliers a sealed gateway may send a request to.

``baked_suppliers.json`` sits beside this file and ships inside the image, so its bytes are
part of what the sealed gateway's attestation proves (docs/SEALED_GATEWAY_DESIGN.md 3, the
relay's ``upstreams.json`` principle). ``load()`` takes no argument and reads no
environment variable: no setting names another list. A different list is a different image.

With ``FUGAL_GATEWAY_SEALED=1`` (``cli.serve`` / ``cli.control``):

- every catalogue route names a supplier the list has (``check_catalog``);
- every supplier connection that is switched on is one the list has, its ``base_url``,
  ``price_source`` and ``balance_source`` hosts are the list's hosts for it, and its
  ``attestation`` is the list's rule for it; an entry the list lacks may stay in the file
  only switched off (``check_connections``);
- the built-in OpenRouter connection (the router's pinned call) must be on the list, since
  the gateway always builds it;
- miner supply may be on only if the list allows miners, and then only with real relay
  attestation and public relay addresses (``check_miners``): a miner's host is chosen by
  the miner, so for miners the rule is the attestation, not a host;
- each supplier's HTTP client refuses, before connecting, any host the list does not name
  for that supplier (``httpclient.restrict_supplier_egress``), so a typo or a later data
  change cannot send a request elsewhere.

Without the switch none of this runs and the gateway behaves exactly as before.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

SCHEMA = "fugal-gateway-baked-suppliers/1"
FILE = Path(__file__).with_name("baked_suppliers.json")
# The supplier rules the gateway itself can apply ("none" applies none), and the miners'.
SUPPLIER_ATTESTATIONS = ("none", "saygm-tdx")
MINER_ATTESTATIONS = ("fugal-relay-tdx",)
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class BakedListError(ValueError):
    """The baked list, or data checked against it, must not be used."""


@dataclass(frozen=True)
class BakedSupplier:
    supplier_id: str
    hosts: frozenset[str]
    attestation: str


@dataclass(frozen=True)
class BakedList:
    suppliers: Mapping[str, BakedSupplier]
    miners_allowed: bool
    miner_attestation: str

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(self.suppliers)

    def egress(self) -> dict[str, frozenset[str]]:
        """Supplier id -> the hosts its client may reach."""
        return {sid: s.hosts for sid, s in self.suppliers.items()}

    def statement(self) -> list[dict[str, Any]]:
        """What the list says, for the attestation document and the operator view."""
        out: list[dict[str, Any]] = [
            {"id": s.supplier_id, "hosts": sorted(s.hosts), "attestation": s.attestation}
            for s in sorted(self.suppliers.values(), key=lambda s: s.supplier_id)
        ]
        if self.miners_allowed:
            out.append({"id": "miners", "hosts": None, "attestation": self.miner_attestation})
        return out


def parse(doc: Any) -> BakedList:
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        raise BakedListError(f"the baked supplier list must be a {SCHEMA} document")
    extra = set(doc) - {"schema", "note", "suppliers", "miners"}
    if extra:
        raise BakedListError(f"the baked supplier list has unknown keys {sorted(extra)}")
    rows = doc.get("suppliers")
    if not isinstance(rows, list) or not rows:
        raise BakedListError("the baked supplier list names no supplier")
    out: dict[str, BakedSupplier] = {}
    seen_hosts: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"supplier_id", "hosts", "attestation", "note"}:
            raise BakedListError("a baked supplier takes supplier_id, hosts, attestation, note")
        sid = row.get("supplier_id")
        if not isinstance(sid, str) or not _ID.fullmatch(sid) or sid in out:
            raise BakedListError(f"bad or repeated baked supplier id {sid!r}")
        hosts = row.get("hosts")
        if not isinstance(hosts, list) or not hosts:
            raise BakedListError(f"baked supplier {sid}: hosts must be a non-empty list")
        for h in hosts:
            if not isinstance(h, str) or not _HOST.fullmatch(h):
                raise BakedListError(f"baked supplier {sid}: {h!r} is not a lower-case host name")
            if h in seen_hosts:
                raise BakedListError(f"host {h} is baked for {seen_hosts[h]} and {sid}")
            seen_hosts[h] = sid
        att = row.get("attestation")
        if att not in SUPPLIER_ATTESTATIONS:
            raise BakedListError(
                f"baked supplier {sid}: attestation must be one of {SUPPLIER_ATTESTATIONS}"
            )
        out[sid] = BakedSupplier(sid, frozenset(hosts), att)
    miners = doc.get("miners", {"allowed": False})
    if not isinstance(miners, dict) or set(miners) - {"allowed", "attestation", "note"}:
        raise BakedListError("miners takes allowed, attestation, note")
    allowed = miners.get("allowed")
    if not isinstance(allowed, bool):
        raise BakedListError("miners.allowed must be true or false")
    att = miners.get("attestation", MINER_ATTESTATIONS[0])
    if att not in MINER_ATTESTATIONS:
        raise BakedListError(f"miners.attestation must be one of {MINER_ATTESTATIONS}")
    return BakedList(out, allowed, att)


def load() -> BakedList:
    """The list shipped beside this module. No argument: nothing can point elsewhere."""
    try:
        return parse(json.loads(FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        if isinstance(e, BakedListError):
            raise
        raise BakedListError(
            f"the baked supplier list cannot be read ({type(e).__name__})"
        ) from None


def _host(url: Any) -> str | None:
    try:
        return httpx.URL(url).host.lower() if isinstance(url, str) else None
    except (httpx.InvalidURL, ValueError):
        return None


def check_connections(
    baked: BakedList, connections: Sequence[Mapping[str, Any]], *, builtin: Iterable[str] = ()
) -> None:
    """Refuse supplier connections the baked list does not allow (module docstring).
    ``builtin``: supplier ids the gateway builds whatever the file says (OpenRouter)."""
    for sid in builtin:
        if sid not in baked.suppliers:
            raise BakedListError(
                f"the gateway always builds the {sid} connection, and the baked supplier list "
                "does not name it"
            )
    for cfg in connections:
        sid = cfg.get("supplier_id")
        on = cfg.get("enabled", True) is not False
        entry = baked.suppliers.get(sid) if isinstance(sid, str) else None
        if entry is None:
            if on:
                raise BakedListError(
                    f"supplier {sid!r} is switched on in FUGAL_GATEWAY_SUPPLIERS but is not on "
                    "the baked supplier list (a new supplier is a new image)"
                )
            continue
        urls = {"base_url": cfg.get("base_url")}
        for name in ("price_source", "balance_source"):
            src = cfg.get(name)
            if isinstance(src, Mapping) and "url" in src:
                urls[name] = src.get("url")
        for name, url in urls.items():
            host = _host(url)
            if host not in entry.hosts:
                raise BakedListError(
                    f"supplier {sid}: {name} host {host!r} is not a baked host for it "
                    f"({', '.join(sorted(entry.hosts))})"
                )
        att = cfg.get("attestation", "none")
        if att != entry.attestation:
            raise BakedListError(
                f"supplier {sid}: attestation {att!r} differs from the baked list's "
                f"{entry.attestation!r}"
            )


def check_catalog(baked: BakedList, supplier_ids: Iterable[str], *, miner_id: str = "") -> None:
    """Refuse a catalogue whose routes name a supplier the baked list does not have. A
    built-in second connection (``contracts.types.CONNECTION_ACCOUNT``: ``openrouter-zdr``)
    counts as its account, whose hosts its client is held to."""
    from fugal_gateway.contracts.types import supplier_account

    allowed = set(baked.suppliers) | ({miner_id} if miner_id and baked.miners_allowed else set())
    stray = sorted({supplier_account(s) for s in supplier_ids} - allowed)
    if stray:
        raise BakedListError(
            "the catalogue has routes for suppliers not on the baked supplier list: "
            + ", ".join(stray)
        )


def check_miners(baked: BakedList, miners: Any) -> None:
    """Refuse miner supply the baked list does not allow, or without real attestation."""
    if miners is None or not getattr(miners, "enabled", False):
        return
    if not baked.miners_allowed:
        raise BakedListError("miner supply is on, and the baked supplier list does not allow it")
    if getattr(miners, "mock_attestation", False):
        raise BakedListError("FUGAL_GATEWAY_ATTESTATION=mock is refused in the sealed gateway")
    if getattr(miners, "allow_private", False):
        raise BakedListError(
            "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE=1 is refused in the sealed gateway"
        )


__all__ = [
    "BakedList",
    "BakedListError",
    "BakedSupplier",
    "check_catalog",
    "check_connections",
    "check_miners",
    "load",
    "parse",
]
