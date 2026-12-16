"""Is this relay genuine? Attestation of a miner's relay, and the TLS key pin that ties
every later connection to the attested machine.

What is checked, in order (``verify``):

1. ``GET <endpoint>/attestation/info?nonce=<fresh random hex>`` over a connection pinned
   to the TLS key the miner registered. The answer must match the ``attestation_info``
   schema.
2. The binding. The answer must name the registering hotkey, the registered TD key, the
   registered TLS key and OUR nonce, and its ``report_data`` must equal
   ``contracts.relay.report_data`` computed from the values the gateway holds (never from
   the ones the relay sent). A relay cannot be registered under another hotkey, cannot
   present a TLS key the TD did not vouch for, and cannot answer with an old quote.
3. The slots the miner registered must be slots the relay says it has.
4. The quote (the real verifier only), by composing the subnet's building blocks:
   unwrap the envelope (its TPM half is checked there), parse the quote, refuse a debug
   TD, verify the DCAP signature chain, require the measurement to be an approved relay
   image, replay the event log against the runtime measurement register and require the
   approved compose hash in it, and last require the quote's own ``report_data`` to be the
   value from step 2.

Two verifiers implement ``AttestationVerifier``:

- ``TdxAttestationVerifier``: all four steps. The subnet package (``fugal_subnet.tee``) is
  installed only in the control process's environment, so it is imported lazily, at
  ``ensure_ready`` or the first ``verify``.
- ``MockAttestationVerifier``: steps 1 to 3 only, for tests and the offline rehearsal. It
  refuses to be constructed against finney, so it can never run on mainnet.

The ``attestation`` object
--------------------------
The frozen schema says only that ``attestation`` is an object. This module reads it as
``{"kind": "tdx", "quote": "<hex>", "tpm_intermediates": ["<hex>", ...]}`` where ``quote``
is the bytes the subnet's ``unwrap_attestation`` takes (a bare TDX quote or a dstack
attestation blob) and ``tpm_intermediates`` is optional. A mock relay sends
``{"kind": "mock"}``. The real verifier refuses any kind but ``tdx``.

TLS pinning
-----------
A relay's TLS key is made inside the TD and its certificate is self-signed, so a CA chain
proves nothing about it. What identifies it is the SHA-256 of its SubjectPublicKeyInfo,
which the quote's ``report_data`` covers. ``PinnedTransport`` is an httpx transport that
checks that hash right after the TLS handshake and before one byte of the request (which
carries the node secret) is written. It refuses plain http.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import ssl
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Protocol

import httpcore
import httpx
import jsonschema

from fugal_gateway import schemas
from fugal_gateway.chain.keys import KeyError_, ss58_decode
from fugal_gateway.chain.reader import FINNEY_GENESIS, ChainReader
from fugal_gateway.contracts import relay

from .netcheck import CheckedAddressBackend, Resolver

log = logging.getLogger("fugal_gateway.registry")

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
NONCE_BYTES = 32
MAX_INFO_BYTES = 2 * 1024 * 1024
MAX_TPM_INTERMEDIATES = 8
MAX_TPM_CERT_HEX = 16384
PIN_MISMATCH = "the relay's TLS key is not the pinned key"

# Reasons a verdict can carry. Stable strings: they are stored and shown to the miner.
R_UNREACHABLE = "relay_unreachable"
R_TLS_PIN = "tls_key_mismatch"
R_BAD_INFO = "attestation_info_malformed"
R_BIND_HOTKEY = "binding_names_another_hotkey"
R_BIND_TD = "binding_names_another_td_key"
R_BIND_TLS = "binding_names_another_tls_key"
R_NONCE = "nonce_mismatch"
R_REPORT_DATA = "report_data_mismatch"
R_SLOTS = "registered_slots_not_on_relay"
R_NOT_TDX = "attestation_is_not_a_tdx_quote"
R_ENVELOPE = "attestation_envelope_rejected"
R_QUOTE = "quote_unparseable"
R_DEBUG = "debug_td"
R_DCAP = "dcap_verification_failed"
R_COLLATERAL = "collateral_unavailable"
R_MEASUREMENT = "measurement_not_approved"
R_BARE_BASE = "approved_entry_has_no_compose_hash"
R_NO_EVENT_LOG = "no_event_log"
R_EVENT_LOG = "event_log_malformed"
R_RTMR = "event_log_does_not_match_rtmr3"
R_COMPOSE = "compose_hash_not_approved"
# The image was approved when the worker attested, and has been taken off the list since.
R_IMAGE_REVOKED = "image_not_approved"
R_QUOTE_REPORT_DATA = "quote_report_data_mismatch"
R_TWIN = "td_key_already_registered_as_another_worker"
# A provider's bound target in the attestation document differs from the registered one
# (or one side has a target the other lacks).
R_TARGET = "provider_target_differs_from_registration"


class AttestationConfigError(RuntimeError):
    """The verifier itself is misconfigured (a missing package, a bad approved list, the
    mock on mainnet). Never a statement about a miner."""


class SpkiMismatch(Exception):
    """A certificate whose public key is not the pinned one."""


# --------------------------------------------------------------------------- TLS pin


def spki_sha256(cert_der: bytes) -> str:
    """Lower-case hex SHA-256 of a DER certificate's SubjectPublicKeyInfo."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    cert = x509.load_der_x509_certificate(cert_der)
    spki = cert.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).hexdigest()


