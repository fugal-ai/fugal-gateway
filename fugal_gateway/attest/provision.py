"""The gateway's secrets, pushed into the sealed TD after boot over an attested channel.

Design: docs/SEALED_GATEWAY_DESIGN.md section 4. Operator's side: ``verify/gateway_push.py``.

dstack's key service does not boot on a GCP TD (measured), so the gateway reuses the relay's
sealed channel (fugal-subnet ``fugal_subnet/tee/provision.py`` and
``fugal_subnet/inference/relay/keys.py``, MIT, ported at validator-v0.16.0, 9743fd3; see
NOTICE):

1. At start this process makes an X25519 key in memory and serves the provisioning port
   (8444; firewalled to the operator's address, design section 5).
2. ``POST /provision/attest {"nonce": <32 bytes hex>}`` answers with a fresh quote whose
   report_data is ``SHA-512("fugal-gateway-provision/1" || sha256(X25519 pub) || nonce)``
   and the public key. The operator's tool refuses to go on unless the quote passes DCAP,
   is not debug, names the approved base and compose hash, and names the instance id the
   operator booted.
3. ``POST /provision`` takes the bundle sealed to that key (X25519, HKDF-SHA256 salted with
   the nonce, ChaCha20-Poly1305 with the nonce as associated data). Plaintext is refused, a
   nonce must be one this process attested and is spent once, and the key-derivation label
   is this channel's own (an envelope sealed for a relay or a miner never opens here).

WHAT MAY CROSS is the whole security boundary, and it is ONE list:
``fugal_gateway.sealed_bundle.ALLOWED_FIELDS`` (read that module's text for each field).
This port checks a push with ``sealed_bundle.check`` before it writes anything; supplier
keys may only name suppliers of the baked list inside the image (``baked.py``). The
operator's tool keeps a copy of the list, held equal to it by a test. A field the list does
not name is a refusal, never an ignored extra.

Where the values go. ``SecretStore`` is the ONLY writer of the gateway's secrets:

- ``<secrets dir>/bundle.json``: the checked bundle, whole, written atomically, mode 0600.
  ``serve`` and ``control`` read exactly this file (``FUGAL_GATEWAY_SEALED_BUNDLE``,
  ``sealed_bundle.read_bundle``).
- ``<secrets dir>/acme_dns_token``: the DNS token alone, for the ``tls`` container's lego,
  which reads its token from a file. Written before the bundle.
- The secrets directory (``FUGAL_ATTEST_SECRETS_DIR``, default /run/fugal-secrets) must be a
  tmpfs shared with the gateway, control and tls containers: the process refuses to write a
  secret anywhere else (``sealed.is_memory_filesystem``) unless it runs in mock mode.
- The copy on the encrypted data disk (``FUGAL_ATTEST_SECRETS_PERSIST``, a path on dstack's
  LUKS volume, whose key the TD's vTPM seals to the measured boot): the same bytes. At start
  this process reads it back and rewrites the tmpfs files, so a maintenance restart of the
  same TD comes back without a push (the design's recommendation, section 4). It trusts
  Google's vTPM, whose boundary is still an open question (design risk 8): unset it in the
  compose for memory only, and every restart then waits for a push.

One push per process: a second would let whoever reached the port afterwards replace the
keys. After the push, both endpoints answer 409; re-provisioning is a restart.

Nothing here logs a value: field NAMES and counts only. A refusal names the field and the
rule, never what was sent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from fugal_gateway import sealed_bundle

from . import sealed

log = logging.getLogger("fugal_gateway.attest.provision")

ATTEST_PATH = "/provision/attest"
PUSH_PATH = "/provision"
STATUS_PATH = "/provision/status"
PROVISION_PORT = 8444

_HKDF_INFO = b"fugal-gateway-provision-v1/key"
_AEAD_NONCE_BYTES = 12
_MAX_BODY_BYTES = 256 * 1024
_MAX_PENDING_NONCES = 16


class ProvisionError(RuntimeError):
    """A push was refused. Never raised with a value in the message."""


def validate_bundle(payload: Any, supplier_ids: Collection[str]) -> dict[str, Any]:
    """``sealed_bundle.check`` as this port's refusal. The message never carries a value."""
    try:
        return sealed_bundle.check(payload, supplier_ids)
    except sealed_bundle.BundleError as e:
        raise ProvisionError(str(e)) from None


# --------------------------------------------------------------------------- crypto


