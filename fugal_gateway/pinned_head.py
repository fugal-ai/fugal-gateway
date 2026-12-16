"""Pinned head mode: serve one head baked into the image, and nothing else.

The default (unset) is unchanged: the head comes from ``FUGAL_CORE_HEAD``, or, with the
in-process reload on, from fugal-core's follower and its pointer (head_reload.py).

With ``FUGAL_GATEWAY_PINNED_HEAD`` set (owner decision 2026-12-16, the launch router):

- It names a head POINTER baked into the image (the follower's version-1 format: head and
  menu named by their sha256, protocol 4 or 5, the files beside it), and
  ``FUGAL_GATEWAY_PINNED_HEAD_SHA256`` must name the head's sha256. Both are in the measured
  compose, so the attestation's compose hash pins the head.
- At start the router is built from that pointer (fugal-core checks every byte against its
  hash), and the gateway refuses to start unless the router serves exactly that head, its
  menu and protocol, and, for a protocol-5 head, the lam of the landing record beside it.
- Nothing can replace it: the in-process head reload (``FUGAL_GATEWAY_HEAD_RELOAD_S``), the
  seed pointer and ``FUGAL_CORE_HEAD`` / ``FUGAL_HEAD`` / ``FUGAL_MENU`` are refused beside
  it, and ``fugal-gateway follow`` (the SN70 champion follower) refuses to run with it set.
  A new head is a new image and a new release.
- ``/health`` ``router`` says ``"pinned": true`` with the head's hash, and the record the
  ``/attestation`` document reads (``FUGAL_GATEWAY_SERVED_RECORD``, the attest container's
  ``FUGAL_ATTEST_ROUTER_FILE``) names the head with ``"epoch": "pinned"``.

THE INPUT CAP (any mode): ``FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS`` states how many tokens the
router may read of a request (2,048 for the launch router). It is handed to fugal-core
(``FUGAL_ROUTER_MAX_INPUT_TOKENS``), which refuses a head whose recorded cap differs
(fugal-core ``fugal/backbone_profile.py``: the cap is part of the head's profile, named by its
``profile_id``, with the right-truncation rule its embeddings were made with), and the
gateway checks the loaded router's ``input_cap_tokens`` too, at start and at each reload.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

from fugal_gateway.config import ConfigError

PINNED_ENV = "FUGAL_GATEWAY_PINNED_HEAD"
PINNED_SHA_ENV = "FUGAL_GATEWAY_PINNED_HEAD_SHA256"
SERVED_RECORD_ENV = "FUGAL_GATEWAY_SERVED_RECORD"
CAP_ENV = "FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS"
CORE_CAP_ENV = "FUGAL_ROUTER_MAX_INPUT_TOKENS"
MAX_CAP = 32768
PINNED_EPOCH = "pinned"
# What would let another head be served beside a pinned one.
REFUSED_BESIDE = (
    "FUGAL_GATEWAY_HEAD_RELOAD_S",
    "FUGAL_GATEWAY_SEED_POINTER",
    "FUGAL_CORE_HEAD",
    "FUGAL_HEAD",
    "FUGAL_MENU",
    "FUGAL_HEAD_POINTER",
)


def _set(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def configured_cap(env: Mapping[str, str]) -> int | None:
    raw = _set(env, CAP_ENV)
    if not raw:
        return None
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_CAP:
        raise ConfigError(f"{CAP_ENV} must be a whole number of tokens in [1, {MAX_CAP}]")
    return int(raw)


def pinned_problem(env: Mapping[str, str]) -> str | None:
    """Why the pinned-head settings cannot be used together with this environment, or None.
    Unset: None (nothing to check)."""
    pointer, sha = _set(env, PINNED_ENV), _set(env, PINNED_SHA_ENV).lower()
    if not pointer:
        if sha:
            return f"{PINNED_SHA_ENV} is set without {PINNED_ENV}"
        return None
    if not os.path.isabs(pointer):
        return f"{PINNED_ENV} must be an absolute path"
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        return f"{PINNED_ENV} is set: {PINNED_SHA_ENV} must be the head's sha256 (64 hex)"
    clash = [n for n in REFUSED_BESIDE if _set(env, n) and _set(env, n) not in ("0", "0.0")]
    if clash:
        return (
            f"{PINNED_ENV} is set, and {', '.join(clash)} could serve another head: unset "
            "them (a pinned head is changed only by a new release)"
        )
    if not _set(env, SERVED_RECORD_ENV):
        return (
            f"{PINNED_ENV} is set: {SERVED_RECORD_ENV} must say where the served head is recorded"
        )
    return None


def apply_cap(env: MutableMapping[str, str]) -> int | None:
    """Hand the configured cap to fugal-core (it refuses a head fit under another one)."""
    cap = configured_cap(env)
    if cap is not None:
        env[CORE_CAP_ENV] = str(cap)
    return cap


def cap_problem(identity: Mapping[str, Any], cap: int | None) -> str | None:
    """Why a loaded router's head does not read exactly ``cap`` tokens, or None."""
    if cap is None:
        return None
    got = identity.get("input_cap_tokens")
    if isinstance(got, bool) or not isinstance(got, int):
        return (
            f"{CAP_ENV}={cap}, but the router reports no input cap for its head (a head that "
            "reads the whole request, or a fugal-core without the cap)"
        )
    if got != cap:
        return f"{CAP_ENV}={cap}, but the head was fit reading at most {got} tokens"
    return None


