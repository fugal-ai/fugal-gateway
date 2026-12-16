"""How a miner signs a request for its detailed status view (shared by the tests)."""

from __future__ import annotations

import secrets

from fugal_gateway.registry.api import STATUS_REQUEST_SCHEMA


def status_headers(miner, hotkey: str | None = None, *, timestamp: int, nonce: str | None = None):
    """The three headers that unlock ``GET /registry/v1/miners/{hotkey}``'s detailed view,
    signed by ``miner`` for ``hotkey`` (default: the miner's own)."""
    nonce = nonce or secrets.token_hex(16)
    doc = {
        "schema": STATUS_REQUEST_SCHEMA,
        "hotkey": hotkey or miner.address,
        "nonce": nonce,
        "timestamp": timestamp,
    }
    return {
        "X-Fugal-Timestamp": str(timestamp),
        "X-Fugal-Nonce": nonce,
        "X-Fugal-Signature": miner.signature(doc),
    }
