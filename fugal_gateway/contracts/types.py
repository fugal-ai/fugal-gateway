"""The shared types every lane builds against. Frozen by WP0; change them only through
the lead, because several packages are written in parallel against these shapes.

See docs/CONTRACTS.md for the prose version and the rules that go with each type.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from .money import PriceRow, Usage

# --------------------------------------------------------------------------- catalog


class ProductKind(StrEnum):
    AUTO = "auto"  # the router picks the model ("fugal/auto")
    MODEL = "model"  # the buyer named the model


AUTO_PRODUCT_ID = "fugal/auto"
# The pre-rename router ids the old server accepted. RETIRED (2026-12-04): not listed by
# GET /v1/models and refused 404 ``model_not_found`` naming "fugal/auto", whatever
# FUGAL_GATEWAY_UNKNOWN_MODEL says (docs/CONTRACTS.md section 3, "Auto product"). Kept
# only so the refusal can recognise them.
AUTO_ALIASES = ("openfugu/auto", "fugu2")


@dataclass(frozen=True)
class Product:
    """Something a buyer can ask for. ``retail`` is the list price: the most a buyer is
    ever charged per token on a market route. None for the auto product, whose price is
    that of the entry the router picks."""

    id: str
    kind: ProductKind
    retail: PriceRow | None = None
    caps: frozenset[str] = frozenset()  # e.g. {"tools", "vision", "stream"}
    max_output_tokens: int | None = None
    # Tokens a provider may add to the input on its side (the input bound's allowance);
    # None: the gateway's default (FUGAL_GATEWAY_INPUT_ALLOWANCE_TOKENS).
    input_allowance_tokens: int | None = None
    # Tokens the maker adds to the input when the request carries tools (2026-12-05,
    # additive; catalog ``tools_allowance_tokens``: Anthropic's hidden tool-use system
    # prompt), added to the input allowance whenever tools are present; None: 0.
    tools_allowance_tokens: int | None = None
    # What the model accepts natively at its maker (``catalog.capabilities``); None: no
    # constraint recorded.
    capabilities: Mapping[str, Any] | None = None
    # How the model's maker caches prompts (2026-12-05, additive; catalog
    # ``prompt_caching``): ``explicit`` (the buyer marks the prefix with ``cache_control``:
    # Anthropic), ``automatic`` (the maker caches repeated prefixes by itself: OpenAI,
    # DeepSeek, Google's implicit caching, xAI, Moonshot, Z.ai), or None (not recorded: no
    # caching is claimed or forwarded). Decides where ``cache_control`` markers are sent and
    # when a cache write may be billed at the official write rate (docs/WEB_CONTRACT.md
    # "Prompt caching").
    prompt_caching: str | None = None
    # ADDITIVE (2026-12-15, owner approval; catalog ``e2ee``): served ONLY end-to-end
    # encrypted to an attested TEE (docs/VENICE_E2EE.md). The catalog loader admits only
    # Venice ``e2ee-*`` routes for it and no ``tools`` capability; miners cannot offer it
    # (``registry.offers``); a request it cannot carry encrypted (tools, earlier tool calls,
    # non-text content) is refused 400 before anything is reserved or called.
    e2ee: bool = False


# --------------------------------------------------------------------------- supply


class SupplierClass(StrEnum):
    """Who serves a route. The same names are used by the subnet's relay upstream list.

    ``miner`` is the route kind for a subnet relay; such a route also carries
    ``upstream_class``, the class of the upstream the relay calls (one of the others)."""

    MAKER = "maker"  # the model's own lab, called directly: OpenAI, Anthropic, Google, ...
    CLOUD = "cloud"  # a cloud running the model under its maker's name: Bedrock, Azure, Vertex
    HOST = "host"  # runs open-weight models under its own name: Chutes, Engy, DeepInfra
    ATTESTED_HOST = "attested_host"  # a host whose machines are attested (TEE), checked
    AGGREGATOR = "aggregator"  # the pinned aggregator: OpenRouter
    RESELLER = "reseller"  # resells someone else's accounts: Straitly, Cheaper Inference
    MARKETPLACE = "marketplace"  # other people's keys or accounts behind one API: SayGM
    MINER = "miner"  # a subnet miner's relay (see ``upstream_class``)


class TrustTier(StrEnum):
    """A supply mode, internal since 2026-12-14 (launch gate 11: presets are gone, and every
    buyer request is selected under ``all``; a buyer narrows supply by the API key's own
    supplier list, ``SelectionInput.allow_suppliers``). ``direct`` admits the makers, clouds,
    hosts, attested hosts and the pinned aggregator; ``all`` also admits resellers and
    marketplaces of other people's accounts. The price board and the journal's
    ``principal_tier`` still read it."""

    DIRECT = "direct"
    ALL = "all"

    def admits(self, route_or_class: SupplierRoute | SupplierClass) -> bool:
        """Whether a buyer in this tier may be served by the route (or by a route of that
        class). A bare ``miner`` class says nothing about the upstream behind the relay
        and is judged as the strictest class; pass the route to use its ``upstream_class``."""
        return self is TrustTier.ALL or tier_needed(route_or_class) is TrustTier.DIRECT


@dataclass(frozen=True)
class Tiers:
    """The lowest supply tier a class needs: ``gateway`` when the gateway itself calls it
    with the operator's own account, ``behind_miner`` when a miner's relay calls it with the
    miner's account."""

    gateway: TrustTier
    behind_miner: TrustTier


