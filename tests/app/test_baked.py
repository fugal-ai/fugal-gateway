"""The baked supplier list (baked.py) and the egress rule it installs (httpclient.py)."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from fugal_gateway import baked, httpclient
from fugal_gateway.catalog import load_catalog
from fugal_gateway.registry.snapshot import DEFAULT_SUPPLIER_ID

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def no_rule():
    httpclient.restrict_supplier_egress(None)
    yield
    httpclient.restrict_supplier_egress(None)


def shipped():
    return baked.load()


def doc():
    return json.loads(baked.FILE.read_text())


# --------------------------------------------------------------------------- the list


def test_the_shipped_list_is_venice_saygm_and_the_routers_openrouter():
    b = shipped()
    assert b.ids == {"venice", "saygm", "openrouter"}
    assert b.suppliers["saygm"].attestation == "saygm-tdx"
    assert b.suppliers["venice"].hosts == {"api.venice.ai"}
    assert b.suppliers["openrouter"].hosts == {"openrouter.ai"}
    assert b.miners_allowed and b.miner_attestation == "fugal-relay-tdx"
    assert {s["id"] for s in b.statement()} == {"venice", "saygm", "openrouter", "miners"}


def test_the_production_files_pass_the_shipped_list():
    # What runs on the production server today is what the sealed box will run: the check
    # must accept it.
    b = shipped()
    entries = json.loads((ROOT / "deploy/suppliers.production.json").read_text())["suppliers"]
    baked.check_connections(b, entries, builtin=["openrouter"])
    catalog = load_catalog(str(ROOT / "deploy/catalog.production.json"))
    baked.check_catalog(b, {r.supplier_id for r in catalog.routes}, miner_id=DEFAULT_SUPPLIER_ID)


@pytest.mark.parametrize(
    "change, words",
    [
        (lambda d: d.update(schema="x"), "document"),
        (lambda d: d.update(extra=1), "unknown keys"),
        (lambda d: d.update(suppliers=[]), "no supplier"),
        (lambda d: d["suppliers"].append(dict(d["suppliers"][0])), "repeated"),
        (lambda d: d["suppliers"][0].update(hosts=["API.Venice.ai"]), "host name"),
        (lambda d: d["suppliers"][0].update(hosts=["*.venice.ai"]), "host name"),
        (lambda d: d["suppliers"][0].update(hosts=["api.saygm.com"]), "baked for"),
        (lambda d: d["suppliers"][0].update(attestation="trust-me"), "attestation"),
        (lambda d: d["suppliers"][0].update(url="https://x"), "takes"),
        (lambda d: d.update(miners={"allowed": "yes"}), "allowed"),
        (lambda d: d.update(miners={"allowed": True, "attestation": "mock"}), "attestation"),
    ],
)
def test_a_malformed_list_is_refused(change, words):
    d = doc()
    change(d)
    with pytest.raises(baked.BakedListError, match=words):
        baked.parse(d)


# --------------------------------------------------------------------------- the checks


def entry(**over):
    e = {
        "supplier_id": "venice",
        "class": "aggregator",
        "enabled": True,
        "base_url": "https://api.venice.ai/api/v1",
        "price_source": {"url": "https://api.venice.ai/api/v1/models"},
    }
    e.update(over)
    return e


def test_connections_on_the_list_pass_and_others_only_switched_off():
    b = shipped()
    baked.check_connections(b, [entry(), entry(supplier_id="engy", enabled=False)])
    with pytest.raises(baked.BakedListError, match="not on the baked supplier list"):
        baked.check_connections(b, [entry(supplier_id="engy", base_url="https://api.engy.ai/v1")])
    with pytest.raises(baked.BakedListError, match="not on the baked"):
        baked.check_connections(b, [{"supplier_id": "engy"}])  # no "enabled": on


@pytest.mark.parametrize(
    "over, words",
    [
        ({"base_url": "https://api.venice.ai.evil.test/api/v1"}, "base_url host"),
        ({"price_source": {"url": "https://prices.example.test/m"}}, "price_source host"),
        ({"balance_source": {"url": "https://other.test/b"}}, "balance_source host"),
        ({"attestation": "saygm-tdx"}, "attestation"),
        ({"enabled": False, "base_url": "https://elsewhere.test/v1"}, "base_url host"),
    ],
)
def test_a_baked_supplier_must_use_its_baked_hosts_and_rule(over, words):
    with pytest.raises(baked.BakedListError, match=words):
        baked.check_connections(shipped(), [entry(**over)])


def test_the_built_in_connection_must_be_on_the_list():
    b = baked.parse(
        {**doc(), "suppliers": [s for s in doc()["suppliers"] if s["supplier_id"] != "openrouter"]}
    )
    with pytest.raises(baked.BakedListError, match="always builds the openrouter"):
        baked.check_connections(b, [], builtin=["openrouter"])


def test_the_catalogue_may_name_only_baked_suppliers():
    b = shipped()
    baked.check_catalog(b, {"venice", "saygm", DEFAULT_SUPPLIER_ID}, miner_id=DEFAULT_SUPPLIER_ID)
    with pytest.raises(baked.BakedListError, match="chutes"):
        baked.check_catalog(b, {"venice", "chutes"})
    no_miners = baked.parse({**doc(), "miners": {"allowed": False}})
    with pytest.raises(baked.BakedListError, match=DEFAULT_SUPPLIER_ID):
        baked.check_catalog(no_miners, {DEFAULT_SUPPLIER_ID}, miner_id=DEFAULT_SUPPLIER_ID)


def test_miner_supply_needs_the_list_and_real_attestation():
    b = shipped()
    on = SimpleNamespace(enabled=True, mock_attestation=False, allow_private=False)
    baked.check_miners(b, on)
    baked.check_miners(b, None)
    baked.check_miners(b, SimpleNamespace(enabled=False, mock_attestation=True))
    with pytest.raises(baked.BakedListError, match="mock"):
        baked.check_miners(
            b, SimpleNamespace(enabled=True, mock_attestation=True, allow_private=False)
        )
    with pytest.raises(baked.BakedListError, match="PRIVATE"):
        baked.check_miners(
            b, SimpleNamespace(enabled=True, mock_attestation=False, allow_private=True)
        )
    with pytest.raises(baked.BakedListError, match="does not allow"):
        baked.check_miners(baked.parse({**doc(), "miners": {"allowed": False}}), on)


# --------------------------------------------------------------------------- the egress rule


async def test_a_supplier_client_reaches_only_its_baked_hosts():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        return httpx.Response(200, json={})

    venice = httpclient.supplier_client(
        "supplier venice", httpx.MockTransport(handler), supplier_id="venice"
    )
    nameless = httpclient.supplier_client("supplier ?", httpx.MockTransport(handler))
    shared = httpclient.shared_client("supabase", 5.0, 8)
    shared._inner = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # tests only
    try:
        # No rule (the default): everything goes, as before.
        assert (await venice.get("https://anywhere.test/x")).status_code == 200
        httpclient.restrict_supplier_egress(shipped().egress())
        assert (await venice.get("https://api.venice.ai/api/v1/models")).status_code == 200
        with pytest.raises(httpclient.EgressRefused):
            await venice.post("https://api.saygm.com/v1/chat/completions", json={"a": 1})
        with pytest.raises(httpx.ConnectError):  # the callers' "unreachable" path
            await venice.get("https://evil.test/")
        with pytest.raises(httpclient.EgressRefused):
            await nameless.get("https://api.venice.ai/x")  # a client with no id reaches nothing
        # The shared client (Supabase; never a request body) is not a supplier client.
        assert (await shared.get("https://project.supabase.test/rest")).status_code == 200
        assert seen == ["anywhere.test", "api.venice.ai", "project.supabase.test"]
        problems = httpclient.problems()
        assert any("venice" in p and "baked supplier list" in p for p in problems)
    finally:
        for c in (venice, nameless, shared):
            await c.aclose()


def test_the_rule_can_be_lifted_and_copies_are_returned():
    httpclient.restrict_supplier_egress({"venice": frozenset({"API.VENICE.AI"})})
    rule = httpclient.supplier_egress()
    assert rule == {"venice": frozenset({"api.venice.ai"})}
    rule["venice"] = frozenset({"evil.test"})
    assert httpclient.supplier_egress() == {"venice": frozenset({"api.venice.ai"})}
    httpclient.restrict_supplier_egress(None)
    assert httpclient.supplier_egress() is None


async def test_supplier_adapters_name_their_client_for_the_rule():
    from fugal_gateway.suppliers import OpenRouterSupplier

    s = OpenRouterSupplier(routes=[], key_env="OPENROUTER_API_KEY")
    client = s._http()
    try:
        assert client.egress_id == "openrouter"
    finally:
        await client.aclose()


def test_the_opt_in_zero_retention_connection_is_held_to_openrouters_entry():
    """``openrouter-zdr`` (2026-12-15) is a second connection to the OpenRouter account: the
    baked list names the account, so a catalogue with its routes passes on OpenRouter's
    entry, and its client is held to OpenRouter's hosts (a host belongs to one account)."""
    from fugal_gateway.contracts.types import OPT_IN_ZDR_SUPPLIER_ID, supplier_account
    from fugal_gateway.suppliers.openrouter import OpenRouterSupplier

    b = shipped()
    assert OPT_IN_ZDR_SUPPLIER_ID not in b.suppliers
    baked.check_catalog(b, {"openrouter", OPT_IN_ZDR_SUPPLIER_ID})
    assert supplier_account(OPT_IN_ZDR_SUPPLIER_ID) == "openrouter"
    assert supplier_account("venice") == "venice"
    s = OpenRouterSupplier(supplier_id=OPT_IN_ZDR_SUPPLIER_ID, key_env="K")
    assert s._http().egress_id == "openrouter"