def load_pinned(
    env: MutableMapping[str, str],
    *,
    build: Callable[[str | None], Any] | None = None,
) -> Any:
    """The router for the pinned head, checked; ConfigError when it is not exactly the
    configured head. ``build`` (tests): pointer path -> a fugal-core router."""
    from fugal_gateway import head_reload

    problem = pinned_problem(env)
    if problem:
        raise ConfigError(problem)
    pointer = _set(env, PINNED_ENV)
    want_sha = _set(env, PINNED_SHA_ENV).lower()
    try:
        want = head_reload.read_pointer(pointer)
    except head_reload.Refuse as e:
        raise ConfigError(f"{PINNED_ENV}: {e}") from None
    if want is None:
        raise ConfigError(f"{PINNED_ENV} names no file: {pointer}")
    if want.head_sha256 != want_sha:
        raise ConfigError(
            f"{PINNED_ENV} names head {want.head_sha256[:16]}…, {PINNED_SHA_ENV} says "
            f"{want_sha[:16]}…: refused"
        )
    lam = None
    if want.protocol == 5:
        try:
            lam = head_reload.landed_lam(want.head_path, want.head_sha256)
        except head_reload.Refuse as e:
            raise ConfigError(f"{PINNED_ENV}: {e}") from None
    cap = apply_cap(env)
    try:
        fugal = (build or head_reload.build_at)(pointer)
    except BaseException as e:  # noqa: BLE001 - fugal-core stops with SystemExit
        if isinstance(e, KeyboardInterrupt):
            raise
        raise ConfigError(
            f"the pinned head did not load ({type(e).__name__}: {str(e)[:300]})"
        ) from None
    got = dict(getattr(fugal, "identity", None) or {})
    if head_reload.served_key(got) != want.key:
        raise ConfigError(
            f"the router serves head {str(got.get('head_sha256'))[:16]} / menu "
            f"{str(got.get('menu_hash'))[:16]} / protocol {got.get('protocol')}, not the "
            "pinned pointer's: refused"
        )
    if lam is not None and got.get("lambda") != lam:
        raise ConfigError(
            f"the router serves lam {got.get('lambda')!r}, the pinned head's landing record "
            f"says {lam}: refused"
        )
    why = cap_problem(got, cap)
    if why:
        raise ConfigError(why)
    return fugal


def write_served(path: str, identity: Mapping[str, Any]) -> None:
    """The record ``/attestation`` reads (attest/service.py ``read_router``), for the pinned
    head: its hash, menu and protocol, ``epoch`` "pinned" and the backbone revision."""
    import json

    from fugal_gateway.head_reload import _write_atomic

    doc = {
        "head_sha256": identity.get("head_sha256"),
        "menu_hash": identity.get("menu_hash"),
        "protocol": identity.get("protocol"),
        "epoch": PINNED_EPOCH,
        "backbone": identity.get("backbone_revision"),
        "input_cap_tokens": identity.get("input_cap_tokens"),
        "from": "pinned",
    }
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    _write_atomic(os.path.abspath(path), (json.dumps(doc, sort_keys=True) + "\n").encode())


def follow_refused(env: Mapping[str, str]) -> str | None:
    """Why ``fugal-gateway follow`` must not run here, or None."""
    if _set(env, PINNED_ENV):
        return (
            f"{PINNED_ENV} is set: this gateway serves a pinned head, and the SN70 champion "
            "follower must not run beside it"
        )
    return None


__all__ = [
    "CAP_ENV",
    "PINNED_ENV",
    "PINNED_SHA_ENV",
    "SERVED_RECORD_ENV",
    "apply_cap",
    "cap_problem",
    "configured_cap",
    "follow_refused",
    "load_pinned",
    "pinned_problem",
    "write_served",
]
