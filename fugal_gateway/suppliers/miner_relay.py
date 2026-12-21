"""Subnet miners as suppliers: requests sent through a miner's relay (supplier class ``miner``).

docs/CONTRACTS.md sections 3, 4 and 7. The control process's registry decides which relays
are genuine, healthy and eligible, and writes ``registry_snapshot.json``. This adapter
turns that file into ``SupplierRoute``s and serves them, so the selector and the stream
relay treat a miner like any other supplier.

Routes
------
``routes()`` re-reads the snapshot whenever the file changes (inode, mtime or size) and
re-checks its age on every call. A missing, malformed or stale file gives NO miner routes
and one logged error per change of state; old routes are never kept. One route per
eligible offer, built by ``SnapshotRoute.supplier_route``: ``miner_hotkey``, ``worker_id``,
cost source PRICED and the offer's price row (retail less the miner's discount), and
``upstream_class``: the class of the provider's entry in the approved upstream list
(``ProbePlan.class_for``; a provider not listed is a reseller), which decides the supply
tier the route needs. Only providers whose wire this adapter speaks are offered (see
"Wire"). Fields the relay forces for a provider (``force_body``) are merged into every
request sent through it.

A call
------
``stream()`` looks the route up in the CURRENT snapshot (a worker that has left it is not
called), then:

- connects to the worker's endpoint through ``PinnedTransport`` with the snapshot's SPKI
  hash. A different TLS key closes the connection before one byte (the node secret
  included) is written; it is a fault of that worker, and there is no unpinned path to
  fall back to. Under the pin, ``netcheck.CheckedAddressBackend`` resolves the relay's
  name at connect time, refuses it if ANY address is not public, and dials the checked
  address by number;
- sends the contract's headers: node key, provider, slot (round-robin over the worker's
  slots for that provider), request id, upstream model. No ``authorization`` header: the
  relay injects the miner's key;
- forwards the body in the upstream's wire shape (see "Wire") and parses the answer into
  the same deltas every other adapter yields: usage, tool-call fragments in the OpenAI
  streaming shape, the model echo, the finish reason.

Relay statuses (section 7): 401 (node key rejected), 421 (unknown slot) and 501 (missing
or unknown provider) are faults of the worker: every route of that worker gets a failure
mark in the health registry. 429 marks the worker's routes for that provider saturated,
with the relay's Retry-After. A TLS pin mismatch, a name that resolves to an internal
address, and an invalid receipt are worker faults too. Other failures (5xx, transport)
are not marked here; the caller marks the route as it does for any supplier. Every failure
before the first byte is a retryable ERROR with a masked message: another route may serve.
Nothing is retried inside the adapter.

Wire
----
A provider's wire and chat path come from the relay image's ``upstreams.json`` through
``ProbePlan`` (the same mapping the registry's capability checks use); a provider not
listed there is treated as OpenAI. Three wires are served:

- ``openai``: the shared base's Chat Completions body and readers (``suppliers/base.py``),
  unchanged since version 1.
- ``anthropic``: ``wire/outbound_anthropic.py`` builds a Messages body (model in the body)
  and reads Anthropic's events; the call carries ``anthropic-version``.
- ``gemini``: ``wire/outbound_gemini.py`` builds a ``generateContent`` body; the model is
  in the path (``/v1beta/models/<model>:generateContent``, or
  ``:streamGenerateContent?alt=sse`` for a stream) and in the upstream-model header, which
  the relay requires to be equal. A Gemini route whose upstream model is not a plain id
  the relay accepts in a path is left out of ``routes()`` with a warning.

Routes of any other wire are left out of ``routes()`` with a warning.

Cost
----
``cost()`` is exactly ``price_for_size(route.price, usage)`` (the long-context rates above
the row's threshold) with source PRICED: the miner's
earning, which ``billing.pricing.compute_charge`` recomputes and requires to match.

Receipts
--------
For a whole (non-streamed) JSON 200 reply the relay sends ``x-fugal-receipt`` (base64
ed25519 signature by the TD key) and ``x-fugal-receipt-payload`` (base64 of the exact
bytes signed: canonical JSON of ``request_id, provider, upstream_host, model_echo,
input_tokens, output_tokens, ts``; the relay's ``receipt.py``). A streamed reply has none.
The receipt is VALID when the signature verifies over the payload, the payload is canonical
JSON with exactly those fields, and its request id, provider, model echo and token counts
equal what this call sent and received. INVALID is a worker fault; ABSENT is not (receipts
are optional in v1, and a stream never has one). The key is the snapshot worker's
``td_pubkey`` (snapshot version 2: the key the relay's attestation bound), else the
``td_keys`` callable; with neither (a version 1 snapshot, or a record without a key) the
verdict is UNVERIFIABLE (not a fault). The gateway's handler always asks for a stream, so
buyer traffic carries no receipt today. The verdict is on ``call_result(request_id)`` and
is passed to ``on_call``.

The relay forwards only ``content-type``, ``accept``, ``anthropic-version``,
``anthropic-beta``, ``openai-beta`` and ``idempotency-key`` upstream, so this adapter sends
``content-type`` and ``accept`` besides the contract's headers, plus ``anthropic-version``
on the Anthropic wire.

The relay signs the upstream's OWN token fields. For Anthropic those exclude the cached
prompt (``input_tokens`` without cache reads and writes), so an Anthropic receipt is
compared with those raw counts (``AnthropicReader.receipt_usage``), not with the internal
usage, which counts the whole prompt.

Never logged, and never in an exception or delta: the node secret, the slot id, any
request or response body.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.money import Usage, price_for_size
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
    canonical_json,
)
from fugal_gateway.registry import supply_switch
from fugal_gateway.registry.attest import PinnedTransport, is_pin_mismatch
from fugal_gateway.registry.netcheck import (
    CheckedAddressBackend,
    Resolver,
    is_private_address_error,
)
from fugal_gateway.registry.probes import ProbePlan, ProviderWire
from fugal_gateway.registry.snapshot import (
    DEFAULT_MAX_AGE_S,
    DEFAULT_SUPPLIER_ID,
    MAX_FUTURE_SKEW_S,
    RegistrySnapshot,
    SnapshotError,
    SnapshotMalformed,
    SnapshotMissing,
    SnapshotRoute,
    SnapshotWorker,
    load_snapshot,
)
from fugal_gateway.stream.relay import model_matches
from fugal_gateway.suppliers.base import CancelCapability
from fugal_gateway.wire import outbound_anthropic, outbound_gemini

from . import relay_receipt as rr
from .base import (
    MASKED_STATUS,
    MSG_CANNOT_CARRY,
    MSG_INTERRUPTED,
    MSG_REJECTED_ON_ROUTE,
    MSG_UNAVAILABLE,
    MSG_UNREACHABLE,
    MSG_UNVERIFIED_END,
    USAGE_RECEIPT_REJECTED,
    OpenAICompatibleBase,
    ShapedReader,
    UnpricedError,
    _StreamState,
    error_delta,
    error_message,
    guarded,
    read_shaped,
    retry_after,
)
from .carry import (
    WIRE_PARAMS,
    cap_present,
    content_problems,
    deep_merge,
    pick_carry_problems,
    relay_extra_fields,
    relay_request_fields,
    temperature_problems,
)
from .rules import forces_zdr

log = logging.getLogger("fugal_gateway.suppliers")

SUPPORTED_WIRES = frozenset({"openai", "anthropic", "gemini"})
MAX_RECEIPT_CHARS = 8192
# The relay's second receipt header (fugal_subnet.inference.relay.contract): the signed
# bytes. Not in the frozen contracts module; see the M6 report.
H_RECEIPT_PAYLOAD = "x-fugal-receipt-payload"
# The receipt the relay signs (relay/clouds, 0980f2f): input_tokens is the whole billable
# input (Anthropic: input + cache creation + cache read; Gemini: prompt + tool-use prompt),
# and the two cache counts are reported beside it.
RECEIPT_FIELDS = frozenset(
    {
        "request_id",
        "provider",
        "upstream_host",
        "model_echo",
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "ts",
    }
)
# The receipt of the relay builds before 0980f2f (the testnet runs): no cache counts, and
# Anthropic input without the cached part. Never VALID; judged OUTDATED (not a fault).
OLD_RECEIPT_FIELDS = frozenset(
    {"request_id", "provider", "upstream_host", "model_echo", "input_tokens", "output_tokens", "ts"}
)

# Worker faults, by relay status (docs/CONTRACTS.md section 7).
F_NODE_KEY = "node_key_rejected"  # 401 with the relay's own refusal as the body
# 401 with any other body: the provider refused the miner's key, and the relay passed its
# status through unchanged. Still the worker's fault (its key), under its own name.
F_PROVIDER_KEY = "provider_key_rejected"
F_SLOT = "slot_unknown"  # 421
F_PROVIDER = "provider_missing"  # 501
F_TLS_PIN = "tls_key_mismatch"
F_PRIVATE_ADDRESS = "private_address"
F_RECEIPT = "receipt_invalid"
F_USAGE = "usage_over_bound"  # reported more tokens than the request could have used
F_OWN_KEY = "own_key_reply"  # OpenRouter: served with the account's own key, or unproven
F_LOGGING = "provider_logging_enabled"  # the provider account captures content
F_RELAY_CUT = "relay_cut"  # the relay cut a verdict route's stream and said so
F_ZERO_WITH_CONTENT = "zero_with_content"  # content with an explicit zero usage report
# Relay codes (the body's "error") that are faults of the worker.
_FAULT_CODES = {
    "own_key_reply_refused": F_OWN_KEY,
    "own_key_unverified": F_OWN_KEY,
    "provider_logging_enabled": F_LOGGING,
}
# Relay codes that say the ROUTE cannot serve this request (not the buyer's fault, not the
# worker's): the route is marked down and another route is tried.
_ROUTE_CODES = frozenset(
    {
        "provider_logging_unknown",
        "model_not_public",
        "model_not_offered",
        "reasoning_not_allowed",
        "forced_field",
        "checking_provider_logging",
        "token_endpoint_failed",
        "token_rate_limited",
    }
)
_FAULT_STATUS = {401: F_NODE_KEY, 421: F_SLOT, 501: F_PROVIDER}
_RELAY_STATUS = frozenset(_FAULT_STATUS) | {429}
# The relay's refusal body is {"error": "<code>"}; the one code a 401 of its own carries.
RELAY_BAD_NODE_KEY = "bad_node_key"
MAX_REFUSAL_BYTES = 4096
# Request fields that only steer caching (an OpenAI-style cache key; Anthropic's top-level
# automatic-caching switch): dropped on a relay route, never a reason to refuse it.
CACHE_ONLY_FIELDS = frozenset({"prompt_cache_key", "cache_control"})
# The longest a 429 parks one key slot (an upstream's Retry-After is advice, capped as the
# health registry caps it).
MAX_SLOT_PARK_S = 300.0


def logging_state(row: Mapping[str, Any] | None, model: str | None = None) -> str:
    """A provider's logging state from the relay's row (``{"state", "checked_at"[,
    "models"]}``), for one model when the row has per-model readings (Vertex). No row:
    ``not_verifiable`` (the relay reads no switch for that provider)."""
    if not isinstance(row, Mapping):
        return "not_verifiable"
    if model is not None:
        for m in row.get("models") or ():
            if isinstance(m, Mapping) and m.get("model") == model:
                state = m.get("state")
                return state if state in LOGGING_STATES else "unknown"
    state = row.get("state")
    return state if state in LOGGING_STATES else "unknown"


LOGGING_STATES = ("verified_off", "enabled", "unknown", "not_verifiable")


def relay_code(body: bytes) -> str | None:
    """The relay's own refusal code (``{"error": "<code>"}``), or None."""
    try:
        doc = json.loads(body[:MAX_REFUSAL_BYTES] or b"null")
    except ValueError:
        return None
    code = doc.get("error") if isinstance(doc, dict) else None
    return code if isinstance(code, str) else None


