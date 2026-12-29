"""Health and capability checks of registered relays.

Two checks, both through the pinned connection:

- **Health**, per worker: ``GET /healthz``. Free.
- **Capability**, per worker and offered provider: the provider's model list, then a
  ONE-TOKEN request for one of the miner's offered models, through the relay with the node
  key, the provider and one slot (slots take turns). This is the only check that proves
  the miner's key for that provider works, and it spends a little of the MINER's provider
  credit, so it runs rarely: by default once an hour per provider when healthy and every
  ten minutes while a provider is proving itself. Both rates are settings. A check is
  skipped when the worker's last health check failed. Nothing here runs unless the control
  loop calls ``run_due``; a test or a rehearsal against a fake relay costs nothing.

Counting
--------
N consecutive failures suspend; M consecutive successes make (or restore) healthy. A new
worker, a worker whose attestation failed, and a worker the operator un-suspended all
start on probation and need the same M successes before they are eligible. The same rule
runs separately for the worker (health) and for each of its providers (capability).

What a relay's status means (docs/CONTRACTS.md section 7): 401 the relay rejected the
gateway's node key, 421 the slot is not one the relay has, 501 the relay has no such
provider or holds no key for it, 429 the key is saturated. Anything else is recorded as
``http_<n>``. The relay passes a provider's own status through unchanged, so a 401 is the
relay's only when its body is the relay's refusal (``{"error": "bad_node_key"}``); a 401
with any other body is the provider rejecting the miner's key (``provider_key_rejected``).

Never logged: the node secret, any header value, any body.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
import jsonschema
from ulid import ULID

from fugal_gateway import schemas
from fugal_gateway.contracts import relay
from fugal_gateway.contracts.types import (
    SUPPLY_TIERS,
    UNKNOWN_UPSTREAM_CLASS,
    SupplierClass,
    TrustTier,
)
from fugal_gateway.stream.relay import model_matches
from fugal_gateway.suppliers.rules import merge_forced

from .attest import RelayHttp, is_pin_mismatch
from .store import (
    ATTEST_OK,
    HEALTHY,
    PROBATION,
    SUSPENDED,
    NodeSecret,
    ProviderRow,
    RegistryStore,
    WorkerRow,
)

log = logging.getLogger("fugal_gateway.registry")

MAX_PROBE_BYTES = 256 * 1024

P_OK = "ok"
P_NODE_KEY = "node_key_rejected"  # 401: the relay holds another node secret than ours
P_PROVIDER_KEY = "provider_key_rejected"  # 401 from the provider, passed through the relay
P_PROVIDER_MISSING = "provider_missing"  # 501: no such provider on the relay, or no key
P_SLOT_MISMATCH = "slot_mismatch"
P_SATURATED = "saturated"
P_UNREACHABLE = "unreachable"
P_TIMEOUT = "timeout"
P_TLS_PIN = "tls_key_mismatch"
P_BAD_RESPONSE = "bad_response"
P_MODEL_MISMATCH = "model_mismatch"
P_MODEL_NOT_LISTED = "model_not_listed"
P_UNHEALTHY = "unhealthy"
P_ERROR = "probe_error"
P_NO_USAGE = "usage_not_reported"
# The provider's own refusals that mean one thing in plain words (lab run 2026-11-29).
P_OUT_OF_CREDIT = "provider_out_of_credit"
P_MODEL_ACCESS = "model_not_available_to_account"

# What a miner is shown for a reason code (registry status, offer hint).
PLAIN_REASONS: Mapping[str, str] = {
    P_OUT_OF_CREDIT: "Your provider account has no balance (or its billing is off). Top it "
    "up; the gateway checks again by itself.",
    P_MODEL_ACCESS: "Your provider account does not have access to this model. Offer it "
    "only from an account that can serve it.",
    P_NO_USAGE: "The provider answered without reporting usage, so the answer cannot be "
    "billed. Check the provider and the relay.",
    P_TIMEOUT: "The provider did not answer the check in time.",
}

_STATUS_REASON = {
    401: P_NODE_KEY,
    421: P_SLOT_MISMATCH,
    429: P_SATURATED,
    501: P_PROVIDER_MISSING,
}


# The relay's own refusals carry {"error": "<code>"} (a string); a provider's error body
# is an object. The one relay code a 401 can carry:
RELAY_BAD_NODE_KEY = "bad_node_key"


# The relay's own refusal codes (relay/clouds) and what each means for the worker, in the
# words the registry shows a miner (docs/MINERS_OPERATIONS.md).
RELAY_CODE_REASON = {
    "provider_credential_refused": "provider_key_rejected",
    "provider_logging_enabled": "provider_logging_enabled",
    "provider_logging_unknown": "provider_logging_unknown",
    "token_endpoint_failed": "provider_token_service_failed",
    "token_rate_limited": "provider_token_rate_limited",
    "model_not_public": "model_not_public",
    "model_not_offered": "model_not_in_target",
    "reasoning_not_allowed": "reasoning_not_allowed",
    "forced_field": "forced_field_refused",
    "own_key_reply_refused": "own_key_reply_refused",
    "own_key_unverified": "own_key_unverified",
    "checking_provider_logging": "checking_provider_logging",
}


def _provider_error(body: Any) -> tuple[str, str, str]:
    """(code, type, message lower-cased) of a provider's error object, when given."""
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict):
        return "", "", ""
    code = err.get("code") if isinstance(err.get("code"), str) else ""
    kind = err.get("type") if isinstance(err.get("type"), str) else ""
    status = err.get("status") if isinstance(err.get("status"), str) else ""
    message = err.get("message") if isinstance(err.get("message"), str) else ""
    return code, kind or status, message.lower()


