"""The carryover endpoints, on the attest service's provisioning port (8444, firewalled to
the operator). Every one needs ``Authorization: Bearer <operator token>`` (the pushed
bundle's ``operator_token``), so a TD answers none of them before its secrets are pushed.

=========================  ==================================================================
``GET  /carryover/status``   state, writers parked, peers list, lineage (no secret)
``PUT  /carryover/peers``    install the signed peers list (body: the signed document)
``POST /carryover/fence``    source: stop serve and control (they drain and park)
``POST /carryover/unfence``  source: undo a fence before any export
``POST /carryover/export``   source: body ``{"answer": <target's attest answer>,
                             "supersede": false}``; answers the sealed envelope (bytes)
``POST /carryover/attest``   target: body ``{"nonce": <32 bytes hex>}``; a quote over its key
``POST /carryover/import``   target: body = the sealed envelope (bytes, streamed to disk)
``POST /carryover/fresh``    target: ``{"first_epoch": <int or null>}``; start with no import
``POST /carryover/ledger-seed``  target: body = tar of the old TD's published epochs
``POST /carryover/reclaim``  source: ``{"confirm": "the successor never served"}``
=========================  ==================================================================
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from . import handoff

log = logging.getLogger("fugal_gateway.carryover")

MAX_JSON = 4 << 20


def _authorized(request: Request, token_sha256: Callable[[], str | None]) -> bool:
    want = token_sha256()
    got = request.headers.get("authorization", "")
    if not want or not got.startswith("Bearer "):
        return False
    have = hashlib.sha256(got[len("Bearer ") :].strip().encode()).hexdigest()
    return hmac.compare_digest(have, want)


async def _body(request: Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise handoff.CarryoverError(f"the body is larger than {limit} bytes", 413)
    return bytes(data)


async def _json(request: Request) -> Any:
    try:
        return json.loads(await _body(request, MAX_JSON) or b"{}")
    except ValueError:
        raise handoff.CarryoverError("the body is not JSON", 400) from None


async def _to_file(request: Request, path: str, limit: int) -> None:
    size = 0
    with open(path, "wb") as f:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise handoff.CarryoverError(f"the body is larger than {limit} bytes", 413)
            f.write(chunk)
        f.flush()
        os.fsync(f.fileno())


def carryover_routes(c: handoff.Carryover, token_sha256: Callable[[], str | None]) -> list[Route]:
    def guarded(fn):
        async def endpoint(request: Request):
            if not _authorized(request, token_sha256):
                return JSONResponse(
                    {"error": "operator token required (push the secrets first)"},
                    status_code=401,
                    headers={"www-authenticate": "Bearer"},
                )
            try:
                return await fn(request)
            except handoff.CarryoverError as e:
                log.warning("carryover: refused: %s", e)
                return JSONResponse({"error": str(e)}, status_code=e.status)

        return endpoint

    async def status(request: Request):
        return JSONResponse(
            await asyncio.to_thread(c.status), headers={"cache-control": "no-store"}
        )

    async def put_peers(request: Request):
        raw = await _body(request, 64 << 10)
        return JSONResponse(await asyncio.to_thread(c.install_peers, raw))

    async def fence(request: Request):
        return JSONResponse(await asyncio.to_thread(c.fence))

    async def unfence(request: Request):
        return JSONResponse(await asyncio.to_thread(c.unfence))

    async def reclaim(request: Request):
        body = await _json(request)
        confirm = body.get("confirm", "") if isinstance(body, dict) else ""
        return JSONResponse(await asyncio.to_thread(c.reclaim, str(confirm)))

    async def attest(request: Request):
        body = await _json(request)
        nonce = body.get("nonce") if isinstance(body, dict) else None
        return JSONResponse(await asyncio.to_thread(c.attest, nonce))

    async def export(request: Request):
        body = await _json(request)
        if not isinstance(body, dict):
            raise handoff.CarryoverError("the body is an object", 400)
        path, record = await asyncio.to_thread(
            c.export, body.get("answer"), supersede=body.get("supersede") is True
        )
        return FileResponse(
            str(path),
            media_type="application/octet-stream",
            headers={
                "x-fugal-carryover-files": str(record["files"]),
                "cache-control": "no-store",
            },
        )

    async def import_(request: Request):
        path = c.dir / f"incoming-{secrets.token_hex(4)}.sealed"
        try:
            await _to_file(request, str(path), handoff.MAX_ARCHIVE_BYTES + (64 << 20))
            return JSONResponse(await asyncio.to_thread(c.import_file, path))
        finally:
            path.unlink(missing_ok=True)

    async def fresh(request: Request):
        body = await _json(request)
        first = body.get("first_epoch") if isinstance(body, dict) else None
        return JSONResponse(await asyncio.to_thread(c.fresh, first))

    async def ledger_seed(request: Request):
        path = c.dir / f"seed-{secrets.token_hex(4)}.tar"
        try:
            await _to_file(request, str(path), 2 << 30)
            return JSONResponse(await asyncio.to_thread(c.seed_ledger, path))
        finally:
            path.unlink(missing_ok=True)

    return [
        Route("/carryover/status", guarded(status), methods=["GET"]),
        Route("/carryover/peers", guarded(put_peers), methods=["PUT"]),
        Route("/carryover/fence", guarded(fence), methods=["POST"]),
        Route("/carryover/unfence", guarded(unfence), methods=["POST"]),
        Route("/carryover/reclaim", guarded(reclaim), methods=["POST"]),
        Route("/carryover/attest", guarded(attest), methods=["POST"]),
        Route("/carryover/export", guarded(export), methods=["POST"]),
        Route("/carryover/import", guarded(import_), methods=["POST"]),
        Route("/carryover/fresh", guarded(fresh), methods=["POST"]),
        Route("/carryover/ledger-seed", guarded(ledger_seed), methods=["POST"]),
    ]
