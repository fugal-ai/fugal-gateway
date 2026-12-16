"""The service document, checked against subtensor v493 docs/guides/services.mdx."""

import copy
import json

import pytest

from fugal_gateway.chain import keys
from fugal_gateway.credits.gamma import GammaConfig
from fugal_gateway.credits.service_doc import (
    CORS_HEADERS,
    SUGGESTED_PATH,
    ServiceDocError,
    accepts_btauth_gamma,
    build_service_doc,
    lists_publisher,
    validate_service_doc,
)

SERVICE = keys.ss58_encode(bytes([1]) * 32)
OLD = keys.ss58_encode(bytes([2]) * 32)
BASE = "https://api.fugal.test"

# The guide's example, with a real-looking address in place of "5…" and urls filled in.
GUIDE_EXAMPLE = {
    "version": 1,
    "name": "Example Inference",
    "description": "Pay-per-call inference for open models over an OpenAI-compatible API.",
    "publishers": [{"netuid": 1, "hotkey": SERVICE}],
    "services": [
        {"type": "openapi", "endpoint": "https://x.test", "spec": "https://x.test/openapi.json"},
        {"type": "mcp", "endpoint": "https://x.test/mcp"},
    ],
    "payments": [
        {"type": "gamma", "signature": "btauth/1", "balance": "https://x.test/balance"},
        {"type": "x402"},
    ],
}


def ours(**kw):
    cfg = GammaConfig(netuid=70, service_hotkey=SERVICE, previous_service_hotkeys=(OLD,))
    return build_service_doc(
        base_url=BASE, publishers=[(cfg.netuid, hk) for hk in cfg.publisher_hotkeys], **kw
    )


def test_guide_example_validates():
    assert validate_service_doc(GUIDE_EXAMPLE) == []


def test_built_document():
    doc = ours()
    assert validate_service_doc(doc) == []
    assert doc["version"] == 1
    assert doc["publishers"] == [{"netuid": 70, "hotkey": SERVICE}, {"netuid": 70, "hotkey": OLD}]
    assert doc["services"] == [{"type": "http", "endpoint": BASE + "/v1"}]
    assert doc["payments"] == [
        {"type": "gamma", "signature": "btauth/1", "balance": BASE + "/v1/wallet/balance"}
    ]
    assert accepts_btauth_gamma(doc)
    assert lists_publisher(doc, 70, SERVICE) and lists_publisher(doc, 70, OLD)
    assert not lists_publisher(doc, 71, SERVICE)
    json.dumps(doc)  # plain JSON


def test_builder_options():
    doc = ours(openapi_spec="/openapi.json", x402=True, name=None, description=None)
    assert "name" not in doc and "description" not in doc
    assert {"type": "openapi", "endpoint": BASE + "/v1", "spec": BASE + "/openapi.json"} in (
        doc["services"]
    )
    assert {"type": "x402"} in doc["payments"]
    assert validate_service_doc(doc) == []


def test_builder_refuses_gamma_without_publishers():
    with pytest.raises(ServiceDocError):
        build_service_doc(base_url=BASE, publishers=[])
    doc = build_service_doc(base_url=BASE, publishers=[], gamma=False)  # allowed without gamma
    assert "publishers" not in doc and validate_service_doc(doc) == []
    assert lists_publisher(doc, 70, SERVICE)  # absent publishers: any may point here


def test_builder_refuses_bad_hotkey():
    with pytest.raises(ServiceDocError):
        build_service_doc(base_url=BASE, publishers=[(70, "5notanaddress")])


def test_serving_conventions():
    assert CORS_HEADERS == {"Access-Control-Allow-Origin": "*"}
    assert SUGGESTED_PATH == "/services.json"


def test_readers_skip_unknown_types_and_fields():
    doc = copy.deepcopy(GUIDE_EXAMPLE)
    doc["services"].append({"type": "grpc", "anything": 1})
    doc["payments"].append({"type": "lightning"})
    doc["extra"] = {"future": True}
    doc["services"][0]["extra"] = "x"
    assert validate_service_doc(doc) == []


def _broken(mutate):
    doc = copy.deepcopy(GUIDE_EXAMPLE)
    mutate(doc)
    return validate_service_doc(doc)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=2),
        lambda d: d.update(version="1"),
        lambda d: d.update(version=True),
        lambda d: d.pop("version"),
        lambda d: d.update(name=5),
        lambda d: d.pop("services"),
        lambda d: d.pop("payments"),
        lambda d: d["services"].append({"type": "http"}),  # no endpoint
        lambda d: d["services"].append({"type": "mcp", "endpoint": "/relative"}),
        lambda d: d["services"].append({"endpoint": "https://x.test"}),  # no type
        lambda d: d["services"][0].update(spec="not a url"),
        lambda d: d["payments"][0].pop("balance"),
        lambda d: d["payments"][0].update(signature=1),
        lambda d: d.pop("publishers"),  # required with a gamma payment
        lambda d: d.update(publishers=[]),
        lambda d: d["publishers"].append({"netuid": -1, "hotkey": SERVICE}),
        lambda d: d["publishers"].append({"netuid": True, "hotkey": SERVICE}),
        lambda d: d["publishers"].append({"netuid": 1, "hotkey": "5…"}),
        lambda d: d["publishers"].append("5abc"),
    ],
)
def test_invalid_documents(mutate):
    assert _broken(mutate) != []


def test_not_an_object():
    assert validate_service_doc([]) == ["document must be a JSON object"]


def test_optional_fields():
    doc = copy.deepcopy(GUIDE_EXAMPLE)
    for k in ("name", "description"):
        doc.pop(k)
    doc["payments"][0].pop("signature")
    assert validate_service_doc(doc) == []
    assert not accepts_btauth_gamma(doc)
