"""One dead model must not hold back all of a miner's offers (production, 2026-12-21).

A miner offered 27 SayGM models. The provider check asked for the cheapest one,
``anthropic/claude-haiku-5.5`` (upstream ``claude-haiku-5-5``), which SayGM no longer
serves: it answered 503, the provider check failed forever, and all 27 offers were held
back until the stale offers were withdrawn by hand.

Now: after a failure about the MODEL (``probes.MODEL_FAULTS``), the next provider check
asks the next-cheapest offered model; a model the price refresh found missing from the
supplier's own list is not asked at all while another is offered. One request per check
either way, and a provider still has to pass real requests. Fake relay and upstream only.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib

import httpx

from fugal_gateway import pricefeed
from fugal_gateway.catalog import load_catalog
from fugal_gateway.registry.offers import OfferReason, upstream_model_for
from fugal_gateway.registry.probes import (
    MODEL_FAULTS,
    P_OUT_OF_CREDIT,
    P_PROVIDER_KEY,
    is_model_fault,
)
from tests.fakes.relay import FakeRelay

from .conftest import build_world

# The pinned catalogue 19a (27 SayGM routes, the production menu of the incident), never
# the live one: catalogue steps change the live file.
PRODUCTION = (
    pathlib.Path(__file__).parents[2]
    / "tests"
    / "fixtures"
    / "deploy"
    / "catalog.production-2026-12-19a.json"
)
DEAD = "anthropic/claude-haiku-5.5"
DEAD_UPSTREAM = "claude-haiku-5-5"
KEY = "sk-test-not-a-real-key-saygm"


def _saygm_world(tmp_path, *, restore=3, fail=3):
    """A world on the production catalog whose relay holds one SayGM key, with the
    production thresholds (3 passes to be healthy, 3 failures to be suspended)."""
    world = build_world(tmp_path)
    catalog = load_catalog(PRODUCTION)
    world.catalog = catalog
    world.registry.catalog = catalog
    world.registry.prober.config = dataclasses.replace(
        world.registry.prober.config, restore_threshold=restore, fail_threshold=fail
    )
    relay = FakeRelay(hotkey=world.miner.address, api_keys={"saygm": [KEY]})
    world.relay = relay
    world.net.relays.clear()
    world.net.add(relay)
    return world


def _saygm_products(world) -> list[str]:
    """Every product with a SayGM route, cheapest first (the order the check uses)."""
    rows = []
    for r in world.catalog.routes:
        if r.supplier_id != "saygm":
            continue
        p = world.catalog.product(r.product_id)
        rows.append((p.retail.out_pico, p.retail.in_pico, p.id))
    return [pid for *_x, pid in sorted(rows)]


def _upstream(world, product: str) -> str:
    return upstream_model_for(world.catalog, "saygm", product, {})


def _refuse(world, status: int, body: dict, models: set[str] | None):
    """The fake SayGM answers ``status``/``body`` for ``models`` (None: every model)."""
    up = world.relay.upstreams["saygm"]
    real = up.handler

    async def handler(request):
        sent = json.loads(request.content or b"{}").get("model")
        if models is None or sent in models:
            up.requests.append(request)
            return httpx.Response(status, json=body)
        return await real(request)

    up.handler = handler


def _posts(world) -> list[str]:
    """The model of every paid request that reached the fake SayGM, in order."""
    out = []
    for r in world.relay.upstreams["saygm"].requests:
        method = getattr(r, "method", None)
        if method != "POST":
            continue
        body = r.json if hasattr(r, "json") and not callable(r.json) else json.loads(r.content)
        out.append(body["model"])
    return out


async def _offer_all(world, products):
    assert (await world.register()).status_code == 200
    for pid in products:
        resp = await world.offer(1000, provider="saygm", model=pid)
        assert resp.status_code == 200, (pid, resp.text)


def _provider(world) -> dict:
    return world.worker()["providers"][0]


def _offers(world) -> dict[str, dict]:
    return {o["model"]: o for o in world.status()["offers"]}


SAYGM_503 = {"error": {"message": "model temporarily unavailable"}}


async def test_the_production_case_27_offers_cheapest_dead(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)
    assert len(products) == 27 and products[0] == DEAD  # the production menu and order
    _refuse(world, 503, SAYGM_503, {DEAD_UPSTREAM})
    await _offer_all(world, products)
    second = _upstream(world, products[1])

    await world.probes(1)  # the cheapest is asked first, as before; it fails (503)
    assert _posts(world) == [DEAD_UPSTREAM]
    assert _provider(world)["check_model"] == DEAD_UPSTREAM
    assert _provider(world)["state"] == "http_503"

    await world.probes(1)  # the next check asks the next-cheapest model, which answers
    assert _posts(world) == [DEAD_UPSTREAM, second]
    assert _provider(world)["check_model"] == second
    await world.probes(1)
    # One paid request per provider check, rotation or not.
    assert _posts(world) == [DEAD_UPSTREAM, second, second]
    assert all(not o["eligible"] for o in _offers(world).values())  # 2 of 3 passes

    await world.probes(1)  # the third pass in a row: the provider is healthy
    assert _provider(world)["state"] == "healthy"
    # Now each offered model is checked on its own (unchanged rule); 3 passes each.
    await world.probes(2)
    offers = _offers(world)
    eligible = sorted(m for m, o in offers.items() if o["eligible"])
    assert eligible == sorted(p for p in products if p != DEAD)  # the other 26
    dead = offers[DEAD]
    assert dead["eligible"] is False
    assert dead["reason"] == OfferReason.MODEL_CHECK_FAILING.value
    assert dead["detail"] == "http_503"
    assert DEAD_UPSTREAM in dead["hint"] and "withdraw" in dead["hint"]


async def test_a_rejected_provider_key_does_not_rotate(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:3]
    _refuse(world, 401, {"error": {"message": "invalid api key"}}, None)
    await _offer_all(world, products)
    await world.probes(4)
    assert _posts(world) == [DEAD_UPSTREAM] * 4
    assert _provider(world)["state"] != "healthy"
    assert world.store.providers(world.worker()["worker_id"])[0].cap_reason == P_PROVIDER_KEY


async def test_out_of_credit_does_not_rotate(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:3]
    _refuse(world, 402, {"error": {"message": "insufficient balance"}}, None)
    await _offer_all(world, products)
    await world.probes(4)
    assert _posts(world) == [DEAD_UPSTREAM] * 4
    assert world.store.providers(world.worker()["worker_id"])[0].cap_reason == P_OUT_OF_CREDIT


async def test_every_model_dead_keeps_the_provider_failing(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:3]
    ups = [_upstream(world, p) for p in products]
    _refuse(world, 503, SAYGM_503, None)
    await _offer_all(world, products)
    await world.probes(6)
    posts = _posts(world)
    assert len(posts) == 6  # one request per check, never more
    # Each model tried once, then (all failing for the model) back to the cheapest.
    assert posts[:3] == ups and posts[3] == ups[0]
    assert _provider(world)["state"] != "healthy"
    assert all(not o["eligible"] for o in _offers(world).values())


async def test_a_model_the_price_source_no_longer_lists_is_not_asked(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:3]
    state = tmp_path / "prices.json"
    doc = {
        "schema": pricefeed.SCHEMA_ID,
        "routes": {f"saygm:{DEAD}": {"source_error": pricefeed.SOURCE_UNLISTED}},
        "problems": [],
    }
    state.write_text(json.dumps(doc))
    world.registry.prices_path = str(state)
    await _offer_all(world, products)
    await world.probes(1)
    assert _posts(world) == [_upstream(world, products[1])]


async def test_every_model_unlisted_keeps_todays_order(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:2]
    state = tmp_path / "prices.json"
    doc = {
        "schema": pricefeed.SCHEMA_ID,
        "routes": {f"saygm:{p}": {"source_error": pricefeed.SOURCE_UNLISTED} for p in products},
        "problems": [],
    }
    state.write_text(json.dumps(doc))
    world.registry.prices_path = str(state)
    await _offer_all(world, products)
    await world.probes(1)
    assert _posts(world) == [DEAD_UPSTREAM]


async def test_an_unreadable_price_state_keeps_todays_order(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:2]
    state = tmp_path / "prices.json"
    state.write_text("not json")
    world.registry.prices_path = str(state)
    await _offer_all(world, products)
    await world.probes(1)
    assert _posts(world) == [DEAD_UPSTREAM]


def test_what_counts_as_a_fault_of_the_model():
    for reason in (
        "http_503",
        "http_404",
        "http_502",
        "model_not_listed",
        "model_not_available_to_account",
    ):
        assert is_model_fault(reason)
    for reason in (
        "provider_key_rejected",
        "provider_out_of_credit",
        "node_key_rejected",
        "unreachable",
        "timeout",
        "tls_key_mismatch",
        "provider_logging_enabled",
        "provider_logging_unknown",
        "checking_provider_logging",
        "saturated",
        "slot_mismatch",
        "provider_missing",
        "usage_not_reported",
        "bad_response",
        "probe_error",
        "http_401",
        "http_403",
        "",
    ):
        assert not is_model_fault(reason), reason
    assert "provider_key_rejected" not in MODEL_FAULTS


# ---- review 2026-12-21: an outage, then one model really dead; a healthy model dies -----


def _timed_world(tmp_path):
    """The production probe timings: checks every 10 min while proving, every hour when
    healthy, each model's own check every 6 h once settled; 3 passes / 3 failures."""
    world = _saygm_world(tmp_path)
    world.registry.prober.config = dataclasses.replace(
        world.registry.prober.config,
        health_interval_s=60,
        proving_interval_s=600,
        capability_interval_s=3600,
        model_interval_s=21600,
    )
    return world


