"""Offers: the price, price changes, and each reason an offer cannot be served."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.registry.offers import (
    HINTS,
    OfferPolicy,
    OfferReason,
    ProviderView,
    WorkerView,
    decide_offer,
    decide_withdrawal,
    evaluate,
    upstream_model_for,
)
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import INCREASE_DELAY, M_OK, NETUID, PRODUCT, T0

HK = TestMiner(seed=1).address
POLICY = OfferPolicy(
    increase_delay_s=INCREASE_DELAY,
    upstream_models={(p, PRODUCT): PRODUCT for p in ("openai", "anthropic")},
)


def post(current, discount_bp, now, *, model=PRODUCT, provider="openai"):
    return decide_offer(
        current,
        hotkey=HK,
        provider=provider,
        model=model,
        discount_bp=discount_bp,
        signed_ts=now,
        now=now,
        policy=POLICY,
    )


def view(worker_id="wk_a", *, active=True, reason="", provider="openai", healthy=True, why=""):
    providers = {provider: ProviderView(slots=("aaaaaaaaaaaa",), healthy=healthy, reason=why)}
    return WorkerView(worker_id, HK, active, reason, providers)


# ------------------------------------------------------------------ price changes


def test_first_offer_is_active_at_once():
    o = post(None, 500, T0)
    assert (o.discount_bp, o.active_from, o.pending_active_at, o.withdrawn_at) == (
        500,
        T0,
        None,
        None,
    )


def test_larger_discount_applies_at_once():
    o = post(post(None, 500, T0), 800, T0 + 10)
    assert (o.discount_bp, o.active_from, o.pending_discount_bp) == (800, T0 + 10, None)


def test_price_increase_waits_and_the_old_price_stays_active():
    o = post(post(None, 500, T0), 200, T0 + 10)
    assert o.discount_bp == 500  # still the cheaper price
    assert (o.pending_discount_bp, o.pending_active_at) == (200, T0 + 10 + INCREASE_DELAY)
    assert o.active_from == T0


def test_posting_the_same_increase_again_does_not_restart_the_clock():
    pending = post(post(None, 500, T0), 200, T0 + 10)
    again = post(pending, 200, T0 + 500)
    assert again.pending_active_at == T0 + 10 + INCREASE_DELAY
    # A different increase is a new wait.
    other = post(pending, 100, T0 + 500)
    assert (other.pending_discount_bp, other.pending_active_at) == (100, T0 + 500 + INCREASE_DELAY)


@pytest.mark.parametrize("discount", [500, 900])
def test_equal_or_larger_discount_cancels_a_pending_increase(discount):
    pending = post(post(None, 500, T0), 200, T0 + 10)
    o = post(pending, discount, T0 + 20)
    assert (o.discount_bp, o.pending_discount_bp, o.pending_active_at) == (discount, None, None)
    # An equal discount changes nothing else: the offer has been active since T0.
    assert o.active_from == (T0 if discount == 500 else T0 + 20)


def test_withdrawing_and_offering_again_is_not_a_way_around_the_delay():
    active = post(None, 500, T0)
    gone = decide_withdrawal(active, signed_ts=T0 + 5, now=T0 + 5)
    assert (gone.withdrawn_at, gone.discount_bp) == (T0 + 5, 500)
    # Back at a higher price: it waits, and nothing is served meanwhile.
    back = post(gone, 100, T0 + 10)
    assert back.withdrawn_at == T0 + 5
    assert (back.pending_discount_bp, back.pending_active_at) == (100, T0 + 10 + INCREASE_DELAY)
    # Back at the same price or lower: at once.
    back = post(gone, 500, T0 + 10)
    assert (back.withdrawn_at, back.discount_bp, back.active_from) == (None, 500, T0 + 10)


@pytest.mark.parametrize("bad", [-1, 9991, True, 5.0, "500"])
def test_discount_must_be_an_integer_in_range(bad):
    with pytest.raises(MoneyError):
        post(None, bad, T0)


def test_policy_refuses_a_non_integer_delay():
    with pytest.raises(ValueError):
        OfferPolicy(increase_delay_s=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        OfferPolicy(increase_delay_s=-1)


# ------------------------------------------------------------------ eligibility


def test_eligible_offer_is_priced_at_retail_less_the_discount(world):
    retail = world.catalog.product(PRODUCT).retail
    st = evaluate(post(None, 1234, T0), world.catalog, [view()], POLICY)
    assert st.eligible and st.reason is OfferReason.ELIGIBLE and st.hint == ""
    assert st.price == retail.discounted(1234)
    assert (st.price.in_pico, st.price.out_pico) == (87660, 175320)  # integers, rounded down
    (route,) = st.routes
    assert route.route_id == f"miner:wk_a:openai:{PRODUCT}"
    assert (route.worker_id, route.hotkey, route.provider) == ("wk_a", HK, "openai")
    assert (route.product_id, route.upstream_model) == (PRODUCT, PRODUCT)
    assert route.price == st.price and route.discount_bp == 1234
    assert route.caps == ("stream",)


def test_a_miner_is_never_paid_more_than_retail(world):
    retail = world.catalog.product(PRODUCT).retail
    st = evaluate(post(None, 0, T0), world.catalog, [view()], POLICY)
    assert (st.price.in_pico, st.price.out_pico) == (retail.in_pico, retail.out_pico)


@pytest.mark.parametrize(
    ("model", "workers", "reason"),
    [
        ("example/no-such-model", [view()], OfferReason.UNKNOWN_PRODUCT),
        ("fugal/auto", [view()], OfferReason.NOT_OFFERABLE),
        ("fugu2", [view()], OfferReason.NOT_OFFERABLE),
        (PRODUCT, [], OfferReason.NO_SLOT),
        (PRODUCT, [view(provider="anthropic")], OfferReason.NO_SLOT),
        (PRODUCT, [view(active=False, reason="health_probation")], OfferReason.NO_ACTIVE_WORKER),
        (
            PRODUCT,
            [view(healthy=False, why="provider_missing")],
            OfferReason.PROVIDER_CHECK_FAILING,
        ),
    ],
)
def test_each_ineligibility_reason(world, model, workers, reason):
    st = evaluate(post(None, 500, T0, model=model), world.catalog, workers, POLICY)
    assert st.reason is reason and not st.eligible
    assert st.routes == ()
    assert st.hint  # every refusal tells the miner what to do


def test_reason_details_name_the_worker_or_provider_problem(world):
    st = evaluate(
        post(None, 500, T0),
        world.catalog,
        [view(active=False, reason="attestation_failed:x")],
        POLICY,
    )
    assert st.detail == "attestation_failed:x"
    st = evaluate(
        post(None, 500, T0), world.catalog, [view(healthy=False, why="saturated")], POLICY
    )
    assert st.detail == "saturated"


def test_withdrawn_and_waiting_offers_are_not_served(world):
    gone = decide_withdrawal(post(None, 500, T0), signed_ts=T0 + 1, now=T0 + 1)
    assert evaluate(gone, world.catalog, [view()]).reason is OfferReason.WITHDRAWN
    waiting = post(gone, 100, T0 + 2)
    assert evaluate(waiting, world.catalog, [view()]).reason is OfferReason.NOT_YET_ACTIVE


def test_another_hotkeys_worker_does_not_make_an_offer_eligible(world):
    other = WorkerView("wk_b", TestMiner(seed=2).address, True, "", view().providers)
    st = evaluate(post(None, 500, T0), world.catalog, [other], POLICY)
    assert st.reason is OfferReason.NO_SLOT


def test_only_serving_workers_get_a_route(world):
    workers = [
        view("wk_a"),
        view("wk_b", active=False, reason="health_probation"),
        view("wk_c", healthy=False, why="saturated"),
        view("wk_d", provider="anthropic"),
    ]
    st = evaluate(post(None, 500, T0), world.catalog, workers, POLICY)
    assert [r.worker_id for r in st.routes] == ["wk_a"]


def test_every_reason_has_a_hint_entry():
    assert set(HINTS) == set(OfferReason)


def test_upstream_model_resolution(world):
    cat = world.catalog
    # A catalog route for that provider names the upstream id.
    assert upstream_model_for(cat, "host-example", PRODUCT, {}) == "org/open-8b-instruct"
    # Otherwise a leading "<provider>/" is dropped, or the product id is used as is.
    assert upstream_model_for(cat, "example", PRODUCT, {}) == "open-8b"
    # No catalog id at that provider: none (the gateway never guesses one).
    assert upstream_model_for(cat, "openai", PRODUCT, {}) is None
    # An explicit override wins.
    assert upstream_model_for(cat, "openai", PRODUCT, {("openai", PRODUCT): "o-8b"}) == "o-8b"


# ------------------------------------------------------------------ end to end


async def test_delayed_increase_and_reliability_reset(world):
    wid = await world.make_active(discount_bp=2000)
    retail = world.catalog.product(PRODUCT).retail

    # A second worker of the same hotkey that does NOT serve this provider, and another
    # miner's worker: neither may be touched by the reset.
    side = world.net.add(
        FakeRelay(
            hotkey=world.miner.address,
            endpoint="https://relay-2.test",
            api_keys={"anthropic": ["sk-test-not-a-real-key-2"]},
        )
    )
    assert (await world.register(side)).status_code == 200
    other_miner = TestMiner(seed=2)
    world.chain.register(NETUID, other_miner.address, uid=12)
    world.registry.invite(other_miner.address)
    other_relay = world.net.add(
        FakeRelay(hotkey=other_miner.address, endpoint="https://relay-3.test")
    )
    other_wid = await world.make_active(other_relay, other_miner)
    await world.probes(2)

    def rel(worker_id):
        w = world.store.worker(worker_id)
        return (w.rel_ok, w.rel_fail)

    side_wid = world.store.workers(world.miner.address)[1].worker_id
    assert side_wid != wid
    before = {w: rel(w) for w in (wid, side_wid, other_wid)}
    assert before[wid][0] > 0 and before[side_wid][0] > 0 and before[other_wid][0] > 0

    # The miner raises the price (a smaller discount).
    resp = await world.offer(500)
    assert resp.status_code == 200
    posted_at = world.clock.t
    offer = resp.json()["offer"]
    assert offer["discount_bp"] == 2000
    assert offer["pending_increase"] == {
        "discount_bp": 500,
        "active_at": posted_at + INCREASE_DELAY,
    }
    assert offer["eligible"] is True

    # Until the delay ends the snapshot still carries the old, cheaper price.
    world.clock.advance(INCREASE_DELAY - 20)
    await world.registry.refresh_chain(world.clock.t)
    await world.registry.refresh_attestations(world.clock.t)
    await world.probes(1)  # moves the clock 10 s on
    assert world.clock.t == posted_at + INCREASE_DELAY - 10
    doc = world.registry.build_snapshot()
    route = next(w for w in doc["workers"] if w["worker_id"] == wid)["routes"][0]
    assert route["discount_bp"] == 2000
    assert route["price"]["out_pico"] == retail.discounted(2000).out_pico
    assert rel(wid)[0] > before[wid][0]  # counters kept counting

    # When it takes effect the price changes and the counters start again from zero.
    side_before, other_before = rel(side_wid), rel(other_wid)
    world.clock.advance(10)
    doc = world.registry.build_snapshot()
    route = next(w for w in doc["workers"] if w["worker_id"] == wid)["routes"][0]
    assert route["discount_bp"] == 500
    assert route["price"]["out_pico"] == retail.discounted(500).out_pico
    assert rel(wid) == (0, 0)
    assert world.store.worker(wid).rel_since == world.clock.t
    assert rel(side_wid) == side_before  # same hotkey, but no slot for this provider
    assert rel(other_wid) == other_before  # another miner
    assert world.the_offer()["pending_increase"] is None


async def test_larger_discount_over_http_applies_at_once_and_cancels_the_increase(world):
    wid = await world.make_active(discount_bp=1000)
    await world.offer(200)
    assert world.the_offer()["pending_increase"] is not None
    await world.offer(1500)
    offer = world.the_offer()
    assert (offer["discount_bp"], offer["pending_increase"]) == (1500, None)
    ok_before = world.store.worker(wid).rel_ok
    world.clock.advance(INCREASE_DELAY + 10)
    assert world.store.activate_due_offers(world.clock.t) == []
    assert world.store.worker(wid).rel_ok == ok_before  # a cancelled increase resets nothing
    assert M_OK <= ok_before
