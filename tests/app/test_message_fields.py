"""What a message object may carry (2026-12-05, review of a5e4f28, item 3).

Kept: role, content, name, tool_calls, tool_call_id, function_call, refusal, the thinking
history (reasoning, reasoning_content, reasoning_details) and cache_control. Refused 400
``unsupported_message_field`` when set: audio, file_ids, files, attachments (more input a
supplier would bill, uncounted), and any role but system, developer, user, assistant,
tool, function. Any other key is dropped before the call and listed in
``fugal.ignored_params`` as ``messages[].<key>``."""

from __future__ import annotations

import pytest

from . import world as W
from .test_never_purchased import starter
from .test_prompt_caching import direct


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
@pytest.mark.parametrize(
    "message, named",
    [
        ({"role": "assistant", "content": None, "audio": {"id": "audio_abc"}}, "audio"),
        ({"role": "user", "content": "b", "file_ids": ["file-1"]}, "file_ids"),
        ({"role": "user", "content": "b", "attachments": [{"file_id": "f"}]}, "attachments"),
        ({"role": "narrator", "content": "b"}, "role narrator"),
        ({"content": "b"}, "role missing"),
    ],
)
async def test_billable_fields_and_unknown_roles_are_refused(world, model, message, named):
    starter(world, 1_000_000, bought=False)
    body = {"model": model, "messages": [{"role": "user", "content": "a"}, message]}
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["code"] == "unsupported_message_field" and named in err["message"]
    assert world.openrouter.calls == world.cheaper.calls == 0 and world.rows() == []


async def test_harmless_unknown_keys_are_dropped_and_listed(world):
    starter(world, 1_000_000, bought=False)
    body = {
        "model": W.MODEL,
        "messages": [
            {"role": "developer", "content": "dev"},
            {"role": "user", "content": "a", "name": "n", "x_trace": "t"},
            # What an SDK sends back from an earlier answer: nulls and annotations.
            {
                "role": "assistant",
                "content": "hi",
                "audio": None,
                "annotations": [],
                "refusal": None,
            },
            {"role": "user", "content": "b", "reasoning": None},
        ],
    }
    r = await world.post("/v1/chat/completions", body, direct())
    assert r.status_code == 200, r.text
    sent = world.openrouter.requests[-1].json["messages"]
    assert [m["role"] for m in sent] == ["developer", "user", "assistant", "user"]
    assert all(set(m) <= {"role", "content", "name", "refusal", "reasoning"} for m in sent)
    assert sent[1]["name"] == "n"
    ignored = r.json()["fugal"]["ignored_params"]
    assert ignored == ["messages[].annotations", "messages[].audio", "messages[].x_trace"]
