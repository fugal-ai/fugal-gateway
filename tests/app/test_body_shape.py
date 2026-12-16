"""Security review 2026-12-16: an answer body's shape is bounded before anything walks it,
and JSON nested too deep is a 400, not a 500."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from fugal_gateway.handlers.ask import (
    CODE_BODY_TOO_COMPLEX,
    MAX_BODY_MESSAGES,
    MAX_BODY_PARTS,
    MAX_BODY_TOOLS,
    AskError,
    check_body_shape,
)

from . import world as W


def msgs(n: int) -> list[dict]:
    return [{"role": "user", "content": "a"}] * n


def test_a_body_within_the_caps_passes():
    check_body_shape({"messages": msgs(MAX_BODY_MESSAGES)})
    check_body_shape({"input": msgs(10)})
    check_body_shape({"messages": [{"role": "user", "content": [{"type": "text"}] * 100}]})


@pytest.mark.parametrize(
    "body",
    [
        {"messages": msgs(MAX_BODY_MESSAGES + 1)},
        {"input": msgs(MAX_BODY_MESSAGES + 1)},  # the Responses API
        {"messages": [{"role": "user", "content": [{"type": "text"}] * (MAX_BODY_PARTS + 1)}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "content": [{"type": "text"}] * 15_000}]
                    * 2,
                }
            ]
        },
        {"messages": msgs(1), "system": [{"type": "text"}] * (MAX_BODY_PARTS + 1)},
        {"messages": msgs(1), "tools": [{"type": "function"}] * (MAX_BODY_TOOLS + 1)},
    ],
)
def test_a_body_past_a_cap_is_refused(body):
    with pytest.raises(AskError) as e:
        check_body_shape(body)
    assert (e.value.status, e.value.code) == (400, CODE_BODY_TOO_COMPLEX)


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


async def test_a_huge_many_message_body_is_refused_without_holding_the_loop(world):
    world.paid()
    one = '{"role":"user","content":"a"}'
    n = 400_000  # about 12 MiB, under the 16 MiB body limit
    head = '{"model":' + json.dumps(W.MODEL) + ',"messages":['
    raw = (head + ",".join([one] * n) + "]}").encode()
    lags: list[float] = []
    stop = False

    async def ticker():
        while not stop:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append(time.perf_counter() - t - 0.01)

    tick = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    async with world.client(timeout=120) as c:
        r = await c.post(
            "/v1/chat/completions",
            content=raw,
            headers={"authorization": "Bearer " + W.TOKEN, "content-type": "application/json"},
        )
    stop = True
    await tick
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == CODE_BODY_TOO_COMPLEX
    # json.loads of the body still runs on the loop (well under a second); read_ask's
    # multi-second passes no longer do.
    assert max(lags) < 1.5, max(lags)


async def test_json_nested_too_deep_is_400_not_500(world):
    async with world.client() as c:
        r = await c.post(
            "/v1/route", content=b"[" * 200_000, headers={"content-type": "application/json"}
        )
    assert r.status_code == 400, r.text
