"""OpenAI Chat Completions: shared request helpers and response / chunk builders.

``client_system_from_body``, ``clean_history`` and ``routing_query`` are ported from
fugal-core (``fugal/serve.py``, Apache-2.0, see NOTICE). They serve both shapes, because
``anthropic_to_body`` turns a Messages request into the same OpenAI-ish body.

Chunks are plain dicts; frame them with ``sse.data_frame``. Shapes are frozen in
``tests/fixtures/web/chat_nonstream.json`` and ``chat_stream.json``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fugal_gateway.wire.anthropic import anthropic_text
from fugal_gateway.wire.sse import DONE

# ---- request side ---------------------------------------------------------------


def client_system_from_body(body: dict[str, Any]) -> str:
    """The caller's own system prompt, pulled from wherever their client shape put it: a
    top-level ``system`` field (Anthropic, set by anthropic_to_body) or system-role messages
    (OpenAI). List-shaped content is flattened (OpenAI content parts use the same
    {"type":"text"} block shape Anthropic does). Joined into one string so it can be
    appended to the house prompt rather than silently dropped."""
    if body.get("system"):
        return body["system"]
    parts = []
    for m in body.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "system":
            c = anthropic_text(m.get("content"))
            if c and c.strip():
                parts.append(c)
    return "\n\n".join(parts)


def clean_history(
    body: dict[str, Any], max_msgs: int = 12, max_chars: int = 24000
) -> list[dict[str, str]]:
    """Sanitize a chat request's messages[:-1] into a worker-safe history list:
    only user/assistant text turns (content parts flattened), each capped, oldest
    dropped past the budget."""
    hist: list[dict[str, str]] = []
    for m in (body.get("messages") or [])[:-1]:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if isinstance(content, list):
            content = anthropic_text(content)  # OpenAI parts share the text-block shape
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            hist.append({"role": role, "content": content[:8000]})
    hist = hist[-max_msgs:]
    while hist and sum(len(m["content"]) for m in hist) > max_chars:
        hist.pop(0)
    return hist


def routing_query(messages: Sequence[Any] | None, fallback: str = "") -> str:
    """What the ROUTER reads: the latest user turn with non-empty text.

    Never a tool result and never assistant text: the head was fit on user questions,
    and on a tool-loop continuation the last message is a tool RESULT (a directory
    listing, file contents), which the head cannot score. Routing on the originating
    user turn instead also makes the decision deterministic across a whole tool loop:
    same turn, same hidden state, same worker (sticky routing with no state)."""
    for m in reversed(messages or []):
        if isinstance(m, dict) and m.get("role") == "user":
            t = anthropic_text(m.get("content"))
            if t and t.strip():
                return t
    return fallback


# ---- non-streaming response -----------------------------------------------------


# The finish reasons passed to the buyer as the provider gave them (the gateway's internal
# vocabulary is OpenAI's; the native readers map Anthropic and Gemini reasons onto it).
# ``error``: the upstream ended the answer in its own error part way (OpenRouter's
# normalized reason, e.g. after Google's RECITATION filter; 2026-12-15): never reported as
# a normal ``stop``.
FINISH_REASONS = frozenset(
    {"stop", "length", "tool_calls", "content_filter", "function_call", "error"}
)


def chat_finish_reason(tool_calls: Sequence[Any] | None, upstream: str | None = None) -> str:
    """The provider's finish reason when it gave a known one, never rewritten (``length``
    stays ``length``); a turn that ended in tool calls with a plain ``stop`` is
    ``tool_calls``; without one, ``tool_calls`` or ``stop`` as before."""
    if upstream in FINISH_REASONS and not (tool_calls and upstream == "stop"):
        return upstream
    return "tool_calls" if tool_calls else "stop"


def usage_object(usage: Any) -> dict[str, Any]:
    """The standard Chat Completions ``usage`` from internal usage (``prompt_tokens`` counts
    the whole prompt, cache reads and writes included; ``prompt_tokens_details.
    cached_tokens`` says how many were read from cache, and, only when some were,
    ``cache_write_tokens`` how many were written to it: OpenRouter's name for it, an extra
    field the OpenAI SDKs keep; 2026-12-05)."""
    prompt, completion = int(usage.input_tokens), int(usage.output_tokens)
    details: dict[str, Any] = {"cached_tokens": int(usage.cached_tokens)}
    written = int(getattr(usage, "cache_write_tokens", 0) or 0)
    if written:
        details["cache_write_tokens"] = written
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": details,
    }


class _MetaUsage:
    def __init__(self, meta: dict[str, Any]) -> None:
        self.input_tokens = int(meta.get("input_tokens") or 0)
        self.output_tokens = int(meta.get("output_tokens") or 0)
        self.cached_tokens = 0


def _meta_usage(meta: dict[str, Any]) -> _MetaUsage:
    return _MetaUsage(meta)


def chat_completion(
    request_id: str,
    text: str,
    meta: dict[str, Any],
    *,
    finish_reason: str | None = None,
    usage: Any = None,
    model: str | None = None,
) -> dict[str, Any]:
    """The non-streaming chat envelope.

    ``id`` is ``req_<request id>``; ``model`` is the id of the model that answered (the
    answer handler's ``answered_model``: a named model's id, or the router pick's model
    without its setting), else ``meta["final_model"]`` (2026-12-04; it was
    ``openfugu2/<final_model>``). Tool calls come from ``meta["tool_calls"]`` and ride on
    the message; ``content`` is null when the text is empty (as the old server sent it).
    ``finish_reason`` is the provider's; ``usage`` (additive, 2026-11-28) the standard
    object."""
    tcalls = meta.get("tool_calls") or []
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if tcalls:
        message["tool_calls"] = tcalls
    out: dict[str, Any] = {
        "id": "req_" + request_id.removeprefix("req_"),
        "object": "chat.completion",
        "model": model or str(meta["final_model"]),
        "choices": [
            {
                "index": 0,
                "finish_reason": chat_finish_reason(tcalls, finish_reason),
                "message": message,
            }
        ],
    }
    out["usage"] = usage_object(usage if usage is not None else _meta_usage(meta))
    out["fugal"] = meta
    return out


# ---- stream chunks --------------------------------------------------------------

# A chunk's ``model`` when the caller names none (the answer handler always names the model
# that answers: ``answered_model``; it was the constant ``fugu2`` until 2026-12-04).
CHUNK_MODEL = "fugal/auto"


def chunk_id(request_id: str) -> str:
    return "chatcmpl-" + request_id.removeprefix("req_")


def chat_chunk(
    request_id: str,
    delta: dict[str, Any],
    *,
    finish_reason: str | None = None,
    fugal: dict[str, Any] | None = None,
    model: str = CHUNK_MODEL,
) -> dict[str, Any]:
    """One ``chat.completion.chunk``. ``fugal`` is the optional extension object; ``model``
    the id of the model that answers (the same on every chunk of a stream)."""
    o: dict[str, Any] = {
        "id": chunk_id(request_id),
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if fugal:
        o["fugal"] = fugal
    return o


def chat_role_chunk(request_id: str, *, model: str = CHUNK_MODEL) -> dict[str, Any]:
    """The first chunk: the assistant role and empty content."""
    return chat_chunk(request_id, {"role": "assistant", "content": ""}, model=model)


def chat_text_chunk(request_id: str, text: str, *, model: str = CHUNK_MODEL) -> dict[str, Any]:
    return chat_chunk(request_id, {"content": text}, model=model)


def chat_stage_chunk(
    request_id: str, event: dict[str, Any], *, model: str = CHUNK_MODEL
) -> dict[str, Any]:
    """A stage event rides on a chunk with an empty delta, as ``fugal: {"stage": <event>}``."""
    return chat_chunk(request_id, {}, fugal={"stage": event}, model=model)


def chat_tool_calls_chunk(
    request_id: str, tool_calls: Sequence[dict[str, Any]], *, model: str = CHUNK_MODEL
) -> dict[str, Any]:
    """Tool calls in one delta. Each gets an ``index`` if it has none: the OpenAI SDKs
    accumulate streamed calls by it (the old server omitted it)."""
    calls = [c if "index" in c else {"index": i, **c} for i, c in enumerate(tool_calls)]
    return chat_chunk(request_id, {"tool_calls": calls}, model=model)


def chat_final_chunk(
    request_id: str,
    meta: dict[str, Any],
    *,
    finish_reason: str | None = None,
    model: str = CHUNK_MODEL,
) -> dict[str, Any]:
    """The last chunk: empty delta, the provider's finish reason, ``fugal: {"meta": ...}``."""
    return chat_chunk(
        request_id,
        {},
        finish_reason=chat_finish_reason(meta.get("tool_calls"), finish_reason),
        fugal={"meta": meta},
        model=model,
    )


def chat_usage_chunk(request_id: str, usage: Any, *, model: str = CHUNK_MODEL) -> dict[str, Any]:
    """The usage chunk a buyer asks for with ``stream_options.include_usage``: empty
    ``choices`` and the standard ``usage``, after the final chunk, before ``[DONE]``."""
    return {
        "id": chunk_id(request_id),
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [],
        "usage": usage_object(usage),
    }


def chat_done() -> bytes:
    """The ``data: [DONE]`` frame that ends a chat stream (and only a chat stream)."""
    return DONE
