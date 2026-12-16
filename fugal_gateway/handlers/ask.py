# `read_ask` follows `read_body` and `completions` in fugal-core (`fugal/serve.py`,
# Apache-2.0, see NOTICE), and `clamp_max_tokens` is ported from `fugal/router.py`.
"""One request, parsed: what the buyer asked for and how they want it supplied.

Nothing here talks to anything. A problem with the request is an ``AskError`` carrying
the status and the message for the error envelope; it never quotes the body.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.suppliers.carry import media_counts
from fugal_gateway.wire.anthropic import (
    anthropic_request_body,
    anthropic_text,
    has_cache_control,
)
from fugal_gateway.wire.openai import clean_history, client_system_from_body, routing_query

H_SUPPLY = "x-fugal-supply"
H_PROVIDERS = "x-fugal-providers"
H_PRESET = "x-fugal-preset"
# Presets are gone (2026-12-14, launch gate 11): who may serve a request is the API key's
# supplier list. The two old supply headers are still read, so that a client sending one is
# never misled: the value that meant "every supplier" (``X-Fugal-Preset: best``,
# ``X-Fugal-Supply: all``) asks for nothing the key does not already give and is accepted
# without effect; any other value asked for a restriction the gateway no longer offers per
# request, so it is refused (400, nothing called) rather than silently served wider.
PRESET_NO_OP = {H_PRESET: "best", H_SUPPLY: "all"}
CODE_PRESET_REMOVED = "preset_removed"
MSG_PRESET_REMOVED = (
    "{header} is no longer supported: presets were removed, and a request cannot narrow who "
    "serves it. Remove the header (or send {header}: {no_op}), and choose the suppliers an "
    "API key may use on the API keys page. Nothing was called."
)

# The least output budget a request without max_tokens is fitted down to (2026-12-13: it
# is sent up to the model's whole ceiling, fitted to the balance; before, it was sent this).
DEFAULT_MAX_TOKENS = 4096
MAX_MAX_TOKENS = 32000
MAX_PROVIDER_TOKENS = 32
_PROVIDER_TOKEN = re.compile(r"^[a-z0-9][a-z0-9._:/@+-]{0,99}$")

BAD_BODY = "body must be JSON with messages[].content or a query field"


class AskError(ValueError):
    """A request the gateway refuses. ``status`` and ``type`` go into the error envelope."""

    def __init__(
        self, status: int, message: str, type: str | None = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.type = type
        self.code = code  # ``error.code`` (and X-Fugal-Error-Code) when set


CODE_UNSUPPORTED_TOOL = "unsupported_tool"
# What a tool definition may carry on /v1/chat/completions: a client function (the model
# asks, the buyer's code runs it) and a prompt-caching marker. Anything else (a server-side
# tool a supplier would run and may charge for per use: web search, code execution, a
# "custom" or provider-prefixed type) is refused (2026-12-05, review of a5e4f28).
_FUNCTION_TOOL_KEYS = frozenset({"type", "function", "cache_control"})
# On /v1/messages: Anthropic's client tool shape (no ``type``, or ``custom``), turned into
# a client function; a server tool (``web_search_20250305``, ``code_execution_...``,
# ``bash_...``, ``text_editor_...``, ``computer_...``) is refused.
_ANTHROPIC_CLIENT_TOOL_TYPES = (None, "custom")


def _shown(kind: Any) -> str:
    if kind is None:
        return "untyped"
    return kind if isinstance(kind, str) and _SHOWN_TYPE.match(kind) else "unknown"


# What a message object may carry (2026-12-05, review of a5e4f28, item 3). Kept and sent:
# the OpenAI chat fields, an assistant's thinking history in the shapes clients send back
# (OpenRouter's ``reasoning`` / ``reasoning_details``, ``reasoning_content``), the legacy
# ``function_call``, ``refusal`` and a prompt-caching marker. REFUSED (400
# ``unsupported_message_field``) when set: fields that point a supplier at more input it
# would bill and the gateway cannot count (an assistant ``audio`` reference, file ids,
# attachments). Any other key is DROPPED before the call and listed in the answer's
# ``fugal.ignored_params`` as ``messages[].<key>``. Roles: system, developer, user,
# assistant, tool and the legacy function; any other role is refused 400
# ``unsupported_message_field``.
MESSAGE_KEYS = frozenset(
    {
        "role",
        "content",
        "name",
        "tool_calls",
        "tool_call_id",
        "function_call",
        "refusal",
        "reasoning",
        "reasoning_content",
        "reasoning_details",
        "cache_control",
    }
)
MESSAGE_BILLABLE_KEYS = frozenset({"audio", "file_ids", "files", "attachments"})
MESSAGE_ROLES = frozenset({"system", "developer", "user", "assistant", "tool", "function"})
CODE_UNSUPPORTED_MESSAGE_FIELD = "unsupported_message_field"


def clean_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The messages with only ``MESSAGE_KEYS`` kept, and the dropped keys (sorted, as
    ``messages[].<key>``). ``AskError`` for an unknown role or a billable field that is
    set."""
    dropped: set[str] = set()
    out = []
    for m in messages:
        role = m.get("role")
        if role not in MESSAGE_ROLES:
            raise AskError(
                400,
                f"messages: role {_shown(role) if role is not None else 'missing'} is not "
                "supported (system, developer, user, assistant, tool)",
                "invalid_request_error",
                CODE_UNSUPPORTED_MESSAGE_FIELD,
            )
        billable = sorted(k for k in MESSAGE_BILLABLE_KEYS if m.get(k) not in (None, [], {}, ""))
        if billable:
            raise AskError(
                400,
                f"messages: the field {', '.join(billable)} is not supported (it points the "
                "model at input the gateway cannot count before the call); send the content "
                "as text or images",
                "invalid_request_error",
                CODE_UNSUPPORTED_MESSAGE_FIELD,
            )
        extra = set(m) - MESSAGE_KEYS
        if extra:
            dropped.update("messages[]." + _shown(k) for k in extra)
            m = {k: v for k, v in m.items() if k in MESSAGE_KEYS}
        out.append(m)
    return out, sorted(dropped)


