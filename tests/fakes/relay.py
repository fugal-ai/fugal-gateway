"""An in-process fake miner relay for tests. Calls nothing, costs nothing.

It behaves like the relay of docs/CONTRACTS.md section 7, as far as the gateway can see:

- ``GET /healthz``.
- ``GET /attestation/info?nonce=<hex>``: an ``attestation_info`` document in MOCK form
  (``attestation: {"kind": "mock"}``, no quote) whose ``report_data`` binds the relay's
  hotkey, TD key, TLS key and the nonce, computed with ``contracts.relay.report_data``.
- Forwarding (``GET .../models`` and ``POST`` to any other path): checks the node key,
  the provider and the slot, strips every ``x-fugal-*`` and credential header, injects the
  miner's key for the slot, and hands the request to a ``tests/fakes/upstream.py``
  ``FakeUpstream`` for that provider.

Quick start::

    miner = TestMiner(seed=1)                       # an sr25519 hotkey
    relay = FakeRelay(hotkey=miner.address)
    net = FakeRelayNet(relay)                       # a registry ``RelayHttp``
    body = miner.sign(relay.registration(terms_version="v1", timestamp=now))
    relay.upstreams["openai"].requests              # what reached the "provider"
    relay.forwarded[0].headers                      # after the relay stripped headers

Switches (set the attribute, or pass it to the constructor):

- ``wrong_node_key``: the relay holds another node secret than the gateway sends -> 401.
- ``wrong_slot``: the relay has none of the registered slots -> 421.
- ``saturated``: the miner's key is rate limited -> 429.
- ``key_missing``: a set of providers whose key the relay does not hold -> 501 (to the
  gateway that provider is missing from the relay).
- ``unhealthy``: ``/healthz`` answers 503.  ``down``: connections are refused.
- ``rotate_tls()``: the relay now presents (and reports) ANOTHER TLS key; a connection
  pinned to the old key fails the way ``PinnedTransport`` fails.
- ``bad_binding``: ``"hotkey"``, ``"td_pubkey"`` or ``"tls_spki_sha256"``: the attestation
  binds another value for that field. With ``binding_honest`` (the default) the document
  names that other value; without it the document names the expected value and only
  ``report_data`` gives the lie away.
- ``replay_nonce``: answer every challenge with the first answer ever given (an old nonce).
- ``hide_slots``: the attestation reports no slots.

Added by M6b, all off by default (the behaviour above is unchanged when they are unset):

- ``auth_styles``: provider -> ``"bearer"`` | ``"x-api-key"`` | ``"x-goog-api-key"``, how
  the miner's key is injected (the real relay's ``upstreams.json`` ``auth``). Default bearer.
- ``wires``: provider -> ``"openai"`` | ``"anthropic"`` | ``"gemini"``. For a ``gemini``
  provider the relay applies the real relay's model rule (the path must be
  ``/v1beta/models/<model>:generateContent`` or ``:streamGenerateContent`` with
  ``<model>`` equal to the upstream-model header; a model in the body, if any, must match
  too) and forwards the query string, which only the ``alt`` parameter may make up.
- ``strict_headers``: forward only the real relay's request-header allowlist
  (``FORWARD_REQUEST_HEADERS``) plus the injected key, instead of everything not stripped.

Status codes are the contract's (docs/CONTRACTS.md section 7): 401 wrong node key, 421
unknown slot, 501 missing or unknown provider, 429 saturated.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import sr25519

from fugal_gateway.chain import keys
from fugal_gateway.contracts import relay as contract
from fugal_gateway.contracts.types import canonical_json
from fugal_gateway.registry.attest import PIN_MISMATCH
from tests.fakes.upstream import FakeUpstream

OTHER_HEX = "ee" * 32
_CREDENTIAL_HEADERS = {"authorization", "x-api-key", "x-goog-api-key", "cookie"}
# The real relay's request-header allowlist (fugal_subnet relay server.py).
FORWARD_REQUEST_HEADERS = (
    "content-type",
    "accept",
    "anthropic-version",
    "anthropic-beta",
    "openai-beta",
    "idempotency-key",
)
_GEMINI_CALL = re.compile(
    r"/v1beta/models/([A-Za-z0-9][A-Za-z0-9._-]*):(generateContent|streamGenerateContent)"
)
_QUERY_VALUE = re.compile(r"[A-Za-z0-9._-]{1,64}")


class TestMiner:
    """A throwaway sr25519 hotkey that signs registry bodies."""

    __test__ = False  # not a pytest class

    def __init__(self, seed: int = 1) -> None:
        self.public, self._secret = sr25519.pair_from_seed(bytes([seed]) * 32)
        self.address = keys.ss58_encode(self.public)

    def signature(self, body: dict[str, Any]) -> str:
        unsigned = {k: v for k, v in body.items() if k != "signature"}
        return sr25519.sign((self.public, self._secret), canonical_json(unsigned)).hex()

    def sign(self, body: dict[str, Any]) -> dict[str, Any]:
        """``body`` with its ``signature`` field set (the way the registry expects)."""
        return {**body, "signature": self.signature(body)}


@dataclass
class RecordedRelayRequest:
    method: str
    path: str
    headers: dict[str, str]


@dataclass
class FakeRelay:
    hotkey: str
    endpoint: str = "https://relay-1.test"
    td_pubkey: str = ""  # default: derived from the endpoint, so every relay has its own
    tls_spki_sha256: str = ""  # the key the relay presents on TLS and reports; same default
    node_secret: str = "5e" * 32
    api_keys: dict[str, list[str]] = field(
        default_factory=lambda: {"openai": ["sk-test-not-a-real-key-1"]}
    )
    upstreams: dict[str, FakeUpstream] = field(default_factory=dict)
    # provider -> its bound target row (registration and attestation), and what the
    # attestation document reports when it differs (``attested_targets``); provider ->
    # its logging row in the attestation document.
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    attested_targets: dict[str, dict[str, Any]] | None = None
    logging: dict[str, dict[str, Any]] = field(default_factory=dict)
    models: dict[str, list[str]] = field(default_factory=dict)  # empty: the list is not given
    relay_version: str = "fake-relay/1"
    attestation: dict[str, Any] = field(default_factory=lambda: {"kind": "mock"})
    # switches
    wrong_node_key: bool = False
    wrong_slot: bool = False
    saturated: bool = False
    key_missing: set[str] = field(default_factory=set)
    unhealthy: bool = False
    down: bool = False
    bad_binding: str | None = None
    binding_honest: bool = True
    replay_nonce: bool = False
    hide_slots: bool = False
    auth_styles: dict[str, str] = field(default_factory=dict)
    wires: dict[str, str] = field(default_factory=dict)
    strict_headers: bool = False
    # records
    requests: list[RecordedRelayRequest] = field(default_factory=list)
    forwarded: list[RecordedRelayRequest] = field(default_factory=list)
    nonces: list[str] = field(default_factory=list)
    last_info: dict[str, Any] | None = None  # the newest attestation document produced
    _first_info: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.td_pubkey:
            self.td_pubkey = hashlib.sha256(b"td:" + self.endpoint.encode()).hexdigest()
        if not self.tls_spki_sha256:
            self.tls_spki_sha256 = hashlib.sha256(b"tls:" + self.endpoint.encode()).hexdigest()
        for provider in self.api_keys:
            self.upstreams.setdefault(provider, FakeUpstream(chunks=["o"], cost_text=None))

    # ---- what the miner would register

    def slots(self, provider: str) -> list[str]:
        secret = bytes.fromhex(self.node_secret)
        return [contract.slot_id(secret, k) for k in self.api_keys.get(provider, [])]

    def providers(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.api_keys):
            row: dict[str, Any] = {"provider": p, "slots": self.slots(p)}
            if p in self.targets:
                row["target"] = dict(self.targets[p])
            out.append(row)
        return out

    def registration(self, *, terms_version: str, timestamp: int) -> dict[str, Any]:
        """An unsigned registration body, ``node_secret`` included. Sign it with
        ``TestMiner.sign``."""
        return {
            "schema": "fugal.inference.worker/1",
            "hotkey": self.hotkey,
            "endpoint": self.endpoint,
            "td_pubkey": self.td_pubkey,
            "tls_spki_sha256": self.tls_spki_sha256,
            "providers": self.providers(),
            "accepted_terms_version": terms_version,
            "timestamp": timestamp,
            "node_secret": self.node_secret,
        }

    def rotate_tls(self, new_spki_sha256: str = "c3" * 32) -> None:
        self.tls_spki_sha256 = new_spki_sha256

    # ---- attestation

    def attestation_info(self, nonce_hex: str) -> dict[str, Any]:
        if self.replay_nonce and self._first_info is not None:
            return self._first_info
        claimed = {
            "hotkey_pub": keys.ss58_decode(self.hotkey),
            "td_pubkey": bytes.fromhex(self.td_pubkey),
            "tls_spki_sha256": bytes.fromhex(self.tls_spki_sha256),
        }
        named = {
            "hotkey": self.hotkey,
            "td_pubkey": self.td_pubkey,
            "tls_spki_sha256": self.tls_spki_sha256,
        }
        other = bytes.fromhex(OTHER_HEX)
        if self.bad_binding == "hotkey":
            claimed["hotkey_pub"] = other
            if self.binding_honest:
                named["hotkey"] = keys.ss58_encode(other)
        elif self.bad_binding in ("td_pubkey", "tls_spki_sha256"):
            claimed[self.bad_binding] = other
            if self.binding_honest:
                named[self.bad_binding] = OTHER_HEX
        report = contract.report_data(
            claimed["hotkey_pub"],
            claimed["td_pubkey"],
            claimed["tls_spki_sha256"],
            bytes.fromhex(nonce_hex),
        )
        info = {
            "schema": "fugal.inference.attestation/1",
            **named,
            "nonce": nonce_hex,
            "report_data": report.hex(),
            "attestation": dict(self.attestation),
            "relay_version": self.relay_version,
            "providers": [self._info_row(p) for p in self.providers()],
        }
        if self._first_info is None:
            self._first_info = info
        self.last_info = info
        return info

    def _info_row(self, p: dict[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {
            "provider": p["provider"],
            "slots": [] if self.hide_slots else p["slots"],
        }
        targets = self.targets if self.attested_targets is None else self.attested_targets
        if p["provider"] in targets:
            row["target"] = dict(targets[p["provider"]])
        if p["provider"] in self.logging:
            row["logging"] = dict(self.logging[p["provider"]])
        return row

    # ---- the server

    @staticmethod
    def _json(status: int, obj: Any, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(status, json=obj, headers=headers)

    def _error(self, status: int, message: str, headers: dict[str, str] | None = None):
        return self._json(status, {"error": {"message": message}}, headers)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(RecordedRelayRequest(request.method, path, dict(request.headers)))
        if path == contract.HEALTH_PATH:
            return self._json(503 if self.unhealthy else 200, {"ok": not self.unhealthy})
        if path == contract.ATTESTATION_PATH:
            nonce = request.url.params.get("nonce", "")
            try:
                if not 16 <= len(bytes.fromhex(nonce)) <= 64:
                    raise ValueError
            except ValueError:
                return self._error(400, "bad nonce")
            self.nonces.append(nonce)
            return self._json(200, self.attestation_info(nonce))

        # Everything else is forwarding, and needs the node key.
        if self.wrong_node_key or request.headers.get(contract.H_NODE_KEY) != self.node_secret:
            # The real relay's body for this refusal (fugal_subnet.inference.relay.server):
            # a provider's own 401, passed through, has an object here instead.
            return self._json(401, {"error": "bad_node_key"})
        provider = request.headers.get(contract.H_PROVIDER, "")
        if provider not in self.api_keys or provider in self.key_missing:
            return self._error(501, "no such provider")
        if self.saturated:
            return self._error(429, "saturated", {"retry-after": "1"})
        slots = self.slots(provider)
        slot = request.headers.get(contract.H_SLOT, "")
        if self.wrong_slot or slot not in slots:
            return self._error(421, "slot mismatch")
        if request.method == "GET" and path.endswith("/models"):
            ids = self.models.get(provider, [])
            return self._json(200, {"object": "list", "data": [{"id": m} for m in ids]})
        if request.method != "POST":
            return self._error(404, "not found")

        body = request.content
        asked = request.headers.get(contract.H_UPSTREAM_MODEL)
        if asked is not None:
            try:
                sent = json.loads(body or b"{}").get("model")
            except ValueError:
                return self._error(400, "bad body")
            if self.wires.get(provider) == "gemini":
                refused = self._gemini_refusal(request, asked, sent)
                if refused is not None:
                    return refused
            elif sent is not None and sent != asked:
                return self._error(400, "the body's model is not the model asked for")
        # Strip the gateway's headers and any credential; inject the miner's key.
        if self.strict_headers:
            headers = {
                k: request.headers[k] for k in FORWARD_REQUEST_HEADERS if k in request.headers
            }
        else:
            headers = {
                k: v
                for k, v in request.headers.items()
                if not k.lower().startswith("x-fugal-") and k.lower() not in _CREDENTIAL_HEADERS
            }
        key = self.api_keys[provider][slots.index(slot)]
        style = self.auth_styles.get(provider, "bearer")
        if style == "bearer":
            headers["authorization"] = f"Bearer {key}"
        else:
            headers[style] = key
        self.forwarded.append(RecordedRelayRequest(request.method, path, dict(headers)))
        target = path
        if provider in self.wires and request.url.query:
            target = f"{path}?{request.url.query.decode()}"
        upstream = httpx.Request(
            "POST", f"https://{provider}.upstream.test{target}", headers=headers, content=body
        )
        return await self.upstreams[provider].handler(upstream)

    def _gemini_refusal(self, request: httpx.Request, asked: str, sent: Any):
        """The real relay's rule for a model named in the path (``check_model``,
        ``clean_query``), or None when the request passes."""
        call = _GEMINI_CALL.fullmatch(request.url.raw_path.split(b"?")[0].decode())
        if call is None:
            return self._error(403, "path_not_allowed")
        if call.group(1) != asked:
            return self._error(400, "model_mismatch")
        if sent is not None and sent not in (asked, f"models/{asked}"):
            return self._error(400, "model_mismatch")
        query = request.url.query.decode()
        for pair in query.split("&") if query else []:
            name, eq, value = pair.partition("=")
            if not eq or name != "alt" or not _QUERY_VALUE.fullmatch(value):
                return self._error(400, "bad_query")
        return None

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def asgi_app(self):
        """The same behaviour as a Starlette app, for tests that want a real server."""
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import Response, StreamingResponse
        from starlette.routing import Route

        async def any_path(request: Request):
            raw = await request.body()
            req = httpx.Request(
                request.method, str(request.url), headers=request.headers.raw, content=raw
            )
            resp = await self.handler(req)
            if resp.headers.get("content-type") == "text/event-stream":
                return StreamingResponse(resp.aiter_bytes(), media_type="text/event-stream")
            body = await resp.aread()
            headers = {
                k: v for k, v in resp.headers.items() if k.lower() not in ("content-length",)
            }
            return Response(body, status_code=resp.status_code, headers=headers)

        return Starlette(routes=[Route("/{path:path}", any_path, methods=["GET", "POST"])])


class FakeRelayNet:
    """A registry ``RelayHttp`` over fake relays, by endpoint. It imitates the pinned
    transport: a client pinned to a key the relay does not present cannot connect."""

    def __init__(self, *relays: FakeRelay) -> None:
        self.relays: dict[str, FakeRelay] = {}
        self.pins: list[tuple[str, str]] = []  # (endpoint, pin) of every client made
        for r in relays:
            self.add(r)

    def add(self, relay: FakeRelay) -> FakeRelay:
        self.relays[relay.endpoint] = relay
        return relay

    def client(self, endpoint: str, tls_spki_sha256: str) -> httpx.AsyncClient:
        self.pins.append((endpoint, tls_spki_sha256))
        relay = self.relays.get(endpoint)

        async def handler(request: httpx.Request) -> httpx.Response:
            if relay is None or relay.down:
                raise httpx.ConnectError("connection refused", request=request)
            if relay.tls_spki_sha256 != tls_spki_sha256:
                raise httpx.ConnectError(PIN_MISMATCH, request=request)
            return await relay.handler(request)

        return httpx.AsyncClient(base_url=endpoint, transport=httpx.MockTransport(handler))
