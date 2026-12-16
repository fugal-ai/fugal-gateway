"""The stand-in model provider: ``tests.fakes.upstream.FakeUpstream.asgi_app()`` over TLS.

Run by ``rehearsal/run.py``. It answers ``POST .../chat/completions`` the way an
OpenAI-compatible provider does: SSE with a usage frame when ``stream`` is true, one JSON
body otherwise, echoing the requested model. Calls nothing and costs nothing.

It serves a certificate for the listed provider host (``api.openai.com``) signed by the
rehearsal's own authority, which only the relay's rehearsal mode trusts
(``fugal_subnet/inference/relay/rehearsal.py`` in the subnet repo). ``GET /_rehearsal/calls``
reports how many model calls arrived and the headers of the last one, minus their values for
credentials (the rehearsal checks that the relay injected the miner's key and stripped every
``x-fugal-*`` header, without printing the key).

``POST /_rehearsal/set`` is the rehearsal's seam for the earning checks: ``{"usage": {...}}``
makes every later answer report that usage (``null`` restores the default), and
``{"usage_delay_s": n}`` holds the usage frame back ``n`` seconds (so the rehearsal can move
the buyer's balance while a request is in flight). The relay forwards what this answers, so
a provider that over-reports is what a relay that over-reports looks like to the gateway.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.fakes.upstream import FakeUpstream  # noqa: E402

CHUNKS = ["Rehearsal ", "answer ", "from the stand-in provider."]


def build_app(up: FakeUpstream):
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    async def calls(request: Request):
        last = up.requests[-1] if up.requests else None
        headers = {}
        if last is not None:
            for k, v in last.headers.items():
                low = k.lower()
                if low == "authorization":
                    # The scheme and a fixed prefix only: enough to show which key was sent.
                    headers[low] = v[:20]
                else:
                    headers[low] = v
        return JSONResponse(
            {
                "calls": up.calls,
                "last_headers": headers,
                "last_model": (last.json or {}).get("model") if last else None,
            }
        )

    from tests.fakes.upstream import DEFAULT_USAGE

    async def set_behaviour(request: Request):
        body = await request.json()
        if "usage" in body:
            up.usage = dict(body["usage"]) if body["usage"] is not None else dict(DEFAULT_USAGE)
        if "usage_delay_s" in body:
            up.usage_delay_s = float(body["usage_delay_s"])
        return JSONResponse({"usage": up.usage, "usage_delay_s": up.usage_delay_s})

    return Starlette(
        routes=[
            Route("/_rehearsal/calls", calls, methods=["GET"]),
            Route("/_rehearsal/set", set_behaviour, methods=["POST"]),
            Mount("/", app=up.asgi_app()),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--cert", required=True)
    ap.add_argument("--key", required=True)
    args = ap.parse_args(argv)
    import uvicorn

    up = FakeUpstream(chunks=list(CHUNKS), cost_text=None)
    print(json.dumps({"listening": args.port}), flush=True)
    uvicorn.run(
        build_app(up),
        host="127.0.0.1",
        port=args.port,
        ssl_certfile=args.cert,
        ssl_keyfile=args.key,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
