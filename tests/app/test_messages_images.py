"""Image blocks on /v1/messages for a NAMED model: converted to ``image_url`` parts (a
base64 source as a ``data:`` URL, a url source as its URL), carried by every wire that
takes images, and counted in the reservation. Document blocks, and an image with any
other source, are a clear 400. The router product is unchanged: its request drops them,
as on ``main`` (``test_router_golden.py`` holds its bytes)."""

from __future__ import annotations

from fugal_gateway.contracts.types import UpstreamRequest
from fugal_gateway.handlers import run as run_module
from fugal_gateway.handlers.ask import read_ask
from fugal_gateway.suppliers.carry import IMAGE_TOKENS, content_problems, image_tokens_per
from fugal_gateway.wire import outbound_anthropic as oa
from fugal_gateway.wire import outbound_gemini as og

from . import world as W

B64 = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
URL = {"type": "url", "url": "https://img.example/cat.png"}
DATA_URL = "data:image/png;base64,iVBORw0KGgo="


def _body(*sources, model=W.MODEL, extra_blocks=()):
    content = [{"type": "text", "text": "What is in these?"}]
    content += [{"type": "image", "source": s} for s in sources]
    content += list(extra_blocks)
    return {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": content}],
    }


def _named(body):
    return read_ask(body, anthropic=True).named_messages()


def test_both_sources_become_image_url_parts_in_order():
    (msg,) = _named(_body(B64, URL))
    assert msg == {
        "role": "user",
        "content": [
            {"type": "text", "text": "What is in these?"},
            {"type": "image_url", "image_url": {"url": DATA_URL}},
            {"type": "image_url", "image_url": {"url": URL["url"]}},
        ],
    }


def test_the_router_list_is_unchanged():
    ask = read_ask(_body(B64, URL), anthropic=True)
    assert ask.messages == [{"role": "user", "content": "What is in these?"}]


def test_anthropic_wire_sends_them_as_image_blocks():
    req = UpstreamRequest(model="m", messages=_named(_body(B64, URL)), max_tokens=64)
    (msg,) = oa.messages_body("m", req)["messages"]
    assert msg["content"][1:] == [
        {"type": "image", "source": B64},
        {"type": "image", "source": URL},
    ]
    assert content_problems("anthropic", req.messages) == []


def test_gemini_wire_sends_inline_and_declines_a_url():
    inline = _named(_body(B64))
    body = og.generate_body(UpstreamRequest(model="m", messages=inline, max_tokens=64))
    parts = body["contents"][0]["parts"]
    assert {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}} in parts
    assert content_problems("gemini", inline) == []
    assert content_problems("gemini", _named(_body(URL)))  # by URL: this route declines


def _capture(monkeypatch):
    seen = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


async def test_openai_wire_carries_them_and_the_reservation_counts_them(world, monkeypatch):
    world.paid()
    seen = _capture(monkeypatch)
    plain = _body()
    assert (await world.post("/v1/messages", plain)).status_code == 200
    r = await world.post("/v1/messages", _body(B64, URL))
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    assert sent[-1]["content"][1:] == [
        {"type": "image_url", "image_url": {"url": DATA_URL}},
        {"type": "image_url", "image_url": {"url": URL["url"]}},
    ]
    per = image_tokens_per(W.MODEL, None)
    assert per == IMAGE_TOKENS["openai"]
    added = seen[-1].input_estimate - seen[-2].input_estimate
    assert 2 * per <= added < 2 * per + 64
    assert seen[-1].reserved_input_tokens >= seen[-1].input_estimate


async def test_a_document_block_is_a_clear_400(world):
    world.paid()
    doc = {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
    }
    r = await world.post("/v1/messages", _body(B64, extra_blocks=[doc]))
    assert r.status_code == 400
    # Since the review of ce72337: the one allow-list for named models, its code and message.
    err = r.json()["error"]
    assert err["code"] == "unsupported_content" and "type document" in err["message"]
    assert world.openrouter.calls == 0


async def test_an_image_with_a_file_source_is_a_clear_400(world):
    world.paid()
    r = await world.post("/v1/messages", _body({"type": "file", "file_id": "file_abc"}))
    assert r.status_code == 400
    assert "base64 or url source" in r.json()["error"]["message"]
    assert world.openrouter.calls == 0


async def test_the_router_refuses_images_since_2026_12_05(world):
    world.paid()
    r = await world.post("/v1/messages", _body(B64, model="fugal/auto"))
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "router_needs_named_model"
    assert world.openrouter.calls == 0
