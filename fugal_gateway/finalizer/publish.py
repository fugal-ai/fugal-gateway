"""Where an epoch's files go, and the rules for putting them there.

A ``Publisher`` is two operations on a key-value store: ``get`` and ``put``. Keys are
``inference/v1/<epoch_id>/<file>``, plus the unsigned ledger index ``inference/v1/index.json``
(``job.index_bytes``; one whole object, replaced as epochs are published). Two
implementations:

- ``LocalDirPublisher``: a directory. The offline rehearsal serves that directory over
  HTTP, and it is what the tests use.
- ``S3Publisher``: an S3-compatible bucket, called with plain ``httpx`` and AWS
  Signature Version 4 (single-request GET and PUT of one object, path-style addressing).
  The signing function is checked against the two worked examples in the S3 API
  reference; it has not been run against a real bucket from this package.

``publish_epoch`` is the only way files are written, and it holds the rules:

- Upload order ends with ``_FINALIZED``. Until that marker exists the epoch is not
  published, whatever else is there, and a reader must ignore it.
- A crash at any point is repaired by running it again with the same files: files already
  there with the same bytes are skipped, leftovers of an unfinished attempt are replaced.
- Once ``_FINALIZED`` exists the epoch is immutable. The same bytes again are a no-op.
  Different bytes are refused with ``ImmutableArtifactError`` and an error in the log,
  and nothing is written.

One finalizer writes to a store. Two writers racing on the same epoch are not guarded
against here; the control process runs a single job.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from .artifact import FINALIZED, ArtifactError, epoch_prefix, upload_order
from .epoch import atomic_write

log = logging.getLogger("fugal_gateway.finalizer")

PUBLISHED = "published"
ALREADY_PUBLISHED = "already_published"


class PublishError(RuntimeError):
    """The store could not be read or written. Nothing is assumed; run it again."""


class ImmutableArtifactError(PublishError):
    """Different bytes were offered for an epoch that is already finalized. Refused."""


class Publisher(Protocol):
    def get(self, key: str) -> bytes | None:
        """The object's bytes, or None if there is no such object."""

    def put(self, key: str, data: bytes) -> None:
        """Store the object whole (never a partial object under its final name)."""


def _key(key: str) -> str:
    parts = key.split("/") if isinstance(key, str) else [""]
    if not key or key.startswith("/") or "\\" in key or any(p in ("", ".", "..") for p in parts):
        raise PublishError(f"unusable object key {key!r}")
    return key


def read_finalized(publisher: Publisher, epoch_id: str) -> bytes | None:
    """The content of the epoch's ``_FINALIZED`` marker, or None if it is not published."""
    return publisher.get(f"{epoch_prefix(epoch_id)}/{FINALIZED}")


def publish_epoch(publisher: Publisher, epoch_id: str, files: Mapping[str, bytes]) -> str:
    """Upload the five files, ``_FINALIZED`` last. Returns ``PUBLISHED`` or
    ``ALREADY_PUBLISHED``. See the module docstring for the rules."""
    try:
        order = upload_order(files)
    except ArtifactError as e:
        raise PublishError(str(e)) from None
    prefix = epoch_prefix(epoch_id)
    marker = publisher.get(f"{prefix}/{FINALIZED}")
    if marker is not None:
        for name in order:
            there = marker if name == FINALIZED else publisher.get(f"{prefix}/{name}")
            if there != files[name]:
                log.error(
                    "finalizer: REFUSED to change finalized epoch %s: %s differs from what "
                    "is published",
                    epoch_id,
                    name,
                )
                raise ImmutableArtifactError(
                    f"epoch {epoch_id} is finalized and {name} differs; published files "
                    "are immutable"
                )
        return ALREADY_PUBLISHED
    for name in order:
        key = f"{prefix}/{name}"
        if name != FINALIZED:
            there = publisher.get(key)
            if there == files[name]:
                continue  # an earlier attempt got this far
            if there is not None:
                log.warning(
                    "finalizer: replacing %s left by an unfinished attempt at epoch %s",
                    name,
                    epoch_id,
                )
        publisher.put(key, files[name])
    return PUBLISHED


# --------------------------------------------------------------------- local directory


