"""OpenAI Responses API (``POST /v1/responses``; launch gate 10c, 2026-12-14): the request
adapter in, the response object and the stream events out.

Codex (``wire_api = "responses"``) and the OpenAI SDKs' ``responses.create`` speak it. The
gateway keeps nothing, so it serves the stateless form only: the caller sends the whole
conversation in ``input`` every turn (Codex does, with ``store: false``). Anything that
needs a stored response is refused with a 400 before anything is reserved or called:
``previous_response_id`` (``previous_response_not_supported``), and ``store: true``,
``background: true``, ``conversation``, a stored ``prompt`` template and an
``item_reference`` input item (``store_not_supported``). ``store`` left out is read as
false: the OpenAI SDKs leave it out unless the caller sets it, and nothing is lost by not
storing a response nobody can fetch back.

Request side: ``responses_request`` turns a Responses body into the Chat Completions body
the rest of the gateway already reads (``handlers.ask.read_ask(anthropic=False)``), so
admission, holds, billing, failover, the key's supplier list and ``fugal/auto`` routing are
exactly the chat path's. Mapping:

- ``instructions`` -> a leading system message; ``input`` (a string, or items) -> messages:
  ``message`` items (roles user, assistant, system, developer; ``input_text`` and
  ``output_text`` parts -> text, ``input_image`` with an ``image_url`` -> an ``image_url``
  part, any other part kept as it is, so the chat path's content rules apply to it),
  ``function_call`` -> an assistant ``tool_calls`` entry (joined to the assistant message
  just before it), ``function_call_output`` -> a ``tool`` message (images in it move to a
  user message after the tool messages, as on /v1/messages). ``custom_tool_call`` and
  ``local_shell_call`` (and their outputs) become function calls too, so a later
  ``function_call_output`` still finds its call. ``reasoning`` items are dropped: the
  gateway relays no reasoning, and OpenAI's encrypted reasoning means nothing to another
  supplier. Other item types are dropped. Every drop is listed in ``fugal.ignored_params``
  as ``input[]: <type>``.
- ``tools``: ``function`` tools -> chat function tools. Built-in tools (``web_search``,
  ``file_search``, ``computer_use_preview``, ``code_interpreter``, ``image_generation``,
  ``mcp``, ``local_shell``, ``custom``, ...) follow the gateway's ``unsupported_tool`` rule:
  dropped from what is sent and listed (``tools[]: <type>``) when function tools come with
  them; a request whose tools are ALL built-in is refused 400 ``unsupported_tool``.
- ``tool_choice`` (``auto`` / ``none`` / ``required`` / a named function),
  ``max_output_tokens`` -> ``max_tokens``, ``temperature``, ``top_p``, ``top_logprobs``,
  ``parallel_tool_calls``, ``prompt_cache_key``, ``stream``, ``reasoning.effort`` ->
  ``reasoning`` (``summary`` dropped and listed), ``text.format`` -> ``response_format``
  (``text.verbosity`` dropped and listed). ``include``, ``truncation`` and
  ``max_tool_calls`` are not carried and are listed; ``metadata``, ``user``,
  ``safety_identifier``, ``service_tier``, ``client_metadata`` and ``stream_options`` are
  accepted without effect, as on /v1/chat/completions.

Response side: ``response_object`` (the non-streaming body, and the object inside
``response.created`` / ``response.in_progress`` / ``response.completed``), output items
(one ``message`` with one ``output_text`` part, then one ``function_call`` per tool call)
and ``responses_usage`` (``input_tokens`` counts the whole prompt, cache reads included,
with ``input_tokens_details.cached_tokens``; ``output_tokens``; ``total_tokens``). The
``fugal`` object rides on the finished response. Stream events are plain dicts whose
``type`` is the SSE ``event:`` name; frame them with ``sse.event_frame``. Shapes are frozen
in ``tests/fixtures/web/responses_nonstream.json`` and ``responses_stream.json``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CODE_PREVIOUS_RESPONSE = "previous_response_not_supported"
CODE_STORE = "store_not_supported"
CODE_UNSUPPORTED_TOOL = "unsupported_tool"  # the gateway's code (handlers.ask)
CODE_UNSUPPORTED_CONTENT = "unsupported_content"

MSG_PREVIOUS_RESPONSE = (
    "previous_response_id is not supported: Fugal keeps no responses. Send the whole "
    "conversation in input on every request (Codex does this with store = false). Nothing "
    "was called or billed."
)
MSG_STORED = (
    "{field} is not supported: Fugal keeps no responses or conversations, so nothing can be "
    "stored or fetched back. {fix} Nothing was called or billed."
)
_STORED_FIX = {
    "store": "Send store: false, or leave store out.",
    "background": "Leave background out and wait for the answer, or stream it.",
    "conversation": "Send the whole conversation in input on every request instead.",
    "prompt": "Send the prompt's text in instructions and input instead.",
    "item_reference": "Send the item itself in input instead of a reference to it.",
}

# Body fields that do nothing here and are not worth a line in ``ignored_params`` (they
# change nothing generated: as on /v1/chat/completions, they are accepted and not sent).
_QUIET = frozenset(
    {"metadata", "user", "safety_identifier", "service_tier", "client_metadata", "store"}
)
# Body fields that ask for something the gateway does not do: not carried, and listed.
_LISTED = ("include", "truncation", "max_tool_calls")
# The Responses field names, in the chat spelling ``handlers.ask.ROUTER_TAKES`` knows, for
# ``Ask.raw_keys`` (what a router answer lists as not sent).
_KEY_AS_CHAT = {"input": "messages", "instructions": "system", "max_output_tokens": "max_tokens"}

_SAFE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_SAFE_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_LISTED_KEYS = 32
TEXT_PARTS = frozenset({"input_text", "output_text", "text"})


class ResponsesRefused(ValueError):
    """A Responses request the gateway refuses before anything is reserved or called: the
    status, the message and ``error.code`` for the error envelope. Never quotes the body."""

    def __init__(self, message: str, code: str | None = None, status: int = 400) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass(frozen=True)
class ResponsesRequest:
    """A Responses body turned into the chat body (``body``), what was left out (``dropped``,
    for ``fugal.ignored_params``) and the body's own field names in the chat spelling
    (``raw_keys``, for a router answer's ``ignored_params``)."""

    body: dict[str, Any]
    dropped: tuple[str, ...]
    raw_keys: tuple[str, ...]


def _shown(kind: Any) -> str:
    if kind is None:
        return "untyped"
    return kind if isinstance(kind, str) and _SAFE.match(kind) else "unknown"


def _set(value: Any) -> bool:
    return value not in (None, False, "", [], {})


# ---- request side ---------------------------------------------------------------


def responses_request(raw: Mapping[str, Any]) -> ResponsesRequest:
    """A parsed Responses body -> ``ResponsesRequest``. ``ResponsesRefused`` (400) for what
    needs storage, for built-in tools only, and for shapes that cannot be carried."""
    if _set(raw.get("previous_response_id")):
        raise ResponsesRefused(MSG_PREVIOUS_RESPONSE, CODE_PREVIOUS_RESPONSE)
    for name in ("store", "background", "conversation", "prompt"):
        if _set(raw.get(name)):
            raise ResponsesRefused(MSG_STORED.format(field=name, fix=_STORED_FIX[name]), CODE_STORE)
    dropped: set[str] = set()
    body: dict[str, Any] = {}
    if "model" in raw:
        body["model"] = raw.get("model")

    messages: list[dict[str, Any]] = []
    instructions = raw.get("instructions")
    if isinstance(instructions, str):
        if instructions.strip():
            messages.append({"role": "system", "content": instructions})
    elif isinstance(instructions, list):
        lead = _items_to_messages(instructions, dropped)
        messages.extend({**m, "role": "system"} if m.get("role") == "user" else m for m in lead)
    elif instructions is not None:
        raise ResponsesRefused("instructions must be a string")
    given = raw.get("input")
    if isinstance(given, str):
        messages.append({"role": "user", "content": given})
    elif isinstance(given, list):
        messages.extend(_items_to_messages(given, dropped))
    elif given is not None:
        raise ResponsesRefused("input must be a string or a list of input items")
    body["messages"] = messages

    tools = raw.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            raise ResponsesRefused("tools must be a list of tool definitions")
        kept, built_in = _tools(tools)
        if built_in and not kept:
            raise ResponsesRefused(
                f"tools of type {', '.join(sorted(built_in))} are not supported: only "
                'function tools are (type "function" with a name and parameters); a '
                "built-in tool (web search, file search, code interpreter, computer use, "
                "...) is not offered",
                CODE_UNSUPPORTED_TOOL,
            )
        dropped.update("tools[]: " + k for k in built_in)
        if kept:
            body["tools"] = kept
    choice = _tool_choice(raw.get("tool_choice"))
    if choice is not None and body.get("tools"):
        body["tool_choice"] = choice

    if raw.get("max_output_tokens") is not None:
        body["max_tokens"] = raw.get("max_output_tokens")
    for key in ("temperature", "top_p", "top_logprobs", "parallel_tool_calls", "stream"):
        if raw.get(key) is not None:
            body[key] = raw.get(key)
    if raw.get("prompt_cache_key") is not None:
        body["prompt_cache_key"] = raw.get("prompt_cache_key")

    reasoning = raw.get("reasoning")
    if isinstance(reasoning, Mapping):
        if reasoning.get("effort") is not None:
            body["reasoning"] = {"effort": reasoning.get("effort")}
        for sub in ("summary", "generate_summary"):
            if reasoning.get(sub) is not None:
                dropped.add("reasoning.summary")
    elif reasoning is not None:
        body["reasoning"] = reasoning  # the chat path refuses what is not an object

    text = raw.get("text")
    if isinstance(text, Mapping):
        fmt = _response_format(text.get("format"))
        if fmt is not None:
            body["response_format"] = fmt
        if text.get("verbosity") is not None:
            dropped.add("text.verbosity")
    elif text is not None:
        raise ResponsesRefused("text must be an object (format, verbosity)")

    for key in _LISTED:
        if _set(raw.get(key)) and not (key == "truncation" and raw.get(key) == "disabled"):
            dropped.add(key)
    return ResponsesRequest(body=body, dropped=tuple(sorted(dropped)), raw_keys=_raw_keys(raw))


def _raw_keys(raw: Mapping[str, Any]) -> tuple[str, ...]:
    keys = sorted(
        _KEY_AS_CHAT.get(k, k)
        for k, v in raw.items()
        if isinstance(k, str) and _SAFE_KEY.match(k) and v is not None and k not in _QUIET
    )
    return tuple(keys[:MAX_LISTED_KEYS])


def _text_of(part: Mapping[str, Any]) -> str | None:
    """A text-like part's text (``input_text``, ``output_text``, ``refusal``), else None."""
    kind = part.get("type")
    if kind in TEXT_PARTS and isinstance(part.get("text"), str):
        return part["text"]
    if kind == "refusal" and isinstance(part.get("refusal"), str):
        return part["refusal"]
    return None


def _image_part(part: Mapping[str, Any]) -> dict[str, Any]:
    """An ``input_image`` part -> a chat ``image_url`` part. One that names a stored file
    (``file_id``) instead of a URL cannot be sent: refused."""
    url = part.get("image_url")
    if isinstance(url, Mapping):  # tolerate the chat spelling
        url = url.get("url")
    if not isinstance(url, str) or not url:
        raise ResponsesRefused(
            "input_image needs an image_url (a https: or data: URL); a file_id is not "
            "supported (Fugal keeps no files)",
            CODE_UNSUPPORTED_CONTENT,
        )
    image: dict[str, Any] = {"url": url}
    if isinstance(part.get("detail"), str):
        image["detail"] = part["detail"]
    return {"type": "image_url", "image_url": image}


def _content(content: Any) -> Any:
    """A message item's content -> chat content: a string as it is; a list of parts as one
    string when every part is text (joined by newlines), else chat parts (text, images,
    and anything else kept as it is for the chat path's content rules)."""
    if isinstance(content, str) or content is None:
        return content or ""
    if not isinstance(content, list):
        return content
    parts: list[Any] = []
    for p in content:
        if isinstance(p, str):
            parts.append({"type": "text", "text": p})
        elif not isinstance(p, Mapping):
            parts.append(p)
        elif _text_of(p) is not None:
            parts.append({"type": "text", "text": _text_of(p)})
        elif p.get("type") == "input_image":
            parts.append(_image_part(p))
        else:
            parts.append(dict(p))
    if all(isinstance(p, Mapping) and p.get("type") == "text" for p in parts):
        return "\n".join(p["text"] for p in parts if p["text"])
    return parts


def _output(output: Any) -> tuple[str, list[dict[str, Any]]]:
    """A tool output -> its text and its images (``image_url`` parts, moved to a user
    message: a tool message carries text only on the suppliers' chat wire)."""
    if isinstance(output, str):
        return output, []
    if not isinstance(output, list):
        return ("" if output is None else json.dumps(output)), []
    texts: list[str] = []
    images: list[dict[str, Any]] = []
    for p in output:
        if isinstance(p, str):
            texts.append(p)
        elif isinstance(p, Mapping) and _text_of(p) is not None:
            texts.append(_text_of(p) or "")
        elif isinstance(p, Mapping) and p.get("type") == "input_image":
            images.append(_image_part(p))
        else:
            texts.append(
                f"[a {_shown(p.get('type') if isinstance(p, Mapping) else None)} "
                "part was here; Fugal does not pass it to the model]"
            )
    text = "\n".join(t for t in texts if t)
    if images:
        note = f"[{len(images)} image(s) from this tool result follow in the next message]"
        text = f"{text}\n{note}" if text else note
    return text, images


def _call(call_id: Any, name: Any, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments if arguments is not None else {})
    return {
        "id": call_id if isinstance(call_id, str) else "",
        "type": "function",
        "function": {"name": name if isinstance(name, str) else "", "arguments": arguments},
    }


def _items_to_messages(items: Sequence[Any], dropped: set[str]) -> list[dict[str, Any]]:
    """Responses input items -> chat messages (see the module docstring)."""
    msgs: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []  # from tool outputs, waiting for the tool run to end

    def flush() -> None:
        if images:
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[images from the tool results above]"},
                        *images,
                    ],
                }
            )
            images.clear()

    def add_call(call: dict[str, Any]) -> None:
        flush()
        last = msgs[-1] if msgs else None
        if last is not None and last.get("role") == "assistant":
            last.setdefault("tool_calls", []).append(call)
            if last.get("content") == "":
                last["content"] = None
        else:
            msgs.append({"role": "assistant", "content": None, "tool_calls": [call]})

    def add_output(call_id: Any, output: Any) -> None:
        text, found = _output(output)
        msgs.append(
            {
                "role": "tool",
                "tool_call_id": call_id if isinstance(call_id, str) else "",
                "content": text,
            }
        )
        images.extend(found)

    for it in items:
        if isinstance(it, str):
            flush()
            msgs.append({"role": "user", "content": it})
            continue
        if not isinstance(it, Mapping):
            dropped.add("input[]: untyped")
            continue
        kind = it.get("type")
        if kind == "message" or (kind is None and "role" in it):
            flush()
            msgs.append({"role": it.get("role"), "content": _content(it.get("content"))})
        elif kind == "function_call":
            add_call(_call(it.get("call_id") or it.get("id"), it.get("name"), it.get("arguments")))
        elif kind == "function_call_output":
            add_output(it.get("call_id"), it.get("output"))
        elif kind == "custom_tool_call":
            add_call(
                _call(it.get("call_id") or it.get("id"), it.get("name"), {"input": it.get("input")})
            )
        elif kind == "custom_tool_call_output":
            add_output(it.get("call_id"), it.get("output"))
        elif kind == "local_shell_call":
            add_call(_call(it.get("call_id") or it.get("id"), "local_shell", it.get("action")))
        elif kind == "local_shell_call_output":
            add_output(it.get("call_id") or it.get("id"), it.get("output"))
        elif kind == "item_reference":
            raise ResponsesRefused(
                MSG_STORED.format(field="item_reference", fix=_STORED_FIX["item_reference"]),
                CODE_STORE,
            )
        else:
            dropped.add("input[]: " + _shown(kind))
    flush()
    return msgs


