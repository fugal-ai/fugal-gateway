"""A whole gateway built from fakes, for the tests in this directory and for the crash
driver's child process. Nothing here is a real key, user, model or price, and nothing
reaches a network: suppliers are the real adapters over ``tests.fakes.upstream``."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from fugal_gateway.app import Gateway, build_app, one_billing
from fugal_gateway.auth import Authenticator
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.billing.supabase import SupabaseBilling
from fugal_gateway.catalog import make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.config import GatewayConfig
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import Billing, SupplierClass
from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal
from fugal_gateway.selection import DefaultSelector, FileParityIndex, HealthRegistry
from fugal_gateway.selection.parity import public_key_bytes
from fugal_gateway.suppliers import OpenAICompatSupplier, OpenRouterSupplier, RouteSpec
from fugal_gateway.suppliers.openrouter import official_in_force
from tests.fakes.picker import DEFAULT_ENTRIES, FakePicker
from tests.fakes.supabase import FakeSupabase
from tests.fakes.upstream import FakeUpstream
from tests.selection.helpers import TRUSTED, TRUSTED_ID

MODEL = "openai/gpt-6.1-sol"
ENTRY = "openai/gpt-6.1-sol@high"
OTHER_MODEL = "example/open-8b"
SOL_PRO = "openai/gpt-6.2-sol-pro"  # a model with a hidden input preamble (sweep 2026-11-29)

# Canaries: none of these may ever appear in a log line.
PROMPT = "PROMPT-CANARY-7f3a what is the capital of France?"
SYSTEM = "SYSTEM-CANARY-91c2 answer in one word."
ANSWER = ["ANSWER-CANARY-55d0 Par", "is."]
TOKEN = "tok-alice-CANARY-ACCESS-TOKEN"
API_KEY = "sk-fugal-CANARY-API-KEY-000111"
OPENROUTER_KEY = "sk-or-CANARY-SUPPLIER-KEY-222"
RESELLER_KEY = "rs-CANARY-RESELLER-KEY-333"
USER = "00000000-0000-4000-8000-00000000a11c"
KEY_USER = "00000000-0000-4000-8000-00000000b0b0"

# Menu prices of the fake router's entries (picodollars per token).
MENU_PRICES = {
    "openai/gpt-6.1-sol@high": (1_250_000, 10_000_000),
    "xiaomi/mimo-v2.6-flash@none": (100_000, 300_000),
    "anthropic/claude-haiku-4.5@none": (1_000_000, 5_000_000),
}
RETAIL = make_price_row("retail/openai/gpt-6.1-sol/v1", 1_250_000, 10_000_000)
RESELLER_PRICE = make_price_row("cost/cheaper/gpt-6.1-sol/v1", 500_000, 4_000_000)
SMALL_RETAIL = make_price_row("retail/example/open-8b/v1", 100_000, 200_000)
SMALL_COST = make_price_row("cost/host/open-8b/v1", 50_000, 100_000)
SOL_PRO_RETAIL = make_price_row("retail/openai/gpt-6.2-sol-pro/v1", 15_000_000, 120_000_000)


class PricedPicker(FakePicker):
    """The fake router plus the menu prices the real ``CorePicker`` exposes."""

    def entry_price(self, entry_id: str) -> PriceRow | None:
        hit = MENU_PRICES.get(entry_id)
        if hit is None:
            return None
        return PriceRow(in_pico=hit[0], out_pico=hit[1], row_id=entry_id, sha256="ab" * 32)

    def pinned_price(self, pick) -> PriceRow | None:
        return self.entry_price(pick.entry_id)


def catalog_doc() -> dict[str, Any]:
    return {
        "schema": "fugal.gateway.catalog/1",
        "version": "test-1",
        "products": [
            {"id": "fugal/auto", "kind": "auto", "caps": ["stream", "tools"]},
            {
                "id": MODEL,
                "kind": "model",
                "tools_allowance_tokens": 0,
                "retail": price_row_to_json(RETAIL),
                "caps": ["stream", "tools"],
                "max_output_tokens": 32000,
            },
            {
                "id": OTHER_MODEL,
                "kind": "model",
                "tools_allowance_tokens": 0,
                "retail": price_row_to_json(SMALL_RETAIL),
                "caps": ["stream"],
                "max_output_tokens": 4000,
            },
            {
                "id": SOL_PRO,
                "kind": "model",
                "tools_allowance_tokens": 0,
                "retail": price_row_to_json(SOL_PRO_RETAIL),
                "caps": ["stream"],
                "max_output_tokens": 32000,
                "input_allowance_tokens": 2048,
                "input_allowance_note": (
                    "menu sweep 2026-11-29 (walkthrough/run2/sweep): the provider reported "
                    "2,056 input tokens for a request the gateway estimated at 617 (about "
                    "722 bytes); a hidden preamble of at least 1,300 tokens"
                ),
            },
        ],
        "routes": [
            {
                "route_id": f"openrouter:{MODEL}",
                "supplier_id": "openrouter",
                "class": "aggregator",
                "product_id": MODEL,
                "upstream_model": MODEL,
                "cost_source": "reported",
            },
            {
                "route_id": f"cheaper:{MODEL}",
                "supplier_id": "cheaper",
                "class": "reseller",
                "product_id": MODEL,
                "upstream_model": "gpt-6.1-sol",
                "cost_source": "priced",
                "price": price_row_to_json(RESELLER_PRICE),
            },
            {
                "route_id": f"host:{OTHER_MODEL}",
                "supplier_id": "host",
                "class": "attested_host",
                "product_id": OTHER_MODEL,
                "upstream_model": "org/open-8b-instruct",
                "cost_source": "priced",
                "price": price_row_to_json(SMALL_COST),
            },
        ],
    }


SUPPLIERS_DOC = {
    "suppliers": [
        {
            "supplier_id": "cheaper",
            "class": "reseller",
            "base_url": "https://cheaper.test/v1",
            "key_env": "CHEAPER_API_KEY",
            "extra_allowlist": ["reasoning"],
            "cost": {"mode": "priced"},
            "permission_granted": True,  # a reseller needs it (supplier_config.state)
        },
        {
            "supplier_id": "host",
            "class": "attested_host",
            "base_url": "https://host.test/v1",
            "key_env": "HOST_API_KEY",
            "cost": {"mode": "priced"},
        },
    ]
}


def answering(**kw: Any) -> FakeUpstream:
    kw.setdefault("chunks", list(ANSWER))
    return FakeUpstream(**kw)


@dataclass
class World:
    """Everything a test touches. ``openrouter``, ``cheaper`` and ``host`` are the fake
    upstreams behind the three supplier adapters; ``sb`` is the fake Supabase."""

    gw: Gateway
    app: Any
    sb: FakeSupabase
    picker: PricedPicker
    openrouter: FakeUpstream
    cheaper: FakeUpstream
    host: FakeUpstream
    journal: SqliteJournal
    parity_root: Path
    http: httpx.AsyncClient
    extra: dict[str, Any] = field(default_factory=dict)

    def client(self, **kw: Any) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app, client=("127.0.0.1", 50000))
        return httpx.AsyncClient(transport=transport, base_url="http://localhost", **kw)

    async def post(self, path: str, body: Any, headers: Mapping[str, str] | None = None, **kw):
        async with self.client() as c:
            h = {"authorization": "Bearer " + TOKEN, **(headers or {})}
            if kw.pop("anonymous", False):
                h.pop("authorization")
            r = await c.post(path, json=body, headers=h, **kw)
        await self.settle()
        return r

    async def get(self, path: str, headers: Mapping[str, str] | None = None):
        async with self.client() as c:
            return await c.get(path, headers=dict(headers or {}))

    async def settle(self) -> None:
        """Wait for every request in flight and its settlement."""
        assert await self.gw.drain(10.0)

    def paid(self, user: str = USER, credit_micro: int = 5_000_000) -> None:
        """Use up the user's free answers and give them credit: the next answer is paid."""
        self.sb.set_usage(user, 20, 0)
        self.sb.set_credit(user, credit_micro)

    def rows(self) -> list[dict[str, Any]]:
        conn = self.journal._conn  # tests only: read every row
        cur = conn.execute("SELECT * FROM requests ORDER BY opened_at_ms, request_id")
        return [dict(r) for r in cur.fetchall()]

    def row(self, request_id: str) -> dict[str, Any]:
        row = self.journal.get(request_id)
        assert row is not None, f"no journal row {request_id}"
        return dict(row)

    def settlements(self) -> dict[str, Any]:
        return self.sb.settlements

    async def aclose(self) -> None:
        await self.gw.drain(5.0)
        await self.gw.aclose()
        await self.http.aclose()


