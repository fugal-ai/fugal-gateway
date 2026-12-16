"""The router product's outbound request, byte for byte: a fixed set of buyer requests on
both endpoints, and every request body the gateway sends upstream for each.

The router's pick is the entry's pinned request; its odds were measured on exactly those
bytes. ``test_router_golden.py`` compares this build's bytes with the golden file
``tests/fixtures/outbound/router_golden_main_dd1e52d.json``, recorded from ``main`` at
dd1e52d with this same module. To record it again from that commit (only when a change to
the pinned bytes is intended and reviewed)::

    git archive --format=tar dd1e52d fugal_gateway tests | tar -x -C /tmp/main-dd1e52d
    cp tests/app/router_golden.py /tmp/main-dd1e52d/tests/app/
    (cd /tmp/main-dd1e52d && python -c "import sys; sys.path.insert(0, '.'); \\
        from tests.app.router_golden import main; main('/tmp/golden.json')")

This module reads only what ``main``'s test harness already had (``build_world``,
``paid``, ``post``, the three fake upstreams), so it runs unchanged on both trees.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys
import tempfile
from typing import Any

from tests.fakes.upstream import FakeUpstream

from . import world as W

TOOL = {
    "type": "function",
    "function": {
        "name": "get_time",
        "description": "Returns the time.",
        "parameters": {"type": "object", "properties": {"tz": {"type": "string"}}},
    },
}
A_TOOL = {
    "name": "get_time",
    "description": "Returns the time.",
    "input_schema": {"type": "object", "properties": {"tz": {"type": "string"}}},
}
PNG = "iVBORw0KGgo="
CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "get_time", "arguments": '{"tz": "UTC"}'},
}


def _chat(**kw: Any) -> dict[str, Any]:
    return W.chat(**kw)


def _msgs(**kw: Any) -> dict[str, Any]:
    return W.messages(**kw)


def _user_parts(*parts: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"role": "user", "content": [{"type": "text", "text": W.PROMPT}, *parts]}]


CHAT_CASES: dict[str, dict[str, Any]] = {
    "plain": _chat(),
    "system": _chat(
        messages=[
            {"role": "system", "content": W.SYSTEM},
            {"role": "user", "content": W.PROMPT},
        ]
    ),
    "history": _chat(
        messages=[
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": W.PROMPT},
        ]
    ),
    "tools": _chat(tools=[TOOL]),
    "tool_choice_auto": _chat(tools=[TOOL], tool_choice="auto"),
    "tool_choice_required": _chat(tools=[TOOL], tool_choice="required"),
    "tool_choice_none": _chat(tools=[TOOL], tool_choice="none"),
    "tool_choice_named": _chat(
        tools=[TOOL], tool_choice={"type": "function", "function": {"name": "get_time"}}
    ),
    "tool_choice_without_tools": _chat(tool_choice="required"),
    "tool_loop": _chat(
        tools=[TOOL],
        messages=[
            {"role": "user", "content": W.PROMPT},
            {"role": "assistant", "content": None, "tool_calls": [CALL]},
            {"role": "tool", "tool_call_id": "call_1", "content": "12:00"},
        ],
    ),
    "sampling": _chat(
        temperature=0.2,
        top_p=0.5,
        max_tokens=77,
        seed=7,
        presence_penalty=0.5,
        frequency_penalty=0.25,
    ),
    "stop": _chat(stop=["x", "y"]),
    "response_format": _chat(response_format={"type": "json_object"}),
    "reasoning_and_stream": _chat(
        reasoning={"effort": "low"}, stream=True, stream_options={"include_usage": True}
    ),
}

MESSAGES_CASES: dict[str, dict[str, Any]] = {
    "plain": _msgs(),
    "system_string": _msgs(system=W.SYSTEM),
    "system_blocks": _msgs(system=[{"type": "text", "text": W.SYSTEM}]),
    "tools": _msgs(tools=[A_TOOL]),
    "tool_choice_auto": _msgs(tools=[A_TOOL], tool_choice={"type": "auto"}),
    "tool_choice_any": _msgs(tools=[A_TOOL], tool_choice={"type": "any"}),
    "tool_choice_none": _msgs(tools=[A_TOOL], tool_choice={"type": "none"}),
    "tool_choice_tool": _msgs(tools=[A_TOOL], tool_choice={"type": "tool", "name": "get_time"}),
    "tool_choice_no_parallel": _msgs(
        tools=[A_TOOL], tool_choice={"type": "auto", "disable_parallel_tool_use": True}
    ),
    "tool_loop": {
        **_msgs(tools=[A_TOOL]),
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": W.PROMPT}]},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "12:00"}],
            },
        ],
    },
    "sampling": _msgs(temperature=0.3, top_p=0.5, top_k=40, max_tokens=99),
    "stop_sequences": _msgs(stop_sequences=["x", "y"]),
    "thinking": _msgs(thinking={"type": "enabled", "budget_tokens": 2048}),
    "effort": _msgs(output_config={"effort": "low"}),
    "stream": _msgs(stream=True),
}


# The media shapes left this file on 2026-12-05 (with their entries in the golden file):
# the router now refuses them (400 router_needs_named_model) before any upstream call, so
# they have no outbound bytes. They are the refusal cases of test_router_media.py.
CHAT_MEDIA_CASES: dict[str, dict[str, Any]] = {
    "image_inline": _chat(
        messages=_user_parts(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}
        )
    ),
    "image_url": _chat(
        messages=_user_parts(
            {"type": "image_url", "image_url": {"url": "https://img.example/cat.png"}}
        )
    ),
}
MESSAGES_MEDIA_CASES: dict[str, dict[str, Any]] = {
    "image_base64": {
        **_msgs(),
        "messages": _user_parts(
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
        ),
    },
    "image_url": {
        **_msgs(),
        "messages": _user_parts(
            {"type": "image", "source": {"type": "url", "url": "https://img.example/cat.png"}}
        ),
    },
    "document": {
        **_msgs(),
        "messages": _user_parts(
            {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
            }
        ),
    },
}


async def capture(tmp: pathlib.Path) -> dict[str, Any]:
    """Every case -> its status and the upstream requests it caused (URL and body text)."""
    for name, value in (
        ("OPENROUTER_API_KEY", W.OPENROUTER_KEY),
        ("CHEAPER_API_KEY", W.RESELLER_KEY),
        ("HOST_API_KEY", W.RESELLER_KEY),
    ):
        os.environ.setdefault(name, value)
    sent: list[dict[str, str]] = []
    original = FakeUpstream.handler

    async def recording(self, request):
        sent.append({"url": str(request.url), "body": request.content.decode("utf-8")})
        return await original(self, request)

    FakeUpstream.handler = recording  # type: ignore[method-assign]
    out: dict[str, Any] = {}
    try:
        world = W.build_world(tmp)
        try:
            for endpoint, cases in (
                ("/v1/chat/completions", CHAT_CASES),
                ("/v1/messages", MESSAGES_CASES),
            ):
                for name, body in cases.items():
                    world.paid()
                    del sent[:]
                    r = await world.post(endpoint, json.loads(json.dumps(body)))
                    out[f"{endpoint} {name}"] = {"status": r.status_code, "sent": list(sent)}
        finally:
            await world.aclose()
    finally:
        FakeUpstream.handler = original  # type: ignore[method-assign]
    return out


def main(path: str) -> None:
    import fugal_gateway

    print("fugal_gateway from", pathlib.Path(fugal_gateway.__file__).parent, file=sys.stderr)
    with tempfile.TemporaryDirectory() as tmp:
        got = asyncio.run(capture(pathlib.Path(tmp)))
    pathlib.Path(path).write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
