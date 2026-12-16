"""Venice end-to-end encryption (E2EE): the gateway encrypts each request to a key that a
TEE proved it holds, so Venice relays only ciphertext (docs/VENICE_E2EE.md).

Venice's TEE models (model ids ``e2ee-*``) run inside Intel TDX machines with NVIDIA GPUs in
confidential-computing mode, operated by NEAR AI Cloud or Phala. Sent plain, such a request
still reaches Venice's own servers as plaintext ("TEE" mode). Sent E2EE (Venice's protocol,
https://docs.venice.ai/guides/features/tee-e2ee-models, read 2026-12-15), only the TEE can
read it. The gateway does that client side, inside our own sealed TD:

1. ``refresh`` (the control process, on a timer): for each ``e2ee-*`` model the catalogue
   routes to Venice, ask ``GET /api/v1/tee/attestation?model=&nonce=`` with a fresh 32-byte
   nonce and check, ALL of it, or the model has no key (``verify_attestation``):

   - our nonce is echoed, the model is the one asked for, Venice's own ``verified`` is true;
   - the signing key is a valid secp256k1 point, and its Ethereum address (keccak-256 of the
     key, last 20 bytes) is the ``signing_address``;
   - the Intel TDX quote is genuine (DCAP, the subnet's verifier and PCCS, as for relays and
     SayGM), is not a debug TD, and its ``report_data`` is exactly ``signing_address (20
     bytes) || 12 zero bytes || our nonce (32 bytes)``: the key was made inside THIS TD,
     which is running now;
   - the NVIDIA payload names our nonce, for every GPU it lists, and lists at least one.

   It writes a small status file: per model the key, its address, when it was verified, the
   TD's base measurement and (when the event log replays) its compose hash.

2. ``StatusReader`` (the serving process) hands the adapter a model's key only while its
   verification is younger than ``max_age_s``. ``suppliers/venice_e2ee.py`` encrypts every
   message to it and decrypts the answer; a model with no fresh key is not offered at all
   (fail closed: an ``e2ee-*`` route is never sent plaintext).

What this proves, and what it does not. It proves the key that decrypts our prompts was
generated inside a genuine, non-debug Intel TDX machine that is running now, and that the
attestation names NVIDIA GPUs bound to the same nonce. It does NOT prove what code that
machine runs (we pin no measurement: neither operator publishes a reviewed build list, and
NEAR's compose manager can start containers after boot, which its attestation logs), and
the GPU evidence is checked for our nonce only, not against NVIDIA's signatures (NVIDIA's
attestation service is not a host the sealed gateway may call; Venice reports its own
check in ``server_verification``). Phala's machine is a gateway that decrypts and forwards
to an upstream GPU TEE it verifies itself (its signed receipt logs ``upstream.verified``);
that second hop is Phala's check, not ours.

Pure Python plus ``cryptography`` (secp256k1 ECDH, HKDF-SHA256, AES-256-GCM). The quote
checks need the subnet package and ``dcap-qvl``, present only in the control environment,
like SayGM's check.
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import Prehashed, encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("fugal_gateway.attest.venice_e2ee")

SUPPLIER_ID = "venice"
ATTESTATION_KIND = "venice-e2ee"  # SupplierRoute.attested_by on a route served E2EE
DEFAULT_HOST = "api.venice.ai"
ATTESTATION_PATH = "/api/v1/tee/attestation"
# Venice's model id prefix for TEE models; with the gateway, such a model is always E2EE.
MODEL_PREFIX = "e2ee-"
NONCE_BYTES = 32
MAX_ATTESTATION_BYTES = 2 * 1024 * 1024  # recorded answers are 100-210 KB
DEFAULT_REFRESH_S = 300
DEFAULT_MAX_AGE_S = 900
STATUS_VERSION = 1

# The protocol (Venice's guide, "E2EE Models").
HKDF_INFO = b"ecdsa_encryption"
SIGNING_ALGO = "ecdsa"
HEADER_CLIENT_KEY = "X-Venice-TEE-Client-Pub-Key"
HEADER_MODEL_KEY = "X-Venice-TEE-Model-Pub-Key"
HEADER_ALGO = "X-Venice-TEE-Signing-Algo"
_PUB_LEN = 65  # uncompressed secp256k1 point: 04 || x || y
_NONCE_LEN = 12
_TAG_LEN = 16
MIN_CIPHERTEXT_HEX = 2 * (_PUB_LEN + _NONCE_LEN + _TAG_LEN)  # 186, as Venice states

# Reasons a verdict can carry. Stable strings: they go in the status file and the logs.
R_UNREACHABLE = "attestation_unreachable"
R_STATUS = "attestation_http_error"
R_MALFORMED = "attestation_malformed"
R_MODEL = "attestation_for_another_model"
R_NONCE = "nonce_mismatch"
R_NOT_VERIFIED = "venice_reports_not_verified"
R_KEY = "signing_key_invalid"
R_ADDRESS = "signing_address_does_not_match_key"
R_QUOTE = "quote_unparseable"
R_DEBUG = "debug_td"
R_DCAP = "dcap_verification_failed"
R_COLLATERAL = "collateral_unavailable"
R_REPORT_DATA = "report_data_does_not_bind_key_and_nonce"
R_GPU = "gpu_evidence_missing_or_not_bound_to_nonce"
R_NOT_TDX = "not_intel_tdx"

_HEX = re.compile(r"[0-9a-fA-F]+")
_ADDRESS = re.compile(r"0x[0-9a-f]{40}")


class E2EEError(ValueError):
    """A key or ciphertext that cannot be used. The message never holds content."""


# --------------------------------------------------------------------------- keccak-256

# Ethereum's keccak-256 (the original Keccak padding, not SHA3-256's), for the signing
# address. Neither hashlib nor ``cryptography`` has it. Checked against the published test
# vectors and against the addresses in the recorded attestations (tests).
_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)  # fmt: skip
_ROT = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)
_M64 = (1 << 64) - 1


def _rol(v: int, n: int) -> int:
    return ((v << n) | (v >> (64 - n))) & _M64 if n else v


def _keccak_f(a: list[int]) -> None:
    for rc in _RC:
        c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        for i in range(25):
            a[i] ^= d[i % 5]
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol(a[x + 5 * y], _ROT[x][y])
        for y in range(5):
            row = b[5 * y : 5 * y + 5]
            for x in range(5):
                a[x + 5 * y] = row[x] ^ (~row[(x + 1) % 5] & row[(x + 2) % 5])
        a[0] ^= rc


def keccak256(data: bytes) -> bytes:
    rate = 136
    msg = bytearray(data)
    msg.append(0x01)
    while len(msg) % rate:
        msg.append(0)
    msg[-1] |= 0x80
    state = [0] * 25
    for off in range(0, len(msg), rate):
        for i in range(rate // 8):
            state[i] ^= int.from_bytes(msg[off + 8 * i : off + 8 * i + 8], "little")
        _keccak_f(state)
    return b"".join(s.to_bytes(8, "little") for s in state[:4])


# --------------------------------------------------------------------------- keys


def _hex_bytes(text: Any) -> bytes:
    if not isinstance(text, str):
        raise E2EEError("not hex text")
    t = text[2:] if text[:2] in ("0x", "0X") else text
    if not t or len(t) % 2 or not _HEX.fullmatch(t):
        raise E2EEError("not hex text")
    return bytes.fromhex(t)


def model_key(text: Any) -> ec.EllipticCurvePublicKey:
    """A model's E2EE key from its hex text (65-byte uncompressed point; a bare 64-byte
    ``x || y`` is accepted, as Venice's own example normalises it). Off the curve or any
    other form: ``E2EEError``."""
    raw = _hex_bytes(text)
    if len(raw) == 64:
        raw = b"\x04" + raw
    if len(raw) != _PUB_LEN or raw[0] != 4:
        raise E2EEError("a model key is a 65-byte uncompressed secp256k1 point")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), raw)
    except ValueError:
        raise E2EEError("the model key is not a point on secp256k1") from None


def point_bytes(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def eth_address(key: ec.EllipticCurvePublicKey) -> str:
    """The Ethereum address of a secp256k1 key: ``0x`` + the last 20 bytes of keccak-256 of
    the 64-byte ``x || y``, lower case."""
    return "0x" + keccak256(point_bytes(key)[1:])[-20:].hex()


class ClientKey:
    """One request's ephemeral key pair (a fresh one per attempt, never reused or stored).
    The private half never leaves this object."""

    __slots__ = ("_priv", "public_hex")

    def __init__(self, private: ec.EllipticCurvePrivateKey | None = None) -> None:
        self._priv = private or ec.generate_private_key(ec.SECP256K1())
        self.public_hex = point_bytes(self._priv.public_key()).hex()

    def __repr__(self) -> str:
        return "ClientKey(<private>)"

    def decrypt(self, hex_text: str) -> str:
        return _open(hex_text, self._priv)


def _aes_key(priv: ec.EllipticCurvePrivateKey, peer: ec.EllipticCurvePublicKey) -> bytes:
    shared = priv.exchange(ec.ECDH(), peer)  # the x coordinate, 32 bytes big-endian
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=HKDF_INFO).derive(shared)


def encrypt(plaintext: str, key: ec.EllipticCurvePublicKey) -> str:
    """Venice's per-message encryption: a fresh ephemeral key, ECDH with the model's key,
    HKDF-SHA256 (no salt, info ``ecdsa_encryption``), AES-256-GCM with a random 12-byte
    nonce; hex of ``ephemeral point (65) || nonce (12) || ciphertext and tag``."""
    eph = ec.generate_private_key(ec.SECP256K1())
    nonce = os.urandom(_NONCE_LEN)
    sealed = AESGCM(_aes_key(eph, key)).encrypt(nonce, plaintext.encode("utf-8"), None)
    return (point_bytes(eph.public_key()) + nonce + sealed).hex()


def looks_encrypted(text: Any) -> bool:
    return isinstance(text, str) and len(text) >= MIN_CIPHERTEXT_HEX and bool(_HEX.fullmatch(text))


def _open(hex_text: str, priv: ec.EllipticCurvePrivateKey) -> str:
    if not looks_encrypted(hex_text) or len(hex_text) % 2:
        raise E2EEError("not E2EE ciphertext")
    raw = bytes.fromhex(hex_text)
    try:
        peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), raw[:_PUB_LEN])
        out = AESGCM(_aes_key(priv, peer)).decrypt(
            raw[_PUB_LEN : _PUB_LEN + _NONCE_LEN], raw[_PUB_LEN + _NONCE_LEN :], None
        )
        return out.decode("utf-8")
    except (ValueError, InvalidTag, UnicodeDecodeError):
        raise E2EEError("the ciphertext does not open with this request's key") from None


# --------------------------------------------------------------------------- signatures


def personal_digest(text: str) -> bytes:
    """EIP-191 ``personal_sign`` digest of ``text``: what the TEE's signing key signs."""
    body = text.encode("utf-8")
    return keccak256(b"\x19Ethereum Signed Message:\n" + str(len(body)).encode() + body)


