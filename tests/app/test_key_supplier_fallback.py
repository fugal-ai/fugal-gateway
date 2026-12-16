"""Fallback and the API key's supplier list compose (docs/CONTRACTS.md 3 and 3b, launch gate
11): every route a request may fall back to was chosen under its key's list, so a fallback
never reaches a supplier the key does not allow, and never another model.

The world (tests/app/world.py: OpenRouter and the ``cheaper`` reseller for ``W.MODEL``) plus
three gateway-side suppliers for ``W.MODEL``, cheapest first: ``supa`` (a marketplace, the
cheapest of all), ``supb`` (a host), ``supc`` (a host, the dearest of the three; still below
OpenRouter's list estimate). Nothing reaches a network."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway.auth import Authenticator
from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

from . import world as W

NAMED = W.chat(model=W.MODEL)
FAST = {"max_retries": 0, "backoff_s": 0.0}
CAPS = frozenset({"stream", "tools"})
KEY = "sk-fugal-CANARY-API-KEY-FALLBACK-777"


def _supplier(sid, cls, price, upstream):
    s = OpenAICompatSupplier(
        supplier_id=sid,
        cls=cls,
        base_url=f"https://{sid.lower()}.test/v1",
        key_env="CHEAPER_API_KEY",
        routes=[RouteSpec(product_id=W.MODEL, upstream_model="gpt-6.1-sol", price=price)],
        transport=upstream.transport(),
        **FAST,
    )
    s._routes = tuple(dataclasses.replace(r, caps=CAPS) for r in s._routes)  # tests only
    return s


@pytest.fixture
async def world(tmp_path):
    ups = {sid: W.answering(cost_text=None) for sid in ("supa", "supb", "supc")}
    more = {
        "supa": _supplier(
            "supa",
            SupplierClass.MARKETPLACE,
            make_price_row("cost/supa/v1", 100_000, 800_000),
            ups["supa"],
        ),
        "supb": _supplier(
            "supb",
            SupplierClass.HOST,
            make_price_row("cost/supb/v1", 200_000, 1_600_000),
            ups["supb"],
        ),
        "supc": _supplier(
            "supc",
            SupplierClass.HOST,
            make_price_row("cost/supc/v1", 500_000, 4_000_000),
            ups["supc"],
        ),
    }
    w = W.build_world(tmp_path, more_suppliers=more, reseller_off=False)
    w.gw.authenticator = Authenticator(w.http, w.sb.config(), key_settings=True, key_suppliers=True)
    w.paid(W.KEY_USER)
    w.ups = ups
    yield w
    await w.aclose()


def calls(w) -> dict[str, int]:
    return {
        **{sid: u.calls for sid, u in w.ups.items()},
        "cheaper": w.cheaper.calls,
        "openrouter": w.openrouter.calls,
    }


async def post(w, allowed):
    w.sb.keys.clear()
    w.sb.add_api_key(KEY, W.KEY_USER, allowed_suppliers=allowed)
    w.gw.authenticator = Authenticator(  # a fresh cache: the new list is read now
        w.http, w.sb.config(), key_settings=True, key_suppliers=True
    )
    return await w.post("/v1/chat/completions", NAMED, {"authorization": "Bearer " + KEY})


def served_by(r) -> str:
    assert r.status_code == 200, r.text
    return r.json()["fugal"]["supplier"]


async def test_each_list_starts_at_its_cheapest_allowed_supplier(world):
    assert served_by(await post(world, None)) == "supa"
    assert served_by(await post(world, ["supc", "supb"])) == "supb"
    assert served_by(await post(world, ["supc"])) == "supc"
    assert served_by(await post(world, ["openrouter", "supc"])) == "supc"
    assert calls(world) == {
        "supa": 1,
        "supb": 1,
        "supc": 2,
        "cheaper": 0,
        "openrouter": 0,
    }


async def test_a_failure_falls_back_to_the_next_allowed_supplier_only(world):
    """supb fails before any byte: the next ALLOWED supplier serves (supc), never the
    cheaper supa or the reseller the key leaves out."""
    world.ups["supb"].statuses = [503] * 3
    assert served_by(await post(world, ["supb", "supc"])) == "supc"
    c = calls(world)
    assert c["supb"] >= 1 and c["supc"] == 1
    assert c["supa"] == c["cheaper"] == c["openrouter"] == 0


async def test_a_marketplace_refusal_falls_back_within_the_list(world):
    """supa's 400 is the route's (a marketplace: one fallback); the fallback is the next
    allowed supplier, supc, never supb which the key leaves out."""
    world.ups["supa"].statuses = [400]
    assert served_by(await post(world, ["supa", "supc"])) == "supc"
    c = calls(world)
    assert (c["supa"], c["supc"]) == (1, 1)
    assert c["supb"] == c["cheaper"] == c["openrouter"] == 0


async def test_every_allowed_supplier_failing_is_a_503_and_nothing_else_is_tried(world):
    world.ups["supb"].statuses = [503] * 3
    world.ups["supc"].statuses = [503] * 3
    r = await post(world, ["supb", "supc"])
    assert r.status_code in (502, 503), r.text
    c = calls(world)
    assert c["supb"] + c["supc"] >= 1
    assert c["supa"] == c["cheaper"] == c["openrouter"] == 0
