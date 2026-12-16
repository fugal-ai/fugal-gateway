"""``deploy/suppliers.production.json``: every supplier the owner listed, OFF, loaded by the
real loader; and the on/off rules of ``supplier_config``."""

from __future__ import annotations

import copy
import json
import os
import pathlib

import pytest

from fugal_gateway import cli
from fugal_gateway.catalog import load_catalog, make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.config import ConfigError
from fugal_gateway.contracts.types import TIER_NEEDED, SupplierClass
from fugal_gateway.registry.probes import ProbePlan
from fugal_gateway.supplier_config import SupplierConfigError, read_doc, state
from fugal_gateway.suppliers.native import NativeWireSupplier
from fugal_gateway.suppliers.openai_compat import OpenAICompatSupplier

ROOT = pathlib.Path(__file__).resolve().parents[2]
PROD = ROOT / "deploy" / "suppliers.production.json"
CATALOG = ROOT / "deploy" / "catalog.production.json"
RELAY = ROOT / "tests" / "fixtures" / "relay" / "upstreams_clouds_0980f2f.json"

OWNER_LIST = {
    "openai": "maker",
    "anthropic": "maker",
    "google": "maker",
    "deepseek": "maker",
    "mistral": "maker",
    "zai": "maker",
    "xai": "maker",
    "moonshot": "maker",
    "saygm": "marketplace",
    "engy": "marketplace",
    "chutes": "marketplace",
    "straitly": "reseller",
    "cheaperinference": "reseller",
    # Added 2026-12-09 (owner decision, confirmed 2026-12-10): an aggregator like OpenRouter.
    "venice": "aggregator",
}


def doc():
    return json.loads(PROD.read_text())


# Switched on by the owner (2026-12-03: Fugal-paid suppliers; 2026-12-09: Chutes and Venice;
# each is still off on a box until its key file exists). Every other supplier stays off.
# Since 2026-12-13 (owner decision: the site resells Venice and SayGM only) Cheaper
# Inference, Engy and Chutes are off again; they passed their live tests and keep that
# record (verified, permission) for the history.
SWITCHED_ON = {"saygm", "venice"}
SWITCHED_OFF_2026_12_13 = {"cheaperinference", "engy", "chutes"}
EVER_VERIFIED = SWITCHED_ON | SWITCHED_OFF_2026_12_13
# Relay provider ids: every entry but these is also on the relay's upstream list.
NOT_ON_THE_RELAY_LIST = {"venice"}


def test_every_owner_supplier_is_listed_with_its_class_and_off_unless_switched_on():
    entries = {e["supplier_id"]: e for e in doc()["suppliers"]}
    assert {k: e["class"] for k, e in entries.items()} == OWNER_LIST
    for sid, e in entries.items():
        assert e["enabled"] is (sid in SWITCHED_ON), sid
        # Set on the production server (2026-12-08 for the three reported-cost suppliers,
        # after the live probe; 2026-12-09 for Chutes and Venice) and committed 2026-12-10.
        assert e["verified_against_real_api"] is (sid in EVER_VERIFIED), sid
        if sid not in EVER_VERIFIED:
            assert "NOT YET RUN against the real API" in e["notes"], sid
        assert e["key_file"] == f"{sid}.key" and "key_env" not in e, sid
        assert e["markup"] == "class"
    for sid in ("straitly", "cheaperinference", "saygm", "engy", "chutes"):
        assert entries[sid]["requires_permission_note"]
        assert entries[sid]["permission_granted"] is (sid in EVER_VERIFIED), sid
    assert "openrouter" not in entries  # built in, unchanged


def test_ids_classes_and_forced_fields_match_the_relays_list():
    plan = ProbePlan.from_upstreams(json.loads(RELAY.read_text()))
    for e in doc()["suppliers"]:
        sid = e["supplier_id"]
        if sid in NOT_ON_THE_RELAY_LIST:
            continue
        assert plan.class_for(sid) is SupplierClass(e["class"]), sid
        forced = (e.get("request_rules") or {}).get("force_body") or {}
        assert dict(plan.wire_for(sid).force_body) == forced, sid


