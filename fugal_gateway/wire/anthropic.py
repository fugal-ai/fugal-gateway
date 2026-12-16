"""Anthropic Messages: request adapters in, response and stream-event builders out.

Request adapters are ported from fugal-core (``fugal/serve.py``, Apache-2.0, see NOTICE);
the production server's copies are identical for these functions.

Stream events are plain dicts whose ``type`` is the SSE ``event:`` name; frame them with
``sse.event_frame(ev["type"], ev)``. Shapes are frozen in ``tests/fixtures/web/
messages_stream.json``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Sequence
from typing import Any

# ---- request side ---------------------------------------------------------------


def anthropic_text(content: Any) -> str:
    """Anthropic message content -> plain text.

    Content is a bare string OR a list of typed blocks. Non-text blocks are dropped
    rather than stringified: the router reads the question, and an image placeholder in
    the prompt is worse than its absence."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict) and b.get("type") == "text":
                out.append(b.get("text") or "")
        return "\n".join(p for p in out if p)
    return ""


def anthropic_tools_to_openai(tools: Any) -> list[dict[str, Any]]:
    """Anthropic tool definitions -> OpenAI function definitions.

    Anthropic: {name, description, input_schema}
    OpenAI:    {type:"function", function:{name, description, parameters}}
    Suppliers speak the OpenAI shape, so this runs on the way out."""
    out = []
    for t in tools or []:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        out.append(
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description") or "",
                    "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
        )
    return out


def openai_calls_to_anthropic(tool_calls: Any) -> list[dict[str, Any]]:
    """OpenAI tool_calls -> Anthropic tool_use content blocks.

    Arguments arrive as a JSON *string* from OpenAI and must be an object in Anthropic's
    ``input``. Models emitting malformed argument JSON is common enough to handle
    explicitly: the block is still returned, with empty input, rather than dropped - the
    client sees the attempt and can reply with an error instead of hanging forever on a
    tool call that never arrives."""
    blocks = []
    for c in tool_calls or []:
        c = c if isinstance(c, dict) else {}
        fn = c.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
            if not isinstance(args, dict):
                args = {}
        except Exception:
            args = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": c.get("id") or ("toolu_" + uuid.uuid4().hex[:20]),
                "name": fn.get("name") or "",
                "input": args,
            }
        )
    return blocks


def has_cache_control(value: Any, _depth: int = 0) -> bool:
    """Whether a ``cache_control`` marker sits anywhere in ``value`` (a block, a list of
    blocks or messages, nested tool results), bounded depth."""
    if _depth > 8:
        return False
    if isinstance(value, dict):
        if isinstance(value.get("cache_control"), dict):
            return True
        return has_cache_control(value.get("content"), _depth + 1)
    if isinstance(value, list):
        return any(has_cache_control(v, _depth + 1) for v in value)
    return False


def _marker(block: Any) -> dict[str, Any] | None:
    """A block's ``cache_control`` as given (``{"type": "ephemeral"}``, with ``ttl`` when
    set), or None."""
    cc = block.get("cache_control") if isinstance(block, dict) else None
    return dict(cc) if isinstance(cc, dict) else None


def _text_part(text: str, block: Any) -> dict[str, Any]:
    part: dict[str, Any] = {"type": "text", "text": text}
    cc = _marker(block)
    if cc is not None:
        part["cache_control"] = cc
    return part


def system_parts(system: Any) -> list[dict[str, Any]] | None:
    """An Anthropic ``system`` given as blocks, with at least one ``cache_control``
    marker -> OpenAI text parts keeping each block's marker (``ttl`` included), for a NAMED
    model's system message. None when there is no marker (the string form is used)."""
    if not isinstance(system, list) or not has_cache_control(system):
        return None
    parts = []
    for b in system:
        if isinstance(b, str) and b:
            parts.append({"type": "text", "text": b})
        elif _is_block(b, "text") and isinstance(b.get("text"), str) and b.get("text"):
            parts.append(_text_part(b["text"], b))
    return parts or None


