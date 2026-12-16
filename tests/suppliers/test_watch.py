"""The supplier watch, balances only: ok / degraded / out with hysteresis, an out supplier
leaving selection and the public price feed until it is topped up, one alert per change of
state, kept across restarts, and nothing private in the public feed."""

from __future__ import annotations

import json
import logging
import pathlib
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import Request

from fugal_gateway.contracts.types import SelectionInput, TrustTier
from fugal_gateway.handlers import info
from fugal_gateway.handlers.limits import RateLimiter
from fugal_gateway.supplier_config import SupplierConfigError, check_entry
from fugal_gateway.suppliers.status import AUTH_REFUSED, OUT_OF_CREDIT
from fugal_gateway.suppliers.watch import (
    DEGRADED,
    OK,
    OUT,
    BalanceSourceError,
    build_watch,
    check_balance_source,
    parse_balance,
)
from tests.app.test_price_board import MODEL, fixture

ROOT = pathlib.Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "watch"
SAYGM_SRC = {
    "url": "https://api.saygm.com/v1/credits",
    "balance": "balance.nano_usd",
    "unit": "nano_usd",
}
USD = 10**12
STATE_CHANGE = "supplier_watch.state_change"


def test_the_real_saygm_answer_parses_to_picodollars_rounded_down():
    raw = (FIX / "saygm_credits_2026-12-04.json").read_bytes()
    assert parse_balance(raw, SAYGM_SRC) == 1_234_567_890_000  # 1234567890 nano-USD
    # The same balance as the 9-place decimal string, as an alternative path.
    assert parse_balance(raw, {**SAYGM_SRC, "balance": "balance.usd", "unit": "usd"}) == (
        1_234_567_890_000
    )
    assert (
        parse_balance(b'{"b": 0.0000000000019}', {**SAYGM_SRC, "balance": "b", "unit": "usd"}) == 1
    )
    for bad in (b"<html>", b'{"balance": {}}', b'{"balance": {"nano_usd": "x"}}'):
        with pytest.raises(BalanceSourceError):
            parse_balance(bad, SAYGM_SRC)


def test_a_bad_balance_source_is_refused_at_load():
    for bad in (
        {**SAYGM_SRC, "url": "http://plain"},
        {**SAYGM_SRC, "unit": "cents"},
        {**SAYGM_SRC, "extra": 1},
        {"url": SAYGM_SRC["url"]},
    ):
        with pytest.raises(BalanceSourceError):
            check_balance_source(bad)
    entry = {
        "supplier_id": "saygm",
        "class": "marketplace",
        "base_url": "https://api.saygm.com/v1",
        "key_file": "saygm.key",
        "balance_source": {**SAYGM_SRC, "unit": "cents"},
    }
    with pytest.raises(SupplierConfigError, match="balance_source unit"):
        check_entry(entry)


def test_the_production_file_watches_saygms_balance():
    doc = json.loads((ROOT / "deploy" / "suppliers.production.json").read_text())
    by_id = {e["supplier_id"]: e for e in doc["suppliers"]}
    assert by_id["saygm"]["balance_source"] == SAYGM_SRC
    check_entry(by_id["saygm"])
    # No balance source where the gateway's key cannot read one (Engy needs an account
    # token; Cheaper Inference's key lacks account:read): they are only shown.
    assert "balance_source" not in by_id["engy"]
    assert "balance_source" not in by_id["cheaperinference"]


# --------------------------------------------------------------------------- the watch


class Balance:
    """A fake balance endpoint: answers ``usd`` as SayGM's shape, or a status."""

    def __init__(self, usd: str = "20"):
        self.usd = usd
        self.status = 200
        self.raise_exc: Exception | None = None
        self.raw: bytes | None = None  # a body to answer instead
        self.calls = 0
        self.auth: list[str] = []

    def transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            self.auth.append(request.headers.get("authorization", ""))
            if self.raise_exc is not None:
                raise self.raise_exc
            if self.raw is not None:
                return httpx.Response(self.status, content=self.raw)
            if self.status != 200:
                body = (FIX / "cheaperinference_balance_403_2026-12-04.json").read_bytes()
                return httpx.Response(self.status, content=body)
            nano = int(float(self.usd) * 10**9)
            body = {"object": "credit_balance", "balance": {"usd": self.usd, "nano_usd": nano}}
            return httpx.Response(200, json=body)

        return httpx.MockTransport(handler)


