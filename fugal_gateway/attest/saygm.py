"""Is the SayGM endpoint we send prompts to a measured TDX machine? The gateway checks it
itself, and only then may a SayGM route count as ``attested`` (the Verified preset).

Why this can be checked at all (read 2026-12-03, docs/SAYGM_ATTESTATION.md has the
evidence): ``api.saygm.com`` is served by SayGM's gateway CVM on Phala (dstack), and TLS
ends INSIDE that CVM. Its certificate is an ordinary Let's Encrypt one, not an RA-TLS
certificate, but the key was made in the CVM and the CVM publishes evidence that binds it
(dstack-ingress): ``/evidences/quote.json`` is a TDX quote whose ``report_data`` is
``sha256(sha256sum.txt) || 32 zero bytes``, and ``sha256sum.txt`` lists the hash of
``cert-<host>.pem``. Separately, ``/attestation/info?nonce=`` returns a FRESH quote from the
same CVM whose ``report_data`` is ``sha512(gateway_pubkey || nonce)``.

What ``verify_evidence`` requires, all of it, or the verdict is a failure:

1. Every response came over a connection presenting ONE TLS key (its SPKI SHA-256).
2. The fresh quote: our nonce echoed; genuine (DCAP), not a debug TD; its base measurement,
   and the compose hash and app id replayed out of its RTMR3 event log, are on the pinned
   allow-list; its ``report_data`` is ``sha512(gateway_pubkey || our nonce)``.
3. The evidence quote: genuine and not debug, and from the SAME TD: same base, compose
   hash, app id and instance id (replayed from its own log against its own RTMR3).
4. The evidence quote's ``report_data`` is ``sha256(sha256sum.txt) || 32 zero bytes``;
   that file lists ``cert-<host>.pem`` with the hash of the certificate we fetched; the
   certificate names the host; and its key is the key the live connection presented.

So: the TLS key we talk to was produced by, and published by, a TD running the approved
image (3, 4), and that TD instance is running right now (2: fresh nonce, same instance).

What it does NOT prove: what the measured code does (SayGM's gateway is closed source; the
allow-list pins what SayGM ran when we looked, not a reviewed build), and nothing about the
upstream model provider (a frontier request leaves the TEE, as SayGM's privacy page says).
That is the same meaning ``attested`` has for a Fugal miner relay.

Where things run. The quote checks need the subnet package (``fugal_subnet.tee``) and
``dcap-qvl``, installed only in the control process's environment, exactly like relay
attestation. So the control side runs ``refresh`` on a timer (``python -m
fugal_gateway.attest.saygm refresh``) and writes a small status file; the serving side
reads it (``StatusReader``):

- ``AttestedPinTransport`` is the SayGM supplier's SECOND transport, used only for
  requests whose preset is Verified (``UpstreamRequest.need_attested``). It opens a
  connection only to the TLS key of the last successful verification (and a normal
  CA-checked certificate); any other key is refused before one request byte is written.
  This is what binds the check to the connection a Verified prompt travels on. Every other
  preset uses the supplier's normal transport and never depends on the attestation state.
- ``SaygmAttestationGate.install`` marks SayGM routes ``attested`` (``attested_by
  "saygm-tdx"``, docs/CONTRACTS.md 3b) only while the last verification succeeded and is
  younger than ``max_age_s``. A failure, an unreadable or missing status file, or a stale
  one: not attested, so Verified skips SayGM (fail closed).

The owner decided on 2026-12-03 that SayGM counts as Verified under this public definition:
"the supplier's gateway runs a measured program inside a TEE, and we check its attestation
before sending; the code is the supplier's own; model makers aren't attested".
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import ssl
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import httpcore
import httpx

from fugal_gateway.registry.attest import (
    PIN_MISMATCH,
    AttestationConfigError,
    _PinnedStream,
    spki_sha256,
)

log = logging.getLogger("fugal_gateway.attest.saygm")

SUPPLIER_ID = "saygm"
ATTESTATION_KIND = "saygm-tdx"  # the suppliers file's ``attestation`` value
DEFAULT_HOST = "api.saygm.com"
INFO_PATH = "/attestation/info"
EVIDENCE_QUOTE_PATH = "/evidences/quote.json"
EVIDENCE_SUMS_PATH = "/evidences/sha256sum.txt"
NONCE_BYTES = 32
MAX_JSON_BYTES = 512 * 1024
MAX_SUMS_BYTES = 8 * 1024
MAX_CERT_BYTES = 64 * 1024
DEFAULT_REFRESH_S = 300
DEFAULT_MAX_AGE_S = 900
STATUS_VERSION = 1


def evidence_cert_name(host: str) -> str:
    return f"cert-{host}.pem"


# Reasons a verdict can carry. Stable strings: they go in the status file and the logs.
R_UNREACHABLE = "endpoint_unreachable"
R_TLS_SPLIT = "responses_came_over_different_tls_keys"
R_INFO = "attestation_info_malformed"
R_NONCE = "nonce_mismatch"
R_PLATFORM = "not_intel_tdx"
R_GATEWAY_BINDING = "report_data_does_not_bind_gateway_key_and_nonce"
R_QUOTE = "quote_unparseable"
R_DEBUG = "debug_td"
R_DCAP = "dcap_verification_failed"
R_COLLATERAL = "collateral_unavailable"
R_MEASUREMENT = "measurement_not_approved"
R_EVENT_LOG = "event_log_malformed"
R_RTMR = "event_log_does_not_match_rtmr3"
R_COMPOSE = "compose_hash_not_approved"
R_APP = "app_id_not_approved"
R_EVIDENCE = "tls_evidence_malformed"
R_EVIDENCE_OTHER_TD = "tls_evidence_from_another_td"
R_EVIDENCE_REPORT_DATA = "tls_evidence_report_data_mismatch"
R_CERT_NOT_LISTED = "certificate_not_in_evidence"
R_CERT_HASH = "certificate_hash_mismatch"
R_CERT_HOST = "certificate_not_for_host"
R_TLS_NOT_BOUND = "served_tls_key_not_the_attested_key"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
_SUM_LINE = re.compile(r"([0-9a-f]{64}) [ *]?(\S+)")


# --------------------------------------------------------------------------- allow-list


@dataclass(frozen=True)
class ApprovedGateway:
    """One approved SayGM gateway image: the base measurement (``sha256(MRTD||RTMR1||
    RTMR2)``, the subnet's ``measurement_id``), the dstack compose hash and the app id."""

    base: str
    compose_hash: str
    app_id: str


@dataclass(frozen=True)
class ApprovedList:
    host: str
    entries: tuple[ApprovedGateway, ...]

    def refusal(self, base: str, compose_hash: str, app_id: str) -> str | None:
        same_base = [e for e in self.entries if e.base == base]
        if not same_base:
            return R_MEASUREMENT
        same_app = [e for e in same_base if e.compose_hash == compose_hash]
        if not same_app:
            return R_COMPOSE
        if not any(e.app_id == app_id for e in same_app):
            return R_APP
        return None


def parse_approved(doc: Any) -> ApprovedList:
    """Parse the allow-list document (``deploy/saygm-attestation.production.json``).
    Anything malformed is our own setup error (``AttestationConfigError``), never a
    verdict, and an empty list is refused: it would approve nothing silently."""
    if not isinstance(doc, Mapping) or doc.get("supplier_id") != SUPPLIER_ID:
        raise AttestationConfigError("approved list: supplier_id must be 'saygm'")
    host = doc.get("host")
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        raise AttestationConfigError("approved list: host must be a lower-case DNS name")
    raw = doc.get("entries")
    if not isinstance(raw, list) or not raw:
        raise AttestationConfigError("approved list: entries must be a non-empty list")
    entries = []
    for i, e in enumerate(raw):
        if not isinstance(e, Mapping):
            raise AttestationConfigError(f"approved list: entry {i} is not an object")
        base, compose, app = e.get("base"), e.get("compose_hash"), e.get("app_id")
        if not (
            isinstance(base, str)
            and _HEX64.fullmatch(base)
            and isinstance(compose, str)
            and _HEX64.fullmatch(compose)
            and isinstance(app, str)
            and _HEX40.fullmatch(app)
        ):
            raise AttestationConfigError(
                f"approved list: entry {i} needs base and compose_hash (64 lower-case hex) "
                "and app_id (40 lower-case hex)"
            )
        entries.append(ApprovedGateway(base, compose, app))
    return ApprovedList(host=host, entries=tuple(entries))


def load_approved(path: str) -> ApprovedList:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise AttestationConfigError(f"approved list {path}: {type(e).__name__}") from e
    return parse_approved(doc)


# --------------------------------------------------------------------------- verdict


@dataclass(frozen=True)
class Evidence:
    """Everything one verification reads, as fetched. A recorded fixture is one of these."""

    host: str
    nonce: bytes
    info: bytes  # GET /attestation/info?nonce=
    evidence_quote: bytes  # GET /evidences/quote.json
    sums: bytes  # GET /evidences/sha256sum.txt
    cert_pem: bytes  # GET /evidences/cert-<host>.pem
    # SPKI SHA-256 of the server certificate on the connection each response came over.
    peer_spki: tuple[str, ...]


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    # Our side could not judge (network, collateral): not evidence against SayGM.
    unverifiable: bool = False
    spki_sha256: str = ""
    base: str = ""
    compose_hash: str = ""
    app_id: str = ""
    instance_id: str = ""
    gateway_id: str = ""


class _Fail(Exception):
    def __init__(self, reason: str, unverifiable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.unverifiable = unverifiable


@dataclass(frozen=True)
class _Td:
    base: str
    compose_hash: str
    app_id: str
    instance_id: str
    report_data: bytes


def _with_digests(blocks: Any, events: Sequence[Any], version: int) -> list[dict]:
    """dstack 0.5 logs runtime (RTMR3) events with an empty digest. Fill it from the
    event's own name and payload; the replay then has to reproduce the register the CPU
    signed, so a filled digest is believed exactly as far as a sent one would be."""
    out = []
    for ev in events:
        if not isinstance(ev, Mapping):
            raise ValueError("an event is not an object")
        ev = dict(ev)
        if int(ev.get("imr", -1)) == 3 and not ev.get("digest"):
            payload = ev.get("event_payload", "")
            if not isinstance(payload, str):
                raise ValueError("event payload is not hex")
            ev["digest"] = blocks.dstack_event_digest(
                str(ev.get("event", "")), bytes.fromhex(payload), version
            )
        out.append(ev)
    return out


def _check_quote(blocks: Any, quote_bytes: bytes, events: Any, pccs_url: str | None) -> _Td:
    """Genuine, not debug, and what it ran (base; compose hash, app id and instance id
    from the replayed RTMR3 log). Raises ``_Fail`` for anything the quote's bytes cause."""
    b = blocks
    if not isinstance(events, list):
        raise _Fail(R_EVENT_LOG)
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
        raise AttestationConfigError("DCAP verification is not installed") from e
    except b.CollateralUnavailable:
        raise _Fail(R_COLLATERAL, unverifiable=True) from None
    except Exception:  # noqa: BLE001
        raise _Fail(R_DCAP) from None
    if dcap_ok is not True:
        raise _Fail(R_DCAP)
    try:
        base = b.measurement_id(quote)
        report_data = bytes(b.extract_report_data(quote_bytes))
    except Exception:  # noqa: BLE001
        raise _Fail(R_QUOTE) from None
    seen = None
    malformed = False
    for version in (1, 2):  # the two encodings dstack has used for runtime events
        try:
            replayed, got = b.replay_event_log(_with_digests(b, events, version), imr=3)
        except Exception:  # noqa: BLE001
            malformed = True
            continue
        if isinstance(replayed, str) and hmac.compare_digest(replayed, quote.rtmr3):
            seen = got
            break
    if seen is None:
        raise _Fail(R_EVENT_LOG if malformed else R_RTMR)

    def field(name: str) -> str:
        v = seen.get(name, b"")
        return v.hex() if isinstance(v, bytes | bytearray) else ""

    return _Td(
        base=str(base),
        compose_hash=field("compose-hash"),
        app_id=field("app-id"),
        instance_id=field("instance-id"),
        report_data=report_data,
    )


def _b64(value: Any) -> bytes:
    if not isinstance(value, str):
        raise ValueError("not a string")
    return base64.b64decode(value, validate=True)


def _events(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _cert_names_host(cert: Any, host: str) -> bool:
    from cryptography import x509

    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    except x509.ExtensionNotFound:
        return False
    for name in san.value.get_values_for_type(x509.DNSName):
        name = name.lower()
        if name == host:
            return True
        if name.startswith("*.") and host.partition(".")[2] == name[2:]:
            return True
    return False


def verify_evidence(
    ev: Evidence,
    approved: ApprovedList | None,
    blocks: Any,
    pccs_url: str | None,
) -> Verdict:
    """Judge one fetched ``Evidence``. Blocking (DCAP fetches collateral): call it in a
    thread. ``approved=None`` skips ONLY the allow-list comparison and is for the
    ``observe`` command (reading the values for a new allow-list entry); the serving path
    never passes None. Raises only ``AttestationConfigError`` (our own setup)."""
    if approved is not None and ev.host != approved.host:
        raise AttestationConfigError(f"evidence is for {ev.host}, the list for {approved.host}")
    try:
        return _verify(ev, approved, blocks, pccs_url)
    except _Fail as f:
        return Verdict(ok=False, reason=f.reason, unverifiable=f.unverifiable)


def _verify(ev: Evidence, approved: ApprovedList | None, b: Any, pccs_url: str | None) -> Verdict:
    # 1. One TLS key for every response.
    keys = set(ev.peer_spki)
    if not keys:
        raise _Fail(R_UNREACHABLE, unverifiable=True)
    if len(keys) != 1 or len(ev.peer_spki) < 4:
        raise _Fail(R_TLS_SPLIT)
    (peer,) = keys
    if not isinstance(peer, str) or not _HEX64.fullmatch(peer):
        raise _Fail(R_TLS_SPLIT)

    # 2. The fresh quote.
    try:
        info = json.loads(ev.info)
        if not isinstance(info, dict):
            raise ValueError("not an object")
        platform = info.get("tee_platform")
        echoed = _b64(info.get("nonce"))
        gateway_pub = _b64(info.get("gateway_pubkey"))
        quote = _b64(info.get("quote"))
        events = _events(info.get("event_log"))
        gateway_id = info.get("gateway_id", "")
    except (ValueError, binascii.Error):
        raise _Fail(R_INFO) from None
    if platform != "intel-tdx":
        raise _Fail(R_PLATFORM)
    if not hmac.compare_digest(echoed, ev.nonce):
        raise _Fail(R_NONCE)
    if len(gateway_pub) != 32:
        raise _Fail(R_INFO)
    td = _check_quote(b, quote, events, pccs_url)
    if approved is not None:
        refusal = approved.refusal(td.base, td.compose_hash, td.app_id)
        if refusal:
            raise _Fail(refusal)
    if not hmac.compare_digest(td.report_data, hashlib.sha512(gateway_pub + ev.nonce).digest()):
        raise _Fail(R_GATEWAY_BINDING)

    # 3. The TLS evidence quote, from the same TD.
    try:
        evq = json.loads(ev.evidence_quote)
        if not isinstance(evq, dict) or not isinstance(evq.get("quote"), str):
            raise ValueError("no quote")
        e_quote = bytes.fromhex(evq["quote"])
        e_events = _events(evq.get("event_log"))
    except ValueError:
        raise _Fail(R_EVIDENCE) from None
    etd = _check_quote(b, e_quote, e_events, pccs_url)
    if (etd.base, etd.compose_hash, etd.app_id, etd.instance_id) != (
        td.base,
        td.compose_hash,
        td.app_id,
        td.instance_id,
    ) or not td.instance_id:
        raise _Fail(R_EVIDENCE_OTHER_TD)

    # 4. The quote covers the checksum file, which covers the certificate, whose key is
    #    the one the live connection presented.
    if not hmac.compare_digest(etd.report_data, hashlib.sha256(ev.sums).digest() + b"\0" * 32):
        raise _Fail(R_EVIDENCE_REPORT_DATA)
    listed: dict[str, str] = {}
    try:
        text = ev.sums.decode("ascii")
    except UnicodeDecodeError:
        raise _Fail(R_EVIDENCE) from None
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _SUM_LINE.fullmatch(line.strip())
        if not m or m.group(2) in listed:
            raise _Fail(R_EVIDENCE)
        listed[m.group(2)] = m.group(1)
    want = listed.get(evidence_cert_name(ev.host))
    if want is None:
        raise _Fail(R_CERT_NOT_LISTED)
    if not hmac.compare_digest(want, hashlib.sha256(ev.cert_pem).hexdigest()):
        raise _Fail(R_CERT_HASH)
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding

        cert = x509.load_pem_x509_certificates(ev.cert_pem)[0]
        cert_spki = spki_sha256(cert.public_bytes(Encoding.DER))
    except Exception:  # noqa: BLE001
        raise _Fail(R_EVIDENCE) from None
    if not _cert_names_host(cert, ev.host):
        raise _Fail(R_CERT_HOST)
    if not hmac.compare_digest(cert_spki, peer):
        raise _Fail(R_TLS_NOT_BOUND)

    return Verdict(
        ok=True,
        spki_sha256=peer,
        base=td.base,
        compose_hash=td.compose_hash,
        app_id=td.app_id,
        instance_id=td.instance_id,
        gateway_id=gateway_id[:128] if isinstance(gateway_id, str) else "",
    )


def load_blocks() -> SimpleNamespace:
    """The subnet's quote building blocks, as relay attestation uses them, plus the dstack
    event digest. Only the control process's environment has them."""
    from fugal_gateway.registry.attest import _load_subnet_blocks

    b = _load_subnet_blocks()
    try:
        from fugal_subnet.tee.attestation import dstack_event_digest
    except ImportError as e:
        raise AttestationConfigError("fugal_subnet.tee.attestation is missing") from e
    b.dstack_event_digest = dstack_event_digest
    return b


def default_pccs_url() -> str:
    try:
        from fugal_subnet.config import TEE_PCCS_URL
    except ImportError as e:
        raise AttestationConfigError("fugal_subnet.config is missing") from e
    url = (TEE_PCCS_URL or "").strip()
    if not url:
        raise AttestationConfigError("no PCCS URL configured for DCAP collateral")
    return url


# --------------------------------------------------------------------------- fetch


def _peer_spki(resp: httpx.Response) -> str:
    stream = resp.extensions.get("network_stream")
    ssl_object = stream.get_extra_info("ssl_object") if stream is not None else None
    der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
    if not der:
        raise httpx.ConnectError("no peer certificate on the connection")
    return spki_sha256(der)


async def _get(
    client: httpx.AsyncClient, path: str, cap: int, params: Mapping[str, str] | None = None
) -> tuple[bytes, str]:
    async with client.stream("GET", path, params=params) as resp:
        if resp.status_code != 200:
            raise httpx.HTTPStatusError("not 200", request=resp.request, response=resp)
        spki = _peer_spki(resp)
        chunks, size = [], 0
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > cap:
                raise ValueError(f"{path} is too large")
            chunks.append(chunk)
        return b"".join(chunks), spki


def _client(host: str, timeout_s: float) -> httpx.AsyncClient:
    import certifi

    return httpx.AsyncClient(
        base_url=f"https://{host}",
        verify=ssl.create_default_context(cafile=certifi.where()),
        timeout=timeout_s,
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
    )


async def fetch_evidence(
    host: str = DEFAULT_HOST,
    *,
    client: httpx.AsyncClient | None = None,
    nonce: bytes | None = None,
    timeout_s: float = 20.0,
) -> Evidence:
    """Fetch what ``verify_evidence`` reads, recording the TLS key of each response's
    connection. Public, unauthenticated GETs; no key is sent. Raises on any HTTP or
    network failure."""
    nonce = nonce if nonce is not None else secrets.token_bytes(NONCE_BYTES)
    own = client is None
    c = client or _client(host, timeout_s)
    try:
        info, s1 = await _get(
            c, INFO_PATH, MAX_JSON_BYTES, {"nonce": base64.b64encode(nonce).decode()}
        )
        quote, s2 = await _get(c, EVIDENCE_QUOTE_PATH, MAX_JSON_BYTES)
        sums, s3 = await _get(c, EVIDENCE_SUMS_PATH, MAX_SUMS_BYTES)
        cert, s4 = await _get(c, f"/evidences/{evidence_cert_name(host)}", MAX_CERT_BYTES)
    finally:
        if own:
            await c.aclose()
    return Evidence(host, nonce, info, quote, sums, cert, (s1, s2, s3, s4))


# --------------------------------------------------------------------------- status file


def read_status(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and doc.get("version") == STATUS_VERSION else None


def next_status(prev: Mapping[str, Any] | None, verdict: Verdict, host: str, now: int) -> dict:
    """The status after one verification. A success sets the pin and ``verified_at``. A
    definite failure withdraws both (Verified requests to SayGM are then refused). A failure
    of our own side (network, collateral) keeps them, so the pin still holds and the
    route stops counting as attested once ``verified_at`` ages past the limit."""
    keep = prev is not None and prev.get("host") == host and verdict.unverifiable and not verdict.ok
    doc: dict[str, Any] = {
        "version": STATUS_VERSION,
        "supplier_id": SUPPLIER_ID,
        "host": host,
        "checked_at": now,
        "last_ok": verdict.ok,
        "last_reason": verdict.reason,
        "verified_at": None,
        "pin_spki_sha256": None,
        "base": "",
        "compose_hash": "",
        "app_id": "",
        "instance_id": "",
        "gateway_id": "",
    }
    if verdict.ok:
        doc.update(
            verified_at=now,
            pin_spki_sha256=verdict.spki_sha256,
            base=verdict.base,
            compose_hash=verdict.compose_hash,
            app_id=verdict.app_id,
            instance_id=verdict.instance_id,
            gateway_id=verdict.gateway_id,
        )
    elif keep:
        for k in ("verified_at", "pin_spki_sha256", "base", "compose_hash", "app_id"):
            doc[k] = prev.get(k)
        doc["instance_id"] = prev.get("instance_id", "")
        doc["gateway_id"] = prev.get("gateway_id", "")
    return doc


def write_status(path: str, doc: Mapping[str, Any]) -> None:
    """Atomic: a reader sees the old file or the new one, never half of one."""
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".saygm-attest-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def refresh(
    *,
    approved: ApprovedList,
    status_path: str,
    blocks: Any,
    pccs_url: str | None,
    client: httpx.AsyncClient | None = None,
    clock: Callable[[], float] = time.time,
) -> Verdict:
    """One verification round: fetch, judge, write the status file. The control side
    runs this on a timer (``DEFAULT_REFRESH_S``)."""
    if not isinstance(approved, ApprovedList):
        raise AttestationConfigError("refresh needs an approved list")
    try:
        ev = await fetch_evidence(approved.host, client=client)
    except Exception as e:  # noqa: BLE001 - any failure to fetch is ours to retry
        log.warning("saygm attestation: fetch failed: %s", type(e).__name__)
        verdict = Verdict(ok=False, reason=R_UNREACHABLE, unverifiable=True)
    else:
        verdict = await asyncio.to_thread(verify_evidence, ev, approved, blocks, pccs_url)
    doc = next_status(read_status(status_path), verdict, approved.host, int(clock()))
    write_status(status_path, doc)
    if verdict.ok:
        log.info(
            "saygm attestation: verified (key %s, compose %s)",
            verdict.spki_sha256[:16],
            verdict.compose_hash[:16],
        )
    else:
        log.warning("saygm attestation: NOT verified: %s", verdict.reason)
    return verdict


# --------------------------------------------------------------------------- serving side


class StatusReader:
    """The serving process's view of the status file. Re-read when it changes (checked at
    most every ``reread_s``). Anything unreadable, for another host, or malformed is no
    status at all: no pin, not attested."""

    def __init__(
        self,
        path: str,
        *,
        host: str = DEFAULT_HOST,
        max_age_s: int = DEFAULT_MAX_AGE_S,
        clock: Callable[[], float] = time.time,
        reread_s: float = 1.0,
    ) -> None:
        if max_age_s <= 0:
            raise ValueError("max_age_s must be positive")
        self.path = path
        self.host = host
        self.max_age_s = max_age_s
        self._clock = clock
        self._reread_s = reread_s
        self._checked = float("-inf")
        self._stamp: tuple[int, int] | None = None
        self._doc: dict | None = None

    def current(self) -> dict | None:
        now = time.monotonic()  # the re-read throttle; the wall clock only judges age
        if now - self._checked >= self._reread_s:
            self._checked = now
            try:
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
            if stamp != self._stamp:
                self._stamp = stamp
                self._doc = read_status(self.path) if stamp is not None else None
        doc = self._doc
        if doc is None or doc.get("host") != self.host or doc.get("supplier_id") != SUPPLIER_ID:
            return None
        return doc

    def pin(self) -> str | None:
        doc = self.current()
        pin = doc.get("pin_spki_sha256") if doc else None
        return pin if isinstance(pin, str) and _HEX64.fullmatch(pin) else None

    def attested(self) -> bool:
        doc = self.current()
        if doc is None or self.pin() is None:
            return False
        at = doc.get("verified_at")
        if not isinstance(at, int) or isinstance(at, bool):
            return False
        age = self._clock() - at
        return 0 <= age <= self.max_age_s

    def health(self) -> dict:
        """For /health: the state, never anything secret (there is nothing secret here)."""
        doc = self.current() or {}
        return {
            "attested": self.attested(),
            "pinned": self.pin() is not None,
            "verified_at": doc.get("verified_at"),
            "checked_at": doc.get("checked_at"),
            "last_reason": doc.get("last_reason"),
            "compose_hash": doc.get("compose_hash"),
        }


class _DynamicPinBackend(httpcore.AsyncNetworkBackend):
    """Each new connection is held to the pin as it stands when the connection opens."""

    def __init__(
        self, pin: Callable[[], str | None], inner: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        self._pin = pin
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = await self._inner.connect_tcp(
            host, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )
        return _PinnedStream(stream, self._pin() or "")  # no pin: matches no key

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("an attested connection is TCP only")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class AttestedPinTransport(httpx.AsyncBaseTransport):
    """The SayGM supplier's transport for Verified requests. A connection is opened only
    if the certificate is valid for the host by the usual CA rules AND its key is the key of
    the last successful verification; otherwise it is closed before a request byte is written
    (``httpx.ConnectError``, message ``PIN_MISMATCH``). https to the verified host only."""

    def __init__(
        self,
        status: StatusReader,
        *,
        limits: httpx.Limits | None = None,
        ssl_context: ssl.SSLContext | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        import certifi

        self.status = status
        limits = limits or httpx.Limits(max_connections=50, max_keepalive_connections=20)
        ctx = ssl_context or ssl.create_default_context(cafile=certifi.where())
        self._settings = (limits, ctx, network_backend)  # for ``fresh``
        self._inner = httpx.AsyncHTTPTransport(verify=ctx, trust_env=False, limits=limits)
        if not hasattr(self._inner, "_pool"):  # the one private name this relies on
            raise RuntimeError("this httpx version has no replaceable connection pool")
        self._inner._pool = httpcore.AsyncConnectionPool(
            ssl_context=ctx,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=_DynamicPinBackend(status.pin, network_backend),
        )
        self._warned_at = float("-inf")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https" or request.url.host != self.status.host:
            raise httpx.UnsupportedProtocol("an attested supplier is called over https only")
        if self.status.pin() is None:  # nothing verified: do not even dial
            raise httpx.ConnectError(PIN_MISMATCH)
        try:
            return await self._inner.handle_async_request(request)
        except httpx.ConnectError as e:
            if PIN_MISMATCH in str(e) and time.monotonic() - self._warned_at > 60:
                self._warned_at = time.monotonic()
                log.warning(
                    "saygm: connection refused: %s is not presenting the attested TLS key "
                    "(pinned: %s)",
                    self.status.host,
                    "yes" if self.status.pin() else "none",
                )
            raise

    def fresh(self) -> AttestedPinTransport:
        """Another transport like this one, with its own connection pool: pinned to the same
        verification (``status``), the same limits and TLS settings. ``httpclient`` makes one
        for each rebuild of the attested client, so a locked pool is really replaced (review
        7, finding 2)."""
        limits, ctx, backend = self._settings
        return AttestedPinTransport(
            self.status, limits=limits, ssl_context=ctx, network_backend=backend
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


class SaygmAttestationGate:
    """The hook between the status and the supplier.

        gate = SaygmAttestationGate(StatusReader(path))
        supplier = build_adapter(cfg, routes, ..., attested_transport=gate.transport())
        gate.install(supplier)

    Only Verified requests (``UpstreamRequest.need_attested``) use the gate's pinned
    transport; every other request keeps the supplier's normal one, so the attestation
    state never touches Best price, Direct only or Zero retention. ``install`` refuses a
    supplier whose attested transport is not this gate's: a route must never be marked
    attested while a Verified prompt could travel on an unchecked connection."""

    def __init__(self, status: StatusReader, *, fail_closed: bool = False) -> None:
        self.status = status
        # fail_closed (the sealed gateway, whose baked list holds SayGM to "saygm-tdx"):
        # while the check is not fresh, SayGM serves NOTHING, not only "not Verified". Only
        # this supplier is affected; every other supplier and route keeps serving.
        self.fail_closed = fail_closed
        self._transport: AttestedPinTransport | None = None
        self._warned = False
        self._closed: bool | None = None  # the state last logged (None: nothing logged yet)

    def transport(self, **kwargs: Any) -> AttestedPinTransport:
        if self._transport is None:
            self._transport = AttestedPinTransport(self.status, **kwargs)
        return self._transport

    def install(self, supplier: Any) -> None:
        if getattr(supplier, "supplier_id", None) != SUPPLIER_ID:
            raise ValueError("the SayGM gate is for the saygm supplier only")
        if (
            self._transport is None
            or getattr(supplier, "_attested_transport", None) is not self._transport
        ):
            raise ValueError("build the supplier with attested_transport=gate.transport()")
        base_url = str(getattr(supplier, "base_url", ""))
        if httpx.URL(base_url).host != self.status.host:
            raise ValueError("the supplier's base_url is not the attested host")
        listed = supplier.routes

        def routes() -> Sequence[Any]:
            return self.mark(listed())

        supplier.routes = routes
        supplier.attestation_health = self.status.health

    def mark(self, routes: Sequence[Any]) -> tuple:
        """The routes, ``attested`` (by ``saygm-tdx``) while the check is fresh. With
        ``fail_closed``, no route at all while it is not."""
        attested = self.status.attested()
        if self.fail_closed:
            self._log_state(closed=not attested)
            if not attested:
                return ()
        if not attested:
            return tuple(routes)
        out = []
        for r in routes:
            if r.attested:
                out.append(r)
                continue
            try:
                out.append(dataclasses.replace(r, attested=True, attested_by=ATTESTATION_KIND))
            except ValueError:  # the contract refuses it: never attested by accident
                if not self._warned:
                    self._warned = True
                    log.error("saygm: route %s cannot be marked attested", r.route_id)
                out.append(r)
        return tuple(out)

    def _log_state(self, *, closed: bool) -> None:
        """One line each time SayGM is switched off or back on by its attestation."""
        if closed == self._closed:
            return
        self._closed = closed
        h = self.status.health()
        if closed:
            log.error(
                "saygm attestation not verified (last reason: %s; compose %s; verified_at %s):"
                " SayGM routes are OFF until the check passes (fail closed; other suppliers"
                " are not affected)",
                h.get("last_reason") or "no status yet",
                h.get("compose_hash"),
                h.get("verified_at"),
            )
        else:
            log.info(
                "saygm attestation verified (compose %s): SayGM routes are on",
                h.get("compose_hash"),
            )


# --------------------------------------------------------------------------- CLI


def _verdict_json(v: Verdict) -> str:
    return json.dumps(dataclasses.asdict(v), indent=2, sort_keys=True)


async def _main(argv: Sequence[str]) -> int:
    p = argparse.ArgumentParser(
        prog="python -m fugal_gateway.attest.saygm",
        description="Verify SayGM's gateway attestation (public, unauthenticated reads).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "refresh", "observe", "record"):
        sp = sub.add_parser(name)
        sp.add_argument("--host", default=DEFAULT_HOST)
        sp.add_argument("--pccs-url", default=None)
        if name in ("check", "refresh"):
            sp.add_argument("--approved", required=True)
        if name == "refresh":
            sp.add_argument("--status", required=True)
            sp.add_argument("--every", type=int, default=0, help="seconds; 0 runs once")
        if name == "record":
            sp.add_argument("--out", required=True, help="an empty directory")
    a = p.parse_args(argv)

    if a.cmd == "record":  # raw evidence for a test fixture; nothing is judged
        ev = await fetch_evidence(a.host)
        os.makedirs(a.out, exist_ok=True)
        for fname, data in (
            ("info.json", ev.info),
            ("evidence_quote.json", ev.evidence_quote),
            ("sha256sum.txt", ev.sums),
            ("served_cert.crt", ev.cert_pem),  # *.pem is gitignored
        ):
            with open(os.path.join(a.out, fname), "wb") as f:
                f.write(data)
        meta = {
            "host": a.host,
            "nonce_b64": base64.b64encode(ev.nonce).decode(),
            "peer_spki_sha256": list(ev.peer_spki),
            "read_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with open(os.path.join(a.out, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        print(json.dumps(meta, indent=2))
        return 0

    blocks = load_blocks()
    pccs = a.pccs_url or default_pccs_url()
    if a.cmd == "refresh":
        approved = load_approved(a.approved)
        if approved.host != a.host:
            raise AttestationConfigError("--host differs from the approved list's host")
        while True:
            v = await refresh(approved=approved, status_path=a.status, blocks=blocks, pccs_url=pccs)
            if a.every <= 0:
                return 0 if v.ok else 1
            await asyncio.sleep(a.every)
    approved = load_approved(a.approved) if a.cmd == "check" else None
    ev = await fetch_evidence(a.host)
    v = await asyncio.to_thread(verify_evidence, ev, approved, blocks, pccs)
    print(_verdict_json(v))
    if a.cmd == "observe":
        print(
            "observe skips ONLY the allow-list; review the values before adding an entry"
            if v.ok
            else "observe: verification failed before the allow-list; add nothing",
            file=sys.stderr,
        )
    return 0 if v.ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        return asyncio.run(_main(sys.argv[1:] if argv is None else argv))
    except AttestationConfigError as e:
        print(f"setup error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