def _tool_result_content(r: dict[str, Any], *, cache: bool) -> Any:
    """A ``tool_result``'s content for an OpenAI tool message: its text, or (``cache``, a
    named model's list, and a marker on the block or inside it) text parts keeping the
    markers; a marker on the block itself goes on its last part, where Anthropic puts the
    breakpoint (the end of that block)."""
    text = anthropic_text(r.get("content")) or ""
    if not cache or not has_cache_control(r):
        return text
    inner = r.get("content")
    parts: list[dict[str, Any]] = []
    if isinstance(inner, list):
        for b in inner:
            if isinstance(b, str) and b:
                parts.append({"type": "text", "text": b})
            elif _is_block(b, "text") and b.get("text"):
                parts.append(_text_part(b["text"], b))
    elif isinstance(inner, str) and inner:
        parts.append({"type": "text", "text": inner})
    if not parts:
        parts.append({"type": "text", "text": text or " "})
    own = _marker(r)
    if own is not None:
        parts[-1] = {**parts[-1], "cache_control": own}
    return parts


def anthropic_to_body(
    req: dict[str, Any], *, images: bool = False, cache: bool = False, system_turns: bool = False
) -> dict[str, Any]:
    """Anthropic Messages request -> the OpenAI-ish body the rest of the gateway understands,
    so routing and history are shared rather than forked.

    Reconciled here: content blocks flattened to strings (clean_history requires str and
    would otherwise drop every turn); the top-level ``system`` carried through as a real
    system prompt (returned under ``body["system"]``, merged with the house prompt at the
    worker call; it must not be faked as a first user turn, which the worker reads as
    conversation); and tool_use / tool_result blocks converted to OpenAI's tool_calls /
    role="tool" shape. That last one carries tool_call_id, without which a model cannot
    match a result to the call it made and a tool loop cannot proceed.

    With ``images`` (a NAMED model's list only: the router's request is left exactly as it
    was), a user or assistant turn holding image blocks keeps them, as OpenAI content parts
    in their original order: text parts and ``image_url`` parts (``_image_part``). Images
    inside a ``tool_result`` stay dropped (a tool message carries text only).

    With ``cache`` (a NAMED model's list too; 2026-12-05), ``cache_control`` markers are
    kept where the OpenAI shape has a place for them: on text and image parts of user and
    assistant turns (such a turn is sent as parts), and on a tool result (its content sent
    as text parts, the block's own marker on the last). A marker on a ``tool_use`` block has
    no place in OpenAI ``tool_calls`` and is not carried (a later marker still caches the
    whole prefix up to it, the tool call included).

    With ``system_turns`` (a NAMED model's list; 2026-12-05, review of 2dae554), a
    ``role: "system"`` entry in ``messages`` (the Messages API's ``SystemMessageParam``,
    which Claude Code sends mid-conversation for its reminders) is carried IN PLACE as an
    OpenAI system message, its text (parts with their markers when ``cache``). Without it
    (the router's list), it is left out as before."""
    msgs: list[dict[str, Any]] = []
    sys_prompt = anthropic_text(req.get("system") or "").strip()
    for m in req.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "system" and system_turns:
            content = m.get("content")
            if isinstance(content, list) and cache and has_cache_control(content):
                parts = [
                    _text_part(b.get("text"), b)
                    for b in content
                    if _is_block(b, "text") and b.get("text")
                ]
                if parts:
                    msgs.append({"role": "system", "content": parts})
            else:
                text = anthropic_text(content)
                if text.strip():
                    msgs.append({"role": "system", "content": text})
            continue
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        blocks = content if isinstance(content, list) else []
        calls = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
        text = anthropic_text(content)

        marked = cache and has_cache_control([b for b in blocks if not _is_block(b, "tool_result")])
        if role == "assistant" and calls:
            content: Any = text or None
            if marked:
                content = [
                    _text_part(b.get("text"), b)
                    for b in blocks
                    if _is_block(b, "text") and b.get("text")
                ] or None
            msgs.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "id": c.get("id"),
                            "type": "function",
                            "function": {
                                "name": c.get("name") or "",
                                "arguments": json.dumps(c.get("input") or {}),
                            },
                        }
                        for c in calls
                    ],
                }
            )
        elif (images and any(_is_block(b, "image") for b in blocks)) or marked:
            parts: list[dict[str, Any]] = []
            for b in blocks:
                if isinstance(b, str) and b:
                    parts.append({"type": "text", "text": b})
                elif _is_block(b, "text") and b.get("text"):
                    parts.append(
                        _text_part(b.get("text"), b)
                        if cache
                        else {"type": "text", "text": b.get("text")}
                    )
                elif _is_block(b, "image") and images:
                    part = _image_part(b)
                    if part is not None:
                        cc = _marker(b) if cache else None
                        parts.append(part if cc is None else {**part, "cache_control": cc})
            if parts:
                msgs.append({"role": role, "content": parts})
        elif text.strip():
            msgs.append({"role": role, "content": text})

        moved: list[dict[str, Any]] = []
        for r in results:
            content = _tool_result_content(r, cache=cache)
            images_here = _result_images(r) if images else []
            if images_here:
                # A tool message carries text only on the suppliers' OpenAI wire: the
                # images move to a user message right after the tool messages, in order,
                # and the tool result says so (2026-12-05, review of ba2fb42: Claude Code's
                # Read of an image). Each is counted like any image (``media_counts``).
                note = (
                    f"[{len(images_here)} image(s) from this tool result follow in the next "
                    "message]"
                )
                if isinstance(content, list):
                    content = [*content, {"type": "text", "text": note}]
                else:
                    content = f"{content}\n{note}" if content else note
                moved += images_here
            msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": r.get("tool_use_id") or "",
                    "content": content,
                }
            )
        if moved:
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[images from the tool results above]"},
                        *moved,
                    ],
                }
            )
    out: dict[str, Any] = {"messages": msgs}
    if sys_prompt:
        out["system"] = sys_prompt
    return out


