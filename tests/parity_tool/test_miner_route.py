"""The parity tool on a miner route ("test first", owner 2026-11-28): the miner arm goes
through a gateway, carries the entry's pinned request whole or refuses, counts an answer
from any other route as failed, and its passing record is the one the loader and the
selector already accept for that miner route. Fakes only: no network, no paid call."""

from __future__ import annotations

import json

import httpx
import pytest

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    TrustTier,
)
from fugal_gateway.parity_tool import Mode, Refused, parse_candidate
from fugal_gateway.parity_tool.gateway import GatewaySupplier
from fugal_gateway.selection import DefaultSelector, HealthRegistry
from fugal_gateway.wire.common import route_ref

from .helpers import ENTRY_DOC, FakeSupplier, entry, make_run, mock_suppliers, qindex, right
from .test_run import finish, index

AGG = SupplierClass.AGGREGATOR
HOTKEY = "5" + "M" * 47
PLAIN_FIELDS = {
    "model": "example/open-70b",
    "max_tokens": 512,
    "provider": {"order": ["deepinfra"], "allow_fallbacks": False},
}
GATEWAY = {
    "base_url": "https://testnet-gw.example",
    "key_env": "PARITY_TEST_GATEWAY_KEY",
    "parity_token_env": "PARITY_TEST_CALL_TOKEN",
    "product_max_output_tokens": 4096,
}
KEY = "sk-fugal-NOT-A-REAL-parity-key"
TOKEN = "NOT-A-REAL-parity-call-token"


def miner_candidate(**over):
    doc = {
        "route": {
            "route_id": "miner:wk_1:deepinfra:example/open-70b",
            "supplier_id": "miner",
            "class": "miner",
            "product_id": "example/open-70b",
            "upstream_model": "org/open-70b-instruct",
            "cost_source": "priced",
            "price": {"in_pico": 400_000, "out_pico": 1_600_000},
            "miner_hotkey": HOTKEY,
            "worker_id": "wk_1",
        },
        "upstream_host": "api.deepinfra.com",
        "relay": {"provider": "deepinfra", "wire": "openai"},
        "gateway": dict(GATEWAY),
    }
    doc.update(over)
    return parse_candidate(doc)


def plain_entry(**over):
    return entry(request_fields=dict(PLAIN_FIELDS), **over)


class FakeGateway:
    """The gateway's answer API, for the miner arm: answers each question right (or with
    another route's ref, or another status), with the charge header."""

    def __init__(self, route_id: str, *, wrong_route_every: int = 0, status: int = 200):
        self.ref = route_ref(route_id)
        self.wrong_route_every = wrong_route_every
        self.status = status
        self.requests: list[httpx.Request] = []

    def transport(self):
        return httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "x"}})
        body = json.loads(request.content)

        class R:
            messages = body["messages"]

        i = qindex(R)
        ref = self.ref
        if self.wrong_route_every and i % self.wrong_route_every == 0:
            ref = "ffffffffffffffff"
        doc = {
            "choices": [{"message": {"role": "assistant", "content": right(i)}}],
            "fugal": {
                "supplier": "miner",
                "served_by": "Independent operator (TEE) via OpenAI",
                "route_ref": ref,
                "worker_model": "org/open-70b-instruct",
                "input_tokens": 30,
                "output_tokens": 4,
            },
        }
        return httpx.Response(200, json=doc, headers={"x-fugal-charge-usd": "0.000018"})


def test_an_entry_with_a_reasoning_setting_refuses_before_any_call(tmp_path):
    p, c = mock_suppliers()
    run = make_run(tmp_path, pinned=p, cand=c, mode=Mode.MOCK, candidate_=miner_candidate())
    # ENTRY_DOC pins reasoning effort high and provider order ["alpha"].
    assert "reasoning" in ENTRY_DOC["request_fields"]
    with pytest.raises(Refused, match="cannot carry.*reasoning"):
        run.check_may_run()


def test_a_provider_order_the_miner_does_not_serve_is_refused(tmp_path):
    p, c = mock_suppliers()
    other = entry(request_fields={**PLAIN_FIELDS, "provider": {"order": ["openai"]}})
    run = make_run(
        tmp_path, pinned=p, cand=c, mode=Mode.MOCK, entry_=other, candidate_=miner_candidate()
    )
    with pytest.raises(Refused, match="provider order"):
        run.check_may_run()


