"""One fixed set of answer requests against a gateway with every credit feature off (the
default, and production today) and a miner route present, printed as JSON with what
differs between runs removed. Run as a script by ``tests/app/test_defaults_unchanged.py``
twice: once with this build's ``fugal_gateway`` and once with the build before the
tokenomics v8 serving code (``git archive`` of that commit put first on ``sys.path``), so
the two outputs prove the behaviour is unchanged. Imports only what both builds have.

Usage: ``python defaults_scenario.py <scratch dir>`` (the tree whose ``fugal_gateway`` to
use goes first on PYTHONPATH; the tests tree must follow it)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import sys

VOLATILE = {"id", "request_id", "journal_id", "created", "created_at", "route_ref", "updated_at"}
ROW_FIELDS = (
    "state",
    "pay_tier",
    "route_id",
    "supplier_class",
    "input_tokens",
    "output_tokens",
    "cost_micro",
    "bill_micro",
    "collected_micro",
    "miner_earn_pico",
)
DOLLAR = 1_000_000
JUST_BEFORE_MIDNIGHT = 1_766_188_799.0  # inside the new build's midnight window


def _stable(value):
    if isinstance(value, dict):
        return {
            k: _stable(v) for k, v in value.items() if k not in VOLATILE and not k.endswith("_ms")
        }
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def _shown(r):
    from fugal_gateway.wire.sse import parse_frames

    if r.headers.get("content-type", "").startswith("text/event-stream"):
        frames = [d for _e, d in parse_frames(r.content)]
        return _stable([d if d == "[DONE]" else json.loads(d) for d in frames])
    return _stable(r.json())


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "fugal_gateway.request":
            self.lines.append(json.loads(record.getMessage().split(" ", 1)[1]))


async def scenario(tmp: pathlib.Path) -> dict:
    from fugal_gateway.handlers import run as run_module
    from tests.app import world as W
    from tests.fakes.miners import FakeMinerSupplier, miner_answering

    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    run_module.Run.start = start
    out, worlds = [], []
    try:
        more = {"w1": FakeMinerSupplier("w1", miner_answering(), product_id=W.MODEL)}
        w = W.build_world(tmp / "a", more_suppliers=more)
        worlds.append(w)
        w.gw.wall_clock = lambda: JUST_BEFORE_MIDNIGHT
        w.sb.set_allowance(W.USER, DOLLAR)  # ignored: the feature is off
        named = {"model": W.MODEL, "max_tokens": 100}
        out.append(await w.post("/v1/chat/completions", W.chat()))  # free (the router)
        out.append(await w.post("/v1/chat/completions", W.chat(**named)))  # no credit: 402
        w.paid(credit_micro=5 * DOLLAR)
        w.paid(W.KEY_USER, credit_micro=5 * DOLLAR)
        key = {"authorization": "Bearer " + W.API_KEY}
        for body in (W.chat(), W.chat(**named), W.chat(model=W.OTHER_MODEL, max_tokens=50)):
            out.append(await w.post("/v1/chat/completions", body))
            out.append(await w.post("/v1/chat/completions", body, headers=key))
        out.append(await w.post("/v1/messages", W.messages(model=W.MODEL)))
        out.append(await w.post("/v1/chat/completions", W.chat(**named, stream=True)))
        out.append(await w.post("/v1/chat/completions", W.chat(stream=True)))
        body = {"model": W.MODEL, "input": W.PROMPT, "max_output_tokens": 100}
        out.append(await w.post("/v1/responses", body))
        out.append(await w.get("/v1/prices"))
        # A never-bought account (starter credit only) naming the miner's model.
        w.sb.purchased = {W.KEY_USER}
        w.sb.set_credit(W.USER, DOLLAR)
        out.append(await w.post("/v1/chat/completions", W.chat(**named)))
        w.sb.purchased = None
        # No free room: the free-to-paid conversion in ``admit``.
        w2 = W.build_world(tmp / "b", more_suppliers=more)
        worlds.append(w2)
        w2.gw.wall_clock = lambda: JUST_BEFORE_MIDNIGHT
        w2.sb.set_usage("00000000-0000-4000-8000-0000000000ff", 1, 50 * DOLLAR - 1)
        w2.sb.set_credit(W.USER, 5 * DOLLAR)
        w2.sb.set_allowance(W.USER, DOLLAR)
        out.append(await w2.post("/v1/chat/completions", W.chat()))
        responses = [
            (
                r.status_code,
                {k: v for k, v in r.headers.items() if k.startswith("x-fugal")},
                _shown(r),
            )
            for r in out
        ]
        planned = [
            (p.pay_tier.value, [x.route_id for x in p.routes], p.max_tokens, p.hold.reserved_pico)
            for p in seen
        ]
        rows = [[row[f] for f in ROW_FIELDS] for x in worlds for row in x.rows()]
        return {
            "responses": responses,
            "planned": planned,
            "rows": rows,
            "balances": [
                w.sb.balance(W.USER),
                w.sb.balance(W.KEY_USER),
                w.sb.stake_remaining(W.USER),
                w2.sb.balance(W.USER),
            ],
        }
    finally:
        run_module.Run.start = original
        for x in worlds:
            await x.aclose()


def main() -> None:
    tmp = pathlib.Path(sys.argv[1])
    for sub in ("a", "b"):
        (tmp / sub).mkdir(parents=True, exist_ok=True)
    os.environ.update(
        OPENROUTER_API_KEY="sk-or-test", CHEAPER_API_KEY="rs-test", HOST_API_KEY="rs-test"
    )
    os.environ.pop("FUGAL_API_KEY", None)
    lines = Lines()
    logging.getLogger().addHandler(lines)
    logging.getLogger().setLevel(logging.DEBUG)
    result = asyncio.run(scenario(tmp))
    result["log_fields"] = [sorted(x) for x in lines.lines]
    result["log_values"] = [
        {k: x.get(k) for k in ("outcome", "status", "pay_tier", "route", "supplier", "policy")}
        for x in lines.lines
    ]
    import fugal_gateway

    print(json.dumps({"module": fugal_gateway.__file__, "result": result}, default=str))


if __name__ == "__main__":
    main()