def anthropic_request_body(raw: dict[str, Any]) -> dict[str, Any]:
    """A full Anthropic request -> the shared body: ``anthropic_to_body`` plus the fields the
    shared path reads. Carried across one by one, never by merging the raw body, so an
    Anthropic-only field cannot reach OpenAI-shaped handling."""
    body = anthropic_to_body(raw)
    body["stream"] = bool(raw.get("stream"))
    body["max_tokens"] = raw.get("max_tokens")
    body["temperature"] = raw.get("temperature")
    if raw.get("tools"):
        body["tools"] = anthropic_tools_to_openai(raw.get("tools"))
    # The generation parameters, each in the shared (OpenAI) spelling (2026-11-29: they
    # were dropped on this endpoint before; ``stop_sequences`` most visibly).
    if raw.get("stop_sequences") is not None:
        body["stop"] = raw.get("stop_sequences")
    for key in ("top_p", "top_k"):
        if raw.get(key) is not None:
            body[key] = raw.get(key)
    choice = raw.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        body["tool_choice"] = {
            "auto": "auto",
            "any": "required",
            "none": "none",
        }.get(str(kind)) or (
            {"type": "function", "function": {"name": choice.get("name")}}
            if kind == "tool"
            else choice
        )
        if choice.get("disable_parallel_tool_use") is True:
            body["parallel_tool_calls"] = False
    thinking, effort = raw.get("thinking"), (raw.get("output_config") or {})
    if isinstance(effort, dict) and effort.get("effort") is not None:
        body["reasoning"] = {"effort": effort.get("effort")}
    elif isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive"):
        body["reasoning"] = {"enabled": True}
        if thinking.get("budget_tokens") is not None:
            body["_thinking_budget_not_carried"] = True
    elif isinstance(thinking, dict) and thinking.get("type") == "disabled":
        body["reasoning"] = {"effort": "none"}
    # Image blocks: the shared ``messages`` stay text-only (the router's request, as
    # before); a named model is sent ``_named_messages``, the same list with the images
    # kept as ``image_url`` parts. Document blocks, and an image whose source is neither
    # base64 nor a URL, are flagged: a named model refuses them clearly (``read_params``).
    blocks = list(_top_blocks(raw.get("messages")))
    # Prompt caching (2026-12-05): a named model's list keeps the buyer's ``cache_control``
    # markers (``anthropic_to_body(cache=True)``), its system prompt as marked parts
    # (``_named_system``), and a top-level ``cache_control`` (Anthropic's automatic
    # caching) as ``_cache_control``. The router's ``messages`` stay text, as before.
    marked = has_cache_control(raw.get("messages"))
    in_results = any(_result_images(b) for b in blocks if _is_block(b, "tool_result"))
    system_turns = any(
        isinstance(m, dict) and m.get("role") == "system" for m in raw.get("messages") or ()
    )
    if any(_is_block(b, "image") for b in blocks) or marked or in_results or system_turns:
        body["_named_messages"] = anthropic_to_body(
            raw, images=True, cache=True, system_turns=True
        )["messages"]
        if any(_is_block(b, "image") and _image_part(b) is None for b in blocks):
            body["_image_source"] = True
    parts = system_parts(raw.get("system"))
    if parts is not None:
        body["_named_system"] = parts
    if isinstance(raw.get("cache_control"), dict):
        body["_cache_control"] = dict(raw["cache_control"])
    if any(_is_block(b, "document") for b in blocks):
        body["_document_blocks"] = True
    return body