def test_a_temperature_anthropic_cannot_take_is_refused(tmp_path):
    p, c = mock_suppliers()
    cand = miner_candidate(relay={"provider": "deepinfra", "wire": "anthropic"})
    run = make_run(
        tmp_path,
        pinned=p,
        cand=c,
        mode=Mode.MOCK,
        entry_=plain_entry(temperature=1.5),
        candidate_=cand,
    )
    with pytest.raises(Refused, match="temperature 1.5"):
        run.check_may_run()


def test_a_gateway_that_would_clamp_the_budget_is_refused(tmp_path):
    p, c = mock_suppliers()
    cand = miner_candidate(gateway={**GATEWAY, "product_max_output_tokens": 256})
    run = make_run(
        tmp_path, pinned=p, cand=c, mode=Mode.MOCK, entry_=plain_entry(), candidate_=cand
    )
    with pytest.raises(Refused, match="caps example/open-70b at 256"):
        run.check_may_run()


async def test_a_mock_run_on_a_miner_route_works_and_stays_mock(tmp_path):
    p, c = mock_suppliers()
    run = make_run(
        tmp_path,
        pinned=p,
        cand=c,
        mode=Mode.MOCK,
        entry_=plain_entry(),
        candidate_=miner_candidate(),
        n=8,
    )
    outcome, signed, _ = await finish(run, tmp_path)
    assert signed["verdict"] == "mock" and signed["route"]["supplier_class"] == "miner"


