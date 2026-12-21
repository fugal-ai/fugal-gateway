"""The price refresh (control) and the price book (serve): no flapping, big moves held,
never above list, every change logged, and a call keeps the price it was priced at."""

from __future__ import annotations

import json
import logging
from decimal import Decimal

import httpx
import pytest

from fugal_gateway.catalog import make_price_row, parse_catalog, price_row_to_json
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import CostSource, SupplierClass
from fugal_gateway.pricefeed import (
    PriceBook,
    PriceRefresher,
    PriceSourceError,
    check_source,
    parse_source,
    targets_for,
    to_pico,
)
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec

SRC = {
    "url": "https://prices.example/v1/models",
    "auth": "none",
    "list": "data",
    "id": "id",
    "input": "pricing.prompt",
    "output": "pricing.completion",
    "unit": "usd_per_million",
}
RETAIL = make_price_row("retail/t/glm", 2_000_000, 6_000_000)
CATALOG_ROW = make_price_row("cost/chutes/glm/v1", 800_000, 2_500_000)


def catalog():
    return parse_catalog(catalog_doc())


def catalog_doc():
    return {
        "schema": "fugal.gateway.catalog/1",
        "version": "t",
        "products": [
            {"id": "fugal/auto", "kind": "auto"},
            {
                "id": "z/glm",
                "kind": "model",
                "retail": price_row_to_json(RETAIL),
                "tools_allowance_tokens": 0,
            },
        ],
        "routes": [
            {
                "route_id": "chutes:z/glm",
                "supplier_id": "chutes",
                "class": "host",
                "product_id": "z/glm",
                "upstream_model": "zai-org/GLM",
                "cost_source": "priced",
                "price": price_row_to_json(CATALOG_ROW),
            }
        ],
    }


ENTRIES = [{"supplier_id": "chutes", "class": "host", "price_source": SRC}]


class Source:
    """A fake price endpoint: answers the current prices (USD per million) as JSON text."""

    def __init__(self, prompt="0.80", completion="2.50", cached=None):
        self.prompt, self.completion, self.cached = prompt, completion, cached
        self.status = 200
        self.calls = 0

    def transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            assert "authorization" not in request.headers  # auth: none
            body = json.dumps(
                {
                    "data": [
                        {"id": "zai-org/GLM", "pricing": {"prompt": "P", "completion": "C"}},
                        {"id": "other", "pricing": {"prompt": 1, "completion": 1}},
                    ]
                }
            )
            # The prices go in as raw JSON numbers, exactly as written.
            body = body.replace('"P"', self.prompt).replace('"C"', self.completion)
            if self.cached is not None:
                body = body.replace(
                    '"completion": ' + self.completion,
                    '"completion": ' + self.completion + ', "cache_read": ' + self.cached,
                    1,
                )
            return httpx.Response(self.status, content=body.encode())

        return httpx.MockTransport(handler)


class Clock:
    def __init__(self):
        self.t = 1_764_300_000.0

    def __call__(self):
        return self.t


def refresher(tmp_path, src: Source, clock=None, max_step=2):
    http = httpx.AsyncClient(transport=src.transport())
    return PriceRefresher(
        targets_for(catalog(), ENTRIES),
        str(tmp_path / "prices.json"),
        http,
        max_step=max_step,
        now=clock or Clock(),
    )


def test_units_are_exact_decimals_rounded_up():
    assert to_pico(Decimal("0.80"), "usd_per_million") == 800_000
    assert to_pico("0.0000008", "usd_per_token") == 800_000
    assert to_pico(Decimal("0.0000000000001"), "usd_per_token") == 1  # rounds up
    assert to_pico(77, "nano_usd_per_token") == 77_000
    assert to_pico(200, "cents_per_100m") == 20_000  # $2 per 100M tokens
    assert to_pico(-1, "usd_per_million") is None and to_pico(True, "usd_per_million") is None
    rows = parse_source(b'{"data":[{"id":"m","pricing":{"prompt":0.1,"completion":"0.4"}}]}', SRC)
    assert rows == {"m": (100_000, 400_000, None)}


def test_a_bad_source_is_refused_before_it_is_used():
    with pytest.raises(PriceSourceError):
        check_source({**SRC, "url": "http://plain"})
    with pytest.raises(PriceSourceError):
        check_source({**SRC, "unit": "usd_per_kilotoken"})
    with pytest.raises(PriceSourceError):
        check_source({**SRC, "extra": 1})