def test_the_production_file_loads_with_the_real_loader_and_builds_nothing_yet(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    states = []
    d = read_doc(str(PROD), secrets_dir=str(secrets))
    built = cli.build_suppliers(
        load_catalog(CATALOG),
        list(d.entries),
        d.secrets_dir,
        openrouter_key_env="K",
        states=states,
    )
    assert set(built) == {"openrouter", "openrouter-zdr"}  # both built in
    reasons = {s.supplier_id: s.reason for s in states}
    assert reasons["openai"].startswith("disabled in the suppliers file")
    assert all(not s.enabled for s in states)


def _key(secrets: pathlib.Path, sid: str, mode: int = 0o600) -> None:
    path = secrets / f"{sid}.key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    os.write(fd, b"sk-test-not-a-real-key")
    os.close(fd)
    os.chmod(path, mode)


def _catalog_with_a_route_per_supplier(entries):
    """A test catalog: one product per supplier, a route per supplier (rows are test
    numbers, not prices)."""
    base = json.loads(CATALOG.read_text())
    products, routes = list(base["products"]), list(base["routes"])
    for e in entries:
        sid = e["supplier_id"]
        pid = f"test/{sid}-model"
        retail = make_price_row(f"retail/{pid}", 2_000_000, 8_000_000)
        cost = make_price_row(f"cost/{pid}", 1_000_000, 4_000_000)
        products.append(
            {
                "id": pid,
                "kind": "model",
                "retail": price_row_to_json(retail),
                "caps": ["stream"],
                "tools_allowance_tokens": 0,
            }
        )
        reported = (e.get("cost") or {}).get("mode") == "reported"
        routes.append(
            {
                "route_id": f"{sid}:{pid}",
                "supplier_id": sid,
                "class": e["class"],
                "product_id": pid,
                "upstream_model": f"{sid}-model-1",
                "cost_source": "reported" if reported else "priced",
                "price": price_row_to_json(cost),
            }
        )
    base.update(products=products, routes=routes)
    return parse_catalog(base)


def test_with_keys_and_switches_every_entry_builds_its_adapter(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    entries = copy.deepcopy(doc()["suppliers"])
    for e in entries:
        e["enabled"] = True
        e["verified_against_real_api"] = True  # reported-cost suppliers serve only verified
        if e.get("requires_permission_note"):
            e["permission_granted"] = True
        _key(secrets, e["supplier_id"])
    catalog = _catalog_with_a_route_per_supplier(entries)
    built = cli.build_suppliers(catalog, entries, str(secrets), openrouter_key_env="K")
    assert set(built) == {"openrouter", "openrouter-zdr", *OWNER_LIST}
    assert isinstance(built["anthropic"], NativeWireSupplier) and built["anthropic"].wire == (
        "anthropic"
    )
    assert isinstance(built["google"], NativeWireSupplier) and built["google"].wire == "gemini"
    assert isinstance(built["engy"], OpenAICompatSupplier)
    assert built["openai"].max_tokens_field == "max_completion_tokens"
    assert dict(built["engy"].rules.force_body) == {"provider": {"zdr": True}}
    assert built["cheaperinference"].rules.force_headers == {
        "x-ci-stream-receipt": "1",
        "x-ci-model-lock": "1",
        "x-ci-techniques": "off",
    }
    for sid, adapter in built.items():
        assert adapter.key_file is None or adapter.key_file.startswith(str(secrets)), sid
    # Direct only: resellers and marketplaces need Best price, every other class does not.
    for cls in OWNER_LIST.values():
        assert (TIER_NEEDED[SupplierClass(cls)].value == "all") is (
            cls in ("reseller", "marketplace")
        )


def test_a_reseller_with_its_key_but_no_permission_stays_off(tmp_path):
    entry = next(e for e in doc()["suppliers"] if e["supplier_id"] == "straitly")
    entry = {**entry, "enabled": True}
    _key(tmp_path, "straitly")
    st = state(entry, str(tmp_path))
    assert not st.enabled and "resale permission" in st.reason
    assert state({**entry, "permission_granted": True}, str(tmp_path)).enabled


@pytest.mark.parametrize("cls", ["reseller", "marketplace"])
def test_the_permission_gate_follows_the_class_not_the_note(tmp_path, cls):
    entry = {
        "supplier_id": "someone",
        "class": cls,
        "enabled": True,
        "base_url": "https://api.someone.example/v1",
        "key_file": "someone.key",
    }  # no requires_permission_note at all
    _key(tmp_path, "someone")
    st = state(entry, str(tmp_path))
    assert not st.enabled and "resale permission" in st.reason
    assert state({**entry, "permission_granted": True}, str(tmp_path)).enabled
    host = {**entry, "class": "host"}
    assert state(host, str(tmp_path)).enabled  # a host needs no permission


def test_an_enabled_entry_without_its_key_file_is_off_and_a_public_key_file_stops_the_start(
    tmp_path,
):
    entry = {**next(e for e in doc()["suppliers"] if e["supplier_id"] == "openai"), "enabled": True}
    st = state(entry, str(tmp_path))
    assert not st.enabled and st.reason.startswith("no key file")
    _key(tmp_path, "openai", 0o644)
    with pytest.raises(SupplierConfigError, match="readable by others"):
        state(entry, str(tmp_path))
    with pytest.raises(ConfigError, match="readable by others"):
        cli.build_suppliers(load_catalog(CATALOG), [entry], str(tmp_path), openrouter_key_env="K")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda e: e.update(key_file="../outside.key"), "inside secrets_dir"),
        (lambda e: e.update(key_env="X"), "exactly one of key_file, key_env"),
        (lambda e: e.update(wire="grpc"), "wire must be one of"),
        (lambda e: e.update(markup=0), "markup is set per class"),
        (lambda e: e.update(enabled="yes"), "enabled must be true or false"),
        (lambda e: e.update({"class": "miner"}), "registry"),
        (lambda e: e.update(request_rules={"force_headers": {"authorization": "x"}}), "may not"),
        (lambda e: e.update(base_url="http://plain.example"), "https://"),
        (lambda e: e.update(sneaky=1), "unknown keys"),
    ],
)
def test_malformed_entries_are_refused(tmp_path, change, message):
    entry = copy.deepcopy(next(e for e in doc()["suppliers"] if e["supplier_id"] == "openai"))
    change(entry)
    with pytest.raises(SupplierConfigError, match=message):
        state(entry, str(tmp_path))


def test_catalog_routes_of_a_supplier_that_is_off_are_left_out(tmp_path):
    entries = copy.deepcopy(doc()["suppliers"])
    catalog = _catalog_with_a_route_per_supplier(entries)
    built = cli.build_suppliers(catalog, entries, str(tmp_path), openrouter_key_env="K")
    assert set(built) == {"openrouter", "openrouter-zdr"}  # both built in
    # A route for a supplier with no entry at all still stops the start.
    with pytest.raises(ConfigError, match="no connection"):
        cli.build_suppliers(catalog, entries[1:], str(tmp_path), openrouter_key_env="K")
