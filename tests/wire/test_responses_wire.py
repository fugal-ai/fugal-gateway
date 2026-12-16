"""The Responses request adapter and response builders (``wire.responses``), pure: what a
Responses body becomes on the chat path, and what is refused before anything runs."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.money import Usage
from fugal_gateway.wire import responses as R


def convert(**body):
    return R.responses_request({"model": "m", **body})


def test_instructions_and_a_string_input_are_the_system_and_user_turns():
    got = convert(instructions="be brief", input="hi", max_output_tokens=50, stream=True)
    assert got.body["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]
    assert (got.body["max_tokens"], got.body["stream"]) == (50, True)
    assert got.dropped == ()


def test_message_items_keep_their_roles_and_text_parts_become_one_string():
    got = convert(
        input=[
            {"type": "message", "role": "developer", "content": "rules"},
            {"role": "user", "content": [{"type": "input_text", "text": "a"}, "b"]},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "c", "annotations": []}],
            },
        ]
    )
    assert got.body["messages"] == [
        {"role": "developer", "content": "rules"},
        {"role": "user", "content": "a\nb"},
        {"role": "assistant", "content": "c"},
    ]


def test_an_image_becomes_an_image_url_part():
    got = convert(
        input=[
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "what is this"},
                    {"type": "input_image", "image_url": "https://x.test/a.png", "detail": "low"},
                ],
            }
        ]
    )
    assert got.body["messages"][0]["content"] == [
        {"type": "text", "text": "what is this"},
        {"type": "image_url", "image_url": {"url": "https://x.test/a.png", "detail": "low"}},
    ]


def test_an_image_by_file_id_is_refused():
    with pytest.raises(R.ResponsesRefused) as e:
        convert(input=[{"role": "user", "content": [{"type": "input_image", "file_id": "f"}]}])
    assert e.value.code == "unsupported_content"


def test_a_file_part_is_kept_for_the_chat_paths_content_rules():
    part = {"type": "input_file", "file_data": "x", "filename": "a.pdf"}
    got = convert(input=[{"role": "user", "content": [part]}])
    assert got.body["messages"][0]["content"] == [part]


def test_calls_join_the_assistant_message_before_them_and_outputs_become_tool_messages():
    got = convert(
        input=[
            {"role": "user", "content": "go"},
            {"type": "message", "role": "assistant", "content": "looking"},
            {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "a b"},
            {"type": "function_call", "call_id": "c2", "name": "cat", "arguments": '{"f":1}'},
            {
                "type": "function_call_output",
                "call_id": "c2",
                "output": [{"type": "input_text", "text": "x"}],
            },
        ]
    )
    m = got.body["messages"]
    assert m[1] == {
        "role": "assistant",
        "content": "looking",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "ls", "arguments": "{}"}}
        ],
    }
    assert m[2] == {"role": "tool", "tool_call_id": "c1", "content": "a b"}
    assert m[3]["role"] == "assistant" and m[3]["content"] is None
    assert m[3]["tool_calls"][0]["id"] == "c2"
    assert m[4] == {"role": "tool", "tool_call_id": "c2", "content": "x"}


def test_images_in_tool_outputs_move_to_a_user_message_after_the_tool_messages():
    image = {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}
    got = convert(
        input=[
            {"role": "user", "content": "look"},
            {"type": "function_call", "call_id": "c1", "name": "shot", "arguments": "{}"},
            {"type": "function_call", "call_id": "c2", "name": "shot", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": [image]},
            {"type": "function_call_output", "call_id": "c2", "output": "none"},
        ]
    )
    m = got.body["messages"]
    assert [x["role"] for x in m] == ["user", "assistant", "tool", "tool", "user"]
    assert "1 image(s)" in m[2]["content"]
    assert m[4]["content"][1] == {"type": "image_url", "image_url": {"url": image["image_url"]}}


def test_custom_and_local_shell_calls_become_function_calls_so_outputs_find_them():
    got = convert(
        input=[
            {"role": "user", "content": "patch"},
            {"type": "custom_tool_call", "call_id": "p1", "name": "apply_patch", "input": "*** x"},
            {"type": "custom_tool_call_output", "call_id": "p1", "output": "ok"},
            {"type": "local_shell_call", "call_id": "s1", "action": {"command": ["ls"]}},
            {"type": "function_call_output", "call_id": "s1", "output": "a"},
        ]
    )
    m = got.body["messages"]
    assert m[1]["tool_calls"][0]["function"] == {
        "name": "apply_patch",
        "arguments": '{"input": "*** x"}',
    }
    assert m[2] == {"role": "tool", "tool_call_id": "p1", "content": "ok"}
    assert m[3]["tool_calls"][0]["function"]["name"] == "local_shell"
    assert m[4]["tool_call_id"] == "s1"


def test_reasoning_and_unknown_items_are_dropped_and_listed():
    got = convert(
        input=[
            {"type": "reasoning", "id": "rs", "summary": [], "encrypted_content": "x"},
            {"type": "web_search_call", "id": "ws"},
            {"role": "user", "content": "q"},
        ]
    )
    assert got.body["messages"] == [{"role": "user", "content": "q"}]
    assert got.dropped == ("input[]: reasoning", "input[]: web_search_call")


def test_function_tools_take_the_chat_shape_and_built_in_ones_are_listed():
    fn = {"type": "function", "name": "f", "parameters": {"type": "object"}, "strict": True}
    got = convert(input="q", tools=[fn, {"type": "web_search_preview"}], tool_choice="required")
    assert got.body["tools"] == [
        {
            "type": "function",
            "function": {"name": "f", "parameters": {"type": "object"}, "strict": True},
        }
    ]
    assert got.body["tool_choice"] == "required"
    assert got.dropped == ("tools[]: web_search_preview",)


def test_only_built_in_tools_is_unsupported_tool():
    with pytest.raises(R.ResponsesRefused) as e:
        convert(input="q", tools=[{"type": "file_search"}, {"type": "code_interpreter"}])
    assert e.value.code == "unsupported_tool"
    assert "code_interpreter, file_search" in e.value.message


def test_a_named_function_tool_choice_takes_the_chat_shape():
    fn = {"type": "function", "name": "f"}
    got = convert(input="q", tools=[fn], tool_choice={"type": "function", "name": "f"})
    assert got.body["tool_choice"] == {"type": "function", "function": {"name": "f"}}
    assert got.body["tools"][0]["function"]["parameters"] == {"type": "object", "properties": {}}


@pytest.mark.parametrize(
    "choice", [{"type": "web_search_preview"}, {"type": "allowed_tools", "tools": []}]
)
def test_other_tool_choices_are_refused(choice):
    with pytest.raises(R.ResponsesRefused) as e:
        convert(input="q", tools=[{"type": "function", "name": "f"}], tool_choice=choice)
    assert e.value.code == "unsupported_tool"


def test_reasoning_effort_and_text_format_are_carried_the_rest_listed():
    got = convert(
        input="q",
        reasoning={"effort": "high", "summary": "auto"},
        text={
            "format": {"type": "json_schema", "name": "out", "schema": {"type": "object"}},
            "verbosity": "low",
        },
        include=["reasoning.encrypted_content"],
        truncation="auto",
        temperature=0.2,
        top_p=0.9,
        parallel_tool_calls=False,
        prompt_cache_key="conv-1",
        metadata={"a": "b"},
        user="u",
        store=False,
    )
    b = got.body
    assert b["reasoning"] == {"effort": "high"}
    assert b["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "out", "schema": {"type": "object"}},
    }
    assert (b["temperature"], b["top_p"], b["parallel_tool_calls"]) == (0.2, 0.9, False)
    assert b["prompt_cache_key"] == "conv-1"
    assert got.dropped == ("include", "reasoning.summary", "text.verbosity", "truncation")
    for key in ("metadata", "user", "store"):
        assert key not in b and key not in got.raw_keys
    # The body's own names, in the chat spelling where the router takes them.
    assert "messages" in got.raw_keys and "input" not in got.raw_keys


def test_truncation_disabled_is_not_listed():
    assert convert(input="q", truncation="disabled").dropped == ()


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("previous_response_id", "resp_1", "previous_response_not_supported"),
        ("store", True, "store_not_supported"),
        ("background", True, "store_not_supported"),
        ("conversation", {"id": "conv_1"}, "store_not_supported"),
        ("prompt", {"id": "pmpt_1"}, "store_not_supported"),
    ],
)
def test_what_needs_storage_is_refused(field, value, code):
    with pytest.raises(R.ResponsesRefused) as e:
        convert(input="q", **{field: value})
    assert (e.value.status, e.value.code) == (400, code)
    assert field in e.value.message and "Nothing was called" in e.value.message


@pytest.mark.parametrize("value", [None, False, ""])
def test_empty_state_fields_are_fine(value):
    got = convert(input="q", previous_response_id=value, store=value)
    assert got.body["messages"] == [{"role": "user", "content": "q"}]


def test_usage_and_status():
    u = Usage(input_tokens=100, output_tokens=7, cached_tokens=40)
    assert R.responses_usage(u) == {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 40},
        "output_tokens": 7,
        "total_tokens": 107,
    }
    assert R.status_of("stop") == ("completed", None)
    assert R.status_of("tool_calls") == ("completed", None)
    assert R.status_of("length") == ("incomplete", {"reason": "max_output_tokens"})
    assert R.status_of("content_filter") == ("incomplete", {"reason": "content_filter"})


def test_output_items_message_then_calls():
    calls = [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]
    items = R.output_items("req_X", "hi", calls, "completed")
    assert [i["type"] for i in items] == ["message", "function_call"]
    assert items[1] == {
        "type": "function_call",
        "id": "fc_X_0",
        "call_id": "c1",
        "name": "f",
        "arguments": "{}",
        "status": "completed",
    }
    assert [i["type"] for i in R.output_items("X", "", calls, "completed")] == ["function_call"]
    empty = R.output_items("X", "", [], "completed")
    assert empty[0]["content"] == [{"type": "output_text", "text": "", "annotations": []}]
