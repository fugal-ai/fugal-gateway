"""``fugal-gateway check``: one external check of a running gateway, for a timer or any
uptime tool.

It reads the gateway's ``/health`` from the box itself (``--url``, default
``http://127.0.0.1:8090``), where the gateway adds its operator view: ``problems``, plain
sentences for everything an operator must act on (the journal unreadable, settlement
failing, a supplier refusing the key, out of credit or failing). It prints ONE plain
sentence and exits:

- 0: the gateway answered and reports no problem;
- 1: the gateway is down, or reports a problem (the sentence says which);
- 2: the check itself is misconfigured (or ``--test`` could not send).

Alerts, optional, on a change of state only. The settings mirror the subnet watcher's
(``fugal-subnet`` ``deploy/systemd/fugal-watch.sh``), so one Telegram bot serves both:

- ``FUGAL_ALERT_KIND``: ``telegram`` (bot ``sendMessage``), ``ntfy`` (plain text POST) or
  ``discord`` (JSON webhook);
- ``FUGAL_ALERT_URL``: where to post. For Telegram it is
  ``https://api.telegram.org/bot<token>/sendMessage`` and so carries the bot token;
- ``FUGAL_ALERT_CHAT_ID``: the Telegram chat.

They are read from the environment (systemd loads them from an env file of mode 0600:
the check service unit) or from ``--env-file``, never from
arguments: anything on a command line is visible to every local user. The URL and the
chat id are never printed or logged; a failed send reports only the HTTP status or the
exception class.

The last state is kept in ``--state`` (a small JSON file): an alert goes out when the set
of problems changes (down, a new problem, or "recovered"), not on every run. When an
alert cannot be sent, the state is not advanced, so the next run tries again. With no
alert settings the check still prints its sentence and exits non-zero, for any other tool.

``--outside <base url>`` (fugal_gateway/outside.py) is the mode for the sealed gateway, which
nobody can log in to and whose loopback ``/health`` is closed: it probes from another machine,
every minute, the way a customer asks (``/health``, ``/v1/prices``, a free ``/v1/route`` pick
within a time limit, ``/attestation``, the TLS certificate), plus, when an operator token is
given (``FUGAL_OPS_TOKEN`` in the environment, or ``--ops-token-file``), the operator view
``/ops/v1/health``. A problem is announced only when two runs in a row see it
(``--confirm``), a head other than the one the production server's follower expects only after
``--head-grace-s``; the recovery is announced at once. The operator view's journal sentences
count with those probes; its other sentences are warnings, announced once when they appear
and once when they clear, never deciding up or down; ``--ignore-file`` acknowledges standing
ones. the operator runbook

``--ledger <base url>`` (fugal_gateway/ledger_late.py) is the late-ledger watch: it reads the
public mechanism-1 ledger index (``https://fugalai.com/ledger/inference/v1``) and alerts when
the newest finalized epoch is older than 1.5 epochs (``--late-after-epochs``), once per
incident, with a recovery message. ``--dry-run`` prints the alert it would send and sends
nothing and writes no state.

``--maintenance <gcp project>`` (fugal_gateway/maintenance_watch.py) is the GCP maintenance
watch for the sealed gateway's TDX VMs, which cannot live-migrate: it reads every ``gw-prod-*``
instance through ``gcloud`` (read-only; or ``--maintenance-json FILE``) and sends ONE alert per
scheduled maintenance window, with its time and the runbook, plus one when a running instance's
``onHostMaintenance`` is not TERMINATE or its ``automaticRestart`` is off. the operator runbook

Standard library only. Nothing here spends money: ``/health`` is local and free, and the
gateway's own key check (``FUGAL_GATEWAY_SUPPLIER_CHECK_S``) uses OpenRouter's free
key-information endpoint, not inference.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any

from fugal_gateway import ledger_late, maintenance_watch, outside

DEFAULT_URL = "http://127.0.0.1:8090"
TIMEOUT_S = 15.0
ALERT_ENV = ("FUGAL_ALERT_KIND", "FUGAL_ALERT_URL", "FUGAL_ALERT_CHAT_ID")
OPS_TOKEN_ENV = "FUGAL_OPS_TOKEN"
WARN_LINES = 5
FILE_ENV = (*ALERT_ENV, OPS_TOKEN_ENV)  # what ``--env-file`` may set
KINDS = ("telegram", "ntfy", "discord")
MAX_TEXT = 3900  # Telegram allows 4096 characters

# (url, body bytes, headers) -> HTTP status. Raises on a transport failure.
Post = Callable[[str, bytes, Mapping[str, str]], int]
# url -> (status, body bytes). Raises on a transport failure.
Get = Callable[[str], tuple[int, bytes]]


class CheckConfigError(ValueError):
    """The check cannot run as configured. The message never holds a secret."""


# --------------------------------------------------------------------------- verdict


def read_problems(url: str, get: Get) -> list[str]:
    """The gateway's problems, as plain sentences; ``[]`` when all is well."""
    health_url = url.rstrip("/") + "/health"
    try:
        status, body = get(health_url)
    except Exception as e:  # noqa: BLE001 - any failure to reach it is "down"
        return [f"The gateway at {url} is not answering ({type(e).__name__})."]
    if status != 200:
        return [f"The gateway at {url} answered /health with HTTP {status}."]
    try:
        doc = json.loads(body)
    except ValueError:
        return [f"The gateway at {url} answered /health with something that is not JSON."]
    if not isinstance(doc, dict):
        return [f"The gateway at {url} answered /health with something unexpected."]
    found = doc.get("problems")
    if not isinstance(found, list):
        return [
            f"The gateway at {url} did not give its operator view: run this check on the "
            "box itself, against 127.0.0.1, not through the proxy."
        ]
    out = [str(p) for p in found if p]
    if doc.get("status") not in ("ok", None) and not out:
        out.append(f"The gateway reports status {doc.get('status')!r}.")
    return out


