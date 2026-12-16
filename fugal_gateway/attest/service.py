"""The ``attest`` container: the public ``/attestation`` endpoint and the provisioning port.

Design: docs/SEALED_GATEWAY_DESIGN.md sections 2 and 4. Reader's guide and the exact
commands /verify prints: docs/ATTESTATION.md.

Run: ``python -m fugal_gateway.attest.service`` (settings: ``ATTEST_ENV``, read only from
the measured compose; dstack's ``allowed_envs`` is empty, so nothing outside the
measurement can set them).

``GET /attestation?nonce=<16 to 64 bytes hex>`` (no key; behind the TD's TLS front):

1. The nonce is checked (400), the caller's rate (429), and at most two quotes run at once
   (the relay's limit; a busy wait longer than ``QUEUE_WAIT_S`` is a 503).
2. The TLS key is READ, not trusted from a file: this process opens a TLS connection to the
   TD's own TLS front (``FUGAL_ATTEST_TLS_CONNECT``, default ``tls:443``) with SNI
   ``FUGAL_ATTEST_PUBLIC_HOST`` and the CA and host name checked, and hashes the key it is
   served: what a customer's connection sees. It dials the local front and never the public
   name, because during a blue/green release the public address points at the OTHER TD,
   whose key this TD must never vouch for.
3. The quote: ``report_data = SHA-512("fugal-gateway-attest/1" || sha256(SPKI) || nonce)``,
   from the dstack guest agent.
4. The document (schema ``fugal-gateway-attestation/1``). ``build`` and ``router`` and
   ``suppliers`` are statements by the measured code, not signed by the hardware; the
   compose hash in ``build`` is copied from the quote's own event log.

``/healthz`` says whether the process is up, mock, and provisioned. Nothing secret.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import datetime
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import provision, sealed

log = logging.getLogger("fugal_gateway.attest.service")

QUEUE_WAIT_S = 10.0
TLS_PROBE_TIMEOUT_S = 5.0
PRODUCTION_HOST = "api.fugalai.com"

ATTEST_ENV: Mapping[str, str] = {
    "FUGAL_ATTEST_MOCK": "1: synthetic quotes, for tests and rehearsals only (refused when "
    "the public host is api.fugalai.com); every document then says mock",
    "FUGAL_ATTEST_PUBLIC_HOST": "the API host name the TLS key is bound for "
    "(default api.fugalai.com)",
    "FUGAL_ATTEST_TLS_CONNECT": "host:port of the TD's own TLS front, dialled to read the "
    "served key (default tls:443)",
    "FUGAL_ATTEST_TLS_CAFILE": "CA bundle for that connection (default: the system's)",
    "FUGAL_ATTEST_LISTEN": "host:port of /attestation, behind the TLS front (default 0.0.0.0:8445)",
    "FUGAL_ATTEST_PROVISION_LISTEN": "host:port of the provisioning port "
    "(default 0.0.0.0:8444; off: not served)",
    "FUGAL_ATTEST_TRUSTED_PROXIES": "comma-separated CIDRs whose X-Forwarded-For is believed "
    "for the rate limit (the TLS front's network); default none",
    "FUGAL_ATTEST_RATE_PER_MIN": "attestations per caller address per minute (default 30)",
    "FUGAL_ATTEST_MAX_CONCURRENT": "quotes at once (default 2)",
    "FUGAL_ATTEST_DSTACK_SOCKET": "the guest agent's socket (default /var/run/dstack.sock)",
    "FUGAL_ATTEST_RELEASE": "build.release, e.g. gateway-tdx-v2026.12.xx",
    "FUGAL_ATTEST_COMMIT": "build.commit, the git commit of the image",
    "FUGAL_ATTEST_IMAGE": "build.image, ghcr.io/fugal-ai/fugal-gateway@sha256:...",
    "FUGAL_ATTEST_APP_COMPOSE_URL": "build.app_compose_url, the frozen compose on GitHub",
    "FUGAL_ATTEST_ROUTER_FILE": "JSON the follower writes: head_sha256, protocol, epoch, "
    "backbone (missing: router is null)",
    "FUGAL_ATTEST_SAYGM_STATUS": "the SayGM attestation status file the control process "
    "writes (fugal_gateway.attest.saygm)",
    "FUGAL_ATTEST_SECRETS_DIR": "tmpfs directory the pushed secrets are written to, shared "
    "with gateway and control (default /run/fugal-secrets)",
    "FUGAL_ATTEST_SECRETS_PERSIST": "path on the encrypted data volume to keep the bundle "
    "across restarts of the same TD (default unset: memory only)",
    "FUGAL_ATTEST_STATE_ROOT": "the encrypted data volume's mount (/var/lib/fugal): turns on "
    "the state carry-over (carryover/, docs/SEALED_STATE_CARRYOVER.md) and its endpoints on "
    "the provisioning port. Serve and control must then set FUGAL_GATEWAY_STATE_GATE to the "
    "same root (default unset: off)",
    "FUGAL_ATTEST_PEERS_PUBKEY": "ed25519 public key (64 hex) of the offline key that signs "
    "the peers list, the images that may hand state to or take state from this TD (default "
    "unset: no export and no import; fence and fresh still work)",
    "FUGAL_ATTEST_NETWORK": "the network a peers list must name: finney or test (default finney)",
}


class AttestConfigError(ValueError):
    """The service is misconfigured. Stops the process at start."""


def _hostport(text: str, name: str) -> tuple[str, int]:
    host, sep, port = text.rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise AttestConfigError(f"{name} must be host:port, got {text!r}")
    return host.strip("[]"), int(port)


@dataclasses.dataclass(frozen=True)
class AttestConfig:
    mock: bool = False
    public_host: str = PRODUCTION_HOST
    tls_connect: tuple[str, int] = ("tls", 443)
    tls_cafile: str = ""
    listen: tuple[str, int] = ("0.0.0.0", 8445)
    provision_listen: tuple[str, int] | None = ("0.0.0.0", provision.PROVISION_PORT)
    trusted_proxies: tuple[Any, ...] = ()
    rate_per_min: int = 30
    max_concurrent: int = 2
    dstack_socket: str = sealed.DEFAULT_DSTACK_SOCKET
    release: str = ""
    commit: str = ""
    image: str = ""
    app_compose_url: str = ""
    router_file: str = ""
    supplier_ids: tuple[str, ...] = ()  # from the baked list (from_env)
    saygm_status: str = ""
    secrets_dir: str = "/run/fugal-secrets"
    secrets_persist: str = ""
    state_root: str = ""
    peers_pubkey: str = ""
    network: str = "finney"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> AttestConfig:
        def get(name: str) -> str:
            assert name in ATTEST_ENV, name
            return env.get(name, "").strip()

        mock_text = get("FUGAL_ATTEST_MOCK")
        if mock_text not in ("", "0", "1"):
            raise AttestConfigError("FUGAL_ATTEST_MOCK must be 0 or 1")
        mock = mock_text == "1"
        host = get("FUGAL_ATTEST_PUBLIC_HOST") or PRODUCTION_HOST
        if not re.fullmatch(
            r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", host
        ):
            raise AttestConfigError("FUGAL_ATTEST_PUBLIC_HOST must be a lower-case host name")
        if mock and host == PRODUCTION_HOST:
            raise AttestConfigError(
                "FUGAL_ATTEST_MOCK=1 is refused for api.fugalai.com: a mock quote must never "
                "answer for the production name"
            )
        prov_text = get("FUGAL_ATTEST_PROVISION_LISTEN") or f"0.0.0.0:{provision.PROVISION_PORT}"
        proxies = []
        for item in filter(
            None, (p.strip() for p in get("FUGAL_ATTEST_TRUSTED_PROXIES").split(","))
        ):
            try:
                proxies.append(ipaddress.ip_network(item, strict=False))
            except ValueError as e:
                raise AttestConfigError(f"FUGAL_ATTEST_TRUSTED_PROXIES: {item!r} is no CIDR") from e
        # The baked supplier list inside the image (baked.py), never a setting: the only
        # supplier keys a push may carry, and the document's suppliers.
        from fugal_gateway import baked

        try:
            ids = tuple(sorted(baked.load().ids))
        except baked.BakedListError as e:
            raise AttestConfigError(f"the baked supplier list: {e}") from None

        def positive(name: str, default: int) -> int:
            text = get(name)
            if not text:
                return default
            if not text.isdigit() or int(text) <= 0:
                raise AttestConfigError(f"{name} must be a positive integer")
            return int(text)

        state_root = get("FUGAL_ATTEST_STATE_ROOT")
        if state_root and not os.path.isabs(state_root):
            raise AttestConfigError("FUGAL_ATTEST_STATE_ROOT must be an absolute path")
        peers_pubkey = get("FUGAL_ATTEST_PEERS_PUBKEY").lower()
        if peers_pubkey and not re.fullmatch(r"[0-9a-f]{64}", peers_pubkey):
            raise AttestConfigError("FUGAL_ATTEST_PEERS_PUBKEY must be 64 hex characters")
        network = get("FUGAL_ATTEST_NETWORK") or "finney"
        if network not in ("finney", "test"):
            raise AttestConfigError("FUGAL_ATTEST_NETWORK must be finney or test")
        image = get("FUGAL_ATTEST_IMAGE")
        if state_root and prov_text == "off":
            raise AttestConfigError(
                "FUGAL_ATTEST_STATE_ROOT needs the provisioning port: the carry-over endpoints "
                "are served there"
            )
        if image and not re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}", image):
            raise AttestConfigError("FUGAL_ATTEST_IMAGE must name the image by digest")
        return cls(
            mock=mock,
            public_host=host,
            tls_connect=_hostport(
                get("FUGAL_ATTEST_TLS_CONNECT") or "tls:443", "FUGAL_ATTEST_TLS_CONNECT"
            ),
            tls_cafile=get("FUGAL_ATTEST_TLS_CAFILE"),
            listen=_hostport(get("FUGAL_ATTEST_LISTEN") or "0.0.0.0:8445", "FUGAL_ATTEST_LISTEN"),
            provision_listen=None
            if prov_text == "off"
            else _hostport(prov_text, "FUGAL_ATTEST_PROVISION_LISTEN"),
            trusted_proxies=tuple(proxies),
            rate_per_min=positive("FUGAL_ATTEST_RATE_PER_MIN", 30),
            max_concurrent=positive("FUGAL_ATTEST_MAX_CONCURRENT", 2),
            dstack_socket=get("FUGAL_ATTEST_DSTACK_SOCKET") or sealed.DEFAULT_DSTACK_SOCKET,
            release=get("FUGAL_ATTEST_RELEASE"),
            commit=get("FUGAL_ATTEST_COMMIT"),
            image=image,
            app_compose_url=get("FUGAL_ATTEST_APP_COMPOSE_URL"),
            router_file=get("FUGAL_ATTEST_ROUTER_FILE"),
            supplier_ids=ids,
            saygm_status=get("FUGAL_ATTEST_SAYGM_STATUS"),
            secrets_dir=get("FUGAL_ATTEST_SECRETS_DIR") or "/run/fugal-secrets",
            secrets_persist=get("FUGAL_ATTEST_SECRETS_PERSIST"),
            state_root=state_root,
            peers_pubkey=peers_pubkey,
            network=network,
        )


# --------------------------------------------------------------------------- the TLS key


@dataclasses.dataclass(frozen=True)
class ServedKey:
    spki_sha256: str
    cert_sha256: str


class TlsProbe:
    """Reads the key the TLS front serves for the public name, as a client would."""

    def __init__(
        self,
        host: str,
        connect: tuple[str, int],
        *,
        cafile: str = "",
        timeout: float = TLS_PROBE_TIMEOUT_S,
    ) -> None:
        self.host = host
        self.connect = connect
        self.cafile = cafile or None
        self.timeout = timeout

    def read(self) -> ServedKey:
        from fugal_gateway.registry.attest import spki_sha256

        ctx = ssl.create_default_context(cafile=self.cafile)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection(self.connect, timeout=self.timeout) as raw:
            with ctx.wrap_socket(raw, server_hostname=self.host) as tls:
                der = tls.getpeercert(binary_form=True)
        if not der:
            raise ssl.SSLError("the TLS front presented no certificate")
        return ServedKey(spki_sha256(der), hashlib.sha256(der).hexdigest())


# --------------------------------------------------------------------------- statements

_HEX64 = re.compile(r"[0-9a-f]{64}")


def read_router(path: str) -> dict[str, Any] | None:
    """The head the follower landed, as the follower wrote it. Only the four fields, each of
    its type; anything unreadable is ``None`` (never a guess)."""
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            doc = json.loads(f.read(64 * 1024))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or not _HEX64.fullmatch(str(doc.get("head_sha256", ""))):
        return None
    out: dict[str, Any] = {"head_sha256": doc["head_sha256"]}
    if isinstance(doc.get("protocol"), int) and not isinstance(doc.get("protocol"), bool):
        out["protocol"] = doc["protocol"]
    for key in ("epoch", "backbone"):
        if isinstance(doc.get(key), str) and len(doc[key]) <= 200:
            out[key] = doc[key]
    return out


def _iso(ts: Any) -> str | None:
    if not isinstance(ts, int) or isinstance(ts, bool):
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Suppliers:
    """One entry per baked supplier: sealed only while that supplier's own attestation check
    passed recently. Today only SayGM has such a check; every other supplier is reported as
    not sealed, honestly (design risk 4)."""

    def __init__(self, ids: tuple[str, ...], saygm_status: str = "") -> None:
        self.ids = ids
        self._saygm = None
        if saygm_status:
            from fugal_gateway.attest.saygm import StatusReader

            self._saygm = StatusReader(saygm_status)

    def report(self) -> list[dict[str, Any]]:
        out = []
        for sid in self.ids:
            sealed_now, checked_at = False, None
            if sid == "saygm" and self._saygm is not None:
                doc = self._saygm.current() or {}
                sealed_now = self._saygm.attested()
                checked_at = _iso(doc.get("checked_at", doc.get("verified_at")))
            out.append({"id": sid, "sealed": bool(sealed_now), "checked_at": checked_at})
        return out


# --------------------------------------------------------------------------- rate limit


class RateLimiter:
    """A sliding minute per caller address. Bounded: the oldest address is dropped first."""

    def __init__(
        self, per_min: int, *, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000
    ) -> None:
        self.per_min = per_min
        self._clock = clock
        self._max_keys = max_keys
        self._seen: collections.OrderedDict[str, collections.deque] = collections.OrderedDict()

    def allow(self, key: str) -> bool:
        now = self._clock()
        q = self._seen.pop(key, None) or collections.deque()
        while q and now - q[0] >= 60.0:
            q.popleft()
        allowed = len(q) < self.per_min
        if allowed:
            q.append(now)
        self._seen[key] = q
        while len(self._seen) > self._max_keys:
            self._seen.popitem(last=False)
        return allowed


def caller_address(request: Request, trusted: tuple[Any, ...]) -> str:
    """The peer's address; the right-most untrusted X-Forwarded-For hop when the peer is one
    of the trusted proxies (the TLS front)."""
    peer = request.client.host if request.client else ""
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_ip in net for net in trusted):
        return peer
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    for hop in reversed(hops):
        try:
            ip = ipaddress.ip_address(hop)
        except ValueError:
            return peer
        if not any(ip in net for net in trusted):
            return str(ip)
    return peer


# --------------------------------------------------------------------------- the endpoint


class Attestor:
    def __init__(
        self,
        cfg: AttestConfig,
        source: sealed.QuoteSource,
        probe: TlsProbe,
        suppliers: Suppliers,
        *,
        store: provision.SecretStore | None = None,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.probe = probe
        self.suppliers = suppliers
        self.store = store
        self.limiter = RateLimiter(cfg.rate_per_min)
        self.slots = asyncio.Semaphore(cfg.max_concurrent)

    def document(self, nonce_hex: str) -> dict[str, Any]:
        """Blocking: the TLS read and the quote. Runs off the event loop."""
        nonce = sealed.parse_nonce(nonce_hex)
        served = self.probe.read()
        data = sealed.report_data(bytes.fromhex(served.spki_sha256), nonce)
        blob = self.source.quote(data)
        quote, events = sealed.split_attestation(blob)
        fields = sealed.quote_fields(quote)
        if fields["report_data"] != data.hex():
            raise sealed.AttestError("the quote does not carry the report_data asked for")
        doc: dict[str, Any] = {
            "schema": sealed.SCHEMA,
            "nonce": nonce_hex,
            "tls": {
                "host": self.cfg.public_host,
                "spki_sha256": served.spki_sha256,
                "cert_sha256": served.cert_sha256,
            },
            "report_data": data.hex(),
            "tdx_quote": quote.hex(),
            "dstack": blob.hex(),
            "event_log": [e for e in events if e["imr"] == 3],
            "measurements": {k: fields[k] for k in ("mrtd", "rtmr0", "rtmr1", "rtmr2", "rtmr3")},
            "build": {
                "release": self.cfg.release or None,
                "commit": self.cfg.commit or None,
                "image": self.cfg.image or None,
                "compose_hash": sealed.compose_hash_of(events),
                "app_compose_url": self.cfg.app_compose_url or None,
            },
            "router": read_router(self.cfg.router_file),
            "suppliers": self.suppliers.report(),
        }
        if self.source.mock:
            doc["mock"] = True
        return doc


# The attestation is a public document, read without a key or a cookie: any web page may read it
# (fugalai.com/verify checks it in the browser), and the page may read why it was refused.
PUBLIC_CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Retry-After"}


def build_public_app(att: Attestor) -> Starlette:
    async def attestation(request: Request) -> JSONResponse:
        r = await _attestation(request)
        r.headers.update(PUBLIC_CORS)
        return r

    async def _attestation(request: Request) -> JSONResponse:
        nonce = request.query_params.get("nonce", "")
        try:
            sealed.parse_nonce(nonce)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if not att.limiter.allow(caller_address(request, att.cfg.trusted_proxies)):
            return JSONResponse(
                {"error": "too many attestation requests; try again in a minute"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        try:
            await asyncio.wait_for(att.slots.acquire(), QUEUE_WAIT_S)
        except TimeoutError:
            return JSONResponse(
                {"error": "busy; try again"}, status_code=503, headers={"Retry-After": "5"}
            )
        try:
            doc = await asyncio.to_thread(att.document, nonce)
        except (OSError, ssl.SSLError) as e:
            log.warning("TLS front unreadable: %s", type(e).__name__)
            return JSONResponse({"error": "the TLS front is not answering"}, status_code=503)
        except (sealed.AttestError, ValueError) as e:
            log.warning("attestation failed: %s", e)
            return JSONResponse({"error": "attestation unavailable"}, status_code=503)
        finally:
            att.slots.release()
        return JSONResponse(doc, headers={"Cache-Control": "no-store"})

    async def healthz(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "mock": att.source.mock,
                "provisioned": bool(att.store and att.store.ready),
            }
        )

    return Starlette(
        routes=[
            Route(sealed.ATTESTATION_PATH, attestation, methods=["GET"]),
            Route("/healthz", healthz, methods=["GET"]),
        ]
    )


# --------------------------------------------------------------------------- main


def build(cfg: AttestConfig) -> tuple[Starlette, Starlette | None, provision.SecretStore]:
    source: sealed.QuoteSource = (
        sealed.MockQuoteSource() if cfg.mock else sealed.DstackQuoteSource(cfg.dstack_socket)
    )
    store = provision.SecretStore(
        cfg.supplier_ids,
        secrets_dir=cfg.secrets_dir,
        persist_path=cfg.secrets_persist,
        require_memory_fs=not cfg.mock,
    )
    store.load_persisted()
    probe = TlsProbe(cfg.public_host, cfg.tls_connect, cafile=cfg.tls_cafile)
    att = Attestor(cfg, source, probe, Suppliers(cfg.supplier_ids, cfg.saygm_status), store=store)
    public = build_public_app(att)
    prov_app = (
        provision.build_provision_app(provision.Provisioner(store, source))
        if cfg.provision_listen
        else None
    )
    if prov_app is not None and cfg.state_root:
        prov_app = Starlette(routes=[*prov_app.routes, *carryover_routes(cfg, source, store)])
    return public, prov_app, store


def carryover_routes(
    cfg: AttestConfig, source: sealed.QuoteSource, store: provision.SecretStore
) -> list[Any]:
    """The state carry-over (fugal_gateway/carryover) on the provisioning port."""
    from fugal_gateway.carryover import handoff, routes

    def ledger_public_key() -> bytes | None:
        from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError

        text = store.get("ledger_signing_key") if store.ready else None
        if not text:
            return None
        try:
            return ArtifactSigner.from_bytes(text.encode()).public_key
        except SigningKeyError:
            return None

    def token_sha256() -> str | None:
        token = store.get("operator_token") if store.ready else None
        return hashlib.sha256(token.encode()).hexdigest() if token else None

    verifier: handoff.PeerVerifier = (
        handoff.MockPeerVerifier() if cfg.mock else handoff.TdxPeerVerifier()
    )
    c = handoff.Carryover(
        cfg.state_root,
        quote=source.quote,
        verifier=verifier,
        peers_pubkey=cfg.peers_pubkey,
        network=cfg.network,
        ledger_public_key=ledger_public_key,
    )
    return routes.carryover_routes(c, token_sha256)


async def _serve(cfg: AttestConfig) -> None:
    import uvicorn

    public, prov_app, _store = build(cfg)
    servers = [
        uvicorn.Server(
            uvicorn.Config(
                public,
                host=cfg.listen[0],
                port=cfg.listen[1],
                access_log=False,
                proxy_headers=False,
                log_level="info",
            )
        )
    ]
    if prov_app is not None and cfg.provision_listen:
        servers.append(
            uvicorn.Server(
                uvicorn.Config(
                    prov_app,
                    host=cfg.provision_listen[0],
                    port=cfg.provision_listen[1],
                    access_log=False,
                    proxy_headers=False,
                    log_level="info",
                )
            )
        )
    await asyncio.gather(*(s.serve() for s in servers))


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    args = sys.argv[1:] if argv is None else argv
    if args[:1] == ["env"]:
        for name, text in ATTEST_ENV.items():
            print(f"  {name}: {text}")
        return 0
    try:
        cfg = AttestConfig.from_env(os.environ if env is None else env)
        if args[:1] == ["--check"]:
            build(cfg)
            print("attest: configuration ok" + (" (MOCK)" if cfg.mock else ""))
            return 0
    except (AttestConfigError, provision.ProvisionError) as e:
        print(f"attest: {e}", file=sys.stderr)
        return 2
    if cfg.mock:
        log.warning("MOCK MODE: synthetic quotes; nothing this process attests is evidence")
    asyncio.run(_serve(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