_D, _A = TrustTier.DIRECT, TrustTier.ALL

# THE table: supplier class -> the lowest supply tier that may use it, called by the
# gateway and behind a miner. Nothing else in the gateway decides this; ``tier_needed`` is
# the only reader (``TIER_NEEDED`` below is this table's gateway column, derived).
# An aggregator is "Direct only" when it is the operator's own fallback account, but
# behind a miner the miner's account chooses the routing, so it is "Best price" there.
SUPPLY_TIERS: Mapping[SupplierClass, Tiers] = MappingProxyType(
    {
        SupplierClass.MAKER: Tiers(_D, _D),
        SupplierClass.CLOUD: Tiers(_D, _D),
        SupplierClass.HOST: Tiers(_D, _D),
        SupplierClass.ATTESTED_HOST: Tiers(_D, _D),
        SupplierClass.AGGREGATOR: Tiers(_D, _A),
        SupplierClass.RESELLER: Tiers(_A, _A),
        SupplierClass.MARKETPLACE: Tiers(_A, _A),
    }
)
TIER_NEEDED: Mapping[SupplierClass, TrustTier] = MappingProxyType(
    {cls: t.gateway for cls, t in SUPPLY_TIERS.items()}
)

# The Zero-retention whitelist of supplier classes (owner decision 2026-12-05): a route that
# serves an internal ``need_zdr`` selection must be ``zdr`` AND of a class that calls a
# model's own endpoint or the operator's own aggregator account, never a reseller or a
# marketplace (a middleman that keeps nothing still sees the request). A miner route is
# judged by the class of the upstream its relay calls (``effective_class``; unknown counts
# as a reseller) in the behind-a-miner column of ``SUPPLY_TIERS`` (2026-12-05, review
# finding D: behind a miner an aggregator is the MINER's own account, whose routing the
# gateway cannot see). Since 2026-12-14 (launch gate 11) no buyer input sets ``need_zdr``:
# presets are gone, and a buyer chooses suppliers per API key (``Principal.allowed_suppliers``).
# The opt-in zero-retention supplier (2026-12-15, owner decision: zero retention is opt-in, not
# forced). A second, built-in OpenRouter connection (same account and key as the pinned one)
# whose every route is restricted per call to OpenRouter's zero-data-retention endpoints
# (catalog ``zdr_endpoints`` + ``zdr_providers``: ``provider.zdr`` and ``provider.only``),
# kept honest by the zero-retention watch. Unlike the pinned aggregator's own zero-retention
# copies it serves ordinary selections: a buyer opts in by an API key whose supplier list
# allows only it (``Principal.allowed_suppliers``); for a key that allows more it is one
# supplier among the others, cheapest first, behind any route of the same price
# (``selection.select.tie_key``).
OPT_IN_ZDR_SUPPLIER_ID = "openrouter-zdr"
# A built-in connection -> the supplier ACCOUNT it is a connection of (2026-12-15). The sealed
# gateway's baked supplier list and its egress rule name accounts and their hosts
# (``baked.py``), so ``openrouter-zdr`` is held to OpenRouter's entry and hosts, never a list
# entry of its own (a host belongs to one account there).
CONNECTION_ACCOUNT: Mapping[str, str] = MappingProxyType({OPT_IN_ZDR_SUPPLIER_ID: "openrouter"})