def sentence(problems: Sequence[str]) -> str:
    """The one line printed: the first problem, and how many more there are."""
    if not problems:
        return "The gateway is up and reports no problem."
    more = len(problems) - 1
    return problems[0] + (f" (and {more} more)" if more else "")


# --------------------------------------------------------------------------- state


def load_state(path: Path | None) -> list[str] | None:
    """The problems recorded by the last run, or None when there is no record."""
    if path is None or not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        problems = doc.get("problems")
        return [str(p) for p in problems] if isinstance(problems, list) else None
    except (OSError, ValueError, AttributeError):
        return None


def load_state_doc(path: Path | None) -> dict[str, Any]:
    """The whole state file (``--outside`` keeps more than the problems), or ``{}``."""
    if path is None or not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def save_state(path: Path | None, problems: Sequence[str], **extra: Any) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    doc = {"problems": list(problems), **extra}
    tmp.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def alert_text(
    before: Sequence[str] | None,
    now: Sequence[str],
    host: str,
    *,
    subject: str | None = None,
    recovered: str = "the gateway is up and reports no problem.",
) -> str | None:
    """The alert for a change of state, or None when nothing changed.

    No record yet and no problem is not news (a fresh install). Any other change is:
    problems appearing or changing, or all of them clearing ("recovered"). ``subject``
    replaces "fugal-gateway on <host>" (the outside probe names what it watched)."""
    was = sorted(set(before or ()))
    is_ = sorted(set(now))
    if was == is_:
        return None
    who = subject or f"fugal-gateway on {host}"
    if not is_:
        if before is None:
            return None
        return f"RECOVERED: {who}: {recovered}"
    lines = [f"PROBLEM: {who}:"] + [f"- {p}" for p in is_]
    return "\n".join(lines)[:MAX_TEXT]


# --------------------------------------------------------------------------- sending


def alert_settings(env: Mapping[str, str]) -> tuple[str, str, str] | None:
    """(kind, url, chat id) when alerts are configured, None when they are not. Raises
    ``CheckConfigError`` (with no secret in it) for a half-made configuration."""
    url = (env.get("FUGAL_ALERT_URL") or "").strip()
    if not url:
        return None
    kind = (env.get("FUGAL_ALERT_KIND") or "ntfy").strip().lower()
    if kind not in KINDS:
        raise CheckConfigError(f"FUGAL_ALERT_KIND must be one of {', '.join(KINDS)}")
    if not url.startswith("https://"):
        raise CheckConfigError("FUGAL_ALERT_URL must be an https:// URL")
    chat = (env.get("FUGAL_ALERT_CHAT_ID") or "").strip()
    if kind == "telegram" and not chat:
        raise CheckConfigError("FUGAL_ALERT_KIND=telegram needs FUGAL_ALERT_CHAT_ID")
    return kind, url, chat