def signature_ok(text: str, signature_hex: str, key: ec.EllipticCurvePublicKey) -> bool:
    """Whether ``signature_hex`` (``r || s || v``, 65 bytes, as Venice's
    ``/api/v1/tee/signature`` returns it) is the attested key's signature over ``text``. The
    hashes inside ``text`` are the provider's own reading of the request and the answer
    (Venice says so: they cannot be recomputed from a documented canonical form), so a
    valid signature proves the attested TEE answered that request id, not which bytes."""
    try:
        raw = _hex_bytes(signature_hex)
    except E2EEError:
        return False
    if len(raw) != 65:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:64], "big"))
    try:
        key.verify(der, personal_digest(text), ec.ECDSA(Prehashed(hashes.SHA256())))
    except InvalidSignature:
        return False
    return True


# --------------------------------------------------------------------------- verification


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    # Our side could not judge (network, collateral, Venice's 5xx): not evidence against
    # the model; its last good key stays until it ages out.
    unverifiable: bool = False
    model: str = ""
    signing_key: str = ""  # 130 hex, lower case
    signing_address: str = ""
    tee_provider: str = ""
    base: str = ""  # sha256(MRTD || RTMR1 || RTMR2), the subnet's measurement id
    compose_hash: str = ""  # from the replayed RTMR3 log, when it replays
    app_id: str = ""
    gpu_arch: str = ""
    gpus: int = 0