async def test_a_passing_live_run_through_a_gateway_is_a_record_the_selector_uses(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(GATEWAY["key_env"], KEY)
    monkeypatch.setenv(GATEWAY["parity_token_env"], TOKEN)
    cand = miner_candidate()
    gw = FakeGateway(cand.route.route_id)
    miner_arm = GatewaySupplier(cand.route, cand.gateway, transport=gw.transport())
    pinned = FakeSupplier(AGG, right, supplier_id="openrouter")
    run = make_run(
        tmp_path, pinned=pinned, cand=miner_arm, entry_=plain_entry(), candidate_=cand, n=400
    )
    outcome, signed, _ = await finish(run, tmp_path)
    assert outcome.candidate.correct == 400 and outcome.test.passed
    assert signed["verdict"] == "pass" and signed["route"]["supplier_class"] == "miner"
    assert signed["test"]["statistic"].endswith("relay_allowlist=-")
    assert signed["route"]["upstream_host"] == "api.deepinfra.com"
    # Money from the gateway's bill header: 400 x $0.000018, exact.
    assert signed["candidate"]["cost_pico"] == 400 * 18_000_000
    # What was sent: the named model, the entry's system prompt and budget, miners only.
    req = gw.requests[0]
    body = json.loads(req.content)
    assert body["model"] == "example/open-70b" and body["max_tokens"] == 512
    assert body["messages"][0] == {"role": "system", "content": "House prompt."}
    assert body["stream"] is False and "reasoning" not in body
    assert body["fugal_pinned"] == {"provider": PLAIN_FIELDS["provider"]}
    assert req.url.path == "/v1/parity/chat/completions"
    assert req.headers["x-fugal-parity-token"] == TOKEN
    assert req.headers["x-fugal-providers"] == "miner"
    assert req.headers["authorization"] == "Bearer " + KEY
    assert KEY not in repr(miner_arm) and TOKEN not in repr(miner_arm)
    # The loader accepts it, and the selector lets the miner route serve the pick.
    idx = index(tmp_path / "parity")
    rec = idx.eligible(run.entry.request_sha256, cand.route.route_id)
    assert rec is not None and rec.supplier_class == "miner"

    class Miners(FakeSupplier):
        def upstream_host(self, route):
            return "api.deepinfra.com"

        def pick_carry_problems(self, route, fields, temperature):
            return []

    miners = Miners(SupplierClass.MINER, right, supplier_id="miner")
    miners.routes = lambda: [cand.route]
    menu = PriceRow(in_pico=500_000, out_pico=2_000_000)
    sel = DefaultSelector(
        [FakeSupplier(AGG, right, supplier_id="openrouter"), miners],
        idx,
        HealthRegistry(),
        pinned_price=lambda pick: menu,
    )
    auto = Product(id=AUTO_PRODUCT_ID, kind=ProductKind.AUTO)
    got = sel.select(SelectionInput(product=auto, pick=run.entry.as_pick(), tier=TrustTier.ALL))
    assert got[0].route_id == cand.route.route_id
    await miner_arm.aclose()


async def test_answers_from_another_route_count_as_failed(tmp_path, monkeypatch):
    monkeypatch.setenv(GATEWAY["key_env"], KEY)
    monkeypatch.setenv(GATEWAY["parity_token_env"], TOKEN)
    cand = miner_candidate()
    gw = FakeGateway(cand.route.route_id, wrong_route_every=5)
    miner_arm = GatewaySupplier(cand.route, cand.gateway, transport=gw.transport())
    pinned = FakeSupplier(AGG, right, supplier_id="openrouter")
    run = make_run(
        tmp_path, pinned=pinned, cand=miner_arm, entry_=plain_entry(), candidate_=cand, n=50
    )
    outcome = await run.run()
    assert outcome.candidate.failed == 10 and outcome.candidate.correct == 40
    await miner_arm.aclose()


async def test_a_live_miner_run_without_a_gateway_or_key_never_passes(tmp_path, monkeypatch):
    cand = miner_candidate(gateway=None)
    pinned = FakeSupplier(AGG, right, supplier_id="openrouter")
    run = make_run(tmp_path, pinned=pinned, cand=pinned, entry_=plain_entry(), candidate_=cand)
    with pytest.raises(Refused, match="needs the gateway"):
        run.check_may_run()
    monkeypatch.delenv(GATEWAY["key_env"], raising=False)
    cand = miner_candidate()
    arm = GatewaySupplier(cand.route, cand.gateway, transport=FakeGateway("x").transport())
    deltas = [d async for d in arm.stream(cand.route, _req(), request_id="r")]
    assert deltas[-1].kind.value == "error" and "not set" in deltas[-1].text
    await arm.aclose()


def _req():
    from fugal_gateway.contracts.types import UpstreamRequest

    return UpstreamRequest(
        model="m", messages=[{"role": "user", "content": "Question 1: x"}], max_tokens=8
    )


def test_the_size_option_cuts_the_set_and_full_refuses_a_small_live_set():
    from tools.parity_run import FULL_MIN, sized

    from .helpers import qset

    q = qset(120)
    smoke = sized(q, "smoke", live=True)
    assert len(smoke.questions) == 50 and smoke.set_id.endswith("[:50]")
    assert smoke.sha256 != q.sha256
    assert len(sized(q, "30", live=True).questions) == 30
    assert sized(q, "full", live=False) is q
    with pytest.raises(ValueError, match="2-point margin needs"):
        sized(q, "full", live=True)
    assert FULL_MIN == 2141


UPSTREAMS = json.loads(
    (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "fixtures"
        / "relay"
        / "upstreams_clouds_0980f2f.json"
    ).read_text()
)["upstreams"]
TARGET = {
    "host": "us-central1-aiplatform.googleapis.com",
    "region": "us-central1",
    "project": "p1",
    "models": ["gemini-2.5-pro"],
}


def _relay_of(provider):
    u = next(x for x in UPSTREAMS if x["provider"] == provider)
    return {
        "provider": provider,
        "wire": u["wire"],
        "reasoning": u.get("reasoning") or {},
        "force_body": u.get("force_body") or {},
        "force_body_siblings": u.get("force_body_siblings") or {},
    }


@pytest.mark.parametrize(
    ("provider", "order", "model"),
    [
        ("openrouter", ["deepinfra", "together"], "org/open-70b-instruct"),  # aggregator kind
        ("openai", ["openai"], "gpt-6.1-sol"),  # maker, openai wire
        ("deepinfra", ["deepinfra"], "org/open-70b-instruct"),  # host
        ("anthropic", ["anthropic"], "claude-x"),  # anthropic wire
        ("vertex", ["google-vertex", "google"], "gemini-2.5-pro"),  # cloud, gemini wire
    ],
)
def test_serving_and_the_parity_arm_send_the_same_relay_body(tmp_path, provider, order, model):
    """For an entry pinning an OpenRouter routing object (order, no fallbacks) AND a
    reasoning setting: the relay body serving builds for a router pick on the route equals,
    byte for byte, the one it builds for the parity arm's call, which goes through the
    gateway's operator parity path with the entry's whole pinned extra. Per upstream kind."""
    import asyncio
    import os

    from fugal_gateway.contracts.types import CostSource, SupplierRoute, UpstreamRequest
    from fugal_gateway.registry.probes import ProbePlan
    from fugal_gateway.suppliers.carry import pick_extra
    from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier

    fields = {
        "model": "example/open-70b",
        "max_tokens": 512,
        "provider": {"order": order, "allow_fallbacks": False},
        "reasoning": {"effort": "high"},
    }
    relay = _relay_of(provider)
    # 1. The parity tool lets it run (everything is carried) ...
    p, c = mock_suppliers()
    cand = miner_candidate(relay=relay)
    run = make_run(
        tmp_path,
        pinned=p,
        cand=c,
        mode=Mode.MOCK,
        entry_=entry(request_fields=fields),
        candidate_=cand,
    )
    run.check_may_run()
    # ... and its arm sends the whole pinned extra to the operator path.
    gw = FakeGateway(cand.route.route_id)
    arm = GatewaySupplier(cand.route, cand.gateway, relay=relay, transport=gw.transport())
    os.environ[GATEWAY["key_env"]], os.environ[GATEWAY["parity_token_env"]] = KEY, TOKEN
    try:
        req = run.request_for("candidate", run.questions.questions[0])
        asyncio.run(_drain(arm, cand.route, req))
        asyncio.run(arm.aclose())
    finally:
        del os.environ[GATEWAY["key_env"]], os.environ[GATEWAY["parity_token_env"]]
    sent = gw.requests[0]
    assert sent.url.path == "/v1/parity/chat/completions"
    assert sent.headers["x-fugal-parity-token"] == TOKEN
    parity_extra = json.loads(sent.content)["fugal_pinned"]
    # 2. The gateway serves the parity call with that extra, a router pick with pick_extra.
    plan = ProbePlan.from_upstreams(
        {"schema": "fugal.inference.upstreams/1", "upstreams": UPSTREAMS}
    )
    serving = MinerRelaySupplier(tmp_path / "snap.json", plan=plan)
    route = SupplierRoute(
        cand.route.route_id,
        "miner",
        SupplierClass.MINER,
        "example/open-70b",
        model,
        CostSource.PRICED,
        price=PriceRow(400_000, 1_600_000),
        miner_hotkey=HOTKEY,
        worker_id="wk_1",
    )
    bodies = []
    for extra in (parity_extra, pick_extra(fields)):
        r = UpstreamRequest(
            model="x",
            messages=req.messages,
            max_tokens=512,
            extra=extra,
            temperature=req.temperature,
        )
        shaped = serving._shape(
            plan.wire_for(provider),
            route,
            r,
            "r",
            provider=provider,
            target=TARGET if provider == "vertex" else None,
        )
        assert shaped is not None, provider
        bodies.append(shaped[0])
    assert bodies[0] == bodies[1]
    body = json.loads(bodies[0])
    if provider == "openrouter":
        assert body["provider"] == {
            "order": order,
            "allow_fallbacks": False,
            "data_collection": "deny",
        }
        assert body["reasoning"]["effort"] == "high"
    else:
        assert "provider" not in body


@pytest.mark.parametrize(
    "routing",
    [
        {"order": ["deepinfra"], "only": ["deepinfra"]},
        {"order": ["deepinfra"], "ignore": ["together"]},
        {"order": ["deepinfra"], "data_collection": "allow"},
    ],
)
def test_routing_the_relay_refuses_for_openrouter_is_refused_by_selection_and_the_tool(
    tmp_path, routing
):
    from fugal_gateway.suppliers.carry import pick_carry_problems

    fields = {"model": "example/open-70b", "max_tokens": 512, "provider": routing}
    relay = _relay_of("openrouter")
    p, c = mock_suppliers()
    run = make_run(
        tmp_path,
        pinned=p,
        cand=c,
        mode=Mode.MOCK,
        entry_=entry(request_fields=fields),
        candidate_=miner_candidate(relay=relay),
    )
    with pytest.raises(Refused, match="provider"):
        run.check_may_run()
    problems = pick_carry_problems(
        wire="openai",
        provider="openrouter",
        request_fields=fields,
        temperature=None,
        reasoning_allowed=relay["reasoning"],
        force_body=relay["force_body"],
        force_siblings=relay["force_body_siblings"],
    )
    assert problems and all(x.startswith("provider") for x in problems)


async def _drain(arm, route, req):
    return [d async for d in arm.stream(route, req, request_id="r")]
