"""Anthropic Messages, outbound: the internal request INTO a Messages body, and Anthropic's
answer (streamed events or one whole message) back into ``Delta``s.

``wire/anthropic.py`` is the other direction (a buyer's Messages request into the internal
OpenAI-shaped form). The request converter here is its inverse for text, the system prompt,
tool definitions, tool calls and tool results; ``tests/wire/test_outbound_anthropic.py``
checks the round trip.

The request
-----------
- Every ``system`` (and ``developer``) message, wherever it sits, is joined with blank
  lines into the top-level ``system`` string: Anthropic has no system role in ``messages``.
- ``user`` text stays text. OpenAI content parts become blocks: text parts as text blocks,
  ``image_url`` parts as image blocks (a ``data:`` URL as base64, any other URL by
  reference). Other parts are dropped.
- ``assistant`` turns with ``tool_calls`` become a text block (if any text) followed by
  ``tool_use`` blocks whose ``input`` is the parsed arguments object. Arguments that are not
  a JSON object are sent as ``{}``: Anthropic requires an object, and the turn must still
  carry the call so its result can be linked to it.
- consecutive ``tool`` messages become ONE user turn of ``tool_result`` blocks, in order
  (every result for a turn must be in the user turn right after it).
- Turns with no text (whitespace only) and no blocks are dropped: Anthropic refuses empty
  text. A final assistant turn (a prefill) loses trailing whitespace, which Anthropic also
  refuses.
- Tool ids are kept when they fit Anthropic's id alphabet (``[A-Za-z0-9_-]``); other
  characters become ``_``, the same way for the call and its result, so they stay linked.
- ``tools`` (OpenAI function definitions) become ``{name, description, input_schema}``;
  ``tool_choice`` maps ``auto``/``none``/``required``/a named function to ``auto``/``none``/
  ``any``/``tool``.
- ``temperature`` is clamped to Anthropic's range [0, 1] (OpenAI's goes to 2).
- From ``extra`` (already filtered by the caller's allowlist): ``stop`` becomes
  ``stop_sequences``; ``top_p`` and ``top_k`` pass through. Everything else is dropped.

The answer
----------
Text and tool calls come out in the internal OpenAI streaming shape: a tool call opens with
``{"index", "id", "type": "function", "function": {"name", "arguments": ""}}`` and its
arguments follow as ``{"index", "function": {"arguments": <piece>}}`` fragments. ``index``
counts tool calls only (Anthropic's block index counts every block). Thinking blocks and
server-tool blocks are skipped: the internal shape has no place for them.

Usage. Anthropic reports ``input_tokens`` WITHOUT the cached part, and the cached part in
two fields: ``cache_read_input_tokens`` (served from the cache, billed cheaper) and
``cache_creation_input_tokens`` (written to the cache, billed at or above the normal input
rate). The internal ``Usage`` counts the whole prompt in ``input_tokens``, so:

    input_tokens  = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
    cached_tokens = cache_read_input_tokens
    output_tokens = output_tokens

Cache creation is counted as a cache WRITE (2026-12-05: ``cache_write_tokens``, the 1-hour
part from ``cache_creation.ephemeral_1h_input_tokens``), priced at the row's write rates
(the input rate where a row states none). The
relay's receipt signs Anthropic's raw ``input_tokens``/``output_tokens`` instead, so
``receipt_usage()`` gives those raw numbers for comparing against a receipt.

Stop reasons map to the internal (OpenAI) vocabulary: ``end_turn``, ``stop_sequence`` and
``pause_turn`` -> ``stop``; ``max_tokens`` and ``model_context_window_exceeded`` ->
``length``; ``tool_use`` -> ``tool_calls``; ``refusal`` -> ``content_filter``; anything else
-> ``stop``. A ``stop_sequence`` end keeps its matched text on the DONE delta
(``Delta.stop_sequence``), so /v1/messages answers ``stop_sequence`` again.

Errors are the masked messages of ``suppliers/base.py``; an upstream error text is never
copied into a delta.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Delta, DeltaKind, UpstreamRequest
from fugal_gateway.suppliers.base import (
    MSG_BAD_RESPONSE,
    MSG_INTERRUPTED,
    MSG_UNVERIFIED_END,
    MSG_UPSTREAM_ERROR,
    error_delta,
    reasoning_delta,
)
from fugal_gateway.wire.anthropic import anthropic_text

ANTHROPIC_VERSION = "2023-06-01"
WIRE = "anthropic"

STOP_REASONS: Mapping[str, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}

_ID_BAD = re.compile(r"[^A-Za-z0-9_-]")
_DATA_URL = re.compile(r"data:([\w.+-]+/[\w.+-]+);base64,(.*)", re.S)


def finish_reason(stop_reason: Any) -> str | None:
    """Anthropic's ``stop_reason`` in the internal vocabulary; None when it is absent."""
    if not isinstance(stop_reason, str) or not stop_reason:
        return None
    return STOP_REASONS.get(stop_reason, "stop")