def supplier_account(supplier_id: str) -> str:
    """The supplier account a connection belongs to: itself, unless it is a built-in second
    connection (``CONNECTION_ACCOUNT``)."""
    return CONNECTION_ACCOUNT.get(supplier_id, supplier_id)


ZDR_CLASSES = frozenset(c for c, t in SUPPLY_TIERS.items() if t.gateway is _D)
ZDR_CLASSES_BEHIND_MINER = frozenset(c for c, t in SUPPLY_TIERS.items() if t.behind_miner is _D)


def zdr_admits_class(route: SupplierRoute) -> bool:
    """Whether ``route``'s supplier class is on the zero-retention whitelist: a gateway-side
    route by ``ZDR_CLASSES``, a miner route by its upstream's class in
    ``ZDR_CLASSES_BEHIND_MINER``."""
    table = ZDR_CLASSES_BEHIND_MINER if route.cls is SupplierClass.MINER else ZDR_CLASSES
    return effective_class(route) in table


# An upstream the gateway cannot place (a miner provider missing from the approved
# upstream list, or a miner route with no upstream class) is treated as this class.
UNKNOWN_UPSTREAM_CLASS = SupplierClass.RESELLER


def effective_class(route_or_class: SupplierRoute | SupplierClass) -> SupplierClass:
    """The class whose tier applies: the route's own class, or for a miner route the class
    of the upstream its relay calls (``UNKNOWN_UPSTREAM_CLASS`` when that is not known)."""
    if isinstance(route_or_class, SupplierRoute):
        cls = route_or_class.cls
        if cls is SupplierClass.MINER:
            return route_or_class.upstream_class or UNKNOWN_UPSTREAM_CLASS
        return cls
    cls = SupplierClass(route_or_class)
    return UNKNOWN_UPSTREAM_CLASS if cls is SupplierClass.MINER else cls


def tier_needed(route_or_class: SupplierRoute | SupplierClass) -> TrustTier:
    """The lowest supply tier that admits this route (or class), from ``SUPPLY_TIERS``: a
    miner route (or a bare ``miner`` class) reads the ``behind_miner`` column of its
    upstream's class, every other route the ``gateway`` column of its own."""
    tiers = SUPPLY_TIERS[effective_class(route_or_class)]
    if isinstance(route_or_class, SupplierRoute):
        behind = route_or_class.cls is SupplierClass.MINER
    else:
        behind = SupplierClass(route_or_class) is SupplierClass.MINER
    return tiers.behind_miner if behind else tiers.gateway


class CostSource(StrEnum):
    REPORTED = "reported"  # the supplier told us what it charged (OpenRouter usage.cost)
    PRICED = "priced"  # tokens x a pinned price row (suppliers that report no cost)
    ESTIMATED = "estimated"  # no usage frame arrived; priced from what was relayed


# Gateway-side checks of a supplier's own attestation (docs/CONTRACTS.md 3b). A route of
# such a supplier is ``attested`` only while its check is fresh, and a request that needs an
# attested route (``UpstreamRequest.need_attested``) travels only on the verified connection.
# ADDITIVE (2026-12-15): ``venice-e2ee``, a Venice ``e2ee-*`` route served end-to-end
# encrypted to its model's attested TEE key (``attest/venice_e2ee.py``); it is offered only
# while that key's check is fresh, and its prompts are encrypted, not pinned to a TLS key.
SUPPLIER_ATTESTATIONS = frozenset({"saygm-tdx", "venice-e2ee"})
# The attestation that means "end-to-end encrypted to the TEE" (the price feed's ``e2ee``).
E2EE_ATTESTATIONS = frozenset({"venice-e2ee"})