def split_tools(tools: Any, *, anthropic: bool) -> tuple[Any, list[str], list[str]]:
    """The tool definitions a request may carry, and what was taken out (2026-12-05, review
    of ba2fb42): ``(kept, dropped, refused)``.

    A client function is kept; on /v1/chat/completions its unknown top-level fields are
    stripped (listed as ``tools[].<field>``). Anything else (a server tool such as
    ``web_search_20250305`` or Claude Code's advisor tool, which Claude Code sends among its
    normal tools on every request: code.claude.com/docs/en/llm-gateway-protocol, read
    2026-12-05; a ``custom`` or provider-prefixed type; an untyped entry) is dropped from
    what is forwarded and listed as ``tools[]: <type>``, so the model simply cannot call it.
    When such tools are ALL the request carries (a sub-request made only to run a server
    tool, such as a web search), they are returned as ``refused``: the request is refused
    400 ``unsupported_tool`` rather than answered without the tool it exists for."""
    if not isinstance(tools, list):
        return tools, [], []
    kept: list[Any] = []
    dropped: set[str] = set()
    server: set[str] = set()
    for t in tools:
        if not isinstance(t, Mapping):
            server.add("untyped")
            continue
        if anthropic:
            if t.get("type") in _ANTHROPIC_CLIENT_TOOL_TYPES:
                kept.append(t)
            else:
                server.add(_shown(t.get("type")))
            continue
        if t.get("type") != "function" or not isinstance(t.get("function"), Mapping):
            server.add(_shown(t.get("type")))
            continue
        extra = set(t) - _FUNCTION_TOOL_KEYS
        if extra:
            dropped.update("tools[]." + _shown(k) for k in extra)
            t = {k: v for k, v in t.items() if k in _FUNCTION_TOOL_KEYS}
        kept.append(t)
    if server and not kept:
        return kept, sorted(dropped), sorted(server)
    return kept, sorted(dropped | {"tools[]: " + k for k in server}), []


def clamp_max_tokens(requested: Any, model_max: int | None = None) -> int:
    """The caller's ``max_tokens`` as a sane budget: nothing exceeds the model's ceiling.
    Junk or absent gives the model's whole ceiling (2026-12-13, owner plan: a reasoning
    answer is not cut at a gateway default); admission then fits a budget the caller did
    not set down to what the balance covers, never below ``DEFAULT_MAX_TOKENS``
    (``handlers.answer``, the fitting a router request without ``max_tokens`` already had)."""
    ceiling = model_max if model_max is not None else MAX_MAX_TOKENS
    if isinstance(requested, bool):
        return ceiling
    try:
        n = int(requested)
    except (TypeError, ValueError, OverflowError):
        return ceiling
    return max(1, min(n, ceiling)) if n > 0 else ceiling