def _tools(tools: Sequence[Any]) -> tuple[list[dict[str, Any]], set[str]]:
    """Function tools in the chat shape, and the types of the built-in ones left out."""
    kept: list[dict[str, Any]] = []
    built_in: set[str] = set()
    for t in tools:
        if not isinstance(t, Mapping) or t.get("type") != "function":
            built_in.add(_shown(t.get("type") if isinstance(t, Mapping) else None))
            continue
        name = t.get("name")
        if not isinstance(name, str) or not name:
            raise ResponsesRefused("a function tool needs a name")
        fn: dict[str, Any] = {"name": name}
        if isinstance(t.get("description"), str):
            fn["description"] = t["description"]
        params = t.get("parameters")
        fn["parameters"] = (
            dict(params) if isinstance(params, Mapping) else {"type": "object", "properties": {}}
        )
        if isinstance(t.get("strict"), bool):
            fn["strict"] = t["strict"]
        kept.append({"type": "function", "function": fn})
    return kept, built_in


def _tool_choice(choice: Any) -> Any:
    if choice is None or choice in ("auto", "none", "required"):
        return choice
    if isinstance(choice, Mapping) and choice.get("type") == "function":
        name = choice.get("name")
        if not isinstance(name, str) or not name:
            raise ResponsesRefused('tool_choice of type "function" needs a name')
        return {"type": "function", "function": {"name": name}}
    if isinstance(choice, Mapping):
        kind = _shown(choice.get("type"))
        raise ResponsesRefused(
            f"tool_choice of type {kind} is not supported: send auto, none, required or "
            '{"type": "function", "name": ...}',
            CODE_UNSUPPORTED_TOOL,
        )
    raise ResponsesRefused("tool_choice must be auto, none, required or a function")