def build_request(kind: str, url: str, chat: str, text: str) -> tuple[str, bytes, dict[str, str]]:
    """The POST for one alert, in the same shapes as the subnet watcher sends."""
    if kind == "telegram":
        body = urllib.parse.urlencode({"chat_id": chat, "text": text[:MAX_TEXT]}).encode()
        return url, body, {"Content-Type": "application/x-www-form-urlencoded"}
    if kind == "discord":
        body = json.dumps({"content": text[:1900]}).encode()
        return url, body, {"Content-Type": "application/json"}
    title = "fugal-gateway RECOVERED" if text.startswith("RECOVERED") else "fugal-gateway"
    headers = {"Title": title, "Content-Type": "text/plain; charset=utf-8"}
    if not text.startswith("RECOVERED"):
        headers["Priority"] = "high"
    return url, text.encode(), headers


def send(settings: tuple[str, str, str], text: str, post: Post) -> str | None:
    """Send one alert. None on success, else a reason that holds no secret."""
    kind, url, chat = settings
    target, body, headers = build_request(kind, url, chat, text)
    try:
        status = post(target, body, headers)
    except Exception as e:  # noqa: BLE001 - never str(e): it can quote the URL
        return f"the {kind} alert could not be sent ({type(e).__name__})"
    if not 200 <= status < 300:
        return f"the {kind} alert was refused (HTTP {status})"
    return None


def _urllib_get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            return resp.status, resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b""


def _urllib_post(url: str, body: bytes, headers: Mapping[str, str]) -> int:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


# --------------------------------------------------------------------------- env file


def read_env_file(path: Path, env: MutableMapping[str, str]) -> None:
    """``KEY=VALUE`` lines (``#`` comments, optional quotes) into ``env``, for the alert
    variables only. The file must not be readable by group or others: it holds the bot
    token."""
    try:
        mode = path.stat().st_mode
    except OSError as e:
        raise CheckConfigError(f"cannot read the env file ({type(e).__name__})") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise CheckConfigError(
            f"{path} is readable by other users; make it mode 0600 (chmod 600 {path})"
        )
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key in FILE_ENV:
            env[key] = value


# --------------------------------------------------------------------------- main