@dataclass(frozen=True)
class Ask:
    """A chat or messages request in the one shape the rest of the gateway reads."""

    model_id: str  # as the buyer wrote it; AUTO_PRODUCT_ID when they named none
    stream: bool
    query: str  # what the model must answer: the last message
    routing_query: str  # what the router reads: the latest user text turn
    history: Sequence[Mapping[str, str]]  # earlier text turns, capped (auto, no tools)
    messages: Sequence[Mapping[str, Any]]  # the whole list as sent (OpenAI shape)
    tools: Sequence[Mapping[str, Any]] | None
    tool_choice: Any  # what the router's pick sends: never set on /v1/messages (as before)
    client_system: str
    max_tokens: Any  # the caller's own value, unvalidated: the picker and clamp read it
    temperature: float | None
    # A named model's reasoning setting, in the menu's spelling: {"effort": <level>} or
    # {"enabled": true}; None when the buyer set none. Router picks use the entry's own.
    # Set by the answer handler from ``raw_reasoning`` (``named_reasoning``) once it knows
    # the product is a named model; a router request ignores the buyer's value.
    reasoning: Mapping[str, Any] | None = None
    raw_reasoning: Any = None
    # The parity tool's operator path only: the entry's pinned extra fields, sent as the
    # call's extra exactly as a router pick sends them (``carry.pick_extra``).
    pinned: Mapping[str, Any] | None = None
    # ``stream_options.include_usage``: a streamed chat answer ends with a usage chunk.
    include_usage: bool = False
    # The buyer's standard generation parameters (``read_params``), validated, in the
    # shared (OpenAI) spelling: carried on a named model by every route that can, or the
    # request fails clearly; never dropped silently.
    params: Mapping[str, Any] = field(default_factory=dict)
    # The same parameters as the buyer sent them, unvalidated: validated (``read_params``)
    # only once the product is known to be a named model; on the router product they are
    # ignored exactly as before and only listed (``fugal.ignored_params``).
    raw_params: Mapping[str, Any] = field(default_factory=dict)
    # Notes on what was changed to fit the model (shown as meta ``reasoning_applied``).
    notes: tuple[str, ...] = ()
    # A NAMED model's ``tool_choice``: on /v1/messages the Anthropic one in the shared
    # spelling. The router product keeps ``tool_choice`` above, so its pinned request is
    # byte-for-byte what it was (``tests/app/test_router_golden.py``).
    named_tool_choice: Any = None
    # A NAMED model's message list on /v1/messages when it holds image blocks: the same
    # turns with the images kept as ``image_url`` parts. None: ``messages`` is used.
    named_source: Sequence[Mapping[str, Any]] | None = None
    # What the buyer's body held, for ``router_ignored`` (``fugal.ignored_params`` on a
    # router answer): its top-level field names (safe ones only) and its media counts.
    anthropic: bool = False
    raw_keys: tuple[str, ...] = ()
    raw_media: tuple[int, int] = (0, 0)
    # Content the router's pick cannot be shown (``router_media``): anywhere in the
    # buyer's messages, tool results included. A router request carrying it is refused.
    has_media: bool = False
    # The router's view when it differs (``scrub_for_router``): its messages, with
    # placeholders for non-text parts in history and tool results, and the labels. None:
    # the router reads ``messages``.
    router_source: Sequence[Mapping[str, Any]] | None = None
    router_dropped: tuple[str, ...] = ()
    # Message fields dropped before the call (``clean_messages``), for ``ignored_params``.
    dropped_fields: tuple[str, ...] = ()
    # Content a NAMED model's request may not carry (``unsupported_content``): refused.
    unsupported: tuple[str, ...] = ()
    # Prompt caching on a NAMED model (2026-12-05; docs/WEB_CONTRACT.md "Prompt caching"):
    # the buyer's system prompt as marked text parts when it carries ``cache_control``
    # (None: the plain string), a top-level ``cache_control`` (Anthropic's automatic
    # caching), whether any marker was sent at all, and the buyer's ``prompt_cache_key``.
    named_system: Sequence[Mapping[str, Any]] | None = None
    cache_control_top: Mapping[str, Any] | None = None
    cache_markers: bool = False
    prompt_cache_key: str | None = None
    # Every marker the buyer sent asks for a 1-hour lifetime (``ttl: "1h"``): a supplier
    # that reports cache writes without their lifetime is read as 1-hour writes.
    cache_1h_only: bool = False
    cache_any_1h: bool = False  # at least one marker asks for a 1-hour lifetime

    def auto_messages(self, system_prompt: str) -> list[dict[str, Any]]:
        """The message list a router pick is called with, as the old server and fugal-core
        build it. With tools the client's list goes through verbatim (tool_call_id linkage
        must survive); otherwise the capped history and the query. The house prompt
        (already merged with the caller's own) leads, and any other system turn is dropped
        so there is exactly one."""
        if self.tools:
            base = [dict(m) for m in self.messages if m.get("role") != "system"]
            if not base:
                base = [*map(dict, self.history), {"role": "user", "content": self.query}]
            return [{"role": "system", "content": system_prompt}, *base]
        return [
            {"role": "system", "content": system_prompt},
            *map(dict, self.history),
            {"role": "user", "content": self.query},
        ]

    def named_messages(self) -> list[dict[str, Any]]:
        """The message list for a model the buyer named: theirs, unshortened, with their
        own system prompt (if any) as the one leading system message. No house prompt:
        they chose the model, so they get that model."""
        source = self.named_source if self.named_source is not None else self.messages
        # The LEADING system messages are the buyer's system prompt (one message, below); a
        # system message later in the conversation (a client's mid-conversation reminder,
        # 2026-12-05, review of 2dae554) is carried in place, as sent.
        lead = 0
        while (
            not self.anthropic  # /v1/messages: its system prompt is the top-level field
            and lead < len(source)
            and source[lead].get("role") == "system"
        ):
            lead += 1
        base = [dict(m) for m in source[lead:]]
        if not base:
            base = [{"role": "user", "content": self.query}]
        named_system, client_system = self.named_system, self.client_system
        if not self.anthropic and any(m.get("role") == "system" for m in base):
            # Chat: the system prompt is the leading system messages only (the rest stay in
            # place). On /v1/messages it is the top-level ``system`` already.
            named_system = chat_system_parts(source[:lead])
            client_system = client_system_from_body({"messages": list(source[:lead])})
        if named_system:
            # Marked system parts (cache_control kept, docs/WEB_CONTRACT.md "Prompt caching").
            return [{"role": "system", "content": [dict(p) for p in named_system]}, *base]
        if client_system:
            return [{"role": "system", "content": client_system}, *base]
        return base


# The shape of an answer body, checked before anything else reads it (2026-12-16, security
# review). ``read_ask`` and the passes after it are linear in the number of messages and
# parts and run on the event loop; these caps are far above any real conversation and keep
# the work per request small. A body past them is refused 400 ``body_too_complex``;
# nothing is sent or charged.
MAX_BODY_MESSAGES = 10_000
MAX_BODY_PARTS = 20_000
MAX_BODY_TOOLS = 1_000
CODE_BODY_TOO_COMPLEX = "body_too_complex"


def check_body_shape(raw: Mapping[str, Any]) -> None:
    """Raise ``AskError`` (400 ``body_too_complex``) when the body has more messages
    (``messages``, or the Responses API's ``input``), content parts (in messages, nested
    one level in tool results, and a list ``system``) or tools than the caps above. Cheap:
    it only counts list lengths."""

    def parts(content: Any) -> int:
        if not isinstance(content, list):
            return 0
        n = len(content)
        for p in content:
            if isinstance(p, dict) and isinstance(p.get("content"), list):
                n += len(p["content"])
        return n

    def refuse(what: str, cap: int) -> AskError:
        return AskError(
            400,
            f"the request has more {what} than the gateway accepts ({cap:,})",
            "invalid_request_error",
            CODE_BODY_TOO_COMPLEX,
        )

    for key in ("messages", "input"):
        items = raw.get(key)
        if not isinstance(items, list):
            continue
        if len(items) > MAX_BODY_MESSAGES:
            raise refuse("messages", MAX_BODY_MESSAGES)
        total = 0
        for m in items:
            if isinstance(m, dict):
                total += parts(m.get("content"))
                if total > MAX_BODY_PARTS:
                    raise refuse("content parts", MAX_BODY_PARTS)
    if parts(raw.get("system")) > MAX_BODY_PARTS:
        raise refuse("content parts", MAX_BODY_PARTS)
    tools = raw.get("tools")
    if isinstance(tools, list) and len(tools) > MAX_BODY_TOOLS:
        raise refuse("tools", MAX_BODY_TOOLS)


