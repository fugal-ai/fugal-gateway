"""The miner-supply kill switch: one file in the miner state directory.

Emergency stop X0 (go-live plan, item 10). Outside the sealed box, miner supply goes off by
unsetting ``FUGAL_GATEWAY_MINERS`` and restarting. In the sealed TD the settings are part of
the measured compose and there is no shell, so the operator view sets this file instead
(``POST /ops/v1/miners/supply``, behind the operator token).

While ``<miner state dir>/supply-off.json`` exists:

- the serving process serves NO miner route (``MinerRelaySupplier`` checks the file before
  the snapshot, on every selection, so the stop takes effect on the next request);
- the control process writes snapshots with no worker in them (a second guard, and what a
  serving process of an older build reads);
- everything else runs as before: registrations, attestations and probes, the finalizer and
  the ledger. Requests already served stay in the ledger and are paid, as they should be.

Removing the file turns miner supply back on at the next request (the snapshot fills again
at the control process's next write, within ``FUGAL_GATEWAY_MINERS_SNAPSHOT_S``).

The file holds who set it, when and why (at most 200 characters, no secret). Its presence is
the switch: a file that cannot be parsed still means OFF.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

OFF_FILE = "supply-off.json"
MAX_REASON = 200


def off_path(state_dir: str) -> str:
    return os.path.join(state_dir, OFF_FILE)


def is_off(path: str) -> bool:
    return bool(path) and os.path.lexists(path)


def state(path: str) -> dict[str, Any]:
    """``{"supply": "on"}`` or ``{"supply": "off", "since": ..., "reason": ...}``."""
    if not is_off(path):
        return {"supply": "on"}
    out: dict[str, Any] = {"supply": "off"}
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {**out, "note": "the switch file is unreadable; supply stays OFF"}
    if isinstance(doc, dict):
        for k in ("since", "reason"):
            if k in doc:
                out[k] = doc[k]
    return out


def _reason(reason: Any) -> str:
    if reason is None:
        return ""
    if not isinstance(reason, str) or len(reason) > MAX_REASON:
        raise ValueError(f"reason: a string of at most {MAX_REASON} characters")
    return "".join(c for c in reason if c.isprintable())


def switch_off(path: str, reason: Any = None, now: int | None = None) -> dict[str, Any]:
    """Turn miner supply off (idempotent: an existing file keeps its first time)."""
    text = _reason(reason)
    if is_off(path):
        return state(path)
    doc = {"since": int(time.time()) if now is None else now, "reason": text}
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return state(path)


def switch_on(path: str) -> dict[str, Any]:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return state(path)
