"""Google Gemini (``generateContent`` / ``streamGenerateContent``), outbound: the internal
request INTO Gemini's native body, and Gemini's answer back into ``Delta``s.

There is no inbound Gemini adapter: buyers speak OpenAI or Anthropic. This module only
talks to an upstream.

The call
--------
The model is in the URL path, not the body: ``/v1beta/models/<model>:generateContent`` for a
whole reply, ``/v1beta/models/<model>:streamGenerateContent?alt=sse`` for a stream
(``alt=sse`` makes the stream server-sent events, one ``GenerateContentResponse`` per
event; without it Google streams one JSON array). The relay checks the model in the path
against the upstream-model header and allows the query parameter ``alt`` for this wire, so
the body carries no model at all. Only plain model ids (``[A-Za-z0-9][A-Za-z0-9._-]*``,
optionally written ``models/<id>``) can be called; ``call_model`` returns None otherwise.

The request
-----------
- ``system``/``developer`` messages are joined into ``systemInstruction``.
- ``user`` -> role ``user``; ``assistant`` -> role ``model``. Text parts become
  ``{"text"}`` parts; an ``image_url`` with a ``data:`` URL becomes ``inlineData``; other
  images are dropped (Gemini cannot fetch an arbitrary URL).
- assistant ``tool_calls`` become ``functionCall`` parts with the arguments parsed to an
  object (``{}`` when they are not a JSON object).
- ``tool`` messages become ``functionResponse`` parts in a ``user`` turn. Gemini links a
  response to its call by function NAME, so the name is looked up from the assistant call
  with the same ``tool_call_id`` (or the tool message's own ``name``). The result text is
  sent as ``{"content": <text>}``: Gemini wants an object there.
- Consecutive turns of the same role are merged into one turn, parts in order.
- Tool call ids are NOT sent to Gemini; ids in the answer are Gemini's own when it sends one,
  else made up per answer (``call_<prefix>_<n>``) so a tool loop can echo them back.
- ``tools`` become one ``functionDeclarations`` list; a function with no parameters (or an
  object schema with no properties) is declared without ``parameters``. ``tool_choice``
  maps to ``toolConfig.functionCallingConfig.mode`` ``AUTO``/``NONE``/``ANY`` (a named
  function is ``ANY`` with ``allowedFunctionNames``).
- ``max_tokens`` -> ``generationConfig.maxOutputTokens``; ``temperature`` passes through;
  from ``extra``: ``stop`` -> ``stopSequences``, ``top_p`` -> ``topP``, ``top_k`` ->
  ``topK``, ``seed`` -> ``seed``.

The answer
----------
Text parts become TEXT deltas (parts marked ``thought: true`` are skipped). A
``functionCall`` arrives whole, so it becomes one TOOL_CALL delta carrying the complete
arguments. Usage, from ``usageMetadata``:

    input_tokens  = promptTokenCount + toolUsePromptTokenCount (cached part inside the first)
    cached_tokens = cachedContentTokenCount
    output_tokens = candidatesTokenCount + thoughtsTokenCount

which is also what the relay signs in a receipt. ``modelVersion`` is the model echo.
``finishReason`` maps to the internal vocabulary: ``STOP`` -> ``stop`` (``tool_calls``
when the answer made a function call: Gemini says STOP either way); ``MAX_TOKENS`` ->
``length``; the safety family -> ``content_filter``; anything else -> ``stop``. A prompt
blocked outright (``promptFeedback.blockReason``, no candidates) ends with
``content_filter``. A stream that ends without any ``finishReason`` was cut.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Delta, DeltaKind, UpstreamRequest
from fugal_gateway.suppliers.base import (
    MSG_BAD_RESPONSE,
    MSG_INTERRUPTED,
    MSG_UPSTREAM_ERROR,
    error_delta,
)
from fugal_gateway.wire.anthropic import anthropic_text

WIRE = "gemini"
WHOLE_METHOD = ":generateContent"
STREAM_METHOD = ":streamGenerateContent"
STREAM_QUERY = "?alt=sse"

# The relay's rule for a model named in the path (fugal_subnet relay upstreams.py).
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DATA_URL = re.compile(r"data:([\w.+-]+/[\w.+-]+);base64,(.*)", re.S)
_ID_BAD = re.compile(r"[^A-Za-z0-9_-]")

_SAFETY = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}
)


def finish_reason(raw: Any, made_calls: bool = False) -> str | None:
    """Gemini's ``finishReason`` in the internal vocabulary; None when absent."""
    if not isinstance(raw, str) or not raw:
        return None
    if raw == "MAX_TOKENS":
        return "length"
    if raw in _SAFETY:
        return "content_filter"
    return "tool_calls" if made_calls else "stop"


