"""The router refuses content it cannot pass on (owner decision 2026-12-05).

``fugal/auto`` reads text and its pick is sent the text it read. A router request carrying
an image, audio, file or document part (chat) or an image or document block (messages),
with or without tools, including inside a tool result, is refused 400
``invalid_request_error`` with ``error.code: "router_needs_named_model"`` before the pick,
before anything is reserved or called; nothing is billed. Until then such content was
dropped silently (or, on chat with tools, forwarded to the pick verbatim). A named model
that accepts images still gets them."""

from __future__ import annotations

import json

import pytest

from fugal_gateway.handlers.ask import router_media
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .router_golden import A_TOOL, CHAT_MEDIA_CASES, MESSAGES_MEDIA_CASES, PNG, TOOL

ERR = load_fixture("error_router_needs_named_model")
MESSAGE = "fugal/auto answers text only: name a model from GET /v1/models that accepts images"
IMAGE_PART = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}
IMAGE_BLOCK = {
    "type": "image",
    "source": {"type": "base64", "media_type": "image/png", "data": PNG},
}

CHAT_MORE = {
    "with_tools": W.chat(
        tools=[TOOL],
        messages=[{"role": "user", "content": [{"type": "text", "text": W.PROMPT}, IMAGE_PART]}],
    ),
    "in_a_tool_result": W.chat(
        tools=[TOOL],
        messages=[
            {"role": "user", "content": W.PROMPT},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_time", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": [IMAGE_PART]},
        ],
    ),
    "audio": W.chat(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": W.PROMPT},
                    {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
                ],
            }
        ]
    ),
    "file": W.chat(
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": W.PROMPT},
                    {"type": "file", "file": {"file_id": "file-abc"}},
                ],
            }
        ]
    ),
}
MESSAGES_MORE = {
    "with_tools": {
        **W.messages(tools=[A_TOOL]),
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": W.PROMPT}, IMAGE_BLOCK]}
        ],
    },
    "in_a_tool_result": {
        **W.messages(tools=[A_TOOL]),
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": W.PROMPT}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}}],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": [IMAGE_BLOCK]}
                ],
            },
        ],
    },
}
# In a tool result, the router's view holds a placeholder instead (review of 2dae554):
# served, below. Everything else here is in the final user turn: refused.
IN_TOOL_RESULT = {
    "/v1/chat/completions": CHAT_MORE.pop("in_a_tool_result"),
    "/v1/messages": MESSAGES_MORE.pop("in_a_tool_result"),
}
CASES = [
    ("/v1/chat/completions", name, body) for name, body in {**CHAT_MEDIA_CASES, **CHAT_MORE}.items()
] + [
    ("/v1/messages", name, body) for name, body in {**MESSAGES_MEDIA_CASES, **MESSAGES_MORE}.items()
]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path, name, body", CASES, ids=[f"{p} {n}" for p, n, _ in CASES])
async def test_router_media_is_refused_before_anything_happens(world, path, name, body, stream):
    world.paid()
    for model in ("fugal/auto", None):
        sent = json.loads(json.dumps(body))
        sent["stream"] = stream
        if model is None:
            sent.pop("model", None)
        r = await world.post(path, sent)
        assert r.status_code == 400, r.text
        assert_same_shape(r.json(), ERR, "400")
        err = r.json()["error"]
        assert (err["type"], err["code"], err["message"]) == (
            "invalid_request_error",
            "router_needs_named_model",
            MESSAGE,
        )
        assert r.headers["x-fugal-error-code"] == "router_needs_named_model"
    # Not picked, not reserved, not called, not billed; every hold given back.
    assert world.picker.calls == [] and world.openrouter.calls == 0
    assert world.rows() == [] and world.sb.settlements == {}
    assert world.gw.exposure.running(W.USER) == 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0


async def test_a_named_model_still_gets_its_images(world):
    world.paid()
    body = W.chat(
        model=W.MODEL,
        messages=[{"role": "user", "content": [{"type": "text", "text": W.PROMPT}, IMAGE_PART]}],
    )
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json
    assert any(
        isinstance(m.get("content"), list)
        and any(p.get("type") == "image_url" for p in m["content"])
        for m in sent["messages"]
    )


