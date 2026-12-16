"""Venice E2EE end to end in the gateway: the production files with one route switched to an
e2ee-* model, the status file fresh, stale or absent; the price feed's e2ee fields and the
site's switch; the control job. Nothing reaches a network."""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from fugal_gateway import board as B
from fugal_gateway import cli
from fugal_gateway.attest import venice_e2ee as e2ee
from fugal_gateway.catalog import load_catalog
from fugal_gateway.config import ConfigError, GatewayConfig, SealedConfig
from fugal_gateway.supplier_config import read_doc
from fugal_gateway.suppliers.venice_e2ee import VeniceSupplier
from tests.app import world as W
from tests.app.test_cli import env, files  # noqa: F401  (fixtures)
from tests.attest.test_saygm import Blocks
from tests.attest.test_venice_e2ee import KIMI, doc_of, raw_attestation
from tests.deploy.test_saygm_supply import write_key

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = "moonshotai/kimi-k3.1-pro"
ROUTE = f"venice:{PRODUCT}"


def prod_files(tmp_path) -> tuple[str, str, str]:
    """(catalogue, suppliers file, secrets dir): production's, with Venice's Kimi K3.1 Pro
    route sent to the E2EE model instead (a test change only), and without production's own
    E2EE products (since 15b; tests/app/test_e2ee_products.py), so Kimi's is the one e2ee-*
    model here."""
    cat = json.loads((ROOT / "deploy" / "catalog.production.json").read_text())
    e2ee_products = {p["id"] for p in cat["products"] if p.get("e2ee")}
    cat["products"] = [p for p in cat["products"] if p["id"] not in e2ee_products]
    cat["routes"] = [r for r in cat["routes"] if r["product_id"] not in e2ee_products]
    for r in cat["routes"]:
        if r["route_id"] == ROUTE:
            r["upstream_model"] = KIMI
    cpath = tmp_path / "catalog.json"
    cpath.write_text(json.dumps(cat))
    secrets = tmp_path / "secrets"
    for sid in ("venice", "saygm"):
        write_key(secrets, sid)
    sup = json.loads((ROOT / "deploy" / "suppliers.production.json").read_text())
    sup["secrets_dir"] = str(secrets)
    spath = tmp_path / "suppliers.json"
    spath.write_text(json.dumps(sup))
    return str(cpath), str(spath), str(secrets)


def status(tmp_path, age_s: int | None) -> str:
    path = str(tmp_path / "venice-e2ee.json")
    models = {}
    if age_s is not None:
        v = e2ee.verify_attestation(
            raw_attestation(KIMI), bytes.fromhex(doc_of(KIMI)["nonce"]), KIMI, Blocks(), None
        )
        models[KIMI] = e2ee.next_entry(None, v, int(time.time()) - age_s)
    e2ee.write_status(
        path, {"version": 1, "supplier_id": "venice", "host": "api.venice.ai", "models": models}
    )
    return path


def build(tmp_path, path: str, **kw):
    cpath, spath, secrets = prod_files(tmp_path)
    doc = read_doc(spath, secrets_dir=secrets)
    return cli.build_suppliers(
        load_catalog(cpath),
        list(doc.entries),
        doc.secrets_dir,
        openrouter_key_env="K",
        venice_e2ee_status_path=path,
        **kw,
    )


def venice_route(suppliers):
    return next((r for r in suppliers["venice"].routes() if r.route_id == ROUTE), None)


@pytest.mark.parametrize("age,offered", [(0, True), (899, True), (1200, False), (None, False)])
def test_the_e2ee_route_is_offered_only_while_its_attestation_is_fresh(tmp_path, age, offered):
    s = build(tmp_path, status(tmp_path, age))
    assert isinstance(s["venice"], VeniceSupplier)
    r = venice_route(s)
    if offered:
        assert r is not None and r.attested and r.attested_by == "venice-e2ee"
        assert r.upstream_model == KIMI
    else:
        assert r is None
    # Venice's plain routes are untouched either way.
    plain = [x for x in s["venice"].routes() if not x.upstream_model.startswith("e2ee-")]
    assert plain and not any(x.attested for x in plain)