@dataclass(frozen=True)
class SupplierRoute:
    """One way to fulfil one product. ``price`` is what the route costs US per token:
    required when ``cost_source`` is PRICED, and for a miner it is retail less the
    miner's discount. ``pinned`` marks the exact call a router head was scored on."""

    route_id: str
    supplier_id: str
    cls: SupplierClass
    product_id: str
    upstream_model: str
    cost_source: CostSource
    price: PriceRow | None = None
    caps: frozenset[str] = frozenset()
    pinned: bool = False
    miner_hotkey: str | None = None
    worker_id: str | None = None
    # Miner routes only: the class of the upstream the relay calls for this route (from
    # the approved upstream list, by provider). None on a miner route means "unknown",
    # judged as ``UNKNOWN_UPSTREAM_CLASS``; always None on every other class.
    upstream_class: SupplierClass | None = None
    # Zero retention: every party on this route keeps nothing. Set where routes are built:
    # a gateway-side supplier whose request rules force a zero-retention flag on every call
    # (``suppliers.rules.RequestRules.forces_zdr``), or an attested miner relay whose
    # upstream reports its logging ``verified_off`` (or is forced to zero retention).
    zdr: bool = False
    # The route runs on attested hardware: always for ``attested_host``; a miner route when
    # its relay's TEE attestation is real (not the rehearsal's mock); a gateway-side
    # supplier route while the gateway's own check of that supplier (``attested_by``, one of
    # ``SUPPLIER_ATTESTATIONS``) is fresh. Never otherwise.
    attested: bool = False
    # The gateway-side check that made a non-miner, non-attested-host route ``attested``
    # (``fugal_gateway/attest/``). Required exactly then; None everywhere else.
    attested_by: str | None = None
    # ADDITIVE (2026-12-05): an aggregator route that restricts EVERY call itself to the
    # aggregator's zero-data-retention endpoints (catalog ``zdr_endpoints``; the adapter
    # builds the restriction into the request). Such a route is ``zdr`` and serves only a
    # selection that needs zero retention (``SelectionInput.need_zdr``; ``Selector.refusal``).
    zdr_request: bool = False
    # ADDITIVE (2026-12-05): a zero-retention route's allow-list of the aggregator's
    # upstream providers (catalog ``zdr_providers``), sent as ``provider.only`` on every
    # call, so the call can only reach providers checked to keep nothing
    # (``suppliers/zdr_watch.py``). Empty: no allow-list.
    zdr_providers: tuple[str, ...] = ()
    # ADDITIVE (2026-12-13): a miner worker's measured failure share, in basis points, from
    # the registry's reliability tally (``SnapshotWorker.reliability``) once it has counted
    # enough answers (``RELIABILITY_MIN_COUNTED``); None: not measured yet. The selector
    # charges a flaky worker for it and puts a very flaky one behind every other route.
    reliability_fail_bp: int | None = None
    # ADDITIVE (2026-12-15, owner approval; catalog ``subsidized``): the route's price row
    # may be ABOVE its product's retail row; the buyer is still billed at most retail and
    # the house pays the difference (the subsidy: cost minus charge), within the gateway's
    # daily subsidy allowance (``billing.subsidy``, FUGAL_GATEWAY_SUBSIDY_DAILY_USD). Only a
    # priced, non-miner route can be; selection never offers it to the free tier, without
    # an allowance, or once the day's allowance is used up.
    subsidized: bool = False

    def __post_init__(self) -> None:
        if self.subsidized and (
            self.cost_source is not CostSource.PRICED or self.cls is SupplierClass.MINER
        ):
            raise ValueError(f"route {self.route_id}: only a priced, non-miner route is subsidized")
        if self.zdr_request and self.cls is not SupplierClass.AGGREGATOR:
            raise ValueError(f"route {self.route_id}: zdr_request is for aggregator routes")
        if self.zdr_request and not self.zdr:
            object.__setattr__(self, "zdr", True)  # its every call is restricted
        if self.cls is SupplierClass.ATTESTED_HOST and not self.attested:
            object.__setattr__(self, "attested", True)  # attested by its class
        if self.attested_by is not None and (
            self.attested_by not in SUPPLIER_ATTESTATIONS
            or not self.attested
            or self.cls in (SupplierClass.ATTESTED_HOST, SupplierClass.MINER)
        ):
            raise ValueError(f"route {self.route_id}: attested_by is for a verified supplier")
        if (
            self.attested
            and self.cls not in (SupplierClass.ATTESTED_HOST, SupplierClass.MINER)
            and self.attested_by is None
        ):
            raise ValueError(
                f"route {self.route_id}: only attested hosts, miners and suppliers the gateway "
                "verifies (attested_by) are attested"
            )
        if self.cost_source is CostSource.PRICED and self.price is None:
            raise ValueError(f"route {self.route_id}: a priced route needs a price row")
        if (self.cls is SupplierClass.MINER) != (self.miner_hotkey is not None):
            raise ValueError(f"route {self.route_id}: miner_hotkey iff class is miner")
        if self.upstream_class is not None:
            if self.cls is not SupplierClass.MINER:
                raise ValueError(f"route {self.route_id}: upstream_class is for miner routes")
            if SupplierClass(self.upstream_class) is SupplierClass.MINER:
                raise ValueError(f"route {self.route_id}: a relay's upstream is not a miner")


