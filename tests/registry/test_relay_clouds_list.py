"""The relay's 22-provider list (relay/clouds), as the gateway reads it and calls it.

Fixtures, byte copies from the private ``fugal-subnet-inference`` repository, branch
``relay/clouds`` at commit ``0980f2f`` (2026-11-28):
``tests/fixtures/relay/upstreams_clouds_0980f2f.json`` (``fugal_subnet/inference/relay/
upstreams.json``) and the three schemas in ``fugal_gateway/schemas/`` (``upstreams``,
``attestation_info``, ``worker_registration``). Nothing here calls a network.
"""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from fugal_gateway import schemas
from fugal_gateway.catalog.prices import make_price_row
from fugal_gateway.contracts.types import (
    CostSource,
    SupplierClass,
    SupplierRoute,
    TrustTier,
    UpstreamRequest,
)
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.registry.snapshot import RegistrySnapshot, SnapshotRoute, SnapshotWorker
from fugal_gateway.registry.store import NodeSecret
from fugal_gateway.suppliers.carry import cap_present
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from fugal_gateway.suppliers.rules import violates

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "relay" / "upstreams_clouds_0980f2f.json"
SCHEMA_SHA256 = {
    "upstreams": "42e9fff05fd93ebf44872d3f7e45b822e4c10b36c0986cac83086bf8439d8dee",
    "attestation_info": "2e70a42b07a459d71187ecdb307b0cdc8f542a4482c7d1110de9e00818b1237b",
    "worker_registration": "f9e623ae4e4416eedb1e0274d87858d8c9dbb5a60e56ba04b4c87f10b49ab190",
}
PROVIDERS = {
    "anthropic": "maker",
    "openai": "maker",
    "google": "maker",
    "deepseek": "maker",
    "mistral": "maker",
    "xai": "maker",
    "zai": "maker",
    "moonshot": "maker",
    "minimax": "maker",
    "bedrock": "cloud",
    "vertex": "cloud",
    "vertex_anthropic": "cloud",
    "deepinfra": "host",
    "tinfoil": "attested_host",
    "redpill": "aggregator",
    "nearai": "aggregator",
    "straitly": "reseller",
    "cheaperinference": "reseller",
    "engy": "marketplace",
    "chutes": "marketplace",
    "moonmath": "marketplace",
    "saygm": "marketplace",
    "openrouter": "marketplace",
}
TARGET = {
    "host": "us-central1-aiplatform.googleapis.com",
    "region": "us-central1",
    "project": "miner-proj-1",
    "models": ["gemini-2.5-pro", "claude-haiku-4-5@20251001"],
}
HOTKEY = "5" + "G" * 47


def doc():
    return json.loads(FIXTURE.read_text())


def plan() -> ProbePlan:
    return ProbePlan.from_upstreams(doc())


def test_the_three_schemas_are_the_relays_byte_for_byte():
    for name, digest in SCHEMA_SHA256.items():
        path = ROOT / "fugal_gateway" / "schemas" / f"{name}.schema.json"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, name
    schemas.validate("upstreams", doc())


def test_every_provider_and_class_is_read_exactly():
    p = plan()
    assert {u["provider"] for u in doc()["upstreams"]} == set(PROVIDERS)
    for provider, cls in PROVIDERS.items():
        assert p.class_for(provider) is SupplierClass(cls), provider
    assert {n for n, w in p.wires.items() if w.templated} == {"vertex", "vertex_anthropic"}
    assert "vertex" not in p.hosts and p.hosts["openai"] == "api.openai.com"


def _route(provider: str, model: str = "m-1") -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:wk_1:{provider}:p/x",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id="p/x",
        upstream_model=model,
        cost_source=CostSource.PRICED,
        price=make_price_row("cost/x/v1", 90_000, 450_000),
        miner_hotkey=HOTKEY,
        worker_id="wk_1",
        upstream_class=plan().class_for(provider),
    )


def test_behind_a_miner_only_makers_clouds_hosts_and_attested_hosts_are_direct():
    for provider, cls in PROVIDERS.items():
        direct = TrustTier.DIRECT.admits(_route(provider))
        assert direct is (cls in ("maker", "cloud", "host", "attested_host")), provider
        assert TrustTier.ALL.admits(_route(provider))


def test_forced_fields_and_siblings_are_read_per_provider():
    p = plan()
    assert dict(p.wire_for("engy").force_body) == {"provider": {"zdr": True}}
    assert dict(p.wire_for("openai").force_body) == {"store": False}
    assert dict(p.wire_for("openrouter").force_body) == {"provider.data_collection": "deny"}
    assert dict(p.wire_for("cheaperinference").force_body) == {"zdr": True}
    assert dict(p.wire_for("vertex_anthropic").force_body) == {
        "anthropic_version": "vertex-2023-10-16"
    }
    assert "order" in p.wire_for("openrouter").force_siblings["provider"]


