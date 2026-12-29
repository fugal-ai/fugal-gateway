"""The router's forward pass on a remote GPU, with the in-process CPU pass as the fallback.

OFF BY DEFAULT. With ``FUGAL_GATEWAY_ROUTER_REMOTE_URL`` set (owner decision 2026-12-29), the
one expensive step of a pick, the backbone's embedding of the question, is asked of a
fugal-core router on a GPU host (``POST /v1/embed``, fugal-core's strict-float32 CUDA mode,
which refuses to serve unless its startup self-check reproduces the CPU float32 rows and
picks). Everything else stays here, unchanged: the head, the menu, the lambda, the ranking,
the request fields, the sticky pick and the prices are this process's own
``fugal.router.Fugal``. Only ``Fugal.router.hidden`` is wrapped.

Why the embedding and not the pick: the head the TD serves stays the measured, pinned head
in this process; the GPU host only computes a vector, which is checked here (its profile,
backbone revision and input cap must be this head's, its size the head's, its values finite
and of unit length) before it is used.

THE FALLBACK. Any failure (no answer within ``FUGAL_GATEWAY_ROUTER_REMOTE_TIMEOUT_S``, a TLS
or HTTP error, a refused or malformed answer, a profile that is not this head's) runs the
in-process CPU pass instead, for this pick and every pick in the next
``FUGAL_GATEWAY_ROUTER_REMOTE_COOLDOWN_S`` seconds, so a down GPU host costs one timeout, not
one per pick. Each fallback is logged with its reason (never the question) and counted in
``identity["router_remote"]`` (``GET /health``).

A float32 GPU embedding equals the CPU float32 one (measured 2026-12-29: 2,721/2,721 picks,
max element difference 1.5e-7). The in-process pass runs in the dtype the TD is configured
with (``FUGAL_ROUTER_COMPUTE_DTYPE``; bfloat16 since 17a), so during a fallback a pick can
differ from the GPU's on the ~0.2% of questions where bfloat16 already moves it.

SETTINGS (all read at start):
  FUGAL_GATEWAY_ROUTER_REMOTE_URL          https://HOST:PORT (https only)
  FUGAL_GATEWAY_ROUTER_REMOTE_CA           PEM file: the ONLY CA trusted for that host
  FUGAL_GATEWAY_ROUTER_REMOTE_TOKEN_FILE   optional: file holding the router's bearer token
                                           (unset: no Authorization header; owner decision
                                           2026-12-29: the GPU host's embed port is reachable
                                           only from the gateway VMs' internal addresses)
  FUGAL_GATEWAY_ROUTER_REMOTE_TIMEOUT_S    default 2.0, in (0, 30]
  FUGAL_GATEWAY_ROUTER_REMOTE_COOLDOWN_S   default 30, in [0, 3600]
"""

from __future__ import annotations

import base64
import logging
import math
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

URL_ENV = "FUGAL_GATEWAY_ROUTER_REMOTE_URL"
CA_ENV = "FUGAL_GATEWAY_ROUTER_REMOTE_CA"
TOKEN_ENV = "FUGAL_GATEWAY_ROUTER_REMOTE_TOKEN_FILE"
TIMEOUT_ENV = "FUGAL_GATEWAY_ROUTER_REMOTE_TIMEOUT_S"
COOLDOWN_ENV = "FUGAL_GATEWAY_ROUTER_REMOTE_COOLDOWN_S"
MAX_TOKEN_BYTES = 4096
NORM_TOL = 1e-3


class RemoteConfigError(ValueError):
    """A remote-router setting that cannot be used (the caller turns it into ConfigError)."""


class RemoteRefused(RuntimeError):
    """The remote answer cannot be used for this pick (the reason is safe to log)."""


@dataclass(frozen=True)
class RemoteConfig:
    url: str
    ca_file: str
    token: str | None
    timeout_s: float = 2.0
    cooldown_s: float = 30.0