def out_of_credit(status: int, body: Any) -> bool:
    """Each provider's documented out-of-credit signal: HTTP 402 (DeepSeek
    ``insufficient_balance_error``, OpenRouter), OpenAI 429 ``insufficient_quota``,
    Anthropic's "credit balance is too low", Google's billing-disabled refusal."""
    code, kind, message = _provider_error(body)
    if status == 402:
        return True
    if status == 429 and code == "insufficient_quota":
        return True
    if "credit balance is too low" in message or kind == "insufficient_balance_error":
        return True
    return status == 403 and ("billing" in message or code == "BILLING_DISABLED")


def model_access_denied(status: int, body: Any) -> bool:
    """The provider says this account cannot use the model (404 ``model_not_found``, or a
    "does not have access" refusal), while the key itself works."""
    code, _kind, message = _provider_error(body)
    if code == "model_not_found" or "does not have access" in message:
        return True
    return status == 404 and isinstance(body, dict) and isinstance(body.get("error"), dict)


# Failures that are about the MODEL a capability check asked for, not about the miner's
# key, account, relay or network (2026-12-21: SayGM stopped serving the cheapest offered
# model, answered 503, and the provider check asked for that model forever, holding back
# every offer through the provider). After one of these, the next provider check asks the
# miner's next-cheapest offered model instead (``Prober._choose_model``). The provider
# still has to pass a real request; the model's own offer stays out until its own check
# passes. A plain upstream 5xx is counted: the relay passes the provider's status through,
# and when the whole provider is down every model fails the same way, so nothing passes
# and nothing more is spent (one request per check either way). NOT counted, because
# another model cannot fix them: the node key, the provider key (401), credit, logging,
# slots, saturation (429), transport, TLS pin, an unreadable answer, missing usage.
MODEL_FAULTS = frozenset(
    {
        P_MODEL_NOT_LISTED,
        P_MODEL_ACCESS,
        P_MODEL_MISMATCH,
        "model_not_in_target",
        "model_not_public",
        "http_400",
        "http_404",
        "http_410",
        "http_422",
        "http_500",
        "http_502",
        "http_503",
        "http_504",
    }
)


def is_model_fault(reason: str) -> bool:
    """Whether a failed check's reason is about the model asked for (``MODEL_FAULTS``)."""
    return reason in MODEL_FAULTS


def reason_for_status(status: int, body: Any = None) -> str:
    if status == 200:
        return P_OK
    code = body.get("error") if isinstance(body, dict) else None
    if isinstance(code, str) and code in RELAY_CODE_REASON:
        return RELAY_CODE_REASON[code]
    if out_of_credit(status, body):
        return P_OUT_OF_CREDIT
    if model_access_denied(status, body):
        return P_MODEL_ACCESS
    if status == 401 and code != RELAY_BAD_NODE_KEY:
        return P_PROVIDER_KEY
    return _STATUS_REASON.get(status, f"http_{status}")