def read_ask(raw: Mapping[str, Any], *, anthropic: bool) -> Ask:
    """A parsed JSON body -> ``Ask``. Raises ``AskError`` (400) for a body with nothing to
    answer or a model field that is not text."""
    raw, scrubbed = scrub_history(raw)
    # The router's own view, before anything else reads the body (``scrub_for_router``).
    router_raw, router_labels, router_final_media = scrub_for_router(raw)
    router_source = None
    if router_raw is not None:
        rbody = anthropic_request_body(dict(router_raw)) if anthropic else dict(router_raw)
        rmessages = [m for m in (rbody.get("messages") or []) if isinstance(m, dict)]
        router_source = rmessages if anthropic else clean_messages(rmessages)[0]
    # What still holds non-text content after that (the final user turn's own parts, or a
    # part nested deeper than a tool result's content) refuses a router request.
    router_final_media = router_media((router_raw or raw).get("messages"))
    kept_tools, tools_dropped, refused_tools = split_tools(raw.get("tools"), anthropic=anthropic)
    if tools_dropped:
        raw = {**raw, "tools": kept_tools}
        scrubbed = [*scrubbed, *tools_dropped]
    body = anthropic_request_body(dict(raw)) if anthropic else dict(raw)
    model = raw.get("model")
    if model is None or model == "":
        model = AUTO_PRODUCT_ID
    if not isinstance(model, str) or len(model) > 200:
        raise AskError(400, "model must be a string naming a model")

    messages = body.get("messages")
    if messages is not None and not isinstance(messages, list):
        raise AskError(400, BAD_BODY)
    messages = [m for m in (messages or []) if isinstance(m, dict)]
    dropped_fields: list[str] = []
    if not anthropic:  # /v1/messages turns are rebuilt by the gateway from known fields
        messages, dropped_fields = clean_messages(messages)
    body["messages"] = messages
    if messages:
        q = messages[-1].get("content")
        if isinstance(q, list):
            q = anthropic_text(q)  # OpenAI content parts share the text-block shape
    else:
        q = body.get("query")
    q = q if isinstance(q, str) else ""
    rq = routing_query(messages, fallback=q)
    if not q.strip():
        q = rq  # a tool result with no text: the worker still gets the whole list
    if not q.strip():
        raise AskError(400, BAD_BODY)

    tools = body.get("tools") or None
    if tools is not None and not (
        isinstance(tools, list) and all(isinstance(t, dict) for t in tools)
    ):
        raise AskError(400, "tools must be a list of tool definitions")
    if refused_tools:
        raise AskError(
            400,
            f"tools of type {', '.join(refused_tools)} are not supported: only client function "
            'tools are (type "function" with a function object'
            + ("; on /v1/messages, tools with a name and input_schema" if anthropic else "")
            + "); a server-side tool (web search, code execution, ...) is not offered",
            "invalid_request_error",
            CODE_UNSUPPORTED_TOOL,
        )

    temperature = body.get("temperature")
    if isinstance(temperature, bool) or not isinstance(temperature, int | float):
        temperature = None
    else:
        temperature = float(temperature)
        if temperature != temperature or temperature in (float("inf"), float("-inf")):
            temperature = None

    return Ask(
        model_id=model,
        stream=bool(body.get("stream")),
        query=q,
        routing_query=rq if rq.strip() else q,
        history=clean_history(body),
        messages=messages,
        tools=tools,
        # The router's request reads no tool_choice on /v1/messages, exactly as before.
        tool_choice=body.get("tool_choice") if tools and not anthropic else None,
        # A named model reads it on both: the Anthropic one is converted first.
        named_tool_choice=body.get("tool_choice") if tools else None,
        named_source=_named_source(body.get("_named_messages")),
        named_system=(body.get("_named_system") if anthropic else chat_system_parts(messages)),
        cache_control_top=_cache_top(body.get("_cache_control") if anthropic else None),
        cache_markers=has_cache_control(raw.get("messages"))
        or has_cache_control(raw.get("system"))
        or has_cache_control(raw.get("tools"))  # a marker on a tool definition (item 9)
        or isinstance(raw.get("cache_control"), Mapping),
        prompt_cache_key=_cache_key(raw.get("prompt_cache_key")),
        cache_1h_only=_all_1h(raw),
        cache_any_1h=_any_1h(raw),
        anthropic=anthropic,
        raw_keys=_safe_keys(raw),
        raw_media=media_counts(m for m in (raw.get("messages") or []) if isinstance(m, dict))
        if isinstance(raw.get("messages"), list)
        else (0, 0),
        has_media=router_final_media,
        router_source=router_source,
        router_dropped=tuple(router_labels),
        dropped_fields=tuple([*dropped_fields, *scrubbed]),
        unsupported=tuple(unsupported_content(raw.get("messages"), raw.get("system"))),
        client_system=client_system_from_body(body) or "",
        max_tokens=body.get("max_tokens"),
        temperature=temperature,
        raw_reasoning=body.get("reasoning"),
        include_usage=_include_usage(body.get("stream_options")),
        raw_params={k: body[k] for k in (*BUYER_PARAMS, *_UNOFFERED, *_REFUSED_FLAGS) if k in body},
        notes=(
            ("thinking budget_tokens not carried: the model's own adaptive thinking is used",)
            if body.get("_thinking_budget_not_carried")
            else ()
        ),
    )


