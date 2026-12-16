"""Only client function tools (2026-12-05, review of a5e4f28, item 2).

A tool definition that is not a client function (a server-side tool a supplier would run
and may charge for per use: web search, code execution, a ``custom`` or provider-prefixed
type) is refused 400 ``unsupported_tool`` naming the type, on both endpoints and both
products, before anything is reserved or called."""

from __future__ import annotations

import pytest

from . import world as W
from .test_never_purchased import starter

FUNCTION = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
CHAT_BAD = {
    "web_search": {"type": "web_search"},
    "unknown": {"type": "openrouter:web_search"},
    "custom": {"type": "custom", "custom": {"name": "x"}},
    "untyped": {"function": {"name": "f"}},
    "function with extra": {**FUNCTION, "extra": "y"},
}
MESSAGES_BAD = {
    "web_search_20250305": {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
    "code_execution_20250825": {"type": "code_execution_20250825", "name": "code_execution"},
    "bash_20250124": {"type": "bash_20250124", "name": "bash"},
}


@pytest.fixture
async def world(tmp_path):
    w = W.build_world(tmp_path)
    yield w
    await w.aclose()


def assert_refused(world, r, kind: str) -> None:
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert (err["type"], err["code"]) == ("invalid_request_error", "unsupported_tool")
    assert r.headers["x-fugal-error-code"] == "unsupported_tool"
    assert f"type {kind}" in err["message"]
    assert world.openrouter.calls == world.cheaper.calls == world.host.calls == 0
    assert world.rows() == []


CHAT_SERVER = {k: v for k, v in CHAT_BAD.items() if k != "function with extra"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
@pytest.mark.parametrize("kind", sorted(CHAT_SERVER))
async def test_chat_refuses_a_request_whose_only_tools_are_not_client_functions(
    world, kind, model, stream
):
    starter(world, 1_000_000, bought=False)
    body = {
        "model": model,
        "stream": stream,
        "tools": [CHAT_SERVER[kind]],
        "messages": [{"role": "user", "content": "hello"}],
    }
    assert_refused(world, await world.post("/v1/chat/completions", body), kind)


@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
@pytest.mark.parametrize("kind", sorted(CHAT_SERVER))
async def test_chat_drops_a_server_tool_beside_client_functions_and_serves(world, kind, model):
    """Review of ba2fb42: dropped from what is forwarded, listed, and the request served
    (the model simply cannot call it)."""
    starter(world, 1_000_000, bought=False)
    body = {
        "model": model,
        "tools": [FUNCTION, CHAT_SERVER[kind]],
        "messages": [{"role": "user", "content": "hello"}],
    }
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 200, r.text
    assert world.openrouter.requests[-1].json["tools"] == [FUNCTION]
    assert f"tools[]: {kind}" in r.json()["fugal"]["ignored_params"]


async def test_chat_an_unknown_field_on_a_function_tool_is_dropped_and_listed(world):
    starter(world, 1_000_000, bought=False)
    body = {
        "model": W.MODEL,
        "tools": [{**FUNCTION, "extra": "y"}],
        "messages": [{"role": "user", "content": "hello"}],
    }
    r = await world.post("/v1/chat/completions", body, {})
    assert r.status_code == 200, r.text
    assert world.openrouter.requests[-1].json["tools"] == [FUNCTION]
    assert "tools[].extra" in r.json()["fugal"]["ignored_params"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", [W.MODEL, "fugal/auto"])
@pytest.mark.parametrize("kind", sorted(MESSAGES_BAD))
async def test_messages_refuses_server_tools(world, kind, model, stream):
    starter(world, 1_000_000, bought=False)
    body = {
        "model": model,
        "max_tokens": 64,
        "stream": stream,
        "tools": [MESSAGES_BAD[kind]],
        "messages": [{"role": "user", "content": "hello"}],
    }
    # A sub-request made only to run the server tool: refused, never answered without it.
    assert_refused(world, await world.post("/v1/messages", body), kind)


# Claude Code sends its tools on every request, and among them can be server tools (its
# advisor tool, ``advisor_20260301``: code.claude.com/docs/en/llm-gateway-protocol,
# "Automatic retry and error forwarding", read 2026-12-05). Beside client tools they are
# dropped and listed, and the turn is served.
CLAUDE_CODE_TOOLS = [
    {"name": "Read", "description": "r", "input_schema": {"type": "object"}},
    {
        "name": "Bash",
        "description": "b",
        "input_schema": {"type": "object"},
        "cache_control": {"type": "ephemeral"},
    },
    {"name": "Edit", "description": "e", "input_schema": {"type": "object"}, "strict": True},
]


@pytest.mark.parametrize("kind", sorted(MESSAGES_BAD) + ["advisor_20260301"])
async def test_messages_a_server_tool_among_claude_codes_tools_is_dropped(world, kind):
    starter(world, 1_000_000, bought=False)
    server = MESSAGES_BAD.get(kind) or {"type": kind, "name": "advisor"}
    body = {
        "model": W.MODEL,
        "max_tokens": 64,
        "tools": [*CLAUDE_CODE_TOOLS, server],
        "messages": [{"role": "user", "content": "hello"}],
    }
    r = await world.post("/v1/messages", body, {})
    assert r.status_code == 200, r.text
    names = [t["function"]["name"] for t in world.openrouter.requests[-1].json["tools"]]
    assert names == ["Read", "Bash", "Edit"]
    assert f"tools[]: {kind}" in r.json()["fugal"]["ignored_params"]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_client_functions_still_pass(world, path):
    starter(world, 1_000_000, bought=False)
    if path == "/v1/messages":
        tools = [
            {"name": "f", "input_schema": {"type": "object"}},
            {"type": "custom", "name": "g", "input_schema": {"type": "object"}},
        ]
        body = {"model": W.MODEL, "max_tokens": 64, "tools": tools}
    else:
        marked = {**FUNCTION, "cache_control": {"type": "ephemeral"}}
        body = {"model": W.MODEL, "max_tokens": 64, "tools": [FUNCTION, marked]}
    body["messages"] = [{"role": "user", "content": "hello"}]
    r = await world.post(path, body)
    assert r.status_code == 200, r.text
