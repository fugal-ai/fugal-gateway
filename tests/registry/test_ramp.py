"""The new-miner ramp (FUGAL_GATEWAY_MINER_RAMP, owner decision 2026-12-16; registry/ramp.py).

Off by default: the snapshot carries no ``ramp`` and the serving side offers every route, as
before. On: each worker carries its hotkey's tier, and the serving side leaves out the
routes of a hotkey that is closed for the epoch or has as many calls in flight as its tier
allows.
"""

from __future__ import annotations

import types

import pytest

from fugal_gateway import control
from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.registry import snapshot as snap
from fugal_gateway.registry.ramp import (
    DEFAULT_TIERS,
    Ramp,
    RampConfigError,
    RampTier,
    collected_by_hotkey,
    parse_tiers,
)
from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier
from tests.suppliers.test_miner_relay import Net
from tests.suppliers.test_miner_relay_helpers import (
    T0,
    Clock,
    make_relay,
    request,
    route_doc,
    worker_doc,
)

ON = Ramp.from_settings(True, "")

# ------------------------------------------------------------------ tiers


def test_default_tiers():
    assert parse_tiers(DEFAULT_TIERS) == (
        RampTier(0, 2, 5_000_000),
        RampTier(20, 4, 20_000_000),
        RampTier(80, 8, 80_000_000),
        RampTier(250, None, None),
    )
    assert ON.tiers == parse_tiers(DEFAULT_TIERS)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "5:1:2",  # the first tier starts at 0
        "0:1:2,0:2:4",  # successes must increase
        "0:2:2,10:1:4",  # concurrency may not shrink
        "0:1:5,10:2:4",  # dollars may not shrink
        "0:-:-,10:1:-",  # no cap, then a cap
        "0:0:2",  # at least one request
        "0:1:0",  # a positive amount
        "0:1:0.0000001",  # at most micro-dollars
        "0:1",  # three fields
        "x:1:2",
    ],
)
def test_bad_tier_lists_are_refused(text):
    with pytest.raises(RampConfigError):
        parse_tiers(text)


def test_tier_for_and_entry():
    assert ON.tier_for(0)[0] == 0
    assert ON.tier_for(19)[0] == 0
    assert ON.tier_for(20)[0] == 1
    assert ON.tier_for(79)[0] == 1
    assert ON.tier_for(249)[0] == 2
    assert ON.tier_for(10_000)[0] == 3
    assert ON.entry(5, 4_999_999) == {
        "tier": 0,
        "successes": 5,
        "max_concurrent": 2,
        "open": True,
    }
    assert ON.entry(5, 5_000_000)["open"] is False
    assert ON.entry(600, 10**12) == {
        "tier": 3,
        "successes": 600,
        "max_concurrent": None,
        "open": True,
    }


def test_apply_is_per_hotkey_and_off_changes_nothing():
    doc = {"workers": [{"hotkey": "A", "x": 1}, {"hotkey": "A", "x": 2}, {"hotkey": "B"}]}
    out, by = ON.apply(doc, {"A": 25}, {"B": 6_000_000})
    assert [w["ramp"]["tier"] for w in out["workers"]] == [1, 1, 0]
    assert out["workers"][2]["ramp"]["open"] is False
    assert by["A"] == out["workers"][0]["ramp"] and set(by) == {"A", "B"}
    assert ON.view(by) == {
        "enabled": True,
        "tiers": [t.as_json() for t in ON.tiers],
        "hotkeys_by_tier": {"0": 1, "1": 1},
        "closed_for_epoch": 1,
    }
    off = Ramp()
    same, none = off.apply(doc, {"A": 25}, {})
    assert same == doc and none == {} and off.view({}) == {"enabled": False}


def test_collected_counts_only_what_settled_rows_collected():
    rows = [
        {"miner_hotkey": "A", "state": "settled", "bill_micro": 100, "collected_micro": 100},
        {"miner_hotkey": "A", "state": "settled", "bill_micro": 100, "collected_micro": 40},
        {"miner_hotkey": "A", "state": "settled", "bill_micro": 100, "collected_micro": 900},
        {"miner_hotkey": "A", "state": "rejected", "bill_micro": 100, "collected_micro": 0},
        {"miner_hotkey": "B", "state": "settled", "bill_micro": None, "collected_micro": None},
    ]
    assert collected_by_hotkey(rows) == {"A": 240}