@dataclass(frozen=True)
class ProbeConfig:
    health_interval_s: int = 60
    capability_interval_s: int = 3600  # a healthy provider: one paid token an hour
    proving_interval_s: int = 600  # a provider on probation or suspended
    fail_threshold: int = 3  # N
    restore_threshold: int = 3  # M
    capability_enabled: bool = True
    concurrency: int = 8
    # Each offered model's own check once it passed (or settled failing): every 6 hours,
    # so at most 4 a day per model (catalog probe spec: at most its token cap each).
    model_interval_s: int = 6 * 3600

    def __post_init__(self) -> None:
        for name in ("health_interval_s", "capability_interval_s", "proving_interval_s"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                raise ValueError(f"{name} must be a positive integer number of seconds")
        if self.fail_threshold < 1 or self.restore_threshold < 1 or self.concurrency < 1:
            raise ValueError("thresholds and concurrency must be at least 1")


def step(
    state: str, ok_streak: int, fail_streak: int, ok: bool, cfg: ProbeConfig
) -> tuple[str, int, int]:
    """One result into the counting rule. Returns (state, ok_streak, fail_streak)."""
    if ok:
        ok_streak, fail_streak = ok_streak + 1, 0
        if state != HEALTHY and ok_streak >= cfg.restore_threshold:
            state = HEALTHY
    else:
        ok_streak, fail_streak = 0, fail_streak + 1
        if state != SUSPENDED and fail_streak >= cfg.fail_threshold:
            state = SUSPENDED
    return state, ok_streak, fail_streak


# ------------------------------------------------------------------ what to send


@dataclass(frozen=True)
class ProviderWire:
    """How to call one provider through a relay: its wire, paths, forced fields, the
    reasoning fields it documents, and the model-id shapes it refuses (``upstreams.json``).

    A TEMPLATED provider (``host_template``: Vertex AI) has no fixed host or path: the
    host and the ``{project}`` and ``{region}`` of its path come from the worker's
    attested ``target`` row, and requests are ``<path><model>:<method>``."""

    wire: str = "openai"
    models_path: str | None = "/v1/models"
    chat_path: str = "/v1/chat/completions"
    # The body field that caps output on the OpenAI wire. OpenAI's own API documents
    # `max_tokens` as deprecated and refuses it for its reasoning models, which take
    # `max_completion_tokens`; other OpenAI-shaped hosts take `max_tokens`.
    token_field: str = "max_tokens"
    # Body fields the relay forces for this provider (``upstreams.json`` ``force_body``):
    # the relay refuses a request that sets one to another value, so every request the
    # gateway sends through it (buyer calls and these probes) carries the forced value.
    force_body: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)
    # ``force_body_siblings``: for a dotted forced name, the only other keys its object may
    # carry (OpenRouter's ``provider``): every other key is removed before sending.
    force_siblings: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)
    templated: bool = False
    # A templated provider's host rule (``host_template`` ``vertex_region``): the suffix
    # and the regions the relay's list allows.
    host_suffix: str = ""
    regions: tuple[str, ...] = field(default=(), compare=False, hash=False)
    # The reasoning fields and values the provider documents (``reasoning``), dotted name
    # -> a value list or {"min", "max"}; empty when it documents none.
    reasoning: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)
    refuse_model_prefixes: tuple[str, ...] = ()
    refuse_model_substrings: tuple[str, ...] = ()
    # The relay refuses replies served with the account's own key (OpenRouter BYOK).
    own_key_check: bool = False
    # The relay reads the provider's logging switch (Vertex); else logging is not
    # verifiable for this provider.
    logging_checked: bool = False

    def template_host(self, region: Any) -> str | None:
        """The host a templated provider's region makes, by the relay's rule
        (``global``: ``aiplatform.<suffix>``; ``us``/``eu``: ``aiplatform.<r>.rep.<suffix>``;
        one region: ``<r>-aiplatform.<suffix>``); None for a region its list does not allow."""
        if not self.templated or not isinstance(region, str) or region not in self.regions:
            return None
        if region == "global":
            return f"aiplatform.{self.host_suffix}"
        if region in ("us", "eu"):
            return f"aiplatform.{region}.rep.{self.host_suffix}"
        return f"{region}-aiplatform.{self.host_suffix}"

    def target_problem(self, target: Mapping[str, Any] | None) -> str | None:
        """Why a templated provider's ``target`` cannot be the one the relay is bound to
        (checked by the gateway too, at registration and on every snapshot build); None
        when it can."""
        if not isinstance(target, Mapping):
            return "no target"
        want = self.template_host(target.get("region"))
        if want is None:
            return f"region {target.get('region')!r} is not on the relay's list"
        if str(target.get("host", "")).lower() != want:
            return f"host is not {want}, the host its region makes"
        if not isinstance(target.get("project"), str) or not target["project"]:
            return "no project"
        return None

    def call_path(self, model: str, stream: bool, target: Mapping[str, Any] | None = None) -> str:
        """The request target for ``model``. A templated provider needs the worker's
        ``target`` (``project`` and ``region``); ``ValueError`` without one."""
        if self.templated:
            if not target or not target.get("project") or not target.get("region"):
                raise ValueError("a templated provider needs the worker's target")
            base = self.chat_path.format(project=target["project"], region=target["region"])
            if self.wire == "gemini":
                method = ":streamGenerateContent?alt=sse" if stream else ":generateContent"
            else:
                method = ":streamRawPredict" if stream else ":rawPredict"
            return base + model + method
        if self.wire == "gemini":
            path = self.chat_path.replace("{model}", model)
            if stream:
                if path.endswith(":generateContent"):
                    path = path[: -len(":generateContent")] + ":streamGenerateContent"
                return path + "?alt=sse"
            return path
        return self.chat_path

    @property
    def body_names_model(self) -> bool:
        """Whether the body carries ``model`` (Claude on Vertex takes it in the path)."""
        return not (self.templated and self.wire == "anthropic") and self.wire != "gemini"

    def refuses_model(self, model: str) -> bool:
        """Whether the model id has a shape the provider documents as a customer's own
        model (``refuse_model_prefixes`` / ``_substrings``; case ignored)."""
        low = model.lower()
        return any(low.startswith(p.lower()) for p in self.refuse_model_prefixes) or any(
            sub.lower() in low for sub in self.refuse_model_substrings
        )

    def finish_body(self, body: dict[str, Any]) -> dict[str, Any]:
        """The body as the relay will accept it: siblings of a forced object cut to the
        listed ones, then the forced fields set (``rules.merge_forced``)."""
        for name, allowed in self.force_siblings.items():
            obj = body.get(name)
            if isinstance(obj, dict) and isinstance(allowed, list | tuple):
                keep = set(allowed) | {
                    k.split(".", 1)[1] for k in self.force_body if k.startswith(name + ".")
                }
                for k in [k for k in obj if k not in keep]:
                    del obj[k]
        return merge_forced(body, self.force_body)

    def chat_request(
        self,
        model: str,
        target: Mapping[str, Any] | None = None,
        probe: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """(path, extra headers, JSON body) of the capability request: a token cap large
        enough for every listed maker by default (``DEFAULT_PROBE_MAX_TOKENS``, 16: OpenAI
        refuses a 1-token cap on its reasoning models), or the model's own probe (catalog
        ``capabilities.probe``: a token cap and a reasoning effort that let a model that
        thinks first finish)."""
        from fugal_gateway.catalog.capabilities import DEFAULT_PROBE_MAX_TOKENS

        cap = int((probe or {}).get("max_tokens") or DEFAULT_PROBE_MAX_TOKENS)
        path, extra, body = self._chat_request(model, target, cap)
        effort = (probe or {}).get("effort")
        if effort:
            from fugal_gateway.suppliers.carry import deep_merge, translate_reasoning

            native = translate_reasoning({"effort": effort}, wire=self.wire, allowed=self.reasoning)
            if native:
                body = deep_merge(body, native)
        return path, extra, self.finish_body(body)

    def _chat_request(
        self, model: str, target: Mapping[str, Any] | None, cap: int
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        if self.wire == "anthropic":
            body: dict[str, Any] = {
                "model": model,
                "max_tokens": cap,
                "messages": [{"role": "user", "content": "ping"}],
            }
            if not self.body_names_model:
                del body["model"]
                return self.call_path(model, False, target), {}, body
            return self.chat_path, {"anthropic-version": "2023-06-01"}, body
        if self.wire == "gemini":
            body = {
                "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
                "generationConfig": {"maxOutputTokens": cap},
            }
            return self.call_path(model, False, target), {}, body
        body = {
            "model": model,
            self.token_field: cap
            if self.token_field == "max_tokens"
            else max(cap, COMPLETION_PROBE_TOKENS),
            "stream": False,
            "messages": [{"role": "user", "content": "ping"}],
        }
        return self.chat_path, {}, body

    def model_ids(self, listing: Any) -> list[str]:
        """Model ids out of a model-list answer; empty when the shape is not recognised."""
        if not isinstance(listing, dict):
            return []
        rows = listing.get("models") if self.wire == "gemini" else listing.get("data")
        if not isinstance(rows, list):
            return []
        key = "name" if self.wire == "gemini" else "id"
        ids = [r.get(key) for r in rows if isinstance(r, dict)]
        return [i.removeprefix("models/") for i in ids if isinstance(i, str)]

    def reports_usage(self, answer: Any) -> bool:
        """Whether a whole answer carries the usage the gateway bills by."""
        if not isinstance(answer, dict):
            return False
        return isinstance(answer.get("usageMetadata" if self.wire == "gemini" else "usage"), dict)

    def echo(self, answer: Any) -> str | None:
        if not isinstance(answer, dict):
            return None
        echo = answer.get("modelVersion" if self.wire == "gemini" else "model")
        return echo if isinstance(echo, str) and echo else None


_WIRE_DEFAULTS: Mapping[str, ProviderWire] = {
    "openai": ProviderWire(),
    "anthropic": ProviderWire("anthropic", "/v1/models", "/v1/messages"),
    "gemini": ProviderWire("gemini", "/v1beta/models", "/v1beta/models/{model}:generateContent"),
}
_CHAT_SUFFIX = {"openai": "/chat/completions", "anthropic": "/messages"}
# Providers on the OpenAI wire that take `max_completion_tokens` (see ProviderWire).
COMPLETION_TOKEN_PROVIDERS = frozenset({"openai"})
# A reasoning model can spend its first tokens thinking; a small budget still answers 200.
COMPLETION_PROBE_TOKENS = 16


@dataclass(frozen=True)
class ProbePlan:
    """Provider -> wire, and provider -> supplier class. A provider not listed is asked the
    OpenAI way, and its class is unknown: ``class_for`` then answers
    ``UNKNOWN_UPSTREAM_CLASS`` (reseller, the strictest), so a relay route through it is
    served only to buyers who chose "Best price"."""

    wires: Mapping[str, ProviderWire] = field(default_factory=dict)
    default: ProviderWire = field(default_factory=ProviderWire)
    classes: Mapping[str, SupplierClass] = field(default_factory=dict)
    hosts: Mapping[str, str] = field(default_factory=dict)

    def wire_for(self, provider: str) -> ProviderWire:
        return self.wires.get(provider, self.default)

    def class_for(self, provider: str) -> SupplierClass:
        """The class of the upstream a relay calls for ``provider``, from the approved
        upstream list; ``UNKNOWN_UPSTREAM_CLASS`` for a provider the list does not name."""
        return self.classes.get(provider, UNKNOWN_UPSTREAM_CLASS)

    @classmethod
    def from_upstreams(cls, doc: Any) -> ProbePlan:
        """Build the plan from a relay image's ``upstreams.json`` (schema ``upstreams``).

        The wire comes from the file. The paths are the wire's usual ones unless the
        file lists a path with the same ending, in which case that one is used; a model
        list path the file does not list is skipped, because the relay would refuse it.
        """
        try:
            schemas.validate("upstreams", doc)
        except jsonschema.ValidationError as e:
            where = "/".join(str(p) for p in e.absolute_path) or "<root>"
            raise ValueError(f"upstreams.json: at {where}: failed {e.validator}") from e
        wires: dict[str, ProviderWire] = {}
        classes: dict[str, SupplierClass] = {}
        hosts: dict[str, str] = {}
        for up in doc["upstreams"]:
            if "host" in up:
                hosts[up["provider"]] = str(up["host"]).strip().lower()
            elif "host_template" not in up:
                raise ValueError(f"upstreams.json: {up['provider']} has no host")
            # The schema allows every class but miner; a provider listed twice keeps the
            # strictest class it was given (its last wire, as before).
            kind = SupplierClass(up["class"])
            prev = classes.get(up["provider"])
            if prev is None or SUPPLY_TIERS[kind].behind_miner is TrustTier.ALL:
                classes[up["provider"]] = kind
            base = _WIRE_DEFAULTS[up["wire"]]
            extras: dict[str, Any] = {
                "force_body": dict(up.get("force_body") or {}),
                "force_siblings": dict(up.get("force_body_siblings") or {}),
                "reasoning": dict(up.get("reasoning") or {}),
                "refuse_model_prefixes": tuple(up.get("refuse_model_prefixes") or ()),
                "refuse_model_substrings": tuple(up.get("refuse_model_substrings") or ()),
                "own_key_check": bool(up.get("refuse_own_key_replies")),
                "logging_checked": bool(up.get("logging_check")),
            }
            paths: list[str] = list(up["paths"])
            if "host_template" in up:
                # Vertex: <path with {project} and {region}><model>:<method>; no model list.
                tpl = up["host_template"]
                wires[up["provider"]] = dataclasses.replace(
                    base,
                    models_path=None,
                    chat_path=paths[0],
                    templated=True,
                    host_suffix=str(tpl.get("suffix", "")).lower(),
                    regions=tuple(tpl.get("regions") or ()),
                    **extras,
                )
                continue
            if up["wire"] == "gemini":
                # The model list (GET /v1beta/models) only where the file lists that path:
                # an entry on ``/v1beta/models/`` (relay image 4's ``saygm_gemini``, whose
                # host answers 404 there) forwards only generateContent calls, and the relay
                # would refuse the list. The call path is the wire's own.
                listed = base.models_path if base.models_path in paths else None
                wires[up["provider"]] = dataclasses.replace(base, models_path=listed, **extras)
                continue
            suffix = _CHAT_SUFFIX[up["wire"]]
            chat = next((p for p in paths if p.endswith(suffix)), base.chat_path)
            models = next((p for p in paths if p.endswith("/models")), None)
            field_name = (
                "max_completion_tokens"
                if up["wire"] == "openai" and up["provider"] in COMPLETION_TOKEN_PROVIDERS
                else "max_tokens"
            )
            wires[up["provider"]] = ProviderWire(up["wire"], models, chat, field_name, **extras)
        return cls(wires=wires, classes=classes, hosts=hosts)


# ------------------------------------------------------------------ the prober


@dataclass(frozen=True)
class ProbeOutcome:
    ok: bool
    reason: str = P_OK


@dataclass
class ProbeReport:
    health_checks: int = 0
    capability_checks: int = 0
    changes: list[tuple[str, str, str, str]] = field(default_factory=list)
    """(worker id, provider or "", new state, reason) for every state that moved."""


def _transport_reason(e: httpx.HTTPError) -> str:
    if is_pin_mismatch(e):
        return P_TLS_PIN
    if isinstance(e, httpx.TimeoutException):
        return P_TIMEOUT
    return P_UNREACHABLE


async def _read_capped(resp: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.aiter_bytes():
        size += len(chunk)
        if size > MAX_PROBE_BYTES:
            raise ValueError("probe answer too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _call(
    client: httpx.AsyncClient,
    method: str,
    path: str,
    headers: Mapping[str, str],
    body: Any = None,
    timeout_s: float | None = None,
) -> tuple[int, Any]:
    """(status, parsed JSON or None). Raises httpx.HTTPError or ValueError. The body of a
    refusal is parsed too: it says whether the relay or the provider refused."""
    kwargs: dict[str, Any] = {"headers": dict(headers)}
    if body is not None:
        kwargs["json"] = body
    if timeout_s is not None:
        kwargs["timeout"] = timeout_s
    async with client.stream(method, path, **kwargs) as resp:
        raw = await _read_capped(resp)
        try:
            return resp.status_code, json.loads(raw)
        except ValueError:
            return resp.status_code, None


class Prober:
    """Runs the checks that are due and records the results in the store.

    ``pick_model(hotkey, provider)`` names the upstream models the one-token request may ask
    for, in order of preference (the miner's own offered models, cheapest first; a bare
    string is one model), or nothing when the miner offers nothing usable for that
    provider, in which case no paid check is made. The check asks for the first one whose
    own last check on this worker did not fail for a reason about the model
    (``MODEL_FAULTS``); when every one did, the first (``_choose_model``).

    ``admit(worker)`` says whether the worker's miner may serve at all (invited, current
    terms, registered on the subnet). A worker that is not admitted is not probed, so no
    credit is spent on a relay that cannot be routed to whatever the result.
    """

    def __init__(
        self,
        store: RegistryStore,
        http: RelayHttp,
        *,
        pick_model: Callable[[str, str], Sequence[str] | str | None],
        admit: Callable[[WorkerRow], bool] | None = None,
        config: ProbeConfig | None = None,
        plan: ProbePlan | None = None,
        offered_models: Callable[[str, str], list[tuple[str, str, Mapping[str, Any]]]]
        | None = None,
    ) -> None:
        self.store = store
        self.http = http
        self.config = config or ProbeConfig()
        self.plan = plan or ProbePlan()
        self._pick_model = pick_model
        self._admit = admit
        # (hotkey, provider) -> [(product id, upstream model, probe spec)]: each offered
        # model gets its own check (an offer is eligible only once its model passed).
        self._offered = offered_models

    # ---- single checks (no store writes)

    async def check_health(self, worker: WorkerRow, secret: NodeSecret) -> ProbeOutcome:
        try:
            async with self.http.client(worker.endpoint, worker.tls_spki_sha256) as client:
                status, refusal = await _call(
                    client, "GET", relay.HEALTH_PATH, {relay.H_NODE_KEY: secret.reveal()}
                )
        except httpx.HTTPError as e:
            return ProbeOutcome(False, _transport_reason(e))
        except ValueError:
            return ProbeOutcome(False, P_BAD_RESPONSE)
        except Exception as e:  # noqa: BLE001 - a check that cannot run is a failed check
            log.warning("registry: health check errored: %s", type(e).__name__)
            return ProbeOutcome(False, P_ERROR)
        if status == 200:
            return ProbeOutcome(True)
        return ProbeOutcome(
            False, P_UNHEALTHY if status == 503 else reason_for_status(status, refusal)
        )

    async def check_capability(
        self,
        worker: WorkerRow,
        secret: NodeSecret,
        provider: str,
        slot: str,
        model: str,
        target: Mapping[str, Any] | None = None,
        probe: Mapping[str, Any] | None = None,
    ) -> ProbeOutcome:
        """The key accepted, the model answers, usage reported. ``probe``: the model's own
        probe spec (``catalog.capabilities.probe_spec``)."""
        wire = self.plan.wire_for(provider)
        if wire.templated and not target:
            return ProbeOutcome(False, "target_missing")
        if target and target.get("models") and model not in target["models"]:
            # The relay serves a templated provider's pushed models only.
            return ProbeOutcome(False, "model_not_in_target")
        headers = {
            relay.H_NODE_KEY: secret.reveal(),
            relay.H_PROVIDER: provider,
            relay.H_SLOT: slot,
            relay.H_REQUEST_ID: str(ULID()),
            relay.H_UPSTREAM_MODEL: model,
        }
        try:
            async with self.http.client(worker.endpoint, worker.tls_spki_sha256) as client:
                # 1. The model list: free, and it fails first when the key is bad.
                if wire.models_path is not None:
                    status, listing = await _call(client, "GET", wire.models_path, headers)
                    if status != 200:
                        return ProbeOutcome(False, reason_for_status(status, listing))
                    listed = wire.model_ids(listing)
                    if listed and not any(model_matches(model, m) for m in listed):
                        return ProbeOutcome(False, P_MODEL_NOT_LISTED)
                # 2. The model answers (one token, or the model's own probe).
                path, extra, body = wire.chat_request(model, target, probe)
                timeout_s = float((probe or {}).get("timeout_s") or 0) or None
                status, answer = await _call(
                    client, "POST", path, {**headers, **extra}, body, timeout_s=timeout_s
                )
        except httpx.HTTPError as e:
            return ProbeOutcome(False, _transport_reason(e))
        except ValueError:
            return ProbeOutcome(False, P_BAD_RESPONSE)
        except Exception as e:  # noqa: BLE001 - a check that cannot run is a failed check
            log.warning("registry: capability check errored: %s", type(e).__name__)
            return ProbeOutcome(False, P_ERROR)
        if status != 200:
            return ProbeOutcome(False, reason_for_status(status, answer))
        if answer is None:
            return ProbeOutcome(False, P_BAD_RESPONSE)
        echo = wire.echo(answer)
        if echo is not None and not model_matches(model, echo):
            return ProbeOutcome(False, P_MODEL_MISMATCH)
        if not wire.reports_usage(answer):
            return ProbeOutcome(False, P_NO_USAGE)
        return ProbeOutcome(True)

    # ---- the loop body

    def _health_due(self, w: WorkerRow, now: int) -> bool:
        if w.attest_state != ATTEST_OK:
            return False  # an unattested relay is not sent the node secret
        last = w.health_checked_at
        return last is None or now - last >= self.config.health_interval_s

    def _capability_due(self, p: ProviderRow, now: int) -> bool:
        if not self.config.capability_enabled or not p.slots:
            return False
        every = (
            self.config.capability_interval_s
            if p.cap_state == HEALTHY
            else self.config.proving_interval_s
        )
        return p.checked_at is None or now - p.checked_at >= every

    async def _probe_worker(self, worker: WorkerRow, now: int, report: ProbeReport) -> None:
        cfg = self.config
        if worker.admin_suspended or worker.attest_state != ATTEST_OK:
            return  # nothing is sent, and nothing is spent, on a relay that cannot serve
        if self._admit is not None and not self._admit(worker):
            return
        secret = self.store.node_secret(worker.worker_id)
        health_ok = worker.fail_streak == 0
        if self._health_due(worker, now):
            out = await self.check_health(worker, secret)
            state, oks, fails = step(
                worker.health_state, worker.ok_streak, worker.fail_streak, out.ok, cfg
            )
            self.store.record_health(
                worker.worker_id,
                td_pubkey=worker.td_pubkey,
                tls_spki_sha256=worker.tls_spki_sha256,
                state=state,
                reason="" if out.ok else out.reason,
                ok_streak=oks,
                fail_streak=fails,
                ok=out.ok,
                now=now,
            )
            report.health_checks += 1
            health_ok = out.ok
            if state != worker.health_state:
                report.changes.append((worker.worker_id, "", state, out.reason))
                log.info(
                    "registry: worker %s health %s -> %s (%s)",
                    worker.worker_id,
                    worker.health_state,
                    state,
                    out.reason,
                )
        if not health_ok:
            return
        recovered: set[str] = set()  # providers that became healthy in this round
        for p in self.store.providers(worker.worker_id):
            if not self._capability_due(p, now):
                continue
            model = self._choose_model(worker, p.provider)
            if model is None:
                continue
            slot = p.slots[p.next_slot % len(p.slots)]
            out = await self.check_capability(
                worker,
                secret,
                p.provider,
                slot,
                model,
                target=p.target,
                probe=self._probe_for(worker.hotkey, p.provider, model),
            )
            state, oks, fails = step(p.cap_state, p.ok_streak, p.fail_streak, out.ok, cfg)
            self.store.record_capability(
                worker.worker_id,
                p.provider,
                td_pubkey=worker.td_pubkey,
                tls_spki_sha256=worker.tls_spki_sha256,
                state=state,
                reason="" if out.ok else out.reason,
                ok_streak=oks,
                fail_streak=fails,
                ok=out.ok,
                now=now,
                model=model,
            )
            report.capability_checks += 1
            self._record_model(worker, p.provider, model, out, now)
            if state == HEALTHY and p.cap_state != HEALTHY:
                recovered.add(p.provider)
            if state != p.cap_state:
                report.changes.append((worker.worker_id, p.provider, state, out.reason))
                log.info(
                    "registry: worker %s provider %s capability %s -> %s (%s)",
                    worker.worker_id,
                    p.provider,
                    p.cap_state,
                    state,
                    out.reason,
                )
        for p in self.store.providers(worker.worker_id):
            await self._check_models(
                worker, secret, p, now, report, recheck=p.provider in recovered
            )

    def _choose_model(self, worker: WorkerRow, provider: str) -> str | None:
        """The upstream model the provider check asks for: the first of ``pick_model``'s
        list whose own last check on this worker did not fail for a reason about the model
        (``is_model_fault``); when every one did, the one whose own row was checked longest
        ago (round robin), so a provider whose models all fail still never passes, and one
        that comes back after an outage finds a model that answers. One model per check:
        rotating never adds a request. A model left out comes back by itself once its own check
        (``_check_models``, run while the provider passes) passes again."""
        picked = self._pick_model(worker.hotkey, provider)
        if picked is None:
            return None
        ranked = [picked] if isinstance(picked, str) else list(picked)
        if not ranked:
            return None
        if len(ranked) == 1 or self._offered is None:
            return ranked[0]
        checks = self.store.model_checks(worker.worker_id)
        faulty: set[str] = set()
        last: dict[str, int] = {}  # upstream -> when its own row was last checked
        for product, upstream, _spec in self._offered(worker.hotkey, provider):
            row = checks.get((provider, product))
            if row is None:
                continue
            last[upstream] = max(last.get(upstream, 0), int(row["checked_at"]))
            if row["fail_streak"] > 0 and is_model_fault(row["reason"]):
                faulty.add(upstream)
        healthy_first = next((m for m in ranked if m not in faulty), None)
        if healthy_first is not None:
            return healthy_first
        # Every candidate failed for a reason about the model (after a provider-wide outage
        # they all do): ask the one checked longest ago, cheapest first on a tie, so the
        # checks go round the offered models one request at a time. Asking the cheapest
        # for ever would never find out that the others answer again (review, 2026-12-21).
        order = {m: i for i, m in enumerate(ranked)}
        return min(ranked, key=lambda m: (last.get(m, 0), order[m]))

    def _probe_for(self, hotkey: str, provider: str, model: str) -> Mapping[str, Any] | None:
        for _product, upstream, spec in self._offered(hotkey, provider) if self._offered else ():
            if upstream == model:
                return spec
        return None

    def _record_model(
        self, worker: WorkerRow, provider: str, model: str, out: ProbeOutcome, now: int
    ) -> None:
        """The provider check asked one offered model: it is that model's check too."""
        for product, upstream, _spec in (
            self._offered(worker.hotkey, provider) if self._offered else ()
        ):
            if upstream != model:
                continue
            row = self.store.model_checks(worker.worker_id).get((provider, product))
            state, oks, fails = step(
                row["state"] if row else PROBATION,
                row["ok_streak"] if row else 0,
                row["fail_streak"] if row else 0,
                out.ok,
                self.config,
            )
            self.store.record_model_check(
                worker.worker_id,
                provider,
                product,
                state=state,
                reason="" if out.ok else out.reason,
                ok_streak=oks,
                fail_streak=fails,
                now=now,
            )

    def _model_due(self, row: Mapping[str, Any] | None, now: int) -> bool:
        if row is None:
            return True
        fails = row["fail_streak"]
        settled = row["state"] == HEALTHY or fails >= self.config.fail_threshold
        if 0 < fails < self.config.fail_threshold and is_model_fault(row["reason"]):
            # A model that just failed for a reason about itself is checked again at the
            # proving interval until it settles (2026-12-21): a healthy model that died used
            # to wait 6 hours per check, so its offer stayed eligible about 13 hours.
            settled = False
        every = self.config.model_interval_s if settled else self.config.proving_interval_s
        return now - int(row["checked_at"]) >= every

    async def _check_models(
        self,
        worker: WorkerRow,
        secret: NodeSecret,
        p: ProviderRow,
        now: int,
        report: ProbeReport,
        *,
        recheck: bool = False,
    ) -> None:
        """Each offered (provider, model) of a worker whose provider passes: its own check,
        with the model's own probe spec. A model the account cannot use fails here with a
        plain reason, and only that model's offer is out. ``recheck``: the provider has
        just become healthy again, so every model whose row shows a failure is checked now
        (once each): failures recorded while the provider was down (an outage, during
        which the provider check went round every model) would otherwise keep a live
        model's offer out until its next settled check, up to 6 hours later."""
        if self._offered is None or p.cap_state != HEALTHY or not p.slots:
            return
        checks = self.store.model_checks(worker.worker_id)
        for product, upstream, spec in self._offered(worker.hotkey, p.provider):
            row = checks.get((p.provider, product))
            stale_fail = recheck and row is not None and row["fail_streak"] > 0
            if not stale_fail and not self._model_due(row, now):
                continue
            slot = p.slots[p.next_slot % len(p.slots)]
            out = await self.check_capability(
                worker, secret, p.provider, slot, upstream, target=p.target, probe=spec
            )
            state, oks, fails = step(
                row["state"] if row else PROBATION,
                row["ok_streak"] if row else 0,
                row["fail_streak"] if row else 0,
                out.ok,
                self.config,
            )
            self.store.record_model_check(
                worker.worker_id,
                p.provider,
                product,
                state=state,
                reason="" if out.ok else out.reason,
                ok_streak=oks,
                fail_streak=fails,
                now=now,
            )
            report.capability_checks += 1

    async def run_due(self, now: int) -> ProbeReport:
        """Run every check that is due at ``now``. Never raises for what a relay did."""
        report = ProbeReport()
        gate = asyncio.Semaphore(self.config.concurrency)

        async def one(worker: WorkerRow) -> None:
            async with gate:
                try:
                    await self._probe_worker(worker, now, report)
                except Exception as e:  # noqa: BLE001 - one worker must not stop the rest
                    # The type only: an exception's text can carry a URL or a header.
                    log.error(
                        "registry: probing worker %s failed: %s", worker.worker_id, type(e).__name__
                    )

        await asyncio.gather(*(one(w) for w in self.store.workers()))
        return report