def _set(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _number(env: Mapping[str, str], name: str, default: float, low: float, high: float,
            low_open: bool = False) -> float:
    raw = _set(env, name)
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        raise RemoteConfigError(f"{name} must be a number of seconds") from None
    if not math.isfinite(v) or v > high or v < low or (low_open and v == low):
        raise RemoteConfigError(f"{name} must be in {'(' if low_open else '['}{low:g}, {high:g}]")
    return v


def read_config(env: Mapping[str, str]) -> RemoteConfig | None:
    """The remote router's settings, or None when ``FUGAL_GATEWAY_ROUTER_REMOTE_URL`` is
    unset (the default: every pick runs in process, as before)."""
    url = _set(env, URL_ENV)
    if not url:
        for name in (CA_ENV, TOKEN_ENV):
            if _set(env, name):
                raise RemoteConfigError(f"{name} is set but {URL_ENV} is not")
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") \
            or parts.query or parts.fragment or parts.username or parts.password:
        raise RemoteConfigError(f"{URL_ENV} must be https://HOST[:PORT] (the question crosses "
                                "the network: plain http is refused)")
    ca = _set(env, CA_ENV)
    if not ca:
        raise RemoteConfigError(f"{URL_ENV} needs {CA_ENV}: the CA its certificate is pinned to")
    try:
        ssl.create_default_context(cafile=ca)
    except (OSError, ssl.SSLError) as e:
        raise RemoteConfigError(f"{CA_ENV}: not a readable PEM CA file ({type(e).__name__})") \
            from None
    token_file = _set(env, TOKEN_ENV)
    token = None
    if token_file:
        try:
            with open(token_file, "rb") as f:
                raw = f.read(MAX_TOKEN_BYTES + 1)
        except OSError as e:
            raise RemoteConfigError(f"{TOKEN_ENV}: cannot read it ({type(e).__name__})") \
                from None
        token = raw.decode("utf-8", errors="replace").strip()
        if not token or len(raw) > MAX_TOKEN_BYTES or any(c.isspace() for c in token):
            raise RemoteConfigError(f"{TOKEN_ENV}: holds no usable token")
    return RemoteConfig(
        url=url.rstrip("/"),
        ca_file=ca,
        token=token,
        timeout_s=_number(env, TIMEOUT_ENV, 2.0, 0.0, 30.0, low_open=True),
        cooldown_s=_number(env, COOLDOWN_ENV, 30.0, 0.0, 3600.0),
    )


def https_post(cfg: RemoteConfig) -> Callable[[dict[str, Any]], Any]:
    """POST ``/v1/embed`` over TLS that trusts ``cfg.ca_file`` alone; returns the JSON."""
    import httpx

    ctx = ssl.create_default_context(cafile=cfg.ca_file)
    client = httpx.Client(verify=ctx, timeout=httpx.Timeout(cfg.timeout_s), trust_env=False)
    url = cfg.url + "/v1/embed"
    headers = {"content-type": "application/json"}
    if cfg.token:
        headers["authorization"] = f"Bearer {cfg.token}"

    def post(body: dict[str, Any]) -> Any:
        r = client.post(url, json=body, headers=headers)
        if r.status_code != 200:
            raise RemoteRefused(f"http {r.status_code}")
        return r.json()

    return post


def decode_embedding(text: Any, dim: int) -> Any:
    import numpy as np

    if not isinstance(text, str):
        raise RemoteRefused("no embedding")
    try:
        raw = base64.b64decode(text, validate=True)
    except ValueError:
        raise RemoteRefused("embedding is not base64") from None
    if len(raw) != 4 * dim:
        raise RemoteRefused(f"embedding has {len(raw) // 4} values, the head reads {dim}")
    vec = np.frombuffer(raw, dtype="<f4").astype(np.float32)
    if not np.all(np.isfinite(vec)):
        raise RemoteRefused("embedding has a value that is not finite")
    if abs(float(np.linalg.norm(vec.astype(np.float64))) - 1.0) > NORM_TOL:
        raise RemoteRefused("embedding is not of unit length")
    return vec


class RemoteEmbedder:
    """Stands in for ``Fugal.router``: ``hidden`` asks the remote GPU host first and falls back
    to the local router; every other attribute is the local router's."""

    def __init__(
        self,
        local: Any,
        cfg: RemoteConfig,
        *,
        expect: Mapping[str, Any],
        dim: int,
        post: Callable[[dict[str, Any]], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._local = local
        self._cfg = cfg
        self._expect = dict(expect)
        self._dim = int(dim)
        self._post = post or https_post(cfg)
        self._clock = clock
        self._skip_until = 0.0
        self._lock = threading.Lock()
        # Public counters for GET /health (no address, no token, no question).
        self.status: dict[str, Any] = {
            "on": True,
            "remote_ok": 0,
            "fallbacks": 0,
            "last_fallback_reason": None,
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self._local, name)

    def _fallback(self, reason: str) -> None:
        with self._lock:
            self.status["fallbacks"] += 1
            self.status["last_fallback_reason"] = reason
            self._skip_until = self._clock() + self._cfg.cooldown_s
        log.warning("router: remote embedding not used (%s); in-process pass", reason)

    def _remote(self, text: str) -> Any:
        j = self._post({"text": text})
        if not isinstance(j, Mapping) or j.get("object") != "fugal.embedding":
            raise RemoteRefused("not an embedding answer")
        for key, want in self._expect.items():
            if j.get(key) != want:
                raise RemoteRefused(f"remote {key} is not this head's")
        if j.get("device") not in ("cpu", None) and j.get("selfcheck") is not True:
            raise RemoteRefused("remote GPU did not pass its self-check")
        return decode_embedding(j.get("embedding_f32_b64"), self._dim)

    def hidden(self, messages: list[dict]) -> Any:
        if not getattr(self._local, "success_profile", False) or not messages:
            return self._local.hidden(messages)
        if self._clock() < self._skip_until:
            return self._local.hidden(messages)
        try:
            vec = self._remote(str(messages[-1]["content"]))
        except RemoteRefused as e:
            self._fallback(str(e))
            return self._local.hidden(messages)
        except Exception as e:  # noqa: BLE001 - any transport failure falls back
            self._fallback(type(e).__name__)
            return self._local.hidden(messages)
        import torch

        with self._lock:
            self.status["remote_ok"] += 1
        return torch.from_numpy(vec)


def attach(fugal: Any, env: Mapping[str, str]) -> RemoteEmbedder | None:
    """Wrap ``fugal.router`` when the remote router is configured; None (nothing changed)
    otherwise. Raises RemoteConfigError for a setting that cannot be used, or a head whose
    embedding cannot be asked of a remote host."""
    cfg = read_config(env)
    if cfg is None:
        return None
    local = getattr(fugal, "router", None)
    if not getattr(local, "success_profile", False):
        raise RemoteConfigError(f"{URL_ENV}: this head has no success-contract embedding")
    ident = dict(getattr(fugal, "identity", None) or {})
    expect = {k: ident.get(k) for k in ("profile", "backbone_revision", "input_cap_tokens")}
    if any(v is None for v in expect.values()):
        raise RemoteConfigError(f"{URL_ENV}: the head does not name its profile, backbone and cap")
    mlp = getattr(getattr(fugal, "head", None), "mlp", None)
    W = getattr(mlp, "W1", None) if mlp is not None else getattr(fugal, "W", None)
    shape = getattr(W, "shape", None)
    dim = int(shape[1]) if shape is not None and len(shape) == 2 else 0
    if dim < 1:
        raise RemoteConfigError(f"{URL_ENV}: cannot tell the head's embedding size")
    emb = RemoteEmbedder(local, cfg, expect=expect, dim=dim)
    fugal.router = emb
    if isinstance(getattr(fugal, "identity", None), dict):
        fugal.identity["router_remote"] = emb.status
    return emb
