"""Shared pieces for the sealed-gateway attestation tests: a local TLS front with a
self-signed certificate, the recorded real attestation, and its collateral.

Recorded fixtures in tests/fixtures/sealed/ (no network in any test):

- attestation_A.bin, app-compose_A.json, collateral_00806F050000.json and the Google EK/AK
  certificates: copied from fugal-subnet (MIT) tests/fixtures and fugal_subnet/tee/roots at
  validator-v0.16.0 (9743fd3). A real dstack attestation from a GCP TDX test TD (2026-11),
  its compose, and DCAP collateral recorded from the PCCS on 2026-11-09.
- endorsement_c1ee9c16.binarypb: Google's signed launch endorsement for that quote's MRTD,
  fetched 2026-12-14 from storage.googleapis.com/gce_tcb_integrity/ovmf_x64_csm/tdx/.
- gce_cc_tcb_root_1.der: https://pki.goog/cloud_integrity/GCE-cc-tcb-root_1.crt, 2026-12-14.
"""

from __future__ import annotations

import datetime
import json
import socket
import ssl
import threading
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sealed"
FETCHED_AT = 1794187155  # 2026-11-09T00:39:15Z, when the collateral was recorded


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def recorded_collateral(_quote: bytes = b""):
    import dcap_qvl

    return dcap_qvl.QuoteCollateralV3.from_json(
        (FIXTURES / "collateral_00806F050000.json").read_text()
    )


def self_signed(tmp: Path, names: tuple[str, ...] = ("localhost", "api.test")) -> Path:
    """A P-256 certificate and key for `names`, as one PEM file (also its own CA file)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp / "front.pem"
    pem.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return pem


def cert_der(pem: Path) -> bytes:
    text = pem.read_text()
    end = "-----END CERTIFICATE-----"
    return ssl.PEM_cert_to_DER_cert(text[: text.index(end) + len(end)])


class TlsFront:
    """A TLS server on 127.0.0.1 that completes handshakes and closes: what the attest
    process reads the served key from."""

    def __init__(self, pem: Path) -> None:
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(pem))
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.handshakes = 0
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        self.sock.settimeout(0.2)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except (TimeoutError, OSError):
                continue
            try:
                with self.ctx.wrap_socket(conn, server_side=True) as tls:
                    self.handshakes += 1
                    tls.settimeout(1)
                    try:
                        tls.recv(1)
                    except (OSError, ssl.SSLError):
                        pass
            except (OSError, ssl.SSLError):
                conn.close()

    def close(self) -> None:
        self._stop = True
        self._thread.join(2)
        self.sock.close()


def real_document(nonce_hex: str, spki_hex: str) -> dict:
    """A document of the public schema built around the recorded REAL attestation. Its
    quote's report_data is that test TD's, not our binding, so quote-binding must fail;
    every other hardware check runs on real bytes."""
    import verify_gateway as vg

    blob = fixture("attestation_A.bin")
    parts = vg.decode_dstack(blob)
    quote = vg.parse_quote(parts["quote"])
    rd = vg.report_data(bytes.fromhex(spki_hex), bytes.fromhex(nonce_hex))
    return {
        "schema": vg.SCHEMA,
        "nonce": nonce_hex,
        "tls": {"host": "api.test", "spki_sha256": spki_hex, "cert_sha256": "ab" * 32},
        "report_data": rd.hex(),
        "tdx_quote": parts["quote"].hex(),
        "dstack": blob.hex(),
        "event_log": [e for e in parts["events"] if e["imr"] == 3],
        "measurements": quote.measurements(),
        "build": {
            "release": "test",
            "commit": "0" * 40,
            "image": "nginx:alpine",
            "compose_hash": json.loads("null"),
            "app_compose_url": None,
        },
        "router": None,
        "suppliers": [],
    }
