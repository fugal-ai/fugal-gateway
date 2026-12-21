"""The miner registry: the service object and its HTTP routes.

``Registry`` is the control process's record of which relays exist, whether each is
genuine and healthy, and what each offers at what price. ``registry_routes(registry)``
returns Starlette routes the app mounts:

    POST   /registry/v1/workers                       body: worker_registration + node_secret
    POST   /registry/v1/offers                        body: offer
    DELETE /registry/v1/offers/{provider}/{model}     body: a signed withdrawal (below)
    GET    /registry/v1/miners/{hotkey}               public: registered, active, counts
                                                      signed by that hotkey: workers,
                                                      endpoints, each offer's eligibility
    GET    /registry/v1/terms                         current terms version and text hash

Writes
------
Every write is a JSON body signed by the miner's hotkey: ``signature`` is the sr25519
signature (hex) over ``canonical_json`` of the body without its ``signature`` field.
``timestamp`` is Unix seconds and must be within ``timestamp_window_s`` of the gateway's
clock. A body is accepted once: its digest is remembered, and a body whose timestamp is
not newer than the last accepted one for the same worker or offer is refused too, so an
old signed body can neither be replayed nor used to roll a newer one back.

A registration body is the frozen ``worker_registration`` schema plus one more signed
field, ``node_secret`` (lower-case hex, 16 to 64 bytes): the secret the gateway will send
in the node-key header. See ``store.py`` for how it is kept out of logs. The frozen schema
has no such field and forbids extra ones, so the registry takes ``node_secret`` out and
validates the rest against the schema; the signature covers the whole body.

Status
------
``GET /registry/v1/miners/{hotkey}`` without credentials answers only what an outsider
needs: whether the hotkey is registered and active, and counts of its workers and offers.
The detailed view (endpoints, per-offer eligibility and reasons, probe and attestation
failure reasons) needs a request signed by THAT hotkey, with the scheme the writes use,
carried in three headers because a GET has no body:

    X-Fugal-Timestamp: <Unix seconds, within timestamp_window_s>
    X-Fugal-Nonce:     <16 to 64 random bytes, lower-case hex; new for every request>
    X-Fugal-Signature: <sr25519 signature (hex) over canonical_json of
                        {"schema": "fugal.inference.miner_status_request/1",
                         "hotkey": <the path's hotkey>, "nonce": ..., "timestamp": ...}>

The signed document's digest is remembered like a write's, so a captured request cannot
be replayed. Credentials that are present but wrong are refused (401), never quietly
answered with the public view.

A withdrawal (DELETE) carries ``{"schema": "fugal.inference.offer_withdrawal/1",
"hotkey", "provider", "model", "timestamp", "signature"}``; ``provider`` and ``model`` must
equal the ones in the path.

Admission
---------
A worker is stored only when the hotkey is on the invite allowlist, the registration
accepts the current terms version, and the hotkey is registered on the subnet at a
finalized block. It becomes ACTIVE only when, as well, its attestation verifies and is
fresh, and its health checks have passed M times in a row. Each of these is re-checked on
a timer (``tick``); a worker that stops meeting one drops out of the next snapshot.

An endpoint's DNS name must resolve only to public addresses (``netcheck``); the serving
side checks again at every new connection.

Rate limits
-----------
Fixed windows (``RegistryConfig.rate_window_s``): writes per source address, writes per
hotkey (counted once the signature verifies), and the status and terms routes per source
address. Over a limit the answer is 429 ``rate_limited`` with ``Retry-After``.

Errors are ``{"error": {"message", "type", "code", "hint"}}``. No response and no log line
carries a signature, a node secret or a request body.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import jsonschema
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from fugal_gateway import schemas
from fugal_gateway.catalog.capabilities import probe_spec
from fugal_gateway.catalog.products import Catalog, UnknownProduct
from fugal_gateway.chain.keys import KeyError_, ss58_decode, verify_sr25519
from fugal_gateway.chain.reader import FINNEY_GENESIS, ChainReader
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import canonical_json
from fugal_gateway.suppliers.relay_receipt import version_at_least
from fugal_gateway.wire.errors import default_error_type, json_response
from fugal_gateway.wire.middleware import CODE_BODY_TIMEOUT, BodyTimeout, BodyTooLarge, read_body

from . import snapshot as snap
from .attest import (
    R_IMAGE_REVOKED,
    R_TWIN,
    AttestationConfigError,
    AttestationResult,
    AttestationSubject,
    AttestationVerifier,
    PinnedRelayHttp,
    RelayHttp,
)
from .netcheck import PrivateAddress, Resolver, Unresolvable, resolve_public
from .offers import (
    PROVIDER_NOT_ACCEPTED_HINT,
    OfferPolicy,
    OfferReason,
    OfferStatus,
    ProviderView,
    WorkerView,
    decide_offer,
    decide_withdrawal,
    evaluate,
    upstream_model_for,
)
from .probes import PLAIN_REASONS, ProbeConfig, ProbePlan, Prober, ProbeReport, is_model_fault
from .store import (
    ATTEST_FAILED,
    ATTEST_OK,
    ATTEST_PENDING,
    HEALTHY,
    PROBATION,
    SUSPENDED,
    MinerRow,
    NodeSecret,
    RegistryStore,
    Replay,
    StaleWrite,
    StoreError,
    TooManyWorkers,
    WorkerRegistration,
    WorkerRow,
)
from .terms import Terms

log = logging.getLogger("fugal_gateway.registry")

WITHDRAWAL_SCHEMA_ID = "fugal.inference.offer_withdrawal/1"
_SS58 = "^[1-9A-HJ-NP-Za-km-z]{47,48}$"
_WITHDRAWAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema", "hotkey", "provider", "model", "timestamp", "signature"],
    "properties": {
        "schema": {"const": WITHDRAWAL_SCHEMA_ID},
        "hotkey": {"type": "string", "pattern": _SS58},
        "provider": {"type": "string"},
        "model": {"type": "string"},
        "timestamp": {"type": "integer", "minimum": 0},
        "signature": {"type": "string"},
    },
}
_PROVIDER = re.compile(r"^[a-z0-9_-]{1,64}$")  # the upstreams schema's provider pattern
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")

STATUS_REQUEST_SCHEMA = "fugal.inference.miner_status_request/1"
H_STATUS_TIMESTAMP = "x-fugal-timestamp"
H_STATUS_NONCE = "x-fugal-nonce"
H_STATUS_SIGNATURE = "x-fugal-signature"
_NONCE = re.compile(r"^(?:[0-9a-f]{2}){16,64}$")
_TIMESTAMP = re.compile(r"^[0-9]{1,12}$")

STATE_ACTIVE = "active"
STATE_PENDING = "pending"
STATE_SUSPENDED = "suspended"

_WORKER_HINTS: Mapping[str, str] = {
    "suspended_by_operator": (
        "The operator suspended this hotkey: none of its workers serve, including ones "
        "registered later. Contact the subnet team."
    ),
    "not_invited": "This hotkey is not on the invite list.",
    "denied": "The operator does not accept this hotkey. Contact the subnet team.",
    "terms_not_accepted": (
        "Read the current terms (GET /registry/v1/terms) and register the worker again "
        "with accepted_terms_version set to the current version."
    ),
    "not_registered_on_subnet": "Register the hotkey on the subnet, then register again.",
    "chain_check_stale": "The gateway could not read the chain recently; it will retry.",
    "attestation_failed": (
        "The relay's attestation did not verify. Run the published relay image unchanged "
        "in a TDX VM, and register the TD key and TLS key that the relay reports."
    ),
    "attestation_pending": "The gateway has not finished verifying this relay yet.",
    "attestation_stale": "The gateway has not been able to re-verify this relay recently.",
    "health": "The relay is failing its health checks. Check that it is up and reachable.",
    "health_probation": "The relay is passing checks; it serves after a few in a row.",
    "health:usage_over_bound": (
        "Paused: on one model your relay reported more tokens than the request could have "
        "used on more than 20% of its requests in the last hour (at least 5). Each was paid "
        "at the bound. The worker serves again once its health checks pass. If your "
        "provider really adds input of its own to that model (a hidden system prompt), the "
        "model's input allowance in the gateway's catalog may be too small: tell the subnet "
        "operator (Fugal Labs) the model and the input counts your provider reports."
    ),
    "health:relay_cut": (
        "Paused: your relay cut three OpenRouter streams in a row because the replies were "
        "served with your account's own provider keys, or not proven otherwise. Use an "
        "OpenRouter account without its own provider keys; the worker serves again once its "
        "health checks pass."
    ),
    "health:supplier_zero_with_content": (
        "Paused: three replies in a row from your relay delivered an answer while their "
        "usage report said, with a cost of zero, that nothing was used. Nobody was paid for "
        "them. The worker serves again once its health checks pass; if your provider sends "
        "such reports, tell the subnet operator (Fugal Labs) which provider and model."
    ),
}


@dataclass(frozen=True)
class RegistryConfig:
    netuid: int = 70
    timestamp_window_s: int = 300
    max_workers_per_hotkey: int = 8
    max_body_bytes: int = 64 * 1024
    attest_interval_s: int = 1800  # re-attest every worker this often, with a new nonce
    attest_max_age_s: int = 7200  # a worker not re-verified for this long is not active
    chain_interval_s: int = 600
    chain_max_age_s: int = 3600
    allow_private_endpoints: bool = False  # tests and the offline rehearsal only
    snapshot_path: str | None = None
    # The lowest relay version served ("" = no floor; launch 2.0.0, receipts version 2).
    min_relay_version: str = ""
    snapshot_interval_s: int = 30  # keep well under the loader's max age
    tick_s: float = 5.0
    # Rate limits: requests per ``rate_window_s``; 0 turns one off. Writes are counted
    # per source address before anything is read, and per hotkey once the signature has
    # verified (so nobody can spend another miner's allowance). The status route is
    # counted per source address.
    rate_window_s: int = 60
    write_rate_per_address: int = 120
    write_rate_per_hotkey: int = 60
    status_rate_per_address: int = 300
    # Behind a reverse proxy every request comes from the proxy's address. Name the
    # header the proxy sets (e.g. "x-forwarded-for") and its LAST entry, the one the
    # proxy itself appended, is used instead. Leave None when nothing trusted sits in
    # front, or the header is the client's to forge.
    client_address_header: str | None = None
    # Open entry (owner decision 2026-12-16; FUGAL_GATEWAY_MINERS_OPEN): every hotkey
    # registered on the subnet at a finalized block counts as invited. The first signed
    # write of such a hotkey puts it on the invite list (after the chain check), so every
    # rule that reads the list applies unchanged. Off: only the operator invites.
    open_entry: bool = False
    # Hotkeys that are never served, invited or not, open entry or not
    # (FUGAL_GATEWAY_MINERS_DENY_FILE). The operator's suspension is the other ban; it
    # needs no release.
    denied_hotkeys: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.attest_max_age_s <= self.attest_interval_s:
            raise ValueError("attest_max_age_s must be longer than attest_interval_s")
        if self.chain_max_age_s <= self.chain_interval_s:
            raise ValueError("chain_max_age_s must be longer than chain_interval_s")
        if self.timestamp_window_s <= 0 or self.max_workers_per_hotkey < 1:
            raise ValueError("timestamp_window_s and max_workers_per_hotkey must be positive")
        if self.rate_window_s <= 0:
            raise ValueError("rate_window_s must be positive")
        for name in ("write_rate_per_address", "write_rate_per_hotkey", "status_rate_per_address"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must not be negative")


class RegistryError(Exception):
    """A refusal with an HTTP status, a stable code and a hint the miner can act on."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        hint: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.hint = hint
        self.headers = dict(headers or {})

    def body(self) -> dict[str, Any]:
        err = {
            "message": self.message,
            "type": default_error_type(self.status),
            "code": self.code,
        }
        if self.hint:
            err["hint"] = self.hint
        return {"error": err}