def matched_stop(obj: Mapping[str, Any]) -> str | None:
    """For a ``stop_sequence`` end (Anthropic's ``stop_reason``), the matched text (or ""
    when absent); None for any other end."""
    if obj.get("stop_reason") != "stop_sequence":
        return None
    value = obj.get("stop_sequence")
    return value if isinstance(value, str) else ""


def tool_id(raw: Any, fallback: str) -> str:
    """A tool id Anthropic accepts (``[A-Za-z0-9_-]+``)."""
    s = raw if isinstance(raw, str) and raw else fallback
    return _ID_BAD.sub("_", s)[:128]


# --------------------------------------------------------------------------- the request


def _blocks(content: Any) -> list[dict[str, Any]]:
    """OpenAI message content -> Anthropic content blocks (text and images only)."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    out: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if isinstance(part, str):
            if part.strip():
                out.append({"type": "text", "text": part})
            continue
        if not isinstance(part, Mapping):
            continue
        kind = part.get("type")
        cc = part.get("cache_control")
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                block: dict[str, Any] = {"type": "text", "text": text}
                if isinstance(cc, Mapping):
                    block["cache_control"] = dict(cc)  # a prompt-cache marker, as given
                out.append(block)
        elif kind == "image_url":
            ref = part.get("image_url")
            url = ref.get("url") if isinstance(ref, Mapping) else ref
            if not isinstance(url, str) or not url:
                continue
            m = _DATA_URL.fullmatch(url)
            if m:
                source = {"type": "base64", "media_type": m.group(1), "data": m.group(2)}
            else:
                source = {"type": "url", "url": url}
            image: dict[str, Any] = {"type": "image", "source": source}
            if isinstance(cc, Mapping):
                image["cache_control"] = dict(cc)
            out.append(image)
    return out


def _simplify(blocks: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """One text block -> a bare string (the plainest valid form); otherwise the blocks. A
    block carrying a prompt-cache marker stays a block (the string form has no place for
    it)."""
    if len(blocks) == 1 and blocks[0]["type"] == "text" and "cache_control" not in blocks[0]:
        return blocks[0]["text"]
    return blocks


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        obj = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _tool_result_text(content: Any) -> str:
    return anthropic_text(content) if not isinstance(content, str) else content


def convert_messages(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[str | list[dict[str, Any]], list[dict[str, Any]]]:
    """(system, Anthropic ``messages``) from OpenAI-shaped messages. The system is text,
    or (when a system part carries a prompt-cache marker) text blocks keeping the markers."""
    system: list[str] = []
    system_blocks: list[dict[str, Any]] = []
    marked_system = False
    out: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []  # tool_result blocks waiting to become one user turn
    n_calls = 0

    def flush_results() -> None:
        if results:
            out.append({"role": "user", "content": list(results)})
            results.clear()

    for m in messages:
        if not isinstance(m, Mapping):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            text = anthropic_text(m.get("content"))
            if text.strip():
                system.append(text)
            blocks = _blocks(m.get("content"))
            system_blocks.extend(blocks)
            marked_system = marked_system or any("cache_control" in b for b in blocks)
            continue
        if role == "tool":
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": tool_id(m.get("tool_call_id"), "toolu_missing"),
            }
            content = m.get("content")
            marked = _blocks(content) if isinstance(content, list) else []
            if any("cache_control" in b for b in marked):
                block["content"] = [b for b in marked if b["type"] == "text"]
            else:
                text = _tool_result_text(content)
                if text:
                    block["content"] = text
            results.append(block)
            continue
        flush_results()
        if role == "assistant":
            blocks = _blocks(m.get("content"))
            calls = m.get("tool_calls")
            for c in calls if isinstance(calls, list) else []:
                c = c if isinstance(c, Mapping) else {}
                fn = c.get("function") if isinstance(c.get("function"), Mapping) else {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": tool_id(c.get("id"), f"toolu_fugal_{n_calls}"),
                        "name": fn.get("name") or "",
                        "input": _arguments(fn.get("arguments")),
                    }
                )
                n_calls += 1
            if blocks:
                out.append({"role": "assistant", "content": _simplify(blocks)})
        elif role == "user":
            blocks = _blocks(m.get("content"))
            if blocks:
                out.append({"role": "user", "content": _simplify(blocks)})
    flush_results()

    if out and out[-1]["role"] == "assistant":  # a prefill may not end in whitespace
        last = out[-1]
        if isinstance(last["content"], str):
            last["content"] = last["content"].rstrip()
        elif last["content"] and last["content"][-1].get("type") == "text":
            last["content"][-1]["text"] = last["content"][-1]["text"].rstrip()
    if marked_system:
        return [b for b in system_blocks if b["type"] == "text"], out
    return "\n\n".join(system), out


def convert_tools(tools: Iterable[Any] | None) -> list[dict[str, Any]]:
    """OpenAI function definitions -> Anthropic tool definitions (inverse of
    ``wire.anthropic.anthropic_tools_to_openai``)."""
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, Mapping):
            continue
        fn = t.get("function") if t.get("type", "function") == "function" else None
        if not isinstance(fn, Mapping) or not fn.get("name"):
            continue
        tool: dict[str, Any] = {"name": fn["name"]}
        if fn.get("description"):
            tool["description"] = fn["description"]
        params = fn.get("parameters")
        tool["input_schema"] = (
            dict(params) if isinstance(params, Mapping) else {"type": "object", "properties": {}}
        )
        out.append(tool)
    return out


def convert_tool_choice(choice: Any) -> dict[str, Any] | None:
    if choice == "auto":
        return {"type": "auto"}
    if choice == "none":
        return {"type": "none"}
    if choice == "required":
        return {"type": "any"}
    if isinstance(choice, Mapping):
        fn = choice.get("function")
        if isinstance(fn, Mapping) and isinstance(fn.get("name"), str) and fn["name"]:
            return {"type": "tool", "name": fn["name"]}
    return None


def messages_body(model: str, req: UpstreamRequest) -> dict[str, Any]:
    """The Messages API body for ``req``, asking for ``model`` (the route's upstream model).
    ``req.extra`` must already be filtered to what the caller allows upstream."""
    system, messages = convert_messages(req.messages)
    body: dict[str, Any] = {"model": model, "max_tokens": req.max_tokens, "messages": messages}
    if system:
        body["system"] = system
    if req.stream:
        body["stream"] = True
    if req.temperature is not None:
        body["temperature"] = min(1.0, max(0.0, float(req.temperature)))
    tools = convert_tools(req.tools)
    if tools:
        body["tools"] = tools
        choice = convert_tool_choice(req.tool_choice)
        if choice is not None:
            body["tool_choice"] = choice
    stop = req.extra.get("stop")
    if isinstance(stop, str) and stop:
        body["stop_sequences"] = [stop]
    elif isinstance(stop, list) and all(isinstance(s, str) and s for s in stop) and stop:
        body["stop_sequences"] = list(stop)
    for key in ("top_p", "top_k"):
        v = req.extra.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool):
            body[key] = v
    top = req.extra.get("cache_control")
    if isinstance(top, Mapping):
        body["cache_control"] = dict(top)  # Anthropic's automatic caching, as the buyer sent it
    if req.extra.get("parallel_tool_calls") is False and tools:
        # Anthropic's spelling: one tool call per turn.
        choice = dict(body.get("tool_choice") or {"type": "auto"})
        choice["disable_parallel_tool_use"] = True
        body["tool_choice"] = choice
    return body


def request_headers() -> dict[str, str]:
    """Headers the Messages API needs besides content type, accept and the key (which the
    relay injects). ``anthropic-version`` is on the relay's forwarding allowlist."""
    return {"anthropic-version": ANTHROPIC_VERSION}


# --------------------------------------------------------------------------- the answer


def _count(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


@dataclass
class _Block:
    kind: str  # "text" | "tool" | "other"
    tool_index: int = -1
    args_sent: bool = False


class AnthropicReader:
    """Reads one Anthropic answer into deltas. Streamed: ``event(data)`` per SSE data
    payload, then ``end()`` at end of stream unless ``ended`` is already set. Whole:
    ``whole(raw)`` once. Exactly one DONE or ERROR comes out either way."""

    wire = WIRE

    def __init__(self, *, require_stop: bool = False) -> None:
        self.require_stop = require_stop
        self.model_echo: str | None = None
        self.finish_reason: str | None = None
        self.stop_sequence: str | None = None  # a stop_sequence end's matched text
        self.ended = False
        self.produced = False
        self._tokens: dict[str, int] = {}
        self._usage_sent = False
        self._blocks: dict[int, _Block] = {}
        self._tools = 0

    # ---- usage

    def _take_usage(self, u: Any) -> None:
        if not isinstance(u, Mapping):
            return
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
        ):
            v = _count(u.get(name))
            if v is not None:
                self._tokens[name] = v
        creation = u.get("cache_creation")
        if isinstance(creation, Mapping):
            v = _count(creation.get("ephemeral_1h_input_tokens"))
            if v is not None:
                self._tokens["ephemeral_1h_input_tokens"] = v

    def usage(self) -> Usage | None:
        """The internal usage (see the module docstring), or None if none was reported."""
        t = self._tokens
        if not t:
            return None
        read = t.get("cache_read_input_tokens", 0)
        written = t.get("cache_creation_input_tokens", 0)
        prompt = t.get("input_tokens", 0) + written + read
        return Usage(
            input_tokens=prompt,
            output_tokens=t.get("output_tokens", 0),
            cached_tokens=read,
            cache_write_tokens=written,
            cache_write_1h_tokens=min(t.get("ephemeral_1h_input_tokens", 0), written),
        )

    def receipt_usage(self) -> Usage | None:
        """What the relay signs (relay/clouds): the whole input, as ``usage()`` counts it."""
        return self.usage()

    def receipt_cache(self) -> tuple[int, int] | None:
        """(cache creation, cache read) input tokens as Anthropic reported them, which the
        relay signs beside the whole input; None before any usage arrived."""
        t = self._tokens
        if "input_tokens" not in t:
            return None
        return (
            int(t.get("cache_creation_input_tokens") or 0),
            int(t.get("cache_read_input_tokens") or 0),
        )

    def _usage_delta(self) -> list[Delta]:
        u = self.usage()
        if u is None:
            return []
        self._usage_sent = True
        return [Delta(kind=DeltaKind.USAGE, usage=u, model_echo=self.model_echo)]

    # ---- streamed

    def _out(self, ds: list[Delta]) -> list[Delta]:
        if ds:
            self.produced = True
        return ds

    def _error(self, text: str) -> list[Delta]:
        self.ended = True
        return [error_delta(text, retryable=not self.produced)]

    def _done(self) -> list[Delta]:
        self.ended = True
        return [
            Delta(
                kind=DeltaKind.DONE,
                model_echo=self.model_echo,
                finish_reason=self.finish_reason,
                stop_sequence=self.stop_sequence,
            )
        ]

    def _tool_open(self, idx: int, block: Mapping[str, Any]) -> list[Delta]:
        n = self._tools
        self._tools += 1
        b = _Block("tool", n)
        self._blocks[idx] = b
        out = [
            Delta(
                kind=DeltaKind.TOOL_CALL,
                tool_call={
                    "index": n,
                    "id": block.get("id") if isinstance(block.get("id"), str) else "",
                    "type": "function",
                    "function": {"name": str(block.get("name") or ""), "arguments": ""},
                },
                model_echo=self.model_echo,
            )
        ]
        start = block.get("input")
        if isinstance(start, Mapping) and start:
            out.append(self._args(b, json.dumps(start)))
        return out

    def _args(self, b: _Block, piece: str) -> Delta:
        b.args_sent = True
        return Delta(
            kind=DeltaKind.TOOL_CALL,
            tool_call={"index": b.tool_index, "function": {"arguments": piece}},
            model_echo=self.model_echo,
        )

    def event(self, data: bytes) -> list[Delta]:
        if self.ended:
            return []
        try:
            ev = json.loads(data)
        except ValueError:
            return []
        if not isinstance(ev, dict):
            return []
        kind = ev.get("type")
        if kind == "error" or (kind is None and ev.get("error")):
            return self._error(MSG_UPSTREAM_ERROR)
        if kind == "message_start":
            msg = ev.get("message") if isinstance(ev.get("message"), Mapping) else {}
            model = msg.get("model")
            if isinstance(model, str) and model and self.model_echo is None:
                self.model_echo = model
            self._take_usage(msg.get("usage"))
            return []
        idx = ev.get("index")
        idx = idx if isinstance(idx, int) and not isinstance(idx, bool) else -1
        if kind == "content_block_start":
            block = ev.get("content_block") if isinstance(ev.get("content_block"), Mapping) else {}
            if block.get("type") == "tool_use":
                return self._out(self._tool_open(idx, block))
            if block.get("type") == "text":
                self._blocks[idx] = _Block("text")
                text = block.get("text")
                if isinstance(text, str) and text:
                    return self._out(
                        [Delta(kind=DeltaKind.TEXT, text=text, model_echo=self.model_echo)]
                    )
                return []
            self._blocks[idx] = _Block("other")
            return []
        if kind == "content_block_delta":
            d = ev.get("delta") if isinstance(ev.get("delta"), Mapping) else {}
            b = self._blocks.get(idx)
            if d.get("type") == "text_delta" and (b is None or b.kind == "text"):
                text = d.get("text")
                if isinstance(text, str) and text:
                    return self._out(
                        [Delta(kind=DeltaKind.TEXT, text=text, model_echo=self.model_echo)]
                    )
                return []
            if d.get("type") == "thinking_delta":
                # Reasoning, as on the OpenAI wire: counted as work done, never relayed,
                # and not "produced" for the retry rule (the buyer has seen nothing).
                thought = d.get("thinking")
                if isinstance(thought, str) and thought:
                    return [reasoning_delta(thought, self.model_echo)]
                return []
            if d.get("type") == "input_json_delta" and b is not None and b.kind == "tool":
                piece = d.get("partial_json")
                if isinstance(piece, str) and piece:
                    return self._out([self._args(b, piece)])
            return []
        if kind == "content_block_stop":
            b = self._blocks.get(idx)
            if b is not None and b.kind == "tool" and not b.args_sent:
                return self._out([self._args(b, "{}")])  # a call with no input
            return []
        if kind == "message_delta":
            d = ev.get("delta") if isinstance(ev.get("delta"), Mapping) else {}
            fr = finish_reason(d.get("stop_reason"))
            if fr is not None:
                self.finish_reason = fr
                self.stop_sequence = matched_stop(d)
            self._take_usage(ev.get("usage"))
            return self._out(self._usage_delta())
        if kind == "message_stop":
            out = [] if self._usage_sent else self._usage_delta()
            return self._out(out + self._done())
        return []  # ping, and event types this reader does not know

    def end(self) -> list[Delta]:
        """End of stream without ``message_stop``: complete if the closing
        ``message_delta`` (with a stop reason) arrived, else cut. With ``require_stop``
        (miner relays) a stream without ``message_stop`` is always cut."""
        if self.ended:
            return []
        if self.require_stop:
            return self._error(MSG_UNVERIFIED_END)
        if self.finish_reason is not None:
            out = [] if self._usage_sent else self._usage_delta()
            return self._out(out + self._done())
        return self._error(MSG_INTERRUPTED)

    # ---- whole

    def whole(self, raw: bytes) -> list[Delta]:
        """A non-streamed Messages reply. One TEXT delta (text blocks joined), the tool
        calls, the usage, DONE."""
        self.ended = True
        try:
            obj = json.loads(raw)
        except ValueError:
            return [error_delta(MSG_BAD_RESPONSE, retryable=True)]
        if not isinstance(obj, dict) or obj.get("type") == "error" or obj.get("error"):
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=True)]
        content = obj.get("content")
        if not isinstance(content, list):
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=True)]
        model = obj.get("model")
        self.model_echo = model if isinstance(model, str) and model else None
        echo = self.model_echo
        out: list[Delta] = []
        text = "".join(
            b["text"]
            for b in content
            if isinstance(b, Mapping) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
        if text:
            out.append(Delta(kind=DeltaKind.TEXT, text=text, model_echo=echo))
        n = 0
        for b in content:
            if not isinstance(b, Mapping) or b.get("type") != "tool_use":
                continue
            args = b.get("input") if isinstance(b.get("input"), Mapping) else {}
            out.append(
                Delta(
                    kind=DeltaKind.TOOL_CALL,
                    tool_call={
                        "index": n,
                        "id": b.get("id") if isinstance(b.get("id"), str) else "",
                        "type": "function",
                        "function": {
                            "name": str(b.get("name") or ""),
                            "arguments": json.dumps(args),
                        },
                    },
                    model_echo=echo,
                )
            )
            n += 1
        self._take_usage(obj.get("usage"))
        out.extend(self._usage_delta())
        self.finish_reason = finish_reason(obj.get("stop_reason"))
        self.stop_sequence = matched_stop(obj)
        out.append(
            Delta(
                kind=DeltaKind.DONE,
                model_echo=echo,
                finish_reason=self.finish_reason,
                stop_sequence=self.stop_sequence,
            )
        )
        self.produced = True
        return out


__all__ = [
    "ANTHROPIC_VERSION",
    "STOP_REASONS",
    "AnthropicReader",
    "convert_messages",
    "convert_tool_choice",
    "convert_tools",
    "finish_reason",
    "messages_body",
    "request_headers",
    "tool_id",
]