# --------------------------------------------------------------------------- the call


def call_model(upstream_model: str) -> str | None:
    """The model id as it goes in the path and the upstream-model header, or None when the
    relay could not accept it."""
    m = upstream_model.removeprefix("models/") if isinstance(upstream_model, str) else ""
    return m if _MODEL.fullmatch(m) else None


def call_path(chat_path: str, model: str, stream: bool) -> str:
    """The request target for ``model``. ``chat_path`` is the plan's path with a
    ``{model}`` placeholder, ending ``:generateContent``."""
    path = chat_path.replace("{model}", model)
    if stream:
        if path.endswith(WHOLE_METHOD):
            path = path[: -len(WHOLE_METHOD)] + STREAM_METHOD
        return path + STREAM_QUERY
    return path


# --------------------------------------------------------------------------- the request


def _parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content.strip() else []
    out: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if isinstance(part, str):
            if part.strip():
                out.append({"text": part})
            continue
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                out.append({"text": text})
        elif part.get("type") == "image_url":
            ref = part.get("image_url")
            url = ref.get("url") if isinstance(ref, Mapping) else ref
            m = _DATA_URL.fullmatch(url) if isinstance(url, str) else None
            if m:
                out.append({"inlineData": {"mimeType": m.group(1), "data": m.group(2)}})
    return out


def _arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        obj = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def convert_messages(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """(system text, Gemini ``contents``) from OpenAI-shaped messages."""
    system: list[str] = []
    contents: list[dict[str, Any]] = []
    names: dict[str, str] = {}  # tool_call_id -> function name, latest call wins

    def add(role: str, parts: list[dict[str, Any]]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for m in messages:
        if not isinstance(m, Mapping):
            continue
        role = m.get("role")
        if role in ("system", "developer"):
            text = anthropic_text(m.get("content"))
            if text.strip():
                system.append(text)
        elif role == "user":
            add("user", _parts(m.get("content")))
        elif role == "assistant":
            parts = _parts(m.get("content"))
            calls = m.get("tool_calls")
            for c in calls if isinstance(calls, list) else []:
                c = c if isinstance(c, Mapping) else {}
                fn = c.get("function") if isinstance(c.get("function"), Mapping) else {}
                name = str(fn.get("name") or "")
                if isinstance(c.get("id"), str) and c["id"]:
                    names[c["id"]] = name
                parts.append(
                    {"functionCall": {"name": name, "args": _arguments(fn.get("arguments"))}}
                )
            add("model", parts)
        elif role == "tool":
            call_id = m.get("tool_call_id")
            name = names.get(call_id) if isinstance(call_id, str) else None
            if not name:
                name = str(m.get("name") or call_id or "")
            content = m.get("content")
            text = content if isinstance(content, str) else anthropic_text(content)
            add("user", [{"functionResponse": {"name": name, "response": {"content": text}}}])
    return "\n\n".join(system), contents


def _declaration(fn: Mapping[str, Any]) -> dict[str, Any]:
    decl: dict[str, Any] = {"name": fn["name"]}
    if fn.get("description"):
        decl["description"] = fn["description"]
    params = fn.get("parameters")
    if isinstance(params, Mapping):
        empty_object = params.get("type") == "object" and not params.get("properties")
        if not empty_object:
            decl["parameters"] = dict(params)
    return decl


def convert_tools(tools: Iterable[Any] | None) -> list[dict[str, Any]]:
    decls = []
    for t in tools or []:
        if not isinstance(t, Mapping):
            continue
        fn = t.get("function") if t.get("type", "function") == "function" else None
        if isinstance(fn, Mapping) and fn.get("name"):
            decls.append(_declaration(fn))
    return [{"functionDeclarations": decls}] if decls else []


def convert_tool_choice(choice: Any) -> dict[str, Any] | None:
    if choice == "auto":
        return {"functionCallingConfig": {"mode": "AUTO"}}
    if choice == "none":
        return {"functionCallingConfig": {"mode": "NONE"}}
    if choice == "required":
        return {"functionCallingConfig": {"mode": "ANY"}}
    if isinstance(choice, Mapping):
        fn = choice.get("function")
        if isinstance(fn, Mapping) and isinstance(fn.get("name"), str) and fn["name"]:
            return {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [fn["name"]]}}
    return None


def generate_body(req: UpstreamRequest) -> dict[str, Any]:
    """The ``generateContent`` body for ``req`` (the model goes in the path). ``req.extra``
    must already be filtered to what the caller allows upstream."""
    system, contents = convert_messages(req.messages)
    body: dict[str, Any] = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    tools = convert_tools(req.tools)
    if tools:
        body["tools"] = tools
        choice = convert_tool_choice(req.tool_choice)
        if choice is not None:
            body["toolConfig"] = choice
    gen: dict[str, Any] = {"maxOutputTokens": req.max_tokens}
    if req.temperature is not None:
        gen["temperature"] = float(req.temperature)
    stop = req.extra.get("stop")
    if isinstance(stop, str) and stop:
        gen["stopSequences"] = [stop]
    elif isinstance(stop, list) and stop and all(isinstance(s, str) and s for s in stop):
        gen["stopSequences"] = list(stop)
    for key, name in (
        ("top_p", "topP"),
        ("top_k", "topK"),
        ("seed", "seed"),
        ("presence_penalty", "presencePenalty"),
        ("frequency_penalty", "frequencyPenalty"),
    ):
        v = req.extra.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool):
            gen[name] = v
    fmt = req.extra.get("response_format")
    if isinstance(fmt, Mapping) and fmt.get("type") == "json_object":
        gen["responseMimeType"] = "application/json"
    body["generationConfig"] = gen
    return body


