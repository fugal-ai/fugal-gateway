"""A plain OpenRouter route sends the product's official row as ``provider.max_price``, and
OpenRouter's refusal (404: no endpoint at or under it) is a supplier refusal: nothing
billed, the hold and every slot released, the next route tried or a clean 503 (review 8,
finding 2). The fake upstreams only; nothing reaches a network."""

from __future__ import annotations

import pytest

from . import world as W

NAMED = {"model": W.MODEL, "messages": [{"role": "user", "content": W.PROMPT}]}
DIRECT = {}
# The world's official row for the model: $1.25 / $10 per million.
LIMIT = {"prompt": 1.25, "completion": 10}


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    w.paid()
    yield w
    await w.aclose()


def released(world) -> None:
    assert world.gw.admission.in_flight == 0
    assert world.gw.exposure.running(W.USER) == 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_every_plain_openrouter_call_carries_the_official_price_as_its_limit(world, stream):
    r = await world.post("/v1/chat/completions", {**NAMED, "stream": stream}, DIRECT)
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["provider"]
    assert sent == {"ignore": ["chutes", "venice"], "max_price": LIMIT}


@pytest.mark.parametrize("stream", [False, True])
async def test_no_host_at_the_price_is_a_clean_503_with_nothing_billed(world, stream):
    world.openrouter.statuses = [404]
    balance = world.sb.balance(W.USER)
    r = await world.post("/v1/chat/completions", {**NAMED, "stream": stream}, DIRECT)
    if stream:
        assert "not available" in r.text  # before any byte: the masked error
    else:
        assert r.status_code == 503, r.text
        assert r.json()["error"]["message"] == "The model provider is not available at the moment"
    assert len(world.openrouter.requests) == 1
    assert world.settlements() == {} and world.sb.balance(W.USER) == balance
    row = world.rows()[-1]
    assert row["route_id"] == f"openrouter:{W.MODEL}" and row["state"] == "abandoned"
    assert world.gw.health.healthy(f"openrouter:{W.MODEL}")  # a refusal marks nothing
    released(world)
    sup = world.gw.suppliers["openrouter"]
    assert sup.price_refusals == {f"openrouter:{W.MODEL}": 1}


async def test_a_refusal_falls_through_to_the_next_route(world, monkeypatch):
    """Best price with the plain OpenRouter route first: OpenRouter refuses, the reseller
    route serves, and only that one is billed."""
    sel = world.gw.selector
    real = sel.select

    def openrouter_first(inp):
        return sorted(real(inp), key=lambda r: r.supplier_id != "openrouter")

    monkeypatch.setattr(sel, "select", openrouter_first)
    world.openrouter.statuses = [404]
    r = await world.post("/v1/chat/completions", NAMED, {"x-test-all-suppliers": "1"})
    assert r.status_code == 200, r.text
    assert len(world.openrouter.requests) == 1 and world.cheaper.calls == 1
    rows = world.rows()
    assert [x["route_id"] for x in rows[-2:]] == [f"openrouter:{W.MODEL}", f"cheaper:{W.MODEL}"]
    assert rows[-2]["state"] == "abandoned"
    assert len(world.settlements()) == 1  # the serving route only, once
    released(world)