@dataclass(frozen=True)
class UpstreamRequest:
    """What a supplier adapter sends. ``extra`` carries fields only some suppliers take
    (``reasoning``, ``provider``); an adapter drops what its upstream does not accept."""

    model: str
    messages: Sequence[Mapping[str, Any]]
    max_tokens: int
    stream: bool = True
    temperature: float | None = None
    tools: Sequence[Mapping[str, Any]] | None = None
    tool_choice: Any = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    timeout_s: float = 180.0
    # The request needs an attested route (internal; no buyer input sets it since
    # 2026-12-14): a supplier whose attestation the gateway checks sends it only over the
    # verified connection.
    need_attested: bool = False
    # Prompt-cache markers (2026-12-05, docs/WEB_CONTRACT.md "Prompt caching"): None leaves
    # ``messages`` exactly as given (a router pick: its bytes are unchanged); ``keep`` (a
    # named model whose maker caches by marker) sends ``cache_control`` where the adapter's
    # wire can carry it and removes it where it cannot; ``strip`` (any other named model)
    # removes every marker. Adapters apply it (``suppliers/caching.py``).
    cache_control: str | None = None
    # Zero retention on a route that restricts the call itself (the aggregator's
    # zero-retention routes; internal, as ``need_attested``): the adapter builds the
    # restriction into the request.
    need_zdr: bool = False
    # The conversation's key (2026-12-13, additive; a hash, never content): an adapter with
    # several upstream accounts (a miner relay's key slots) sends a conversation to the same
    # account every turn, where its prompt cache is. None: no preference.
    affinity_key: str | None = None


class DeltaKind(StrEnum):
    TEXT = "text"
    TOOL_CALL = "tool_call"  # a fragment, OpenAI streaming shape
    USAGE = "usage"  # the supplier's usage frame
    DONE = "done"  # the stream ended normally
    ERROR = "error"  # upstream or transport failure; `text` holds a masked message


@dataclass(frozen=True)
class Delta:
    kind: DeltaKind
    text: str = ""
    tool_call: Mapping[str, Any] | None = None
    usage: Usage | None = None
    # On USAGE (2026-12-05, additive): the same frame as detection reads it, when the
    # supplier's pinned prompt count (FUGAL_GATEWAY_PROMPT_TOKENS) reads it differently;
    # the bill's official-price cap takes the smaller of the two.
    usage_detected: Usage | None = None
    raw_cost: str | None = None  # supplier-reported cost as decimal text, never a float
    model_echo: str | None = None  # the model id the upstream said it ran
    finish_reason: str | None = None
    retryable: bool = False  # for ERROR before the first byte
    # On DONE: the answer ended at one of the buyer's stop sequences (``finish_reason`` is
    # then ``stop``): the matched text, or "" when the provider said so without it. None:
    # not a stop-sequence end, or the provider does not say (OpenAI, Gemini).
    stop_sequence: str | None = None


@dataclass(frozen=True)
class Cost:
    pico: int
    source: CostSource


@runtime_checkable
class Supplier(Protocol):
    """An upstream. Implementations: OpenRouter, generic OpenAI-compatible, miner relay,
    mock. An adapter never raises out of ``stream``; failure is a Delta of kind ERROR."""

    supplier_id: str
    cls: SupplierClass

    def routes(self) -> Sequence[SupplierRoute]:
        """Every route this supplier can serve right now."""

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        """Send the request; yield deltas. A non-streaming upstream yields the whole
        answer as one TEXT delta. Exactly one of DONE or ERROR ends the iteration."""

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        """What this call cost us, in picodollars."""


