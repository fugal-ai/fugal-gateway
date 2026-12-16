"""The operator view: what an operator can see of a gateway nobody can log in to.

The sealed gateway has no SSH, no debug mode and private logs (docs/SEALED_GATEWAY_DESIGN.md
5, "Logs"), and its peers are other containers, never loopback, so the loopback operator
``/health`` cannot be read either. This view replaces both, behind the operator token
(the sealed bundle's ``operator_token``, or ``FUGAL_GATEWAY_OPS_TOKEN_SHA256`` outside it):

``GET /ops/v1/health``
    The operator ``/health`` (``handlers.info.health``): router queue, suppliers, routes
    out, the journal's counts, every problem sentence.
``GET /ops/v1/logs`` and ``GET /ops/v1/logs?process=<name>&lines=<n>``
    The processes that keep a log here, and the last ``n`` (at most 2000) lines of one.
    Each process (serve, control, live) writes its own file in ``FUGAL_GATEWAY_OPS_LOG_DIR``
    (``install_log_view``; a tmpfs in the sealed box, so logs never reach a disk), at most
    2 MiB. The lines are the process's ordinary log, which never holds a request or
    response body or a key (CLAUDE.md rules 2 and 6); as a second guard every line passes
    ``Redactor`` first, which blanks each value of the sealed bundle and anything shaped
    like a bearer token or API key.
``GET /ops/v1/control``
    The control process's own ``/health`` (jobs, journal, registry), fetched from
    ``FUGAL_GATEWAY_OPS_CONTROL_URL`` inside the VM.
``GET /ops/v1/sealed``
    What the sealed parts say: the bundle's field names and which file was read (never a
    value), the baked supplier list and the egress rule, the head reload's state.
``GET /ops/v1/follow``
    The head follower loop (follow_loop.py): HOLD, a pending rollback, its last run.
``POST /ops/v1/follow/hold``, ``/ops/v1/follow/resume``, ``/ops/v1/follow/rollback``
    Set HOLD (the follower lands nothing), clear it, or ask for the follower's rollback at
    the loop's next tick. Body: optional ``{"reason": "<at most 200 characters>"}``. These
    are files in the heads directory, so nothing needs a shell.

``GET /ops/v1/miners``
    The miner registry (what ``fugal-gateway miners list`` prints, as JSON) and the state of
    the miner-supply kill switch.
``POST /ops/v1/miners/invite``, ``/uninvite`` (body ``{"hotkey": "5..."}``),
``/suspend``, ``/unsuspend`` (body ``{"target": "<hotkey or worker id>", "note": "..."}``)
    The operator's registry actions (registry/admin.py). A suspension covers the hotkey's
    workers from the control process's next snapshot (about 30 s).
``GET /ops/v1/miners/supply``, ``POST /ops/v1/miners/supply`` (body ``{"on": false,
"reason": "..."}``)
    The miner-supply kill switch (registry/supply_switch.py), emergency stop X0: off stops
    every miner route at the next request, without a restart; ``{"on": true}`` lifts it.
    Every action is logged (the action and the hotkey, never a body).
``GET /ops/v1/miners/approved``, ``POST /ops/v1/miners/approved`` (body: a signed
``fugal-relay-approved/1`` document, registry/approved_doc.py)
    The approved relay images (owner decision D7). A push is refused unless it verifies
    with the measured approval key and is newer than the list in force; the control
    process re-reads it within its ``registry-approved`` interval and suspends workers on
    an image no longer listed.

The token arrives as ``Authorization: Bearer <token>`` over TLS that ends inside the VM;
only its sha256 is held, compared in constant time. Without a token configured every path
here is the 404 an unknown path gets. More than ``FAILS_PER_MIN`` wrong tokens a minute from
one address are answered 429 without comparing. Responses are ``Cache-Control: no-store``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

log = logging.getLogger("fugal_gateway.ops")

PREFIX = "/ops/v1/"
LOG_MAX_BYTES = 1 << 20  # per file; one rotated file kept: 2 MiB per process
MAX_LINES = 2000
DEFAULT_LINES = 200
FAILS_PER_MIN = 10
MAX_TRACKED = 10_000  # addresses with recent wrong tokens kept at once
PROCESS = re.compile(r"[a-z][a-z0-9-]{0,31}")
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

# Shapes of credentials that must never be shown, whatever logged them.
_SHAPES = (
    re.compile(r"(?i)\bbearer\s+[\x21-\x7e]+"),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),  # a JWT
    re.compile(r"(?i)\b(api[_-]?key|apikey|token|secret|password)=[^\s&]+"),
)
REDACTED = "[redacted]"


class Redactor(logging.Filter):
    """Replaces each known secret value, and anything shaped like a credential, in a log
    record's message (a copy: other handlers see the record as it was)."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        super().__init__()
        self.values = sorted({v for v in values if v and len(v) >= 8}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for v in self.values:
            if v in text:
                text = text.replace(v, REDACTED)
        for shape in _SHAPES:
            text = shape.sub(REDACTED, text)
        return text

    def filter(self, record: logging.LogRecord) -> logging.LogRecord | bool:
        try:
            message = record.getMessage()
        except Exception:  # a malformed call: show its template only
            message = str(record.msg)
        out = logging.makeLogRecord(record.__dict__)
        out.msg, out.args = self.redact(message), None
        if record.exc_info:
            # A traceback can quote a value; show the exception class only.
            out.msg += f" [{record.exc_info[0].__name__ if record.exc_info[0] else 'error'}]"
            out.exc_info, out.exc_text = None, None
        return out


def install_log_view(
    log_dir: str, process: str, secrets: Iterable[str] = (), level: int = logging.INFO
) -> logging.Handler:
    """Keep this process's last log lines in ``log_dir/<process>.log`` (mode 600) for the
    operator view. Returns the handler (on the root logger)."""
    if not PROCESS.fullmatch(process):
        raise ValueError("a process name is a-z, 0-9 and -")
    path = Path(log_dir) / f"{process}.log"
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=1, encoding="utf-8", delay=False
    )
    os.chmod(path, 0o600)
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(Redactor(secrets))
    logging.getLogger().addHandler(handler)
    return handler