def run(
    argv: Sequence[str] | None = None,
    env: MutableMapping[str, str] | None = None,
    *,
    get: Get = _urllib_get,
    post: Post = _urllib_post,
    out: Any = None,
    host: str | None = None,
    http: Any = None,
    cert: Any = None,
    clock: Callable[[], float] = time.time,
    runner: maintenance_watch.Runner = maintenance_watch.default_runner,
) -> int:
    out = out or sys.stdout
    env = dict(os.environ) if env is None else env
    p = argparse.ArgumentParser(
        prog="fugal-gateway check",
        description="Check a running gateway; print one sentence; exit 1 on a problem.",
    )
    p.add_argument(
        "--url", default=DEFAULT_URL, help=f"the gateway, on the box (default {DEFAULT_URL})"
    )
    p.add_argument("--state", default="", help="file holding the last state (alerts on change)")
    p.add_argument("--env-file", default="", help="file with FUGAL_ALERT_* settings (mode 0600)")
    p.add_argument("--test", action="store_true", help="send one labelled test alert and exit")
    p.add_argument(
        "--outside",
        default="",
        metavar="BASE_URL",
        help="probe a gateway from outside, as a customer does (https://api.fugalai.com); "
        "replaces --url",
    )
    p.add_argument(
        "--ops-token-file",
        default="",
        help="--outside: file with the operator token (mode 0600), to read /ops/v1/health; "
        f"or {OPS_TOKEN_ENV} in the environment",
    )
    p.add_argument(
        "--route-limit-s",
        type=float,
        default=outside.DEFAULT_ROUTE_LIMIT_S,
        help="--outside: the longest a free /v1/route pick may take (default %(default)s)",
    )
    p.add_argument(
        "--timeout-s",
        type=float,
        default=outside.DEFAULT_TIMEOUT_S,
        help="--outside: the longest any other probe may take (default %(default)s)",
    )
    p.add_argument(
        "--confirm",
        type=int,
        default=2,
        help="--outside: runs in a row that must see a problem before it is announced "
        "(default %(default)s; 1 announces at once)",
    )
    p.add_argument(
        "--ignore-file",
        default=outside.DEFAULT_IGNORE_FILE,
        help="--outside: operator-view warnings to acknowledge, one substring per line "
        "(# comments); optional (default %(default)s)",
    )
    p.add_argument(
        "--expect-head-pointer",
        default="",
        help="--outside: fugal-follow's pointer file (current.json); the served head must "
        "equal its head_sha256 (a missing file expects nothing)",
    )
    p.add_argument(
        "--head-grace-s",
        type=float,
        default=1800.0,
        help="--outside: how long the served head may differ from the pointer's "
        "(default %(default)s)",
    )
    p.add_argument(
        "--ledger",
        default="",
        metavar="BASE_URL",
        help="watch the public mechanism-1 ledger for lateness instead "
        f"({ledger_late.DEFAULT_BASE}); replaces --url and --outside",
    )
    p.add_argument(
        "--late-after-epochs",
        type=float,
        default=ledger_late.DEFAULT_LATE_AFTER_EPOCHS,
        help="--ledger: epochs (72 minutes each) the newest finalized epoch may stand "
        "before the ledger is late (default %(default)s)",
    )
    p.add_argument(
        "--unreadable-runs",
        type=int,
        default=ledger_late.DEFAULT_UNREADABLE_RUNS,
        help="--ledger: runs in a row that cannot read the ledger before that is announced "
        "(default %(default)s)",
    )
    p.add_argument(
        "--maintenance",
        default="",
        metavar="GCP_PROJECT",
        help="watch GCP maintenance of the project's gw-prod-* instances instead; replaces "
        "--url, --outside and --ledger",
    )
    p.add_argument(
        "--maintenance-json",
        default="",
        metavar="FILE",
        help="--maintenance: read the instances' describe documents (a JSON list) from FILE "
        "instead of running gcloud",
    )
    p.add_argument(
        "--gcloud",
        default="gcloud",
        help="--maintenance: the gcloud program (default %(default)s); it must hold a "
        "read-only credential (compute.instances.get and list)",
    )
    p.add_argument(
        "--instance-prefix",
        default=maintenance_watch.DEFAULT_PREFIX,
        help="--maintenance: the instances to watch (default %(default)s)",
    )
    p.add_argument(
        "--runbook",
        default=maintenance_watch.DEFAULT_RUNBOOK,
        help="--maintenance: what an alert points to (default: %(default)s)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="--ledger, --maintenance: print the alert that would be sent; send nothing, "
        "write no state",
    )
    args = p.parse_args(argv)
    host = host or socket.gethostname()
    try:
        if args.env_file:
            read_env_file(Path(args.env_file), env)
        settings = alert_settings(env)
    except CheckConfigError as e:
        print(f"Check misconfigured: {e}.", file=out)
        return 2

    if args.test:
        if settings is None:
            print(
                "Check misconfigured: no alert is configured (FUGAL_ALERT_URL is empty).", file=out
            )
            return 2
        text = (
            f"TEST from fugal-gateway check on {host}: alerts reach this chat. "
            "This is a test; nothing is wrong."
        )
        why = send(settings, text, post)
        print("Test alert sent." if why is None else f"Test alert failed: {why}.", file=out)
        return 0 if why is None else 2

    if args.ledger:
        return _run_ledger(args, settings, host, out, post, http, clock)

    if args.maintenance:
        return _run_maintenance(args, settings, host, out, post, clock, runner)

    if args.outside:
        return _run_outside(args, env, settings, host, out, post, http, cert, clock)

    problems = read_problems(args.url, get)
    print(sentence(problems), file=out)
    state = Path(args.state) if args.state else None
    before = load_state(state)
    text = alert_text(before, problems, host)
    advance = True
    if text is not None and settings is not None:
        why = send(settings, text, post)
        if why is not None:
            print(f"Alert not sent: {why}; it will be tried again on the next run.", file=out)
            advance = False
    if advance:
        try:
            save_state(state, problems)
        except OSError as e:
            print(f"Could not write the state file ({type(e).__name__}).", file=out)
    return 1 if problems else 0


def read_token_file(path: Path) -> str:
    """The operator token in ``path``. Like the env file, it must not be readable by group
    or others. The message never holds the token."""
    try:
        mode = path.stat().st_mode
    except OSError as e:
        raise CheckConfigError(f"cannot read the token file ({type(e).__name__})") from None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise CheckConfigError(
            f"{path} is readable by other users; make it mode 0600 (chmod 600 {path})"
        )
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, ValueError) as e:
        raise CheckConfigError(f"cannot read the token file ({type(e).__name__})") from None
    if not token:
        raise CheckConfigError(f"the token file {path} is empty")
    return token


