"""A fake OpenAI-compatible upstream for tests. Calls nothing, costs nothing.

Use it as an ``httpx.MockTransport`` handler::

    up = FakeUpstream(chunks=["Hel", "lo"], cost_text="0.1")
    client = httpx.AsyncClient(transport=up.transport())     # or pass up.transport()
    ...                                                       # to a supplier adapter
    up.requests[0].json["model"]          # what was sent
    up.requests[0].headers["authorization"]

or as an in-process ASGI app (``up.asgi_app()``, POST to any path ending in
``/chat/completions``) for tests that want a real server shape.

What it does, per call to ``POST .../chat/completions``:

- ``stream: true`` -> SSE: a role chunk, one chunk per item of ``chunks``, tool-call
  fragments for each of ``tool_calls`` (id and name first, then the arguments in two
  pieces), a finish chunk, the usage frame (``choices: []``) and ``data: [DONE]``.
- ``stream: false`` -> one chat.completion JSON body with the same content and usage.
- The model echo is ``model_echo``, or the request's model when that is None.
- The usage frame's cost is spliced in as RAW TEXT (``cost_text``, under ``cost_key``), so a
  value such as ``0.1`` reaches the client exactly as written.

Switches: ``statuses`` (HTTP statuses returned by the first calls, e.g. ``[429, 200]``),
``error_headers`` (e.g. ``{"retry-after": "2"}``) and ``error_body`` for those; ``cut_after``
(raise a transport error after that many content chunks); ``delay_s`` (before each chunk);
``usage_delay_s`` (before the usage frame); ``send_usage``; ``send_done``; ``reasoning``
(reasoning fragments streamed as ``delta.reasoning`` before the content; ``cut_after=0``
then cuts the stream after the reasoning, before any content); ``model_echo``
(a wrong echo); ``connect_error`` (raise ``httpx.ConnectError`` instead of answering, with
an optional message, to test that exception text never leaks).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_USAGE = {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}


@dataclass
class RecordedRequest:
    method: str
    url: str
    headers: dict[str, str]
    json: dict[str, Any]


@dataclass
class FakeUpstream:
    chunks: list[str] = field(default_factory=lambda: ["Hello", ", ", "world"])
    reasoning: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model_echo: str | None = None
    usage: dict[str, Any] | None = field(default_factory=lambda: dict(DEFAULT_USAGE))
    cost_text: str | None = "0.1"
    cost_key: str = "cost"
    finish_reason: str | None = None  # default: "tool_calls" if tool_calls else "stop"
    statuses: list[int] = field(default_factory=list)
    error_headers: dict[str, str] = field(default_factory=dict)
    error_body: bytes = b'{"error":{"message":"insufficient_quota on account acct_upstream"}}'
    cut_after: int | None = None
    delay_s: float = 0.0
    usage_delay_s: float = 0.0
    send_usage: bool = True
    send_done: bool = True
    # Raw SSE bytes written after the usage frame and before [DONE] (a relay's cut marker).
    tail: bytes = b""
    connect_error: str | None = None
    requests: list[RecordedRequest] = field(default_factory=list)
    # Per request: (usage, cost_text) from the request's JSON body, e.g. usage up to the
    # max_tokens it was sent. None: ``usage`` and ``cost_text`` for every request.
    per_request: Any = None

    # ---- public API

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @property
    def calls(self) -> int:
        return len(self.requests)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            RecordedRequest(request.method, str(request.url), dict(request.headers), body)
        )
        if self.connect_error is not None:
            raise httpx.ConnectError(self.connect_error, request=request)
        i = len(self.requests) - 1
        if i < len(self.statuses) and self.statuses[i] != 200:
            return httpx.Response(
                self.statuses[i], headers=self.error_headers, content=self.error_body
            )
        model = self.model_echo if self.model_echo is not None else body.get("model", "")
        fake = self
        if self.per_request is not None:
            import dataclasses

            usage, cost = self.per_request(body)
            fake = dataclasses.replace(self, usage=usage, cost_text=cost, per_request=None)
            fake.requests = self.requests
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=fake._sse(model),
            )
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=fake._json_body(model)
        )

    def asgi_app(self):
        """The same behaviour as a Starlette app (statuses, chunks, usage, delays)."""
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import Response, StreamingResponse
        from starlette.routing import Route

        async def chat(request: Request):
            raw = await request.body()
            req = httpx.Request("POST", str(request.url), headers=request.headers, content=raw)
            resp = await self.handler(req)
            if resp.headers.get("content-type") == "text/event-stream":
                return StreamingResponse(resp.aiter_bytes(), media_type="text/event-stream")
            body = await resp.aread()
            return Response(body, status_code=resp.status_code, headers=dict(resp.headers))

        async def any_path(request: Request):
            if not request.url.path.endswith("/chat/completions"):
                return Response(b'{"error":{"message":"not found"}}', status_code=404)
            return await chat(request)

        return Starlette(routes=[Route("/{path:path}", any_path, methods=["POST"])])

    # ---- frames

    def _finish(self) -> str:
        return self.finish_reason or ("tool_calls" if self.tool_calls else "stop")

    def usage_frame_bytes(self, model: str) -> bytes:
        """The usage frame exactly as sent: cost spliced in as raw text."""
        usage = json.dumps(self.usage or {})
        if self.cost_text is not None:
            sep = ", " if self.usage else ""
            usage = usage[:-1] + f'{sep}"{self.cost_key}": {self.cost_text}}}'
        head = json.dumps(
            {"id": "gen-fake", "object": "chat.completion.chunk", "model": model, "choices": []}
        )
        return (head[:-1] + f', "usage": {usage}}}').encode()

    def _chunk(self, model: str, delta: dict[str, Any], finish: str | None = None) -> bytes:
        obj = {
            "id": "gen-fake",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    def _tool_fragments(self) -> list[dict[str, Any]]:
        out = []
        for i, tc in enumerate(self.tool_calls):
            fn = tc.get("function", {})
            args = fn.get("arguments", "")
            half = len(args) // 2
            out.append(
                {
                    "index": i,
                    "id": tc.get("id", f"call_{i}"),
                    "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": ""},
                }
            )
            out.append({"index": i, "function": {"arguments": args[:half]}})
            out.append({"index": i, "function": {"arguments": args[half:]}})
        return out

    async def _sse(self, model: str) -> AsyncIterator[bytes]:
        yield b": FAKE PROCESSING\n\n"
        yield self._chunk(model, {"role": "assistant"})
        for thought in self.reasoning:
            yield self._chunk(model, {"reasoning": thought, "content": None})
        for n, text in enumerate(self.chunks):
            if self.cut_after is not None and n >= self.cut_after:
                raise httpx.ReadError("fake upstream cut the connection")
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            yield self._chunk(model, {"content": text})
        if self.cut_after is not None and self.cut_after >= len(self.chunks) and self.chunks:
            raise httpx.ReadError("fake upstream cut the connection")
        for frag in self._tool_fragments():
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            yield self._chunk(model, {"tool_calls": [frag]})
        yield self._chunk(model, {}, self._finish())
        if self.send_usage:
            if self.usage_delay_s:
                await asyncio.sleep(self.usage_delay_s)
            yield b"data: " + self.usage_frame_bytes(model) + b"\n\n"
        if self.tail:
            yield self.tail
        if self.send_done:
            yield b"data: [DONE]\n\n"

    def _json_body(self, model: str) -> bytes:
        message: dict[str, Any] = {"role": "assistant", "content": "".join(self.chunks)}
        if self.tool_calls:
            message["tool_calls"] = self.tool_calls
        head = json.dumps(
            {
                "id": "gen-fake",
                "object": "chat.completion",
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": self._finish()}],
            }
        )
        if not self.send_usage:
            return head.encode()
        usage = json.dumps(self.usage or {})
        if self.cost_text is not None:
            sep = ", " if self.usage else ""
            usage = usage[:-1] + f'{sep}"{self.cost_key}": {self.cost_text}}}'
        return (head[:-1] + f', "usage": {usage}}}').encode()


# --------------------------------------------------------------------------- other shapes
#
# Added by M6b. Both speak their provider's DOCUMENTED wire format, written by hand from
# the public API docs; nothing here was captured from a real provider. Same switches as
# FakeUpstream where they apply (statuses, error_body, model_echo, requests), plus
# ``error_after`` (send the provider's mid-stream error event after that many text pieces)
# and ``sse_body`` (replay these exact bytes instead of building a stream, e.g. a vector
# from tests/fixtures/outbound/).


def _sse_event(name: str | None, obj: dict[str, Any]) -> bytes:
    head = f"event: {name}\n".encode() if name else b""
    return head + b"data: " + json.dumps(obj).encode() + b"\n\n"


DEFAULT_ANTHROPIC_USAGE = {"input_tokens": 12, "output_tokens": 5}


@dataclass
class FakeAnthropicUpstream:
    """A fake Anthropic Messages upstream (``POST .../v1/messages``).

    ``text_blocks``: each inner list is one text block, streamed as one ``text_delta`` per
    item. ``tool_uses``: ``{"id", "name", "input"}`` blocks after the text, their input
    streamed as ``input_json_delta`` in two pieces. ``usage``: the Anthropic usage object;
    ``input_tokens`` and the cache fields go in ``message_start``, ``output_tokens`` in
    ``message_delta``. The whole (non-streamed) reply carries the same content and usage.
    """

    text_blocks: list[list[str]] = field(default_factory=lambda: [["Hello", ", world"]])
    tool_uses: list[dict[str, Any]] = field(default_factory=list)
    model_echo: str | None = None
    usage: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_ANTHROPIC_USAGE))
    stop_reason: str | None = None  # default: "tool_use" if tool_uses else "end_turn"
    statuses: list[int] = field(default_factory=list)
    error_body: bytes = b'{"type":"error","error":{"type":"overloaded_error","message":"x"}}'
    error_after: int | None = None
    send_stop: bool = True
    sse_body: bytes | None = None
    whole_body: bytes | None = None
    requests: list[RecordedRequest] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            RecordedRequest(request.method, str(request.url), dict(request.headers), body)
        )
        i = len(self.requests) - 1
        if i < len(self.statuses) and self.statuses[i] != 200:
            return httpx.Response(self.statuses[i], content=self.error_body)
        model = self.model_echo if self.model_echo is not None else body.get("model", "")
        if body.get("stream"):
            content = self.sse_body if self.sse_body is not None else self._sse(model)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=content
            )
        whole = self.whole_body if self.whole_body is not None else self._message(model)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=whole)

    def _stop(self) -> str:
        return self.stop_reason or ("tool_use" if self.tool_uses else "end_turn")

    def _start_usage(self) -> dict[str, Any]:
        u = {k: v for k, v in self.usage.items() if k != "output_tokens"}
        u["output_tokens"] = 1
        return u

    async def _sse(self, model: str) -> AsyncIterator[bytes]:
        msg = {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": self._start_usage(),
        }
        yield _sse_event("message_start", {"type": "message_start", "message": msg})
        yield _sse_event("ping", {"type": "ping"})
        idx, sent = 0, 0
        for block in self.text_blocks:
            yield _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "text", "text": ""},
                },
            )
            for piece in block:
                if self.error_after is not None and sent >= self.error_after:
                    err = {
                        "type": "error",
                        "error": {"type": "overloaded_error", "message": "Overloaded"},
                    }
                    yield _sse_event("error", err)
                    return
                yield _sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "text_delta", "text": piece},
                    },
                )
                sent += 1
            yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": idx})
            idx += 1
        for tu in self.tool_uses:
            start = {"type": "tool_use", "id": tu["id"], "name": tu["name"], "input": {}}
            yield _sse_event(
                "content_block_start",
                {"type": "content_block_start", "index": idx, "content_block": start},
            )
            args = json.dumps(tu.get("input", {}))
            for piece in (args[: len(args) // 2], args[len(args) // 2 :]):
                delta = {"type": "input_json_delta", "partial_json": piece}
                yield _sse_event(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": idx, "delta": delta},
                )
            yield _sse_event("content_block_stop", {"type": "content_block_stop", "index": idx})
            idx += 1
        yield _sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": self._stop(), "stop_sequence": None},
                "usage": {"output_tokens": self.usage.get("output_tokens", 0)},
            },
        )
        if self.send_stop:
            yield _sse_event("message_stop", {"type": "message_stop"})

    def _message(self, model: str) -> bytes:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": "".join(b)} for b in self.text_blocks if "".join(b)
        ]
        content += [
            {"type": "tool_use", "id": t["id"], "name": t["name"], "input": t.get("input", {})}
            for t in self.tool_uses
        ]
        return json.dumps(
            {
                "id": "msg_fake",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": content,
                "stop_reason": self._stop(),
                "stop_sequence": None,
                "usage": self.usage,
            }
        ).encode()


DEFAULT_GEMINI_USAGE = {"promptTokenCount": 12, "candidatesTokenCount": 5, "totalTokenCount": 17}


@dataclass
class FakeGeminiUpstream:
    """A fake Gemini upstream (``POST /v1beta/models/<model>:generateContent`` or
    ``:streamGenerateContent?alt=sse``). The model echo (``modelVersion``) is the model in
    the path unless ``model_echo`` is set. Streamed: one event per item of ``chunks``, each
    with the running ``usageMetadata``; the function calls and ``finishReason`` in the last
    event. Without ``alt=sse`` a stream request gets the JSON-array form."""

    chunks: list[str] = field(default_factory=lambda: ["Hello", ", world"])
    function_calls: list[dict[str, Any]] = field(default_factory=list)  # {"name", "args"}
    model_echo: str | None = None
    usage: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_GEMINI_USAGE))
    finish_reason: str = "STOP"
    statuses: list[int] = field(default_factory=list)
    error_body: bytes = b'{"error":{"code":429,"message":"x","status":"RESOURCE_EXHAUSTED"}}'
    error_after: int | None = None
    sse_body: bytes | None = None
    requests: list[RecordedRequest] = field(default_factory=list)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            RecordedRequest(request.method, str(request.url), dict(request.headers), body)
        )
        i = len(self.requests) - 1
        if i < len(self.statuses) and self.statuses[i] != 200:
            return httpx.Response(self.statuses[i], content=self.error_body)
        target = request.url.path.rsplit("/", 1)[-1]
        model, _, method = target.partition(":")
        echo = self.model_echo if self.model_echo is not None else model
        if method == "streamGenerateContent":
            if request.url.params.get("alt") == "sse":
                content = self.sse_body if self.sse_body is not None else self._sse(echo)
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, content=content
                )
            whole = json.dumps(list(self._chunks(echo))).encode()
            return httpx.Response(200, headers={"content-type": "application/json"}, content=whole)
        if method != "generateContent":
            return httpx.Response(404, content=b'{"error":{"code":404,"status":"NOT_FOUND"}}')
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=self._whole(echo)
        )

    def _response(self, echo: str, parts: list[dict[str, Any]], finish: bool) -> dict[str, Any]:
        cand: dict[str, Any] = {"content": {"role": "model", "parts": parts}, "index": 0}
        if finish:
            cand["finishReason"] = self.finish_reason
        return {
            "candidates": [cand],
            "usageMetadata": dict(self.usage),
            "modelVersion": echo,
            "responseId": "fake-response",
        }

    def _chunks(self, echo: str):
        calls = [{"functionCall": fc} for fc in self.function_calls]
        texts = self.chunks or [""]
        for n, text in enumerate(texts):
            last = n == len(texts) - 1
            parts = ([{"text": text}] if text else []) + (calls if last else [])
            yield self._response(echo, parts, last)

    async def _sse(self, echo: str) -> AsyncIterator[bytes]:
        for n, chunk in enumerate(self._chunks(echo)):
            if self.error_after is not None and n >= self.error_after:
                err = {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}
                yield _sse_event(None, err)
                return
            yield _sse_event(None, chunk)

    def _whole(self, echo: str) -> bytes:
        parts = ([{"text": "".join(self.chunks)}] if "".join(self.chunks) else []) + [
            {"functionCall": fc} for fc in self.function_calls
        ]
        return json.dumps(self._response(echo, parts, True)).encode()