def _response_format(fmt: Any) -> dict[str, Any] | None:
    """``text.format`` -> chat ``response_format`` (None for plain text or none)."""
    if fmt is None:
        return None
    if not isinstance(fmt, Mapping):
        raise ResponsesRefused("text.format must be an object")
    kind = fmt.get("type")
    if kind == "text":
        return None
    if kind == "json_object":
        return {"type": "json_object"}
    if kind == "json_schema":
        schema: dict[str, Any] = {"name": fmt.get("name"), "schema": fmt.get("schema")}
        for key in ("description", "strict"):
            if fmt.get(key) is not None:
                schema[key] = fmt[key]
        return {"type": "json_schema", "json_schema": schema}
    raise ResponsesRefused("text.format.type must be text, json_object or json_schema")


# ---- response side --------------------------------------------------------------


def response_id(request_id: str) -> str:
    return "resp_" + request_id.removeprefix("req_")


def message_item_id(request_id: str) -> str:
    return "msg_" + request_id.removeprefix("req_")


def call_item_id(request_id: str, index: int) -> str:
    return f"fc_{request_id.removeprefix('req_')}_{index}"


# The provider's finish reason (internal, OpenAI chat's vocabulary) as a Responses status.
_INCOMPLETE = {"length": "max_output_tokens", "content_filter": "content_filter"}