class _Fail(Exception):
    def __init__(self, reason: str, unverifiable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.unverifiable = unverifiable


def _quote_bytes(value: Any) -> bytes:
    """The TDX quote. Venice's guide says base64; both operators send hex (recorded
    2026-12-15). Either is accepted; nothing else."""
    if not isinstance(value, str) or not value:
        raise _Fail(R_MALFORMED)
    if len(value) % 2 == 0 and _HEX.fullmatch(value):
        return bytes.fromhex(value)
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise _Fail(R_MALFORMED) from None


def _event_log(doc: Mapping[str, Any]) -> Any:
    """The TD's event log, where each operator puts it (NEAR: top level; Phala: inside
    ``attestation.evidence``, as JSON text). None when there is none."""
    events = doc.get("event_log")
    if events is None:
        ev = (
            ((doc.get("attestation") or {}).get("evidence") or {})
            if isinstance(doc.get("attestation"), Mapping)
            else {}
        )
        events = ev.get("event_log") if isinstance(ev, Mapping) else None
    if isinstance(events, str):
        try:
            events = json.loads(events)
        except ValueError:
            return None
    return events if isinstance(events, list) else None


def _gpu(doc: Mapping[str, Any], nonce_hex: str) -> tuple[str, int]:
    """The NVIDIA payload: present, names our nonce, and so does each GPU's evidence.
    (Signatures are not checked here; see the module docstring.)"""
    if doc.get("gpu_evidence_omitted") is True:
        raise _Fail(R_GPU)
    raw = doc.get("nvidia_payload")
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        raise _Fail(R_GPU) from None
    if not isinstance(payload, Mapping):
        raise _Fail(R_GPU)
    evidence = payload.get("evidence_list")
    if str(payload.get("nonce", "")).lower() != nonce_hex or not isinstance(evidence, list):
        raise _Fail(R_GPU)
    if not evidence:
        raise _Fail(R_GPU)
    for e in evidence:
        if not isinstance(e, Mapping) or not e.get("evidence") or not e.get("certificate"):
            raise _Fail(R_GPU)
        n = e.get("nonce")
        if n is not None and str(n).lower() != nonce_hex:
            raise _Fail(R_GPU)
    return str(payload.get("arch") or ""), len(evidence)


def _replay(b: Any, quote: Any, events: list) -> Mapping[str, Any] | None:
    """The RTMR3 events, when the log replays to the quote's RTMR3 (SayGM's rule, both of
    dstack's digest encodings); None otherwise."""
    from fugal_gateway.attest.saygm import _with_digests

    for version in (1, 2):
        try:
            replayed, seen = b.replay_event_log(_with_digests(b, events, version), imr=3)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(replayed, str) and hmac.compare_digest(replayed, str(quote.rtmr3)):
            return seen
    return None


def _field(seen: Mapping[str, Any], name: str) -> str:
    v = seen.get(name, b"")
    return v.hex() if isinstance(v, bytes | bytearray) else ""


def verify_attestation(
    raw: bytes | Mapping[str, Any],
    nonce: bytes,
    model: str,
    blocks: Any,
    pccs_url: str | None,
) -> Verdict:
    """The whole check of one attestation answer (see the module docstring). ``blocks``:
    the subnet's quote functions (``attest.saygm.load_blocks``), or a stand-in in tests."""
    try:
        return _verify(raw, nonce, model, blocks, pccs_url)
    except _Fail as f:
        return Verdict(False, f.reason, unverifiable=f.unverifiable, model=model)


def _verify(
    raw: bytes | Mapping[str, Any], nonce: bytes, model: str, b: Any, pccs_url: str | None
) -> Verdict:
    if len(nonce) != NONCE_BYTES:
        raise ValueError("the nonce is 32 bytes")
    nonce_hex = nonce.hex()
    try:
        doc = json.loads(raw) if isinstance(raw, bytes | bytearray) else raw
    except ValueError:
        raise _Fail(R_MALFORMED) from None
    if not isinstance(doc, Mapping):
        raise _Fail(R_MALFORMED)
    if doc.get("model") != model:
        raise _Fail(R_MODEL)
    if str(doc.get("nonce", "")).lower() != nonce_hex:
        raise _Fail(R_NONCE)
    if doc.get("verified") is not True:
        raise _Fail(R_NOT_VERIFIED)
    hw = doc.get("tee_hardware")
    if hw is not None and hw != "intel-tdx":
        raise _Fail(R_NOT_TDX)
    # The key: the documented field is signing_key; Phala sends only signing_public_key.
    # When both are present they must be one key.
    texts = [doc.get(k) for k in ("signing_key", "signing_public_key") if doc.get(k)]
    if not texts:
        raise _Fail(R_KEY)
    try:
        keys = [model_key(t) for t in texts]
    except E2EEError:
        raise _Fail(R_KEY) from None
    key = keys[0]
    if any(point_bytes(k) != point_bytes(key) for k in keys[1:]):
        raise _Fail(R_KEY)
    address = eth_address(key)
    claimed = doc.get("signing_address")
    if not isinstance(claimed, str) or not hmac.compare_digest(claimed.lower(), address):
        raise _Fail(R_ADDRESS)
    if doc.get("signing_algo", SIGNING_ALGO) != SIGNING_ALGO:
        raise _Fail(R_KEY)

    quote_bytes = _quote_bytes(doc.get("intel_quote"))
    try:
        quote = b.parse_quote(quote_bytes)
        debug = bool(b.td_is_debug(quote))
    except Exception:  # noqa: BLE001
        raise _Fail(R_QUOTE) from None
    if debug:
        raise _Fail(R_DEBUG)
    try:
        dcap_ok = b.verify_dcap(quote_bytes, pccs_url=pccs_url)
    except ImportError as e:  # ours: dcap-qvl is not installed
        from fugal_gateway.registry.attest import AttestationConfigError

        raise AttestationConfigError("DCAP verification is not installed") from e
    except b.CollateralUnavailable:
        raise _Fail(R_COLLATERAL, unverifiable=True) from None
    except Exception:  # noqa: BLE001
        raise _Fail(R_DCAP) from None
    if dcap_ok is not True:
        raise _Fail(R_DCAP)
    try:
        report_data = bytes(b.extract_report_data(quote_bytes))
        base = str(b.measurement_id(quote))
    except Exception:  # noqa: BLE001
        raise _Fail(R_QUOTE) from None
    want = bytes.fromhex(address[2:]) + b"\0" * 12 + nonce
    if not hmac.compare_digest(report_data, want):
        raise _Fail(R_REPORT_DATA)
    arch, gpus = _gpu(doc, nonce_hex)
    compose_hash = app_id = ""
    events = _event_log(doc)
    if events is not None:
        # Recorded for the operator, not required: NEAR's GLM 5.3 Flash log did not replay
        # with dstack's digest rules on 2026-12-15 while its quote verified.
        seen = _replay(b, quote, events)
        if seen is not None:
            compose_hash, app_id = _field(seen, "compose-hash"), _field(seen, "app-id")
    return Verdict(
        ok=True,
        model=model,
        signing_key=point_bytes(key).hex(),
        signing_address=address,
        tee_provider=str(doc.get("tee_provider") or ""),
        base=base,
        compose_hash=compose_hash,
        app_id=app_id,
        gpu_arch=arch,
        gpus=gpus,
    )


# --------------------------------------------------------------------------- status file


def next_entry(prev: Mapping[str, Any] | None, v: Verdict, now: int) -> dict[str, Any]:
    """One model's entry after a round. A pass sets the key; our side failing keeps the
    last good key and its time (it ages out on its own); a definite failure withdraws it."""
    if v.ok:
        return {
            "signing_key": v.signing_key,
            "signing_address": v.signing_address,
            "verified_at": now,
            "checked_at": now,
            "last_reason": None,
            "tee_provider": v.tee_provider,
            "base": v.base,
            "compose_hash": v.compose_hash or None,
            "app_id": v.app_id or None,
            "gpu_arch": v.gpu_arch or None,
            "gpus": v.gpus,
        }
    keep = dict(prev) if (v.unverifiable and isinstance(prev, Mapping)) else {}
    out: dict[str, Any] = {
        "signing_key": keep.get("signing_key"),
        "signing_address": keep.get("signing_address"),
        "verified_at": keep.get("verified_at"),
        "checked_at": now,
        "last_reason": v.reason,
    }
    for k in ("tee_provider", "base", "compose_hash", "app_id", "gpu_arch", "gpus"):
        if k in keep:
            out[k] = keep[k]
    return out


def read_status(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("version") != STATUS_VERSION:
        return None
    if doc.get("supplier_id") != SUPPLIER_ID or not isinstance(doc.get("models"), dict):
        return None
    return doc


def write_status(path: str, doc: Mapping[str, Any]) -> None:
    """Atomically (a temporary file in the same directory, then rename), mode 0644: it
    holds public keys and measurements only."""
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".venice-e2ee.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, sort_keys=True, indent=1)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class ModelKey:
    """A model's attested E2EE key, as the serving side uses it."""

    model: str
    key_hex: str  # what goes in X-Venice-TEE-Model-Pub-Key
    key: ec.EllipticCurvePublicKey = dataclasses.field(compare=False, repr=False)
    verified_at: int = 0


class StatusReader:
    """The serving process's view of the status file. Re-read when it changes (checked at
    most every ``reread_s``). A model's key is handed out only while its verification is
    younger than ``max_age_s``; anything unreadable or malformed is no key at all."""

    def __init__(
        self,
        path: str,
        *,
        max_age_s: int = DEFAULT_MAX_AGE_S,
        clock: Callable[[], float] = time.time,
        reread_s: float = 1.0,
    ) -> None:
        if max_age_s <= 0:
            raise ValueError("max_age_s must be positive")
        self.path = path
        self.max_age_s = max_age_s
        self._clock = clock
        self._reread_s = reread_s
        self._checked = float("-inf")
        self._stamp: tuple[int, int] | None = None
        self._doc: dict | None = None
        self._keys: dict[str, ModelKey] = {}

    def _current(self) -> dict | None:
        now = time.monotonic()
        if now - self._checked >= self._reread_s:
            self._checked = now
            try:
                st = os.stat(self.path)
                stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
            if stamp != self._stamp:
                self._stamp = stamp
                self._doc = read_status(self.path) if stamp is not None else None
                self._keys = {}
        return self._doc

    def key_for(self, model: str) -> ModelKey | None:
        doc = self._current()
        entry = (doc or {}).get("models", {}).get(model) if doc else None
        if not isinstance(entry, Mapping):
            return None
        at = entry.get("verified_at")
        if not isinstance(at, int) or isinstance(at, bool):
            return None
        age = self._clock() - at
        if not 0 <= age <= self.max_age_s:
            return None
        cached = self._keys.get(model)
        if cached is not None and cached.verified_at == at:
            return cached
        text = entry.get("signing_key")
        try:
            key = model_key(text)
        except E2EEError:
            return None
        address = entry.get("signing_address")
        if not isinstance(address, str) or eth_address(key) != address.lower():
            return None  # never a key the file does not tie to its checked address
        mk = ModelKey(model=model, key_hex=point_bytes(key).hex(), key=key, verified_at=at)
        self._keys[model] = mk
        return mk

    def health(self, models: Iterable[str] = ()) -> dict[str, Any]:
        """For /health and the operator view: per model whether it is attested now, when
        it was verified and the last failure. Public keys and measurements only."""
        doc = self._current() or {}
        out: dict[str, Any] = {}
        names = set(models) | set((doc.get("models") or {}).keys())
        for m in sorted(names):
            entry = (doc.get("models") or {}).get(m) or {}
            out[m] = {
                "attested": self.key_for(m) is not None,
                "verified_at": entry.get("verified_at"),
                "checked_at": entry.get("checked_at"),
                "last_reason": entry.get("last_reason"),
                "tee_provider": entry.get("tee_provider"),
                "base": entry.get("base"),
                "compose_hash": entry.get("compose_hash"),
            }
        return {"max_age_s": self.max_age_s, "models": out}


# --------------------------------------------------------------------------- refresh


async def fetch_attestation(
    client: Any, model: str, nonce: bytes, key: str, *, host: str = DEFAULT_HOST
) -> bytes:
    """One attestation answer (raw bytes), with our key. Raises ``_Fail`` (unverifiable) for
    a transport failure or a 5xx, ``_Fail`` for any other non-200."""
    import httpx

    url = f"https://{host}{ATTESTATION_PATH}"
    headers = {"authorization": f"Bearer {key}", "accept": "application/json"}
    try:
        async with client.stream(
            "GET", url, params={"model": model, "nonce": nonce.hex()}, headers=headers
        ) as resp:
            if resp.status_code != 200:
                raise _Fail(R_STATUS, unverifiable=resp.status_code >= 500)
            chunks, size = [], 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > MAX_ATTESTATION_BYTES:
                    raise _Fail(R_MALFORMED)
                chunks.append(chunk)
            return b"".join(chunks)
    except (httpx.TimeoutException, httpx.TransportError):
        raise _Fail(R_UNREACHABLE, unverifiable=True) from None


async def refresh(
    models: Sequence[str],
    *,
    status_path: str,
    read_key: Callable[[], str],
    blocks: Any,
    pccs_url: str | None,
    client: Any = None,
    host: str = DEFAULT_HOST,
    now: Callable[[], float] = time.time,
    timeout_s: float = 30.0,
) -> dict[str, Verdict]:
    """One round: every model fetched with a fresh nonce, verified, and the status file
    rewritten (models no longer asked for are dropped). Returns each model's verdict. The
    DCAP check blocks (it fetches collateral), so it runs in a thread."""
    import asyncio

    import httpx

    prev = read_status(status_path) or {}
    prev_models = prev.get("models") if isinstance(prev.get("models"), dict) else {}
    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False)
    verdicts: dict[str, Verdict] = {}
    try:
        for model in sorted(set(models)):
            nonce = secrets.token_bytes(NONCE_BYTES)
            key = read_key()
            if not key:
                verdicts[model] = Verdict(False, R_STATUS, unverifiable=True, model=model)
                continue
            try:
                raw = await fetch_attestation(client, model, nonce, key, host=host)
            except _Fail as f:
                verdicts[model] = Verdict(False, f.reason, f.unverifiable, model=model)
                continue
            finally:
                del key
            verdicts[model] = await asyncio.to_thread(
                verify_attestation, raw, nonce, model, blocks, pccs_url
            )
    finally:
        if own:
            await client.aclose()
    stamp = int(now())
    doc = {
        "version": STATUS_VERSION,
        "supplier_id": SUPPLIER_ID,
        "host": host,
        "checked_at": stamp,
        "models": {m: next_entry(prev_models.get(m), v, stamp) for m, v in verdicts.items()},
    }
    write_status(status_path, doc)
    for m, v in verdicts.items():
        if v.ok:
            log.info("venice e2ee: %s attested (%s, base %s)", m, v.tee_provider, v.base[:12])
        else:
            log.warning(
                "venice e2ee: %s NOT attested (%s%s); its route is off until a check passes",
                m,
                v.reason,
                ", our side" if v.unverifiable else "",
            )
    return verdicts


def e2ee_models(catalog: Any, supplier_id: str = SUPPLIER_ID) -> list[str]:
    """The ``e2ee-*`` upstream models the catalogue routes to Venice."""
    return sorted(
        {
            r.upstream_model
            for r in getattr(catalog, "routes", ())
            if r.supplier_id == supplier_id and str(r.upstream_model).startswith(MODEL_PREFIX)
        }
    )
