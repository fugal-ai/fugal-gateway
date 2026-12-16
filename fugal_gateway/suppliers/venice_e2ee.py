"""Venice, with its ``e2ee-*`` models served end-to-end encrypted (docs/VENICE_E2EE.md).

The Venice supplier is an ordinary OpenAI-wire supplier (``OpenAICompatSupplier``) except
for its routes whose upstream model is an ``e2ee-*`` model. Those, and only those:

- are offered (``routes()``) only while the control process's attestation of that model is
  fresh (``attest.venice_e2ee.StatusReader``), and then marked ``attested`` by
  ``venice-e2ee``; with no fresh key the route is not offered at all, and a call already
  selected is declined before any byte is sent (``MSG_NOT_ATTESTED``). Fail closed: an
  ``e2ee-*`` model is NEVER sent plaintext (Venice would accept it as "TEE only");
- encrypt every message's content to the model's attested key (system, user, assistant and
  tool roles: Venice refuses a plaintext assistant turn under E2EE, observed 2026-12-15,
  though its guide names only user and system), with a fresh client key per attempt, and
  send Venice's three ``X-Venice-TEE-*`` headers;
- decrypt each streamed fragment of ``content`` and ``reasoning_content`` (and the whole
  message when not streamed). A fragment that does not open with this request's key, or
  any plaintext where ciphertext must be, ends the answer as unreadable: never shown;
- cannot carry what E2EE would leak or silently drop, so such a request is declined on this
  route (``uncarried``; another route is tried, nothing is marked): tool definitions (both
  operators drop them under E2EE: the model said it had no tools, observed 2026-12-15),
  earlier tool calls (their arguments would travel in clear), and any content part that is
  not text (images, audio, files: E2EE is text only).

Every other Venice route is unchanged.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx

from fugal_gateway.attest import venice_e2ee as e2ee
from fugal_gateway.contracts.types import Delta, SupplierRoute, UpstreamRequest

from .base import (
    MAX_BODY_BYTES,
    MSG_BAD_RESPONSE,
    MSG_CANNOT_CARRY,
    MSG_NOT_ATTESTED,
    DeclinedNow,
    _StreamState,
    error_delta,
)
from .openai_compat import OpenAICompatSupplier
from .output_cap import cap_output

log = logging.getLogger("fugal_gateway.suppliers")

# The roles whose content is encrypted. Any other role (a "developer" turn, a legacy
# "function" turn) is declined rather than guessed at.
ROLES = frozenset({"system", "user", "assistant", "tool"})
# Answer fields that carry model text and so arrive encrypted.
TEXT_FIELDS = ("content", "reasoning_content", "reasoning")


def is_e2ee_route(route: SupplierRoute) -> bool:
    return str(route.upstream_model).startswith(e2ee.MODEL_PREFIX)


def e2ee_problems(req: UpstreamRequest) -> list[str]:
    """What of ``req`` E2EE cannot carry as asked (empty: it can)."""
    out: list[str] = []
    if req.tools:
        out.append("tools (dropped by the TEE under E2EE)")
    for m in req.messages:
        role = m.get("role")
        if role not in ROLES:
            out.append(f"role {role!r} (not carried under E2EE)")
        if m.get("tool_calls") or m.get("function_call"):
            out.append("tool_calls in the conversation (their arguments would travel in clear)")
        c = m.get("content")
        if isinstance(c, list):
            for part in c:
                if not isinstance(part, Mapping) or part.get("type") != "text":
                    out.append("non-text content (E2EE carries text only)")
                    break
        elif c is not None and not isinstance(c, str):
            out.append("content of an unknown shape")
    return sorted(set(out))


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text", "")) for p in content)  # checked: text parts only


class VeniceSupplier(OpenAICompatSupplier):
    """``OpenAICompatSupplier`` for Venice, with its ``e2ee-*`` routes served E2EE.
    ``e2ee_status``: the attestation status (``attest.venice_e2ee.StatusReader``); None:
    no ``e2ee-*`` route is ever offered."""

    def __init__(self, *, e2ee_status: e2ee.StatusReader | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.e2ee_status = e2ee_status
        # The client key of each prepared body, until the stream state takes it (the two
        # steps run back to back with no await between; keyed by the body object itself).
        self._pending: dict[int, tuple[bytes, e2ee.ClientKey]] = {}
        if not self.e2ee_models():  # nothing attested on this supplier: no /health block
            self.attestation_health = None  # type: ignore[method-assign]

    # ---- which routes are offered

    def e2ee_models(self) -> list[str]:
        return sorted({r.upstream_model for r in self._routes if is_e2ee_route(r)})

    def _key(self, route: SupplierRoute) -> e2ee.ModelKey | None:
        if self.e2ee_status is None:
            return None
        return self.e2ee_status.key_for(route.upstream_model)

    def routes(self) -> Sequence[SupplierRoute]:
        out = []
        for r in super().routes():
            if not is_e2ee_route(r):
                out.append(r)
            elif self._key(r) is not None:
                out.append(dataclasses.replace(r, attested=True, attested_by=e2ee.ATTESTATION_KIND))
        return tuple(out)

    def attestation_health(self) -> dict[str, Any]:
        """For /health (``handlers.info.suppliers_health``): ``attested`` only while every
        ``e2ee-*`` model this supplier routes has a fresh key; per model the state."""
        models = self.e2ee_models()
        if self.e2ee_status is None:
            return {
                "kind": e2ee.ATTESTATION_KIND,
                "attested": False,
                "last_reason": "no status file (FUGAL_GATEWAY_VENICE_E2EE_STATUS)",
                "off": models,
            }
        h = self.e2ee_status.health(models)
        off = [m for m in models if not h["models"][m]["attested"]]
        reasons = sorted({str(h["models"][m]["last_reason"] or "stale") for m in off})
        return {
            "kind": e2ee.ATTESTATION_KIND,
            "attested": not off,
            "last_reason": ", ".join(reasons) or None,
            "off": off,
            **h,
        }

    # ---- the answer's length

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        """As every adapter, and on an ``e2ee-*`` route with the buyer's ``max_tokens``
        enforced here: Venice's E2EE models ignore it (paid probe 2026-12-15: 8 asked, 13 to
        147 produced), so the decrypted answer is cut at it (``suppliers.output_cap``)."""
        inner = super().stream(route, req, request_id=request_id)
        if not is_e2ee_route(route):
            return inner
        return cap_output(inner, req.max_tokens, route_id=route.route_id)

    # ---- carry and decline

    def uncarried(self, req: UpstreamRequest) -> list[str]:
        out = super().uncarried(req)
        if str(req.model).startswith(e2ee.MODEL_PREFIX):
            out += e2ee_problems(req)
        return out

    def _declined_now(self, route: SupplierRoute, req: UpstreamRequest) -> str | None:
        if is_e2ee_route(route) and self._key(route) is None:
            return MSG_NOT_ATTESTED
        return super()._declined_now(route, req)

    def _http_for(self, route: SupplierRoute, req: UpstreamRequest) -> httpx.AsyncClient | None:
        # The encryption, not the TLS connection, binds an E2EE prompt to the TEE.
        if is_e2ee_route(route):
            return self._http()
        return super()._http_for(route, req)

    # ---- the request

    def _prepare(
        self, route: SupplierRoute, req: UpstreamRequest
    ) -> tuple[str, bytes, dict[str, str], Any]:
        if not is_e2ee_route(route):
            return super()._prepare(route, req)
        mk = self._key(route)
        if mk is None:
            raise DeclinedNow(MSG_NOT_ATTESTED)
        problems = e2ee_problems(req)
        if problems:  # uncarried() declined it already; never sent part-encrypted
            raise DeclinedNow(MSG_CANNOT_CARRY, ", ".join(problems))
        from fugal_gateway.suppliers.caching import for_adapter

        req = for_adapter(req, self.carries_cache_control)
        body = self.rules.apply_body(self.payload(route, req))
        sealed = []
        for m in body["messages"]:
            m = dict(m)
            text = _text_of(m.get("content"))
            m["content"] = e2ee.encrypt(text, mk.key) if text else ""
            sealed.append(m)
        body["messages"] = sealed
        client = e2ee.ClientKey()
        raw = json.dumps(body).encode()
        if len(self._pending) > 1024:  # only an exception between the two steps leaves one
            self._pending.clear()
        self._pending[id(raw)] = (raw, client)
        headers = {
            e2ee.HEADER_CLIENT_KEY: client.public_hex,
            e2ee.HEADER_MODEL_KEY: mk.key_hex,
            e2ee.HEADER_ALGO: e2ee.SIGNING_ALGO,
        }
        return self.url, raw, headers, None

    def _on_prepared(self, route: SupplierRoute, body: bytes, st: _StreamState) -> None:
        held = self._pending.pop(id(body), None)
        st.e2ee = held[1] if held is not None and held[0] is body else None
        if is_e2ee_route(route) and st.e2ee is None:  # never read an E2EE answer unkeyed
            raise RuntimeError("an E2EE body was prepared without its client key")
        super()._on_prepared(route, body, st)

    # ---- the answer

    def _open(self, holder: Mapping[str, Any], client: e2ee.ClientKey) -> dict[str, Any]:
        out = dict(holder)
        for name in TEXT_FIELDS:
            v = out.get(name)
            if v is None or v == "":
                continue
            out[name] = client.decrypt(v)  # E2EEError for plaintext or a wrong key
        return out

    def _event(self, data: bytes, st: _StreamState) -> list[Delta]:
        if st.e2ee is None or data.strip() == b"[DONE]":
            return super()._event(data, st)
        try:
            obj = json.loads(data)
        except ValueError:
            return super()._event(data, st)
        if not isinstance(obj, dict) or obj.get("error"):
            return super()._event(data, st)
        choices = obj.get("choices")
        if isinstance(choices, list) and choices:
            try:
                obj["choices"] = [
                    {**c, "delta": self._open(c["delta"], st.e2ee)}
                    if isinstance(c, dict) and isinstance(c.get("delta"), dict)
                    else c
                    for c in choices
                ]
            except e2ee.E2EEError:
                return self._unreadable(st)
            data = json.dumps(obj).encode()
        return super()._event(data, st)

    def _unreadable(self, st: _StreamState) -> list[Delta]:
        route = st.route.route_id if st.route is not None else "?"
        log.warning(
            "supplier %s route %s: an E2EE answer did not open with the request's key; "
            "stopped, nothing of it shown",
            self.supplier_id,
            route,
        )
        st.ended = True
        return [error_delta(MSG_BAD_RESPONSE, retryable=not st.yielded)]

    async def _read_json(self, resp: httpx.Response, route: SupplierRoute, st: _StreamState) -> Any:
        if st.e2ee is None:
            async for d in super()._read_json(resp, route, st):
                yield d
            return
        raw = bytearray()
        async for chunk in resp.aiter_bytes():
            raw += chunk
            if len(raw) > MAX_BODY_BYTES:
                st.ended = True
                yield error_delta(MSG_BAD_RESPONSE, retryable=True)
                return
        body = bytes(raw)
        try:
            obj = json.loads(body)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("choices"), list) and not obj.get("error"):
            try:
                obj["choices"] = [
                    {**c, "message": self._open(c["message"], st.e2ee)}
                    if isinstance(c, dict) and isinstance(c.get("message"), dict)
                    else c
                    for c in obj["choices"]
                ]
            except e2ee.E2EEError:
                for d in self._unreadable(st):
                    yield d
                return
            body = json.dumps(obj).encode()
        async for d in super()._read_json(_Whole(body), route, st):
            yield d


class _Whole:
    """A read response body, handed back to the base reader."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def aiter_bytes(self):  # noqa: ANN201
        yield self._body