def test_probes_carry_the_forced_fields_and_templated_ones_use_the_target():
    p = plan()
    for provider in PROVIDERS:
        wire = p.wire_for(provider)
        target = TARGET if wire.templated else None
        path, _, body = wire.chat_request("gemini-2.5-pro", target)
        assert violates(body, wire.force_body) == [], provider
        assert cap_present(wire.wire, body, wire.token_field), provider
    path, _, body = p.wire_for("vertex").chat_request("gemini-2.5-pro", TARGET)
    assert path == (
        "/v1/projects/miner-proj-1/locations/us-central1/publishers/google/models/"
        "gemini-2.5-pro:generateContent"
    )
    path, headers, body = p.wire_for("vertex_anthropic").chat_request(
        "claude-haiku-4-5@20251001", TARGET
    )
    assert path.endswith("/publishers/anthropic/models/claude-haiku-4-5@20251001:rawPredict")
    assert "model" not in body and body["anthropic_version"] == "vertex-2023-10-16"
    with pytest.raises(ValueError, match="target"):
        p.wire_for("vertex").chat_request("gemini-2.5-pro", None)


def _worker(providers, targets=None, logging=None):
    return SnapshotWorker(
        worker_id="wk_1",
        hotkey=HOTKEY,
        endpoint="https://relay.test",
        tls_spki_sha256="0" * 64,
        node_secret=NodeSecret("ab" * 16),
        providers={p: ("a" * 12,) for p in providers},
        routes=(),
        targets=targets or {},
        logging=logging or {},
    )


def _req(**over):
    base = {
        "model": "whatever-the-buyer-says",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 64,
        "stream": True,
    }
    base.update(over)
    return UpstreamRequest(**base)


def shape(provider, req, model="m-1", target=None):
    sup = MinerRelaySupplier("/nonexistent/snap.json", plan=plan())
    return sup._shape(
        sup.plan.wire_for(provider),
        _route(provider, model),
        req,
        "r1",
        provider=provider,
        target=target,
    )


def test_the_model_sent_is_the_routes_catalog_id_never_the_buyers():
    body, path, header_model, _, _ = shape("openai", _req(), model="gpt-6.1-sol")
    sent = json.loads(body)
    assert sent["model"] == header_model == "gpt-6.1-sol"
    assert sent["store"] is False and sent["max_completion_tokens"] == 64


def test_vertex_requests_use_the_attested_target_and_no_model_in_claudes_body():
    body, path, header_model, headers, _ = shape(
        "vertex_anthropic", _req(), model="claude-haiku-4-5@20251001", target=TARGET
    )
    assert path.endswith(":streamRawPredict") and "/projects/miner-proj-1/" in path
    sent = json.loads(body)
    assert "model" not in sent and sent["anthropic_version"] == "vertex-2023-10-16"
    _, path, _, _, _ = shape("vertex", _req(), model="gemini-2.5-pro", target=TARGET)
    assert path.endswith("gemini-2.5-pro:streamGenerateContent?alt=sse")
    assert shape("vertex", _req(), model="gemini-2.5-pro", target=None) is None


