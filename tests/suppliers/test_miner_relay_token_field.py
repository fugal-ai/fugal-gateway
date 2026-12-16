"""The output cap's field name on the OpenAI wire, per provider.

OpenAI's own API documents ``max_tokens`` as deprecated and refuses it for its reasoning
models, which take ``max_completion_tokens``; other OpenAI-shaped hosts take ``max_tokens``.
The cap's value (which bounds the bill) is the same either way."""

from __future__ import annotations

import json

from fugal_gateway.catalog.prices import make_price_row
from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute, UpstreamRequest
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier

UPSTREAMS = {
    "schema": "fugal.inference.upstreams/1",
    "upstreams": [
        {
            "provider": "openai",
            "class": "maker",
            "host": "api.openai.example",
            "paths": ["/v1/chat/completions"],
            "auth": "bearer",
            "wire": "openai",
        },
        {
            "provider": "host-x",
            "class": "attested_host",
            "host": "api.host.example",
            "paths": ["/v1/chat/completions"],
            "auth": "bearer",
            "wire": "openai",
        },
    ],
}


def _route(provider: str, model: str) -> SupplierRoute:
    return SupplierRoute(
        route_id=f"miner:wk_1:{provider}:p/{model}",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id=f"p/{model}",
        upstream_model=model,
        cost_source=CostSource.PRICED,
        price=make_price_row("cost/x/v1", 90_000, 450_000),
        miner_hotkey="5Grw",
        worker_id="wk_1",
    )


def _body(supplier: MinerRelaySupplier, provider: str, model: str) -> dict:
    req = UpstreamRequest(model=model, messages=[{"role": "user", "content": "hi"}], max_tokens=300)
    shaped = supplier._shape(supplier.plan.wire_for(provider), _route(provider, model), req, "r1")
    assert shaped is not None
    body, path, header_model, _, _ = shaped
    assert path == "/v1/chat/completions" and header_model == model
    return json.loads(body)


def test_openai_gets_max_completion_tokens_and_other_hosts_max_tokens(tmp_path):
    supplier = MinerRelaySupplier(tmp_path / "snap.json", plan=ProbePlan.from_upstreams(UPSTREAMS))
    openai = _body(supplier, "openai", "gpt-x")
    assert openai["max_completion_tokens"] == 300 and "max_tokens" not in openai
    host = _body(supplier, "host-x", "org/model")
    assert host["max_tokens"] == 300 and "max_completion_tokens" not in host


def test_without_an_upstreams_file_every_provider_keeps_max_tokens(tmp_path):
    supplier = MinerRelaySupplier(tmp_path / "snap.json")
    assert _body(supplier, "openai", "gpt-x")["max_tokens"] == 300
