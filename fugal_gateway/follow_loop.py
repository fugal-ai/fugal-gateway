"""The head follower as a loop, with HOLD and rollback as files the operator view sets.

On the production server a systemd timer runs fugal-core's ``scripts/follow_champion.py`` every few
minutes, and an operator with a shell deletes ``<heads dir>/HOLD`` to resume after a
rollback. The sealed box has no timer and no shell (docs/SEALED_GATEWAY_DESIGN.md 5), so:

- ``fugal-gateway follow`` (the ``follow`` container) is this loop. Every
  ``FUGAL_FOLLOW_EVERY_S`` seconds (default 300) it runs the follower once, as a child
  process at low priority, so the backbone it loads for parity is released when the run
  ends. The follower lands a champion only after its own parity checks and writes the
  pointer; the serving process's in-process reload (head_reload.py) then loads it.
- **HOLD** is fugal-core's own flag, ``<heads dir>/HOLD``: while it exists the follower
  lands nothing (it writes it itself after a rollback). The loop does not run it while held,
  and says so in its status file.
- The operator sets and clears it through the operator view, behind the operator token
  (``POST /ops/v1/follow/hold``, ``/resume``, ``/rollback``; opsview.py). ``rollback``
  leaves a request file; the loop's next tick runs ``follow_champion.py --rollback``, which
  points back at the previous head and writes HOLD. Nothing here needs a shell.
- ``<heads dir>/follow-loop.json`` says what the loop last did (time, exit code, held or
  not, the follower's last lines). The follower prints public facts only (reveal ids, head
  hashes); its lines also go to this process's log, which the operator view shows redacted.

The files live in the heads directory on the encrypted volume, which only the measured
containers mount.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

log = logging.getLogger("fugal_gateway.follow")

HOLD_NAME = "HOLD"  # fugal-core scripts/follow_champion.py HOLD_NAME
ROLLBACK_NAME = "ROLLBACK-REQUEST"
STATUS_NAME = "follow-loop.json"
MAX_REASON = 200
TAIL_LINES = 20
DEFAULT_EVERY_S = 300.0
MIN_EVERY_S = 60.0

# fugal-core follow_champion.py exit codes, for the status file.
EXIT_WORDS = {0: "ok", 1: "refused", 2: "usage or local error", 3: "unreachable"}


def hold_path(heads_dir: str) -> str:
    return os.path.join(heads_dir, HOLD_NAME)


def rollback_path(heads_dir: str) -> str:
    return os.path.join(heads_dir, ROLLBACK_NAME)


def status_path(heads_dir: str) -> str:
    return os.path.join(heads_dir, STATUS_NAME)


def _write_atomic(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _clean_reason(reason: Any) -> str:
    text = reason if isinstance(reason, str) else ""
    text = "".join(c if c.isprintable() else " " for c in text).strip()
    return text[:MAX_REASON] or "no reason given"


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# --------------------------------------------------------------------------- the operator's side


def set_hold(heads_dir: str, reason: Any, *, clock: Callable[[], float] = time.time) -> str:
    """Write HOLD (the follower lands nothing while it exists). Returns its text."""
    text = f"held by the operator at {_iso(clock())}: {_clean_reason(reason)}\n"
    _write_atomic(hold_path(heads_dir), text.encode())
    log.warning("follow: HOLD set by the operator")
    return text.strip()


def clear_hold(heads_dir: str) -> bool:
    """Remove HOLD. Returns whether there was one."""
    try:
        os.unlink(hold_path(heads_dir))
    except FileNotFoundError:
        return False
    log.warning("follow: HOLD cleared by the operator; following resumes at the next tick")
    return True


def request_rollback(heads_dir: str, reason: Any, *, clock: Callable[[], float] = time.time) -> str:
    """Ask the loop to run the follower's rollback at its next tick."""
    text = f"rollback requested by the operator at {_iso(clock())}: {_clean_reason(reason)}\n"
    _write_atomic(rollback_path(heads_dir), text.encode())
    log.warning("follow: rollback requested by the operator")
    return text.strip()