# Content parts and blocks the router's pick CAN be shown (it answers text only): THE
# whitelist (2026-12-05, review finding E; it was a list of refused media types, so a
# ``video_url``, ``input_video`` or any new part type was dropped silently). OpenAI text
# parts (``text``, and the ``input_text``/``output_text``/``refusal`` spellings); Anthropic
# text, tool-call and tool-result blocks, and an assistant's own ``thinking`` /
# ``redacted_thinking`` history (text the model wrote, sent back by agent clients). A tool
# result is whitelisted only when its own content is (text). Anything else, known media
# (image, audio, file, document, video) or a type this gateway does not know, makes a
# router request a 400 ``router_needs_named_model``.
ROUTER_TEXT_TYPES = frozenset(
    {
        "text",
        "input_text",
        "output_text",
        "refusal",
        "tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
    }
)
# Kept for callers that name the media kinds (images, audio, files, documents, video).
ROUTER_MEDIA_TYPES = frozenset(
    {
        "image_url",
        "image",
        "input_image",
        "input_audio",
        "file",
        "input_file",
        "document",
        "video_url",
        "input_video",
        "video",
    }
)


# What a NAMED model's request may carry (2026-12-05, review of ce72337): the router's
# text whitelist plus image parts, each counted at its model's maximum (``_image_tokens``).
# Anything else (file, document, audio or video parts or blocks, a type this gateway does
# not know, a part without a type) is refused 400 ``unsupported_content`` before anything
# is reserved or called: its input cannot be bounded before the call.
IMAGE_TYPES = frozenset({"image_url", "image", "input_image"})
NAMED_CONTENT_TYPES = ROUTER_TEXT_TYPES | IMAGE_TYPES
_SHOWN_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def unsupported_content(messages: Any, system: Any = None) -> list[str]:
    """The content types in a buyer's raw ``messages`` (and an Anthropic ``system`` list)
    that a named model's request may not carry, sorted: any part or block whose ``type`` is
    not on ``NAMED_CONTENT_TYPES``, at any depth (a tool result's own content included).
    A type that is not a plain name is shown as ``unknown``; a part without one as
    ``untyped``. Empty: everything may be sent."""
    found: set[str] = set()

    def walk(items: Any, depth: int) -> None:
        if not isinstance(items, list):
            return
        if depth > 8:
            found.add("nested too deeply")
            return
        for item in items:
            if isinstance(item, str):
                continue
            if not isinstance(item, Mapping):
                found.add("untyped")
                continue
            if depth > 0:
                kind = item.get("type")
                if not isinstance(kind, str) or not kind:
                    found.add("untyped")
                elif kind not in NAMED_CONTENT_TYPES:
                    found.add(kind if _SHOWN_TYPE.match(kind) else "unknown")
            walk(item.get("content"), depth + 1)

    walk(messages, 0)
    if isinstance(system, list):
        walk([{"content": system}], 0)
    return sorted(found)


PLACEHOLDER_DOCUMENT = "[a document was here; Fugal does not pass documents to the model]"
_DOCUMENT_KINDS = frozenset({"file", "input_file", "document"})


def _kind(part: Any) -> str | None:
    """A content part's type as shown (None: text, a bare string)."""
    if isinstance(part, str):
        return None
    if not isinstance(part, Mapping):
        return "untyped"
    kind = part.get("type")
    if not isinstance(kind, str) or not kind:
        return "untyped"
    return kind if _SHOWN_TYPE.match(kind) else "unknown"


def _placeholder(kind: str) -> dict[str, Any]:
    if kind in _DOCUMENT_KINDS:
        text = PLACEHOLDER_DOCUMENT
    else:
        text = f"[a {kind} part was here; Fugal does not pass it to the model]"
    return {"type": "text", "text": text}


def scrub_history(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any], list[str]]:
    """Content a named model is not sent, where a session must go on past it (2026-12-05,
    review of ba2fb42: Claude Code reading a PDF failed every later turn). Inside a tool
    result (an Anthropic ``tool_result`` block, a chat ``tool`` message), and in any turn
    but the FINAL user turn, a part whose type is not on ``NAMED_CONTENT_TYPES`` (a
    document, file, audio or video part, an unknown or untyped one) is replaced by a short
    text placeholder. Returns the body with the messages so changed and what was replaced,
    for ``fugal.ignored_params`` (``document in tool_result``, ``input_audio in history``).
    The final user turn's own parts are left as they are: there such a part is refused
    (``unsupported_content``), since the buyer is asking about it now."""
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return raw, []
    users = [
        i for i, m in enumerate(messages) if isinstance(m, Mapping) and m.get("role") == "user"
    ]
    last_user = users[-1] if users else -1
    labels: set[str] = set()
    out: list[Any] = []
    for i, m in enumerate(messages):
        content = m.get("content") if isinstance(m, Mapping) else None
        if not isinstance(content, list):
            out.append(m)
            continue
        role = m.get("role")
        parts: list[Any] = []
        for part in content:
            kind = _kind(part)
            if kind == "tool_result" and isinstance(part.get("content"), list):
                inner = []
                for b in part["content"]:
                    k = _kind(b)
                    if k is not None and k not in NAMED_CONTENT_TYPES:
                        inner.append(_placeholder(k))
                        labels.add(f"{k} in tool_result")
                    else:
                        inner.append(b)
                parts.append({**part, "content": inner})
            elif (
                kind is not None
                and kind not in NAMED_CONTENT_TYPES
                and (role == "tool" or i != last_user)
            ):
                parts.append(_placeholder(kind))
                labels.add(f"{kind} in {'tool_result' if role == 'tool' else 'history'}")
            else:
                parts.append(part)
        out.append({**m, "content": parts})
    if not labels:
        return raw, []
    return {**raw, "messages": out}, sorted(labels)


