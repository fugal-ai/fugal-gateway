"""Helpers shared by the application tests: SSE parsing, frame-by-frame shape alignment
against the golden fixtures, and a raw ASGI caller that can hang up mid-response."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any

from fugal_gateway.wire.sse import parse_frames
from tests.shape import same_shape


def chat_frames(body: bytes | str) -> list[dict[str, Any]]:
    """The JSON frames of a chat stream; asserts it ends with exactly one ``[DONE]``."""
    frames = parse_frames(body)
    assert frames, "empty stream"
    assert all(event is None for event, _ in frames)
    assert frames[-1][1] == "[DONE]"
    assert sum(1 for _, d in frames if d == "[DONE]") == 1
    return [json.loads(d) for _, d in frames[:-1]]


def message_frames(body: bytes | str) -> list[dict[str, Any]]:
    """The frames of a messages stream as ``{"event", "data"}``; asserts there is no
    ``[DONE]`` and every event line names its data's type."""
    frames = parse_frames(body)
    assert frames, "empty stream"
    out = []
    for event, data in frames:
        assert event is not None and data != "[DONE]"
        obj = json.loads(data)
        assert obj["type"] == event
        out.append({"event": event, "data": obj})
    return out


def collapse(templates: Sequence[Any]) -> list[Any]:
    """Drop a fixture frame that has the same shape as the one before it (the fixtures
    show two text deltas; a real stream has any number)."""
    out: list[Any] = []
    for t in templates:
        if out and not same_shape(t, out[-1]) and not same_shape(out[-1], t):
            continue
        out.append(t)
    return out


def align(actual: Sequence[Any], fixture: Sequence[Any], extras: Sequence[Any] = ()) -> list[int]:
    """Match a stream to its fixture frame by frame, by shape, in order.

    Every actual frame must have the shape of the current fixture frame or of a later one
    (never an earlier one), every fixture frame must be used at least once, and a frame
    that fits no fixture frame must fit one of ``extras`` (shapes the contract's prose
    defines but the fixture does not show). Returns, per actual frame, the fixture index
    it matched, or ``-1 - k`` for extra ``k``."""
    templates = collapse(fixture)
    at, used, out = 0, set(), []
    for i, frame in enumerate(actual):
        for k in range(at, len(templates)):
            if not same_shape(frame, templates[k]):
                at = k
                used.add(k)
                out.append(k)
                break
        else:
            for k, extra in enumerate(extras):
                if not same_shape(frame, extra):
                    out.append(-1 - k)
                    break
            else:
                closest = min((same_shape(frame, t) for t in templates[at:]), key=len, default=[])
                raise AssertionError(
                    f"frame {i} fits no fixture frame from position {at} on:\n  "
                    + "\n  ".join(closest)
                    + f"\n  frame: {json.dumps(frame)[:300]}"
                )
    missing = sorted(set(range(len(templates))) - used)
    assert not missing, f"fixture frames never sent: {missing}"
    return out


class RawCall:
    """One HTTP request driven straight through the ASGI interface, so a test can watch
    the response arrive chunk by chunk and hang up whenever it likes (httpx's ASGI
    transport buffers the whole response and cannot)."""

    def __init__(
        self, app: Any, path: str, body: Any, headers: dict[str, str], method: str = "POST"
    ) -> None:
        self.app = app
        self.raw = json.dumps(body).encode()
        self.scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"localhost"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(self.raw)).encode()),
                *((k.lower().encode(), v.encode()) for k, v in headers.items()),
            ],
            "client": ("127.0.0.1", 50001),
            "server": ("localhost", 8090),
        }
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.chunks: list[bytes] = []
        self.ended = False
        self._sent_body = False
        self._hang_up = asyncio.Event()
        self._changed = asyncio.Condition()
        self.task: asyncio.Task[None] | None = None

    async def _receive(self) -> dict[str, Any]:
        if not self._sent_body:
            self._sent_body = True
            return {"type": "http.request", "body": self.raw, "more_body": False}
        await self._hang_up.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict[str, Any]) -> None:
        async with self._changed:
            if message["type"] == "http.response.start":
                self.status = message["status"]
                self.headers = {k.decode(): v.decode() for k, v in message["headers"]}
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    self.chunks.append(message["body"])
                if not message.get("more_body"):
                    self.ended = True
            self._changed.notify_all()

    def start(self) -> RawCall:
        self.task = asyncio.create_task(self.app(self.scope, self._receive, self._send))
        return self

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)

    async def until(self, predicate, timeout: float = 5.0) -> None:
        async with self._changed:
            await asyncio.wait_for(self._changed.wait_for(lambda: predicate(self)), timeout)

    async def hang_up(self) -> None:
        """The client closes the connection. Waits for the handler to return."""
        self._hang_up.set()
        assert self.task is not None
        await asyncio.wait_for(self.task, 5.0)

    async def finish(self, timeout: float = 5.0) -> None:
        assert self.task is not None
        await asyncio.wait_for(self.task, timeout)