def _confirm(raw: Sequence[str], recent: Any, keep: int) -> tuple[list[str], list[list[str]]]:
    """(the sentences seen by this run and the previous ``keep`` runs, the history to keep).
    A recovery needs no confirming: a sentence this run does not see is not there now."""
    history = (
        [set(map(str, r)) for r in (recent or []) if isinstance(r, list)][-keep:] if keep else []
    )
    confirmed = [p for p in raw if all(p in h for h in history)]
    return confirmed, ([*[sorted(h) for h in history], sorted(raw)])[-keep:] if keep else []


def _lines(head: str, texts: Sequence[str]) -> str:
    """``head`` and up to five sentences, each cut to 200 characters."""
    shown = [f"- {t[:200]}" for t in texts[:WARN_LINES]]
    if len(texts) > WARN_LINES:
        shown.append(f"(and {len(texts) - WARN_LINES} more)")
    return "\n".join([head, *shown])[:MAX_TEXT]


def _run_outside(
    args: argparse.Namespace,
    env: Mapping[str, str],
    settings: tuple[str, str, str] | None,
    host: str,
    out: Any,
    post: Post,
    http: Any,
    cert: Any,
    clock: Callable[[], float],
) -> int:
    """``--outside``: probe from here, confirm, announce changes of state only.

    Two kinds of finding, kept apart. PROBLEMS (the customer-facing probes and the journal
    sentences of the operator view) decide up or down: they set the exit code and alert on
    a change of state. WARNINGS (the rest of the operator view) alert once per warning,
    when it appears and when it clears; they never decide anything and never hide a
    problem. An ignore file acknowledges warnings that stand."""
    token = (env.get(OPS_TOKEN_ENV) or "").strip()
    try:
        if args.ops_token_file:
            token = read_token_file(Path(args.ops_token_file))
    except CheckConfigError as e:
        print(f"Check misconfigured: {e}.", file=out)
        return 2
    prober = outside.Prober(
        args.outside,
        http or outside.urllib_http,
        cert=cert or outside.cert_days_left,
        timeout_s=args.timeout_s,
        route_limit_s=args.route_limit_s,
        ops_token=token,
    )
    outcome = prober.run()
    raw = list(outcome.problems)

    ignore, ignore_why = outside.read_ignore(Path(args.ignore_file))
    seen_w = list(outcome.warnings) + ([ignore_why] if ignore_why else [])
    raw_w = [w for w in seen_w if not outside.is_ignored(w, ignore)]

    state = Path(args.state) if args.state else None
    doc = load_state_doc(state)
    before = doc.get("problems")
    before = [str(x) for x in before] if isinstance(before, list) else None
    if before is not None:  # states of before the split held the operator sentences too
        before = [b for b in before if not b.startswith("Operator view: ") or _is_journal(b)]
    old_w = doc.get("warnings")
    old_w = {str(k): str(v) for k, v in old_w.items()} if isinstance(old_w, dict) else None
    now = clock()

    # A head other than the follower's pointer: only after the grace, because the sealed
    # gateway follows the champion on its own timer, minutes after the production server's
    # follower lands it.
    since: float | None = None
    if args.expect_head_pointer:
        expected, why = _expected_head(Path(args.expect_head_pointer))
        if why:
            raw.append(why)
        sentence_ = outside.head_problem(expected, outcome.served_head, prober.host)
        if sentence_:
            raw_since = doc.get("head_mismatch_since")
            since = float(raw_since) if isinstance(raw_since, int | float) else now
            if now - since >= args.head_grace_s:
                raw.append(sentence_)

    # Confirmed: seen by this run and by the previous confirm-1 runs.
    keep = max(1, args.confirm) - 1
    confirmed, new_recent = _confirm(raw, doc.get("recent"), keep)
    confirmed_w, new_recent_w = _confirm(raw_w, doc.get("recent_warnings"), keep)

    line = outside.sentences(raw)
    if raw and not confirmed:
        line += " (first sighting: reported if the next run sees it too)"
    if raw_w:
        line += f" [{len(raw_w)} operator warning{'s' if len(raw_w) != 1 else ''} standing]"
    print(line, file=out)

    subject = f"{prober.host} (checked from {host})"
    text = alert_text(
        before, confirmed, host, subject=subject, recovered="all outside checks pass."
    )
    advance = True
    if text is not None and settings is not None:
        why = send(settings, text, post)
        if why is not None:
            print(f"Alert not sent: {why}; it will be tried again on the next run.", file=out)
            advance = False

    # Warnings: announce each on its first appearance and on its clearing.
    announced = old_w or {}
    ids_now = {outside.warning_id(w): w for w in confirmed_w}
    ids_all = {outside.warning_id(w) for w in seen_w}
    new = {i: t for i, t in ids_now.items() if i not in announced}
    if outcome.operator_read:
        visible = {outside.warning_id(w) for w in raw_w}
        gone = {i: t for i, t in announced.items() if i not in ids_all}
        kept = {i: t for i, t in announced.items() if i in visible}  # ignored ones drop silently
    else:  # the operator view was not read this run: nothing is known to have cleared
        gone, kept = {}, dict(announced)
    advance_w = True
    if settings is not None:
        for head, items in (
            ("NOTICE: " + subject + ": new operator warning:", list(new.values())),
            ("CLEARED: " + subject + ": operator warning gone:", list(gone.values())),
        ):
            if not items:
                continue
            why = send(settings, _lines(head, items), post)
            if why is not None:
                print(f"Alert not sent: {why}; it will be tried again on the next run.", file=out)
                advance_w = False
    new_w = {**kept, **new} if advance_w else announced
    try:
        save_state(
            state,
            confirmed if advance else (before or []),
            recent=new_recent,
            warnings=new_w,
            recent_warnings=new_recent_w,
            head_mismatch_since=since,
        )
    except OSError as e:
        print(f"Could not write the state file ({type(e).__name__}).", file=out)
    return 1 if raw else 0