def _first_line(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            raw = f.read(1024)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"unreadable ({type(e).__name__})"
    return raw.decode("utf-8", "replace").splitlines()[0][:300] if raw.strip() else ""


def state(heads_dir: str) -> dict[str, Any]:
    """For the operator view: HOLD, a pending rollback, and the loop's last status."""
    status = None
    try:
        with open(status_path(heads_dir), "rb") as f:
            status = json.loads(f.read(256 * 1024))
    except (OSError, ValueError):
        status = None
    return {
        "heads_dir": heads_dir,
        "hold": _first_line(hold_path(heads_dir)),
        "rollback_requested": _first_line(rollback_path(heads_dir)),
        "loop": status,
    }


# --------------------------------------------------------------------------- the loop


def _lower_priority() -> None:  # pragma: no cover - runs in the child
    with contextlib.suppress(OSError):
        os.nice(15)


class FollowLoop:
    """One tick: rollback if asked, else nothing while HOLD exists, else one follower run."""

    def __init__(
        self,
        heads_dir: str,
        script: str,
        *,
        every_s: float = DEFAULT_EVERY_S,
        budget_s: float = 3600.0,
        python: str = sys.executable,
        env: Mapping[str, str] | None = None,
        run: Callable[..., Any] = subprocess.run,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.heads_dir = heads_dir
        self.script = script
        self.every_s = every_s
        self.budget_s = budget_s
        self.python = python
        self.env = dict(os.environ if env is None else env)
        self._run = run
        self._clock = clock

    def _follower(self, args: Sequence[str]) -> tuple[int, list[str]]:
        try:
            done = self._run(
                [self.python, self.script, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=self.env,
                timeout=self.budget_s + 300.0,
                preexec_fn=_lower_priority if os.name == "posix" else None,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return -1, ["the follower ran past its budget and was stopped"]
        except OSError as e:
            return -2, [f"the follower could not start ({type(e).__name__})"]
        out = (done.stdout or b"").decode("utf-8", "replace").splitlines()
        for line in out[-TAIL_LINES:]:
            log.info("follower: %s", line[:500])
        return int(done.returncode), [line[:500] for line in out[-TAIL_LINES:]]

    def tick(self) -> str:
        """``rollback``, ``held`` or ``ran``; the status file says the rest."""
        started = self._clock()
        did, code, lines = "held", None, []
        rollback = rollback_path(self.heads_dir)
        if os.path.exists(rollback):
            # Removed first: a rollback that crashes the follower must not repeat forever.
            with contextlib.suppress(FileNotFoundError):
                os.unlink(rollback)
            did = "rollback"
            code, lines = self._follower(["--rollback"])
        elif os.path.exists(hold_path(self.heads_dir)):
            log.info("follow: HOLD is set; not running the follower")
        else:
            did = "ran"
            code, lines = self._follower([])
        doc = {
            "at": _iso(started),
            "did": did,
            "exit_code": code,
            "exit": None if code is None else EXIT_WORDS.get(code, "error"),
            "took_s": round(self._clock() - started, 1),
            "hold": _first_line(hold_path(self.heads_dir)),
            "every_s": self.every_s,
            "lines": lines,
        }
        try:
            _write_atomic(
                status_path(self.heads_dir), (json.dumps(doc, sort_keys=True) + "\n").encode()
            )
        except OSError as e:
            log.error("follow: could not write the status file (%s)", type(e).__name__)
        return did

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - the loop must outlive one bad tick
                log.error("follow: a tick failed (%s)", type(e).__name__)
            stop.wait(self.every_s)


def from_env(env: Mapping[str, str]) -> FollowLoop:
    """The loop the ``follow`` container runs: FUGAL_HEADS_DIR (required),
    FUGAL_CORE_DIR (the follower is its scripts/follow_champion.py), FUGAL_FOLLOW_EVERY_S
    (default 300, at least 60), FUGAL_FOLLOW_BUDGET (the follower's own budget)."""
    heads = (env.get("FUGAL_HEADS_DIR") or "").strip()
    if not heads or not os.path.isabs(heads):
        raise ValueError("FUGAL_HEADS_DIR must be the follower's absolute heads directory")
    core = (env.get("FUGAL_CORE_DIR") or "").strip()
    script = os.path.join(core, "scripts", "follow_champion.py")
    if not core or not os.path.isfile(script):
        raise ValueError("FUGAL_CORE_DIR must be a fugal-core tree with scripts/follow_champion.py")
    raw = (env.get("FUGAL_FOLLOW_EVERY_S") or "").strip()
    try:
        every = float(raw) if raw else DEFAULT_EVERY_S
    except ValueError:
        raise ValueError("FUGAL_FOLLOW_EVERY_S must be a number of seconds") from None
    if every < MIN_EVERY_S:
        raise ValueError(f"FUGAL_FOLLOW_EVERY_S must be at least {MIN_EVERY_S:g}")
    raw_budget = (env.get("FUGAL_FOLLOW_BUDGET") or "").strip()
    budget = float(raw_budget) if raw_budget.isdigit() else 3600.0
    os.makedirs(heads, exist_ok=True)
    return FollowLoop(heads, script, every_s=every, budget_s=budget, env=env)


__all__ = [
    "FollowLoop",
    "clear_hold",
    "from_env",
    "hold_path",
    "request_rollback",
    "set_hold",
    "state",
]
