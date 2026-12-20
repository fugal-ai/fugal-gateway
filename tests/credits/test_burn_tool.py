"""``tools/burn_miner_revenue.py`` end to end over fakes: the site database and Stripe are an
``httpx.MockTransport`` (nothing reaches a network), the chain a stand-in ``BurnChain``. The
dry run reads nothing; ``--live`` refuses without its keys and never prints one; an
overlapping window is refused; ``--record`` writes exactly one row from the chain's event.

Every sample response is ILLUSTRATIVE (PostgREST rows, Stripe's list object, the SDK's
event records), written from documentation and source, not captured."""

from __future__ import annotations

import datetime as dt
import io
import json
from urllib.parse import parse_qsl

import httpx

from fugal_gateway.credits import burn as B
from tests.credits.test_burn import NAMED, OTHER, OWNER, TX, TXNS, block
from tools import burn_miner_revenue as tool

NOW = dt.datetime(2026, 12, 19, 12, tzinfo=dt.UTC)
SERVICE_KEY = "sb-service-CANARY-KEY-123"
STRIPE_KEY = "rk_live_CANARY-STRIPE-456"
ENV = {
    tool.ENV_URL: "https://db.example.test",
    tool.ENV_SERVICE_KEY: SERVICE_KEY,
    tool.ENV_STRIPE_KEY: STRIPE_KEY,
}
WINDOW = ["--from", "2026-12-12T00:00:00Z", "--to", "2026-12-19T00:00:00Z"]

SETTLEMENTS = [
    {"ref": "gw:a", "user_id": "u1", "bill_micro": 3_000_000, "tier": "paid",
     "supplier_class": "miner", "created_at": "2026-12-13T08:00:00.123+00:00"},
    {"ref": "gw:b", "user_id": "u2", "bill_micro": 1_000_000, "tier": "stake",
     "supplier_class": "miner", "created_at": "2026-12-14T08:00:00+00:00"},
    {"ref": "gw:c", "user_id": "u3", "bill_micro": 8_000_000, "tier": "paid",
     "supplier_class": "aggregator", "created_at": "2026-12-15T08:00:00+00:00"},
]  # fmt: skip


PAYMENTS = [t for t in TXNS if t["type"] != "refund"]  # the window's money in; no refund


class FakeServices:
    """PostgREST and Stripe, by host and path. Records every request."""

    def __init__(self, *, settlements=SETTLEMENTS, debts=(), txns=PAYMENTS, trailing=None,
                 batches=(), fail=None):  # fmt: skip
        self.settlements, self.debts, self.txns = list(settlements), list(debts), list(txns)
        self.trailing = trailing
        self.batches = [dict(b) for b in batches]
        self.fail = fail
        self.requests: list[httpx.Request] = []
        self.inserted: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.fail and self.fail in path:
            return httpx.Response(500, json={"message": "boom"})
        q = parse_qsl(request.url.query.decode())
        if request.url.host == "api.stripe.com":
            assert request.headers["authorization"] == "Bearer " + STRIPE_KEY
            kind = dict(q)["type"]
            start = int(dict(q)["created[gte]"])
            window_start = int(dt.datetime(2026, 12, 12, tzinfo=dt.UTC).timestamp())
            pool = self.txns if start >= window_start else (self.trailing or [])
            data = [t for t in pool if t["type"] == kind]
            return httpx.Response(200, json={"object": "list", "data": data, "has_more": False,
                                             "url": "/v1/balance_transactions"})  # fmt: skip
        assert request.headers["apikey"] == SERVICE_KEY
        if path == "/rest/v1/gateway_settlements":
            return httpx.Response(200, json=self.settlements)
        if path == "/rest/v1/profiles":
            return httpx.Response(200, json=self.debts)
        if path == "/rest/v1/alpha_burn_batches" and request.method == "GET":
            if ("extrinsic_hash", "eq." + TX) in q:
                return httpx.Response(
                    200, json=[b for b in self.batches if b.get("extrinsic_hash") == TX]
                )
            return httpx.Response(200, json=self.batches)
        if path == "/rest/v1/alpha_burn_batches" and request.method == "POST":
            row = json.loads(request.content)
            self.inserted.append(row)
            return httpx.Response(201, json=[{"batch_id": 1, **row}])
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