def _run_ledger(
    args: argparse.Namespace,
    settings: tuple[str, str, str] | None,
    host: str,
    out: Any,
    post: Post,
    http: Any,
    clock: Callable[[], float],
) -> int:
    """``--ledger``: is the newest finalized epoch older than it should be? Alerts once when
    the ledger turns late (or unreadable) and once when it recovers."""
    if args.late_after_epochs < 0:
        print("Check misconfigured: --late-after-epochs must not be negative.", file=out)
        return 2
    late_after_s = args.late_after_epochs * ledger_late.EPOCH_S
    obs = ledger_late.read_newest(args.ledger, http or outside.urllib_http)
    state = Path(args.state) if args.state else None
    doc = load_state_doc(state)
    before = doc.get("problems")
    before = [str(x) for x in before] if isinstance(before, list) else None
    problems, mine = ledger_late.judge(
        obs,
        doc,
        clock(),
        late_after_s=late_after_s,
        unreadable_runs=args.unreadable_runs,
    )
    if problems:
        line = sentence(problems)
    elif obs.newest is None:
        line = f"The ledger could not be read ({obs.error}); not yet announced."
    else:
        line = f"The ledger is on time: the newest finalized epoch is {obs.newest_id}."
    print(line, file=out)

    base = args.ledger.rstrip("/")
    text = alert_text(
        before,
        problems,
        host,
        subject=f"mechanism-1 ledger at {base} (checked from {host})",
        recovered="the ledger is on time again.",
    )
    advance = True
    if text is not None and args.dry_run:
        print(f"DRY RUN: nothing sent. Would send:\n{text}", file=out)
    elif text is not None and settings is not None:
        why = send(settings, text, post)
        if why is not None:
            print(f"Alert not sent: {why}; it will be tried again on the next run.", file=out)
            advance = False
    if not args.dry_run:
        try:
            save_state(state, problems if advance else (before or []), **mine)
        except OSError as e:
            print(f"Could not write the state file ({type(e).__name__}).", file=out)
    return 1 if problems else 0