def test_without_a_status_file_the_route_is_never_offered(tmp_path, caplog):
    s = build(tmp_path, "")
    assert venice_route(s) is None
    assert "FUGAL_GATEWAY_VENICE_E2EE_STATUS" in caplog.text


def test_the_sealed_gateway_refuses_to_start_without_the_status_file(tmp_path):
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_VENICE_E2EE_STATUS"):
        build(tmp_path, "", e2ee_status_required=True)


def test_e2ee_is_required_in_the_sealed_gateway_even_when_attestation_is_advisory(
    env,  # noqa: F811  (test_cli's fixture)
    monkeypatch,
):
    env = {**env, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY": "1"}
    seen = {}

    class Stop(Exception):
        pass

    def capture(*args, **kwargs):
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(cli, "check_baked", lambda *a, **k: None)
    monkeypatch.setattr(cli, "build_suppliers", capture)
    with pytest.raises(Stop):
        cli.build_gateway(
            GatewayConfig.from_env(env), env, picker=W.PricedPicker(always=W.ENTRY),
            baked_list=object(),
        )  # fmt: skip
    assert seen["attestation_fail_closed"] is False and seen["e2ee_status_required"] is True


# --------------------------------------------------------------- the feed and the switch


def row(maker: str, pid: str, *flags: bool, e2ee_product: bool = True, paused=None) -> dict:
    return {
        "id": f"{maker}/{pid}",
        "maker": maker,
        "e2ee": e2ee_product,
        "paused": paused,
        "suppliers": [{"id": f"s{i}", "e2ee": f} for i, f in enumerate(flags)],
    }


def test_the_switch_is_on_while_an_e2ee_product_is_on_sale_and_attested():
    """Since the third 2026-12-15 change: E2EE is sold as its own products (row ``e2ee``);
    ``on`` while one of them is on sale with every supplier it lists e2ee (attested now)."""
    plain = row("deepseek", "a", False, e2ee_product=False)  # a base model: never counts
    on = [plain, row("deepseek", "a:e2ee", True), row("qwen", "b:e2ee", True, True)]
    s = B.e2ee_open_models(on)
    assert s["on"] is True and s["models"] == ["deepseek/a:e2ee", "qwen/b:e2ee"]
    assert s["paused"] == [] and s["off"] == []
    assert s["makers"]["deepseek"] == {"on": True, "models": 1, "e2ee_models": 1}
    assert s["makers"]["z-ai"] == {"on": False, "models": 0, "e2ee_models": 0}
    assert s["max_attestation_age_s"] == e2ee.DEFAULT_MAX_AGE_S
    # No supplier now (attestation older than 15 minutes, or an outage): off, and listed.
    stale = [plain, row("z-ai", "g:e2ee")]
    s = B.e2ee_open_models(stale)
    assert s["on"] is False and s["off"] == ["z-ai/g:e2ee"] and s["models"] == []
    # Paused by the daily subsidy allowance: listed apart.
    paused = [row("qwen", "c:e2ee", paused={"reason": "daily_subsidy_allowance_used"})]
    s = B.e2ee_open_models(paused)
    assert s["on"] is False and s["paused"] == ["qwen/c:e2ee"]
    # One product on sale is enough, whatever the others do.
    assert B.e2ee_open_models(on + stale + paused)["on"] is True
    # A supplier that is not e2ee never makes it on (the loader forbids it; checked anyway).
    assert B.e2ee_open_models([row("qwen", "d:e2ee", True, False)])["on"] is False
    # Nothing E2EE in the feed: off.
    assert B.e2ee_open_models([plain])["on"] is False


async def test_the_feed_marks_the_e2ee_supplier_and_flips_the_switch(tmp_path):
    from tests.app.test_price_feed import feed, gw_for

    s = build(tmp_path, status(tmp_path, 0))
    gw = gw_for(cheap_miner_down=False)
    lines = []
    for sid in ("venice", "saygm"):
        lines += [r for r in s[sid].routes() if r.product_id == PRODUCT]
    assert {r.supplier_id for r in lines} == {"venice", "saygm"}
    venice = next(r for r in lines if r.supplier_id == "venice")
    # The board line of an E2EE route, and the feed entry built from it.
    board = B.ProductBoard(PRODUCT, "model", None, None)
    board.routes = [
        B.RouteLine(
            route_id=r.route_id, supplier_id=r.supplier_id, supplier_class=r.cls.value,
            kind="named", tier_needed="all", cost_source=r.cost_source.value,
            supplier_in="1", supplier_out="1", buyer_in="1", buyer_out="1",
            order_amount="2", eligible_all="yes", saturated=False, zdr=r.zdr,
            attested=r.attested,
            e2ee=r.attested and r.attested_by in B.E2EE_ATTESTATIONS,
            buyer_in_pico=1, buyer_out_pico=1, label=r.supplier_id,
        )
        for r in lines
    ]  # fmt: skip
    board.order_all = [venice.route_id]
    entries = B.feed_suppliers(board)
    assert entries == [
        {
            "id": "venice",
            "label": "venice",
            "price": entries[0]["price"],
            "price_max": entries[0]["price"],
            "price_basis": None,  # the line was built without a basis (not by build_board)
            "price_measured": None,
            "estimated": False,
            "price_checked_at": None,
            "sealed": True,
            "keeps_nothing": True,
            "e2ee": True,
            "zero_retention": False,  # the line was built without it
        }
    ]
    # SayGM as a failover for the same model: the switch goes off.
    board.order_all = [venice.route_id, next(r.route_id for r in lines if r is not venice)]
    m = {"id": PRODUCT, "maker": "moonshotai", "e2ee": True,
         "suppliers": B.feed_suppliers(board)}  # fmt: skip
    assert [e["e2ee"] for e in m["suppliers"]] == [True, False]
    assert B.e2ee_open_models([m])["on"] is False
    # The feed itself always carries the switch (off for the test world's catalogue).
    _, body, _ = await feed(gw)
    assert body["e2ee"]["open_models"]["on"] is False


# --------------------------------------------------------------- the control job


async def test_the_control_job_attests_every_e2ee_model_the_catalogue_routes(tmp_path, monkeypatch):
    cpath, spath, secrets = prod_files(tmp_path)
    path = str(tmp_path / "venice-e2ee.json")
    cfg = GatewayConfig.from_env(
        {
            "FUGAL_GATEWAY_CATALOG": cpath,
            "FUGAL_GATEWAY_SUPPLIERS": spath,
            "FUGAL_GATEWAY_SECRETS_DIR": secrets,
            "FUGAL_GATEWAY_VENICE_E2EE_STATUS": path,
        }
    )
    scfg = SealedConfig.from_env({"FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S": "300"})
    assert cli.venice_e2ee_attest_job(cfg, SealedConfig()) is None
    nonce = bytes.fromhex(doc_of(KIMI)["nonce"])
    monkeypatch.setattr(e2ee.secrets, "token_bytes", lambda n: nonce)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=raw_attestation(KIMI))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        job = cli.venice_e2ee_attest_job(
            cfg, scfg, blocks=Blocks(), pccs_url="https://pccs.test", client=client
        )
        assert job.name == "venice-e2ee-attest" and job.interval_s == 300 and job.run_at_start
        await job.run()
    finally:
        await client.aclose()
    assert [r.url.params["model"] for r in seen] == [KIMI]
    assert seen[0].url.host == "api.venice.ai"
    assert seen[0].headers["authorization"] == "Bearer sk-test-not-a-real-key"
    doc = e2ee.read_status(path)
    assert doc["models"][KIMI]["verified_at"] and doc["models"][KIMI]["tee_provider"] == "phala"
    # The status file the serving side reads turns the route on.
    assert venice_route(build(tmp_path, path)) is not None


def test_the_control_job_needs_its_status_file(tmp_path):
    cpath, spath, secrets = prod_files(tmp_path)
    cfg = GatewayConfig.from_env({"FUGAL_GATEWAY_CATALOG": cpath, "FUGAL_GATEWAY_SUPPLIERS": spath})
    scfg = SealedConfig.from_env({"FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S": "300"})
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_VENICE_E2EE_STATUS"):
        cli.venice_e2ee_attest_job(cfg, scfg, blocks=Blocks(), pccs_url="https://pccs.test")