class FakeChain:
    """A ``BurnChain``: finalized block 9,800,100; the owner hotkey; spot 0.004 TAO per
    alpha; $400 a TAO; block 9,800,000 holds the burn of ``test_burn.block``."""

    def __init__(self, attrs=NAMED):
        self.attrs, self.calls = attrs, []

    def finalized_block(self):
        self.calls.append("finalized")
        return 9_800_100

    def owner_hotkey(self, netuid, block_number):
        self.calls.append(("owner", netuid, block_number))
        return OWNER

    def spot_price_rao_per_alpha(self, netuid, block_number):
        self.calls.append(("spot", netuid, block_number))
        return 4_000_000

    def tao_usd_micro(self, netuid, block_number):
        self.calls.append(("tao_usd", netuid, block_number))
        return 400_000_000

    def block_record(self, block_number):
        self.calls.append(("block", block_number))
        assert block_number == 9_800_000
        return block(self.attrs)


def run(argv, *, services=None, chain=None, env=ENV):
    out = io.StringIO()
    services = services or FakeServices()
    with services.client() as http:
        code = tool.main([*WINDOW, *argv], env, out, http=http, chain=chain, now=NOW)
    text = out.getvalue()
    assert SERVICE_KEY not in text and STRIPE_KEY not in text
    return code, text, services


def test_the_dry_run_reads_nothing_and_says_what_it_would_do():
    code, text, services = run([])
    assert code == 0 and services.requests == []
    assert text.startswith("DRY RUN: nothing was read or sent")
    assert "FUGAL_STRIPE_READ_KEY set" in text
    code, text, services = run([], env={})
    assert code == 0 and "FUGAL_SUPABASE_SERVICE_KEY MISSING" in text


def test_live_refuses_without_its_keys_and_reads_nothing():
    code, text, services = run(["--live"], env={tool.ENV_URL: "https://db.example.test"})
    assert code == 2 and services.requests == []
    assert "FUGAL_SUPABASE_SERVICE_KEY" in text and "FUGAL_STRIPE_READ_KEY" in text


def test_live_prints_the_amounts_and_the_call():
    chain = FakeChain()
    code, text, services = run(["--live"], chain=chain, services=FakeServices(
        debts=[{"id": "u1", "credit_micro": -500_000}]))  # fmt: skip
    assert code == 0, text
    # gross 4,000,000 (the stake row's paid part counted; the aggregator row not), less the
    # 500,000 the account still owes = 3,500,000; fees 163/3500 -> floor(3.5M x 3337/3500).
    burn = 3_500_000 * 3337 // 3500
    assert burn == 3_337_000
    assert f"TO BURN (USD)       ${B.usd_text(burn)}" in text
    rao = burn * 10**9 // 400_000_000
    assert f"--amount-tao {B.tao_text(rao)} --limit-price 4080000 --hotkey {OWNER}" in text
    assert "Some(4080000)" in text and "amount: u64 (rao)" in text
    assert ("owner", 70, 9_800_100) in chain.calls and ("spot", 70, 9_800_100) in chain.calls
    # The settlements query asked for the window, the paid/stake tiers and a bill.
    (q,) = [r for r in services.requests if r.url.path.endswith("gateway_settlements")]
    params = parse_qsl(q.url.query.decode())
    assert ("tier", "in.(paid,stake)") in params and ("bill_micro", "gt.0") in params
    assert ("created_at", "gte.2026-12-12T00:00:00Z") in params
    assert ("created_at", "lt.2026-12-19T00:00:00Z") in params
    assert services.inserted == []  # a plan writes nothing


def test_given_hotkey_price_and_limit_no_chain_is_read():
    code, text, _ = run(
        ["--live", "--hotkey", OWNER, "--tao-usd", "400", "--limit-price", "4100000",
         "--collected-micro", "1000000"],
        chain=None,
    )  # fmt: skip
    assert code == 0, text
    assert "--limit-price 4100000" in text and "(--collected-micro)" in text


def test_with_no_charge_in_the_window_the_trailing_month_sets_the_fee():
    services = FakeServices(txns=[], trailing=TXNS[:1])
    code, text, _ = run(["--live"], chain=FakeChain(), services=services)
    assert code == 0, text
    assert "45/500" in text and "trailing_30_days" in text
    code, text, _ = run(["--live"], chain=FakeChain(), services=FakeServices(txns=[]))
    assert code == 2 and "assume-fee-bps" in text


def test_an_overlapping_window_is_refused_before_anything_else():
    services = FakeServices(batches=[{"batch_id": 3, "window_from": "2026-12-18T00:00:00+00:00",
                                      "window_to": "2026-12-25T00:00:00+00:00",
                                      "extrinsic_hash": "0x" + "99" * 32}])  # fmt: skip
    code, text, services = run(["--live"], chain=FakeChain(), services=services)
    assert code == 2 and "overlaps recorded burn batches" in text
    assert [r.url.path for r in services.requests] == ["/rest/v1/alpha_burn_batches"]