def check_spki(cert_der: bytes | None, expected_sha256: str) -> None:
    """Raise ``SpkiMismatch`` unless the certificate's key is the pinned one."""
    if not cert_der:
        raise SpkiMismatch("the peer sent no certificate")
    try:
        actual = spki_sha256(cert_der)
    except Exception as e:  # a certificate that does not parse is not the pinned one
        raise SpkiMismatch("the peer certificate does not parse") from e
    if not hmac.compare_digest(actual, expected_sha256.lower()):
        raise SpkiMismatch("the peer certificate's key is not the pinned key")


def pinned_ssl_context() -> ssl.SSLContext:
    """A client context that accepts any certificate at the handshake. It is only ever
    used under ``PinnedTransport``, which checks the key before any request is sent."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class _PinnedStream(httpcore.AsyncNetworkStream):
    def __init__(self, inner: httpcore.AsyncNetworkStream, pin: str) -> None:
        self._inner = inner
        self._pin = pin

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._inner.read(max_bytes, timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._inner.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._inner.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        tls = await self._inner.start_tls(ssl_context, server_hostname, timeout)
        try:
            ssl_object = tls.get_extra_info("ssl_object")
            der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
            check_spki(der, self._pin)
        except SpkiMismatch as e:
            await tls.aclose()
            raise httpcore.ConnectError(PIN_MISMATCH) from e
        return tls

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, pin: str, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._pin = pin
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = await self._inner.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _PinnedStream(stream, self._pin)

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("a pinned relay connection is TCP only")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedTransport(httpx.AsyncBaseTransport):
    """An httpx transport for ONE relay: every connection must present the certificate
    key whose SPKI SHA-256 is ``tls_spki_sha256``, or it is closed before any request
    byte is written (``httpx.ConnectError``, message ``PIN_MISMATCH``).

        client = httpx.AsyncClient(transport=PinnedTransport(worker.tls_spki_sha256))

    No proxy, no environment trust, HTTP/1.1, https only.
    """

    def __init__(
        self,
        tls_spki_sha256: str,
        *,
        limits: httpx.Limits | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        pin = tls_spki_sha256.lower() if isinstance(tls_spki_sha256, str) else ""
        if not _HEX64.fullmatch(pin):
            raise ValueError("tls_spki_sha256 must be 64 hex characters")
        self.tls_spki_sha256 = pin
        limits = limits or httpx.Limits(max_connections=20, max_keepalive_connections=10)
        ctx = pinned_ssl_context()
        self._inner = httpx.AsyncHTTPTransport(verify=ctx, trust_env=False, limits=limits)
        if not hasattr(self._inner, "_pool"):  # the one private name this relies on
            raise RuntimeError("this httpx version has no replaceable connection pool")
        # Same pool httpx would build, with the pin-checking network backend under it.
        self._inner._pool = httpcore.AsyncConnectionPool(
            ssl_context=ctx,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=_PinnedBackend(pin, network_backend),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https":
            raise httpx.UnsupportedProtocol("a relay is only ever called over https")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def is_pin_mismatch(exc: BaseException) -> bool:
    return isinstance(exc, httpx.ConnectError) and PIN_MISMATCH in str(exc)


class RelayHttp(Protocol):
    """How the registry reaches a relay. The real one pins; tests pass a fake."""

    def client(self, endpoint: str, tls_spki_sha256: str) -> httpx.AsyncClient:
        """A new client for that relay, with ``base_url`` set. The caller closes it."""


class PinnedRelayHttp:
    """How the control process reaches relays (attestation refreshes and probes).

    Every connection goes through the same path the serving side uses: the relay's name
    is resolved, every address is checked to be public, and the socket is opened to a
    checked address by number (``netcheck.CheckedAddressBackend``), under the TLS key
    pin. A miner that repoints its registered name at an internal address after
    registration gets the generic refusal, and nothing internal is ever dialled, so the
    publicly readable failure reason cannot be used to scan the gateway's network.

    ``resolver`` and ``allow_private`` are the registry's own (tests and the offline
    rehearsal only allow private addresses); ``network_backend`` is the socket layer
    under the check (tests pass one that records or refuses dials)."""

    def __init__(
        self,
        timeout_s: float = 10.0,
        *,
        resolver: Resolver | None = None,
        allow_private: bool = False,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._timeout = timeout_s
        self.resolver = resolver
        self.allow_private = allow_private
        self._network_backend = network_backend

    def client(self, endpoint: str, tls_spki_sha256: str) -> httpx.AsyncClient:
        checked = CheckedAddressBackend(
            resolver=self.resolver, allow_private=self.allow_private, inner=self._network_backend
        )
        return httpx.AsyncClient(
            base_url=endpoint,
            transport=PinnedTransport(tls_spki_sha256, network_backend=checked),
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,
        )


# --------------------------------------------------------------------------- verdicts


@dataclass(frozen=True)
class AttestationSubject:
    """What the gateway holds about a worker: the registering hotkey and the keys it
    registered. Every check compares the relay's answer against THESE values."""

    hotkey: str
    endpoint: str
    td_pubkey: str
    tls_spki_sha256: str
    providers: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # provider -> the target row the miner registered (equal to the attested one, or the
    # attestation fails with R_TARGET).
    targets: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class AttestationResult:
    ok: bool
    reason: str = ""
    # The verifier's own infrastructure failed, so the relay was never judged. Never
    # set for anything a relay's bytes could cause.
    unverifiable: bool = False
    measurement: str = ""
    compose_hash: str = ""
    relay_version: str = ""
    mock: bool = False
    # provider -> the logging row the relay reported ({"state", "checked_at"[, "models"]}).
    logging: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # Receipts version 2: the attestation document as the relay returned it (unmodified)
    # and the TPM intermediates the check used (hex DER), for the ledger's relays.jsonl.
    document: Mapping[str, Any] | None = None
    tpm_intermediates: tuple[str, ...] = ()


