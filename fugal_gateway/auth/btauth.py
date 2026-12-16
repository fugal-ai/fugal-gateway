"""``btauth/1``: requests signed by a Bittensor hotkey.

What we accept:

- **sr25519 only.** Every sender is trusted as sr25519 by server policy, never by what the
  request says. A request carrying ``X-Bittensor-Crypto`` (ed25519, hashed or anything
  else) is refused; ed25519 and hashed hotkeys cannot sign in here.
- **Raw or wallet-wrapped signatures.** A signature over the exact payload, or over
  ``<Bytes>payload</Bytes>`` (Polkadot-JS ``signRaw``). The specification lets a verifier
  tolerate the wrapped form (the reference SDK does) and forbids producing it; our signer
  only produces the raw form.
- **Bound requests only.** ``X-Bittensor-Receiver`` must be this service's hotkey.

The wire format is the chain's own (subtensor tag v493, ``docs/guides/signed-requests.mdx``,
section "The wire format (btauth/1)"). A customer who spent gamma at this gateway's service
hotkey signs each request with the hotkey that spent it, naming the service hotkey as the
receiver. A verified request becomes a ``Principal`` of kind ``HOTKEY`` whose ``user_id``
is the sender's SS58 address.

Headers (names case-insensitive, values exact)::

    X-Bittensor-Version    "1"
    X-Bittensor-Hotkey     sender hotkey, ss58
    X-Bittensor-Receiver   receiver hotkey, ss58 (required here: unbound requests refused)
    X-Bittensor-Nonce      unix time in nanoseconds, decimal
    X-Bittensor-Crypto     omitted for sr25519 (the only scheme accepted here)
    X-Bittensor-Signature  "0x" + lowercase hex

Signed payload: these eight lines joined by ``\\n``, no trailing newline, UTF-8::

    btauth/1
    sr25519
    <METHOD, uppercase>
    <request target: path plus ?query, percent-encoded, exactly as sent>
    <sha256 of the raw body bytes, lowercase hex>
    <nonce, decimal>
    <sender ss58>
    <receiver ss58, or "-" if unbound>

Verification order is the specification's: shape, receiver, freshness, signature, replay.
The nonce store is consulted only after the signature verifies, so unauthenticated traffic
cannot fill it.

Choices made here, where the specification leaves room:

- **Scheme.** Every sender is trusted as sr25519 (server-owned policy, never read from the
  request). A request carrying ``X-Bittensor-Crypto`` (ed25519 or a hashed key) is refused
  at the shape step. Ed25519 and hashed hotkeys are not supported.
- **Wallet-wrapped signatures.** ``chain.keys.verify_sr25519`` also accepts a signature over
  ``<Bytes>payload</Bytes>`` (Polkadot-JS ``signRaw``). The specification says the reference
  SDK verifier tolerates that form and other implementations "are not required to accept"
  it, so accepting it is allowed; the signer here never produces it.
- **Nonce text.** The nonce must be canonical decimal digits (no sign, spaces or leading
  zeros), so the text that was signed and the integer checked for freshness are the same.
- **Duplicate headers.** Two values for one ``X-Bittensor-*`` header are refused.

Error messages are safe to return to the unauthenticated caller. Nothing here logs a header
value or a body.
"""

from __future__ import annotations

import hashlib
import heapq
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import sr25519

from fugal_gateway.chain import keys
from fugal_gateway.contracts.types import Principal, PrincipalKind

PROTOCOL = "btauth/1"
VERSION = "1"
SCHEME_SR25519 = "sr25519"
KNOWN_SCHEMES = frozenset({"sr25519", "ed25519", "hashed", "hashed-ed25519"})
UNBOUND_RECEIVER = "-"

H_VERSION = "X-Bittensor-Version"
H_HOTKEY = "X-Bittensor-Hotkey"
H_RECEIVER = "X-Bittensor-Receiver"
H_NONCE = "X-Bittensor-Nonce"
H_CRYPTO = "X-Bittensor-Crypto"
H_SIGNATURE = "X-Bittensor-Signature"
_HEADERS = (H_VERSION, H_HOTKEY, H_RECEIVER, H_NONCE, H_CRYPTO, H_SIGNATURE)
_LOWER = {h.lower(): h for h in _HEADERS}