def normalize_endpoint(endpoint: str, *, allow_private: bool = False) -> str:
    """``https://host[:port]`` in canonical form, or ``ValueError``.

    The control process will fetch this URL, so it must be a plain https origin: no
    credentials, path, query or fragment, and (unless ``allow_private``) not a loopback,
    private, link-local or otherwise internal address written as a literal. A public
    name that resolves to an internal address is not caught here; the fetch is a GET of
    two fixed paths over a key-pinned TLS connection and its body is never returned to
    the caller.
    """
    if not isinstance(endpoint, str) or len(endpoint) > 255:
        raise ValueError("endpoint is not a short https URL")
    u = urlsplit(endpoint)
    if u.scheme != "https" or not u.hostname:
        raise ValueError("endpoint must be https://host[:port]")
    if u.username is not None or u.password is not None or u.query or u.fragment:
        raise ValueError("endpoint must not carry credentials, a query or a fragment")
    if u.path not in ("", "/"):
        raise ValueError("endpoint must not carry a path")
    try:
        port = u.port
    except ValueError as e:
        raise ValueError("endpoint has a bad port") from e
    host = u.hostname.lower().rstrip(".")
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    last_label = host.rsplit(".", 1)[-1]
    if literal is None and (not host or last_label.isdigit() or last_label.startswith("0x")):
        # "2130706433", "127.1", "0x7f000001": spellings of an address that a resolver
        # accepts and the check below would not recognise. Never a real relay's name.
        raise ValueError("endpoint host must be a DNS name or a plain IP address")
    if not allow_private:
        if literal is not None:
            if not literal.is_global:
                raise ValueError("endpoint must be a public address")
        elif host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("endpoint must be a public host")
    shown = f"[{host}]" if literal is not None and literal.version == 6 else host
    return f"https://{shown}" + (f":{port}" if port not in (None, 443) else "")


def _schema_error(name: str, body: Any, schema: Mapping[str, Any] | None = None) -> str | None:
    """Where a body fails its schema, as a path and a rule; None when it passes. The
    validator's own message is never used: it quotes the offending value."""
    validator = jsonschema.Draft202012Validator(
        schema if schema is not None else schemas.load(name)
    )
    err = jsonschema.exceptions.best_match(validator.iter_errors(body))
    if err is None:
        return None
    where = "/".join(str(p) for p in err.absolute_path) or "<body>"
    return f"at {where}: failed {err.validator!r}"