def test_settings():
    assert (MinerConfig.from_env({}).ramp, MinerConfig.from_env({}).ramp_tiers) == (False, "")
    cfg = MinerConfig.from_env(
        {"FUGAL_GATEWAY_MINER_RAMP": "1", "FUGAL_GATEWAY_MINER_RAMP_TIERS": "0:1:1,10:-:-"}
    )
    assert cfg.ramp and Ramp.from_settings(cfg.ramp, cfg.ramp_tiers).tiers[1].max_concurrent is None
    with pytest.raises(ConfigError, match="RAMP_TIERS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_RAMP_TIERS": "1:1:1"})


# ------------------------------------------------------------------ the control process


def fake_control(answers, rows, *, fail=False):
    def answers_by_hotkey(not_served):
        if fail:
            raise RuntimeError("journal down")
        assert control.POLICY_NOTHING_USED in not_served
        return answers

    journal = types.SimpleNamespace(
        miner_answers_by_hotkey=answers_by_hotkey, unassigned_miner_rows=lambda: rows
    )
    return types.SimpleNamespace(
        finalizer=types.SimpleNamespace(_journal=journal),
        registry=types.SimpleNamespace(ramp_by_hotkey={}),
        ramp=ON,
        _ramp_inputs=None,
        _ramp_view={},
    )


def test_control_adds_each_workers_ramp_and_keeps_the_last_reading():
    doc = {"workers": [{"hotkey": "A"}, {"hotkey": "B"}]}
    rows = [{"miner_hotkey": "B", "state": "settled", "bill_micro": 5, "collected_micro": 5}]
    ctl = fake_control({"A": 120}, rows)
    out = control.MinerControl._apply_ramp(ctl, doc)
    assert [w["ramp"]["tier"] for w in out["workers"]] == [2, 0]
    assert ctl.registry.ramp_by_hotkey["A"]["max_concurrent"] == 8
    assert ctl._ramp_view["hotkeys_by_tier"] == {"2": 1, "0": 1}
    # A failed read keeps the last good inputs.
    ctl.finalizer._journal.miner_answers_by_hotkey = lambda ns: (_ for _ in ()).throw(OSError())
    again = control.MinerControl._apply_ramp(ctl, doc)
    assert again == out


def test_control_with_no_reading_takes_every_hotkey_as_new(caplog):
    ctl = fake_control({}, [], fail=True)
    out = control.MinerControl._apply_ramp(ctl, {"workers": [{"hotkey": "A"}]})
    assert out["workers"][0]["ramp"]["tier"] == 0
    assert "ramp" in caplog.text


def test_the_journal_counts_answers_per_hotkey(tmp_path):
    from fugal_gateway.ledger import SqliteJournal

    j = SqliteJournal(tmp_path / "j.sqlite")
    try:
        assert j.miner_answers_by_hotkey(("x",)) == {}
    finally:
        j.close()


# ------------------------------------------------------------------ the serving side


def ramp_doc(tier=0, *, open_=True, max_concurrent=1, successes=0):
    return {
        "tier": tier,
        "successes": successes,
        "max_concurrent": max_concurrent,
        "open": open_,
    }


def supplier_for(tmp_path, ramp_a, ramp_b=None, **kw):
    a, b = make_relay(1), make_relay(2)
    wa, wb = worker_doc(a, "wk_a", [route_doc("wk_a")]), worker_doc(b, "wk_b", [route_doc("wk_b")])
    if ramp_a is not None:
        wa["ramp"] = ramp_a
    if ramp_b is not None:
        wb["ramp"] = ramp_b
    path = tmp_path / "snap.json"
    snap.write_snapshot(path, snap.snapshot_document([wa, wb], written_at=T0))
    return MinerRelaySupplier(path, clock=lambda: T0, **kw), a, b


def hotkeys(supplier):
    return sorted({r.miner_hotkey for r in supplier.routes()})


def test_no_ramp_in_the_snapshot_offers_every_route(tmp_path):
    s, a, b = supplier_for(tmp_path, None)
    assert hotkeys(s) == sorted([a.hotkey, b.hotkey])
    assert "ramp" not in s.status()


def test_a_closed_hotkey_offers_no_route(tmp_path):
    s, a, b = supplier_for(tmp_path, ramp_doc(open_=False), ramp_doc(3, max_concurrent=None))
    assert hotkeys(s) == [b.hotkey]
    assert s.status()["ramp"] == {"hotkeys": 2, "capped_now": 1, "closed_for_epoch": 1}
    loaded = snap.load_snapshot(tmp_path / "snap.json", now=T0)
    assert loaded.workers[0].ramp == ramp_doc(open_=False)