def chat(prompt: str = PROMPT, **kw: Any) -> dict[str, Any]:
    return {"model": "fugal/auto", "messages": [{"role": "user", "content": prompt}], **kw}


def messages(prompt: str = PROMPT, **kw: Any) -> dict[str, Any]:
    body = {"model": "fugal/auto", "max_tokens": 1024, **kw}
    body["messages"] = [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    return body


H_ALL_SUPPLIERS = "x-test-all-suppliers"
ALL_SUPPLIERS = {H_ALL_SUPPLIERS: "1"}


class WithoutReseller:
    """Test world only (2026-12-14). The world's tests were written for buyers whose
    requests never reach the reseller ``cheaper`` (the gateway's Direct-only default before
    presets, then the world's ``default_preset=direct``). Presets are gone: such a buyer is
    now one whose supplier list leaves the reseller out. This wraps the authenticator so a
    principal without a list of its own is given one: every supplier the gateway has at that
    moment except ``cheaper``. A principal that has a list (an API key read with
    ``FUGAL_GATEWAY_KEY_SUPPLIERS``) keeps it. Tests about the reseller or about supplier
    lists build the world with ``reseller_off=False`` or set their own authenticator, and a
    single request may carry ``ALL_SUPPLIERS`` (a test-only header the gateway never reads:
    this wrapper does) to be every-supplier for that request, as ``X-Fugal-Supply: all``
    once made it."""

    single_flight = True

    def __init__(self, inner: Any, suppliers: Mapping[str, Any]) -> None:
        self.inner = inner
        self._suppliers = suppliers

    def _narrow(self, p: Any) -> Any:
        if p is None or p.allowed_suppliers is not None:
            return p
        allowed = frozenset(sid for sid in self._suppliers if sid != "cheaper")
        return dataclasses.replace(p, allowed_suppliers=allowed)

    async def resolve_principal(self, credential: Any, **kw: Any) -> Any:
        return self._narrow(await self.inner.resolve_principal(credential, **kw))

    async def resolve_headers(self, headers: Any, **kw: Any) -> Any:
        p = await self.inner.resolve_headers(headers, **kw)
        return p if headers.get(H_ALL_SUPPLIERS) else self._narrow(p)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def build_world(
    tmp: Path,
    *,
    billing: Billing | None = None,
    config: GatewayConfig | None = None,
    picker: PricedPicker | None = None,
    openrouter: FakeUpstream | None = None,
    cheaper: FakeUpstream | None = None,
    host: FakeUpstream | None = None,
    journal_kwargs: Mapping[str, Any] | None = None,
    reconciler_kwargs: Mapping[str, Any] | None = None,
    pricing: PricingConfig | None = None,
    more_suppliers: Mapping[str, Any] | None = None,
    reseller_off: bool = True,
) -> World:
    """Assemble a gateway. ``billing`` replaces Supabase billing (auth stays on the fake
    Supabase). Supplier keys are read from the environment by the adapters at call time:
    set OPENROUTER_API_KEY, CHEAPER_API_KEY and HOST_API_KEY (the fixtures do)."""
    sb = FakeSupabase()
    sb.add_user(TOKEN, USER)
    sb.add_api_key(API_KEY, KEY_USER)
    http = sb.client()
    sb_config = sb.config()
    picker = picker or PricedPicker(entries=DEFAULT_ENTRIES, always=ENTRY)
    openrouter = openrouter or answering(cost_text="0.000412")
    cheaper = cheaper or answering(cost_text=None)
    host = host or answering(cost_text=None)

    catalog = parse_catalog(json.loads(json.dumps(catalog_doc())))
    fast = {"max_retries": 0, "backoff_s": 0.0}
    suppliers = {
        "openrouter": OpenRouterSupplier(
            routes=[RouteSpec(product_id=MODEL)],
            transport=openrouter.transport(),
            # As serve builds it: a plain route's price limit is its product's official row.
            official_for=official_in_force(catalog),
            **fast,
        ),
        "cheaper": OpenAICompatSupplier(
            supplier_id="cheaper",
            cls=SupplierClass.RESELLER,
            # The host the selection helpers' parity records name (route.upstream_host).
            base_url="https://api.example.test/v1",
            key_env="CHEAPER_API_KEY",
            routes=[
                RouteSpec(product_id=MODEL, upstream_model="gpt-6.1-sol", price=RESELLER_PRICE)
            ],
            extra_allowlist=["reasoning"],
            transport=cheaper.transport(),
            **fast,
        ),
        "host": OpenAICompatSupplier(
            supplier_id="host",
            cls=SupplierClass.ATTESTED_HOST,
            base_url="https://host.test/v1",
            key_env="HOST_API_KEY",
            routes=[
                RouteSpec(
                    product_id=OTHER_MODEL,
                    upstream_model="org/open-8b-instruct",
                    price=SMALL_COST,
                    caps=frozenset({"stream"}),
                )
            ],
            transport=host.transport(),
            **fast,
        ),
    }
    # The catalog's route caps default to the product's; give the adapters' routes the same.
    for sid in ("openrouter", "cheaper"):
        s = suppliers[sid]
        s._routes = tuple(  # tests only
            type(r)(**{**r.__dict__, "caps": frozenset({"stream", "tools"})}) for r in s._routes
        )

    suppliers.update(more_suppliers or {})  # tests that need more supply (preset fallback)
    parity_root = tmp / "parity"
    parity = FileParityIndex(
        parity_root, {TRUSTED_ID: public_key_bytes(TRUSTED.public_key())}, reload_interval_s=0
    )
    health = HealthRegistry()
    pricing = pricing or PricingConfig()
    selector = DefaultSelector(
        list(suppliers.values()),
        parity,
        health,
        random.Random(0),
        pinned_price=picker.pinned_price,
        entry_request=picker.entry_request,
        pricing=pricing,
    )
    journal = SqliteJournal(tmp / "journal.sqlite", **(journal_kwargs or {}))
    by_kind = one_billing(billing or SupabaseBilling(http, sb_config))
    settler = Settler(journal, by_kind)
    reconciler = Reconciler(
        journal,
        settler,
        **{"replay_after_s": 0.0, "backoff_base_s": 0.01, **(reconciler_kwargs or {})},
    )
    # The world's tests were written for the Direct-only default (before presets); its
    # buyers keep leaving the reseller out, now by their supplier list (``WithoutReseller``;
    # lists themselves are tested in test_key_suppliers.py).
    # Its tests send many router requests at once to test other limits: the queued-picks
    # cap (test_router_share.py) is off here, as the free per-minute limit is.
    cfg = config or GatewayConfig(
        rate_limit_per_min=0,
        pick_queued=0,
        pick_queued_new=0,
        grace_s=0.3,
        journal_path=str(journal.path),
        # The world's limit tests were written for 8 answers running per paid account; the
        # production default is 32 since 2026-12-13 (tests/app/test_answer_limits.py).
        max_running_paid=8,
    )

    async def close_journal() -> None:
        await asyncio.to_thread(journal.close)

    async def close_suppliers() -> None:
        for s in suppliers.values():
            await s.aclose()

    authenticator: Any = Authenticator(http, sb_config)
    if reseller_off:
        authenticator = WithoutReseller(authenticator, suppliers)
    gw = Gateway(
        config=cfg,
        authenticator=authenticator,
        billing=by_kind,
        picker=picker,
        catalog=catalog,
        suppliers=suppliers,
        selector=selector,
        health=health,
        journal=journal,
        settler=settler,
        reconciler=reconciler,
        pricing=pricing,
        closers=[close_journal, close_suppliers],
    )  # The world's tests were written for the cutover-day pricing (OpenRouter at cost x
    # 1.4, uncapped); a real serve refuses that without FUGAL_GATEWAY_ALLOW_UNCAPPED=1
    # (tests/app/test_official_cap.py). Here it is taken as checked, so /health's problems
    # stay those each test is about.
    gw.price_cap = True

    return World(
        gw=gw,
        app=build_app(gw, run_jobs=False),
        sb=sb,
        picker=picker,
        openrouter=openrouter,
        cheaper=cheaper,
        host=host,
        journal=journal,
        parity_root=parity_root,
        http=http,
    )