async def _run(world, seconds, step=120, on_tick=None):
    for _ in range(seconds // step):
        world.clock.advance(step)
        await world.registry.tick(world.clock.t)
        if on_tick is not None:
            on_tick()


async def _five_healthy(world):
    products = _saygm_products(world)[:5]
    await _offer_all(world, products)
    await _run(world, 40 * 600, step=600)
    assert all(o["eligible"] for o in _offers(world).values())
    return products


def _switchable_503(world, dead_upstream):
    up = world.relay.upstreams["saygm"]
    real = up.handler
    mode = {"all": True}

    async def handler(request):
        sent = json.loads(request.content or b"{}").get("model")
        if mode["all"] or sent == dead_upstream:
            up.requests.append(request)
            return httpx.Response(503, json=SAYGM_503)
        return await real(request)

    up.handler = handler
    return mode


async def test_after_an_outage_the_provider_finds_the_models_that_answer(tmp_path):
    """The reviewer's case: 8 hours of 503 on every model, then only the cheapest stays
    dead. Before the fix the check asked the cheapest for ever (provider failing, nothing
    eligible, 144 paid requests a day to the dead model)."""
    world = _timed_world(tmp_path)
    products = await _five_healthy(world)
    mode = _switchable_503(world, DEAD_UPSTREAM)
    await _run(world, 8 * 3600)
    assert _provider(world)["state"] == "http_503"
    assert not any(o["eligible"] for o in _offers(world).values())
    mode["all"] = False
    start, n0 = world.clock.t, len(_posts(world))
    seen: dict[str, int] = {}

    def note():
        mins = (world.clock.t - start) // 60
        if _provider(world)["state"] == "healthy":
            seen.setdefault("healthy", mins)
        live = [o for m, o in _offers(world).items() if m != DEAD]
        if all(o["eligible"] for o in live):
            seen.setdefault("live", mins)

    await _run(world, 24 * 3600, on_tick=note)
    # Healthy after three passing checks 10 minutes apart (a dead pick may cost one more),
    # every live model eligible after its own three passes once the provider is healthy.
    assert seen["healthy"] <= 40, seen
    assert seen["live"] <= seen["healthy"] + 30, seen
    offers = _offers(world)
    assert offers[DEAD]["eligible"] is False and offers[DEAD]["detail"] == "http_503"
    posts = _posts(world)[n0:]
    assert posts.count(DEAD_UPSTREAM) <= 8  # settled: its own check every 6 hours
    assert len(set(products)) == 5


async def test_after_an_outage_with_every_model_dead_the_provider_never_passes(tmp_path):
    world = _timed_world(tmp_path)
    await _five_healthy(world)
    _switchable_503(world, DEAD_UPSTREAM)  # mode stays "all"
    n0 = len(_posts(world))
    await _run(world, 24 * 3600)
    assert _provider(world)["state"] != "healthy"
    assert not any(o["eligible"] for o in _offers(world).values())
    posts = _posts(world)[n0:]
    # One request per provider check (every 10 minutes once it is failing), round robin.
    assert len(posts) <= 24 * 6 + 3
    assert len(set(posts)) == 5


async def test_a_healthy_model_that_dies_goes_out_no_later_than_before(tmp_path):
    """Before the fix a settled model that died was checked every 6 hours and needed 3
    failures: its offer stayed eligible about 13 hours (about 3 on main, where the
    provider check, asking the cheapest each hour, failed the whole provider instead).
    Now: out within about 80 minutes, and every other offer stays eligible."""
    world = _timed_world(tmp_path)
    await _five_healthy(world)
    _switchable_503(world, DEAD_UPSTREAM)["all"] = False
    start, n0 = world.clock.t, len(_posts(world))
    out_at: list[int] = []

    def note():
        offers = _offers(world)
        assert all(o["eligible"] for m, o in offers.items() if m != DEAD)
        if not offers[DEAD]["eligible"] and not out_at:
            out_at.append((world.clock.t - start) // 60)

    await _run(world, 24 * 3600, on_tick=note)
    assert out_at and out_at[0] <= 180  # main: about 180 minutes
    assert _provider(world)["state"] == "healthy"
    # About 2 more requests than a settled schedule: failures 2 and 3 ten minutes apart.
    assert _posts(world)[n0:].count(DEAD_UPSTREAM) <= 8


async def test_every_model_failing_the_same_way_says_the_provider_looks_down(tmp_path):
    """Review A3: a plain 503 on every model is the provider or the relay, not the models.
    The miner is not told to withdraw models that are fine."""
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:4]
    _refuse(world, 503, SAYGM_503, None)
    await _offer_all(world, products)
    await world.probes(5)  # round robin: four different models, each failing with 503
    for o in _offers(world).values():
        assert o["reason"] == OfferReason.PROVIDER_CHECK_FAILING.value
        assert "looks down" in o["hint"] and "withdraw this offer" not in o["hint"]


async def test_one_model_failing_while_others_pass_is_not_called_an_outage(tmp_path):
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:4]
    _refuse(world, 503, SAYGM_503, {DEAD_UPSTREAM})
    await _offer_all(world, products)
    await world.probes(8)
    offers = _offers(world)
    assert all(offers[p]["eligible"] for p in products[1:])
    assert "withdraw" in offers[DEAD]["hint"] and "looks down" not in offers[DEAD]["hint"]


async def test_a_withdrawn_offers_old_row_does_not_hide_the_outage_hint(tmp_path):
    """Review round 2: the hint reads only rows of products still offered."""
    world = _saygm_world(tmp_path)
    products = _saygm_products(world)[:4]
    await _offer_all(world, products)
    await world.probes(6)
    assert all(o["eligible"] for o in _offers(world).values())
    gone = products[-1]
    assert (await world.withdraw(provider="saygm", model=gone)).status_code == 200
    _refuse(world, 503, SAYGM_503, None)
    await world.probes(60)  # healthy checks run every 100 s here: enough to fail it
    offers = _offers(world)
    for pid in products[:-1]:
        o = offers[pid]
        assert not o["eligible"] and "looks down" in o["hint"], (pid, o["hint"])
        assert "nothing needs withdrawing" not in o["hint"].lower()
