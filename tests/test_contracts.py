"""The frozen shapes: types, schemas, the relay vector, and the web fixtures load."""

import json
import pathlib

import jsonschema
import pytest

from fugal_gateway import schemas
from fugal_gateway.contracts import relay
from fugal_gateway.contracts import types as t
from fugal_gateway.contracts.money import PriceRow

FIX = pathlib.Path(__file__).parent / "fixtures"
SCHEMAS = [
    "aggregated_row",
    "attestation_info",
    "epoch_summary",
    "manifest",
    "offer",
    "offer_withdrawal",
    "parity_record",
    "upstreams",
    "worker_registration",
]


@pytest.mark.parametrize("name", SCHEMAS)
def test_schema_is_valid_draft_2020_12(name):
    jsonschema.Draft202012Validator.check_schema(schemas.load(name))


def test_trust_tiers():
    assert not t.TrustTier.DIRECT.admits(t.SupplierClass.RESELLER)
    assert not t.TrustTier.DIRECT.admits(t.SupplierClass.MARKETPLACE)
    for c in ("maker", "cloud", "host", "attested_host", "aggregator"):
        assert t.TrustTier.DIRECT.admits(t.SupplierClass(c))
    # A bare miner class says nothing about the upstream behind the relay: strictest.
    assert not t.TrustTier.DIRECT.admits(t.SupplierClass.MINER)
    assert all(t.TrustTier.ALL.admits(c) for c in t.SupplierClass)


def test_one_table_both_ways_gateway_side_and_behind_a_miner():
    tiers = t.SUPPLY_TIERS
    direct_both = {"maker", "cloud", "host", "attested_host"}
    for cls, row in tiers.items():
        assert (row.behind_miner is t.TrustTier.DIRECT) is (cls.value in direct_both), cls
    # The operator's own aggregator account is direct; the same class behind a miner is not.
    assert tiers[t.SupplierClass.AGGREGATOR].gateway is t.TrustTier.DIRECT
    assert tiers[t.SupplierClass.AGGREGATOR].behind_miner is t.TrustTier.ALL
    assert t.TrustTier.DIRECT.admits(t.SupplierClass.AGGREGATOR)
    assert t.TIER_NEEDED == {c: r.gateway for c, r in tiers.items()}


def test_the_tier_table_covers_every_class_but_miner():
    assert set(t.TIER_NEEDED) == set(t.SupplierClass) - {t.SupplierClass.MINER}
    assert t.TIER_NEEDED[t.UNKNOWN_UPSTREAM_CLASS] is t.TrustTier.ALL


def _miner(upstream):
    return t.SupplierRoute(
        "m1",
        "miner",
        t.SupplierClass.MINER,
        "p",
        "m",
        t.CostSource.PRICED,
        price=PriceRow(1, 1),
        miner_hotkey="5F...",
        worker_id="w",
        upstream_class=upstream,
    )


@pytest.mark.parametrize(
    ("upstream", "direct"),
    [
        (t.SupplierClass.MAKER, True),
        (t.SupplierClass.CLOUD, True),
        (t.SupplierClass.HOST, True),
        (t.SupplierClass.ATTESTED_HOST, True),
        (t.SupplierClass.AGGREGATOR, False),  # the miner's account chooses the routing
        (t.SupplierClass.RESELLER, False),
        (t.SupplierClass.MARKETPLACE, False),
        (None, False),  # unknown upstream: treated as a reseller
    ],
)
def test_a_miner_route_takes_the_tier_of_its_upstream(upstream, direct):
    route = _miner(upstream)
    assert t.TrustTier.DIRECT.admits(route) is direct
    assert t.TrustTier.ALL.admits(route)
    assert t.tier_needed(route) is (t.TrustTier.DIRECT if direct else t.TrustTier.ALL)