def test_nothing_to_burn_prints_no_call():
    code, text, _ = run(["--live"], chain=FakeChain(), services=FakeServices(settlements=[]))
    assert code == 0 and "nothing to burn" in text and "btcli" not in text


def test_a_source_that_fails_writes_nothing_and_names_no_key():
    code, text, services = run(["--live"], chain=FakeChain(), services=FakeServices(
        fail="gateway_settlements"))  # fmt: skip
    assert code == 1 and "gateway_settlements: HTTP 500" in text and services.inserted == []


def plan_then(tmp_path, record_args, *, chain=None, services=None, tao_usd="400"):
    """Run the plan step (writing its plan file), then ``--record`` from that file."""
    plan = tmp_path / "plan.json"
    code, text, _ = run(
        ["--live", "--hotkey", OWNER, "--tao-usd", tao_usd, "--limit-price", "4080000",
         "--plan-out", str(plan)],
    )  # fmt: skip
    assert code == 0, text
    line = next(x for x in text.splitlines() if x.startswith("PLAN-JSON "))
    assert json.loads(line[len("PLAN-JSON ") :]) == json.loads(plan.read_text())
    return run(
        ["--live", "--record", "--plan", str(plan), *record_args],
        chain=chain or FakeChain(),
        services=services,
        env={k: v for k, v in ENV.items() if k != tool.ENV_STRIPE_KEY},  # not needed
    )


def test_record_writes_one_row_with_the_planned_dollars(tmp_path):
    chain = FakeChain()
    # Planned at $0.30 a TAO, so the event's 2,275,000 rao is well under the planned TAO.
    code, text, services = plan_then(
        tmp_path, ["--block", "9800000", "--tx", TX], chain=chain, tao_usd="0.30"
    )
    assert code == 0, text
    (row,) = services.inserted
    assert row["tao_swapped_rao"] == 2_275_000 and row["alpha_burned_rao"] == 560_000_000
    assert (row["block_number"], row["extrinsic_hash"]) == (9_800_000, TX)
    assert row["window_from"] == "2026-12-12T00:00:00Z"
    assert row["gross_bill_micro"] == 4_000_000  # no debt, no refund in this fake
    assert row["usd_burned_micro"] == 4_000_000 * 3337 // 3500
    assert row["stripe_fee_deducted_micro"] == 4_000_000 - row["usd_burned_micro"]
    assert ("owner", 70, 9_800_000) in chain.calls  # the owner hotkey AT the burn's block
    # --record read no settlement and no Stripe data: nothing is recomputed.
    paths = [r.url.path for r in services.requests]
    assert "/rest/v1/gateway_settlements" not in paths
    assert not any(r.url.host == "api.stripe.com" for r in services.requests)