async def test_a_new_price_is_applied_only_after_it_held_for_one_full_refresh(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    src = Source("0.70", "2.20")
    r = refresher(tmp_path, src)
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"] is None and entry["pending"]["in_pico"] == 700_000
    # It flaps back before the next pass: nothing applied, nothing pending.
    src.prompt, src.completion = "0.80", "2.50"
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"] is None and entry["pending"] is None
    # Two passes in a row at the new price: applied, logged with old and new.
    src.prompt, src.completion = "0.70", "2.20"
    await r.run_once()
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["in_pico"] == 700_000 and entry["applied"]["out_pico"] == 2_200_000
    assert entry["applied"]["row_id"].startswith("refresh/chutes:z/glm/")
    (change,) = entry["history"]
    assert change["old"]["in_pico"] == 800_000 and change["new"]["in_pico"] == 700_000
    assert "price refresh: route chutes:z/glm now 700000/2200000" in caplog.text
    assert doc["problems"] == []
    # The file on disk is what was returned.
    assert json.loads((tmp_path / "prices.json").read_text())["routes"] == doc["routes"]


async def test_a_move_beyond_the_factor_is_held_and_reported_not_applied(tmp_path):
    src = Source("0.30", "2.50")  # input down by more than 2x in one step
    r = refresher(tmp_path, src)
    for _ in range(3):
        doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"] is None and entry["pending"] is None
    assert "more than 2x" in entry["held"]["reason"]
    assert any("held, not applied" in p for p in doc["problems"])
    # Back within the bound: the hold clears and the normal two-pass rule applies.
    src.prompt = "0.50"
    await r.run_once()
    doc = await r.run_once()
    assert doc["routes"]["chutes:z/glm"]["applied"]["in_pico"] == 500_000
    assert doc["problems"] == []


async def test_a_price_above_list_is_held(tmp_path):
    src = Source("2.10", "5.00")  # input above the product's $2.00 list
    r = refresher(tmp_path, src, max_step=10)
    await r.run_once()
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"] is None and "above the product's list price" in entry["held"]["reason"]


async def test_a_source_that_fails_is_a_problem_and_keeps_the_last_applied_price(tmp_path):
    src = Source("0.70", "2.20")
    r = refresher(tmp_path, src)
    await r.run_once()
    await r.run_once()
    src.status = 503
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["in_pico"] == 700_000
    assert any("could not be refreshed" in p for p in doc["problems"])
    assert src.calls == 3  # one fetch per source per pass, never an inference call


async def test_the_serving_side_uses_the_applied_row_and_a_call_keeps_its_price(tmp_path, key_env):
    src = Source("0.70", "2.20")
    r = refresher(tmp_path, src)
    book = PriceBook(str(tmp_path / "prices.json"), catalog())
    sup = OpenAICompatSupplier(
        supplier_id="chutes",
        cls=SupplierClass.HOST,
        base_url="https://llm.example/v1",
        key_env=key_env,
        routes=[
            RouteSpec(
                product_id="z/glm",
                upstream_model="zai-org/GLM",
                price=CATALOG_ROW,
                route_id="chutes:z/glm",
            )
        ],
        prices=book,
    )
    (before,) = sup.routes()
    assert before.price == CATALOG_ROW  # no file yet: the catalog stands
    await r.run_once()
    await r.run_once()
    (after,) = sup.routes()
    assert after.price.in_pico == 700_000 and after.cost_source is CostSource.PRICED
    # A call selected before the refresh is costed at the row it was selected with.
    usage = Usage(input_tokens=1000, output_tokens=100)
    assert sup.cost(before, usage, None).pico == price(CATALOG_ROW, usage)
    assert sup.cost(after, usage, None).pico == price(after.price, usage)
    assert book.problems() == []


def test_the_book_never_serves_a_row_above_list(tmp_path):
    above = make_price_row("refresh/x", 3_000_000, 1_000_000)
    (tmp_path / "prices.json").write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {"chutes:z/glm": {"applied": price_row_to_json(above)}},
                "problems": ["A refreshed price for route chutes:z/glm is held, not applied."],
            }
        )
    )
    book = PriceBook(str(tmp_path / "prices.json"), catalog())
    assert book.row_for("chutes:z/glm") is None
    assert book.problems() == ["A refreshed price for route chutes:z/glm is held, not applied."]