class LocalDirPublisher:
    """Objects as files under ``root``. A put writes a temporary file, fsyncs it and
    renames it into place (``epoch.atomic_write``), so a reader never sees half a file.
    As a second guard, a put into a directory that already holds ``_FINALIZED`` is
    refused unless the bytes are the ones already there."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*_key(key).split("/"))

    def get(self, key: str) -> bytes | None:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise PublishError(f"cannot read {key}: {type(e).__name__}") from e

    def put(self, key: str, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise PublishError("objects are bytes")
        path = self._path(key)
        try:
            if (path.parent / FINALIZED).exists():
                if path.exists() and path.read_bytes() == data:
                    return
                raise ImmutableArtifactError(f"{path.parent.name} is finalized; refusing {key}")
            atomic_write(path, data)
        except OSError as e:
            raise PublishError(f"cannot write {key}: {type(e).__name__}") from e


# ------------------------------------------------------------------------------- S3

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _uri(text: str, safe: str = "") -> str:
    """AWS URI encoding: everything but unreserved characters, upper-case hex."""
    return quote(text, safe="-_.~" + safe)


def sigv4_authorization(
    method: str,
    *,
    path: str,
    query: Mapping[str, str] | None = None,
    headers: Mapping[str, str],
    payload_sha256: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    service: str = "s3",
) -> str:
    """The ``Authorization`` header value for one request (AWS Signature Version 4).

    ``path`` is the UNENCODED absolute path. ``headers`` are the headers to sign and must
    include ``host`` and ``x-amz-date`` (``YYYYMMDDTHHMMSSZ``); every header passed is
    signed. S3 rules: the path is encoded once, and the payload hash is given explicitly.
    """
    signed = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    amz_date = signed["x-amz-date"]
    names = sorted(signed)
    canonical_request = "\n".join(
        [
            method.upper(),
            _uri(path, safe="/"),
            "&".join(f"{_uri(k)}={_uri(v)}" for k, v in sorted((query or {}).items())),
            "".join(f"{n}:{signed[n]}\n" for n in names),
            ";".join(names),
            payload_sha256,
        ]
    )
    scope = f"{amz_date[:8]}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ]
    )
    key = _hmac(("AWS4" + secret_access_key).encode(), amz_date[:8])
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )


class S3Publisher:
    """Objects in an S3-compatible bucket at ``<endpoint>/<bucket>/<key_prefix><key>``.

    Credentials are constructor arguments read by the control process from its own
    secret store; they are never logged and ``repr`` leaves them out. Error messages
    carry the HTTP status and the key, never a response body or a header.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        region: str,
        access_key_id: str,
        secret_access_key: str,
        key_prefix: str = "",
        client: httpx.Client | None = None,
        timeout_s: float = 30.0,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        url = httpx.URL(endpoint)
        if url.scheme not in ("https", "http") or not url.host:
            raise PublishError("the S3 endpoint must be an http(s) URL")
        if not bucket or "/" in bucket or not access_key_id or not secret_access_key:
            raise PublishError("S3 needs a bucket name and both halves of a credential")
        if key_prefix and not key_prefix.endswith("/"):
            raise PublishError("key_prefix must end with '/'")
        self._base = f"{url.scheme}://{url.netloc.decode()}"
        self._host = url.netloc.decode()
        self._root = (url.path.rstrip("/") or "") + f"/{bucket}/"
        self._bucket, self._region, self._prefix = bucket, region, key_prefix
        self._akid, self._secret = access_key_id, secret_access_key
        self._client = client or httpx.Client(timeout=timeout_s)
        self._now = now

    def __repr__(self) -> str:
        return f"S3Publisher(endpoint={self._base!r}, bucket={self._bucket!r})"

    def _send(self, method: str, key: str, body: bytes) -> httpx.Response:
        path = self._root + self._prefix + _key(key)
        payload = hashlib.sha256(body).hexdigest() if body else _EMPTY_SHA256
        headers = {
            "host": self._host,
            "x-amz-content-sha256": payload,
            "x-amz-date": self._now().astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ"),
        }
        headers["authorization"] = sigv4_authorization(
            method,
            path=path,
            headers=headers,
            payload_sha256=payload,
            access_key_id=self._akid,
            secret_access_key=self._secret,
            region=self._region,
        )
        try:
            return self._client.request(
                method, self._base + _uri(path, safe="/"), headers=headers, content=body
            )
        except httpx.HTTPError as e:
            raise PublishError(f"S3 {method} {key} failed: {type(e).__name__}") from None

    def get(self, key: str) -> bytes | None:
        r = self._send("GET", key, b"")
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise PublishError(f"S3 GET {key} returned HTTP {r.status_code}")
        return r.content

    def put(self, key: str, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise PublishError("objects are bytes")
        r = self._send("PUT", key, data)
        if r.status_code not in (200, 201, 204):
            raise PublishError(f"S3 PUT {key} returned HTTP {r.status_code}")
