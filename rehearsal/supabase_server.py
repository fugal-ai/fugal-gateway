"""A Supabase stand-in served over HTTP: ``tests.fakes.supabase.FakeSupabase`` behind uvicorn.

Run by ``rehearsal/run.py``; not for any real deployment. The gateway's two processes reach
it at ``FUGAL_SUPABASE_URL=http://127.0.0.1:<port>`` exactly as they reach Supabase: every
request goes through ``FakeSupabase.handler``, which checks the same keys and answers the
same shapes the unit tests use.

The rehearsal drives it through ``/_rehearsal/...`` (a path Supabase does not have):

    POST /_rehearsal/user        {"token", "user_id", "credit_micro", "requests_today"}
    GET  /_rehearsal/state       settlements (ref -> user, cost, bill, tier) and balances

The keys are the fake's fixed test strings (``ANON_KEY``, ``SERVICE_KEY``): not secrets.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.fakes.supabase import FakeSupabase  # noqa: E402


def build_app(sb: FakeSupabase):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    async def admin_user(request: Request) -> Response:
        body = await request.json()
        sb.add_user(body["token"], body["user_id"])
        sb.set_credit(body["user_id"], int(body.get("credit_micro", 0)))
        sb.set_usage(body["user_id"], int(body.get("requests_today", 0)), 0)
        return JSONResponse({"ok": True})

    async def admin_state(request: Request) -> Response:
        return JSONResponse(
            {
                "settlements": {
                    ref: dataclasses.asdict(s) for ref, s in sorted(sb.settlements.items())
                },
                "credit": dict(sb.credit),
                "calls": len(sb.calls),
            }
        )

    async def proxy(request: Request) -> Response:
        raw = await request.body()
        url = str(request.url)
        req = httpx.Request(request.method, url, headers=request.headers.raw, content=raw)
        resp = sb.handler(req)
        headers = {
            k: v
            for k, v in resp.headers.items()
            if k.lower() not in ("content-length", "transfer-encoding")
        }
        return Response(resp.content, status_code=resp.status_code, headers=headers)

    methods = ["GET", "POST", "PATCH", "DELETE"]
    return Starlette(
        routes=[
            Route("/_rehearsal/user", admin_user, methods=["POST"]),
            Route("/_rehearsal/state", admin_state, methods=["GET"]),
            Route("/{path:path}", proxy, methods=methods),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args(argv)
    import uvicorn

    sb = FakeSupabase(base_url=f"http://127.0.0.1:{args.port}")
    print(json.dumps({"listening": args.port}), flush=True)
    uvicorn.run(build_app(sb), host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