def status_of(finish_reason: str | None) -> tuple[str, dict[str, Any] | None]:
    """``("completed", None)``, or ``("incomplete", {"reason": ...})`` when the answer was
    cut at the output budget (``max_output_tokens``) or by a content filter."""
    reason = _INCOMPLETE.get(finish_reason or "")
    if reason is None:
        return "completed", None
    return "incomplete", {"reason": reason}


def responses_usage(usage: Any) -> dict[str, Any]:
    """The Responses ``usage`` from internal usage: ``input_tokens`` is the whole prompt
    (cache reads and writes included, as ``prompt_tokens`` on the chat wire), of which
    ``input_tokens_details.cached_tokens`` were read from a cache. No
    ``output_tokens_details``: the gateway does not know how much of the output was
    reasoning, and does not make the figure up."""
    prompt, completion = int(usage.input_tokens), int(usage.output_tokens)
    return {
        "input_tokens": prompt,
        "input_tokens_details": {"cached_tokens": int(usage.cached_tokens)},
        "output_tokens": completion,
        "total_tokens": prompt + completion,
    }


def message_item(request_id: str, text: str, status: str = "completed") -> dict[str, Any]:
    content = [] if status == "in_progress" else [output_text_part(text)]
    return {
        "type": "message",
        "id": message_item_id(request_id),
        "status": status,
        "role": "assistant",
        "content": content,
    }


