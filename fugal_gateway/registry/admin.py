"""The operator's registry actions as data: invite, uninvite, suspend, unsuspend, list.

The command line (``fugal-gateway miners ...``) prints these; the operator view
(``/ops/v1/miners/*``, opsview.py) returns them as JSON, because the sealed TD has no shell.
Each opens nothing itself: the caller passes an open ``RegistryStore`` (one short write or
read; a running control process shares the database file and sees the change at its next
snapshot, within ``FUGAL_GATEWAY_MINERS_SNAPSHOT_S``).

A listing holds hotkeys, worker ids, endpoints, states and counters: what ``miners list``
prints. Never a node secret (the registry stores none) or a key.
"""

from __future__ import annotations

import time
from typing import Any

from .store import RegistryStore, StoreError


class AdminError(ValueError):
    """A request the registry cannot act on. The message is safe to show."""


def check_hotkey(text: Any) -> str:
    from fugal_gateway.chain.keys import KeyError_, ss58_decode

    if not isinstance(text, str) or not 40 <= len(text) <= 60:
        raise AdminError("that is not an SS58 address (a hotkey looks like 5Grw...)")
    try:
        ss58_decode(text)
    except KeyError_:
        raise AdminError("that is not an SS58 address (a hotkey looks like 5Grw...)") from None
    return text


def _note(note: Any) -> str:
    if note is None:
        return ""
    if not isinstance(note, str) or len(note) > 200:
        raise AdminError("note: a string of at most 200 characters")
    return "".join(c for c in note if c.isprintable())


def invite(store: RegistryStore, hotkey: Any, now: int | None = None) -> dict[str, Any]:
    hk = check_hotkey(hotkey)
    store.invite(hk, int(time.time()) if now is None else now)
    return {"hotkey": hk, "invited": True}


def uninvite(store: RegistryStore, hotkey: Any) -> dict[str, Any]:
    hk = check_hotkey(hotkey)
    miner = store.miner(hk)
    if miner is None or not miner.invited:
        return {"hotkey": hk, "invited": False, "changed": False}
    store.revoke_invite(hk)
    return {"hotkey": hk, "invited": False, "changed": True}


def set_suspended(
    store: RegistryStore, target: Any, suspend: bool, note: Any = None, now: int | None = None
) -> dict[str, Any]:
    """Suspend or lift a HOTKEY, named directly or by one of its workers (a worker id
    changes with the endpoint, so a suspended miner could otherwise come back under a new
    name)."""
    if not isinstance(target, str) or not 1 <= len(target) <= 128:
        raise AdminError("target: a hotkey or a worker id")
    worker = store.worker(target)
    hotkey = worker.hotkey if worker is not None else target
    if store.miner(hotkey) is None:
        raise AdminError("there is no such miner or worker (see GET /ops/v1/miners)")
    try:
        n = store.set_hotkey_suspended(hotkey, suspend, _note(note), now=now)
    except StoreError:
        raise AdminError("there is no such miner or worker") from None
    return {
        "hotkey": hotkey,
        "via_worker": worker.worker_id if worker is not None else None,
        "suspended": suspend,
        "workers": n,
    }


def listing(store: RegistryStore) -> dict[str, Any]:
    out = []
    for m in store.miners():
        workers = []
        for w in store.workers(m.hotkey):
            if w.admin_suspended:
                suspended = "operator(hotkey)"
            elif w.health_state == "suspended":
                suspended = "health"
            else:
                suspended = "no"
            workers.append(
                {
                    "worker_id": w.worker_id,
                    "endpoint": w.endpoint,
                    "attestation": w.attest_state,
                    "relay_version": w.relay_version,
                    "health": w.health_state,
                    "suspended": suspended,
                    "ok": w.rel_ok,
                    "fail": w.rel_fail,
                    "providers": [
                        {
                            "provider": p.provider,
                            "slots": len(p.slots),
                            "logging": (p.logging or {}).get("state") or "unknown",
                        }
                        for p in store.providers(w.worker_id)
                    ],
                }
            )
        out.append(
            {
                "hotkey": m.hotkey,
                "invited": m.invited,
                "terms": m.accepted_terms_version,
                "uid": m.uid,
                "operator_suspended": m.admin_suspended,
                "note": m.admin_note,
                "workers": workers,
            }
        )
    return {"miners": out, "known": len(out), "invited": sum(1 for m in out if m["invited"])}