def fault_for(status: int, body: bytes) -> str | None:
    """The worker fault a refused call names, from the relay's status and body."""
    if status == 401:
        try:
            doc = json.loads(body[:MAX_REFUSAL_BYTES] or b"null")
        except ValueError:
            doc = None
        if isinstance(doc, dict) and doc.get("error") == RELAY_BAD_NODE_KEY:
            return F_NODE_KEY
        return F_PROVIDER_KEY
    return _FAULT_STATUS.get(status)


# Receipts version 2 modes (FUGAL_GATEWAY_MINER_RECEIPTS).
RECEIPTS_OFF = "off"
RECEIPTS_CHECK = "check"
RECEIPTS_REQUIRED = "required"
RECEIPT_MODES = (RECEIPTS_OFF, RECEIPTS_CHECK, RECEIPTS_REQUIRED)

# Snapshot states, for status() and the /health endpoint.
S_OK = "ok"
S_MISSING = "missing"
S_MALFORMED = "malformed"
S_STALE = "stale"
S_UNREADABLE = "unreadable"
S_OFF = "off"  # the operator's kill switch (registry/supply_switch.py)


class ReceiptVerdict(StrEnum):
    ABSENT = "absent"  # no receipt header; not a fault in v1
    VALID = "valid"
    INVALID = "invalid"  # a worker fault
    UNVERIFIABLE = "unverifiable"  # a receipt, but no TD key to check it against
    OUTDATED = "outdated"  # a genuine receipt of a relay build before the cache counts


class HealthMarks(Protocol):
    """The slice of ``selection.health.HealthRegistry`` this adapter writes."""

    def mark_failure(self, route_id: str) -> None: ...

    def mark_saturated(self, route_id: str, retry_after_s: float | None = None) -> None: ...


@dataclass
class RelayCall:
    """What one call through a relay came to. Holds no secret and no body."""

    request_id: str
    route_id: str
    worker_id: str
    hotkey: str
    provider: str
    status: int | None = None  # the relay's HTTP status; None if none arrived
    fault: str | None = None  # a worker fault (F_*), reported to health
    saturated: bool = False
    receipt: ReceiptVerdict = ReceiptVerdict.ABSENT
    model_echo: str | None = None
    usage: Usage | None = None
    completed: bool = False
    cut_reason: str | None = None  # the relay's fugal_relay_cut reason (verdict route)
    accounting: str | None = None  # an accounting anomaly (usage over its bound)
    # Receipts version 2 (relay 2.0.0): the billing epoch sent (``x-fugal-epoch``), the
    # verdict's reason (relay_receipt.*), and the verified receipt itself (its exact bytes
    # go into the epoch ledger's leaves). None when receipts are off.
    epoch_index: int | None = None
    receipt_v2: str | None = None
    receipt_v2_obj: Any = field(default=None, repr=False)
    # The key slot used (2026-12-13: a 429 parks only that slot). Memory only: never logged,
    # never in an exception or delta.
    slot: str | None = field(default=None, repr=False)


TransportFactory = Callable[[SnapshotWorker], httpx.AsyncBaseTransport]
OnCall = Callable[[RelayCall], None]


# --------------------------------------------------------------------------- receipts