@pytest.mark.parametrize(
    ("provider", "setting", "expect"),
    [
        ("openai", {"effort": "high"}, {"reasoning_effort": "high"}),
        ("deepseek", {"effort": "max"}, {"reasoning_effort": "max"}),
        ("anthropic", {"effort": "xhigh"}, {"output_config": {"effort": "xhigh"}}),
        ("bedrock", {"enabled": True}, {"thinking": {"type": "adaptive"}}),
        (
            "google",
            {"effort": "low"},
            {"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}},
        ),
        ("openrouter", {"effort": "medium"}, {"reasoning": {"effort": "medium"}}),
        ("zai", {"enabled": True}, {"thinking": {"type": "enabled"}}),
    ],
)
def test_a_reasoning_setting_goes_as_the_providers_own_field(provider, setting, expect):
    shaped = shape(provider, _req(extra={"reasoning": setting}), model="m-1")
    assert shaped is not None
    sent = json.loads(shaped[0])
    for key, value in expect.items():
        if isinstance(value, dict):
            for k2, v2 in value.items():
                got = sent[key][k2]
                assert (
                    (got == v2)
                    if not isinstance(v2, dict)
                    else all(got[a] == b for a, b in v2.items())
                ), provider
        else:
            assert sent[key] == value, provider
    assert "reasoning" not in sent or provider == "openrouter"
    assert cap_present(plan().wire_for(provider).wire, sent, plan().wire_for(provider).token_field)


@pytest.mark.parametrize(
    ("provider", "setting"),
    [
        ("chutes", {"effort": "high"}),
        ("straitly", {"effort": "low"}),
        ("saygm", {"effort": "low"}),
        ("moonmath", {"effort": "low"}),
        ("nearai", {"effort": "low"}),
        ("vertex_anthropic", {"effort": "high"}),  # no effort on Claude on Vertex
        ("google", {"effort": "max"}),  # Gemini has no MAX level
        ("moonshot", {"effort": "medium"}),  # moonshot documents low, high, max
    ],
)
def test_a_reasoning_setting_a_provider_cannot_carry_refuses_the_call(provider, setting):
    target = TARGET if plan().wire_for(provider).templated else None
    assert shape(provider, _req(extra={"reasoning": setting}), target=target) is None


def test_openrouter_gets_the_routing_object_whole_or_not_at_all():
    ok = _req(extra={"provider": {"order": ["openai"], "allow_fallbacks": False}})
    sent = json.loads(shape("openrouter", ok)[0])
    assert sent["provider"] == {
        "order": ["openai"],
        "allow_fallbacks": False,
        "data_collection": "deny",
    }
    # A key the relay refuses there, or another data_collection: the route is not used
    # (never sent with the field silently cut or changed).
    for bad in (
        {"order": ["openai"], "only": ["my-byok"]},
        {"order": ["openai"], "ignore": ["x"]},
        {"order": ["openai"], "data_collection": "allow"},
    ):
        assert shape("openrouter", _req(extra={"provider": bad})) is None, bad
    # To any other upstream the routing object is not sent; its order must name it.
    assert "provider" not in json.loads(
        shape("deepinfra", _req(extra={"provider": {"order": ["deepinfra"]}}))[0]
    )
    assert shape("deepinfra", _req(extra={"provider": {"order": ["openai"]}})) is None


@pytest.mark.parametrize("wire_provider", ["openai", "anthropic", "google"])
def test_a_request_without_an_output_cap_is_refused_before_the_call(wire_provider, monkeypatch):
    sup = MinerRelaySupplier("/nonexistent/snap.json", plan=plan())
    from fugal_gateway.wire import outbound_anthropic, outbound_gemini

    real_payload = sup._wire.payload
    monkeypatch.setattr(
        sup._wire,
        "payload",
        lambda r, q: {k: v for k, v in real_payload(r, q).items() if k != "max_tokens"},
    )
    real_msg, real_gen = outbound_anthropic.messages_body, outbound_gemini.generate_body
    monkeypatch.setattr(
        outbound_anthropic,
        "messages_body",
        lambda m, q: {k: v for k, v in real_msg(m, q).items() if k != "max_tokens"},
    )
    monkeypatch.setattr(
        outbound_gemini,
        "generate_body",
        lambda q: {k: v for k, v in real_gen(q).items() if k != "generationConfig"},
    )
    wire = sup.plan.wire_for(wire_provider)
    assert sup._shape(wire, _route(wire_provider), _req(), "r", provider=wire_provider) is None


def test_customer_model_shapes_are_never_called_or_offered():
    assert shape("openai", _req(), model="ft:gpt-6.1-sol:acme::x") is None
    assert shape("bedrock", _req(), model="arn:aws:bedrock:us-east-1:1:imported-model/x") is None
    sup = MinerRelaySupplier("/nonexistent/snap.json", plan=plan())
    w = _worker(["openai"])
    row = make_price_row("cost/x/v1", 90_000, 450_000)
    bad = SnapshotRoute("r-ft", "p/x", "ft:gpt-x:acme::1", "openai", row, 100, frozenset())
    assert sup._left_out(w, bad) is not None


def test_logging_enabled_removes_the_route_and_states_are_read_per_model():
    sup = MinerRelaySupplier("/nonexistent/snap.json", plan=plan())
    row = make_price_row("cost/x/v1", 90_000, 450_000)
    logging = {
        "vertex": {
            "state": "verified_off",
            "checked_at": 1,
            "models": [{"model": "gemini-2.5-pro", "state": "enabled", "checked_at": 1}],
        },
        "openai": {"state": "not_verifiable", "checked_at": 1},
    }
    w = _worker(["vertex", "openai"], targets={"vertex": TARGET}, logging=logging)
    vertex = SnapshotRoute("r-v", "p/x", "gemini-2.5-pro", "vertex", row, 100, frozenset())
    other = SnapshotRoute("r-o", "p/x", "gpt-x", "openai", row, 100, frozenset())
    assert "logging enabled" in sup._left_out(w, vertex)
    assert sup._left_out(w, other) is None
    view = sup._build(
        RegistrySnapshot(
            written_at=0, workers=(SnapshotWorker(**{**w.__dict__, "routes": (vertex, other)}),)
        )
    )
    assert [r.route_id for r in view.routes] == ["r-o"]


def test_a_templated_route_needs_a_target_naming_its_model():
    sup = MinerRelaySupplier("/nonexistent/snap.json", plan=plan())
    row = make_price_row("cost/x/v1", 90_000, 450_000)
    r = SnapshotRoute("r-v", "p/x", "gemini-2.5-flash", "vertex", row, 100, frozenset())
    assert "target" in sup._left_out(_worker(["vertex"]), r)
    assert "attested models" in sup._left_out(_worker(["vertex"], targets={"vertex": TARGET}), r)
