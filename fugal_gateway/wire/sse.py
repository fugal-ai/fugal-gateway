"""Server-sent-event framing for both stream shapes. Bytes out, no I/O.

OpenAI chat:  ``data: <json>\\n\\n`` per chunk, ended by ``data: [DONE]\\n\\n``.
Anthropic:    ``event: <kind>\\ndata: <json>\\n\\n`` per event, and NO ``[DONE]``: a client
              that waits for one hangs.

JSON is dumped with ``json.dumps`` defaults, byte-for-byte what the old server wrote.
"""

from __future__ import annotations

import json
from typing import Any

SSE_HEADERS = {"cache-control": "no-cache"}
SSE_MEDIA_TYPE = "text/event-stream"
DONE = b"data: [DONE]\n\n"


def data_frame(obj: Any) -> bytes:
    """One OpenAI-style frame: ``data: <json>`` and a blank line."""
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def event_frame(kind: str, obj: Any) -> bytes:
    """One Anthropic-style frame: ``event: <kind>``, ``data: <json>`` and a blank line."""
    if "\n" in kind or "\r" in kind:
        raise ValueError("event kind must be one line")
    return b"event: " + kind.encode() + b"\ndata: " + json.dumps(obj).encode() + b"\n\n"


def parse_frames(raw: bytes | str) -> list[tuple[str | None, str]]:
    """Split an SSE body into ``(event or None, data text)`` pairs. For tests and clients."""
    text = raw.decode() if isinstance(raw, bytes) else raw
    out: list[tuple[str | None, str]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event, data = None, []
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        out.append((event, "\n".join(data)))
    return out