def _b64(text: str) -> bytes:
    t = text.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(t + "=" * (-len(t) % 4), validate=True)


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def verify_receipt(
    signature: str | None,
    payload_b64: str | None,
    *,
    td_pubkey_hex: str | None,
    request_id: str,
    provider: str,
    sent_model: str,
    model_echo: str | None,
    usage: Usage | None,
    upstream_host: str | None = None,
    cache: tuple[int, int] | None = None,
) -> ReceiptVerdict:
    """Judge a relay receipt (format in the module docstring). Never raises.

    ``usage`` is the call's internal usage (whole input, the receipt's rule on every wire);
    ``cache`` the (creation, read) counts an Anthropic-wire upstream reported, compared
    when given; ``upstream_host`` the host the worker is bound to (its attested target, or
    the list's fixed host), compared when given."""
    if signature is None and payload_b64 is None:
        return ReceiptVerdict.ABSENT
    if signature is None or payload_b64 is None:
        return ReceiptVerdict.INVALID  # half a receipt
    if not td_pubkey_hex:
        return ReceiptVerdict.UNVERIFIABLE
    try:
        if len(signature) > MAX_RECEIPT_CHARS or len(payload_b64) > MAX_RECEIPT_CHARS:
            return ReceiptVerdict.INVALID
        payload, sig = _b64(payload_b64), _b64(signature)
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(td_pubkey_hex))
        key.verify(sig, payload)
        obj = json.loads(payload)
    except (ValueError, binascii.Error, InvalidSignature, TypeError, RecursionError):
        return ReceiptVerdict.INVALID
    if isinstance(obj, dict) and set(obj) == OLD_RECEIPT_FIELDS and canonical_json(obj) == payload:
        # A genuine receipt of a relay built before the cache counts: its Anthropic input
        # is not comparable with the whole-input rule, so it proves nothing either way.
        return ReceiptVerdict.OUTDATED
    if not isinstance(obj, dict) or set(obj) != RECEIPT_FIELDS:
        return ReceiptVerdict.INVALID
    if canonical_json(obj) != payload:
        return ReceiptVerdict.INVALID
    if obj["request_id"] != request_id or obj["provider"] != provider:
        return ReceiptVerdict.INVALID
    if not isinstance(obj["upstream_host"], str) or not _count(obj["ts"]):
        return ReceiptVerdict.INVALID
    if upstream_host is not None and obj["upstream_host"].lower() != upstream_host.lower():
        return ReceiptVerdict.INVALID  # not the host the worker is bound to
    echo = obj["model_echo"]
    if not isinstance(echo, str) or not echo:
        return ReceiptVerdict.INVALID
    if model_echo is not None and echo != model_echo:
        return ReceiptVerdict.INVALID  # not what this call received
    if not model_matches(sent_model, echo):
        return ReceiptVerdict.INVALID  # not the model this call asked for
    if not (_count(obj["input_tokens"]) and _count(obj["output_tokens"])):
        return ReceiptVerdict.INVALID
    for name in ("cache_creation_input_tokens", "cache_read_input_tokens"):
        if not _count(obj[name]):
            return ReceiptVerdict.INVALID
    if usage is not None and (
        obj["input_tokens"] != usage.input_tokens or obj["output_tokens"] != usage.output_tokens
    ):
        return ReceiptVerdict.INVALID
    if cache is not None and (
        obj["cache_creation_input_tokens"],
        obj["cache_read_input_tokens"],
    ) != tuple(cache):
        return ReceiptVerdict.INVALID
    if obj["cache_read_input_tokens"] + obj["cache_creation_input_tokens"] > obj["input_tokens"]:
        return ReceiptVerdict.INVALID  # the cache counts are parts of the input
    return ReceiptVerdict.VALID


# --------------------------------------------------------------------------- the wire


class _OpenAIWire(OpenAICompatibleBase):
    """The shared base's OpenAI body builder and stream readers, and nothing else: this
    object never sends a request and never reads a key (``key_env`` names a variable it
    never looks at)."""

    def __init__(self, extra_allowlist: Iterable[str]) -> None:
        super().__init__(
            supplier_id="miner-wire",
            cls=SupplierClass.MINER,
            base_url="https://relay.invalid",
            key_env="FUGAL_MINER_RELAY_HAS_NO_KEY",
            routes=(),
            cost_source=CostSource.PRICED,
            cost_key=None,
            stream_usage_option=True,
        )
        self.extra_allowlist = frozenset(extra_allowlist)

    def _extra_fields(self, route: SupplierRoute, req: UpstreamRequest) -> dict[str, Any]:
        # The allowlisted extras, and the buyer's generation parameters the OpenAI wire
        # carries (already checked by ``carry.relay_request_fields``).
        out = relay_extra_fields(req.extra, self.extra_allowlist)
        out.update({k: v for k, v in req.extra.items() if k in WIRE_PARAMS["openai"]})
        return out


# The readers for the Anthropic and Gemini wires are shared with the gateway-side native
# adapters (``base.read_shaped``).
_ShapedReader = ShapedReader
_read_shaped = read_shaped


# --------------------------------------------------------------------------- snapshot view


@dataclass(frozen=True)
class _View:
    snapshot: RegistrySnapshot
    routes: tuple[SupplierRoute, ...]
    by_route: Mapping[str, tuple[SnapshotWorker, SnapshotRoute]]
    worker_routes: Mapping[str, tuple[tuple[str, str], ...]]  # worker -> (route id, provider)
    # hotkey -> its ramp entry, for the hotkeys the snapshot names one for (registry/ramp.py)
    ramped: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass
class _SnapshotState:
    file_key: tuple[int, int, int] | None = None
    view: _View | None = None
    state: str = S_MISSING
    detail: str = ""
    reported: str | None = None  # the state last logged
    skipped_wires: set[str] = field(default_factory=set)


# --------------------------------------------------------------------------- the supplier