def output_text_part(text: str) -> dict[str, Any]:
    return {"type": "output_text", "text": text, "annotations": []}


def function_call_item(
    request_id: str, index: int, call: Mapping[str, Any], status: str = "completed"
) -> dict[str, Any]:
    """A supplier's OpenAI-shaped tool call -> a ``function_call`` item. ``arguments`` is the
    model's JSON text as it wrote it (empty while in progress)."""
    fn = call.get("function") if isinstance(call.get("function"), Mapping) else {}
    args = fn.get("arguments")
    return {
        "type": "function_call",
        "id": call_item_id(request_id, index),
        "call_id": str(call.get("id") or call_item_id(request_id, index)),
        "name": str(fn.get("name") or ""),
        "arguments": "" if status == "in_progress" else (args if isinstance(args, str) else ""),
        "status": status,
    }


def output_items(
    request_id: str, text: str, tool_calls: Sequence[Mapping[str, Any]] | None, status: str
) -> list[dict[str, Any]]:
    """The finished output: the message (when there is text, or nothing else), then one
    ``function_call`` per tool call, in order."""
    calls = list(tool_calls or [])
    items: list[dict[str, Any]] = []
    if text or not calls:
        items.append(message_item(request_id, text, status))
    items.extend(function_call_item(request_id, i, c) for i, c in enumerate(calls))
    return items