async def test_calls_in_flight_count_against_the_cap(tmp_path):
    a = make_relay(1)
    net = Net(a)
    path = tmp_path / "snap.json"
    w = worker_doc(a, "wk_a", [route_doc("wk_a")])
    w["ramp"] = ramp_doc(max_concurrent=1)
    snap.write_snapshot(path, snap.snapshot_document([w], written_at=T0))
    s = MinerRelaySupplier(path, clock=Clock(), transport_factory=net.factory, td_keys={}.get)
    (route,) = s.routes()
    stream = s.stream(route, request(), request_id="01JRAMPTEST00000000000000A")
    first = await stream.__anext__()
    assert first is not None
    assert s.routes() == ()  # one call in flight: at the tier's cap
    assert s.status()["ramp"]["capped_now"] == 1
    async for _ in stream:
        pass
    assert len(s.routes()) == 1  # the call ended: the route is offered again
    assert s._inflight == {}


def test_a_proven_hotkey_is_never_capped_by_calls_in_flight(tmp_path):
    s, a, b = supplier_for(tmp_path, ramp_doc(3, max_concurrent=None, successes=900))
    s._inflight[a.hotkey] = 50
    assert hotkeys(s) == sorted([a.hotkey, b.hotkey])


# ------------------------------------------------------------------ end to end


async def test_end_to_end_a_new_miner_climbs_a_tier(tmp_path, monkeypatch):
    """A served answer counts for the hotkey; its snapshot entry and status follow."""
    from fugal_gateway.registry import ramp as ramp_mod
    from tests.integration.world import MODEL, build_loop

    # The world's answer collects a fraction of a cent; this test is about the tier
    # mechanics, so every collected answer counts here (the minimum has its own test).
    monkeypatch.setattr(ramp_mod, "RAMP_MIN_COLLECTED_MICRO", 0)

    loop = build_loop(
        tmp_path,
        env={"FUGAL_GATEWAY_MINER_RAMP": "1", "FUGAL_GATEWAY_MINER_RAMP_TIERS": "0:1:5,1:2:-"},
    )
    try:
        await loop.make_active()
        doc = snap.load_snapshot(loop.tmp / "miners" / "registry_snapshot.json", now=loop.clock.t)
        assert [w.ramp["tier"] for w in doc.workers] == [0]
        loop.paid()
        assert (await loop.ask(MODEL)).json()["fugal"]["supplier"] == "miner"
        await loop.snapshot()
        doc = snap.load_snapshot(loop.tmp / "miners" / "registry_snapshot.json", now=loop.clock.t)
        (w,) = doc.workers
        assert (w.ramp["tier"], w.ramp["successes"], w.ramp["max_concurrent"]) == (1, 1, 2)
        health = await loop.control_health()
        assert health["ramp"]["enabled"] and health["ramp"]["hotkeys_by_tier"] == {"1": 1}
        assert (await loop.status())["ramp"]["tier"] == 1
    finally:
        await loop.aclose()


async def test_end_to_end_off_by_default(tmp_path):
    from tests.integration.world import build_loop

    loop = build_loop(tmp_path)
    try:
        await loop.make_active()
        raw = (loop.tmp / "miners" / "registry_snapshot.json").read_text()
        assert '"ramp"' not in raw
        assert (await loop.control_health())["ramp"] == {"enabled": False}
        assert (await loop.status())["ramp"] is None
    finally:
        await loop.aclose()


# ------------------------------------------------------------------ credited answers (M1)


def test_one_buyer_and_one_epoch_credit_little():
    from fugal_gateway.registry.ramp import credited_answers

    # A miner buying its own answers: 500 rows from one account in one epoch -> 20.
    assert credited_answers(
        [{"miner_hotkey": "A", "principal_id": "me", "epoch_index": 7, "n": 500}]
    ) == {"A": 20}
    # 60 buyers x 10 answers, all in one epoch -> capped by the epoch at 40.
    many = [
        {"miner_hotkey": "A", "principal_id": f"u{i}", "epoch_index": 7, "n": 10} for i in range(60)
    ]
    assert credited_answers(many) == {"A": 40}
    # The same spread over 12 epochs (50 a epoch) -> 600 by buyers, 480 by epochs.
    spread = [
        {"miner_hotkey": "A", "principal_id": f"u{i}", "epoch_index": i % 12, "n": 10}
        for i in range(60)
    ]
    assert credited_answers(spread) == {"A": 480}
    # Rows not yet in an epoch are one epoch; hotkeys are kept apart.
    open_rows = [
        {"miner_hotkey": "A", "principal_id": "u1", "epoch_index": None, "n": 3},
        {"miner_hotkey": "B", "principal_id": "u1", "epoch_index": None, "n": 4},
    ]
    assert credited_answers(open_rows) == {"A": 3, "B": 4}