async def test_problems_reach_the_serving_gateways_health(tmp_path):
    from fugal_gateway.handlers.info import price_problems

    class GW:
        prices = PriceBook(str(tmp_path / "prices.json"), catalog())

    src = Source("0.10", "2.50")
    r = refresher(tmp_path, src)
    await r.run_once()
    assert any("held" in p for p in price_problems(GW()))


def test_reported_costs_persistently_above_the_row_are_flagged(key_env):
    sup = OpenAICompatSupplier(
        supplier_id="saygm",
        cls=SupplierClass.MARKETPLACE,
        base_url="https://api.example/v1",
        key_env=key_env,
        routes=[RouteSpec(product_id="z/glm", price=CATALOG_ROW)],
        cost_mode="reported",
    )
    (route,) = sup.routes()
    usage = Usage(input_tokens=1_000_000, output_tokens=0)  # the row says $0.80
    for _ in range(9):
        sup.cost(route, usage, "0.95")
    assert sup.supplier_status.price_problem() is None  # fewer than 10 seen
    sup.cost(route, usage, "0.95")
    assert "reports costs above its price row" in sup.supplier_status.price_problem()
    snap = sup.supplier_status.snapshot()
    assert snap["reported_cost_above_row"] == 10 and snap["price_problem"]
    for _ in range(10):
        sup.cost(route, usage, "0.80")  # at the row (within 1%)
    assert sup.supplier_status.price_problem() is None


def test_the_control_job_is_off_by_default_and_refuses_half_a_configuration(tmp_path):
    from types import SimpleNamespace

    from fugal_gateway.config import ConfigError, GatewayConfig
    from fugal_gateway.handlers.jobs import job_factories
    from fugal_gateway.pricefeed import price_jobs

    assert price_jobs in job_factories()
    off = SimpleNamespace(config=GatewayConfig.from_env({}), http=None)
    assert price_jobs(off) == []
    half = SimpleNamespace(
        config=GatewayConfig.from_env({"FUGAL_GATEWAY_PRICE_REFRESH_S": "3600"}), http=None
    )
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_PRICES"):
        price_jobs(half)
    cat = tmp_path / "catalog.json"
    cat.write_text(json.dumps(catalog_doc()))
    sup = tmp_path / "suppliers.json"
    sup.write_text(
        json.dumps(
            {
                "suppliers": [
                    {
                        "supplier_id": "chutes",
                        "class": "host",
                        "enabled": False,
                        "base_url": "https://llm.example/v1",
                        "key_file": "chutes.key",
                        "price_source": SRC,
                    }
                ]
            }
        )
    )
    env = {
        "FUGAL_GATEWAY_PRICE_REFRESH_S": "3600",
        "FUGAL_GATEWAY_PRICES": str(tmp_path / "prices.json"),
        "FUGAL_GATEWAY_CATALOG": str(cat),
        "FUGAL_GATEWAY_SUPPLIERS": str(sup),
        "FUGAL_GATEWAY_SECRETS_DIR": str(tmp_path),
    }
    ctx = SimpleNamespace(config=GatewayConfig.from_env(env), http=None)
    (job,) = price_jobs(ctx)
    assert job.name == "price-refresh" and job.interval_s == 3600
    assert [t.route.route_id for t in ctx.prices.targets] == ["chutes:z/glm"]


async def test_a_slow_walk_down_is_held_once_its_total_passes_the_drift_bound(tmp_path):
    """Each step is under the 2x step bound, but the total from the confirmed price (the
    catalog's $0.80) may not pass 2x: $0.60, $0.45 apply; $0.38 (2.1x below) is held."""
    src = Source("0.60", "2.50")
    r = refresher(tmp_path, src)
    applied = []
    for prompt in ("0.60", "0.45", "0.38"):
        src.prompt = prompt
        await r.run_once()
        doc = await r.run_once()
        entry = doc["routes"]["chutes:z/glm"]
        applied.append(entry["applied"]["in_pico"] if entry["applied"] else None)
    assert applied == [600_000, 450_000, 450_000]
    assert "drifted more than 2x from the last confirmed price" in entry["held"]["reason"]
    assert any("held, not applied" in p for p in doc["problems"])
    # The operator confirms: the held price is applied and becomes the new baseline.
    from fugal_gateway.pricefeed import confirm

    msg = confirm(str(tmp_path / "prices.json"), "chutes:z/glm")
    assert "confirmed as the new baseline" in msg
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["in_pico"] == 380_000 and entry["held"] is None
    assert entry["baseline"]["in_pico"] == 380_000 and doc["problems"] == []