def test_record_refuses_more_tao_than_planned(tmp_path):
    # Planned at $400 a TAO: the burn's dollars buy this many rao; the event spent one more.
    planned = B.tao_rao_for(4_000_000 * 3337 // 3500, 400_000_000)
    chain = FakeChain(attrs={**NAMED, "amount": planned + 1})
    code, text, services = plan_then(tmp_path, ["--block", "9800000", "--tx", TX], chain=chain)
    assert code == 2 and "more than the planned" in text and services.inserted == []


def test_record_refuses_a_hash_already_recorded_a_wrong_hotkey_and_no_live(tmp_path):
    services = FakeServices(batches=[{"batch_id": 1, "window_from": "2026-11-01T00:00:00Z",
                                      "window_to": "2026-11-08T00:00:00Z",
                                      "extrinsic_hash": TX}])  # fmt: skip
    code, text, services = plan_then(
        tmp_path, ["--block", "9800000", "--tx", TX], services=services, tao_usd="0.30"
    )
    assert code == 2 and "already recorded" in text and services.inserted == []
    # The event's hotkey is compared with SubnetOwnerHotkey[70] from chain, whatever
    # --hotkey says (here it names the event's hotkey).
    code, text, services = plan_then(
        tmp_path,
        ["--block", "9800000", "--tx", TX, "--hotkey", OTHER],
        chain=FakeChain(attrs={**NAMED, "hotkey": OTHER}),
        tao_usd="0.30",
    )
    assert code == 2 and "not the subnet owner hotkey" in text and services.inserted == []
    code, text, services = run(["--record", "--plan", "x", "--block", "9800000", "--tx", TX])
    assert code == 2 and "needs --live" in text and services.requests == []
    code, text, services = run(["--live", "--record", "--block", "9800000", "--tx", TX])
    assert code == 2 and "needs --plan" in text and services.requests == []


def test_refunds_and_disputes_in_the_window_are_taken_off():
    dispute = {"id": "txn_d", "type": "adjustment", "reporting_category": "dispute",
               "currency": "usd", "amount": -1000, "fee": 1500}  # fmt: skip
    services = FakeServices(txns=[*TXNS, dispute])  # TXNS holds a $5 refund
    code, text, _ = run(["--live", "--collected-micro", "4000000"], chain=FakeChain(),
                        services=services)  # fmt: skip
    # 4.00 collected less 5.00 refunded and 10.00 disputed: nothing left to burn.
    assert code == 0 and "nothing to burn" in text
    services = FakeServices(txns=[*PAYMENTS, {**dispute, "amount": -100}])  # $1 disputed
    code, text, _ = run(["--live", "--collected-micro", "4000000"], chain=FakeChain(),
                        services=services)  # fmt: skip
    assert code == 0 and "refunds, disputes   $1.000000" in text
    assert f"TO BURN (USD)       ${B.usd_text(3_000_000 * 3337 // 3500)}" in text


def test_an_assumed_fee_never_replaces_realized_fees():
    code, text, _ = run(["--live", "--assume-fee-bps", "0"], chain=FakeChain())
    assert code == 0 and "163/3500" in text  # Stripe's realized ratio, not 0
    code, text, _ = run(
        ["--live", "--assume-fee-bps", "300"], chain=FakeChain(), services=FakeServices(txns=[])
    )
    assert code == 0 and "300/10000" in text and "(assumed)" in text


def test_the_chain_price_used_is_named_and_the_wallet_is_a_placeholder():
    code, text, _ = run(["--live"], chain=FakeChain())
    assert "max(accepted, feed), rounded up" in text and "--wallet YOUR_WALLET" in text


# --------------------------------------------------------------------- the SDK adapter


class Val:
    def __init__(self, value):
        self.value = value


class StubSubstrate:
    """The five substrate methods the adapter uses, with SDK-like (illustrative) shapes."""

    def __init__(self):
        self.calls = []
        self.tao_usd = {"accepted": 400 * 10**9, "feed": 400 * 10**9}

    def get_chain_finalised_head(self):
        return "0x" + "0f" * 32

    def get_block_number(self, block_hash):
        return 9_800_100

    def get_block_hash(self, block_id):
        return "0x" + f"{block_id:064x}"

    def query(self, module, storage, params=None, *, block_hash):
        self.calls.append(("query", module, storage, tuple(params or ())))
        if storage == "TaoUsdPrice":  # 10^-9 dollars per TAO, fed 10 blocks earlier
            at = int(block_hash, 16)
            return Val({**self.tao_usd, "fed_at": at - 10})
        return Val(OWNER if storage == "SubnetOwnerHotkey" else None)

    def runtime_call(self, api, method, params, block_hash):
        self.calls.append(("runtime", api, method, tuple(params)))
        return Val(4_000_000)

    def get_block(self, *, block_hash):
        b = block(NAMED)
        # Extrinsic objects as the SDK gives them: a value mapping with the hash.
        return {"extrinsics": [Val({"extrinsic_hash": h}) for h in b.extrinsic_hashes]}

    def get_events(self, *, block_hash):
        return [Val(e) for e in block(NAMED).events]


def test_the_sdk_adapter_reads_the_owner_the_spot_price_and_the_burn_block():
    from fugal_gateway.credits.burn_sources import SubstrateBurnChain

    stub = StubSubstrate()
    chain = SubstrateBurnChain(stub)
    assert chain.finalized_block() == 9_800_100
    assert chain.owner_hotkey(70, 9_800_100) == OWNER
    assert ("query", "SubtensorModule", "SubnetOwnerHotkey", (70,)) in stub.calls
    assert chain.spot_price_rao_per_alpha(70, 9_800_100) == 4_000_000
    assert ("runtime", "SwapRuntimeApi", "current_alpha_price", (70,)) in stub.calls
    assert chain.tao_usd_micro(70, 9_800_100) == 400_000_000
    # After a rally the accepted price lags (it climbs a step per block toward the feed):
    # the feed, the higher, is used, rounded UP to a microdollar (fewer TAO, never more).
    stub.tao_usd = {"accepted": 300 * 10**9, "feed": 450_000_000_001}
    assert chain.tao_usd_micro(70, 9_800_100) == 450_000_001
    record = chain.block_record(9_800_000)
    assert B.find_burn_event(record, TX) == B.BurnEvent(70, OWNER, 2_275_000, 560_000_000, 1)
    # Nothing that submits exists on it.
    assert not any(hasattr(chain, n) for n in ("submit", "sign", "compose_call"))