class MinerRelaySupplier:
    # Cancel on disconnect (review 5): NOT declared: a verdict route reads to its verdict,
    # and a relay reports usage only in the stream (section 7).
    cancel_capability = CancelCapability(source="cannot: the relay's usage is in-stream only")
    """``Supplier`` for subnet miners' relays.

    ``snapshot_path``: the registry snapshot the control process writes.
    ``health``: the serving process's ``HealthRegistry`` (worker faults and saturation are
    marked on it; None marks nothing).
    ``plan``: provider -> wire and path; build it with ``ProbePlan.from_upstreams`` from
    the relay image's ``upstreams.json``. Default: every provider is OpenAI at
    ``/v1/chat/completions``.
    ``resolver``/``allow_private_addresses``: the connect-time DNS check. Never allow
    private addresses outside tests and the offline rehearsal.
    ``transport_factory``: replaces the pinned, address-checked transport (tests only).
    ``td_keys``: worker id -> the TD's ed25519 public key (hex), for receipts; consulted
    only for a worker whose snapshot record names no key (the snapshot's key wins).
    ``on_call``: called with each finished ``RelayCall``.
    ``off_path``: the miner-supply kill switch file (``registry.supply_switch``); while it
    exists no miner route is served.
    """

    cls = SupplierClass.MINER

    def __init__(
        self,
        snapshot_path: str | os.PathLike[str],
        *,
        supplier_id: str = DEFAULT_SUPPLIER_ID,
        health: HealthMarks | None = None,
        plan: ProbePlan | None = None,
        resolver: Resolver | None = None,
        allow_private_addresses: bool = False,
        transport_factory: TransportFactory | None = None,
        clock: Callable[[], float] = time.time,
        max_age_s: int = DEFAULT_MAX_AGE_S,
        connect_timeout_s: float = 10.0,
        extra_allowlist: Iterable[str] = (),
        td_keys: Callable[[str], str | None] | None = None,
        on_call: OnCall | None = None,
        max_recent_calls: int = 4096,
        capabilities: Callable[[str], Mapping[str, Any] | None] | None = None,
        attested: bool = False,
        off_path: str | os.PathLike[str] | None = None,
        receipts: str = RECEIPTS_OFF,
    ) -> None:
        if receipts not in RECEIPT_MODES:
            raise ValueError(f"receipts must be one of {RECEIPT_MODES}")
        # Receipts version 2 (relay_receipt.py): "off" (before relay 2.0.0), "check" (judge
        # and record, bill as before) or "required" (go-live item 8: a missing or bad
        # receipt is unbilled and a worker fault, and the billed usage is the signed one).
        self.receipts = receipts
        self.supplier_id = supplier_id
        # The operator's kill switch (registry/supply_switch.py): while this file exists
        # no miner route is served, whatever the snapshot says.
        self.off_path = os.fspath(off_path) if off_path else ""
        # Whether the relays in the snapshot passed a REAL TEE attestation: every worker the
        # snapshot names is attested (only ACTIVE workers are written, and active needs a
        # fresh attestation), but under FUGAL_GATEWAY_ATTESTATION=mock (rehearsals) nothing
        # was checked. False marks no miner route ``attested`` (the Verified preset) or
        # ``zdr`` (a relay's logging report is believed only from an attested relay).
        self.attested = attested
        self.snapshot_path = os.fspath(snapshot_path)
        self.health = health
        self.plan = plan or ProbePlan()
        self.max_age_s = max_age_s
        self.connect_timeout_s = connect_timeout_s
        self._resolver = resolver
        self._allow_private = allow_private_addresses
        self._transport_factory = transport_factory
        self._clock = clock
        self._td_keys = td_keys
        self._on_call = on_call
        self._wire = _OpenAIWire(extra_allowlist)
        self._lock = threading.Lock()
        self._snap = _SnapshotState()
        self._clients: dict[tuple[str, str, str], httpx.AsyncClient] = {}
        self._retired: list[httpx.AsyncClient] = []
        self._slot_turn: dict[tuple[str, str], int] = {}
        # (worker, provider, slot) -> when a 429 on that key slot stops counting (2026-12-13:
        # one account's rate limit parks that slot, not the worker's other keys). Slot ids
        # are kept in memory only, never logged.
        self._slot_busy: dict[tuple[str, str, str], float] = {}
        self._recent: OrderedDict[str, RelayCall] = OrderedDict()
        self._max_recent = max_recent_calls
        # hotkey -> its relay calls in flight in this process, for the new-miner ramp's
        # concurrency cap (registry/ramp.py). Counts only; never logged with a hotkey.
        self._inflight: dict[str, int] = {}
        # product id -> the model's catalog capabilities (what it accepts at its maker).
        self._capabilities = capabilities
        if allow_private_addresses:
            log.warning("miner relay: private relay addresses ALLOWED (tests/rehearsal only)")

    def __repr__(self) -> str:
        return f"MinerRelaySupplier(supplier_id={self.supplier_id!r})"

    # ------------------------------------------------------------------ Supplier

    def routes(self) -> Sequence[SupplierRoute]:
        view = self._current()
        if view is None:
            return ()
        snap = view.snapshot
        if not (snap.lockers_open or snap.buyers_open):
            # The epoch's pool is full (the control process's reading, 2026-12-13): no
            # miner route until the next epoch, so no miner is paid below its price. With
            # the lockers' set-aside (tokenomics v8) the routes stay offered while EITHER
            # switch is open; ``Supplier.routes`` takes no payer (a frozen contract), so the
            # answer path drops them for a request whose payer's switch is closed
            # (``pool_switches``, ``handlers.answer.payer_switch_open``).
            return ()
        if not view.ramped:
            return view.routes
        # The new-miner ramp (2026-12-16, registry/ramp.py): a hotkey closed for the epoch,
        # or with as many calls in flight as its tier allows, offers no route now.
        with self._lock:
            capped = {h for h, r in view.ramped.items() if self._ramp_capped(h, r)}
        if not capped:
            return view.routes
        return tuple(r for r in view.routes if r.miner_hotkey not in capped)

    def offered_routes(self) -> Sequence[SupplierRoute]:
        """The routes this relay offers by price and switches, without the moment
        (2026-12-21, for ``/v1/prices`` ``allowance``): ``routes`` less nothing a request a
        second later could find different. A hotkey the new-miner ramp closed for the
        epoch stays out (it serves nothing until the next epoch); a hotkey only at its cap
        on calls in flight does not (a call ending frees it). The pool switches are left to
        the caller (``handlers.answer.drop_closed_miners`` applies the payer's own), so
        with both closed the routes are listed here and dropped there."""
        view = self._current()
        if view is None:
            return ()
        if not view.ramped:
            return view.routes
        closed = {h for h, r in view.ramped.items() if not r.get("open", True)}
        if not closed:
            return view.routes
        return tuple(r for r in view.routes if r.miner_hotkey not in closed)

    def pool_switches(self) -> tuple[bool, bool] | None:
        """The lockers' set-aside as the current snapshot gives it (tokenomics v8,
        2026-12-19): ``(lockers_open, buyers_open)``. A version 4 snapshot carries one gate:
        both are it. None with no usable snapshot (``routes`` then offers nothing)."""
        view = self._current()
        if view is None:
            return None
        return view.snapshot.lockers_open, view.snapshot.buyers_open

    def _ramp_capped(self, hotkey: str, ramp: Mapping[str, Any]) -> bool:
        """Whether a hotkey's ramp entry keeps its routes out right now (lock held)."""
        if not ramp.get("open", True):
            return True
        cap = ramp.get("max_concurrent")
        return cap is not None and self._inflight.get(hotkey, 0) >= int(cap)

    def ramp_status(self) -> dict[str, Any]:
        """For ``/health``: how many hotkeys the ramp names and how many it keeps out now.
        Counts only."""
        view = self._current()
        if view is None or not view.ramped:
            return {"hotkeys": 0, "capped_now": 0, "closed_for_epoch": 0}
        with self._lock:
            capped = sum(1 for h, r in view.ramped.items() if self._ramp_capped(h, r))
        return {
            "hotkeys": len(view.ramped),
            "capped_now": capped,
            "closed_for_epoch": sum(1 for r in view.ramped.values() if not r.get("open", True)),
        }

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        """The miner's earning, exactly as ``compute_charge`` recomputes it. A reported
        cost is ignored: no dollars change hands with a miner."""
        if route.price is None:
            raise UnpricedError(f"miner route {route.route_id} has no price row")
        return Cost(pico=price_for_size(route.price, usage), source=CostSource.PRICED)

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        return guarded(
            self._stream(route, req, request_id),
            supplier_id=self.supplier_id,
            route_id=route.route_id,
        )

    # ------------------------------------------------------------------ for the app

    def upstream_host(self, route: SupplierRoute) -> str | None:
        """The host the relay calls for this route: its provider's entry in the approved
        upstream list (what a parity record for a miner route signs). None when the route
        is not in the current snapshot or its provider is not on the list."""
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        if entry is None:
            return None
        return self._bound_host(entry[0], entry[1].provider)

    def _bound_host(self, worker: SnapshotWorker, provider: str) -> str | None:
        """A templated provider's host from the worker's attested target; a fixed-host
        provider's from the list."""
        if self.plan.wire_for(provider).templated:
            target = worker.targets.get(provider) or {}
            host = target.get("host")
            return str(host).lower() if host else None
        return self.plan.hosts.get(provider)

    def pick_carry_problems(
        self, route: SupplierRoute, request_fields: Mapping[str, Any], temperature: float | None
    ) -> list[str]:
        """The settings of a router entry's pinned request this route's relay path cannot
        carry unchanged (``suppliers/carry.py``); empty when it carries all of them."""
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        if entry is None:
            return ["the route (not in the current snapshot)"]
        provider = entry[1].provider
        wire = self.plan.wire_for(provider)
        return pick_carry_problems(
            wire=wire.wire,
            provider=provider,
            request_fields=request_fields,
            temperature=temperature,
            extra_allowlist=self._wire.extra_allowlist,
            reasoning_allowed=wire.reasoning,
            force_body=wire.force_body,
            force_siblings=wire.force_siblings,
            capabilities=self._model_capabilities(provider, route.product_id),
        )

    def _model_capabilities(self, provider: str, product_id: str) -> Mapping[str, Any] | None:
        """The model's catalog capabilities when the relay calls its maker (or a cloud
        running it under the maker's rules); None through an aggregator or a reseller,
        whose own rules the catalog does not describe."""
        if self._capabilities is None:
            return None
        if self.plan.class_for(provider) not in (SupplierClass.MAKER, SupplierClass.CLOUD):
            return None
        try:
            return self._capabilities(product_id)
        except Exception:  # a catalog that cannot say: no constraint
            return None

    def call_result(self, request_id: str) -> RelayCall | None:
        """The finished call for this request id (the most recent few thousand are kept)."""
        with self._lock:
            return self._recent.get(request_id)

    def status(self) -> dict[str, Any]:
        """For ``/health``: the snapshot's state and size. No endpoints, keys or secrets."""
        view = self._current()
        with self._lock:
            st = self._snap
            out: dict[str, Any] = {"snapshot": st.state, "detail": st.detail}
        if view is not None:
            states: dict[str, int] = dict.fromkeys(LOGGING_STATES, 0)
            for w in view.snapshot.workers:
                for provider in w.providers:
                    states[logging_state(w.logging.get(provider))] += 1
            out.update(
                written_at=view.snapshot.written_at,
                age_s=int(self._clock()) - view.snapshot.written_at,
                workers=len(view.snapshot.workers),
                routes=len(view.routes),
                # Worker providers by their provider-side logging state (counts only).
                logging=states,
            )
            if view.ramped:
                out["ramp"] = self.ramp_status()
        else:
            out.update(workers=0, routes=0)
        return out

    async def aclose(self) -> None:
        with self._lock:
            clients = list(self._clients.values()) + self._retired
            self._clients, self._retired = {}, []
        for c in clients:
            await c.aclose()

    # ------------------------------------------------------------------ snapshot

    def _current(self) -> _View | None:
        """The snapshot as it is now, or None (logged) when it must not be served."""
        with self._lock:
            st = self._snap
            now = int(self._clock())
            if self.off_path and supply_switch.is_off(self.off_path):
                self._set_state(S_OFF, "miner supply is switched off by the operator")
                return None
            try:
                s = os.stat(self.snapshot_path)
                key = (s.st_ino, s.st_mtime_ns, s.st_size)
            except FileNotFoundError:
                key = None
                st.file_key, st.view = None, None
                self._set_state(S_MISSING, "there is no registry snapshot")
            except OSError as e:
                key = None
                st.file_key, st.view = None, None
                self._set_state(S_UNREADABLE, type(e).__name__)
            if key is not None and key != st.file_key:
                st.file_key, st.view = key, None
                try:
                    snapshot = load_snapshot(self.snapshot_path, now=now, max_age_s=self.max_age_s)
                except SnapshotMissing as e:
                    st.file_key = None  # gone between stat and read: look again next time
                    self._set_state(S_MISSING, str(e))
                except SnapshotMalformed as e:
                    self._set_state(S_MALFORMED, str(e))
                except SnapshotError as e:  # stale, or dated in the future
                    self._set_state(S_STALE, str(e))
                else:
                    st.view = self._build(snapshot)
            view = st.view
            if view is None:
                return None
            age = now - view.snapshot.written_at
            if age > self.max_age_s or age < -MAX_FUTURE_SKEW_S:
                self._set_state(S_STALE, f"the snapshot is {age} s old; limit {self.max_age_s} s")
                return None
            self._set_state(S_OK, "")
            return view

    def _set_state(self, state: str, detail: str) -> None:
        st = self._snap
        st.state, st.detail = state, detail
        if st.reported == state:
            return
        st.reported = state
        if state == S_OK:
            log.info("miner relay: registry snapshot usable; serving miner routes")
        else:
            # The loader's messages carry paths and rules, never a secret or a value.
            log.error("miner relay: registry snapshot %s (%s); NO miner routes", state, detail)

    def _build(self, snapshot: RegistrySnapshot) -> _View:
        st = self._snap
        routes: list[SupplierRoute] = []
        by_route: dict[str, tuple[SnapshotWorker, SnapshotRoute]] = {}
        worker_routes: dict[str, tuple[tuple[str, str], ...]] = {}
        for w in snapshot.workers:
            mine: list[tuple[str, str]] = []
            for r in w.routes:
                mine.append((r.route_id, r.provider))
                wire = self.plan.wire_for(r.provider).wire
                if wire not in SUPPORTED_WIRES:
                    if r.provider not in st.skipped_wires:
                        st.skipped_wires.add(r.provider)
                        log.warning(
                            "miner relay: provider %s speaks the %s wire, which this adapter "
                            "does not serve yet; its routes are left out",
                            r.provider,
                            wire,
                        )
                    continue
                if wire == "gemini" and outbound_gemini.call_model(r.upstream_model) is None:
                    if r.route_id not in st.skipped_wires:
                        st.skipped_wires.add(r.route_id)
                        log.warning(
                            "miner relay: route %s names a Gemini model the relay cannot "
                            "accept in a path; left out",
                            r.route_id,
                        )
                    continue
                why = self._left_out(w, r)
                if why is not None:
                    if r.route_id not in st.skipped_wires:
                        st.skipped_wires.add(r.route_id)
                        log.warning("miner relay: route %s left out: %s", r.route_id, why)
                    continue
                # The route's tier follows the class of the upstream the relay calls for
                # this provider (the approved upstream list); unknown is a reseller.
                routes.append(
                    dataclasses.replace(
                        r.supplier_route(w, self.supplier_id, self.plan.class_for(r.provider)),
                        attested=self.attested,
                        zdr=self.attested and self._zero_retention(w, r),
                    )
                )
                by_route[r.route_id] = (w, r)
            worker_routes[w.worker_id] = tuple(mine)
        live = {(w.worker_id, w.endpoint, w.tls_spki_sha256) for w in snapshot.workers}
        for k in [k for k in self._clients if k not in live]:
            self._retired.append(self._clients.pop(k))
        log.info(
            "miner relay: snapshot loaded: %d workers, %d routes",
            len(snapshot.workers),
            len(routes),
        )
        ramped = {w.hotkey: w.ramp for w in snapshot.workers if w.ramp is not None}
        return _View(snapshot, tuple(routes), by_route, worker_routes, ramped)

    def _left_out(self, w: SnapshotWorker, r: SnapshotRoute) -> str | None:
        """Why a snapshot route must not be offered, or None.

        - its model id has a shape the provider documents as a customer's own model
          (``refuse_model_prefixes`` / ``_substrings``: ``ft:``, ARNs, ``deploy_id:``);
        - a templated provider (Vertex) whose worker has no attested target, or whose
          target does not list the model (the relay serves the pushed models only);
        - the provider account captures content (``logging`` ``enabled``, for the provider
          or that model): a fault that removes the route.
        """
        wire = self.plan.wire_for(r.provider)
        if wire.refuses_model(r.upstream_model):
            return "the model id is a customer's own model shape at this provider"
        target = w.targets.get(r.provider)
        if wire.templated:
            if not target or not target.get("host"):
                return "a templated provider without an attested target"
            if target.get("models") and r.upstream_model not in target["models"]:
                return "the model is not among the worker's attested models"
        if logging_state(w.logging.get(r.provider), r.upstream_model) == "enabled":
            return "the provider account captures content (logging enabled)"
        return None

    def _zero_retention(self, w: SnapshotWorker, r: SnapshotRoute) -> bool:
        """Whether nobody behind this (attested) relay keeps the request: the relay reports
        the provider's logging ``verified_off`` for the route's model, or the approved
        upstream list forces a zero-retention flag on every call to that provider
        (``rules.forces_zdr``, e.g. Engy's ``provider: {"zdr": true}``)."""
        if logging_state(w.logging.get(r.provider), r.upstream_model) == "verified_off":
            return True
        return forces_zdr(self.plan.wire_for(r.provider).force_body)

    def upstream_provider(self, route: SupplierRoute) -> str | None:
        """The relay provider id behind a route (``openai``, ``engy``, ...), or None when
        the route is not in the current snapshot. Public data (a company), never a key."""
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        return entry[1].provider if entry is not None else None

    def logging_for(self, route: SupplierRoute) -> str:
        """The provider-side logging state behind a route (``verified_off``, ``enabled``,
        ``unknown``, ``not_verifiable``); ``not_verifiable`` when the relay reported none."""
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        if entry is None:
            return "unknown"
        worker, sroute = entry
        return logging_state(worker.logging.get(sroute.provider), sroute.upstream_model)

    # ------------------------------------------------------------------ connections

    def _client_for(self, worker: SnapshotWorker) -> httpx.AsyncClient:
        key = (worker.worker_id, worker.endpoint, worker.tls_spki_sha256)
        with self._lock:
            client = self._clients.get(key)
            if client is None:
                if self._transport_factory is not None:
                    transport = self._transport_factory(worker)
                else:
                    backend = CheckedAddressBackend(
                        resolver=self._resolver, allow_private=self._allow_private
                    )
                    transport = PinnedTransport(worker.tls_spki_sha256, network_backend=backend)
                client = httpx.AsyncClient(
                    transport=transport, timeout=None, trust_env=False, follow_redirects=False
                )
                self._clients[key] = client
            return client

    async def _close_retired(self) -> None:
        with self._lock:
            retired, self._retired = self._retired, []
        for c in retired:
            try:
                await c.aclose()
            except Exception as e:  # noqa: BLE001 - closing an old pool must not fail a call
                log.debug("miner relay: closing a retired client failed: %s", type(e).__name__)

    def _next_slot(
        self, worker_id: str, provider: str, slots: Sequence[str], key: str | None = None
    ) -> str:
        """The key slot a call goes to (2026-12-13). A conversation (``key``) goes to the
        same slot every turn, where its prompt cache is: the slot its key hashes to, or,
        while that one is rate limited, the next free one after it. Without a key, round
        robin. Slots parked by a 429 are skipped while any slot is free."""
        now = self._clock()
        with self._lock:
            free = [
                i
                for i, s in enumerate(slots)
                if self._slot_busy.get((worker_id, provider, s), 0.0) <= now
            ]
            if not free:
                free = list(range(len(slots)))
            if key is not None:
                start = int(hashlib.sha256(key.encode()).hexdigest()[:16], 16) % len(slots)
                order = [(start + n) % len(slots) for n in range(len(slots))]
                return slots[next(i for i in order if i in free)]
            k = (worker_id, provider)
            turn = self._slot_turn.get(k, 0)
            self._slot_turn[k] = turn + 1
            return slots[free[turn % len(free)]]

    def _park_slot(
        self, worker_id: str, provider: str, slot: str, slots: Sequence[str], wait_s: float | None
    ) -> bool:
        """Parks one key slot after a 429; True when every slot of that provider is now
        parked (the worker's routes for it are then saturated as a whole)."""
        now = self._clock()
        wait = MAX_SLOT_PARK_S if wait_s is None else max(1.0, min(float(wait_s), MAX_SLOT_PARK_S))
        with self._lock:
            self._slot_busy[(worker_id, provider, slot)] = now + wait
            if len(self._slot_busy) > 65536:  # bounded: drop what has expired
                self._slot_busy = {k: t for k, t in self._slot_busy.items() if t > now}
            return all(self._slot_busy.get((worker_id, provider, s), 0.0) > now for s in slots)

    # ------------------------------------------------------------------ health

    def _worker_fault(self, view: _View, call: RelayCall, fault: str) -> None:
        call.fault = fault
        log.warning(
            "miner relay: worker %s fault %s (route %s, request %s)",
            call.worker_id,
            fault,
            call.route_id,
            call.request_id,
        )
        if self.health is None:
            return
        for route_id, _provider in view.worker_routes.get(call.worker_id, ()):
            self.health.mark_failure(route_id)

    def _worker_down(self, view: _View, call: RelayCall) -> None:
        """The relay did not take the connection: every route of the worker leaves
        selection in this process at once (its circuit opens), not after the registry's
        failed health checks. Not a worker fault: a relay can be restarted, and the
        circuit half-opens after its cooldown to try again."""
        log.warning(
            "miner relay: worker %s unreachable; its routes are out of selection for now "
            "(request %s)",
            call.worker_id,
            call.request_id,
        )
        if self.health is None:
            return
        down = getattr(self.health, "mark_down", None) or self.health.mark_failure
        for route_id, _provider in view.worker_routes.get(call.worker_id, ()):
            down(route_id)

    def accounting_anomaly(self, route_id: str, request_id: str, kind: str) -> None:
        """A relay reported usage over its bound (billed at the bound by the caller). An
        accounting anomaly, not a transport failure: recorded on the call, and NO circuit
        mark, so the worker's routes stay in selection. Repeated ones count toward the
        worker's suspension in the control process (``RegistryStore.record_accounting``),
        from the journal's anomaly rows."""
        with self._lock:
            call = self._recent.get(request_id)
        if call is not None:
            call.accounting = kind
        log.warning(
            "miner relay: route %s request %s accounting anomaly %s", route_id, request_id, kind
        )

    def usage_fault(self, route_id: str, request_id: str, fault: str = F_USAGE) -> None:
        """The relay reported more usage than the request could have used (input above the
        gateway's prompt estimate, or output above the ``max_tokens`` sent): a fault of
        the worker behind ``route_id``. Every route of that worker gets a failure mark;
        the call (if still kept) records the fault. The billed usage was capped by the
        caller (``handlers.run``)."""
        view = self._current()
        with self._lock:
            call = self._recent.get(request_id)
        worker_id = call.worker_id if call is not None else None
        if view is None:
            log.warning("miner relay: usage fault on route %s with no snapshot", route_id)
            if call is not None:
                call.fault = fault
            if self.health is not None:
                self.health.mark_failure(route_id)
            return
        if worker_id is None:
            for wid, routes in view.worker_routes.items():
                if any(r == route_id for r, _p in routes):
                    worker_id = wid
                    break
        if worker_id is None:
            log.warning("miner relay: usage fault on unknown route %s", route_id)
            if self.health is not None:
                self.health.mark_failure(route_id)
            return
        if call is None:
            call = RelayCall(
                request_id=request_id,
                route_id=route_id,
                worker_id=worker_id,
                hotkey="",
                provider="",
            )
        self._worker_fault(view, call, fault)

    def relay_cut_fault(self, route_id: str, request_id: str) -> None:
        """The worker's relay cut a verdict route's stream and said so (its
        ``fugal_relay_cut`` event): the worker's fault, like a usage report over its bound
        (the serving side's circuit; the control process counts it toward suspension from
        the journal row)."""
        self.usage_fault(route_id, request_id, F_RELAY_CUT)

    def zero_report_fault(self, route_id: str, request_id: str) -> None:
        """The worker's relay delivered content while its usage frame reported, explicitly
        and with a zero cost, that nothing was used: the worker's fault (the serving side's
        circuit; the control process counts it toward suspension from the journal row,
        policy ``supplier_zero_with_content``)."""
        self.usage_fault(route_id, request_id, F_ZERO_WITH_CONTENT)

    def verdict_route(self, route: SupplierRoute) -> bool:
        """Whether the route's upstream is one the relay holds the stream's end back for
        until its own-key verdict (``refuse_own_key_replies`` in the relay list)."""
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        return entry is not None and self.plan.wire_for(entry[1].provider).own_key_check

    def _saturated(self, view: _View, call: RelayCall, wait_s: float | None) -> None:
        worker = next((w for w in view.snapshot.workers if w.worker_id == call.worker_id), None)
        slots = None if worker is None else worker.providers.get(call.provider)
        if call.slot is not None and slots and len(slots) > 1:
            if not self._park_slot(call.worker_id, call.provider, call.slot, slots, wait_s):
                # Another key slot of this worker is free: only this account is busy, the
                # worker stays in selection (the next call goes to a free slot).
                log.info(
                    "miner relay: worker %s provider %s: one key slot rate limited (request %s)",
                    call.worker_id,
                    call.provider,
                    call.request_id,
                )
                return
        call.saturated = True
        log.info(
            "miner relay: worker %s provider %s saturated (request %s)",
            call.worker_id,
            call.provider,
            call.request_id,
        )
        if self.health is None:
            return
        for route_id, provider in view.worker_routes.get(call.worker_id, ()):
            if provider == call.provider:
                self.health.mark_saturated(route_id, wait_s)

    def _finish(self, call: RelayCall) -> None:
        with self._lock:
            self._recent[call.request_id] = call
            self._recent.move_to_end(call.request_id)
            while len(self._recent) > self._max_recent:
                self._recent.popitem(last=False)
        if self._on_call is not None:
            try:
                self._on_call(call)
            except Exception as e:  # noqa: BLE001
                log.error("miner relay: on_call failed: %s", type(e).__name__)

    def _td_key(self, worker: SnapshotWorker) -> str | None:
        key = worker.td_pubkey or None
        if key is None and self._td_keys is not None:
            try:
                key = self._td_keys(worker.worker_id)
            except Exception as e:  # noqa: BLE001
                log.error("miner relay: td_keys lookup failed: %s", type(e).__name__)
                key = None
        return key

    # ------------------------------------------------------------------ the call

    async def _stream(
        self, route: SupplierRoute, req: UpstreamRequest, request_id: str
    ) -> AsyncIterator[Delta]:
        await self._close_retired()
        view = self._current()
        entry = view.by_route.get(route.route_id) if view is not None else None
        if view is None or entry is None or entry[0].worker_id != route.worker_id:
            log.info(
                "miner relay: route %s is not in the current snapshot (request %s)",
                route.route_id,
                request_id,
            )
            yield error_delta(MSG_UNAVAILABLE, retryable=True)
            return
        worker, sroute = entry
        if route.zdr and not (self.attested and self._zero_retention(worker, sroute)):
            # Selected as zero-retention, but the current snapshot no longer says so (the
            # relay now reports the provider's logging unknown or not verifiable): never
            # send a zdr request there; another route may serve it.
            log.warning(
                "miner relay: route %s is no longer zero-retention; not called (request %s)",
                route.route_id,
                request_id,
            )
            yield error_delta(MSG_UNAVAILABLE, retryable=True)
            return
        call = RelayCall(
            request_id=request_id,
            route_id=route.route_id,
            worker_id=worker.worker_id,
            hotkey=worker.hotkey,
            provider=sroute.provider,
        )
        finished = False
        with self._lock:
            self._inflight[worker.hotkey] = self._inflight.get(worker.hotkey, 0) + 1
        try:
            async for d in self._call(view, worker, sroute, route, req, call):
                if d.kind in (DeltaKind.DONE, DeltaKind.ERROR) and not finished:
                    # The call is over at its terminal delta: kept for ``call_result`` and the
                    # run's verdicts on it (``accounting_anomaly``, ``usage_fault``) BEFORE the
                    # consumer gets it, because the relay accounts a complete answer before it
                    # reads the stream's rest (review 7, findings 3 and 4).
                    finished = True
                    self._finish(call)
                yield d
        finally:
            with self._lock:
                left = self._inflight.get(worker.hotkey, 0) - 1
                if left > 0:
                    self._inflight[worker.hotkey] = left
                else:
                    self._inflight.pop(worker.hotkey, None)
            if not finished:
                self._finish(call)

    async def _call(
        self,
        view: _View,
        worker: SnapshotWorker,
        sroute: SnapshotRoute,
        route: SupplierRoute,
        req: UpstreamRequest,
        call: RelayCall,
    ) -> AsyncIterator[Delta]:
        wire = self.plan.wire_for(sroute.provider)
        shaped = self._shape(
            wire,
            route,
            req,
            call.request_id,
            provider=sroute.provider,
            target=worker.targets.get(sroute.provider),
        )
        if shaped is None:  # it cannot be called with these settings: another route is tried
            yield error_delta(MSG_CANNOT_CARRY, retryable=True)
            return
        body, path, header_model, extra_headers, shaped_reader = shaped
        epoch_headers: dict[str, str] = {}
        if self.receipts != RECEIPTS_OFF:
            epoch = view.snapshot.epoch_index
            if epoch is None and self.receipts == RECEIPTS_REQUIRED:
                # No billing epoch to stamp: the receipt could back nothing, so the answer
                # would be unbilled. Another route may serve.
                log.warning(
                    "miner relay: the snapshot names no billing epoch; route %s not called "
                    "(request %s)",
                    route.route_id,
                    call.request_id,
                )
                yield error_delta(MSG_UNAVAILABLE, retryable=True)
                return
            if epoch is not None:
                call.epoch_index = epoch
                epoch_headers[rr.H_EPOCH] = str(epoch)
        slot = self._next_slot(
            worker.worker_id, sroute.provider, worker.providers[sroute.provider], req.affinity_key
        )
        call.slot = slot
        headers = {
            "content-type": "application/json",
            "accept": "text/event-stream" if req.stream else "application/json",
            **extra_headers,
            contract.H_NODE_KEY: worker.node_secret.reveal(),
            contract.H_PROVIDER: sroute.provider,
            contract.H_SLOT: slot,
            contract.H_REQUEST_ID: call.request_id,
            contract.H_UPSTREAM_MODEL: header_model,
            **epoch_headers,
        }
        del slot
        url = worker.endpoint + path
        timeout = httpx.Timeout(req.timeout_s, connect=min(self.connect_timeout_s, req.timeout_s))
        client = self._client_for(worker)
        st = _StreamState()
        try:
            async with client.stream(
                "POST", url, content=body, headers=headers, timeout=timeout
            ) as resp:
                headers.clear()  # the node secret is not kept a moment longer than needed
                call.status = resp.status_code
                if resp.status_code != 200:
                    refusal = b""
                    if resp.status_code in (400, 401, 403, 502, 503):  # read the relay's code
                        async for part in resp.aiter_bytes():
                            refusal += part
                            if len(refusal) >= MAX_REFUSAL_BYTES:
                                break
                    yield self._refused(view, call, resp, refusal)
                    return
                st.accepted = True
                # From the relay's list: the upstream whose stream end the relay holds back
                # until its own-key verdict (``refuse_own_key_replies``, OpenRouter today).
                st.require_end = self.plan.wire_for(call.provider).own_key_check
                receipt = (
                    resp.headers.get(contract.H_RECEIPT),
                    resp.headers.get(H_RECEIPT_PAYLOAD),
                )
                # Receipts version 2: the readers see the body without the relay's receipt
                # event, and the tap hashes what they see (relay_receipt.ReceiptTap).
                tap = rr.ReceiptTap(resp, sse=req.stream) if self.receipts != RECEIPTS_OFF else None
                source: Any = tap if tap is not None else resp
                if shaped_reader is None:
                    reader = self._wire._read_sse if req.stream else self._wire._read_json
                    deltas = reader(source, route, st)
                else:
                    deltas = _read_shaped(source, shaped_reader, req.stream)
                async for d in deltas:
                    if d.model_echo and call.model_echo is None:
                        call.model_echo = d.model_echo
                    if d.kind is DeltaKind.USAGE and d.usage is not None:
                        call.usage = d.usage
                    if d.kind is DeltaKind.DONE:
                        # Judge the receipt BEFORE the terminal delta: a consumer stops
                        # reading at DONE, and nothing after this yield would run.
                        call.completed = True
                        cache_fn = getattr(shaped_reader, "receipt_cache", None)
                        cache = cache_fn() if callable(cache_fn) else None
                        if tap is None:
                            self._judge_receipt(view, worker, route, call, receipt, cache)
                        else:
                            # The receipt comes after the answer's last byte: read to the
                            # body's end, judge, then bill the signed usage (or nothing).
                            for extra in await self._judge_receipt_v2(
                                view, worker, route, call, tap, receipt, header_model, req.stream
                            ):
                                yield extra
                    if d.kind is DeltaKind.ERROR and st.relay_cut_reason is not None:
                        call.cut_reason = st.relay_cut_reason
                        log.warning(
                            "miner relay: worker %s cut request %s (%s)",
                            call.worker_id,
                            call.request_id,
                            st.relay_cut_reason,
                        )
                    st.yielded = True
                    yield d
                    if d.kind in (DeltaKind.DONE, DeltaKind.ERROR):
                        return
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            headers.clear()
            if is_pin_mismatch(exc):
                self._worker_fault(view, call, F_TLS_PIN)
                yield error_delta(MSG_UNAVAILABLE, retryable=True)
                return
            if is_private_address_error(exc):
                self._worker_fault(view, call, F_PRIVATE_ADDRESS)
                yield error_delta(MSG_UNAVAILABLE, retryable=True)
                return
            log.info(
                "miner relay: worker %s route %s request %s: transport failure %s",
                call.worker_id,
                call.route_id,
                call.request_id,
                type(exc).__name__,
            )
            if not st.accepted and isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                self._worker_down(view, call)
            if st.accepted:
                # Broke off (or the gateway's own read timed out) after acceptance: on a
                # route that ends with the relay's verdict it was never verified, so it is
                # not paid; never the worker's fault (it may be ours or the network's).
                text = MSG_UNVERIFIED_END if st.require_end else MSG_INTERRUPTED
                yield error_delta(text, retryable=not st.yielded)
            else:
                yield error_delta(MSG_UNREACHABLE, retryable=True)
            return

    def _shape(
        self,
        wire: ProviderWire,
        route: SupplierRoute,
        req: UpstreamRequest,
        request_id: str,
        *,
        provider: str = "",
        target: Mapping[str, Any] | None = None,
    ) -> tuple[bytes, str, str, dict[str, str], _ShapedReader | None] | None:
        """(body, path, upstream-model header, extra headers, reader) for this provider's
        wire; reader None means the shared OpenAI readers. None if it cannot be called.

        One builder for every relay request (router picks and named models, and what the
        parity tool's checks compute): the model is the route's ``upstream_model`` (the
        gateway's catalog id for that provider; neither the buyer nor the miner's offer can
        change it), the reasoning setting is translated to the provider's own field
        (``carry.relay_request_fields``), the forced fields and their siblings follow the
        relay's rule, and a body without an output cap is refused here, before any call."""
        model = route.upstream_model
        if wire.refuses_model(model):
            log.error("miner relay: route %s names a refused model shape", route.route_id)
            return None
        # Fields that only say WHAT TO CACHE never change what is generated (2026-12-13,
        # owner plan M3): a relay route drops them instead of refusing the request, which
        # had shut every agent session out of miner supply. The conversation stays on one
        # upstream account by its key slot (``_next_slot``), where its cache is.
        extra = {k: v for k, v in req.extra.items() if k not in CACHE_ONLY_FIELDS}
        passed, native, problems = relay_request_fields(
            extra,
            wire=wire.wire,
            provider=provider,
            reasoning_allowed=wire.reasoning,
            extra_allowlist=self._wire.extra_allowlist,
            force_body=wire.force_body,
            force_siblings=wire.force_siblings,
            capabilities=self._model_capabilities(provider, route.product_id),
            has_tools=bool(req.tools),
        )
        problems += content_problems(wire.wire, req.messages)
        problems += temperature_problems(wire.wire, req.temperature)
        if problems:
            log.error(
                "miner relay: route %s cannot carry %s; not called",
                route.route_id,
                ", ".join(problems),
            )
            return None
        # Prompt-cache markers are never carried through a relay, on ANY request (2026-12-20,
        # owner decision, tokenomics v8 follow-up): a named model's (its mode is "keep" or
        # "strip") and a router pick's alike. A pick's request has no mode (None: "sent as
        # built", suppliers/caching.py), and one with tools carries the buyer's messages and
        # tool definitions verbatim, markers included, so the mode is forced to "strip"
        # here. A marker only says what to cache; nothing generated changes. So a miner's
        # provider is never asked for a cache write: on a maker that caches only by marker,
        # a write the relay reports is one nobody asked for (billing/pricing.py,
        # registry/offers.py).
        from fugal_gateway.suppliers.caching import STRIP, for_adapter

        sub = for_adapter(dataclasses.replace(req, extra=passed, cache_control=STRIP), False)
        try:
            if wire.wire == outbound_anthropic.WIRE:
                body = outbound_anthropic.messages_body(model, sub)
                headers = outbound_anthropic.request_headers()
                if wire.templated:
                    # Claude on Vertex: the model is in the path, the version in the body.
                    del body["model"]
                    headers = {}
                    path = wire.call_path(model, req.stream, target)
                else:
                    path = wire.chat_path
                # message_stop is required only where the relay holds the end back until
                # its verdict (none on this wire today); otherwise the previous rule.
                reader: _ShapedReader | None = outbound_anthropic.AnthropicReader(
                    require_stop=wire.own_key_check
                )
                header_model = model
            elif wire.wire == outbound_gemini.WIRE:
                call = outbound_gemini.call_model(model)
                if call is None:
                    return None
                body = outbound_gemini.generate_body(sub)
                headers = {}
                path = wire.call_path(call, req.stream, target)
                reader = outbound_gemini.GeminiReader(id_prefix=request_id)
                header_model = call
            else:
                body = self._wire.payload(route, sub)
                if wire.token_field != "max_tokens" and "max_tokens" in body:
                    # This provider caps output under another field name; the cap itself,
                    # which bounds the bill, is unchanged.
                    body[wire.token_field] = body.pop("max_tokens")
                headers = {}
                path = wire.chat_path
                reader = None
                header_model = model
        except ValueError as e:
            log.error("miner relay: route %s cannot be addressed (%s)", route.route_id, e)
            return None
        body = wire.finish_body(deep_merge(body, native))
        if not cap_present(wire.wire, body, wire.token_field):
            log.error("miner relay: route %s request has no output cap; not called", route.route_id)
            return None
        return json.dumps(body).encode(), path, header_model, headers, reader

    def _shaped_request(self, req: UpstreamRequest) -> UpstreamRequest:
        """``req`` with ``extra`` cut to the allowlist, as the OpenAI wire does."""
        return dataclasses.replace(
            req, extra=relay_extra_fields(req.extra, self._wire.extra_allowlist)
        )

    def _refused(
        self, view: _View, call: RelayCall, resp: httpx.Response, refusal: bytes = b""
    ) -> Delta:
        status = resp.status_code
        log.info(
            "miner relay: worker %s route %s request %s: relay status %d",
            call.worker_id,
            call.route_id,
            call.request_id,
            status,
        )
        code = relay_code(refusal)
        fault = _FAULT_CODES.get(code or "") or fault_for(status, refusal)
        if code in _FAULT_CODES:
            # OpenRouter replies served with the account's own key (or unproven), and a
            # provider account that captures content: the worker's fault. No charge and no
            # earning (nothing was delivered), and the worker is not tried again for this
            # request (one entry per worker in selection).
            self._worker_fault(view, call, fault)
            call.fault = fault
            return error_delta(MSG_UNAVAILABLE, retryable=True)
        if code in _ROUTE_CODES:
            # The route cannot serve this request: out of selection for its cooldown, another
            # route is tried; not the buyer's fault (never a 400 to the buyer), not a fault
            # counted against the worker.
            if self.health is not None:
                mark = getattr(self.health, "mark_down", None) or self.health.mark_failure
                mark(call.route_id)
            return error_delta(MSG_UNAVAILABLE, retryable=True)
        if fault is not None:
            self._worker_fault(view, call, fault)
        elif status == 429:
            self._saturated(view, call, retry_after(resp.headers))
        elif status == 400:
            # The provider's own refusal of this request: perhaps only this account's
            # (a model or a tool shape it does not accept). Never a fault by itself; the
            # caller tries one more route (``handlers.run``).
            return error_delta(MSG_REJECTED_ON_ROUTE, retryable=True)
        text = MSG_UNAVAILABLE if status in _RELAY_STATUS | MASKED_STATUS else error_message(status)
        return error_delta(text, retryable=True)

    async def _judge_receipt_v2(
        self,
        view: _View,
        worker: SnapshotWorker,
        route: SupplierRoute,
        call: RelayCall,
        tap: rr.ReceiptTap,
        headers: tuple[str | None, str | None],
        header_model: str,
        streamed: bool,
    ) -> list[Delta]:
        """Receipts version 2 (relay_receipt.py), at the answer's end. Returns the deltas
        to yield before DONE: the signed usage (a valid receipt: billed usage = signed
        usage), or, with receipts required, the rejection marker (not billed; the worker's
        fault). With receipts "check" a bad receipt is recorded and logged only."""
        try:
            await tap.finish()
        except (httpx.TimeoutException, httpx.TransportError) as e:
            log.info(
                "miner relay: request %s: the body's end did not arrive (%s)",
                call.request_id,
                type(e).__name__,
            )
        if streamed:
            payload_b64, sig_b64 = tap.stream_receipt()
        else:
            sig_b64, payload_b64 = headers
        body_bytes: int | None = None
        if payload_b64:
            try:
                body_bytes = json.loads(rr.b64_strict(payload_b64)).get("body_bytes")
            except (ValueError, AttributeError):
                body_bytes = None
        verdict = rr.verify_receipt_v2(
            payload_b64,
            sig_b64,
            td_pubkey_hex=self._td_key(worker),
            hotkey=worker.hotkey,
            request_id=call.request_id,
            epoch_index=call.epoch_index if call.epoch_index is not None else -1,
            provider=call.provider,
            model_requested=header_model,
            streamed=streamed,
            body_sha256=tap.digest_for(body_bytes),
            body_bytes=body_bytes,
            model_echo=call.model_echo,
            upstream_host=self._bound_host(worker, call.provider),
        )
        call.receipt_v2 = verdict.reason
        if verdict.valid:
            call.receipt_v2_obj = verdict.receipt
            call.receipt = ReceiptVerdict.VALID
            signed = verdict.receipt.usage()
            call.usage = signed
            return [Delta(kind=DeltaKind.USAGE, usage=signed, model_echo=call.model_echo)]
        log.warning(
            "miner relay: worker %s request %s: receipt %s",
            call.worker_id,
            call.request_id,
            verdict.reason,
        )
        if self.receipts != RECEIPTS_REQUIRED:
            return []
        call.receipt = (
            ReceiptVerdict.ABSENT if verdict.reason == rr.ABSENT else ReceiptVerdict.INVALID
        )
        self._worker_fault(view, call, F_RECEIPT)
        return [Delta(kind=DeltaKind.USAGE, text=USAGE_RECEIPT_REJECTED)]

    def _judge_receipt(
        self,
        view: _View,
        worker: SnapshotWorker,
        route: SupplierRoute,
        call: RelayCall,
        receipt: tuple[str | None, str | None],
        cache: tuple[int, int] | None = None,
    ) -> None:
        """``cache``: the (creation, read) counts an Anthropic-wire upstream reported; the
        relay signs them beside the whole input (which the internal usage also counts)."""
        signature, payload = receipt
        present = signature is not None or payload is not None
        verdict = verify_receipt(
            signature,
            payload,
            td_pubkey_hex=self._td_key(worker) if present else None,
            request_id=call.request_id,
            provider=call.provider,
            sent_model=route.upstream_model,
            model_echo=call.model_echo,
            usage=call.usage,
            upstream_host=self._bound_host(worker, call.provider),
            cache=cache,
        )
        call.receipt = verdict
        if verdict is ReceiptVerdict.INVALID:
            self._worker_fault(view, call, F_RECEIPT)


__all__ = [
    "H_RECEIPT_PAYLOAD",
    "F_NODE_KEY",
    "F_PRIVATE_ADDRESS",
    "F_PROVIDER_KEY",
    "F_PROVIDER",
    "F_RECEIPT",
    "F_SLOT",
    "F_TLS_PIN",
    "HealthMarks",
    "MinerRelaySupplier",
    "ReceiptVerdict",
    "RelayCall",
    "verify_receipt",
]