def test_upstream_class_only_on_miner_routes():
    with pytest.raises(ValueError):
        t.SupplierRoute(
            "r",
            "s",
            t.SupplierClass.MAKER,
            "p",
            "m",
            t.CostSource.REPORTED,
            upstream_class=t.SupplierClass.MAKER,
        )
    with pytest.raises(ValueError):
        _miner(t.SupplierClass.MINER)


def test_route_invariants():
    with pytest.raises(ValueError):
        t.SupplierRoute("r", "s", t.SupplierClass.RESELLER, "p", "m", t.CostSource.PRICED)
    with pytest.raises(ValueError):
        t.SupplierRoute(
            "r", "s", t.SupplierClass.MINER, "p", "m", t.CostSource.PRICED, price=PriceRow(1, 1)
        )
    with pytest.raises(ValueError):
        t.SupplierRoute(
            "r", "s", t.SupplierClass.MAKER, "p", "m", t.CostSource.REPORTED, miner_hotkey="5F..."
        )


def test_request_hash_ignores_key_order_only():
    a = {
        "model": "x",
        "max_tokens": 10,
        "provider": {"order": ["a", "b"], "allow_fallbacks": False},
    }
    b = {
        "provider": {"allow_fallbacks": False, "order": ["a", "b"]},
        "max_tokens": 10,
        "model": "x",
    }
    c = {**a, "provider": {"order": ["b", "a"], "allow_fallbacks": False}}
    assert t.request_sha256(a) == t.request_sha256(b)
    assert t.request_sha256(a) != t.request_sha256(c)


def test_relay_vector():
    v = json.loads((FIX / "relay_vector.json").read_text())
    rd = relay.report_data(
        bytes.fromhex(v["hotkey_pubkey"]),
        bytes.fromhex(v["td_pubkey"]),
        bytes.fromhex(v["tls_spki_sha256"]),
        bytes.fromhex(v["nonce"]),
    )
    assert rd.hex() == v["report_data"]
    s = v["slot"]
    assert relay.slot_id(bytes.fromhex(s["node_secret"]), s["api_key"]) == s["slot_id"]


def test_relay_report_data_rejects_wrong_sizes():
    with pytest.raises(ValueError):
        relay.report_data(b"x" * 31, b"y" * 32, b"z" * 32, b"n" * 16)
    with pytest.raises(ValueError):
        relay.report_data(b"x" * 32, b"y" * 32, b"z" * 32, b"n" * 8)


def test_aggregated_row_schema_rejects_bad_money():
    row = {
        "schema": "fugal.inference.aggregated/1",
        "epoch_id": "e1",
        "epoch_index": 1,
        "miner_hotkey": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
        "product": "p",
        "provider": "anthropic",
        "earnings_ndollars": 5,
        "successful_requests": 1,
        "failed_requests": 0,
        "input_tokens": 1,
        "output_tokens": 1,
    }
    schemas.validate("aggregated_row", row)
    for bad in (-1, 1.5, "5", True):
        with pytest.raises(jsonschema.ValidationError):
            schemas.validate("aggregated_row", {**row, "earnings_ndollars": bad})
    with pytest.raises(jsonschema.ValidationError):
        schemas.validate("aggregated_row", {**row, "extra": 1})


def test_web_fixtures_load():
    names = sorted(p.name for p in (FIX / "web").glob("*.json"))
    assert len(names) == 24  # route_ranking, error_rate_limited, error_worst_case: 2026-12-04;
    # error_router_busy, error_model_not_found, error_router_needs_named_model,
    # error_unsupported_content: 2026-12-05; error_at_capacity, error_body_timeout: 2026-12-07;
    # key (GET /v1/key): 2026-12-14; responses_nonstream, responses_stream (POST
    # /v1/responses, launch gate 10c): 2026-12-14
    stream = json.loads((FIX / "web" / "chat_stream.json").read_text())["frames"]
    assert isinstance(stream[1]["fugal"]["stage"], dict)  # an object, as the site parses it
    assert "meta" in stream[-1]["fugal"] and stream[-1]["choices"][0]["finish_reason"] == "stop"