def _fail(reason: str) -> AttestationResult:
    return AttestationResult(ok=False, reason=reason)


class AttestationVerifier(Protocol):
    mock: bool

    async def verify(self, subject: AttestationSubject, http: RelayHttp) -> AttestationResult:
        """Challenge the relay with a fresh nonce and judge its answer. Never raises for
        anything the relay did; raises ``AttestationConfigError`` for our own setup."""


async def _get_capped(client: httpx.AsyncClient, path: str, params: Mapping[str, str]) -> bytes:
    """GET with a size cap, so a relay cannot make the control process buffer gigabytes."""
    async with client.stream("GET", path, params=params) as resp:
        if resp.status_code != 200:
            raise httpx.HTTPStatusError("not 200", request=resp.request, response=resp)
        chunks: list[bytes] = []
        size = 0
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > MAX_INFO_BYTES:
                raise ValueError("attestation info is too large")
            chunks.append(chunk)
        return b"".join(chunks)


class _VerifierBase:
    """Steps 1 to 3, shared by both verifiers. ``_check_quote`` is step 4."""

    mock = False

    async def verify(self, subject: AttestationSubject, http: RelayHttp) -> AttestationResult:
        self.ensure_ready()
        nonce = secrets.token_bytes(NONCE_BYTES)
        try:
            hotkey_pub = ss58_decode(subject.hotkey)
            td_pub = bytes.fromhex(subject.td_pubkey)
            tls_hash = bytes.fromhex(subject.tls_spki_sha256)
            expected = relay.report_data(hotkey_pub, td_pub, tls_hash, nonce)
        except (KeyError_, ValueError):
            return _fail(R_BAD_INFO)  # a registration this malformed never gets here

        try:
            async with http.client(subject.endpoint, subject.tls_spki_sha256) as client:
                raw = await _get_capped(client, relay.ATTESTATION_PATH, {"nonce": nonce.hex()})
        except httpx.HTTPError as e:
            return _fail(R_TLS_PIN if is_pin_mismatch(e) else R_UNREACHABLE)
        except ValueError:
            return _fail(R_BAD_INFO)
        except Exception as e:  # noqa: BLE001 - an endpoint the client cannot even dial
            log.warning("registry: attestation fetch failed: %s", type(e).__name__)
            return _fail(R_UNREACHABLE)
        try:
            info = json.loads(raw)
            schemas.validate("attestation_info", info)
        except (ValueError, jsonschema.ValidationError):
            return _fail(R_BAD_INFO)

        # The binding: what the relay says, against what the gateway holds.
        if info["hotkey"] != subject.hotkey:
            return _fail(R_BIND_HOTKEY)
        if info["td_pubkey"] != subject.td_pubkey:
            return _fail(R_BIND_TD)
        if info["tls_spki_sha256"] != subject.tls_spki_sha256:
            return _fail(R_BIND_TLS)
        if not hmac.compare_digest(info["nonce"], nonce.hex()):
            return _fail(R_NONCE)
        if not hmac.compare_digest(info["report_data"], expected.hex()):
            return _fail(R_REPORT_DATA)

        on_relay = {(p["provider"], slot) for p in info["providers"] for slot in p.get("slots", ())}
        registered = {(p, slot) for p, slots in subject.providers for slot in slots}
        if not registered <= on_relay:
            return _fail(R_SLOTS)
        # Each registered provider's target must be exactly the attested one (served over
        # the TLS key the quote binds), both present or both absent.
        attested_targets = {p["provider"]: p.get("target") for p in info["providers"]}
        for name, _slots in subject.providers:
            mine = subject.targets.get(name)
            theirs = attested_targets.get(name)
            if (mine is None) != (theirs is None) or (
                mine is not None and dict(mine) != dict(theirs)
            ):
                return _fail(R_TARGET)
        logging_rows = {
            p["provider"]: p["logging"]
            for p in info["providers"]
            if isinstance(p.get("logging"), dict)
        }

        result = await self._check_quote(info["attestation"], expected)
        if result.ok:
            version = info["relay_version"]
            return AttestationResult(
                ok=True,
                measurement=result.measurement,
                compose_hash=result.compose_hash,
                relay_version=version if isinstance(version, str) else "",
                mock=self.mock,
                logging=logging_rows,
                document=info,
                tpm_intermediates=result.tpm_intermediates,
            )
        return result

    def ensure_ready(self) -> None:
        return None

    async def _check_quote(self, attestation: Mapping[str, Any], expected: bytes):
        raise NotImplementedError