def _is_block(b: Any, kind: str) -> bool:
    return isinstance(b, dict) and b.get("type") == kind


def _top_blocks(messages: Any) -> Iterable[Any]:
    """Every content block of every user or assistant message (not inside tool results)."""
    for m in messages or ():
        content = m.get("content") if isinstance(m, dict) else None
        if (
            isinstance(m, dict)
            and m.get("role") in ("user", "assistant")
            and isinstance(content, list)
        ):
            yield from content


def _result_images(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The image blocks inside a ``tool_result``, as ``image_url`` parts (in order; an
    image with no usable source is left out)."""
    inner = result.get("content")
    out = []
    for b in inner if isinstance(inner, list) else ():
        if _is_block(b, "image"):
            part = _image_part(b)
            if part is not None:
                out.append(part)
    return out


def _image_part(block: dict[str, Any]) -> dict[str, Any] | None:
    """An Anthropic image block -> an OpenAI ``image_url`` part: a ``base64`` source as a
    ``data:`` URL, a ``url`` source as its URL. None for any other source (a Files API
    ``file_id``: there is nothing here to send)."""
    src = block.get("source")
    if not isinstance(src, dict):
        return None
    if src.get("type") == "base64":
        media, data = src.get("media_type"), src.get("data")
        if isinstance(media, str) and media and isinstance(data, str) and data:
            return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{data}"}}
        return None
    if src.get("type") == "url" and isinstance(src.get("url"), str) and src.get("url"):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    return None


# ---- non-streaming response -----------------------------------------------------


def message_id(request_id: str) -> str:
    return "msg_" + request_id.removeprefix("req_")


# The provider's finish reason (internal, OpenAI's vocabulary) as Anthropic names it.
_STOP_REASONS = {
    "length": "max_tokens",
    "content_filter": "refusal",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "stop": "end_turn",
    # The upstream ended the answer in its own error part way (2026-12-15). Anthropic's
    # names have no error reason; ``refusal`` is the one that says the provider stopped
    # the output before a normal end, never ``end_turn``.
    "error": "refusal",
}


def stop_reason(
    tool_calls: Sequence[Any] | None,
    upstream: str | None = None,
    stop_sequence: str | None = None,
) -> str:
    """The provider's finish reason in Anthropic's names (``max_tokens`` for ``length``,
    ``refusal`` for a content filter), never rewritten; ``tool_use`` when the turn ended in
    tool calls (the signal every agent harness branches on); ``stop_sequence`` when it
    ended at one of the buyer's stop sequences (``stop_sequence`` not None: the provider
    said so); else ``end_turn``."""
    if upstream == "stop" and stop_sequence is not None and not tool_calls:
        return "stop_sequence"
    mapped = _STOP_REASONS.get(upstream or "")
    if mapped is not None and not (tool_calls and mapped == "end_turn"):
        return mapped
    return "tool_use" if tool_calls else "end_turn"


def usage_fields(usage: Any) -> dict[str, Any]:
    """Anthropic's usage fields from internal usage, as Anthropic reports them: its
    ``input_tokens`` excludes cache reads (``cache_read_input_tokens``) and cache writes
    (``cache_creation_input_tokens``, 2026-12-05); when some were written, ``cache_creation``
    splits them by lifetime (``ephemeral_5m_input_tokens``, ``ephemeral_1h_input_tokens``),
    its sum equal to ``cache_creation_input_tokens``."""
    cached = int(usage.cached_tokens)
    written = int(getattr(usage, "cache_write_tokens", 0) or 0)
    hour = int(getattr(usage, "cache_write_1h_tokens", 0) or 0)
    out: dict[str, Any] = {
        "input_tokens": max(0, int(usage.input_tokens) - cached - written),
        "output_tokens": int(usage.output_tokens),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": written,
    }
    if written:
        out["cache_creation"] = {
            "ephemeral_5m_input_tokens": written - hour,
            "ephemeral_1h_input_tokens": hour,
        }
    return out


def anthropic_message(
    request_id: str,
    text: str,
    meta: dict[str, Any],
    *,
    finish_reason: str | None = None,
    usage: Any = None,
    stop_sequence: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """The non-streaming Messages envelope.

    ``model`` reports the model that ACTUALLY answered: its id (the answer handler's
    ``answered_model``), else ``meta["final_model"]``; never the ``fugal/auto`` that was
    requested (2026-12-04; it was ``fugal/<final_model>``). Tool calls come from
    ``meta["tool_calls"]`` (the supplier's OpenAI shape) and follow the text block.
    Content is never empty."""
    calls = openai_calls_to_anthropic(meta.get("tool_calls"))
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    content.extend(calls)
    if not content:
        content.append({"type": "text", "text": ""})
    reason = stop_reason(calls, finish_reason, stop_sequence)
    return {
        "id": message_id(request_id),
        "type": "message",
        "role": "assistant",
        "model": model or str(meta.get("final_model") or "fugal/auto"),
        "content": content,
        "stop_reason": reason,
        "stop_sequence": (stop_sequence or None) if reason == "stop_sequence" else None,
        "usage": (
            usage_fields(usage)
            if usage is not None
            else {
                "input_tokens": int(meta.get("input_tokens") or 0),
                "output_tokens": int(meta.get("output_tokens") or 0),
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            }
        ),
        "fugal": meta,
    }


# ---- stream events --------------------------------------------------------------


def message_start(request_id: str, model: str = "fugal/auto") -> dict[str, Any]:
    return {
        "type": "message_start",
        "message": {
            "id": message_id(request_id),
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }


def content_block_start(index: int, block: dict[str, Any] | None = None) -> dict[str, Any]:
    """Open block ``index``. Default is the empty text block."""
    return {
        "type": "content_block_start",
        "index": index,
        "content_block": block if block is not None else {"type": "text", "text": ""},
    }


def tool_use_block_start(index: int, tool_use_id: str, name: str) -> dict[str, Any]:
    """Open a tool_use block; its arguments arrive in ``input_json_delta`` events."""
    return content_block_start(
        index, {"type": "tool_use", "id": tool_use_id, "name": name, "input": {}}
    )


def content_block_delta(index: int, delta: dict[str, Any]) -> dict[str, Any]:
    return {"type": "content_block_delta", "index": index, "delta": delta}


def text_delta(index: int, text: str) -> dict[str, Any]:
    return content_block_delta(index, {"type": "text_delta", "text": text})


def input_json_delta(index: int, partial_json: str) -> dict[str, Any]:
    return content_block_delta(index, {"type": "input_json_delta", "partial_json": partial_json})


def content_block_stop(index: int) -> dict[str, Any]:
    return {"type": "content_block_stop", "index": index}


def ping(stage_event: dict[str, Any] | None = None) -> dict[str, Any]:
    """A ``ping``. Anthropic has no "still working" event, so the route and worker stage
    events ride on ping (every client must tolerate and ignore it) as ``fugal: <event>``."""
    ev: dict[str, Any] = {"type": "ping"}
    if stage_event is not None:
        ev["fugal"] = stage_event
    return ev


def tool_use_events(tool_calls: Iterable[Any] | None, start_index: int = 1) -> list[dict[str, Any]]:
    """Events for tool calls, which follow the text block as their own indexed blocks.

    Each call is start, ONE ``input_json_delta`` carrying the whole argument object, stop.
    The complete JSON is in hand; chunking it would invent a stream that did not happen."""
    events: list[dict[str, Any]] = []
    for i, blk in enumerate(openai_calls_to_anthropic(list(tool_calls or [])), start=start_index):
        events.append(tool_use_block_start(i, blk["id"], blk["name"]))
        events.append(input_json_delta(i, json.dumps(blk["input"])))
        events.append(content_block_stop(i))
    return events


def message_delta(
    stop_reason_: str,
    output_tokens: int,
    meta: dict[str, Any] | None = None,
    *,
    usage: Any = None,
    stop_sequence: str | None = None,
) -> dict[str, Any]:
    """The closing ``message_delta``: stop reason (with the matched ``stop_sequence`` when
    it is one and the text is known), the usage (all of Anthropic's fields when the usage
    is given: the input is known only at the end here), ``fugal: <meta>``."""
    matched = (stop_sequence or None) if stop_reason_ == "stop_sequence" else None
    ev: dict[str, Any] = {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason_, "stop_sequence": matched},
        "usage": (
            usage_fields(usage)
            if usage is not None
            else {
                "input_tokens": int((meta or {}).get("input_tokens") or 0),
                "output_tokens": int(output_tokens),
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            }
        ),
    }
    if meta is not None:
        ev["fugal"] = meta
    return ev


def message_stop() -> dict[str, Any]:
    return {"type": "message_stop"}