# --------------------------------------------------------------------------- the answer


def _count(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def usage_from(meta: Any) -> Usage | None:
    """Internal usage from ``usageMetadata`` (see the module docstring)."""
    if not isinstance(meta, Mapping):
        return None
    prompt = _count(meta.get("promptTokenCount"))
    tool_use = _count(meta.get("toolUsePromptTokenCount"))
    if prompt is not None and tool_use:
        # Tool-use prompt tokens are outside promptTokenCount and charged at the input
        # rate (the relay's receipt adds them too): counted once, as input.
        prompt += tool_use
    out = _count(meta.get("candidatesTokenCount"))
    thoughts = _count(meta.get("thoughtsTokenCount")) or 0
    if prompt is None and out is None:
        return None
    prompt = prompt or 0
    cached = min(_count(meta.get("cachedContentTokenCount")) or 0, prompt)
    return Usage(input_tokens=prompt, output_tokens=(out or 0) + thoughts, cached_tokens=cached)


class GeminiReader:
    """Reads one Gemini answer into deltas; the same protocol as ``AnthropicReader``:
    ``event(data)`` per SSE payload then ``end()``, or ``whole(raw)`` once."""

    wire = WIRE

    def __init__(self, id_prefix: str = "fugal") -> None:
        self.model_echo: str | None = None
        self.finish_reason: str | None = None
        self.ended = False
        self.produced = False
        self._prefix = _ID_BAD.sub("_", id_prefix)[-32:] or "fugal"
        self._usage: Usage | None = None
        self._sent_usage: Usage | None = None
        self._tools = 0
        self._raw_finish: str | None = None

    def receipt_usage(self) -> Usage | None:
        """The relay signs the same numbers the internal usage holds."""
        return self._usage

    def _usage_delta(self) -> list[Delta]:
        if self._usage is None or self._usage == self._sent_usage:
            return []
        self._sent_usage = self._usage
        return [Delta(kind=DeltaKind.USAGE, usage=self._usage, model_echo=self.model_echo)]

    def _chunk(self, obj: Mapping[str, Any]) -> list[Delta]:
        """One ``GenerateContentResponse`` (a whole reply, or one stream event)."""
        model = obj.get("modelVersion")
        if isinstance(model, str) and model and self.model_echo is None:
            self.model_echo = model
        u = usage_from(obj.get("usageMetadata"))
        if u is not None:
            self._usage = u
        out: list[Delta] = []
        cands = obj.get("candidates")
        cand = cands[0] if isinstance(cands, list) and cands else None
        if isinstance(cand, Mapping):
            content = cand.get("content") if isinstance(cand.get("content"), Mapping) else {}
            parts = content.get("parts")
            for p in parts if isinstance(parts, list) else []:
                if not isinstance(p, Mapping) or p.get("thought") is True:
                    continue
                text = p.get("text")
                if isinstance(text, str) and text:
                    out.append(Delta(kind=DeltaKind.TEXT, text=text, model_echo=self.model_echo))
                fc = p.get("functionCall")
                if isinstance(fc, Mapping):
                    out.append(self._call(fc))
            raw = cand.get("finishReason")
            if isinstance(raw, str) and raw and raw != "FINISH_REASON_UNSPECIFIED":
                self._raw_finish = raw
        elif cands is None or cands == []:
            fb = obj.get("promptFeedback")
            if isinstance(fb, Mapping) and isinstance(fb.get("blockReason"), str):
                self._raw_finish = "SAFETY"
        if self._raw_finish is not None:
            self.finish_reason = finish_reason(self._raw_finish, self._tools > 0)
        return out

    def _call(self, fc: Mapping[str, Any]) -> Delta:
        n = self._tools
        self._tools += 1
        args = fc.get("args") if isinstance(fc.get("args"), Mapping) else {}
        fid = fc.get("id")
        if not (isinstance(fid, str) and fid):
            fid = f"call_{self._prefix}_{n}"
        return Delta(
            kind=DeltaKind.TOOL_CALL,
            tool_call={
                "index": n,
                "id": fid,
                "type": "function",
                "function": {"name": str(fc.get("name") or ""), "arguments": json.dumps(args)},
            },
            model_echo=self.model_echo,
        )

    def _done(self) -> list[Delta]:
        self.ended = True
        return [
            Delta(kind=DeltaKind.DONE, model_echo=self.model_echo, finish_reason=self.finish_reason)
        ]

    def event(self, data: bytes) -> list[Delta]:
        if self.ended:
            return []
        try:
            obj = json.loads(data)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        if obj.get("error"):
            self.ended = True
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=not self.produced)]
        out = self._chunk(obj)
        if self._raw_finish is not None:
            out.extend(self._usage_delta())  # the closing chunk carries the final counts
        if out:
            self.produced = True
        return out

    def end(self) -> list[Delta]:
        """End of stream (Gemini sends no end marker): complete if a finish reason came."""
        if self.ended:
            return []
        if self._raw_finish is not None:
            out = self._usage_delta() + self._done()
            self.produced = True
            return out
        self.ended = True
        return [error_delta(MSG_INTERRUPTED, retryable=not self.produced)]

    def whole(self, raw: bytes) -> list[Delta]:
        """A non-streamed reply: one TEXT delta, the calls, the usage, DONE. Also reads the
        JSON-array form ``streamGenerateContent`` sends without ``alt=sse``."""
        self.ended = True
        try:
            obj = json.loads(raw)
        except ValueError:
            return [error_delta(MSG_BAD_RESPONSE, retryable=True)]
        chunks = obj if isinstance(obj, list) else [obj]
        if not chunks or any(not isinstance(c, dict) or c.get("error") for c in chunks):
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=True)]
        if not any("candidates" in c or "promptFeedback" in c for c in chunks):
            return [error_delta(MSG_UPSTREAM_ERROR, retryable=True)]
        text, calls = [], []
        for c in chunks:
            for d in self._chunk(c):
                (text if d.kind is DeltaKind.TEXT else calls).append(d)
        out: list[Delta] = []
        joined = "".join(d.text for d in text)
        if joined:
            out.append(Delta(kind=DeltaKind.TEXT, text=joined, model_echo=self.model_echo))
        out.extend(calls)
        out.extend(self._usage_delta())
        out.append(
            Delta(kind=DeltaKind.DONE, model_echo=self.model_echo, finish_reason=self.finish_reason)
        )
        self.produced = True
        return out


__all__ = [
    "GeminiReader",
    "call_model",
    "call_path",
    "convert_messages",
    "convert_tool_choice",
    "convert_tools",
    "finish_reason",
    "generate_body",
    "usage_from",
]
