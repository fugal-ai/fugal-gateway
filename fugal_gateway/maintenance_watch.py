"""The GCP maintenance watch behind ``fugal-gateway check --maintenance <project>``.

A Confidential (TDX) VM cannot live-migrate. When Google schedules host maintenance for one,
the VM is stopped and started again (``onHostMaintenance=TERMINATE``; ``automaticRestart``
brings it back). The disk key is sealed to the VM's firmware and compose (PCR 0, 2 and 14,
docs/SEALED_STATE_CARRYOVER.md), so a firmware change in the same maintenance can leave the
restarted TD unable to open its own disk: its state would then exist nowhere else. The cure
is a planned hand-off to a fresh TD before the window (the operator runbook), and this
check is the notice that says when to start it.

What it does, once per run (a timer every 15 minutes):

- reads every ``gw-prod-*`` instance of the project through ``gcloud`` (``instances list``,
  then ``instances describe`` of each RUNNING one, the documented place of
  ``resourceStatus.upcomingMaintenance``). ``--maintenance-json FILE`` reads the same
  ``describe`` documents (a JSON list) from a file instead, for a machine without ``gcloud``
  and for tests;
- sends ONE alert per scheduled window: the key is the instance and the window's start, so a
  window that is announced is never announced again, a window that moves is announced again,
  and a window that has begun (``ONGOING``) is announced once more. An alert that could not be
  sent is tried again on the next run;
- reports, and alerts once on a change, a RUNNING ``gw-prod-*`` whose ``onHostMaintenance`` is
  not ``TERMINATE`` or whose ``automaticRestart`` is off (the design wants TERMINATE and
  automatic restart: a TDX VM cannot migrate, and a stopped gateway must come back by itself);
- says so, once, when ``gcloud`` could not be read on ``--unreadable-runs`` runs in a row.

Prints one sentence and exits 0 (no window, settings as designed), 1 (a window stands, or a
setting differs, or the read keeps failing) or 2 (misconfigured: no ``gcloud``). Alert settings
and state are those of ``fugal_gateway.check``. Read-only: nothing here changes an instance.
Standard library only.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

DEFAULT_PREFIX = "gw-prod-"
DEFAULT_RUNBOOK = "the operator runbook"
DEFAULT_UNREADABLE_RUNS = 3
GCLOUD_TIMEOUT_S = 60.0
KEEP_S = 30 * 86400  # how long an announced window is remembered

# argv -> (return code, stdout). Raises FileNotFoundError when the program is missing and
# subprocess.TimeoutExpired on a timeout.
Runner = Callable[[Sequence[str]], tuple[int, str]]


class WatchError(RuntimeError):
    """The instances could not be read; the message holds no credential."""


@dataclass(frozen=True)
class Window:
    instance: str
    zone: str
    start: str  # RFC 3339 as GCP wrote it
    end: str
    kind: str  # SCHEDULED or UNSCHEDULED
    status: str  # PENDING, ONGOING, ...
    can_reschedule: bool

    @property
    def key(self) -> str:
        return f"{self.instance}|{self.start}|{'ongoing' if self.status == 'ONGOING' else 'due'}"


def default_runner(argv: Sequence[str]) -> tuple[int, str]:
    done = subprocess.run(  # noqa: S603 - argv is built here, never from the network
        list(argv), capture_output=True, text=True, timeout=GCLOUD_TIMEOUT_S, check=False
    )
    return done.returncode, done.stdout


# --------------------------------------------------------------------------- reading


def read_gcloud(project: str, prefix: str, gcloud: str, run: Runner) -> list[dict[str, Any]]:
    """The ``describe`` document of every RUNNING instance named ``<prefix>*``, plus the list
    entry of the others (so a stopped standby is counted, not described)."""
    base = [gcloud, "compute", "instances"]
    rc, out = run([*base, "list", "--project", project, "--format", "json"])
    if rc != 0:
        raise WatchError(f"gcloud could not list the instances of {project} (exit {rc})")
    try:
        listed = json.loads(out)
    except ValueError as e:
        raise WatchError("gcloud printed something that is not JSON") from e
    docs: list[dict[str, Any]] = []
    for inst in listed if isinstance(listed, list) else []:
        name = str(inst.get("name", ""))
        if not name.startswith(prefix):
            continue
        if inst.get("status") != "RUNNING":
            docs.append(inst)
            continue
        zone = _basename(inst.get("zone"))
        rc, out = run(
            [*base, "describe", name, "--project", project, "--zone", zone, "--format", "json"]
        )
        if rc != 0:
            raise WatchError(f"gcloud could not describe {name} (exit {rc})")
        try:
            doc = json.loads(out)
        except ValueError as e:
            raise WatchError("gcloud printed something that is not JSON") from e
        docs.append(doc if isinstance(doc, dict) else inst)
    return docs


def read_json_file(text: str) -> list[dict[str, Any]]:
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise WatchError("the maintenance JSON file is not JSON") from e
    if isinstance(doc, dict):
        doc = [doc]
    if not isinstance(doc, list):
        raise WatchError("the maintenance JSON file must hold a list of instances")
    return [d for d in doc if isinstance(d, dict)]


def _basename(url: Any) -> str:
    return str(url or "").rstrip("/").rsplit("/", 1)[-1]


# --------------------------------------------------------------------------- judging


def windows_of(docs: Sequence[Mapping[str, Any]], prefix: str) -> list[Window]:
    """Every upcoming or running maintenance of a RUNNING ``<prefix>*`` instance."""
    found: list[Window] = []
    for d in docs:
        name = str(d.get("name", ""))
        if not name.startswith(prefix) or d.get("status") != "RUNNING":
            continue
        rs = d.get("resourceStatus")
        up = d.get("upcomingMaintenance") or (
            rs.get("upcomingMaintenance") if isinstance(rs, dict) else None
        )
        if not isinstance(up, dict) or not up:
            continue
        start = str(up.get("windowStartTime") or up.get("startTime") or "")
        end = str(up.get("windowEndTime") or up.get("endTime") or "")
        found.append(
            Window(
                instance=name,
                zone=_basename(d.get("zone")),
                start=start,
                end=end,
                kind=str(up.get("type") or "SCHEDULED"),
                status=str(up.get("maintenanceStatus") or "PENDING"),
                can_reschedule=bool(up.get("canReschedule")),
            )
        )
    return sorted(found, key=lambda w: (w.start, w.instance))


def config_problems(docs: Sequence[Mapping[str, Any]], prefix: str) -> list[str]:
    """RUNNING ``<prefix>*`` instances whose maintenance settings differ from the design."""
    problems: list[str] = []
    for d in docs:
        name = str(d.get("name", ""))
        if not name.startswith(prefix) or d.get("status") != "RUNNING":
            continue
        sched = d.get("scheduling")
        sched = sched if isinstance(sched, dict) else {}
        if sched.get("onHostMaintenance") != "TERMINATE":
            problems.append(
                f"{name} has onHostMaintenance={sched.get('onHostMaintenance')}, "
                "not TERMINATE (a TDX VM cannot migrate)."
            )
        if sched.get("automaticRestart") is not True:
            problems.append(
                f"{name} has automaticRestart off: a stopped gateway would not come back by itself."
            )
    return sorted(problems)


def _parse(ts: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def _when(ts: str) -> str:
    d = _parse(ts)
    return d.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if d else (ts or "unknown")


def _in(ts: str, now: float) -> str:
    d = _parse(ts)
    if d is None:
        return ""
    secs = int(d.timestamp() - now)
    if secs <= 0:
        return "now"
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    return f"in {days} d {hours} h" if days else f"in {hours} h {rest // 60} min"


def window_text(w: Window, now: float, runbook: str, host: str) -> str:
    """The alert for one window. No credential is in it."""
    if w.status == "ONGOING":
        head = f"GCP maintenance is RUNNING on {w.instance} ({w.zone}) now"
        tail = (
            "The VM is being stopped and restarted. If it does not come back, or comes back "
            "without its state, do not wipe its disk: read the runbook."
        )
    else:
        head = (
            f"GCP maintenance is scheduled for {w.instance} ({w.zone}): window "
            f"{_when(w.start)} to {_when(w.end)} ({_in(w.start, now)}; {w.kind}, "
            f"{'can' if w.can_reschedule else 'cannot'} be rescheduled)"
        )
        tail = (
            "A TDX VM cannot live-migrate: it is stopped and restarted, and a firmware change "
            "can leave it unable to open its own disk. Hand off to a fresh TD before the "
            "window starts."
        )
    return f"{head}.\n{tail}\nRunbook: {runbook}. Checked from {host}."


# --------------------------------------------------------------------------- one run


@dataclass(frozen=True)
class Result:
    line: str
    exit_code: int
    new_windows: list[Window]  # to announce
    problems: list[str]  # settings that differ (announced on change)
    windows: list[Window]  # every one that stands
    announced: dict[str, float]  # what to remember, pruned


def judge(
    docs: Sequence[Mapping[str, Any]],
    prefix: str,
    state: Mapping[str, Any],
    now: float,
) -> Result:
    wins = windows_of(docs, prefix)
    problems = config_problems(docs, prefix)
    old = state.get("announced")
    old = {str(k): float(v) for k, v in old.items()} if isinstance(old, dict) else {}
    running = sorted(
        str(d.get("name"))
        for d in docs
        if str(d.get("name", "")).startswith(prefix) and d.get("status") == "RUNNING"
    )
    keep = {k: t for k, t in old.items() if now - t < KEEP_S}
    new = [w for w in wins if w.key not in keep]
    if wins:
        nearest = wins[0]
        who = ", ".join(sorted({w.instance for w in wins}))
        line = (
            f"{len(wins)} maintenance window(s) stand for {who}; "
            f"the first starts {_when(nearest.start)} ({_in(nearest.start, now)})."
        )
    elif problems:
        line = problems[0] + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else "")
    elif not running:
        line = f"No {prefix}* instance is running; nothing to watch."
    else:
        line = f"No maintenance is scheduled for {', '.join(running)}; settings are as designed."
    return Result(line, 1 if (wins or problems) else 0, new, problems, wins, keep)