# --------------------------------------------------------------------------- pick


def canonical_json(obj: Any) -> bytes:
    """The one serialisation used wherever bytes are hashed or signed."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def request_sha256(request_fields: Mapping[str, Any]) -> str:
    """Identity of a pinned call: the hash a parity record is keyed on."""
    return hashlib.sha256(canonical_json(request_fields)).hexdigest()


@dataclass(frozen=True)
class RouterPick:
    """The router's decision for one question. ``request_fields`` is exactly
    ``Fugal.worker_request(entry, max_tokens)``: model, max_tokens, and for a subnet head
    the pinned ``reasoning`` and ``provider``. It is the call actually sent, so it carries
    the caller's smaller ``max_tokens`` when they set one.

    ``request_sha256`` is the hash of the entry's OWN pinned request,
    ``Fugal.worker_request(entry, None)``, not of ``request_fields``: it is the key a parity
    record is stored under, and a buyer who lowers ``max_tokens`` is still asking for the
    same entry. The two hashes are equal exactly when the caller set no smaller budget.

    ``mean_output_tokens`` is the entry's measured mean output per call, in whole tokens
    rounded up (from a published menu's ``mean_out`` and ``pick.mean_out``, the larger), or
    None when the router has no measurement for it (a pre-menu head). It sizes the router
    request's reservation (``billing.exposure.router_reserve_output``) and never changes
    what is sent."""

    entry_id: str  # e.g. "openai/gpt-6.1-sol@high"; what the buyer is shown
    request_fields: Mapping[str, Any]
    request_sha256: str
    p_solve: float  # display only; never used in money
    ranked: Sequence[str]
    # Whether ``p_solve`` is a chance of a right answer: the GATEWAY's rule
    # (``selection.scores``), never the router's word alone: true only when the router says
    # so AND the head is a research head or a subnet head of protocol 3 or 4 (false for
    # protocol 5, judged on its real picks). When false, ``p_solve`` only orders the models
    # and every answer shows it as null (docs/CONTRACTS.md section 3, "Auto product").
    scores_are_odds: bool
    system_prompt: str
    timeout_s: float
    temperature: float | None
    alternatives: Sequence[str] = ()
    mean_output_tokens: int | None = None


class Picker(Protocol):
    """The slice of ``fugal.router.Fugal`` the gateway uses. Tests pass a fake.

    ``pick`` fills ``RouterPick.mean_output_tokens`` from the menu when it can (None
    otherwise); the gateway reserves a router request from it and from the budget sent."""

    identity: Mapping[str, Any]

    def pick(
        self, query: str, *, max_tokens: int | None, client_system: str | None
    ) -> RouterPick: ...

    def ranking(self, query: str) -> Sequence[Mapping[str, Any]]:
        """Rows for POST /v1/route: model, p_solve, est_cost_usd, utility. ``p_solve`` is
        the raw score; POST /v1/route publishes it only when the scores are odds
        (``RouterPick.scores_are_odds``'s rule), else the row has none."""


# --------------------------------------------------------------------------- parity


@dataclass(frozen=True)
class ParityRecord:
    """A verified same-answers check that lets ``route_id`` serve a router pick whose
    request hash is ``entry_request_sha256``. Only ``verdict == "pass"`` with a valid
    signature makes a route eligible; "mock" and "fail" never do."""

    record_id: str
    entry_id: str
    entry_request_sha256: str
    route_id: str
    verdict: str  # "pass" | "fail" | "mock"
    key_id: str


class ParityIndex(Protocol):
    def eligible(self, entry_request_sha256: str, route_id: str) -> ParityRecord | None:
        """The passing, signature-verified record for this pair, or None."""


# --------------------------------------------------------------------------- selection


@dataclass(frozen=True)
class SelectionInput:
    product: Product
    pick: RouterPick | None  # set for the auto product
    tier: TrustTier
    need_caps: frozenset[str] = frozenset()
    allow_classes: frozenset[SupplierClass] | None = None  # buyer's optional restriction
    affinity_key: str | None = None  # keeps a conversation on one supplier
    # This request's own expected usage (2026-12-13, additive): routes are ordered by what
    # THIS request is expected to cost (its input, long-context rates included, the
    # conversation's warm cache on its own route) instead of the reference request. None:
    # the reference request (one million tokens in, one million out), as before.
    expected_usage: Usage | None = None
    free_tier: bool = False  # free-tier requests never go to miners
    # Internal route filters (no buyer input sets them since 2026-12-14, when presets were
    # removed): only attested routes, only zero-retention routes of a whitelisted class
    # (``zdr_admits_class``). A zero-retention-only route (``SupplierRoute.zdr_request``)
    # serves only a selection with ``need_zdr``.
    need_attested: bool = False
    need_zdr: bool = False
    # The request carries prompt-cache markers for a model whose maker caches by marker
    # (2026-12-05, docs/WEB_CONTRACT.md "Prompt caching"): routes whose wire carries the
    # markers are ordered ahead of routes that would drop them (``DefaultSelector._order``).
    cache_markers: bool = False
    # The API key's supplier allow list (2026-12-14, launch gate 11; additive): only routes
    # whose ``supplier_id`` is in it are admitted, the pinned route included. None: every
    # supplier (the default). An empty set admits nothing.
    allow_suppliers: frozenset[str] | None = None


class Selector(Protocol):
    def select(self, inp: SelectionInput) -> Sequence[SupplierRoute]:
        """Eligible routes, best first. ``[0]`` is called; the rest are fallbacks that
        may be tried only before the first byte reaches the buyer. Empty means 503.

        Rules (tests in the selection package pin each one):
        - auto product: only the pinned route, plus routes with a passing parity record
          for ``pick.request_sha256``. Never another model.
        - named model: every route for the product.
        - both: drop routes the tier does not admit, routes outside ``allow_classes``,
          routes whose supplier is not in ``allow_suppliers``, routes missing
          ``need_caps``, unhealthy routes, and miner routes on the free tier.
        - miners: keep each worker's cheapest route; one lottery entry per worker.
        """


# --------------------------------------------------------------------------- identity


class PrincipalKind(StrEnum):
    SUPABASE = "supabase"  # browser session (JWT)
    API_KEY = "api_key"  # sk-fugal-...
    HOTKEY = "hotkey"  # btauth-signed request (phase 3)


@dataclass(frozen=True)
class Principal:
    user_id: str
    kind: PrincipalKind
    key_id: str | None = None
    tier: TrustTier = TrustTier.DIRECT
    # API keys only, read when FUGAL_GATEWAY_KEY_SETTINGS is on (``auth.principal``): the
    # key's MONTHLY spend limit (None: no limit) and what it has spent this UTC month, in
    # microdollars, as of the cached lookup.
    spend_limit_micro: int | None = None
    spent_micro: int = 0
    # The key's supplier allow list (2026-12-14, launch gate 11; replaces the key's preset):
    # the supplier ids (the catalogue's ``supplier_id``) that may serve its requests, read
    # when FUGAL_GATEWAY_KEY_SUPPLIERS is on. None: every supplier (the default, and every
    # credential that is not an API key). An empty set: none (every request is refused
    # ``400 no_allowed_supplier``, nothing called).
    allowed_suppliers: frozenset[str] | None = None

    @property
    def over_key_limit(self) -> bool:
        """The key has spent its limit: refuse before any supplier is called."""
        return self.spend_limit_micro is not None and self.spent_micro >= self.spend_limit_micro


class PayTier(StrEnum):
    FREE = "free"
    STAKE = "stake"  # phase 3: paid from the daily stake allowance
    PAID = "paid"


class AllowanceCode(StrEnum):
    OK = "ok"
    LEDGER_UNAVAILABLE = "ledger_unavailable"  # the app answers 503
    EXHAUSTED = "exhausted"  # free allotment used and no credit; the app answers 402


@dataclass(frozen=True)
class Allowance:
    ok: bool
    pay_tier: PayTier | None
    message: str = ""
    code: AllowanceCode = AllowanceCode.OK


class SettleRejected(Exception):
    """Billing refused a settlement PERMANENTLY (the account is gone, or the replay does
    not match what was settled). Retrying cannot succeed; the journal records it and stops.
    Any other exception from ``Billing.settle`` is transient and is retried."""


SETTLE_REF_PREFIX = "gw:"  # gateway refs are namespaced in Supabase's credit_txns


class Billing(Protocol):
    """The Supabase side. ``allowance`` fails CLOSED: if the ledger cannot be read the
    answer is no. ``settle`` is idempotent on ``ref`` (the request ULID)."""

    async def allowance(self, principal: Principal) -> Allowance: ...

    async def settle(
        self, *, ref: str, principal: Principal, cost_micro: int, bill_micro: int, pay_tier: PayTier
    ) -> int:
        """Record the spend once and return the balance in microdollars. The ref sent to
        Supabase is ``"gw:" + ref``. Raises ``SettleRejected`` when retrying cannot help;
        any other exception means "try again later"."""


# --------------------------------------------------------------------------- ledger


class JournalState(StrEnum):
    OPEN = "open"  # accepted, upstream call in flight
    USAGE_KNOWN = "usage_known"  # usage, cost and charge durable; billing not yet confirmed
    SETTLED = "settled"  # billing confirmed
    ABANDONED = "abandoned"  # never produced usage (failed before any byte, or timed out)
    REJECTED = "rejected"  # usage known, but billing refused it permanently (SettleRejected)


@dataclass(frozen=True)
class Charge:
    """The money for one request, all in picodollars. ``miner_earn_pico`` is zero unless
    a miner served it; it is what the epoch artifact credits to that miner."""

    cost_pico: int  # what the supplier costs us
    bill_pico: int  # what the buyer pays (0 on the free tier)
    miner_earn_pico: int = 0
    policy: str = ""  # "legacy_margin" | "market" | "free"
    estimated: bool = False
    # ADDITIVE (2026-12-05, prompt caching and the Usage page's detail; defaults keep every
    # older caller): the official price of what was used (each token class at the model's
    # official rate: the cap under the market policy), None when no list row applies;
    # whether the bill was held to it; the markup applied, in basis points (None when no
    # markup rule applied: free, legacy margin, a special policy).
    official_pico: int | None = None
    capped: bool = False
    markup_bp: int | None = None


@dataclass(frozen=True)
class JournalOpen:
    request_id: str  # ULID; also the settlement ref
    principal: Principal
    product_id: str
    route: SupplierRoute
    pay_tier: PayTier
    entry_id: str | None = None  # the router's pick, for the auto product
    retail: PriceRow | None = None  # price snapshot the charge is computed against
    # ADDITIVE (2026-12-04, starter credit; authorised by the lead): whether the account had
    # ever bought credit when the request was admitted (``account_state.purchased_ever``; a
    # hotkey account always). None = unknown, which counts as "not a purchaser". Never
    # changes the charge; read only where a paying customer is counted (measured prices,
    # miner rejection holds).
    purchased_ever: bool | None = None
    # ADDITIVE (2026-12-05): the preset the request was served under and, for a router
    # answer, how long its pick took (whole ms). Recorded at open, for the Usage page's
    # detail (docs/WEB_CONTRACT.md "Usage detail"); never read for money. Since 2026-12-14
    # (presets removed) ``preset`` is always None for new rows; older rows keep theirs.
    preset: str | None = None
    route_ms: int | None = None


class Journal(Protocol):
    """Durable request ledger (SQLite, WAL, synchronous=FULL). Every method is a single
    committed transaction. Calling a transition twice for one id is a no-op, never an
    error: that is what makes crash recovery safe."""

    def open(self, row: JournalOpen) -> None: ...

    def usage_known(self, request_id: str, usage: Usage, cost: Cost, charge: Charge) -> None:
        """Must be durable BEFORE any call to Billing.settle."""

    def settled(self, request_id: str, balance_micro: int) -> None: ...

    def abandon(self, request_id: str, reason: str) -> None: ...

    def rejected(self, request_id: str, reason: str) -> None:
        """USAGE_KNOWN -> REJECTED. Terminal: the reconciler never retries it. The row
        keeps its usage and amounts for audit, and still counts as served for a miner."""

    def unsettled(self, older_than_s: float) -> Sequence[Mapping[str, Any]]:
        """USAGE_KNOWN rows for the reconciler to replay."""