PLACEHOLDER_ROUTER = "[an image was here; fugal/auto reads text only]"


def _router_placeholder(kind: str) -> dict[str, Any]:
    if kind in IMAGE_TYPES:
        return {"type": "text", "text": PLACEHOLDER_ROUTER}
    return {"type": "text", "text": f"[a {kind} part was here; fugal/auto reads text only]"}


def scrub_for_router(raw: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, list[str], bool]:
    """The router's view of a body (2026-12-05, review of 2dae554): fugal/auto answers text
    only, and a request that ASKS about an image is refused; but an image (or any non-text
    part) inside a tool result, or in any turn but the final user turn, is replaced by a
    short text placeholder, so a session that read an image earlier goes on. Returns the
    body with its messages so changed (None when nothing changed), the labels for
    ``fugal.ignored_params`` (``image in history``, ``image in tool_result``), and whether
    the FINAL user turn itself holds such a part (then the request is refused 400
    ``router_needs_named_model``)."""
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return None, [], False
    users = [
        i for i, m in enumerate(messages) if isinstance(m, Mapping) and m.get("role") == "user"
    ]
    last_user = users[-1] if users else -1
    labels: set[str] = set()
    final_media = False
    out: list[Any] = []
    for i, m in enumerate(messages):
        content = m.get("content") if isinstance(m, Mapping) else None
        if not isinstance(content, list):
            out.append(m)
            continue
        role = m.get("role")
        parts: list[Any] = []
        for part in content:
            kind = _kind(part)
            if kind == "tool_result" and isinstance(part.get("content"), list):
                inner = []
                for b in part["content"]:
                    k = _kind(b)
                    if k is not None and k not in ROUTER_TEXT_TYPES:
                        inner.append(_router_placeholder(k))
                        labels.add(f"{k} in tool_result")
                    else:
                        inner.append(b)
                parts.append({**part, "content": inner})
            elif kind is not None and kind not in ROUTER_TEXT_TYPES:
                if role == "tool" or i != last_user:
                    parts.append(_router_placeholder(kind))
                    labels.add(f"{kind} in {'tool_result' if role == 'tool' else 'history'}")
                else:
                    final_media = True
                    parts.append(part)
            else:
                parts.append(part)
        out.append({**m, "content": parts})
    if not labels:
        return None, [], final_media
    return {**raw, "messages": out}, sorted(labels), final_media


def router_media(messages: Any, _depth: int = 0) -> bool:
    """Whether a buyer's raw ``messages`` hold content the router's pick cannot be shown:
    any content part or block whose ``type`` is not on ``ROUTER_TEXT_TYPES`` (a part with no
    type, a type that is not text, an unknown one), in a message's content or nested in a
    block's own ``content`` (an Anthropic ``tool_result``). A bare string is text. Bounded
    depth (deeper nesting is refused too)."""
    if _depth > 8:
        return True
    if not isinstance(messages, list):
        return False
    for item in messages:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict):
            return True  # not a part this gateway can read as text
        if _depth > 0 and item.get("type") not in ROUTER_TEXT_TYPES:
            return True
        if router_media(item.get("content"), _depth + 1):
            return True
    return False


def chat_system_parts(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]] | None:
    """On /v1/chat/completions: the system (and developer) messages' content as one list of
    text parts with their ``cache_control`` markers, when any carries one (None otherwise:
    they are joined into one string as before). A string content is one part."""
    system = [m for m in messages if m.get("role") in ("system", "developer")]
    if not has_cache_control(system):
        return None
    parts: list[dict[str, Any]] = []
    for m in system:
        c = m.get("content")
        if isinstance(c, str) and c:
            parts.append({"type": "text", "text": c})
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, Mapping) and p.get("type") == "text" and p.get("text"):
                    parts.append(dict(p))
    return parts or None