def response_object(
    request_id: str,
    *,
    model: str,
    created_at: int,
    status: str,
    output: Sequence[Mapping[str, Any]] = (),
    usage: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    incomplete_details: Mapping[str, Any] | None = None,
    error: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``response`` object. ``model`` is the model that answers (never ``fugal/auto``);
    ``store`` is always false and ``previous_response_id`` always null (nothing is kept);
    ``fugal`` is the gateway's meta object, on a finished response only."""
    out: dict[str, Any] = {
        "id": response_id(request_id),
        "object": "response",
        "created_at": int(created_at),
        "status": status,
        "error": None if error is None else dict(error),
        "incomplete_details": None if incomplete_details is None else dict(incomplete_details),
        "model": model,
        "output": [dict(i) for i in output],
        "previous_response_id": None,
        "store": False,
        "usage": None if usage is None else dict(usage),
    }
    if meta is not None:
        out["fugal"] = dict(meta)
    return out


# ---- stream events (``sequence_number`` is added by whoever frames them, in order) ----


def ev_response(kind: str, response: Mapping[str, Any]) -> dict[str, Any]:
    """``response.created`` / ``in_progress`` / ``completed`` / ``incomplete`` / ``failed``."""
    return {"type": kind, "response": dict(response)}


def ev_item_added(index: int, item: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "response.output_item.added", "output_index": index, "item": dict(item)}


def ev_item_done(index: int, item: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "response.output_item.done", "output_index": index, "item": dict(item)}


def ev_part_added(item_id: str, index: int, text: str = "") -> dict[str, Any]:
    return {
        "type": "response.content_part.added",
        "item_id": item_id,
        "output_index": index,
        "content_index": 0,
        "part": output_text_part(text),
    }


def ev_part_done(item_id: str, index: int, text: str) -> dict[str, Any]:
    return {
        "type": "response.content_part.done",
        "item_id": item_id,
        "output_index": index,
        "content_index": 0,
        "part": output_text_part(text),
    }


def ev_text_delta(item_id: str, index: int, delta: str) -> dict[str, Any]:
    return {
        "type": "response.output_text.delta",
        "item_id": item_id,
        "output_index": index,
        "content_index": 0,
        "delta": delta,
    }


def ev_text_done(item_id: str, index: int, text: str) -> dict[str, Any]:
    return {
        "type": "response.output_text.done",
        "item_id": item_id,
        "output_index": index,
        "content_index": 0,
        "text": text,
    }


def ev_args_delta(item_id: str, index: int, delta: str) -> dict[str, Any]:
    return {
        "type": "response.function_call_arguments.delta",
        "item_id": item_id,
        "output_index": index,
        "delta": delta,
    }


def ev_args_done(item_id: str, index: int, arguments: str) -> dict[str, Any]:
    return {
        "type": "response.function_call_arguments.done",
        "item_id": item_id,
        "output_index": index,
        "arguments": arguments,
    }