def _same_genesis(a: str, b: str) -> bool:
    return a.lower().removeprefix("0x") == b.lower().removeprefix("0x")


class MockAttestationVerifier(_VerifierBase):
    """No quote checks: the binding only. For tests and the offline rehearsal.

    It cannot exist on mainnet: construction reads the chain's genesis hash and refuses
    finney's. A chain that cannot be read is also a refusal (the call raises).
    """

    mock = True

    def __init__(self, chain: ChainReader) -> None:
        genesis = chain.genesis_hash()
        if not isinstance(genesis, str) or not genesis:
            raise AttestationConfigError("the chain did not report a genesis hash")
        if _same_genesis(genesis, FINNEY_GENESIS):
            raise AttestationConfigError(
                "mock attestation refuses to run against finney (mainnet): it checks no quote"
            )
        log.warning("registry: MOCK attestation in use; relays are NOT verified as TDX")

    async def _check_quote(self, attestation: Mapping[str, Any], expected: bytes):
        return AttestationResult(ok=True, mock=True)


_BLOCKS = (
    "unwrap_attestation",
    "parse_quote",
    "td_is_debug",
    "verify_dcap",
    "measurement_id",
    "replay_event_log",
    "extract_report_data",
    "parse_approved",
    "CollateralUnavailable",
)