def _markers(value: Any, out: list[Mapping[str, Any]], depth: int = 0) -> None:
    """Every marker where one can sit: the body's own, each message's, system block, tool
    definition and content part (tool results' parts included); never inside a JSON
    schema or a tool call's arguments."""
    if depth > 8:
        return
    if isinstance(value, Mapping):
        cc = value.get("cache_control")
        if isinstance(cc, Mapping):
            out.append(cc)
        if depth == 0:
            for key in ("messages", "system", "tools"):
                _markers(value.get(key), out, depth + 1)
        else:
            _markers(value.get("content"), out, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _markers(v, out, depth + 1)


def _all_1h(raw: Mapping[str, Any]) -> bool:
    """Whether the buyer sent markers and every one asks for a 1-hour lifetime."""
    found: list[Mapping[str, Any]] = []
    _markers(dict(raw), found)
    return bool(found) and all(m.get("ttl") == "1h" for m in found)


def _any_1h(raw: Mapping[str, Any]) -> bool:
    found: list[Mapping[str, Any]] = []
    _markers(dict(raw), found)
    return any(m.get("ttl") == "1h" for m in found)


def _cache_top(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, Mapping) else None


MAX_CACHE_KEY = 256


def _cache_key(value: Any) -> str | None:
    """A buyer's ``prompt_cache_key`` when it is usable text (never sent as given: the
    gateway sends a key derived from it and the account, ``handlers.answer``)."""
    if isinstance(value, str) and 0 < len(value) <= MAX_CACHE_KEY:
        return value
    return None


def _named_source(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    return [m for m in value if isinstance(m, dict)]


# Flags ``anthropic_request_body`` sets for content a named model refuses (``read_params``).
_REFUSED_FLAGS = ("_document_blocks", "_image_source")


# The buyer's standard generation parameters the gateway understands (carry.WIRE_PARAMS
# says which wire carries which). ``user`` is accepted and deliberately not forwarded (it
# does not change what is generated; the gateway does not pass a buyer's identity on).
BUYER_PARAMS = (
    "stop",
    "top_p",
    "top_k",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "response_format",
    "parallel_tool_calls",
)


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


# Parameters the gateway cannot honour: a named-model request that sets them is a 400.
_UNOFFERED = ("n", "logprobs", "top_logprobs")


_SAFE_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_LISTED_KEYS = 32

# The fields a router pick takes from the buyer's body (everything else is the entry's
# pinned call): the messages (the latest question, capped history; the system prompt
# merged into the house prompt), ``max_tokens``, ``tools``, and the stream settings. On
# /v1/chat/completions ``tool_choice`` too, when tools are sent; never on /v1/messages.
ROUTER_TAKES = frozenset(
    {"model", "messages", "query", "system", "max_tokens", "tools", "stream", "stream_options"}
)


def _safe_keys(raw: Mapping[str, Any]) -> tuple[str, ...]:
    """The body's top-level field names that are plain names (echoed back to the buyer
    only, never logged), at most ``MAX_LISTED_KEYS`` of them, with a value set."""
    keys = sorted(
        k for k, v in raw.items() if isinstance(k, str) and _SAFE_KEY.match(k) and v is not None
    )
    return tuple(keys[:MAX_LISTED_KEYS])


def router_ignored(ask: Ask, sent_messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """Every buyer parameter a router answer did not send, for ``fugal.ignored_params``,
    in the buyer's own spelling: each top-level field the pick does not take
    (``ROUTER_TAKES``; ``temperature``, ``stop``/``stop_sequences``, ``reasoning``,
    ``thinking``, ``tool_choice`` on /v1/messages or without tools, and the rest), plus
    image and document content the router's question left out. Additive metadata only:
    nothing here changes the request."""
    keys = (set(ask.raw_keys) - ROUTER_TAKES) | set(ask.dropped_fields)
    if ask.tools and not ask.anthropic:
        keys.discard("tool_choice")  # sent with the tools on /v1/chat/completions
    images_in, files_in = ask.raw_media
    images_out, files_out = media_counts(sent_messages)
    if images_in > images_out:
        keys.add("image blocks" if ask.anthropic else "image parts")
    if files_in > files_out:
        keys.add("document blocks" if ask.anthropic else "file parts")
    return sorted(keys)


def read_params(body: Mapping[str, Any]) -> dict[str, Any]:
    """A NAMED model's generation parameters, validated no more strictly than the OpenAI
    and Anthropic APIs: an empty ``stop`` (``""`` or ``[]``), ``logprobs: false``,
    ``top_logprobs: 0`` and ``top_k: 0`` mean unset; how many stop sequences is the
    serving wire's limit (``carry.param_problems``), not a global one. ``AskError``
    (400) for a value of the wrong kind, for ``n`` other than 1 and ``logprobs`` (they
    cannot be honoured), and on the Anthropic-shaped endpoint for document blocks (their
    pages, so their cost, are not known before the call) and for an image whose source is
    neither base64 nor a URL. Image blocks with those sources are carried. Never called
    for the router product."""
    if body.get("_document_blocks"):
        raise AskError(
            400,
            "document blocks are not supported for a named model: their input cannot be "
            "bounded before the call; send the text, or images of the pages",
        )
    if body.get("_image_source"):
        raise AskError(
            400,
            "image blocks must have a base64 or url source (a file_id source is not supported)",
        )
    n = body.get("n")
    if n is not None and n != 1:
        raise AskError(400, "n must be 1: the gateway returns one answer per request")
    if body.get("logprobs") is True or (body.get("top_logprobs") or 0) != 0:
        raise AskError(400, "logprobs are not offered by this gateway")
    out: dict[str, Any] = {}
    stop = body.get("stop")
    if stop is not None and stop != "" and stop != []:
        if isinstance(stop, str):
            stop = [stop]
        if not (isinstance(stop, list) and all(isinstance(s, str) and s for s in stop)):
            raise AskError(400, "stop must be a string or a list of strings")
        out["stop"] = stop
    for key, low, high in (
        ("top_p", 0.0, 1.0),
        ("presence_penalty", -2.0, 2.0),
        ("frequency_penalty", -2.0, 2.0),
    ):
        v = body.get(key)
        if v is not None:
            if not _number(v) or not low <= float(v) <= high:
                raise AskError(400, f"{key} must be a number from {low:g} to {high:g}")
            out[key] = v
    for key in ("top_k", "seed"):
        v = body.get(key)
        if v is not None:
            if not isinstance(v, int) or isinstance(v, bool) or (key == "top_k" and v < 0):
                raise AskError(400, f"{key} must be a whole number")
            if not (key == "top_k" and v == 0):  # top_k 0: unset
                out[key] = v
    fmt = body.get("response_format")
    if fmt is not None:
        if not isinstance(fmt, Mapping) or fmt.get("type") not in (
            "text",
            "json_object",
            "json_schema",
        ):
            raise AskError(400, "response_format.type must be text, json_object or json_schema")
        if fmt.get("type") != "text":  # text is the default: nothing to carry
            out["response_format"] = dict(fmt)
    ptc = body.get("parallel_tool_calls")
    if ptc is not None:
        if not isinstance(ptc, bool):
            raise AskError(400, "parallel_tool_calls must be true or false")
        if ptc is False:  # true is every provider's default: nothing to carry
            out["parallel_tool_calls"] = False
    return out


def _include_usage(value: Any) -> bool:
    return isinstance(value, Mapping) and value.get("include_usage") is True


REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# Sub-keys of a buyer's ``reasoning`` that do not change what is generated, so they are
# accepted and not sent: ``exclude`` (OpenRouter: whether the reasoning text is returned;
# the gateway never relays reasoning text, so it is always excluded).
REASONING_IGNORED_KEYS = frozenset({"exclude"})
MSG_BAD_REASONING = (
    'reasoning must be {"effort": "none"|"minimal"|"low"|"medium"|"high"|"xhigh"|"max"} '
    'or {"enabled": true} (an "exclude" key is accepted and has no effect)'
)


def valid_reasoning(value: Any) -> bool:
    """The menu's own spelling, one key: ``{"effort": E}`` or ``{"enabled": true}``."""
    if not isinstance(value, Mapping) or len(value) != 1:
        return False
    ((k, v),) = value.items()
    return (k == "effort" and v in REASONING_EFFORTS) or (k == "enabled" and v is True)


def named_reasoning(value: Any) -> Mapping[str, Any] | None:
    """A buyer's ``reasoning`` on a NAMED model -> the setting sent (menu spelling), or None
    for none. Sub-keys in ``REASONING_IGNORED_KEYS`` are dropped first (they change nothing
    generated); what is left must be one documented setting, else ``AskError`` (400): the
    request asks for something no route here can do as asked (a token budget, reasoning
    switched off, an unknown level). An object left empty means no setting."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise AskError(400, MSG_BAD_REASONING)
    kept = {k: v for k, v in value.items() if k not in REASONING_IGNORED_KEYS}
    if not kept:
        return None
    if not valid_reasoning(kept):
        raise AskError(400, MSG_BAD_REASONING)
    return kept


def read_route_query(raw: Mapping[str, Any], max_chars: int) -> str:
    """The question in a ``POST /v1/route`` body: the latest user turn, or ``query``."""
    messages = raw.get("messages")
    fallback = raw.get("query")
    q = routing_query(
        messages if isinstance(messages, list) else None,
        fallback=fallback if isinstance(fallback, str) else "",
    )
    if not isinstance(q, str) or not q.strip():
        raise AskError(400, BAD_BODY)
    if len(q) > max_chars:
        raise AskError(400, f"query too long for the demo ({max_chars} chars max)")
    return q


# --------------------------------------------------------------------------- buyer headers


@dataclass(frozen=True)
class Supply:
    """The buyer's ``X-Fugal-Providers`` header (an optional, per-request narrowing that
    can never widen the API key's supplier list). ``classes`` and ``supplier_ids`` are both
    None when it was not sent; otherwise a route is allowed if its class OR its supplier id
    was listed."""

    classes: frozenset[SupplierClass] | None = None
    supplier_ids: frozenset[str] | None = None

    @property
    def restricted(self) -> bool:
        return self.classes is not None

    @property
    def selector_classes(self) -> frozenset[SupplierClass] | None:
        """What to hand ``SelectionInput.allow_classes``. The selector can only restrict
        by class, so when supplier ids were listed it is left open and ``allows`` is
        applied to its answer."""
        if self.classes is None or self.supplier_ids:
            return None
        return self.classes

    def allows(self, route: SupplierRoute) -> bool:
        if self.classes is None:
            return True
        return route.cls in self.classes or route.supplier_id in (self.supplier_ids or ())


def refuse_removed_presets(headers: Mapping[str, str]) -> None:
    """``X-Fugal-Preset`` / ``X-Fugal-Supply`` (presets removed 2026-12-14): the value that
    meant "every supplier" is accepted without effect; any other value, or an empty one, is
    a 400 ``preset_removed`` (``PRESET_NO_OP``: never silently served wider than asked)."""
    for header, no_op in PRESET_NO_OP.items():
        raw = headers.get(header)
        if raw is None or raw.strip().lower() == no_op:
            continue
        name = "X-Fugal-Preset" if header == H_PRESET else "X-Fugal-Supply"
        raise AskError(
            400,
            MSG_PRESET_REMOVED.format(header=name, no_op=no_op),
            "invalid_request_error",
            CODE_PRESET_REMOVED,
        )


def read_supply(headers: Mapping[str, str], known_suppliers: Collection[str]) -> Supply:
    """Parse ``X-Fugal-Providers`` (and refuse a removed preset header: see
    ``refuse_removed_presets``). A malformed or unknown value is a 400: silently ignoring a
    restriction would send a request where the buyer said not to.
    """
    refuse_removed_presets(headers)
    raw = headers.get(H_PROVIDERS)
    if raw is None:
        return Supply()
    tokens = [t.strip().lower() for t in raw.split(",")]
    if not raw.strip() or any(not t for t in tokens) or len(tokens) > MAX_PROVIDER_TOKENS:
        raise AskError(
            400, "X-Fugal-Providers must be a comma-separated list of classes or supplier ids"
        )
    known = {s.lower(): s for s in known_suppliers}
    classes: set[SupplierClass] = set()
    ids: set[str] = set()
    for t in tokens:
        if not _PROVIDER_TOKEN.match(t):
            raise AskError(400, "X-Fugal-Providers has a value that is not a class or supplier id")
        try:
            classes.add(SupplierClass(t))
            continue
        except ValueError:
            pass
        if t not in known:
            raise AskError(
                400, "X-Fugal-Providers names a class or supplier this gateway does not have"
            )
        ids.add(known[t])
    return Supply(classes=frozenset(classes), supplier_ids=frozenset(ids))
