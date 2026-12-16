"""An image's bytes never change a bill (review 5, D1). On every path that bills without
the supplier's usage (a stream that completes without usage, a buyer who left and no usage
came, a stream the supplier broke while the buyer was there) the estimate counts the
messages' TEXT only; an image counts 0 whatever its size (its tokens are only ever HELD, at
the maker's maximum, never billed from its bytes)."""

from __future__ import annotations

import asyncio
import base64

import pytest

from . import world as W
from .test_absorb_brake import RETAIL
from .test_exposure import bearer
from .test_prompt_caching import MARKET, caching_model, direct


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path, pricing=MARKET)
    caching_model(w, "automatic", retail=RETAIL)
    w.paid(credit_micro=50_000_000)
    yield w
    await w.aclose()


def image(nbytes: int) -> dict:
    data = base64.b64encode(b"\x89PNG" + b"\0" * nbytes).decode()
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}


async def bill(world, path: str, image_bytes: int) -> tuple[int, int]:
    world.gw.health.mark_success("openrouter:" + W.MODEL)
    up = world.openrouter
    up.send_usage, up.cost_text, up.cut_after, up.delay_s = False, None, None, 0.0
    up.chunks = ["Hello ", "there"]
    if path == "broken":
        up.cut_after = 1
    elif path == "left":
        up.chunks = ["Hello "] * 30
        up.delay_s = 0.02
    msg = [
        {"role": "user", "content": [{"type": "text", "text": "What is this?"}, image(image_bytes)]}
    ]
    req = {"model": W.MODEL, "messages": msg, "max_tokens": 50, "stream": True}
    if path == "left":
        async with world.client() as c:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    c.post("/v1/chat/completions", json=req, headers={**bearer(), **direct()}),
                    0.15,
                )
        await world.settle()
    else:
        r = await world.post("/v1/chat/completions", req, direct())
        assert r.status_code == 200
    row = world.rows()[-1]
    assert row["estimated"]
    return row["input_tokens"], row["bill_pico"]


@pytest.mark.parametrize("path", ["completed", "left", "broken"])
async def test_an_images_size_never_changes_the_bill(world, path):
    small = await bill(world, path, 1_000)
    large = await bill(world, path, 300_000)
    assert small[0] == large[0] < 50  # the 3-word question, never the image data
    if path != "left":  # (a leaver's output depends on timing; its input is checked above)
        assert small[1] == large[1]