# The DCAP library the subnet's quote verifier calls, pinned exactly as the subnet's `tee`
# extra pins it (deploy/requirements-attest.txt). The subnet imports it only when a quote is
# verified, so without this check a control process starts, passes --check, and then fails
# every miner registration (testnet rehearsal R3, 2026-12-03: HTTP 500 on each).
DCAP_QVL_PIN = "0.6.3"


def check_dcap_qvl() -> None:
    """Refuse (AttestationConfigError, one plain sentence) unless ``dcap_qvl`` imports and is
    the pinned version."""
    try:
        import dcap_qvl  # noqa: F401
    except ImportError as e:
        raise AttestationConfigError(
            f"real attestation needs dcap-qvl=={DCAP_QVL_PIN} in this environment (pip install "
            "-r deploy/requirements-attest.txt); without it every quote check fails"
        ) from e
    from importlib.metadata import PackageNotFoundError, version

    try:
        found = version("dcap-qvl")
    except PackageNotFoundError:
        found = "unknown"
    if found != DCAP_QVL_PIN:
        raise AttestationConfigError(
            f"dcap-qvl is {found}, but the subnet's verifier is pinned to {DCAP_QVL_PIN} "
            "(deploy/requirements-attest.txt): install that version"
        )


def _load_subnet_blocks() -> SimpleNamespace:
    """The subnet's verification building blocks. Imported here and nowhere else."""
    try:
        from fugal_subnet.tee import verify as v
    except ImportError as e:
        raise AttestationConfigError(
            "real attestation needs the subnet package (fugal_subnet.tee); it is installed "
            "only in the control process's environment"
        ) from e
    check_dcap_qvl()
    missing = [n for n in _BLOCKS if not hasattr(v, n)]
    if missing:
        raise AttestationConfigError(f"fugal_subnet.tee.verify lacks {', '.join(missing)}")
    try:
        from fugal_subnet.tee import provision
    except ImportError as e:
        raise AttestationConfigError("fugal_subnet.tee.provision is missing") from e
    if not hasattr(provision, "operator_tpm_chain"):
        raise AttestationConfigError("fugal_subnet.tee.provision lacks operator_tpm_chain")
    return SimpleNamespace(
        **{n: getattr(v, n) for n in _BLOCKS}, operator_tpm_chain=provision.operator_tpm_chain
    )