def _crypto():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import x25519
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return hashes, x25519, ChaCha20Poly1305, HKDF


def derive_key(shared: bytes, nonce: bytes) -> bytes:
    hashes, _x, _c, HKDF = _crypto()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce, info=_HKDF_INFO).derive(shared)


def unseal(private_key: Any, envelope: Any, supplier_ids: Collection[str]) -> dict[str, Any]:
    """The TD's side of ``gateway_push.seal``. ProvisionError on anything malformed or
    unauthentic; the message never carries a value."""
    _h, x25519, ChaCha20Poly1305, _k = _crypto()
    if not isinstance(envelope, dict) or set(envelope) != {"nonce", "epk", "iv", "ct"}:
        raise ProvisionError("a push must be a sealed envelope {nonce, epk, iv, ct}")
    try:
        nonce = bytes.fromhex(envelope["nonce"])
        epk = bytes.fromhex(envelope["epk"])
        iv = bytes.fromhex(envelope["iv"])
        ct = bytes.fromhex(envelope["ct"])
    except (ValueError, TypeError):
        raise ProvisionError("an envelope field is not hex") from None
    if len(nonce) != sealed.PROVISION_NONCE_BYTES or len(epk) != 32 or len(iv) != 12:
        raise ProvisionError("an envelope field has the wrong length")
    shared = private_key.exchange(x25519.X25519PublicKey.from_public_bytes(epk))
    try:
        plaintext = ChaCha20Poly1305(derive_key(shared, nonce)).decrypt(iv, ct, nonce)
    except Exception:  # noqa: BLE001 - one error, no detail
        raise ProvisionError("the envelope does not decrypt: wrong key, or tampered") from None
    try:
        payload = sealed_bundle.loads(plaintext)
    except sealed_bundle.BundleError as e:
        raise ProvisionError(str(e)) from None
    finally:
        del plaintext
    return validate_bundle(payload, supplier_ids)


# --------------------------------------------------------------------------- the store


def _write_private(path: str, data: bytes) -> None:
    """Write `data` to `path` atomically, mode 0600 from the first byte."""
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class SecretStore:
    """What the operator pushed: in memory, written to the tmpfs secrets directory
    (``bundle.json`` and the DNS token), and kept on the encrypted volume when configured
    (see the module text)."""

    def __init__(
        self,
        supplier_ids: Collection[str],
        *,
        secrets_dir: str,
        persist_path: str = "",
        require_memory_fs: bool = True,
    ) -> None:
        self.supplier_ids = frozenset(supplier_ids)
        self.secrets_dir = secrets_dir
        self.persist_path = persist_path
        self.require_memory_fs = require_memory_fs
        self._lock = threading.Lock()
        self._bundle: dict[str, Any] = {}

    @property
    def ready(self) -> bool:
        return bool(self._bundle)

    def fields(self) -> list[str]:
        return sorted(self._bundle)

    def get(self, field: str) -> Any:
        if field not in sealed_bundle.ALLOWED_FIELDS:
            raise ProvisionError(f"{field!r} is not a provisioning field")
        return self._bundle.get(field)

    def accept(self, payload: Any, *, persist: bool = True) -> None:
        bundle = validate_bundle(payload, self.supplier_ids)
        with self._lock:
            if self._bundle:
                raise ProvisionError("already provisioned; restart the TD to provision again")
            self._write_files(bundle)
            if persist and self.persist_path:
                _write_private(self.persist_path, sealed_bundle.dumps(bundle))
            self._bundle = bundle
        log.info(
            "provisioned with fields: %s%s",
            ", ".join(sorted(bundle)),
            f" (suppliers: {', '.join(sorted(bundle['supplier_keys']))})"
            if "supplier_keys" in bundle
            else "",
        )

    def load_persisted(self) -> bool:
        """At start: take the bundle kept on the encrypted volume, if there is one."""
        if not self.persist_path or not os.path.exists(self.persist_path):
            return False
        try:
            payload = sealed_bundle.loads(sealed_bundle.read_file(self.persist_path) or b"")
        except (OSError, sealed_bundle.BundleError) as e:
            raise ProvisionError(
                f"the kept bundle at {self.persist_path} is unreadable ({type(e).__name__})"
            ) from None
        self.accept(payload, persist=False)
        log.info("secrets restored from the encrypted volume")
        return True

    def _write_files(self, bundle: Mapping[str, Any]) -> None:
        if not self.secrets_dir:
            return
        os.makedirs(self.secrets_dir, mode=0o700, exist_ok=True)
        if self.require_memory_fs and not sealed.is_memory_filesystem(self.secrets_dir):
            raise ProvisionError(
                f"the secrets directory {self.secrets_dir} is not a tmpfs; refusing to write "
                "a secret where it could reach a disk"
            )
        token = os.path.join(self.secrets_dir, sealed_bundle.ACME_TOKEN_FILE)
        if "acme_dns_token" in bundle:
            _write_private(token, bundle["acme_dns_token"].encode())
        elif os.path.lexists(token):
            os.unlink(token)  # an earlier push's token, on a tmpfs that outlived a restart
        # The bundle last: a reader that sees it sees every file this push writes.
        _write_private(
            os.path.join(self.secrets_dir, sealed_bundle.BUNDLE_FILE), sealed_bundle.dumps(bundle)
        )


