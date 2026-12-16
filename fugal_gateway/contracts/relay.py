"""The gateway <-> miner relay protocol. The relay lives in the subnet repo and cannot
import this package, so it re-implements these few lines; `tests/fixtures/relay_vector.json`
is the shared test vector both sides must reproduce.
"""

from __future__ import annotations

import hashlib

DOMAIN = b"fugal-inference/1"

# Request headers the gateway sends to a relay. The relay strips every one of them, and
# the buyer's own credential headers, before calling the upstream.
H_NODE_KEY = "x-fugal-node-key"  # per-worker secret; proves the caller is the gateway
H_PROVIDER = "x-fugal-provider"  # which measured upstream to call
H_SLOT = "x-fugal-slot"  # which of the miner's keys for that provider
H_REQUEST_ID = "x-fugal-request-id"  # the gateway's ULID, echoed in the receipt
H_UPSTREAM_MODEL = "x-fugal-upstream-model"  # model id the upstream must be asked for

# Response header from the relay (optional in v1): base64 ed25519 signature by the TD key
# over canonical JSON {request_id, provider, upstream_host, model_echo, input_tokens,
# output_tokens, ts}.
H_RECEIPT = "x-fugal-receipt"

ATTESTATION_PATH = "/attestation/info"  # GET ?nonce=<hex>; exempt from the node key
HEALTH_PATH = "/healthz"


def report_data(
    hotkey_pubkey: bytes, td_pubkey: bytes, tls_spki_sha256: bytes, nonce: bytes
) -> bytes:
    """What the TDX quote's report_data must equal: binds the miner's hotkey, the TD's
    signing key, the TLS key the gateway will pin, and the verifier's fresh nonce."""
    for name, b in (
        ("hotkey_pubkey", hotkey_pubkey),
        ("td_pubkey", td_pubkey),
        ("tls_spki_sha256", tls_spki_sha256),
    ):
        if len(b) != 32:
            raise ValueError(f"{name} must be 32 bytes, got {len(b)}")
    if not 16 <= len(nonce) <= 64:
        raise ValueError("nonce must be 16..64 bytes")
    return hashlib.sha512(DOMAIN + hotkey_pubkey + td_pubkey + tls_spki_sha256 + nonce).digest()


def slot_id(node_secret: bytes, api_key: str) -> str:
    """Opaque 12-character id for one of a miner's keys: base32 of HMAC-SHA256(secret, key).
    Lets the gateway address a key without ever seeing it."""
    import base64
    import hmac

    mac = hmac.new(node_secret, api_key.strip().encode(), hashlib.sha256).digest()
    return base64.b32encode(mac).decode().lower()[:12]