class TdxAttestationVerifier(_VerifierBase):
    """The real verifier. ``approved`` is the approved relay list: entries of
    ``<base measurement>:<compose hash>``, 64 hex characters each. A bare base (an image
    with no application pinned) is refused when the list is loaded and again at use.

    ``blocks`` replaces the subnet functions with stand-ins (tests only).
    """

    mock = False

    def __init__(
        self,
        approved: Iterable[str],
        *,
        pccs_url: str | None = None,
        blocks: Any = None,
        allow_empty: bool = False,
    ) -> None:
        # allow_empty: the signed approved list (D7) may not have been pushed yet; the
        # verifier then starts with no image approved, admits nobody, and takes the list
        # when it arrives (reload_approved). A plain file must never be empty.
        self._allow_empty = allow_empty
        self._entries = [str(e) for e in approved]
        self._pccs_url = pccs_url
        self._blocks = blocks
        self._approved: dict[str, set[str]] | None = None

    def ensure_ready(self) -> None:
        """Import the subnet package and parse the approved list. Call at startup so a
        bad setup stops the process instead of failing every relay."""
        if self._approved is not None:
            return
        b = self._blocks
        if b is None:
            b = _load_subnet_blocks()
            if not self._pccs_url:
                try:
                    from fugal_subnet.config import TEE_PCCS_URL
                except ImportError as e:
                    raise AttestationConfigError("fugal_subnet.config is missing") from e
                self._pccs_url = (TEE_PCCS_URL or "").strip() or None
            if not self._pccs_url:
                raise AttestationConfigError("no PCCS URL configured for DCAP collateral")
        try:
            approved = b.parse_approved(self._entries, require_app=True)
        except ValueError as e:
            raise AttestationConfigError(f"approved relay list: {e}") from e
        if not approved and not self._allow_empty:
            raise AttestationConfigError("the approved relay list is empty")
        self._blocks = b
        self._approved = {k: set(v) for k, v in approved.items()}

    def reload_approved(self, entries: Iterable[str]) -> bool:
        """Replace the approved list while running (an operator revoking an image must
        not need a restart). The new list is parsed first: a bad or empty one raises
        ``AttestationConfigError`` and the old list stays in force. Returns whether the
        list changed. A quote check already running finishes against the list it read."""
        self.ensure_ready()
        b = self._blocks
        assert b is not None
        listed = [str(e) for e in entries]
        try:
            approved = b.parse_approved(listed, require_app=True)
        except ValueError as e:
            raise AttestationConfigError(f"approved relay list: {e}") from e
        if not approved:
            raise AttestationConfigError("the approved relay list is empty")
        new = {k: set(v) for k, v in approved.items()}
        changed = new != self._approved
        self._entries, self._approved = listed, new  # one assignment each: no torn reads
        return changed

    def image_approved(self, measurement: str, compose_hash: str) -> bool:
        """Whether a worker that attested with this image may still serve: the base
        measurement is listed with this compose hash pinned."""
        apps = (self._approved or {}).get(measurement)
        if not apps or not isinstance(compose_hash, str) or not _HEX64.fullmatch(compose_hash):
            return False
        return compose_hash in apps

    async def _check_quote(self, attestation: Mapping[str, Any], expected: bytes):
        return await asyncio.to_thread(self._verify_quote, attestation, expected)

    def _verify_quote(self, attestation: Mapping[str, Any], expected: bytes) -> AttestationResult:
        """Step 4. Blocking (DCAP fetches collateral), so it runs in a thread.

        Everything the relay controls returns a verdict. Only our own setup raises.
        """
        b, approved = self._blocks, self._approved
        assert b is not None and approved is not None  # ensure_ready ran

        if attestation.get("kind") != "tdx":
            return _fail(R_NOT_TDX)
        quote_hex = attestation.get("quote")
        inter_hex = attestation.get("tpm_intermediates", [])
        if (
            not isinstance(quote_hex, str)
            or not isinstance(inter_hex, list)
            or len(inter_hex) > MAX_TPM_INTERMEDIATES
            or any(not isinstance(c, str) or len(c) > MAX_TPM_CERT_HEX for c in inter_hex)
        ):
            return _fail(R_ENVELOPE)
        try:
            blob = bytes.fromhex(quote_hex)
            intermediates = [bytes.fromhex(c) for c in inter_hex]
        except ValueError:
            return _fail(R_ENVELOPE)

        # Every step below reads bytes the relay chose. Whatever they make a building
        # block raise is a verdict on the relay, never an exception out of here: one
        # relay must not be able to stop the refresh of all the others. The exceptions
        # are our own setup (a missing library) and our own outage (collateral).

        # 1. Unwrap. The envelope's TPM half is verified, and bound to this quote, here.
        #    A relay sends no TPM intermediates, so without them the chain is built the
        #    operator's way (subnet ``provision.operator_tpm_chain``): vendored issuers,
        #    else fetched from Google's CA addresses only. That MAY USE THE NETWORK; this
        #    runs in a worker thread. It returns [] when no chain can be built, and then
        #    the unwrap refuses exactly as before. Nothing fetched is believed unless it
        #    chains to the pinned root by signature.
        try:
            chain = intermediates or b.operator_tpm_chain(blob)
        except ImportError as e:
            raise AttestationConfigError("attestation verification is not installed") from e
        except Exception:  # noqa: BLE001 - a blob that breaks the chain builder
            chain = []
        try:
            quote_bytes, events = b.unwrap_attestation(blob, extra_certs=chain or None)
        except ImportError as e:
            raise AttestationConfigError("attestation verification is not installed") from e
        except Exception:  # noqa: BLE001
            return _fail(R_ENVELOPE)
        # 2. Parse.
        try:
            quote = b.parse_quote(quote_bytes)
        except Exception:  # noqa: BLE001
            return _fail(R_QUOTE)
        # 3. A debug TD's host can read and change it; nothing it attests is evidence.
        try:
            debug = bool(b.td_is_debug(quote))
        except Exception:  # noqa: BLE001
            return _fail(R_QUOTE)
        if debug:
            return _fail(R_DEBUG)
        # 4. The DCAP signature chain.
        try:
            dcap_ok = b.verify_dcap(quote_bytes, pccs_url=self._pccs_url)
        except ImportError as e:  # ours: dcap-qvl is not installed
            raise AttestationConfigError("DCAP verification is not installed") from e
        except b.CollateralUnavailable:
            return AttestationResult(ok=False, reason=R_COLLATERAL, unverifiable=True)
        except Exception:  # noqa: BLE001
            return _fail(R_DCAP)
        if dcap_ok is not True:
            return _fail(R_DCAP)
        # 5. The image that booted is an approved relay image, with an application pinned.
        try:
            measured = b.measurement_id(quote)
        except Exception:  # noqa: BLE001
            return _fail(R_QUOTE)
        apps = approved.get(measured)
        if apps is None:
            return _fail(R_MEASUREMENT)
        apps = {a for a in apps if _HEX64.fullmatch(a)}
        if not apps:
            return _fail(R_BARE_BASE)
        # 6. The application: replay the log, match the register the CPU signed, and only
        #    then read the compose hash out of it.
        if not events:
            return _fail(R_NO_EVENT_LOG)
        try:
            replayed, seen = b.replay_event_log(events, imr=3)
        except Exception:  # noqa: BLE001
            return _fail(R_EVENT_LOG)
        if not isinstance(replayed, str) or replayed != quote.rtmr3:
            return _fail(R_RTMR)
        compose = seen.get("compose-hash", b"")
        compose_hex = compose.hex() if isinstance(compose, bytes | bytearray) else ""
        if compose_hex not in apps:
            return _fail(R_COMPOSE)
        # 7. The quote itself carries the binding the relay claimed.
        try:
            in_quote = bytes(b.extract_report_data(quote_bytes))
        except Exception:  # noqa: BLE001
            return _fail(R_QUOTE)
        if not hmac.compare_digest(in_quote, expected):
            return _fail(R_QUOTE_REPORT_DATA)
        return AttestationResult(
            ok=True,
            measurement=measured,
            compose_hash=compose_hex,
            tpm_intermediates=tuple(c.hex() for c in (chain or ())),
        )