def test_the_journal_credits_only_paid_answers(tmp_path):
    from fugal_gateway.ledger import SqliteJournal

    j = SqliteJournal(tmp_path / "j.sqlite")
    try:
        # (request, buyer, collected micro, epoch, extra columns)
        rows = [
            ("r1", "buyer1", 2_000, 1, {}),  # paid: credited
            ("r2", "buyer1", 2_000, 1, {}),
            ("r3", "buyer2", 499, 1, {}),  # under $0.0005 collected: not credited
            ("r4", "buyer3", 5_000, None, {}),
            ("r5", "buyer4", 5_000, 1, {"purchased_ever": 0}),  # starter credit only
            ("r6", "buyer5", 5_000, 1, {"pay_tier": "stake"}),  # a stake allowance
            ("r7", "buyer6", 5_000, 1, {"bill_micro": 6_000}),  # not fully collected
            # Billed 40% of retail (a 60% discount): not credited.
            ("r8", "buyer7", 5_000, 1, {"retail_out_pico": 12_500_000_000}),
            ("r9", "buyer8", 5_000, 1, {"retail_in_pico": None}),  # no retail rates
        ]
        cols = [c[1] for c in j._read("PRAGMA table_info(requests)", ())]
        for rid, who, got, epoch, extra in rows:
            vals = {c: None for c in cols}
            vals.update(
                request_id=rid,
                state="settled",
                opened_at_ms=1,
                deadline_at_ms=2,
                usage_known_at_ms=1,
                settled_at_ms=2,
                principal_id=who,
                principal_kind="supabase",
                principal_tier="all",
                product_id="p",
                route_id="r",
                supplier_id="miner",
                supplier_class="miner",
                upstream_model="m",
                route_pinned=0,
                miner_hotkey="HK",
                pay_tier="paid",
                input_tokens=1,
                output_tokens=1,
                cached_tokens=0,
                cost_pico=1,
                cost_source="reported",
                bill_pico=got * 1_000_000,
                miner_earn_pico=1,
                pricing_policy="market",
                estimated=0,
                bill_micro=got,
                cost_micro=1,
                balance_micro=0,
                collected_micro=got,
                replay_attempts=0,
                billing_in_doubt=0,
                epoch_index=epoch,
                epoch_assigned_at_ms=None if epoch is None else 3,
                purchased_ever=1,
                # Retail for the row's 1 + 1 tokens equals its bill: no discount.
                retail_in_pico=0,
                retail_out_pico=got * 1_000_000,
            )
            vals.update(extra)
            names = ", ".join(vals)
            j._conn.execute(
                f"INSERT INTO requests ({names}) VALUES ({', '.join('?' for _ in vals)})",
                tuple(vals.values()),
            )
        assert j.miner_answers_by_hotkey(("x",)) == {"HK": 3}
    finally:
        j.close()


def test_deep_discount_is_judged_on_retail_value():
    from fugal_gateway.registry.ramp import deep_discount

    row = {
        "input_tokens": 1_000,
        "cached_tokens": 400,
        "output_tokens": 100,
        "retail_in_pico": 1_000_000,
        "retail_cached_in_pico": 100_000,
        "retail_out_pico": 4_000_000,
    }
    # Retail: 600 x 1e6 + 400 x 1e5 + 100 x 4e6 = 1.04e9 pico.
    assert not deep_discount({**row, "bill_pico": 1_040_000_000})
    assert not deep_discount({**row, "bill_pico": 520_000_000})  # exactly 50% off
    assert deep_discount({**row, "bill_pico": 519_999_999})
    # No cached rate: cache reads at the input rate (retail 1.4e9).
    assert deep_discount({**row, "retail_cached_in_pico": None, "bill_pico": 600_000_000})
    # Nothing to judge by: not a discount.
    assert not deep_discount({**row, "retail_in_pico": None, "bill_pico": 1})
    assert not deep_discount({**row, "bill_pico": None})