def processes(log_dir: str) -> list[str]:
    try:
        names = os.listdir(log_dir)
    except OSError:
        return []
    return sorted(
        n[:-4] for n in names if n.endswith(".log") and PROCESS.fullmatch(n[:-4]) is not None
    )


def tail(log_dir: str, process: str, lines: int) -> list[str] | None:
    """The last ``lines`` lines of the process's log (its rotated file first), or None
    when it keeps none here."""
    if not PROCESS.fullmatch(process):
        return None
    base = Path(log_dir) / f"{process}.log"
    if not base.is_file():
        return None
    chunks: list[str] = []
    for p in (Path(f"{base}.1"), base):
        try:
            with open(p, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - LOG_MAX_BYTES))
                chunks.append(f.read().decode("utf-8", errors="replace"))
        except OSError:
            continue
    out = "".join(chunks).splitlines()
    return out[-lines:] if lines > 0 else []


def _json(status: int, doc: Any) -> Response:
    return Response(
        json.dumps(doc, sort_keys=True, default=str),
        status_code=status,
        media_type="application/json",
        headers={"cache-control": "no-store"},
    )


class OpsView:
    """The four routes, for one serving process."""

    def __init__(
        self,
        token_sha256: str,
        *,
        log_dir: str = "",
        control_url: str = "",
        sealed_state: Callable[[], dict[str, Any]] | None = None,
        heads_dir: str = "",
        miners_dir: str = "",
        approved: tuple[str, str, str] = ("", "", ""),
        approved_rules: dict[str, Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.token_sha256 = token_sha256
        self.log_dir = log_dir
        self.control_url = control_url
        self.sealed_state = sealed_state
        self.heads_dir = heads_dir
        self.miners_dir = miners_dir
        # (runtime document path, seed path, approval public key): the signed approved
        # relay list (D7); empty public key = the list is a plain file, not pushed here.
        self.approved = approved
        # {"network", "min_issued_at"} for approved_doc (S6).
        self.approved_rules = dict(approved_rules or {})
        self._clock = clock
        self._fails: dict[str, list[float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.token_sha256)

    def _limited(self, address: str) -> bool:
        now = self._clock()
        if len(self._fails) > MAX_TRACKED:  # many addresses: forget every stale one
            self._fails = {a: ts for a, ts in self._fails.items() if ts and now - ts[-1] < 60.0}
        recent = [t for t in self._fails.get(address, []) if now - t < 60.0]
        if recent:
            self._fails[address] = recent
        else:
            self._fails.pop(address, None)
        return len(recent) >= FAILS_PER_MIN

    def authorized(self, request: Request) -> bool:
        raw = request.headers.get("authorization", "")
        scheme, _, token = raw.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        got = hashlib.sha256(token.strip().encode()).hexdigest()
        return hmac.compare_digest(got, self.token_sha256)

    async def respond(
        self, gw: Any, request: Request, path: str, address: str, not_found: Callable[[], Any]
    ) -> Response:
        if not self.enabled or not path.startswith(PREFIX):
            return not_found()
        if self._limited(address):
            return _json(429, {"error": {"message": "too many wrong tokens", "type": "rate"}})
        if not self.authorized(request):
            self._fails.setdefault(address, []).append(self._clock())
            log.warning("operator view: a request without a valid operator token was refused")
            return Response(
                json.dumps({"error": {"message": "operator token required", "type": "auth"}}),
                status_code=401,
                media_type="application/json",
                headers={"www-authenticate": "Bearer", "cache-control": "no-store"},
            )
        what = path[len(PREFIX) :]
        if request.method == "POST":
            if what.startswith("follow/"):
                return await self._follow_action(request, what[len("follow/") :], not_found)
            if what.startswith("miners/"):
                return await self._miners_action(request, what[len("miners/") :], not_found)
            return not_found()
        if what == "miners/approved":
            return self._approved_view()
        if what in ("miners", "miners/supply"):
            return self._miners_view(supply_only=what == "miners/supply")
        if what == "follow":
            if not self.heads_dir:
                return _json(404, {"error": {"message": "FUGAL_HEAD_POINTER is not set"}})
            from fugal_gateway import follow_loop

            return _json(200, follow_loop.state(self.heads_dir))
        if what == "health":
            from fugal_gateway.handlers import info

            resp = await info.health(gw, request, operator=True)
            resp.headers["cache-control"] = "no-store"
            return resp
        if what == "logs":
            return self._logs(request)
        if what == "control":
            return await self._control()
        if what == "sealed":
            return _json(200, self.sealed_state() if self.sealed_state else {})
        return not_found()

    async def _follow_action(
        self, request: Request, action: str, not_found: Callable[[], Any]
    ) -> Response:
        from fugal_gateway import follow_loop

        if action not in ("hold", "resume", "rollback"):
            return not_found()
        if not self.heads_dir:
            return _json(404, {"error": {"message": "FUGAL_HEAD_POINTER is not set"}})
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 4096:
            return _json(400, {"error": {"message": "a body of at most 4096 bytes"}})
        reason: Any = None
        if length:
            try:
                body = json.loads(await request.body())
            except ValueError:
                return _json(400, {"error": {"message": "the body must be JSON"}})
            reason = body.get("reason") if isinstance(body, dict) else None
        try:
            if action == "hold":
                done: Any = follow_loop.set_hold(self.heads_dir, reason)
            elif action == "resume":
                done = follow_loop.clear_hold(self.heads_dir)
            else:
                done = follow_loop.request_rollback(self.heads_dir, reason)
        except OSError as e:
            return _json(500, {"error": {"message": f"could not write ({type(e).__name__})"}})
        log.warning("operator view: follow %s", action)
        return _json(200, {"action": action, "result": done, **follow_loop.state(self.heads_dir)})

    async def _body(self, request: Request) -> dict[str, Any] | Response:
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 4096:
            return _json(400, {"error": {"message": "a body of at most 4096 bytes"}})
        if not length:
            return {}
        try:
            body = json.loads(await request.body())
        except ValueError:
            return _json(400, {"error": {"message": "the body must be JSON"}})
        if not isinstance(body, dict):
            return _json(400, {"error": {"message": "the body must be a JSON object"}})
        return body

    def _no_miners(self) -> Response:
        return _json(
            404, {"error": {"message": "miner supply is not configured (FUGAL_GATEWAY_MINERS_DIR)"}}
        )

    def _miners_view(self, *, supply_only: bool) -> Response:
        from fugal_gateway.registry import admin, supply_switch

        if not self.miners_dir:
            return self._no_miners()
        switch = supply_switch.state(supply_switch.off_path(self.miners_dir))
        if supply_only:
            return _json(200, switch)
        store = self._store()
        if isinstance(store, Response):
            return store
        try:
            return _json(200, {**admin.listing(store), "supply": switch})
        finally:
            store.close()

    def _approved_view(self) -> Response:
        from fugal_gateway.registry import approved_doc

        runtime, seed, pubkey = self.approved
        if not pubkey:
            return _json(
                404,
                {"error": {"message": "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY is not set"}},
            )
        if not approved_doc.present(runtime, seed):
            return _json(200, {"approved": None, "note": "no signed list pushed yet"})
        try:
            doc = approved_doc.load(runtime, seed, pubkey, **self.approved_rules)
        except approved_doc.ApprovedDocError as e:
            return _json(200, {"approved": None, "problem": str(e)})
        return _json(200, {"approved": doc.view()})

    async def _approved_push(self, request: Request) -> Response:
        from fugal_gateway.registry import approved_doc

        runtime, seed, pubkey = self.approved
        if not pubkey or not runtime:
            return _json(
                404,
                {"error": {"message": "FUGAL_GATEWAY_RELAY_APPROVED(_PUBKEY) is not set"}},
            )
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= approved_doc.MAX_DOC_BYTES:
            return _json(400, {"error": {"message": "the body is the signed document"}})
        raw = await request.body()
        try:
            doc = approved_doc.install(runtime, seed, pubkey, raw, **self.approved_rules)
        except approved_doc.ApprovedDocError as e:
            return _json(400, {"error": {"message": str(e)}})
        except OSError as e:
            return _json(500, {"error": {"message": f"could not write ({type(e).__name__})"}})
        log.warning(
            "operator view: approved relay list issued_at %d (%d entries) installed",
            doc.issued_at,
            len(doc.entries),
        )
        return _json(200, {"action": "approved", "approved": doc.view()})

    def _store(self) -> Any:
        from fugal_gateway.registry import RegistryStore

        path = os.path.join(self.miners_dir, "registry.sqlite")
        if not os.path.exists(path):
            return _json(404, {"error": {"message": "the registry database does not exist yet"}})
        try:
            return RegistryStore(path)
        except Exception as e:  # noqa: BLE001 - shown to the operator as the class only
            return _json(500, {"error": {"message": f"registry unavailable ({type(e).__name__})"}})

    async def _miners_action(
        self, request: Request, action: str, not_found: Callable[[], Any]
    ) -> Response:
        from fugal_gateway.registry import admin, supply_switch

        if action not in ("invite", "uninvite", "suspend", "unsuspend", "supply", "approved"):
            return not_found()
        if not self.miners_dir:
            return self._no_miners()
        if action == "approved":
            return await self._approved_push(request)
        body = await self._body(request)
        if isinstance(body, Response):
            return body
        if action == "supply":
            on = body.get("on")
            if not isinstance(on, bool):
                return _json(400, {"error": {"message": 'the body must say {"on": true|false}'}})
            path = supply_switch.off_path(self.miners_dir)
            try:
                done = (
                    supply_switch.switch_on(path)
                    if on
                    else supply_switch.switch_off(path, body.get("reason"))
                )
            except ValueError as e:
                return _json(400, {"error": {"message": str(e)}})
            except OSError as e:
                return _json(500, {"error": {"message": f"could not write ({type(e).__name__})"}})
            log.warning("operator view: miner supply switched %s", "ON" if on else "OFF")
            return _json(200, {"action": "supply", **done})
        store = self._store()
        if isinstance(store, Response):
            return store
        try:
            if action == "invite":
                done = admin.invite(store, body.get("hotkey"))
            elif action == "uninvite":
                done = admin.uninvite(store, body.get("hotkey"))
            else:
                done = admin.set_suspended(
                    store, body.get("target"), action == "suspend", body.get("note")
                )
        except admin.AdminError as e:
            return _json(400, {"error": {"message": str(e)}})
        except Exception as e:  # noqa: BLE001 - shown to the operator as the class only
            return _json(500, {"error": {"message": f"registry write failed ({type(e).__name__})"}})
        finally:
            store.close()
        log.warning("operator view: miners %s %s", action, done.get("hotkey"))
        return _json(200, {"action": action, **done})

    def _logs(self, request: Request) -> Response:
        if not self.log_dir:
            return _json(200, {"processes": [], "note": "FUGAL_GATEWAY_OPS_LOG_DIR is not set"})
        process = request.query_params.get("process")
        if not process:
            return _json(200, {"processes": processes(self.log_dir)})
        raw = request.query_params.get("lines", str(DEFAULT_LINES))
        n = int(raw) if raw.isdigit() else DEFAULT_LINES
        lines = tail(self.log_dir, process, min(n, MAX_LINES))
        if lines is None:
            return _json(404, {"error": {"message": "no log for that process", "type": "none"}})
        return _json(200, {"process": process, "lines": lines})

    async def _control(self) -> Response:
        if not self.control_url:
            return _json(404, {"error": {"message": "FUGAL_GATEWAY_OPS_CONTROL_URL is not set"}})
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                r = await client.get(self.control_url + "/health")
            doc = r.json()
        except Exception as e:  # noqa: BLE001 - shown to the operator as the class only
            return _json(502, {"control": None, "error": type(e).__name__})
        return _json(200, {"control": doc, "status_code": r.status_code})


__all__ = ["OpsView", "Redactor", "install_log_view", "processes", "tail"]