async def test_a_price_below_the_list_floor_is_never_applied(tmp_path):
    # List input is $2.00: 10% of it is $0.20. A walk to $0.15 is held at the floor, even
    # with a generous drift bound, and cannot be confirmed past it.
    src = Source("0.15", "2.50")
    r = PriceRefresher(
        targets_for(catalog(), ENTRIES),
        str(tmp_path / "prices.json"),
        httpx.AsyncClient(transport=src.transport()),
        max_step=100,
        max_drift=100,
        now=Clock(),
    )
    await r.run_once()
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert (
        entry["applied"] is None
        and "below 10% of the product's list price" in (entry["held"]["reason"])
    )
    from fugal_gateway.pricefeed import confirm

    with pytest.raises(PriceSourceError, match="list bounds"):
        confirm(str(tmp_path / "prices.json"), "chutes:z/glm")


def test_the_prices_command_shows_and_confirms(tmp_path):
    import argparse

    from fugal_gateway import cli

    state = tmp_path / "prices.json"
    state.write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {
                    "chutes:z/glm": {
                        "applied": price_row_to_json(
                            make_price_row("refresh/x", 700_000, 2_200_000)
                        ),
                        "held": None,
                    }
                },
                "problems": [],
            }
        )
    )

    class Out:
        text = ""

        def write(self, s):
            self.text += s

    out = Out()
    env = {"FUGAL_GATEWAY_PRICES": str(state)}
    args = argparse.Namespace(action="confirm", route_id="chutes:z/glm")
    assert cli.cmd_prices(args, env, out) == 0 and "new baseline" in out.text
    assert json.loads(state.read_text())["routes"]["chutes:z/glm"]["baseline"]["in_pico"] == 700_000
    out = Out()
    assert cli.cmd_prices(argparse.Namespace(action="show"), env, out) == 0
    assert '"baseline"' in out.text


SRC_CACHED = {**SRC, "cached_input": "pricing.cache_read"}


def cached_refresher(tmp_path, src):
    return PriceRefresher(
        targets_for(
            catalog(), [{"supplier_id": "chutes", "class": "host", "price_source": SRC_CACHED}]
        ),
        str(tmp_path / "prices.json"),
        httpx.AsyncClient(transport=src.transport()),
        now=Clock(),
    )


async def test_a_new_cached_rate_is_held_for_the_operator_not_applied(tmp_path):
    """The reviewer's case: the catalog row has no cached rate and the feed offers one of
    1 picodollar per token. It must not apply at once (nor after two passes)."""
    src = Source("0.80", "2.50", cached="0.000001")  # $0.000001 per million = 1 pico/token
    r = cached_refresher(tmp_path, src)
    for _ in range(3):
        doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"] is None
    assert "cached input" in entry["held"]["reason"]
    assert any("held, not applied" in p for p in doc["problems"])


async def test_a_cached_rate_is_held_below_the_floor_even_once_confirmed(tmp_path):
    from fugal_gateway.pricefeed import confirm

    src = Source("0.80", "2.50", cached="0.40")
    r = cached_refresher(tmp_path, src)
    await r.run_once()
    confirm(str(tmp_path / "prices.json"), "chutes:z/glm")  # the operator accepts $0.40
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["cached_in_pico"] == 400_000 and entry["held"] is None
    # A walk under 10% of list (the list has no cached rate: its input rate, $2.00, is the
    # reference, so the floor is $0.20): held, whatever the step.
    src.cached = "0.15"
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["cached_in_pico"] == 400_000
    assert "cached input rate is below 10%" in entry["held"]["reason"]
    # And a step of more than 2x on the cached rate alone is held too.
    src.cached = "0.90"  # 2.25x the applied $0.40
    await r.run_once()
    doc = await r.run_once()
    entry = doc["routes"]["chutes:z/glm"]
    assert entry["applied"]["cached_in_pico"] == 400_000
    assert "more than 2x" in entry["held"]["reason"]


