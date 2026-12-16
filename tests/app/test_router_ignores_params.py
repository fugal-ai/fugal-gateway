"""On the router product no buyer PARAMETER that was a 200 before becomes a 400 (review of
PR #13). Every buyer parameter is ignored exactly as before (``main`` read none of them on
either endpoint) and is listed in ``fugal.ignored_params``. Image and document blocks are
not parameters: since 2026-12-05 they are refused (test_router_media.py). Each shape gets
``main``'s status (200) and answer shape (the fixture), plus that one additive key."""

from __future__ import annotations

import copy

import pytest

from tests.shape import assert_same_shape, load_fixture

from . import world as W

SHAPES = [
    {"n": 2},
    {"logprobs": True},
    {"top_logprobs": 0},
    {"top_logprobs": 5},
    {"stop": ""},
    {"stop": []},
    {"stop": ["a", "b", "c", "d", "e"]},
    {"stop": [1, 2]},
    {"top_p": 3},
    {"presence_penalty": 9},
    {"frequency_penalty": -9},
    {"top_k": 0},
    {"top_k": -3},
    {"seed": 1.5},
    {"response_format": {"type": "yaml"}},
    {"parallel_tool_calls": "yes"},
]
MESSAGES_SHAPES = [
    {"stop_sequences": ["a", "b", "c", "d", "e"]},
    {"top_k": -1},
    {"top_p": 2},
]


def _strip(body):
    out = copy.deepcopy(body)
    out["fugal"].pop("ignored_params", None)
    return out


@pytest.mark.parametrize("extra", SHAPES)
async def test_chat_router_answers_as_before(world, extra):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(**extra))
    assert r.status_code == 200, r.text
    assert_same_shape(_strip(r.json()), load_fixture("chat_nonstream"), "chat")
    assert r.json()["fugal"]["ignored_params"] == sorted(extra)


@pytest.mark.parametrize("extra", MESSAGES_SHAPES)
async def test_messages_router_answers_as_before(world, extra):
    world.paid()
    body = W.messages()
    if extra.pop("image", False):
        body["messages"][0]["content"].append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
            }
        )
    if extra.pop("document", False):
        body["messages"][0]["content"].append(
            {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
            }
        )
    body.update(extra)
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200, r.text
    assert_same_shape(_strip(r.json()), load_fixture("messages_nonstream"), "messages")


@pytest.mark.parametrize(
    ("extra", "status"),
    [
        ({"stop": ""}, 200),  # empty: unset
        ({"stop": []}, 200),
        ({"top_logprobs": 0}, 200),
        ({"logprobs": False}, 200),
        ({"top_k": 0}, 200),
        ({"stop": ["a", "b", "c", "d", "e"]}, 200),  # the serving route's limit decides
        ({"n": 2}, 400),
        ({"logprobs": True}, 400),
        ({"stop": [1]}, 400),
        ({"top_p": 3}, 400),
    ],
)
async def test_a_named_model_validates_no_more_strictly_than_the_apis(world, extra, status):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, **extra))
    assert r.status_code == status, r.text