class Clock:
    def __init__(self):
        self.t = 1_796_400_000.0

    def __call__(self):
        return self.t


def world(monkeypatch, balance: Balance | None = None, *, cheaper_balance=True, state_path=""):
    """The price board's fixture (OpenRouter pinned, a reseller "cheaper", a maker "maker",
    two miners) with a watch over the two gateway-side suppliers; "cheaper" has a balance
    source."""
    monkeypatch.setenv("CHEAPER_API_KEY", "sk-cheaper-test")
    monkeypatch.setenv("MAKER_API_KEY", "sk-maker-test")
    catalog, selector, pricing = fixture(cheap_miner_down=False)
    suppliers = {s.supplier_id: s for s in selector._suppliers}
    entries = [{"supplier_id": "cheaper", "balance_source": SAYGM_SRC}] if cheaper_balance else []
    balance = balance or Balance()
    clock = Clock()
    http = httpx.AsyncClient(transport=balance.transport())
    watch = build_watch(
        suppliers,
        entries,
        http,
        interval_s=60.0,
        out_pico=USD // 2,
        low_pico=5 * USD,
        state_path=str(state_path) if state_path else "",
    )
    watch._clock = clock  # tests only: the injectable clock
    for s in suppliers.values():
        status = getattr(s, "supplier_status", None)
        if status is not None:
            status._clock = clock
    health = selector._health
    gw = SimpleNamespace(
        catalog=catalog,
        selector=selector.with_health(watch.view(health)),
        pricing=pricing,
        health=health,
        watch=watch,
        route_limiter=RateLimiter(1000),
        client_ip=lambda request: "203.0.113.7",
    )
    return SimpleNamespace(
        gw=gw, watch=watch, clock=clock, balance=balance, suppliers=suppliers, http=http
    )


async def tick(w, n=1):
    for _ in range(n):
        await w.watch.run_once()
        w.clock.t += 60


def state(w, sid="cheaper"):
    return w.watch._states[sid].state


async def feed(gw):
    gw.__dict__.pop("_prices_cache", None)
    req = Request({"type": "http", "method": "GET", "path": "/v1/prices", "headers": []})
    r = await info.prices(gw, req)
    assert r.status_code == 200
    return json.loads(r.body)


def labels_in_feed(body):
    m = next(x for x in body["models"] if x["id"] == MODEL)
    return [p["label"] for p in m["suppliers"]]


def selected(gw, tier=TrustTier.ALL):
    product = gw.catalog.products[MODEL]
    return [r.supplier_id for r in gw.selector.select(SelectionInput(product, None, tier))]