def test_nano_dollars_per_million_tokens_is_a_unit():
    # SayGM's /v1/models: integer nano-dollars per million tokens (ndollars_per_mtok).
    assert to_pico(51_500_000, "nano_usd_per_million") == 51_500
    assert to_pico(74_160_000, "nano_usd_per_million") == 74_160
    assert to_pico(1, "nano_usd_per_million") == 1  # a thousandth of a pico rounds up


async def test_a_held_price_is_logged_once_per_new_value(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    src = Source("0.30", "2.50")  # a wild move: held, never applied automatically
    r = refresher(tmp_path, src)
    for _ in range(3):
        await r.run_once()
    held = [m for m in caplog.messages if "held at" in m]
    assert held == [
        "price refresh: route chutes:z/glm held at 300000/2500000/None pico per token, not "
        "applied: it moved by more than 2x in one step"
    ]
    src.prompt = "0.20"
    await r.run_once()
    assert len([m for m in caplog.messages if "held at" in m]) == 2


async def test_the_age_of_the_price_in_force_is_kept_and_a_failed_read_does_not_renew_it(
    tmp_path,
):
    clock = Clock()
    src = Source("0.80", "2.50")  # the catalog row itself
    r = refresher(tmp_path, src, clock=clock)
    book = PriceBook(str(tmp_path / "prices.json"), catalog())
    assert book.checked_at("chutes:z/glm") is None  # never confirmed: a hand-entered row
    await r.run_once()
    first = int(clock.t)
    assert book.checked_at("chutes:z/glm") == first
    # A new price is pending: the price in force was not confirmed by this read.
    clock.t += 600
    src.prompt = "0.70"
    await r.run_once()
    assert book.checked_at("chutes:z/glm") == first
    clock.t += 600
    await r.run_once()  # applied: confirmed now
    applied_at = int(clock.t)
    assert book.checked_at("chutes:z/glm") == applied_at
    assert book.row_for("chutes:z/glm").in_pico == 700_000
    # The source fails, then answers garbage: the last good price stands, its time ages.
    for status, body_ok in ((503, True), (200, False)):
        clock.t += 600
        src.status = status
        if not body_ok:
            src.prompt = '"not a number"'
        doc = await r.run_once()
        assert doc["routes"]["chutes:z/glm"]["confirmed_at"] == applied_at
        assert book.row_for("chutes:z/glm").in_pico == 700_000
        assert book.checked_at("chutes:z/glm") == applied_at
        assert doc["problems"]


def test_a_refused_row_carries_no_confirmation_time(tmp_path):
    above = make_price_row("refresh/x", 3_000_000, 1_000_000)
    (tmp_path / "prices.json").write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.prices/1",
                "routes": {
                    "chutes:z/glm": {"applied": price_row_to_json(above), "confirmed_at": 5}
                },
                "problems": [],
            }
        )
    )
    book = PriceBook(str(tmp_path / "prices.json"), catalog())
    # The catalog row stands (above list is never served), and that time was not its.
    assert book.row_for("chutes:z/glm") is None and book.checked_at("chutes:z/glm") is None


def test_a_route_the_catalog_no_longer_lists_is_never_reported_stale(tmp_path):
    """2026-12-21 (catalogue 21a removed four SayGM routes; 14b removed seven Gemini ones):
    the refresh keeps a removed route's entry in the file, untouched, so a rollback to the
    catalogue that listed it reads it back, but the serving side no longer reports it as
    unconfirmed on /health for ever. A route still listed is judged as before."""
    row = make_price_row("refresh/x", 700_000, 2_000_000)
    doc = {
        "schema": "fugal.gateway.prices/1",
        "routes": {
            "chutes:z/glm": {"applied": None, "added_at": 5},
            "saygm:z/gone": {"applied": price_row_to_json(row), "confirmed_at": 5},
        },
        "problems": [],
        "written_at": 10_000,
        "stale_after_s": 3600,
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(doc))
    book = PriceBook(str(path), catalog(), now=lambda: 10_001)
    problems = book.problems()
    assert any("chutes:z/glm has not been confirmed" in p for p in problems)
    assert not any("saygm:z/gone" in p for p in problems)
    # The file is not rewritten by reading it, and a book without a catalogue (what an
    # older reader without one would do) still judges every entry.
    assert json.loads(path.read_text()) == doc
    assert any("saygm:z/gone" in p for p in PriceBook(str(path), now=lambda: 10_001).problems())
