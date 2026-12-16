"""``request_shape``: a stable digest of what a provider could refuse a request on, never
its content, so varying a free value cannot make "the same request" look different."""

from __future__ import annotations

import dataclasses

from fugal_gateway.handlers.run import Plan, request_shape


def _tool(name="get_time", desc="Returns the time.", params=None):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": params or {"type": "object", "properties": {}},
        },
    }


def _plan(**over):
    base = Plan.__new__(Plan)
    fields = {f.name: None for f in dataclasses.fields(Plan)}
    fields.update(
        messages=[{"role": "user", "content": "What time is it?"}],
        tools=[_tool()],
        tool_choice="required",
        extra={"reasoning": {"effort": "high"}},
    )
    fields.update(over)
    for k, v in fields.items():
        object.__setattr__(base, k, v)
    return base


def test_free_values_do_not_change_the_shape():
    s = request_shape(_plan())
    assert request_shape(_plan(messages=[{"role": "user", "content": "Another question"}])) == s
    assert request_shape(_plan(tools=[_tool(desc="Something else entirely.")])) == s
    # Which named tool is forced is a value, not a kind.
    a = request_shape(_plan(tool_choice={"type": "function", "function": {"name": "x"}}))
    b = request_shape(_plan(tool_choice={"type": "function", "function": {"name": "y"}}))
    assert a == b


def test_what_a_provider_refuses_on_changes_it():
    s = request_shape(_plan())
    assert request_shape(_plan(tool_choice="auto")) != s
    assert (
        request_shape(
            _plan(
                tools=[_tool(params={"type": "object", "properties": {"tz": {"type": "string"}}})]
            )
        )
        != s
    )
    assert request_shape(_plan(tools=[_tool(name="other")])) != s
    assert request_shape(_plan(extra={"reasoning": {"effort": "low"}})) != s
    assert (
        request_shape(
            _plan(
                extra={"reasoning": {"effort": "high"}, "response_format": {"type": "json_object"}}
            )
        )
        != s
    )
    image = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "x"},
                {"type": "image_url", "image_url": {"url": "u"}},
            ],
        }
    ]
    assert request_shape(_plan(messages=image)) != s