# The specification's defaults: at most 10 s old, at most 2 s in the future.
DEFAULT_MAX_AGE_S = 10
DEFAULT_ALLOWED_SKEW_S = 2

NS = 1_000_000_000
_NONCE_RE = re.compile(r"^(0|[1-9][0-9]*)$")
_SIG_RE = re.compile(r"^0x[0-9a-f]{128}$")


# --------------------------------------------------------------------------- errors


class AuthError(Exception):
    """A request that is not a valid btauth/1 request for this service. The message is
    safe to return to the caller; the app answers 401."""

    status = 401


class MalformedAuth(AuthError):
    """A required header is missing or unparseable, or the version or scheme is wrong."""


class WrongReceiver(AuthError):
    """The request is not addressed to this service's hotkey (or is unbound)."""


class StaleRequest(AuthError):
    """The nonce is outside the freshness window."""


class ReplayedRequest(AuthError):
    """This (hotkey, nonce) pair was already accepted within the window."""


class BadSignature(AuthError):
    """The signature does not verify for the claimed sender under sr25519."""


class NonceStoreFull(AuthError):
    """The in-memory replay store is at capacity. Fails closed; the app answers 503."""

    status = 503


# --------------------------------------------------------------------------- payload


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def build_payload(
    *,
    method: str,
    target: str,
    body: bytes,
    nonce: int | str,
    sender: str,
    receiver: str | None,
    scheme: str = SCHEME_SR25519,
) -> bytes:
    """The exact bytes a btauth/1 signature covers (the specification's eight lines)."""
    lines = [
        PROTOCOL,
        scheme,
        method.upper(),
        target,
        body_sha256(body),
        str(nonce),
        sender,
        receiver if receiver else UNBOUND_RECEIVER,
    ]
    return "\n".join(lines).encode("utf-8")


def target_from_scope(scope: Mapping[str, Any]) -> str:
    """The request target in its wire (percent-encoded) form from an ASGI scope: the
    specification's FastAPI recipe. ASGI ``path`` is decoded, so ``raw_path`` is used."""
    raw = scope.get("raw_path")
    target = raw.decode("latin-1") if isinstance(raw, bytes | bytearray) else scope["path"]
    qs = scope.get("query_string") or b""
    if qs:
        target += "?" + (qs.decode("latin-1") if isinstance(qs, bytes | bytearray) else qs)
    return target


# --------------------------------------------------------------------------- replay store


class NonceStore(Protocol):
    """Remembers accepted (hotkey, nonce) pairs. ``claim`` is ``SET key NX PX ttl_ms``:
    True the first time a key is claimed within its ttl, False after. A shared store
    (Redis) can replace the in-memory one for a multi-process server."""

    def claim(self, key: str, ttl_ms: int) -> bool: ...


class InMemoryNonceStore:
    """Bounded, expiring, thread-safe. When full of unexpired keys it refuses new claims
    (``NonceStoreFull``) rather than forgetting a key early, which would allow a replay."""

    def __init__(
        self, *, max_entries: int = 1_000_000, clock_ns: Callable[[], int] = time.monotonic_ns
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._max = max_entries
        self._clock = clock_ns
        self._expiry: dict[str, int] = {}
        self._heap: list[tuple[int, str]] = []
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._expiry)

    def _prune(self, now: int) -> None:
        while self._heap and self._heap[0][0] <= now:
            exp, key = heapq.heappop(self._heap)
            if self._expiry.get(key) == exp:
                del self._expiry[key]

    def claim(self, key: str, ttl_ms: int) -> bool:
        now = self._clock()
        with self._lock:
            self._prune(now)
            exp = self._expiry.get(key)
            if exp is not None and exp > now:
                return False
            if len(self._expiry) >= self._max:
                raise NonceStoreFull("too many requests in flight; retry shortly")
            exp = now + max(1, ttl_ms) * 1_000_000
            self._expiry[key] = exp
            heapq.heappush(self._heap, (exp, key))
            return True


