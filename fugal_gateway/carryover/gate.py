"""Which TD owns the state, as one file on its encrypted volume, and the gate the state's
writers pass at start.

Design: docs/SEALED_STATE_CARRYOVER.md. ``<root>/carryover/state.json``:

    {"schema": "fugal-gateway-state/1", "state": "<below>", "since": <unix s>,
     "first_epoch": <int or null>, "source": {...} or null, "successor": {...} or null,
     "history": [{"state", "at", "note"}, ...]}

==============  ============================================================================
``awaiting``    A new TD. Nothing has opened the journal or the registry. Waits for an
                import (a hand-off) or for the operator's "fresh" (a first TD, or the bridge
                from a release that cannot export).
``importing``   An import is being placed. A crash here leaves the TD awaiting in effect:
                the import is redone from the start.
``live``        This TD owns the state. ``serve`` and ``control`` run.
``fenced``      The operator asked this TD to stop: ``serve`` and ``control`` stop and park.
                ``unfence`` makes it live again; ``export`` hands the state on.
``handed_off``  The state was exported to the TD named in ``successor``. This TD never runs
                ``serve`` or ``control`` again, unless the state comes back (an import, the
                rollback) or the operator reclaims it (only safe before the IP moved).
==============  ============================================================================

Only the attest service writes this file. ``serve`` and ``control`` read it: at start they
wait (``wait_until_live``) and, while waiting, write ``parked-<process>.json`` beside it, so
the exporter knows they have stopped; once running, a watcher thread stops the process
(SIGTERM: the normal drain) when the state leaves ``live``. The container restarts, finds
the gate closed and parks.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("fugal_gateway.carryover")

SCHEMA = "fugal-gateway-state/1"
AWAITING = "awaiting"
IMPORTING = "importing"
LIVE = "live"
FENCED = "fenced"
HANDED_OFF = "handed_off"
STATES = (AWAITING, IMPORTING, LIVE, FENCED, HANDED_OFF)
DIR = "carryover"
STATE_FILE = "state.json"
WRITERS = ("gateway", "control")
MAX_HISTORY = 100


class GateError(RuntimeError):
    """The state file is unreadable or a transition is not allowed."""


def carry_dir(root: str | os.PathLike[str]) -> Path:
    return Path(root) / DIR


def state_path(root: str | os.PathLike[str]) -> Path:
    return carry_dir(root) / STATE_FILE


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_state(root: str | os.PathLike[str]) -> dict[str, Any] | None:
    path = state_path(root)
    try:
        doc = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise GateError(f"the state file is unreadable ({type(e).__name__})") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("state") not in STATES:
        raise GateError("the state file is not a fugal-gateway-state/1 document")
    return doc


def write_state(
    root: str | os.PathLike[str],
    state: str,
    *,
    note: str = "",
    now: Callable[[], float] = time.time,
    **fields: Any,
) -> dict[str, Any]:
    if state not in STATES:
        raise GateError(f"unknown state {state!r}")
    old = read_state(root) or {}
    at = int(now())
    history = list(old.get("history") or [])[-(MAX_HISTORY - 1) :]
    history.append({"state": state, "at": at, "note": note[:500]})
    # Every other field carries over unless given (None clears it).
    doc = {k: v for k, v in old.items() if k not in ("schema", "state", "since", "history")}
    doc.update(fields)
    doc.update({"schema": SCHEMA, "state": state, "since": at, "history": history})
    _atomic_write(state_path(root), json.dumps(doc, sort_keys=True, indent=1).encode() + b"\n")
    log.warning("carryover: state is now %s%s", state, f" ({note})" if note else "")
    return doc


def init_state(root: str | os.PathLike[str], journal_rel: str = "journal/journal.sqlite") -> dict:
    """At the attest service's start: a TD with no state file is ``awaiting`` when it holds
    no journal, else ``live`` (a TD that already ran before the gate existed)."""
    doc = read_state(root)
    if doc is not None:
        return doc
    if (Path(root) / journal_rel).exists():
        return write_state(root, LIVE, note="state found on the volume at first gate start")
    return write_state(root, AWAITING, note="a new TD: waiting for an import or a fresh start")


# --------------------------------------------------------------------------- the writers


def park_path(root: str | os.PathLike[str], process: str) -> Path:
    return carry_dir(root) / f"parked-{process}.json"


def parked_since(root: str | os.PathLike[str], process: str) -> int | None:
    try:
        doc = json.loads(park_path(root, process).read_bytes())
        return int(doc["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def all_parked(root: str | os.PathLike[str], since: int, processes=WRITERS) -> dict[str, bool]:
    """Per writer: whether it has parked at or after ``since`` (the fence)."""
    out = {}
    for p in processes:
        at = parked_since(root, p)
        out[p] = at is not None and at >= since
    return out


def wait_until_live(
    root: str | os.PathLike[str],
    process: str,
    *,
    poll_s: float = 2.0,
    out: Any = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    max_wait_s: float | None = None,
) -> dict[str, Any]:
    """Block until the state is ``live``; park meanwhile. Returns the state document."""
    started = now()
    parked_in: str | None = None
    while True:
        try:
            doc = read_state(root)
        except GateError as e:
            doc = None
            if out is not None and parked_in != "unreadable":
                print(f"  carryover gate: {e}; waiting", file=out)
            parked_in = "unreadable"
        if doc is not None and doc["state"] == LIVE:
            park_path(root, process).unlink(missing_ok=True)
            return doc
        seen = doc["state"] if doc is not None else "missing"
        if seen != parked_in:
            _atomic_write(
                park_path(root, process),
                json.dumps(
                    {"process": process, "pid": os.getpid(), "at": int(now()), "state": seen}
                ).encode(),
            )
            if out is not None:
                print(
                    f"  carryover gate: state is {seen}; {process} is parked until it is live",
                    file=out,
                )
            parked_in = seen
        if max_wait_s is not None and now() - started >= max_wait_s:
            raise GateError(f"the state did not become live within {max_wait_s:g} s")
        sleep(poll_s)


class FenceWatch:
    """A daemon thread: when the state leaves ``live``, call ``on_fence`` once (by default
    SIGTERM to this process, which drains it as any stop does)."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        poll_s: float = 2.0,
        on_fence: Callable[[str], None] | None = None,
    ) -> None:
        self.root = root
        self.poll_s = poll_s
        self.on_fence = on_fence or (lambda _s: os.kill(os.getpid(), signal.SIGTERM))
        self.fired = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def check(self) -> bool:
        """One look. Returns True when it fired."""
        if self.fired.is_set():
            return True
        try:
            doc = read_state(self.root)
        except GateError:
            return False  # unreadable mid-write is not a fence; the next look decides
        state = doc["state"] if doc is not None else "missing"
        if state == LIVE:
            return False
        log.warning("carryover: the state is %s; stopping this process", state)
        self.fired.set()
        self.on_fence(state)
        return True

    def start(self) -> FenceWatch:
        def loop() -> None:
            while not self._stop.wait(self.poll_s):
                if self.check():
                    return

        self._thread = threading.Thread(target=loop, name="carryover-fence", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
