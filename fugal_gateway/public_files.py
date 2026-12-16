"""``GET /live/*`` and ``GET /ledger/*`` served by the gateway itself (the sealed gateway).

On the production server Caddy serves both folders as static files (docs/WEB_CONTRACT.md "Live
files" and "Ledger index"). In the sealed box the files are written inside the VM (the ``live``
loop and the control process's epoch finalizer, on the shared data volume), and the TLS front
passes everything to the gateway, so the gateway serves them, read-only
(docs/SEALED_GATEWAY_DESIGN.md 5): the production server's copy timer fetches them from
``api.fugalai.com`` into ``/srv/fugal-web/shared/``, so the site's and the validators' URLs do
not change.

- ``/live/<name>``: only ``latency.json``, ``stats.json`` and ``status.json`` from
  ``FUGAL_GATEWAY_SERVE_LIVE_DIR`` (the files ``python -m fugal_gateway.live`` writes).
- ``/ledger/<key>``: any object the finalizer published under
  ``FUGAL_GATEWAY_SERVE_LEDGER_DIR`` (its ``FUGAL_GATEWAY_LEDGER_DIR``), e.g.
  ``inference/v1/index.json`` and ``inference/v1/<epoch_id>/manifest.json``.

Each path segment is a plain name (letters, digits, ``_``, ``-``, ``.``; never empty, never
starting with a dot, so a writer's temporary ``.x.tmp`` file is never served); every segment
is opened without following a symlink, below the configured directory's own descriptor;
only a regular file is served, at most 32 MiB. A path that does not qualify, or a file that
is not there, is the same 404 an unknown path gets. ``Cache-Control: no-cache``, as Caddy
sends them today. Nothing here reads a key or a request body.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

LIVE_PREFIX = "/live/"
LEDGER_PREFIX = "/ledger/"
LIVE_FILES = frozenset({"latency.json", "stats.json", "status.json"})
MAX_FILE_BYTES = 32 << 20
MAX_DEPTH = 8
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".txt": "text/plain; charset=utf-8",
}


class NotServed(Exception):
    """Not a file this module serves: answered as the ordinary 404."""


def segments(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or len(parts) > MAX_DEPTH or not all(_SEGMENT.fullmatch(p) for p in parts):
        raise NotServed
    if any(p in (".", "..") or ".." in p for p in parts):
        raise NotServed
    return parts


def read_below(root: str, parts: list[str]) -> bytes:
    """The bytes of ``root/parts...``: every component opened relative to its parent's
    descriptor and never through a symlink; a regular file of at most ``MAX_FILE_BYTES``."""
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))
            for name in parts[:-1]:
                fds.append(
                    os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1])
                )
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fds[-1])
        except OSError:
            raise NotServed from None
        fds.append(fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            raise NotServed
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise NotServed
        return data
    finally:
        for fd in reversed(fds):
            os.close(fd)


class PublicFiles:
    """The two folders, as configured (either may be unset: its paths are then 404)."""

    def __init__(self, live_dir: str = "", ledger_dir: str = "") -> None:
        self.live_dir = live_dir
        self.ledger_dir = ledger_dir

    def target(self, path: str) -> tuple[str, list[str]] | None:
        """(root, segments) for a path this serves, or None."""
        try:
            if self.live_dir and path.startswith(LIVE_PREFIX):
                name = path[len(LIVE_PREFIX) :]
                if name not in LIVE_FILES:
                    return None
                return self.live_dir, [name]
            if self.ledger_dir and path.startswith(LEDGER_PREFIX):
                return self.ledger_dir, segments(path[len(LEDGER_PREFIX) :])
        except NotServed:
            return None
        return None

    async def respond(self, request: Request, path: str, not_found: Any) -> Response:
        t = self.target(path)
        if t is None:
            return not_found()
        try:
            data = await asyncio.to_thread(read_below, *t)
        except NotServed:
            return not_found()
        name = t[1][-1]
        ext = os.path.splitext(name)[1].lower()
        headers = {"cache-control": "no-cache", "x-content-type-options": "nosniff"}
        body = b"" if request.method == "HEAD" else data
        resp = Response(
            body, media_type=_TYPES.get(ext, "application/octet-stream"), headers=headers
        )
        if request.method == "HEAD":
            resp.headers["content-length"] = str(len(data))
        return resp


__all__ = ["LIVE_FILES", "PublicFiles", "read_below", "segments"]