# --------------------------------------------------------------------------- the port


class Provisioner:
    """The TD side: one X25519 key per process, the attested nonces awaiting a push."""

    def __init__(self, store: SecretStore, source: sealed.QuoteSource) -> None:
        _h, x25519, _c, _k = _crypto()
        self.store = store
        self.source = source
        self._private = x25519.X25519PrivateKey.generate()
        self.public = self._private.public_key().public_bytes_raw()
        self._pending: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()
        self._quoting = asyncio.Semaphore(1)

    def attest(self, nonce_hex: str) -> dict[str, Any]:
        nonce = sealed.parse_provision_nonce(nonce_hex)
        blob = self.source.quote(sealed.provision_report_data(self.public, nonce))
        with self._lock:
            self._pending[nonce_hex] = None
            while len(self._pending) > _MAX_PENDING_NONCES:
                self._pending.popitem(last=False)
        answer: dict[str, Any] = {"attestation": blob.hex(), "pubkey": self.public.hex()}
        if self.source.mock:
            answer["mock"] = True
        return answer

    def push(self, envelope: Any) -> list[str]:
        nonce = envelope.get("nonce") if isinstance(envelope, dict) else None
        with self._lock:
            attested = isinstance(nonce, str) and self._pending.pop(nonce, "absent") is None
        if not attested:
            raise ProvisionError("that nonce was not attested by this TD, or was already used")
        bundle = unseal(self._private, envelope, self.store.supplier_ids)
        self.store.accept(bundle)
        return self.store.fields()


async def _json_body(request: Request) -> Any:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) > _MAX_BODY_BYTES:
                raise ProvisionError(f"the body is larger than {_MAX_BODY_BYTES} bytes")
        except ValueError:
            raise ProvisionError("bad Content-Length") from None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY_BYTES:
            raise ProvisionError(f"the body is larger than {_MAX_BODY_BYTES} bytes")
    try:
        return json.loads(body or b"{}")
    except ValueError:
        raise ProvisionError("the body is not JSON") from None


def build_provision_app(prov: Provisioner) -> Starlette:
    async def attest(request: Request) -> JSONResponse:
        if prov.store.ready:
            # After the one push there is nothing left to do here, and the port must not stay
            # open as an oracle for approved-image quotes over chosen nonces.
            return JSONResponse({"error": "already provisioned"}, status_code=409)
        try:
            body = await _json_body(request)
        except ProvisionError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        nonce = body.get("nonce") if isinstance(body, dict) else None
        try:
            sealed.parse_provision_nonce(nonce)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        async with prov._quoting:
            try:
                answer = await asyncio.to_thread(prov.attest, nonce)
            except (sealed.AttestError, ValueError) as e:
                log.warning("provisioning quote failed: %s", e)
                return JSONResponse({"error": "attestation unavailable"}, status_code=503)
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    async def push(request: Request) -> JSONResponse:
        if prov.store.ready:
            return JSONResponse({"error": "already provisioned"}, status_code=409)
        try:
            body = await _json_body(request)
            fields = await asyncio.to_thread(prov.push, body)
        except ProvisionError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"provisioned": True, "fields": fields})

    async def status(request: Request) -> JSONResponse:
        return JSONResponse({"provisioned": prov.store.ready, "mock": prov.source.mock})

    return Starlette(
        routes=[
            Route(ATTEST_PATH, attest, methods=["POST"]),
            Route(PUSH_PATH, push, methods=["POST"]),
            Route(STATUS_PATH, status, methods=["GET"]),
        ]
    )