def _run_maintenance(
    args: argparse.Namespace,
    settings: tuple[str, str, str] | None,
    host: str,
    out: Any,
    post: Post,
    clock: Callable[[], float],
    runner: maintenance_watch.Runner,
) -> int:
    """``--maintenance``: is GCP about to restart a gw-prod-* TD? One alert per window."""
    state = Path(args.state) if args.state else None
    doc = load_state_doc(state)
    before = doc.get("problems")
    before = [str(x) for x in before] if isinstance(before, list) else None
    now = clock()
    subject = f"GCP maintenance watch for {args.maintenance} (on {host})"
    try:
        if args.maintenance_json:
            try:
                text = Path(args.maintenance_json).read_text(encoding="utf-8")
            except OSError as e:
                print(
                    f"Check misconfigured: cannot read --maintenance-json ({type(e).__name__}).",
                    file=out,
                )
                return 2
            docs = maintenance_watch.read_json_file(text)
        else:
            docs = maintenance_watch.read_gcloud(
                args.maintenance, args.instance_prefix, args.gcloud, runner
            )
    except FileNotFoundError:
        print(f"Check misconfigured: {args.gcloud} is not installed on {host}.", file=out)
        return 2
    except (maintenance_watch.WatchError, OSError, subprocess.SubprocessError) as e:
        # Unreadable: say so only after several runs in a row (one bad run says nothing).
        runs = int(doc.get("unreadable_runs") or 0) + 1
        why = str(e) if isinstance(e, maintenance_watch.WatchError) else type(e).__name__
        late = runs >= maintenance_watch.DEFAULT_UNREADABLE_RUNS
        problems = (
            [
                f"GCP maintenance cannot be read ({why}) on several runs in a row: an "
                "upcoming window would go unseen. Check the read-only credential."
            ]
            if late
            else list(before or [])
        )
        print(
            f"GCP maintenance could not be read ({why})"
            + ("." if late else "; not yet announced."),
            file=out,
        )
        text_ = alert_text(
            before, problems, host, subject=subject, recovered="GCP maintenance can be read again."
        )
        advance = True
        if text_ is not None and args.dry_run:
            print(f"DRY RUN: nothing sent. Would send:\n{text_}", file=out)
        elif text_ is not None and settings is not None:
            sent = send(settings, text_, post)
            if sent is not None:
                print(f"Alert not sent: {sent}; it will be tried again on the next run.", file=out)
                advance = False
        if not args.dry_run:
            keep = {k: v for k, v in doc.items() if k not in ("problems", "unreadable_runs")}
            try:
                save_state(
                    state,
                    problems if advance else (before or []),
                    **{**keep, "unreadable_runs": runs},
                )
            except OSError as e2:
                print(f"Could not write the state file ({type(e2).__name__}).", file=out)
        return 1 if late else 0

    res = maintenance_watch.judge(docs, args.instance_prefix, doc, now)
    print(res.line, file=out)
    announced = dict(res.announced)
    advance = True
    # One alert per window; its key is remembered only once the alert has gone out (and never
    # without alert settings, so a window seen before alerts were set up is still announced).
    for w in res.new_windows:
        text_ = maintenance_watch.window_text(w, now, args.runbook, host)
        if args.dry_run:
            print(f"DRY RUN: nothing sent. Would send:\n{text_}", file=out)
        elif settings is not None:
            sent = send(settings, text_, post)
            if sent is None:
                announced[w.key] = now
            else:
                print(f"Alert not sent: {sent}; it will be tried again on the next run.", file=out)
    # Settings that differ from the design: announced on a change, like the other checks.
    text_ = alert_text(
        before,
        res.problems,
        host,
        subject=subject,
        recovered="every running gw-prod instance has onHostMaintenance=TERMINATE and "
        "automatic restart.",
    )
    if text_ is not None and args.dry_run:
        print(f"DRY RUN: nothing sent. Would send:\n{text_}", file=out)
    elif text_ is not None and settings is not None:
        sent = send(settings, text_, post)
        if sent is not None:
            print(f"Alert not sent: {sent}; it will be tried again on the next run.", file=out)
            advance = False
    if not args.dry_run:
        try:
            save_state(
                state,
                res.problems if advance else (before or []),
                announced=announced,
                unreadable_runs=0,
            )
        except OSError as e:
            print(f"Could not write the state file ({type(e).__name__}).", file=out)
    return res.exit_code


def _is_journal(sentence_: str) -> bool:
    return any(m in sentence_ for m in outside.JOURNAL_MARKERS)


def _expected_head(path: Path) -> tuple[str | None, str | None]:
    """(the pointer's head, a problem sentence). A missing pointer expects nothing."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError) as e:
        return None, (
            f"The check cannot read the head pointer ({type(e).__name__}); fix its path or "
            "permissions, or drop --expect-head-pointer."
        )
    head = outside.head_from_pointer(text)
    if head is None:
        return None, "The head pointer holds no head_sha256: the follower's file is damaged."
    return head, None


def main() -> None:  # pragma: no cover - the console entry
    sys.exit(run())


if __name__ == "__main__":  # pragma: no cover
    main()