async def test_settings_the_pick_does_not_take_are_still_listed_not_refused(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(temperature=0.2, stop=["x"]))
    assert r.status_code == 200
    assert {"temperature", "stop"} <= set(r.json()["fugal"]["ignored_params"])


def test_what_counts_as_media():
    assert not router_media(None) and not router_media("text")
    assert not router_media([{"role": "user", "content": "hi"}])
    assert not router_media([{"role": "user", "content": [{"type": "text", "text": "hi"}]}])
    assert router_media([{"role": "user", "content": [IMAGE_BLOCK]}])
    nested = {"type": "tool_result", "content": [{"type": "document", "source": {}}]}
    assert router_media([{"role": "user", "content": [nested]}])


# Review of b7b439c, finding E: a whitelist, not a list of refused media. Any part or block
# type the router cannot read as text (video, a type this gateway does not know, a part
# without a type) is refused the same way; text, tool calls and results carrying text, and
# an assistant's own thinking history are not.
UNKNOWN_PARTS = [
    {"type": "video_url", "video_url": {"url": "https://example.test/a.mp4"}},
    {"type": "input_video", "video": "AAAA"},
    {"type": "some_future_part", "data": "x"},
    {"text": "a part with no type"},
]


@pytest.mark.parametrize("part", UNKNOWN_PARTS, ids=lambda p: str(p.get("type")))
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_an_unknown_or_video_part_is_refused_on_the_router(world, path, part):
    world.paid()
    body = W.chat() if path == "/v1/chat/completions" else W.messages()
    body["messages"] = [{"role": "user", "content": [{"type": "text", "text": W.PROMPT}, part]}]
    r = await world.post(path, body)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "router_needs_named_model"
    assert world.picker.calls == [] and world.openrouter.calls == 0
    assert world.gw.exposure.running(W.USER) == 0


def test_the_whitelist():
    text = {"type": "text", "text": "hi"}
    thinking = {"type": "thinking", "thinking": "...", "signature": "s"}
    call = {"type": "tool_use", "id": "t1", "name": "f", "input": {}}
    result_text = {"type": "tool_result", "tool_use_id": "t1", "content": [text]}
    result_str = {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}
    convo = [
        {"role": "user", "content": [text]},
        {"role": "assistant", "content": [thinking, {"type": "redacted_thinking"}, text, call]},
        {"role": "user", "content": [result_text, result_str]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "x"}]},
        {"role": "assistant", "content": [{"type": "refusal", "refusal": "no"}]},
    ]
    assert not router_media(convo)
    for part in UNKNOWN_PARTS:
        assert router_media([{"role": "user", "content": [part]}]), part
        inside = {"type": "tool_result", "tool_use_id": "t1", "content": [part]}
        assert router_media([{"role": "user", "content": [inside]}]), part
    assert router_media([{"role": "user", "content": ["fine", 7]}])  # not a part at all


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", sorted(IN_TOOL_RESULT))
async def test_an_image_in_a_tool_result_becomes_a_placeholder_on_the_router(world, path, stream):
    world.paid()
    sent = {**json.loads(json.dumps(IN_TOOL_RESULT[path])), "stream": stream}
    r = await world.post(path, sent)
    assert r.status_code == 200 and "router_needs_named_model" not in r.text, r.text
    upstream = json.dumps(world.openrouter.requests[-1].json["messages"])
    assert PNG not in upstream
    if path == "/v1/chat/completions":
        assert "fugal/auto reads text only" in upstream
    # The head read the buyer's own latest text, never the placeholder.
    assert world.picker.calls and "reads text only" not in json.dumps(world.picker.calls[-1])
    if not stream:
        assert "image_url in tool_result" in r.json()["fugal"]["ignored_params"] or (
            "image in tool_result" in r.json()["fugal"]["ignored_params"]
        )