# --------------------------------------------------------------------------- verifier


def _collect(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> dict[str, str]:
    """The btauth headers, keyed by canonical name. Refuses a duplicated one. Accepts a
    plain dict, a case-insensitive mapping, or a list of (name, value) pairs."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    multi = getattr(headers, "multi_items", None)  # starlette Headers keeps duplicates here
    if callable(multi):
        items = multi()
    out: dict[str, str] = {}
    for name, value in items:
        canon = _LOWER.get(str(name).lower())
        if canon is None:
            continue
        if canon in out:
            raise MalformedAuth(f"duplicate {canon} header")
        out[canon] = value if isinstance(value, str) else str(value)
    return out


@dataclass(frozen=True)
class SignedRequest:
    """The parsed header block of one request (before the signature is checked)."""

    hotkey: str
    receiver: str | None
    nonce: int
    nonce_text: str
    signature: str


def parse_headers(headers: Mapping[str, str] | Iterable[tuple[str, str]]) -> SignedRequest:
    """Step 1 (shape). Raises ``MalformedAuth``."""
    h = _collect(headers)
    for name in (H_VERSION, H_HOTKEY, H_NONCE, H_SIGNATURE):
        if not h.get(name):
            raise MalformedAuth(f"missing {name} header")
    if h[H_VERSION] != VERSION:
        raise MalformedAuth(f"unsupported {H_VERSION}; expected {VERSION}")
    if H_CRYPTO in h:
        scheme = h[H_CRYPTO]
        if scheme not in KNOWN_SCHEMES:
            raise MalformedAuth(f"unknown {H_CRYPTO}")
        # The trusted scheme for every sender here is sr25519, whose header is omitted.
        raise MalformedAuth(f"{H_CRYPTO} {scheme} is not accepted by this service; use sr25519")
    hotkey = h[H_HOTKEY]
    try:
        keys.ss58_decode(hotkey)
    except keys.KeyError_:
        raise MalformedAuth(f"{H_HOTKEY} is not a valid ss58 address") from None
    nonce_text = h[H_NONCE]
    if not _NONCE_RE.match(nonce_text):
        raise MalformedAuth(f"{H_NONCE} must be a decimal integer (nanoseconds)")
    sig = h[H_SIGNATURE]
    if not _SIG_RE.match(sig):
        raise MalformedAuth(f"{H_SIGNATURE} must be 0x followed by 128 lowercase hex digits")
    receiver = h.get(H_RECEIVER) or None
    if receiver == UNBOUND_RECEIVER:
        receiver = None
    return SignedRequest(
        hotkey=hotkey,
        receiver=receiver,
        nonce=int(nonce_text),
        nonce_text=nonce_text,
        signature=sig,
    )


class BtauthVerifier:
    """Verifies btauth/1 requests addressed to ``service_hotkey``.

    ``clock_ns`` is wall-clock nanoseconds (the nonce is unix time). ``on_verified`` is
    called with the sender's address after a request passes every check; the gamma reader
    uses it to learn which hotkeys to watch."""

    def __init__(
        self,
        service_hotkey: str,
        *,
        max_age_s: int = DEFAULT_MAX_AGE_S,
        allowed_skew_s: int = DEFAULT_ALLOWED_SKEW_S,
        nonce_store: NonceStore | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
        on_verified: Callable[[str], None] | None = None,
    ) -> None:
        keys.ss58_decode(service_hotkey)  # raises KeyError_ on a bad configured address
        if max_age_s <= 0 or allowed_skew_s < 0:
            raise ValueError("max_age_s must be positive and allowed_skew_s non-negative")
        self.service_hotkey = service_hotkey
        self._max_age_ns = int(max_age_s) * NS
        self._skew_ns = int(allowed_skew_s) * NS
        self._store: NonceStore = nonce_store or InMemoryNonceStore()
        self._clock = clock_ns
        self._on_verified = on_verified

    def verify(
        self,
        headers: Mapping[str, str] | Iterable[tuple[str, str]],
        body: bytes,
        *,
        method: str,
        target: str,
    ) -> Principal:
        """The principal for a valid request, or an ``AuthError``. ``body`` is the RAW
        received bytes, before any parsing; ``target`` is path plus ``?query`` in wire
        (percent-encoded) form, e.g. from ``target_from_scope``."""
        req = parse_headers(headers)  # 1. shape

        if req.receiver != self.service_hotkey:  # 2. receiver (unbound is refused)
            raise WrongReceiver("request is not addressed to this service's hotkey")

        now = self._clock()  # 3. freshness
        if now - req.nonce > self._max_age_ns:
            raise StaleRequest("request is too old; sign a fresh nonce for every attempt")
        if req.nonce - now > self._skew_ns:
            raise StaleRequest("request nonce is in the future; check the client clock")

        payload = build_payload(  # 4. signature, over the RECEIVED method/target/body
            method=method,
            target=target,
            body=body,
            nonce=req.nonce_text,
            sender=req.hotkey,
            receiver=req.receiver,
        )
        try:
            ok = keys.verify_sr25519(req.hotkey, payload, req.signature)
        except keys.KeyError_:
            ok = False
        if not ok:
            raise BadSignature("signature does not verify")

        # 5. replay: keep the key until the nonce could no longer pass the freshness check.
        ttl_ms = max(1, (req.nonce + self._max_age_ns - now) // 1_000_000 + 1000)
        if not self._store.claim(f"{req.hotkey}:{req.nonce_text}", ttl_ms):
            raise ReplayedRequest("this nonce was already used; sign a fresh one")

        if self._on_verified is not None:
            self._on_verified(req.hotkey)
        return Principal(user_id=req.hotkey, kind=PrincipalKind.HOTKEY)


# --------------------------------------------------------------------------- signer


@dataclass(frozen=True)
class HotkeySigner:
    """Signs btauth/1 requests with an sr25519 key pair. Used by the tests and as the
    reference for customers; in practice a customer calls ``bt.http_auth.sign(wallet, ...)``
    from the bittensor SDK, which produces the same headers.

    Example (customer side, httpx)::

        signer = HotkeySigner.from_seed(seed32)          # the hotkey that spent the gamma
        body = json.dumps(payload).encode()
        headers = signer.headers(method="POST", target="/v1/chat/completions",
                                 body=body, receiver=SERVICE_HOTKEY)
        httpx.post(url, content=body, headers=headers)   # send THESE body bytes

    Sign a fresh nonce for every attempt, including retries of the same body."""

    public_key: bytes
    secret_key: bytes = field(repr=False)

    @classmethod
    def from_seed(cls, seed: bytes) -> HotkeySigner:
        if len(seed) != 32:
            raise ValueError("an sr25519 seed is 32 bytes")
        pub, sec = sr25519.pair_from_seed(seed)
        return cls(public_key=pub, secret_key=sec)

    @property
    def ss58(self) -> str:
        return keys.ss58_encode(self.public_key)

    def sign(self, payload: bytes) -> str:
        return "0x" + sr25519.sign((self.public_key, self.secret_key), payload).hex()

    def headers(
        self,
        *,
        method: str,
        target: str,
        body: bytes,
        receiver: str | None,
        nonce_ns: int | None = None,
    ) -> dict[str, str]:
        nonce = time.time_ns() if nonce_ns is None else nonce_ns
        payload = build_payload(
            method=method,
            target=target,
            body=body,
            nonce=nonce,
            sender=self.ss58,
            receiver=receiver,
        )
        out = {
            H_VERSION: VERSION,
            H_HOTKEY: self.ss58,
            H_NONCE: str(nonce),
            H_SIGNATURE: self.sign(payload),
        }
        if receiver:
            out[H_RECEIVER] = receiver
        return out


__all__ = [
    "AuthError",
    "BadSignature",
    "BtauthVerifier",
    "HotkeySigner",
    "InMemoryNonceStore",
    "MalformedAuth",
    "NonceStore",
    "NonceStoreFull",
    "ReplayedRequest",
    "SignedRequest",
    "StaleRequest",
    "WrongReceiver",
    "build_payload",
    "parse_headers",
    "target_from_scope",
]