def _price_json(row: PriceRow | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {"in_pico": row.in_pico, "out_pico": row.out_pico, "cached_in_pico": row.cached_in_pico}


class RateLimiter:
    """A fixed-window counter per key, in memory. Simple on purpose: it exists to stop one
    source from flooding the signed-write and status routes, not to meter fairly. Bounded:
    once it holds ``max_keys`` keys, windows that have ended are dropped, and if every
    window is still live the oldest are dropped."""

    def __init__(self, clock: Callable[[], float], *, max_keys: int = 65536) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._windows: dict[tuple[str, str], tuple[int, int]] = {}  # key -> (start, count)

    def check(self, scope: str, key: str, limit: int, window_s: int) -> None:
        """Count one request; raise ``RegistryError`` 429 when the key is over ``limit``
        in the current window. ``limit`` 0 means unlimited."""
        if limit <= 0:
            return
        now = int(self._clock())
        start = now - now % window_s
        k = (scope, key)
        cur_start, count = self._windows.get(k, (start, 0))
        if cur_start != start:
            count = 0
        if count >= limit:
            retry = max(1, start + window_s - now)
            raise RegistryError(
                429,
                "rate_limited",
                "too many requests; slow down",
                f"Wait {retry} s before trying again.",
                headers={"retry-after": str(retry)},
            )
        self._windows.pop(k, None)
        self._windows[k] = (start, count + 1)
        if len(self._windows) > self._max_keys:
            self._prune(start)

    def _prune(self, start: int) -> None:
        for k in [k for k, (s, _) in self._windows.items() if s != start]:
            del self._windows[k]
        while len(self._windows) > self._max_keys:  # insertion order: oldest first
            del self._windows[next(iter(self._windows))]


class Registry:
    def __init__(
        self,
        *,
        store: RegistryStore,
        chain: ChainReader,
        verifier: AttestationVerifier,
        terms: Terms,
        catalog: Catalog,
        http: RelayHttp | None = None,
        config: RegistryConfig | None = None,
        offer_policy: OfferPolicy | None = None,
        probe_config: ProbeConfig | None = None,
        probe_plan: ProbePlan | None = None,
        clock: Callable[[], float] = time.time,
        resolver: Resolver | None = None,
        prices_path: str = "",
    ) -> None:
        """``resolver`` resolves a relay's name at registration (default: the system's);
        tests pass a fake so nothing is looked up for real. ``prices_path``: the price
        refresh's state file (``FUGAL_GATEWAY_PRICES``), read to keep a model its supplier
        no longer lists out of the provider check (``_probe_model``); "" for none."""
        self.store = store
        self.prices_path = prices_path
        self._unlisted_cache: tuple[int, frozenset[str]] | None = None
        self.resolver = resolver
        self.chain = chain
        self.verifier = verifier
        self.terms = terms
        self.catalog = catalog
        self.config = config or RegistryConfig()
        self.offer_policy = offer_policy or OfferPolicy()
        # Attestation and probes reach relays through the same checked-address path the
        # serving side uses (see ``PinnedRelayHttp``), with this registry's resolver.
        self.http: RelayHttp = http or PinnedRelayHttp(
            resolver=resolver, allow_private=self.config.allow_private_endpoints
        )
        self._clock = clock
        if getattr(verifier, "mock", False):
            # The mock verifier checks this itself when it is built; checked again here
            # against THIS registry's chain, so the two cannot be wired to different ones.
            genesis = str(chain.genesis_hash()).lower().removeprefix("0x")
            if genesis == FINNEY_GENESIS.lower().removeprefix("0x"):
                raise AttestationConfigError("mock attestation refuses to run against finney")
        self.prober = Prober(
            store,
            self.http,
            pick_model=self._probe_model,
            admit=self._miner_admitted,
            config=probe_config,
            plan=probe_plan,
            offered_models=self._offered_models,
        )
        self._last_snapshot = 0
        self.limiter = RateLimiter(clock)
        # hotkey -> its new-miner ramp entry in the last snapshot (registry/ramp.py), set by
        # the control process; empty while the ramp is off.
        self.ramp_by_hotkey: dict[str, dict[str, Any]] = {}

    def now(self) -> int:
        return int(self._clock())

    # ------------------------------------------------------------------ operator

    def invite(self, hotkey: str) -> None:
        """Put a hotkey on the invite allowlist."""
        ss58_decode(hotkey)  # raises on a malformed address
        self.store.invite(hotkey, self.now())
        log.info("registry: invited %s", hotkey)

    def revoke_invite(self, hotkey: str) -> None:
        self.store.revoke_invite(hotkey)
        log.info("registry: invite revoked for %s", hotkey)

    def suspend_hotkey(self, hotkey: str, note: str = "") -> int:
        """The operator's suspension: every worker of ``hotkey``, present and future,
        until ``unsuspend_hotkey``. Returns how many workers it covers now."""
        n = self.store.set_hotkey_suspended(hotkey, True, note, now=self.now())
        log.info("registry: hotkey %s suspended by operator (%d workers)", hotkey, n)
        return n

    def unsuspend_hotkey(self, hotkey: str) -> int:
        n = self.store.set_hotkey_suspended(hotkey, False, now=self.now())
        log.info("registry: hotkey %s un-suspended; its %d workers back on probation", hotkey, n)
        return n

    def suspend_worker(self, worker_id: str, note: str = "") -> int:
        """Suspend the hotkey that owns ``worker_id`` (an operator suspension is never
        per worker: a worker id changes with the endpoint)."""
        w = self.store.worker(worker_id)
        if w is None:
            raise StoreError(f"no worker {worker_id}")
        return self.suspend_hotkey(w.hotkey, note)

    def unsuspend_worker(self, worker_id: str) -> int:
        w = self.store.worker(worker_id)
        if w is None:
            raise StoreError(f"no worker {worker_id}")
        return self.unsuspend_hotkey(w.hotkey)

    def record_served(self, worker_id: str, ok: bool) -> None:
        """A served request's outcome, for the reliability counters."""
        self.store.record_served(worker_id, ok)

    # ------------------------------------------------------------------ signed writes

    def _authenticate(
        self, body: Mapping[str, Any], now: int, *, scope: str = "write_hotkey"
    ) -> tuple[str, str]:
        """Check the timestamp window and the hotkey's signature. Returns (hotkey, digest
        of the signed bytes). The body has already passed its schema."""
        hotkey, ts = body["hotkey"], body["timestamp"]
        if abs(now - ts) > self.config.timestamp_window_s:
            raise RegistryError(
                401,
                "stale_timestamp",
                "the timestamp is outside the accepted window",
                f"Sign a fresh body: timestamp must be within {self.config.timestamp_window_s} s "
                "of the current Unix time.",
            )
        signed = canonical_json({k: v for k, v in body.items() if k != "signature"})
        try:
            ok = verify_sr25519(hotkey, signed, body["signature"])
        except KeyError_ as e:
            raise RegistryError(
                400, "bad_signature", "the hotkey or the signature is malformed"
            ) from e
        if not ok:
            raise RegistryError(
                401,
                "bad_signature",
                "the signature does not verify",
                "Sign canonical JSON (sorted keys, no spaces) of the body without `signature`, "
                "with the hotkey named in the body.",
            )
        cfg = self.config
        limit = (
            cfg.write_rate_per_hotkey if scope == "write_hotkey" else cfg.status_rate_per_address
        )
        self.limiter.check(scope, hotkey, limit, cfg.rate_window_s)
        return hotkey, hashlib.sha256(signed).hexdigest()

    def authenticate_status(self, hotkey: str, headers: Mapping[str, str]) -> bool:
        """Whether a status request carries valid credentials for ``hotkey``: False when
        it carries none (the public view), True when they verify, and ``RegistryError``
        when some are present but wrong, stale or replayed."""
        ts_text = headers.get(H_STATUS_TIMESTAMP)
        nonce = headers.get(H_STATUS_NONCE)
        signature = headers.get(H_STATUS_SIGNATURE)
        if ts_text is None and nonce is None and signature is None:
            return False
        hint = (
            "Send X-Fugal-Timestamp, X-Fugal-Nonce (new random hex for every request) and "
            "X-Fugal-Signature: the hotkey's signature over canonical JSON of "
            f'{{"schema": "{STATUS_REQUEST_SCHEMA}", "hotkey", "nonce", "timestamp"}}.'
        )
        if (
            ts_text is None
            or nonce is None
            or signature is None
            or not _TIMESTAMP.fullmatch(ts_text)
            or not _NONCE.fullmatch(nonce)
        ):
            raise RegistryError(400, "bad_status_auth", "incomplete or malformed credentials", hint)
        now = self.now()
        doc = {
            "schema": STATUS_REQUEST_SCHEMA,
            "hotkey": hotkey,
            "nonce": nonce,
            "timestamp": int(ts_text),
            "signature": signature,
        }
        _, digest = self._authenticate(doc, now, scope="status_hotkey")
        try:
            self.store.accept_signed_read(digest, hotkey, "status", int(ts_text), now)
        except Replay as e:
            raise RegistryError(
                409, "replay", "this signed status request was already used", hint
            ) from e
        return True

    def denied(self, hotkey: str) -> bool:
        """Whether ``hotkey`` is on the deny list (never served, never invited)."""
        return hotkey in self.config.denied_hotkeys

    def invited(self, miner: MinerRow) -> bool:
        """Whether the miner counts as invited: on the invite list and not denied. Under
        open entry a registered hotkey is put on the list at its first signed write
        (``_admitted_miner``), so this one rule covers both modes."""
        return miner.invited and not self.denied(miner.hotkey)

    async def _admitted_miner(self, hotkey: str) -> MinerRow:
        """The miner behind a signed write, or ``RegistryError``. Under open entry a hotkey
        that is not invited yet is invited here once the chain shows it registered on the
        subnet at a finalized block (unless it is denied); an operator's ``uninvite`` is
        then undone by the miner's next write, so a miner is removed with ``suspend`` or
        the deny list."""
        if self.denied(hotkey):
            raise RegistryError(
                403, "denied", "this hotkey is not accepted", _WORKER_HINTS["denied"]
            )
        miner = self.store.miner(hotkey)
        if miner is not None and miner.invited:
            return miner
        if not self.config.open_entry:
            if miner is None:
                raise RegistryError(
                    403, "unknown_hotkey", "this hotkey is not known to the registry"
                )
            raise RegistryError(403, "not_invited", "this hotkey is not on the invite list")
        try:
            uid, block = await self._chain_uid(hotkey)
        except Exception as e:  # the chain reader's failures are its own types
            log.warning("registry: chain read failed for open entry: %s", type(e).__name__)
            raise RegistryError(
                503, "chain_unavailable", "the chain could not be read; try again shortly"
            ) from e
        if uid is None:
            raise RegistryError(
                403,
                "not_registered_on_subnet",
                f"this hotkey is not registered on subnet {self.config.netuid}",
                _WORKER_HINTS["not_registered_on_subnet"],
            )
        now = self.now()
        self.store.invite(hotkey, now)
        self.store.record_chain(hotkey, uid, block, now)
        log.info("registry: %s invited by open entry (uid %d at block %d)", hotkey, uid, block)
        got = self.store.miner(hotkey)
        assert got is not None
        return got

    async def _chain_uid(self, hotkey: str) -> tuple[int | None, int]:
        def read() -> tuple[int | None, int]:
            head = self.chain.finalized_head()
            return self.chain.uid_of(self.config.netuid, hotkey, head.block), head.block

        return await asyncio.to_thread(read)

    async def register_worker(self, body: Any) -> tuple[int, dict[str, Any]]:
        """POST /registry/v1/workers. Returns (status, response body) or raises
        ``RegistryError``."""
        now = self.now()
        if not isinstance(body, dict):
            raise RegistryError(400, "invalid_body", "the body must be a JSON object")
        try:
            secret = NodeSecret(body.get("node_secret"))  # type: ignore[arg-type]
        except ValueError as e:
            raise RegistryError(
                400,
                "bad_node_secret",
                "node_secret must be lower-case hex of 16 to 64 bytes",
                "Add the relay's node secret to the signed body as `node_secret`.",
            ) from e
        bad = _schema_error("worker_registration", body)
        if bad:
            raise RegistryError(400, "invalid_body", f"worker registration: {bad}")
        hotkey, digest = self._authenticate(body, now)
        await self._admitted_miner(hotkey)
        if not self.terms.accepted_by(body["accepted_terms_version"]):
            raise RegistryError(
                403,
                "terms_not_accepted",
                "accepted_terms_version is not the current terms version",
                _WORKER_HINTS["terms_not_accepted"],
            )
        try:
            endpoint = normalize_endpoint(
                body["endpoint"], allow_private=self.config.allow_private_endpoints
            )
        except ValueError as e:
            raise RegistryError(400, "bad_endpoint", str(e)) from e
        await self._check_endpoint_addresses(endpoint)
        providers: dict[str, tuple[str, ...]] = {}
        targets: dict[str, dict[str, Any]] = {}
        for p in body["providers"]:
            name = p["provider"]
            if not _PROVIDER.fullmatch(name) or name in providers:
                raise RegistryError(
                    400, "bad_provider", "provider names are [a-z0-9_-] and listed once each"
                )
            if len(set(p["slots"])) != len(p["slots"]):
                raise RegistryError(400, "bad_provider", "a slot id is listed twice")
            providers[name] = tuple(p["slots"])
            target = p.get("target")
            wire = self.prober.plan.wire_for(name) if self.prober.plan is not None else None
            if wire is not None and wire.templated and target is None:
                raise RegistryError(
                    400,
                    "target_missing",
                    f"provider {name} names its host by region: the registration must carry "
                    "its target (host, region, project, models) as the relay attests it",
                )
            if target is not None and wire is not None and wire.templated:
                why = wire.target_problem(target)
                if why is not None:
                    raise RegistryError(
                        400, "target_host", f"provider {name}'s target does not fit: {why}"
                    )
            if target is not None:
                fixed = self.prober.plan.hosts.get(name) if self.prober.plan is not None else None
                if fixed is not None and target.get("host") != fixed:
                    raise RegistryError(
                        400, "target_host", f"provider {name}'s host is {fixed}, not another"
                    )
                targets[name] = dict(target)
        if self.store.seen(digest):
            raise RegistryError(409, "replay", "this signed body was already accepted")

        try:
            uid, block = await self._chain_uid(hotkey)
        except Exception as e:  # the chain reader's failures are its own types
            log.warning("registry: chain read failed during registration: %s", type(e).__name__)
            raise RegistryError(
                503, "chain_unavailable", "the chain could not be read; try again shortly"
            ) from e
        self.store.record_chain(hotkey, uid, block, now)
        if uid is None:
            raise RegistryError(
                403,
                "not_registered_on_subnet",
                f"this hotkey is not registered on subnet {self.config.netuid}",
                _WORKER_HINTS["not_registered_on_subnet"],
            )

        reg = WorkerRegistration(
            hotkey=hotkey,
            endpoint=endpoint,
            td_pubkey=body["td_pubkey"],
            tls_spki_sha256=body["tls_spki_sha256"],
            providers=tuple(sorted(providers.items())),
            accepted_terms_version=body["accepted_terms_version"],
            timestamp=body["timestamp"],
            node_secret=secret,
            targets=targets,
        )
        try:
            worker, _changed = self.store.register_worker(
                reg, digest, now, max_workers=self.config.max_workers_per_hotkey
            )
        except Replay as e:
            raise RegistryError(409, "replay", "this signed body was already accepted") from e
        except StaleWrite as e:
            raise RegistryError(
                409, "stale_write", "a newer registration of this worker was already accepted"
            ) from e
        except TooManyWorkers as e:
            raise RegistryError(
                409,
                "too_many_workers",
                f"a hotkey may register at most {self.config.max_workers_per_hotkey} workers",
            ) from e

        result = await self._attest(worker, now)
        log.info(
            "registry: worker %s registered by %s at block %d: attestation %s",
            worker.worker_id,
            hotkey,
            block,
            "ok" if result.ok else result.reason,
        )
        if not result.ok and not result.unverifiable:
            raise RegistryError(
                422,
                "attestation_failed",
                f"the relay's attestation did not verify: {result.reason}",
                _WORKER_HINTS["attestation_failed"],
            )
        status = self.miner_status(hotkey)
        mine = next(w for w in status["workers"] if w["worker_id"] == worker.worker_id)
        return (200 if result.ok else 202), {"worker": mine}

    async def _check_endpoint_addresses(self, endpoint: str) -> None:
        """Refuse a name that resolves to an internal address (see ``netcheck``). The
        serving side checks again at every new connection, so a name changed later is
        caught there."""
        if self.config.allow_private_endpoints:
            return
        u = urlsplit(endpoint)
        assert u.hostname is not None  # normalize_endpoint guarantees it
        try:
            await resolve_public(u.hostname, u.port or 443, resolver=self.resolver)
        except PrivateAddress as e:
            raise RegistryError(
                400,
                "bad_endpoint",
                "the endpoint's name resolves to a non-public address",
                "Point the relay's DNS name only at public addresses.",
            ) from e
        except Unresolvable as e:
            raise RegistryError(
                400,
                "bad_endpoint",
                "the endpoint's name does not resolve",
                "Publish the relay's DNS record, then register again.",
            ) from e

    async def submit_offer(self, body: Any) -> tuple[int, dict[str, Any]]:
        """POST /registry/v1/offers."""
        now = self.now()
        bad = _schema_error("offer", body)
        if bad:
            raise RegistryError(400, "invalid_body", f"offer: {bad}")
        hotkey, digest = self._authenticate(body, now)
        await self._admitted_miner(hotkey)
        provider, model, discount = body["provider"], body["model"], body["discount_bp"]
        if not _PROVIDER.fullmatch(provider) or not _MODEL.fullmatch(model):
            raise RegistryError(400, "invalid_body", "offer: bad provider or model id")
        if self.offer_policy.refuses(provider):
            raise RegistryError(
                403,
                OfferReason.PROVIDER_NOT_ACCEPTED.value,
                f"offers through provider {provider} are not accepted",
                PROVIDER_NOT_ACCEPTED_HINT,
            )
        self.store.activate_due_offers(now)
        try:
            self.store.apply_offer(
                hotkey,
                provider,
                model,
                digest=digest,
                signed_ts=body["timestamp"],
                now=now,
                decide=lambda cur: decide_offer(
                    cur,
                    hotkey=hotkey,
                    provider=provider,
                    model=model,
                    discount_bp=discount,
                    signed_ts=body["timestamp"],
                    now=now,
                    policy=self.offer_policy,
                ),
            )
        except Replay as e:
            raise RegistryError(409, "replay", "this signed body was already accepted") from e
        except StaleWrite as e:
            raise RegistryError(
                409, "stale_write", "a newer write for this offer was already accepted"
            ) from e
        log.info("registry: offer by %s for %s via %s", hotkey, model, provider)
        return 200, {"offer": self._offer_json(self._offer_status(hotkey, provider, model, now))}

    async def withdraw_offer(self, provider: str, model: str, body: Any) -> tuple[int, dict]:
        """DELETE /registry/v1/offers/{provider}/{model}."""
        now = self.now()
        bad = _schema_error("", body, _WITHDRAWAL_SCHEMA)
        if bad:
            raise RegistryError(400, "invalid_body", f"offer withdrawal: {bad}")
        if body["provider"] != provider or body["model"] != model:
            raise RegistryError(
                400, "invalid_body", "the body names another provider or model than the path"
            )
        hotkey, digest = self._authenticate(body, now)
        await self._admitted_miner(hotkey)
        if self.store.offer(hotkey, provider, model) is None:
            raise RegistryError(404, "no_such_offer", "there is no such offer")
        try:
            self.store.apply_offer(
                hotkey,
                provider,
                model,
                digest=digest,
                signed_ts=body["timestamp"],
                now=now,
                decide=lambda cur: decide_withdrawal(cur, signed_ts=body["timestamp"], now=now),  # type: ignore[arg-type]
            )
        except Replay as e:
            raise RegistryError(409, "replay", "this signed body was already accepted") from e
        except StaleWrite as e:
            raise RegistryError(
                409, "stale_write", "a newer write for this offer was already accepted"
            ) from e
        log.info("registry: offer withdrawn by %s for %s via %s", hotkey, model, provider)
        return 200, {"withdrawn": {"provider": provider, "model": model}}

    # ------------------------------------------------------------------ state

    def worker_state(self, w: WorkerRow, miner: MinerRow, now: int) -> tuple[str, str]:
        """(state, reason). ``active`` is the only state that is served."""
        cfg = self.config
        if w.admin_suspended:
            return STATE_SUSPENDED, "suspended_by_operator"
        if self.denied(miner.hotkey):
            return STATE_SUSPENDED, "denied"
        if not miner.invited:
            return STATE_SUSPENDED, "not_invited"
        if not self.terms.accepted_by(miner.accepted_terms_version):
            return STATE_SUSPENDED, "terms_not_accepted"
        if miner.uid is None:
            return STATE_SUSPENDED, "not_registered_on_subnet"
        if miner.chain_checked_at is None or now - miner.chain_checked_at > cfg.chain_max_age_s:
            return STATE_SUSPENDED, "chain_check_stale"
        if w.attest_state == ATTEST_FAILED:
            return STATE_SUSPENDED, f"attestation_failed:{w.attest_reason}"
        if w.attest_state == ATTEST_PENDING or w.attested_at is None:
            return STATE_PENDING, "attestation_pending"
        if now - w.attested_at > cfg.attest_max_age_s:
            return STATE_SUSPENDED, "attestation_stale"
        if cfg.min_relay_version and not version_at_least(w.relay_version, cfg.min_relay_version):
            # Receipts version 2 need relay 2.0.0 (go-live item 8): an older relay's answers
            # could not be billed, so it is not served. The miner upgrades its image.
            return STATE_SUSPENDED, f"relay_version_below:{cfg.min_relay_version}"
        if w.health_state == SUSPENDED:
            return STATE_SUSPENDED, f"health:{w.health_reason}"
        if w.health_state == PROBATION:
            return STATE_PENDING, "health_probation"
        return STATE_ACTIVE, ""

    def _views(self, miner: MinerRow, now: int) -> list[tuple[WorkerRow, WorkerView, str]]:
        """Each of the miner's workers as (row, eligibility view, state)."""
        out = []
        offered = {
            (o.provider, o.model) for o in self.store.offers(miner.hotkey) if o.withdrawn_at is None
        }
        for w in self.store.workers(miner.hotkey):
            state, reason = self.worker_state(w, miner, now)
            checks = self.store.model_checks(w.worker_id)
            # For the hints only: the rows of products still offered (a withdrawn offer's
            # old row must not say a provider is passing).
            live = {k: r for k, r in checks.items() if k in offered}
            providers = {
                p.provider: self._provider_view(p, live) for p in self.store.providers(w.worker_id)
            }
            view = WorkerView(
                worker_id=w.worker_id,
                hotkey=w.hotkey,
                active=state == STATE_ACTIVE,
                reason=reason,
                providers=providers,
                models={
                    key: ProviderView(
                        slots=(),
                        healthy=row["state"] == HEALTHY,
                        reason=row["reason"] or row["state"],
                        hint=self._model_hint(key, row, live),
                    )
                    for key, row in checks.items()
                }
                if self.prober.config.capability_enabled
                else None,
            )
            out.append((w, view, state))
        return out

    def _model_hint(
        self,
        key: tuple[str, str],
        row: Mapping[str, Any],
        checks: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    ) -> str:
        """What a miner is shown for one (provider, product) model check: the plain words
        for its reason; for a failure about the model itself (``is_model_fault``) with no
        plain words, which upstream model failed and what to do (2026-12-21). "Withdraw"
        only while another model through the same provider passes: when none does, the
        provider or the relay is more likely down than this model gone."""
        reason = row["reason"]
        if reason in PLAIN_REASONS:
            return PLAIN_REASONS[reason]
        if row["state"] == HEALTHY or not is_model_fault(reason):
            return ""
        provider, product = key
        upstream = upstream_model_for(
            self.catalog, provider, product, self.offer_policy.upstream_models
        )
        others_pass = any(
            k[0] == provider and k != key and _passing(r) for k, r in (checks or {}).items()
        )
        name = upstream or product
        head = f"The check of model {name} through provider {provider} failed ({reason})."
        if others_pass:
            return (
                f"{head} Your other models through this provider pass. If your provider no "
                "longer serves this model, withdraw this offer."
            )
        return (
            f"{head} No other model through this provider is passing either, so the "
            "provider or your relay may be down; the gateway keeps checking by itself."
        )

    def _provider_down_hint(
        self, p: Any, checks: Mapping[tuple[str, str], Mapping[str, Any]]
    ) -> str:
        """For a provider whose check fails with a generic status (``GENERIC_FAULTS``): when
        the last different models checked through it all failed with that same status and
        none passes, the provider or the relay looks down, not one model (2026-12-21)."""
        if p.cap_reason not in GENERIC_FAULTS:
            return ""
        rows = [r for k, r in checks.items() if k[0] == p.provider]
        if len(rows) < 2 or any(_passing(r) for r in rows):
            return ""
        same = [r for r in rows if r["fail_streak"] > 0 and r["reason"] == p.cap_reason]
        if len(same) < min(DOWN_MODELS, len(rows)):
            return ""
        return (
            f"The last {len(same)} different models checked through this provider all failed "
            f"the same way ({p.cap_reason}): the provider or your relay looks down, or every "
            "model you offer through it is gone. The gateway keeps checking by itself."
        )

    def _provider_view(
        self, p: Any, checks: Mapping[tuple[str, str], Mapping[str, Any]] | None = None
    ) -> ProviderView:
        """A provider as eligibility sees it. One that is not healthy yet but has failed
        no check since its last success is still proving itself: its detail and hint say
        so, with how many checks it needs and how far apart they run."""
        healthy = p.cap_state == HEALTHY
        if healthy or p.fail_streak > 0 or not self.prober.config.capability_enabled:
            return ProviderView(
                slots=p.slots,
                healthy=healthy,
                reason=p.cap_reason or p.cap_state,
                # The plain words for a reason the miner can act on (no balance, ...).
                hint=PLAIN_REASONS.get(p.cap_reason, "")
                or (self._provider_down_hint(p, checks or {}) if not healthy else ""),
            )
        cfg = self.prober.config
        need, every = cfg.restore_threshold, cfg.proving_interval_s
        passed = min(p.ok_streak, need)
        return ProviderView(
            slots=p.slots,
            healthy=False,
            reason=f"proving: {passed} of {need} checks passed",
            proving=True,
            hint=(
                "Nothing has failed: this provider is still proving itself. It is offered "
                f"once {need} capability checks through your relay pass in a row; they run "
                f"about every {_duration(every)}, so this normally takes about "
                f"{_duration((need - 1) * every)} after the first check. {passed} of {need} "
                "have passed so far."
            ),
        )

    def _offer_status(self, hotkey: str, provider: str, model: str, now: int) -> OfferStatus:
        miner = self.store.miner(hotkey)
        offer = self.store.offer(hotkey, provider, model)
        assert miner is not None and offer is not None
        views = [v for _, v, _ in self._views(miner, now)]
        return evaluate(offer, self.catalog, views, self.offer_policy)

    @staticmethod
    def _offer_json(st: OfferStatus) -> dict[str, Any]:
        o = st.offer
        pending = None
        if o.pending_active_at is not None:
            pending = {"discount_bp": o.pending_discount_bp, "active_at": o.pending_active_at}
        return {
            "provider": o.provider,
            "model": o.model,
            "discount_bp": o.discount_bp,
            "active_from": o.active_from,
            "pending_increase": pending,
            "eligible": st.eligible,
            "reason": st.reason.value,
            "detail": st.detail,
            "hint": st.hint,
            "price": _price_json(st.price),
            "workers": [r.worker_id for r in st.routes],
        }

    def public_status(self, hotkey: str) -> dict[str, Any]:
        """The unauthenticated view of GET /registry/v1/miners/{hotkey}: whether the
        hotkey is registered and active, and counts. No endpoint, no reason, nothing a
        stranger could use against the miner's relays. Raises ``RegistryError`` 404."""
        now = self.now()
        miner = self.store.miner(hotkey)
        if miner is None:
            raise RegistryError(404, "unknown_hotkey", "this hotkey is not known to the registry")
        self.store.activate_due_offers(now)
        pairs = self._views(miner, now)
        views = [v for _, v, _ in pairs]
        statuses = [
            evaluate(o, self.catalog, views, self.offer_policy) for o in self.store.offers(hotkey)
        ]
        active = sum(1 for _, v, _ in pairs if v.active)
        return {
            "hotkey": hotkey,
            "view": "public",
            "registered": True,
            "invited": self.invited(miner),
            "active": active > 0,
            "workers": {"total": len(pairs), "active": active},
            "offers": {
                "total": len(statuses),
                "eligible": sum(1 for st in statuses if st.eligible),
            },
            "detail": "Sign the request with this hotkey for the detailed view.",
        }

    def miner_status(self, hotkey: str) -> dict[str, Any]:
        """The detailed view of GET /registry/v1/miners/{hotkey}, for a request signed by
        that hotkey (``authenticate_status``). Raises ``RegistryError`` 404."""
        now = self.now()
        miner = self.store.miner(hotkey)
        if miner is None:
            raise RegistryError(404, "unknown_hotkey", "this hotkey is not known to the registry")
        self.store.activate_due_offers(now)
        pairs = self._views(miner, now)
        workers = []
        for w, view, state in pairs:
            reason = view.reason
            asked = {p.provider: p.check_model for p in self.store.providers(w.worker_id)}
            workers.append(
                {
                    "worker_id": w.worker_id,
                    "endpoint": w.endpoint,
                    "state": state,
                    "reason": reason,
                    "hint": _WORKER_HINTS.get(reason)
                    or _WORKER_HINTS.get(reason.split(":", 1)[0], ""),
                    "attestation": {
                        "state": w.attest_state,
                        "reason": w.attest_reason,
                        "attested_at": w.attested_at,
                    },
                    "health": {
                        "state": w.health_state,
                        "reason": w.health_reason,
                        "ok_streak": w.ok_streak,
                        "fail_streak": w.fail_streak,
                    },
                    "providers": [
                        {
                            "provider": name,
                            "slots": list(pv.slots),
                            "state": HEALTHY if pv.healthy else pv.reason,
                            # The upstream model the provider's last capability check
                            # asked for (2026-12-21: "http_503" alone did not say which
                            # model the provider refused); null before the first check.
                            "check_model": asked.get(name) or None,
                        }
                        for name, pv in sorted(view.providers.items())
                    ],
                    "reliability": {"ok": w.rel_ok, "fail": w.rel_fail, "since": w.rel_since},
                    # One (provider, model) offer held out for a while, and why, in plain
                    # words (``RegistryStore.hold_offer``).
                    "held_offers": [
                        {
                            "provider": h["provider"],
                            "model": h["product_id"],
                            "until": h["until"],
                            "reason": h["reason"],
                        }
                        for h in self.store.offer_holds(now, w.worker_id)
                    ],
                }
            )
        views = [v for _, v, _ in pairs]
        offers = [
            self._offer_json(evaluate(o, self.catalog, views, self.offer_policy))
            for o in self.store.offers(hotkey)
        ]
        return {
            "hotkey": hotkey,
            "view": "detailed",
            "invited": self.invited(miner),
            "suspended_by_operator": miner.admin_suspended,
            "terms": {
                "accepted_version": miner.accepted_terms_version,
                "current_version": self.terms.version,
                "current": self.terms.accepted_by(miner.accepted_terms_version),
            },
            "chain": {
                "netuid": self.config.netuid,
                "uid": miner.uid,
                "block": miner.chain_block,
            },
            "workers": workers,
            "offers": offers,
            # The new-miner ramp (2026-12-16): the hotkey's tier, its successful answers,
            # its cap on requests in flight and whether it may still serve this epoch; null
            # while the ramp is off.
            "ramp": self.ramp_by_hotkey.get(hotkey),
        }

    def _miner_admitted(self, w: WorkerRow) -> bool:
        """Whether the worker's miner may serve at all. Health and capability checks are
        only run (and the miner's credit only spent) for workers of admitted miners."""
        m = self.store.miner(w.hotkey)
        return (
            m is not None
            and self.invited(m)
            and m.uid is not None
            and self.terms.accepted_by(m.accepted_terms_version)
        )

    def _offered_models(self, hotkey: str, provider: str) -> list[tuple[str, str, Any]]:
        """Each product the miner offers through ``provider``: (product id, the upstream
        model sent, the model's probe spec from the catalog)."""
        out = []
        for o in self.store.offers(hotkey):
            if o.provider != provider or o.withdrawn_at is not None:
                continue
            try:
                product = self.catalog.product(o.model)
            except UnknownProduct:
                continue
            upstream = upstream_model_for(
                self.catalog, provider, product.id, self.offer_policy.upstream_models
            )
            if product.retail is None or upstream is None:
                continue
            out.append((product.id, upstream, probe_spec(product.capabilities)))
        return out

    def _probe_model(self, hotkey: str, provider: str) -> list[str]:
        """The upstream models a capability check may ask for, in order: the products the
        miner offers through that provider, cheapest first (retail output, then input
        price, then id). A product whose catalog route at that provider the price refresh
        last found missing from the supplier's own model list (``pricefeed.SOURCE_UNLISTED``)
        is left out, unless every offered product is in that state (then the list is as
        before): a model the supplier stopped serving must not hold the whole provider
        back (2026-12-21). Its offer still gets its own model check. The prober takes the
        first one that has not just failed for a reason about the model
        (``Prober._choose_model``)."""
        unlisted = self._source_unlisted()
        ranked: list[tuple[bool, int, int, str]] = []
        seen: set[str] = set()
        for o in self.store.offers(hotkey):
            if o.provider != provider or o.withdrawn_at is not None:
                continue
            try:
                product = self.catalog.product(o.model)
            except UnknownProduct:
                continue
            if product.retail is None or product.id in seen:
                continue
            seen.add(product.id)
            gone = any(
                r.route_id in unlisted
                for r in self.catalog.routes
                if r.product_id == product.id and r.supplier_id == provider
            )
            ranked.append((gone, product.retail.out_pico, product.retail.in_pico, product.id))
        if not all(gone for gone, *_ in ranked):
            ranked = [r for r in ranked if not r[0]]
        out: list[str] = []
        for _gone, _out, _in, pid in sorted(ranked):
            upstream = upstream_model_for(
                self.catalog, provider, pid, self.offer_policy.upstream_models
            )
            if upstream is not None and upstream not in out:
                out.append(upstream)
        return out

    def _source_unlisted(self) -> frozenset[str]:
        """The catalog routes the price refresh's state file (``prices_path``) records as
        not listed by their supplier's price source. Read from the local file only when it
        changed; empty when there is no file or it cannot be read (then the order is the
        plain price order, as before)."""
        path = self.prices_path
        if not path:
            return frozenset()
        from fugal_gateway import pricefeed

        try:
            stamp = os.stat(path).st_mtime_ns
        except OSError:
            return frozenset()
        if self._unlisted_cache is not None and self._unlisted_cache[0] == stamp:
            return self._unlisted_cache[1]
        try:
            ids = pricefeed.unlisted_route_ids(pricefeed.read_state(path))
        except (pricefeed.PriceSourceError, OSError):
            log.warning("registry: the price state file cannot be read; probe order by price")
            ids = frozenset()
        self._unlisted_cache = (stamp, ids)
        return ids

    # ------------------------------------------------------------------ timers

    async def _attest(self, w: WorkerRow, now: int) -> AttestationResult:
        rows = self.store.providers(w.worker_id)
        providers = tuple((p.provider, p.slots) for p in rows)
        subject = AttestationSubject(
            hotkey=w.hotkey,
            endpoint=w.endpoint,
            td_pubkey=w.td_pubkey,
            tls_spki_sha256=w.tls_spki_sha256,
            providers=providers,
            targets={p.provider: p.target for p in rows if p.target is not None},
        )
        result = await self.verifier.verify(subject, self.http)
        if result.ok and self.store.attested_twin(w.worker_id, w.td_pubkey) is not None:
            # One relay is one worker. The same TD registered under a second endpoint
            # would otherwise count twice wherever workers are counted. Only verified
            # workers are compared, so nobody can block a relay by naming its key first.
            result = AttestationResult(ok=False, reason=R_TWIN)
        # The verdict is about the keys in ``subject``; the store drops it if a
        # re-registration replaced them while the check ran.
        keys = {"td_pubkey": subject.td_pubkey, "tls_spki_sha256": subject.tls_spki_sha256}
        if result.unverifiable:
            applied = self.store.note_attestation_unjudged(w.worker_id, now, **keys)
        else:
            applied = self.store.record_attestation(
                w.worker_id,
                **keys,
                ok=result.ok,
                reason=result.reason,
                now=now,
                measurement=result.measurement,
                compose_hash=result.compose_hash,
                relay_version=result.relay_version,
            )
        if applied and result.ok and result.logging:
            self.store.set_logging(w.worker_id, result.logging)
        if applied and result.ok and result.document is not None and subject.td_pubkey:
            try:
                self.store.record_relay_attestation(
                    w.hotkey, subject.td_pubkey, result.document, result.tpm_intermediates, now
                )
            except Exception as e:  # noqa: BLE001 - the ledger then names no document for it
                log.error("registry: attestation document not kept (%s)", type(e).__name__)
        if not applied:
            log.info(
                "registry: worker %s re-registered with new keys during its attestation; "
                "the verdict on the old keys was discarded",
                w.worker_id,
            )
        return result

    async def refresh_chain(self, now: int) -> int:
        """Re-read every due miner's subnet registration at one finalized block."""
        due = [
            m
            for m in self.store.miners()
            if self.invited(m)
            and (
                m.chain_checked_at is None
                or now - m.chain_checked_at >= self.config.chain_interval_s
            )
        ]
        if not due:
            return 0

        def read() -> tuple[int, dict[str, int | None]]:
            head = self.chain.finalized_head()
            netuid = self.config.netuid
            return head.block, {
                m.hotkey: self.chain.uid_of(netuid, m.hotkey, head.block) for m in due
            }

        try:
            block, uids = await asyncio.to_thread(read)
        except Exception as e:  # last values keep ageing; see chain_max_age_s
            log.warning("registry: chain refresh failed: %s", type(e).__name__)
            return 0
        for m in due:
            self.store.record_chain(m.hotkey, uids[m.hotkey], block, now)
            if uids[m.hotkey] is None and m.uid is not None:
                log.info("registry: %s is no longer registered on the subnet", m.hotkey)
        return len(due)

    async def refresh_attestations(self, now: int) -> int:
        """Re-attest every due worker with a new nonce. A failure suspends the worker."""
        miners = {m.hotkey: m for m in self.store.miners()}
        due = []
        for w in self.store.workers():
            m = miners.get(w.hotkey)
            if m is None or w.admin_suspended or not self.invited(m) or m.uid is None:
                continue
            if not self.terms.accepted_by(m.accepted_terms_version):
                continue
            last = w.attest_checked_at
            if last is None or now - last >= self.config.attest_interval_s:
                due.append(w)
        gate = asyncio.Semaphore(4)

        async def one(w: WorkerRow) -> None:
            async with gate:
                try:
                    result = await self._attest(w, now)
                except AttestationConfigError:
                    raise
                except Exception as e:  # noqa: BLE001 - one worker must not stop the rest
                    # Nothing is recorded: its last verdict stands and keeps ageing.
                    log.error(
                        "registry: attesting worker %s errored: %s", w.worker_id, type(e).__name__
                    )
                    return
            if not result.ok:
                log.warning(
                    "registry: worker %s attestation %s: %s",
                    w.worker_id,
                    "not judged" if result.unverifiable else "FAILED, suspended",
                    result.reason,
                )

        await asyncio.gather(*(one(w) for w in due))
        return len(due)

    async def probe(self, now: int) -> ProbeReport:
        return await self.prober.run_due(now)

    # ------------------------------------------------------------------ snapshot

    def revoke_unapproved(self, now: int | None = None) -> list[str]:
        """Suspend every attested worker whose relay image is no longer on the verifier's
        approved list (it was taken off after the worker attested). Its attestation is
        marked failed with ``image_not_approved``, so it leaves the snapshot at once and
        must attest again, on an approved image, and pass its checks before it serves.
        A verifier without an image list (the mock) revokes nothing. Returns the ids."""
        check = getattr(self.verifier, "image_approved", None)
        if not callable(check):
            return []
        now = self.now() if now is None else now
        out = []
        for w in self.store.workers():
            if w.attest_state != ATTEST_OK or check(w.measurement, w.compose_hash):
                continue
            if self.store.record_attestation(
                w.worker_id,
                td_pubkey=w.td_pubkey,
                tls_spki_sha256=w.tls_spki_sha256,
                ok=False,
                reason=R_IMAGE_REVOKED,
                now=now,
            ):
                out.append(w.worker_id)
                log.warning(
                    "registry: worker %s runs a relay image that is no longer approved; suspended",
                    w.worker_id,
                )
        return out

    def build_snapshot(
        self, now: int | None = None, pool: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """The snapshot document: ACTIVE workers and their eligible routes. Workers on a
        relay image taken off the approved list are suspended first, so no snapshot
        ever names one."""
        now = self.now() if now is None else now
        self.revoke_unapproved(now)
        self.store.activate_due_offers(now)
        holds = {
            (h["worker_id"], h["provider"], h["product_id"]) for h in self.store.offer_holds(now)
        }
        docs = []
        for miner in self.store.miners():
            pairs = self._views(miner, now)
            views = [v for _, v, _ in pairs]
            routes_by_worker: dict[str, list] = {}
            for o in self.store.offers(miner.hotkey):
                st = evaluate(o, self.catalog, views, self.offer_policy)
                for r in st.routes:
                    if (r.worker_id, r.provider, r.product_id) in holds:
                        continue  # that one offer is held (``RegistryStore.hold_offer``)
                    routes_by_worker.setdefault(r.worker_id, []).append(r)
            for w, view, _state in pairs:
                if not view.active:
                    continue
                rows = self.store.providers(w.worker_id)
                bad = self._bad_targets(rows)
                if bad:
                    # A stored target that no longer fits the relay list's host rule (a
                    # list change): that provider's routes are not offered.
                    routes_by_worker[w.worker_id] = [
                        r for r in routes_by_worker.get(w.worker_id, []) if r.provider not in bad
                    ]
                provider_rows = {
                    "targets": {p.provider: p.target for p in rows if p.target is not None},
                    "logging": {p.provider: p.logging for p in rows if p.logging is not None},
                }
                docs.append(
                    snap.worker_document(
                        worker_id=w.worker_id,
                        hotkey=w.hotkey,
                        endpoint=w.endpoint,
                        tls_spki_sha256=w.tls_spki_sha256,
                        # The row's key is the one the attestation bound: a re-registration
                        # that changes it resets the worker to pending (not served).
                        td_pubkey=w.td_pubkey,
                        node_secret=self.store.node_secret(w.worker_id),
                        providers={name: pv.slots for name, pv in view.providers.items()},
                        routes=routes_by_worker.get(w.worker_id, []),
                        reliability=(w.rel_ok, w.rel_fail, w.rel_since),
                        targets=provider_rows.get("targets"),
                        logging=provider_rows.get("logging"),
                    )
                )
        return snap.snapshot_document(
            docs, written_at=now, catalog_sha256=self.catalog.sha256, pool=pool
        )

    def _bad_targets(self, rows: Sequence[Any]) -> set[str]:
        plan = self.prober.plan
        out = set()
        for p in rows:
            wire = plan.wire_for(p.provider) if plan is not None else None
            if wire is not None and wire.templated and wire.target_problem(p.target) is not None:
                log.warning(
                    "registry: provider %s's stored target does not fit; left out", p.provider
                )
                out.add(p.provider)
        return out

    def write_snapshot(self, now: int | None = None) -> None:
        if not self.config.snapshot_path:
            raise RuntimeError("no snapshot_path configured")
        now = self.now() if now is None else now
        snap.write_snapshot(self.config.snapshot_path, self.build_snapshot(now))
        self._last_snapshot = now

    # ------------------------------------------------------------------ the loop

    async def tick(self, now: int | None = None) -> None:
        """One round of everything that runs on a timer."""
        now = self.now() if now is None else now
        for inc in self.store.activate_due_offers(now):
            log.info(
                "registry: price increase active for %s %s via %s; %d workers' counters reset",
                inc.hotkey,
                inc.model,
                inc.provider,
                len(inc.workers_reset),
            )
        await self.refresh_chain(now)
        await self.refresh_attestations(now)
        await self.probe(now)
        if (
            self.config.snapshot_path
            and now - self._last_snapshot >= self.config.snapshot_interval_s
        ):
            self.write_snapshot(now)

    async def run_forever(self, stop: asyncio.Event) -> None:
        """The control loop. A configuration error stops it; anything else is logged by
        type (never by message, which can carry a URL) and the loop goes on."""
        self.verifier_ready()
        while not stop.is_set():
            try:
                await self.tick()
            except AttestationConfigError:
                raise
            except Exception as e:  # noqa: BLE001
                log.error("registry: tick failed: %s", type(e).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.config.tick_s)
            except TimeoutError:
                pass

    def verifier_ready(self) -> None:
        ready = getattr(self.verifier, "ensure_ready", None)
        if callable(ready):
            ready()


# ---------------------------------------------------------------------- HTTP


def _refuse_float(text: str) -> Any:
    raise ValueError("float")


async def _read_json(request: Request, limit: int) -> Any:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise RegistryError(413, "body_too_large", f"the body is larger than {limit} bytes")
    try:
        raw = await read_body(request, limit)  # bounded in time too (review 7)
    except BodyTooLarge:
        raise RegistryError(
            413, "body_too_large", f"the body is larger than {limit} bytes"
        ) from None
    except BodyTimeout:
        raise RegistryError(
            408,
            CODE_BODY_TIMEOUT,
            "the body did not arrive in time",
            headers={"connection": "close"},  # the unread rest is never a next request
        ) from None
    try:
        return json.loads(raw, parse_float=_refuse_float, parse_constant=_refuse_float)
    except (ValueError, RecursionError) as e:  # JSONDecodeError, bad UTF-8, deep nesting
        raise RegistryError(
            400, "invalid_body", "the body must be JSON with integer numbers only"
        ) from e


def registry_routes(registry: Registry) -> list[Route]:
    """The registry's Starlette routes, for the control app to mount."""

    cfg = registry.config

    def client_address(request: Request) -> str:
        if cfg.client_address_header:
            forwarded = request.headers.get(cfg.client_address_header, "")
            last = forwarded.rsplit(",", 1)[-1].strip()
            if last:
                return last
        return request.client.host if request.client is not None else "unknown"

    def guarded(fn, scope: str, limit: int):
        async def endpoint(request: Request) -> Response:
            try:
                registry.limiter.check(scope, client_address(request), limit, cfg.rate_window_s)
                status, body = await fn(request)
            except RegistryError as e:
                return json_response(e.status, e.body(), e.headers or None)
            except Exception as e:  # noqa: BLE001 - never a traceback with a body in it
                log.error("registry: %s failed: %s", fn.__name__, type(e).__name__)
                err = RegistryError(500, "internal_error", "the registry could not answer")
                return json_response(500, err.body())
            return json_response(status, body)

        return endpoint

    limit = registry.config.max_body_bytes

    async def post_worker(request: Request):
        return await registry.register_worker(await _read_json(request, limit))

    async def post_offer(request: Request):
        return await registry.submit_offer(await _read_json(request, limit))

    async def delete_offer(request: Request):
        body = await _read_json(request, limit)
        provider = request.path_params["provider"]
        model = request.path_params["model"]
        return await registry.withdraw_offer(provider, model, body)

    async def get_miner(request: Request):
        hotkey = request.path_params["hotkey"]
        try:
            ss58_decode(hotkey)
        except KeyError_ as e:
            raise RegistryError(400, "bad_hotkey", "not an SS58 address") from e
        if registry.authenticate_status(hotkey, request.headers):
            return 200, registry.miner_status(hotkey)
        return 200, registry.public_status(hotkey)

    async def get_terms(request: Request):
        return 200, registry.terms.public()

    write = ("write_address", cfg.write_rate_per_address)
    status = ("status_address", cfg.status_rate_per_address)
    return [
        Route("/registry/v1/workers", guarded(post_worker, *write), methods=["POST"]),
        Route("/registry/v1/offers", guarded(post_offer, *write), methods=["POST"]),
        Route(
            "/registry/v1/offers/{provider}/{model:path}",
            guarded(delete_offer, *write),
            methods=["DELETE"],
        ),
        Route("/registry/v1/miners/{hotkey}", guarded(get_miner, *status), methods=["GET"]),
        Route("/registry/v1/terms", guarded(get_terms, *status), methods=["GET"]),
    ]


# Generic statuses a whole provider (or a relay) can answer for every model (2026-12-21
# review): an outage, a relay's own error, a bad-key 400 from some makers.
GENERIC_FAULTS = frozenset({"http_400", "http_422", "http_500", "http_502", "http_503", "http_504"})
DOWN_MODELS = 3  # this many different models failing the same way: the provider looks down


def _passing(row: Mapping[str, Any]) -> bool:
    """A model check row whose latest check passed."""
    return row["fail_streak"] == 0 and (row["state"] == HEALTHY or row["ok_streak"] > 0)


def _duration(seconds: int) -> str:
    """``600`` -> ``"10 minutes"``; ``45`` -> ``"45 seconds"``; ``7200`` -> ``"2 hours"``."""
    if seconds % 3600 == 0 and seconds >= 3600:
        n, unit = seconds // 3600, "hour"
    elif seconds % 60 == 0 and seconds >= 60:
        n, unit = seconds // 60, "minute"
    else:
        n, unit = seconds, "second"
    return f"{n} {unit}{'' if n == 1 else 's'}"