async def test_off_by_default_nothing_changes():
    from fugal_gateway.config import GatewayConfig

    cfg = GatewayConfig.from_env({})
    assert cfg.supplier_watch_s == 0
    assert (cfg.supplier_out_pico, cfg.supplier_low_pico) == (USD // 2, 5 * USD)
    catalog, selector, pricing = fixture(cheap_miner_down=False)
    gw = SimpleNamespace(
        catalog=catalog,
        selector=selector,
        pricing=pricing,
        route_limiter=RateLimiter(100),
        client_ip=lambda request: "203.0.113.7",
    )
    assert "suppliers" not in await feed(gw)  # no watch: the feed is as before


@pytest.mark.parametrize("bad", ["0.0001", "29.9", "inf", "nan", "-5", "x"])
def test_the_interval_is_off_or_at_least_30_finite_seconds(bad):
    from fugal_gateway.config import ConfigError, GatewayConfig

    with pytest.raises(ConfigError, match="SUPPLIER_WATCH_S"):
        GatewayConfig.from_env({"FUGAL_GATEWAY_SUPPLIER_WATCH_S": bad})
    assert GatewayConfig.from_env({"FUGAL_GATEWAY_SUPPLIER_WATCH_S": "30"}).supplier_watch_s == 30
    assert GatewayConfig.from_env({"FUGAL_GATEWAY_SUPPLIER_WATCH_S": "0"}).supplier_watch_s == 0


async def test_balance_low_then_out_then_back_with_hysteresis_and_one_alert_each(
    monkeypatch, caplog
):
    caplog.set_level(logging.WARNING)
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    assert state(w) == OK and w.balance.auth == ["Bearer sk-cheaper-test"]
    w.balance.usd = "4"  # below the low mark: degraded once two readings agree
    await tick(w)
    assert state(w) == OK
    await tick(w)
    assert state(w) == DEGRADED
    assert w.watch.problems() == [
        "Supplier cheaper's prepaid balance was below $5 at its last reading; top it up."
    ]
    w.balance.usd = "0.40"  # below the floor
    await tick(w, 2)
    assert state(w) == OUT and w.watch.is_out("cheaper")
    assert w.watch.problems() == [
        "Supplier cheaper's prepaid balance was below $0.5 at its last reading: it is out of "
        "selection and the price feed until two readings show $5.5 or more."
    ]
    for usd in ("1", "5.00", "5.49"):  # topped up, but not to the low mark plus 10%
        w.balance.usd = usd
        await tick(w, 3)
        assert state(w) == OUT, usd
    w.balance.usd = "5.50"
    await tick(w)
    assert state(w) == OUT  # one good reading is not enough
    await tick(w)
    assert state(w) == OK and w.watch.problems() == []
    changes = [m for m in caplog.messages if m.startswith(STATE_CHANGE)]
    assert changes == [
        f"{STATE_CHANGE} supplier=cheaper from=ok to=degraded reason=balance_low",
        f"{STATE_CHANGE} supplier=cheaper from=degraded to=out reason=balance_below_floor",
        f"{STATE_CHANGE} supplier=cheaper from=out to=ok reason=recovered",
    ]
    assert "sk-cheaper-test" not in caplog.text


async def test_a_balance_hovering_at_the_low_mark_alerts_once(monkeypatch, caplog):
    # Review finding 9: 4.99, 4.99, 5.01, 5.01 repeated once gave six alerts in twelve
    # readings. The way back up needs the low mark plus 10%.
    caplog.set_level(logging.WARNING)
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    for usd in ["4.99", "4.99", "5.01", "5.01"] * 3:
        w.balance.usd = usd
        await tick(w)
    assert state(w) == DEGRADED
    changes = [m for m in caplog.messages if m.startswith(STATE_CHANGE)]
    assert changes == [f"{STATE_CHANGE} supplier=cheaper from=ok to=degraded reason=balance_low"]


async def test_a_single_odd_reading_changes_nothing(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    for usd in ("0.10", "20", "0.10", "20"):  # flapping readings: never two in a row
        w.balance.usd = usd
        await tick(w)
        assert state(w) == OK
    assert not [m for m in caplog.messages if m.startswith(STATE_CHANGE)]


@pytest.mark.parametrize(
    "fault", ["http_503", "http_401", "http_403_scope", "timeout", "malformed", "huge"]
)
async def test_an_unreadable_balance_never_marks_a_healthy_supplier_out(monkeypatch, fault):
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    set_fault(w, fault)
    await tick(w, 2)
    assert state(w) == OK and w.watch.problems() == []  # under three intervals: quiet
    await tick(w, 6)
    # Never out; but a balance not read for three intervals is said, truthfully.
    assert state(w) == OK
    assert w.watch.problems() == [
        "Supplier cheaper's prepaid balance has not been read for over 3 minutes (its "
        "balance endpoint is not answering usably); the watch keeps it ok until it is read "
        "again."
    ]
    assert labels_in_feed(await feed(w.gw)).count("Reseller") == 1


def set_fault(w, fault):
    if fault.startswith("http_"):
        w.balance.status = int(fault.split("_")[1])
    elif fault == "timeout":
        w.balance.raise_exc = httpx.ReadTimeout("slow")
    elif fault == "malformed":
        w.balance.raw = b'{"balance": "?"}'
    else:  # out of the decimal range: once an uncaught decimal.Overflow
        w.balance.raw = b'{"balance": {"nano_usd": 1e999990}}'


@pytest.mark.parametrize("fault", ["http_503", "timeout", "malformed", "huge"])
async def test_an_out_supplier_stays_out_while_its_balance_cannot_be_read(monkeypatch, fault):
    # Review finding 1: an out supplier came back as ok once its balance had been
    # unreadable for three intervals. Unknown is not recovered.
    w = world(monkeypatch, Balance("0.40"))
    await tick(w, 2)
    assert state(w) == OUT
    set_fault(w, fault)
    await tick(w, 20)
    assert state(w) == OUT and w.watch.is_out("cheaper")
    assert "cheaper" not in selected(w.gw)
    assert "Reseller" not in labels_in_feed(await feed(w.gw))


def test_a_balance_out_of_decimal_range_is_refused_not_raised():
    for raw in (b'{"balance": {"nano_usd": 1e999990}}', b'{"balance": {"nano_usd": 1e30}}'):
        with pytest.raises(BalanceSourceError, match="not a usable number"):
            parse_balance(raw, SAYGM_SRC)


async def test_an_out_supplier_leaves_selection_and_the_feed_at_once_and_comes_back(
    monkeypatch,
):
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    body = await feed(w.gw)
    assert "Reseller" in labels_in_feed(body)
    assert "cheaper" in selected(w.gw)
    w.balance.usd = "0.10"
    await tick(w, 2)
    assert state(w) == OUT
    # Selection skips it (the selector's per-supplier check); the feed drops it at once,
    # not after the 10-minute smoothing (an empty balance is not a short outage).
    assert "cheaper" not in selected(w.gw)
    body = await feed(w.gw)
    assert "Reseller" not in labels_in_feed(body)
    m = next(x for x in body["models"] if x["id"] == MODEL)
    assert m["best"]["supplier_class"] != "reseller"
    by_label = {s["label"]: s for s in body["suppliers"]}
    assert by_label["Reseller"]["state"] == "out"
    assert by_label["Model maker"]["state"] == "ok"  # no balance source: from the feed
    assert info.routes_out(w.gw)["suppliers_balance_out"] == ["cheaper"]
    assert info.routes_out(w.gw)["suppliers_open"] == []  # a circuit is another thing
    w.balance.usd = "30"
    await tick(w, 2)
    assert state(w) == OK and "cheaper" in selected(w.gw)
    assert "Reseller" in labels_in_feed(await feed(w.gw))
    assert info.routes_out(w.gw)["suppliers_balance_out"] == []


async def test_one_refused_call_never_takes_a_supplier_off_the_feed(monkeypatch):
    # Review finding 2: one 401 or 402 (a per-request credit hold, say) latched a fatal
    # class and took the supplier off the public feed, perhaps for good. The watch no
    # longer reads call health; the feed and the circuits decide, as before the watch.
    w = world(monkeypatch, Balance("20"))
    await tick(w)
    for sid in ("maker", "cheaper"):
        w.suppliers[sid].supplier_status.failure(AUTH_REFUSED, 401)
        w.suppliers[sid].supplier_status.failure(OUT_OF_CREDIT, 402)
    await tick(w, 30)
    body = await feed(w.gw)
    assert {"Model maker", "Reseller"} <= set(labels_in_feed(body))
    assert {s["state"] for s in body["suppliers"]} == {"ok"}
    assert "maker" in selected(w.gw, TrustTier.DIRECT)


async def test_the_watch_writes_nothing_to_the_suppliers_call_status(monkeypatch):
    # Review finding 10: a good balance read cleared an out-of-credit class seen on real
    # calls. A balance proves nothing about the calls.
    w = world(monkeypatch, Balance("20"))
    status = w.suppliers["cheaper"].supplier_status
    status.failure(OUT_OF_CREDIT, 402)
    before = status.snapshot()
    await tick(w, 3)
    after = status.snapshot()
    assert after["problem"] == before["problem"] and after["problem"] is not None
    assert after["key_check"] is None


def test_a_supplier_without_a_balance_is_out_only_when_the_feed_shows_none_of_its_routes():
    from fugal_gateway.suppliers.watch import SupplierWatch, Watched

    watch = SupplierWatch(
        [Watched("engy", "Engy"), Watched("saygm", "SayGM")],
        httpx.AsyncClient(),
        interval_s=60,
        out_pico=USD // 2,
        low_pico=5 * USD,
        clock=lambda: 1_796_400_000.0,
    )
    shown = [{"suppliers": [{"label": "SayGM"}]}, {"suppliers": []}]
    assert watch.public(shown) == [
        {"label": "Engy", "state": "out", "checked_at": 1_796_400_000},
        {"label": "SayGM", "state": "ok", "checked_at": 1_796_400_000},
    ]


async def test_the_state_is_kept_across_a_restart_without_a_second_alert(
    monkeypatch, caplog, tmp_path
):
    # Review finding 11: a restart forgot an out supplier (back in selection and the feed
    # for one interval, then a second alert). The adopted state is saved beside the journal.
    caplog.set_level(logging.INFO)
    path = tmp_path / "supplier_watch.json"
    w = world(monkeypatch, Balance("0.10"), state_path=path)
    await tick(w, 2)
    assert (
        state(w) == OUT and json.loads(path.read_text())["suppliers"]["cheaper"]["state"] == "out"
    )
    caplog.clear()
    again = world(monkeypatch, Balance("0.10"), state_path=path)  # the restarted process
    assert state(again) == OUT and "cheaper" not in selected(again.gw)  # before any read
    await tick(again, 3)
    assert not [m for m in caplog.messages if m.startswith(STATE_CHANGE)]
    assert "cheaper restored as out" in caplog.text
    again.balance.usd = "40"
    await tick(again, 2)
    assert state(again) == OK and json.loads(path.read_text())["suppliers"] == {}
    path.write_text("not json")
    assert state(world(monkeypatch, Balance("20"), state_path=path)) == OK  # unreadable: ok


async def test_no_key_reaches_a_log_or_an_exception_on_any_balance_path(monkeypatch, caplog):
    # Review finding 12d: a mutation that logged the request headers survived.
    caplog.set_level(logging.DEBUG)
    key = "sk-cheaper-test"
    w = world(monkeypatch, Balance("20"))

    def leaky(request):
        raise httpx.ConnectError(f"refused {request.headers['authorization']}")

    for fault in ("http_503", "http_401", "malformed", "huge", "timeout", None):
        w.balance = Balance("20")
        if fault:
            set_fault(w, fault)
        w.watch.http = httpx.AsyncClient(transport=w.balance.transport())
        await tick(w)
    w.watch.http = httpx.AsyncClient(transport=httpx.MockTransport(leaky))
    await tick(w)  # an exception whose message holds the header: logged by class only
    assert key not in caplog.text
    for record in caplog.records:
        assert key not in str(record.args) and key not in str(record.exc_info)


async def test_the_operator_health_shows_the_balance_the_public_feed_never_does(monkeypatch):
    w = world(monkeypatch, Balance("3.21"))
    await tick(w, 2)
    body = await feed(w.gw)
    assert [set(s) for s in body["suppliers"]] == [{"label", "state", "checked_at"}] * 2
    text = json.dumps(body["suppliers"])
    for private in ("3.21", "3210", "cheaper", '"maker"', "balance", "sk-"):
        assert private not in text, private
    snap = w.watch.snapshot("cheaper")
    assert snap["balance_usd"] == "3.21" and snap["state"] == "degraded"
    assert w.watch.snapshot("maker") is None  # no balance source: nothing to show
    assert info.watch_problems(w.gw) == w.watch.problems() != []


def test_a_keyed_source_must_be_on_the_suppliers_own_host():
    # Review finding 12c: a typo in a keyed URL would send the key to another host.
    base = {
        "supplier_id": "saygm",
        "class": "marketplace",
        "base_url": "https://api.saygm.com/v1",
        "key_file": "saygm.key",
    }
    check_entry({**base, "balance_source": SAYGM_SRC})
    with pytest.raises(SupplierConfigError, match="balance_source url must be on base_url"):
        check_entry({**base, "balance_source": {**SAYGM_SRC, "url": "https://api.saygm.co/c"}})
    keyed = {
        "url": "https://evil.example/v1/models",
        "auth": "key",
        "id": "id",
        "input": "a",
        "output": "b",
        "unit": "usd_per_token",
    }
    with pytest.raises(SupplierConfigError, match="price_source url must be on base_url"):
        check_entry({**base, "price_source": keyed})
    check_entry({**base, "price_source": {**keyed, "auth": "none"}})  # keyless: any host


async def test_a_balance_unread_for_days_is_said_and_an_out_supplier_is_described_truly(
    monkeypatch,
):
    # Second review, finding 10: three days of HTTP 500 were silent, and an out supplier
    # whose balance could not be read was said to be out "until topped up".
    w = world(monkeypatch, Balance("20"))
    await tick(w, 2)
    w.balance.status = 500
    w.clock.t += 86_400 * 3
    await tick(w)
    assert any("has not been read for over 3 minutes" in p for p in w.watch.problems())
    w2 = world(monkeypatch, Balance("0.10"))
    await tick(w2, 2)
    w2.balance.status = 500
    await tick(w2, 4)
    problems = w2.watch.problems()
    assert problems[0].startswith("Supplier cheaper's prepaid balance was below $0.5 at its last")
    assert "the watch keeps it out until it is read again" in problems[1]
    assert len(problems) == 2


async def test_a_restored_state_with_a_non_finite_time_is_read_safely(monkeypatch, tmp_path):
    # Second review, finding 12: "since": Infinity made the operator /health raise.
    path = tmp_path / "supplier_watch.json"
    path.write_text(
        '{"schema": "fugal.gateway.supplier_watch/1", '
        '"suppliers": {"cheaper": {"state": "out", "since": Infinity}}}'
    )
    w = world(monkeypatch, Balance("0.10"), state_path=path)
    assert state(w) == OUT and w.watch._states["cheaper"].since is None
    assert w.watch.snapshot("cheaper")["since_age_s"] is None


async def test_the_public_state_reads_the_smoothed_feed_not_the_live_one(monkeypatch):
    # A supplier whose circuit just opened is still shown for 10 minutes (the feed's
    # smoothing), so its public state stays ok; the live feed alone would say out.
    w = world(monkeypatch, Balance("20"))
    await tick(w, 2)
    await feed(w.gw)  # a first feed, all healthy
    w.gw.health.mark_supplier_down("maker")  # out of selection right now
    body = await feed(w.gw)
    assert "Model maker" in labels_in_feed(body)
    assert {s["label"]: s["state"] for s in body["suppliers"]}["Model maker"] == "ok"
    assert "maker" not in selected(w.gw, TrustTier.DIRECT)  # the live selection does skip it


def test_one_label_is_one_public_entry_and_a_saturated_supplier_is_not_out():
    from fugal_gateway.suppliers.watch import SupplierWatch, Watched

    watch = SupplierWatch(
        [Watched("r1", "Reseller"), Watched("r2", "Reseller"), Watched("m", "Model maker")],
        httpx.AsyncClient(),
        interval_s=60,
        out_pico=USD // 2,
        low_pico=5 * USD,
        clock=lambda: 1_796_400_000.0,
    )
    shown = [{"suppliers": [{"label": "Reseller"}, {"label": "Model maker"}]}]
    out = watch.public(shown)
    assert [e["label"] for e in out] == ["Model maker", "Reseller"]
    assert {e["state"] for e in out} == {"ok"}


async def test_a_saturated_supplier_is_still_offered_and_ok(monkeypatch):
    w = world(monkeypatch, Balance("20"))
    await tick(w, 2)
    for r in w.suppliers["maker"].routes():
        w.gw.health.mark_saturated(r.route_id, 300)
    body = await feed(w.gw)
    assert {s["label"]: s["state"] for s in body["suppliers"]}["Model maker"] == "ok"
