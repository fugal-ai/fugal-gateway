"""The router's time is shared fairly (2026-12-05; handlers/limits.RouterShare).

The router does one forward pass at a time: about 0.8 s fixed plus 10 ms per prompt token
on the production box, at most 2,048 tokens (about 21 s), so the whole product has about
60 router seconds a minute. A ``fugal/auto`` pick is charged its ESTIMATED pass before it
queues (two UTF-8 bytes a token, conservative) and re-sized to its MEASURED pass once it has
run: an account that bought credit may use 40% of that a minute (24 s), a free-tier or
never-bought account 20% (12 s), and so may each address such accounts come from (an
oversize charge holds an address for one window at most). An account may have at most 2
picks waiting (1 for a free-tier or never-bought account). Named models never touch any of
it."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from fugal_gateway.config import GatewayConfig
from fugal_gateway.handlers.limits import CostLimiter, RouterShare, ShareCharge, address_key
from fugal_gateway.handlers.picks import (
    ClientGone,
    PickRunner,
    RouterBusy,
    TooManyQueued,
    estimate_pass_s,
    unless_gone,
)
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .test_exposure import bearer
from .test_never_purchased import starter

ERR_429 = load_fixture("error_rate_limited")
AT_CAP = "word " * 3000  # past the router's 2,048 tokens: about 21.3 s of router time


def real_pass_s(query: str) -> float:
    """What a pass over ``query`` takes on the production box (2026-12-05): 0.8 s plus
    10 ms a token, English at about four bytes a token, at most 2,048 tokens."""
    return 0.8 + min(len(query.encode()) // 4 + 1, 2048) * 0.010


def passes_take(world, real=real_pass_s) -> None:
    """The world's router passes take ``real(query)`` seconds, as the runner measures them
    (its clock moves by that much during the pass), so a pick's charge is re-sized to it."""
    clock = Clock(0.0)
    world.gw.picks._clock = clock
    for name in ("pick", "ranking"):
        inner = getattr(world.picker, name, None)
        if inner is None:
            continue

        def timed(query, *a, _inner=inner, **kw):
            clock.t += real(query)
            return _inner(query, *a, **kw)

        setattr(world.picker, name, timed)


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ------------------------------------------------------------------ the arithmetic


def test_the_defaults_are_shares_of_one_capacity():
    cfg = GatewayConfig.from_env({})
    assert cfg.router_capacity == 60.0  # one worker
    assert (cfg.router_s_per_min, cfg.router_s_per_min_new) == (24.0, 12.0)
    assert (cfg.pick_queued, cfg.pick_queued_new) == (2, 1)
    # More workers, or a faster box (its capacity in estimated seconds), scale both.
    two = GatewayConfig.from_env({"FUGAL_GATEWAY_PICK_WORKERS": "2"})
    assert (two.router_s_per_min, two.router_s_per_min_new) == (48.0, 24.0)
    fast = GatewayConfig.from_env({"FUGAL_GATEWAY_ROUTER_CAPACITY_S": "120"})
    assert (fast.router_s_per_min, fast.router_s_per_min_new) == (48.0, 24.0)
    custom = GatewayConfig.from_env(
        {
            "FUGAL_GATEWAY_PICK_SHARE_PCT": "50",
            "FUGAL_GATEWAY_PICK_SHARE_NEW_PCT": "0",
            "FUGAL_GATEWAY_PICK_QUEUED": "3",
            "FUGAL_GATEWAY_PICK_QUEUED_NEW": "0",
        }
    )
    assert (custom.router_s_per_min, custom.router_s_per_min_new) == (30.0, 0.0)
    assert (custom.pick_queued, custom.pick_queued_new) == (3, 0)
    # Two accounts at the buyers' share leave a fifth of the box for everyone else.
    assert 2 * cfg.router_s_per_min < cfg.router_capacity


def test_budget_arithmetic_and_a_truthful_retry_after():
    clock = Clock()
    budget = CostLimiter(24.0, clock=clock)
    assert not budget.spend("k", 10.0)
    clock.t += 10
    assert not budget.spend("k", 10.0)
    assert budget.spent("k") == 20.0
    # 5 more does not fit until the first 10 leaves the window, at 1060: 50 s from 1010.
    assert budget.spend("k", 5.0) and budget.retry_after("k", 5.0) == 50
    clock.t = 1059.0
    assert budget.spend("k", 5.0)
    clock.t = 1060.0
    assert not budget.spend("k", 5.0)
    assert budget.retry_after("k", 1.0) == 1  # 15 spent, 1 fits


def test_a_cost_larger_than_the_budget_runs_once_and_keeps_the_average():
    """A pass longer than the whole budget is admitted on an empty window (else it could
    never run), and is then remembered for proportionally longer: 35 s on a 12 s budget
    keeps the key out for 175 s, so the average stays at 12 s a minute."""
    clock = Clock()
    budget = CostLimiter(12.0, clock=clock)
    assert not budget.spend("k", 35.0)
    assert budget.spend("k", 0.5)
    assert budget.retry_after("k", 0.5) == 175
    clock.t += 174.0
    assert budget.spend("k", 0.5)
    clock.t += 1.0
    assert not budget.spend("k", 0.5)


def test_retry_after_is_always_a_time_spend_admits():
    import random

    rng = random.Random(7)
    for _ in range(300):
        clock = Clock()
        budget = CostLimiter(rng.choice([5.0, 12.0, 24.0]), clock=clock)
        for _ in range(rng.randint(1, 8)):
            clock.t += rng.choice([0.0, 0.5, 3.0, 20.0])
            budget.spend("k", rng.choice([0.2, 1.0, 6.0, 35.0]))
        cost = rng.choice([0.2, 1.0, 6.0, 35.0])
        if budget.fits("k", cost):
            continue
        wait = budget.retry_after("k", cost)
        start = clock.t
        if wait > 1:  # the earliest whole second: one second less is too early
            clock.t = start + wait - 1
            assert not budget.fits("k", cost), (wait, cost)
        clock.t = start + wait
        assert budget.fits("k", cost), (wait, cost)


def test_a_new_account_is_charged_per_address_too():
    clock = Clock()
    share = RouterShare(24.0, 12.0, clock=clock)
    a = share.take("a", "203.0.113.9", 10.0, new=True)
    assert isinstance(a, ShareCharge)
    # Another free account from the same address: its own budget is untouched, the
    # address's is not.
    late = share.take("b", "203.0.113.9", 10.0, new=True)
    assert isinstance(late, int) and late >= 59
    assert isinstance(share.take("b", "198.51.100.7", 10.0, new=True), ShareCharge)
    # Nothing was charged for the refusal; giving back a pick that never ran frees it.
    share.give_back(a)
    assert isinstance(share.take("c", "203.0.113.9", 10.0, new=True), ShareCharge)
    # A buyer is charged on its own budget only.
    assert isinstance(share.take("p", None, 20.0, new=False), ShareCharge)
    assert isinstance(share.take("p", None, 5.0, new=False), int)


def test_a_charge_is_resized_to_the_measured_pass():
    """Charged its estimate before the pass, then what the pass really took: more (a
    dense prompt the estimate under-read) or less (a refund)."""
    clock = Clock()
    share = RouterShare(24.0, 12.0, clock=clock)
    c = share.take("p", None, 5.0, new=False)
    share.settle(c, 21.0)
    assert share.paid.spent("a|p") == pytest.approx(21.0)
    d = share.take("q", None, 20.0, new=False)
    share.settle(d, 1.0)
    assert share.paid.spent("a|q") == pytest.approx(1.0)
    assert isinstance(share.take("q", None, 20.0, new=False), ShareCharge)  # refunded


def test_giving_back_takes_back_its_own_charge_not_one_of_the_same_size():
    clock = Clock()
    budget = CostLimiter(24.0, clock=clock)
    first = budget.charge("k", 5.0)
    clock.t += 50
    second = budget.charge("k", 5.0)
    budget.unspend("k", first)
    clock.t += 15  # the first charge would have aged out now; the second must still count
    assert budget.spent("k") == pytest.approx(5.0)
    budget.unspend("k", second)
    assert budget.spent("k") == 0.0


def test_one_long_prompt_holds_an_address_for_one_window_at_most():
    """A 9,000-character prompt costs more than the address's 12 s: it runs on an empty
    window and then keeps that address (an office, a carrier's NAT) out for one window,
    not about 100 s; the account itself keeps the proportional rule."""
    clock = Clock()
    share = RouterShare(24.0, 12.0, clock=clock)
    big = estimate_pass_s(len(("x" * 9000).encode()))
    assert big > 12.0
    assert isinstance(share.take("a", "203.0.113.9", big, new=True), ShareCharge)
    late = share.take("b", "203.0.113.9", 1.0, new=True)
    assert isinstance(late, int) and late <= 60
    clock.t += 60.5
    assert isinstance(share.take("b", "203.0.113.9", 1.0, new=True), ShareCharge)
    # The account that sent it is held for proportionally longer (its own average).
    assert isinstance(share.take("a", "198.51.100.7", 1.0, new=True), int)


def test_ipv6_addresses_share_a_budget_per_64():
    assert address_key("2001:db8:1:2:aaaa::1") == address_key("2001:db8:1:2:bbbb::9")
    assert address_key("2001:db8:1:2::1") == "2001:db8:1:2::/64"
    assert address_key("2001:db8:1:3::1") != address_key("2001:db8:1:2::1")
    assert address_key("::ffff:203.0.113.9") == "203.0.113.9"
    assert address_key("203.0.113.9") == "203.0.113.9"
    clock = Clock()
    share = RouterShare(24.0, 12.0, clock=clock)
    assert isinstance(share.take("a", "2001:db8:1:2::1", 10.0, new=True), ShareCharge)
    assert isinstance(share.take("b", "2001:db8:1:2:ffff::7", 10.0, new=True), int)


# ------------------------------------------------------------------ through the app


@pytest.fixture
async def shared(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, journal_path="x")
    w = W.build_world(tmp_path, config=cfg)
    passes_take(w)
    yield w
    await w.aclose()


def assert_429(r, code: str, limit: int) -> int:
    assert r.status_code == 429, r.text
    assert_same_shape(r.json(), ERR_429, "429")
    err = r.json()["error"]
    assert (err["type"], err["code"], err["limit"]) == ("rate_limit_error", code, limit)
    assert r.headers["x-fugal-error-code"] == code
    return int(r.headers["retry-after"])


@pytest.mark.parametrize(
    "path, make", [("/v1/chat/completions", W.chat), ("/v1/messages", W.messages)]
)
async def test_router_seconds_per_minute_are_a_429_with_when_to_retry(shared, path, make):
    """A free-tier account (12 s a minute): one message at the router's cap runs, the
    next pick is refused before it queues; nothing is picked, reserved or called."""
    body = make()
    body["messages"] = [{"role": "user", "content": AT_CAP}]
    assert (await shared.post(path, body)).status_code == 200
    picks = len(shared.picker.calls)
    r = await shared.post(path, make())
    retry = assert_429(r, "router_seconds_per_min", 12)
    cost = real_pass_s(AT_CAP)  # the measured pass: what the charge was re-sized to
    assert retry == pytest.approx(60 * cost / 12, abs=2)  # about 107 s
    assert "about 12 seconds of router time a minute" in r.json()["error"]["message"]
    assert "name a model" in r.json()["error"]["message"]
    assert len(shared.picker.calls) == picks and len(shared.rows()) == 1


async def test_a_buyer_has_the_larger_share(shared):
    starter(shared, 5_000_000, bought=True)
    body = W.chat(messages=[{"role": "user", "content": AT_CAP}])
    assert (await shared.post("/v1/chat/completions", body)).status_code == 200
    assert (await shared.post("/v1/chat/completions", W.chat())).status_code == 200  # 24 s
    r = await shared.post("/v1/chat/completions", body)
    assert_429(r, "router_seconds_per_min", 24)


async def test_named_models_never_touch_the_router_share(shared):
    starter(shared, 5_000_000, bought=True)
    body = W.chat(messages=[{"role": "user", "content": AT_CAP}])
    assert (await shared.post("/v1/chat/completions", body)).status_code == 200
    assert (await shared.post("/v1/chat/completions", body)).status_code == 429
    spent = shared.gw.router_share.paid.spent("a|" + W.USER)
    for _ in range(3):
        r = await shared.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert r.status_code == 200, r.text
    assert shared.gw.router_share.paid.spent("a|" + W.USER) == spent
    assert shared.gw.picks.status()["passes"] == 1


class GatedPicker(W.PricedPicker):
    """A router whose passes end when the test says so."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.release = threading.Event()

    def pick(self, query, *, max_tokens, client_system):
        self.release.wait(5.0)
        return super().pick(query, max_tokens=max_tokens, client_system=client_system)


async def test_an_account_may_have_only_so_many_picks_waiting(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, journal_path="x")
    picker = GatedPicker(entries=W.DEFAULT_ENTRIES, always=W.ENTRY)
    w = W.build_world(tmp_path, config=cfg, picker=picker)
    try:
        starter(w, 5_000_000, bought=True)  # a buyer: 2 waiting
        tasks = [
            asyncio.create_task(w.post("/v1/chat/completions", W.chat(), bearer()))
            for _ in range(3)
        ]
        while w.gw.picks.waiting < 2:  # one running, two waiting
            await asyncio.sleep(0.01)
        r = await w.post("/v1/chat/completions", W.chat())
        retry = assert_429(r, "too_many_queued_picks", 2)
        assert 1 <= retry <= 60
        assert "at most 2 at once" in r.json()["error"]["message"]
        # Refused before it took a place: its router time was given back.
        assert w.gw.router_share.paid.spent("a|" + W.USER) == pytest.approx(
            3 * estimate_pass_s(len(W.PROMPT))
        )
        picker.release.set()
        assert [t.status_code for t in await asyncio.gather(*tasks)] == [200] * 3
    finally:
        picker.release.set()
        await w.aclose()


async def test_the_waiting_cap_is_per_account():
    """One waiting for a free-tier or never-bought account (with one worker its running cap
    of 2 already allows no more; with more workers this binds). Another account may still
    queue, and a refused one takes no place."""
    gate = threading.Event()
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    busy = asyncio.create_task(runner.run(gate.wait, 5.0))
    while runner.running < 1:
        await asyncio.sleep(0.01)
    waiting = asyncio.create_task(runner.run(gate.wait, 5.0, owner="new", max_queued=1))
    while runner.waiting < 1:
        await asyncio.sleep(0.01)
    with pytest.raises(TooManyQueued) as e:
        await runner.run(gate.wait, 5.0, owner="new", max_queued=1)
    assert e.value.limit == 1 and runner.waiting == 1 and runner.queued("new") == 1
    other = asyncio.create_task(runner.run(gate.wait, 5.0, owner="other", max_queued=1))
    while runner.waiting < 2:
        await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(busy, waiting, other)
    assert runner.queued("new") == 0 and runner.queued("other") == 0


async def test_the_router_busy_503_says_when_to_retry(tmp_path):
    cfg = GatewayConfig(
        rate_limit_per_min=0, grace_s=0.3, journal_path="x", pick_queue=0, pick_queued=0
    )
    picker = GatedPicker(entries=W.DEFAULT_ENTRIES, always=W.ENTRY)
    w = W.build_world(tmp_path, config=cfg, picker=picker)
    try:
        starter(w, 5_000_000, bought=True)
        body = W.chat(messages=[{"role": "user", "content": "word " * 400}])
        first = asyncio.create_task(w.post("/v1/chat/completions", body, bearer()))
        while w.gw.picks.running < 1:
            await asyncio.sleep(0.01)
        r = await w.post("/v1/chat/completions", W.chat())  # no place in the queue
        assert r.status_code == 503
        assert_same_shape(r.json(), load_fixture("error_router_busy"), "503")
        assert r.json()["error"]["code"] == "router_busy"
        assert r.headers["x-fugal-error-code"] == "router_busy"
        # What is left of the running pass by its estimate (2,000 bytes: 1,001 tokens at
        # 10 ms plus the 0.8 s fixed cost: about 11 s).
        assert 10 <= int(r.headers["retry-after"]) <= 12
        # The refused pick never ran: its router time was given back.
        assert w.gw.router_share.paid.spent("a|" + W.USER) == pytest.approx(
            estimate_pass_s(len("word " * 400))
        )
        picker.release.set()
        assert (await first).status_code == 200
    finally:
        picker.release.set()
        await w.aclose()


async def test_the_preview_says_when_to_retry_when_the_router_is_busy(tmp_path):
    cfg = GatewayConfig(rate_limit_per_min=0, grace_s=0.3, journal_path="x", route_queue=0)
    picker = GatedPicker(entries=W.DEFAULT_ENTRIES, always=W.ENTRY)
    w = W.build_world(tmp_path, config=cfg, picker=picker)
    try:
        starter(w, 5_000_000, bought=True)
        first = asyncio.create_task(w.post("/v1/chat/completions", W.chat(), bearer()))
        while w.gw.picks.running < 1:
            await asyncio.sleep(0.01)
        r = await w.post("/v1/route", {"query": "2+2?"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "router_busy"
        assert int(r.headers["retry-after"]) >= 1
        picker.release.set()
        await first
    finally:
        picker.release.set()
        await w.aclose()


# ------------------------------------------------------------------ hanging up


class Gone:
    """A receive channel whose client has already hung up."""

    async def receive(self):
        return {"type": "http.disconnect"}


async def test_a_caller_already_gone_starts_no_pass_even_on_an_idle_router():
    ran = []
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    with pytest.raises(ClientGone):
        await unless_gone(Gone().receive, runner.run(lambda: ran.append(1)))
    assert ran == [] and runner.running == 0 and runner.status()["passes"] == 0


async def test_a_caller_that_leaves_while_queued_gets_its_router_time_back(tmp_path):
    from .test_pick_queue import Channel

    share = RouterShare(24.0, 12.0)
    runner = PickRunner(workers=1, timeout_s=2.0, wait_s=2.0)
    gate = threading.Event()
    busy = asyncio.create_task(runner.run(lambda: gate.wait(5.0)))
    while runner.running < 1:
        await asyncio.sleep(0.01)
    charge = share.take("a", None, 3.0, new=False)
    assert isinstance(charge, ShareCharge)
    ran: list[bool] = []
    channel = Channel()
    task = asyncio.create_task(
        unless_gone(channel.receive, runner.run(lambda: None, on_start=lambda: ran.append(True)))
    )
    while runner.waiting < 1:
        await asyncio.sleep(0.01)
    channel.gone.set()
    with pytest.raises(ClientGone):
        await task
    if not ran:  # what the answer path does
        share.give_back(charge)
    assert ran == [] and share.paid.spent("a|a") == 0.0
    gate.set()
    await busy


# ------------------------------------------------------------------ fairness, simulated


SCALE = 100.0  # 1 simulated second = 10 ms of real time


async def simulate(
    *, share_on: bool, seconds: float = 2.5, real_factor: float = 1.0
) -> list[float | None]:
    """Two heavy accounts send messages at the router's cap as fast as they are let in;
    a third sends a short question every simulated 10 s. Real components (RouterShare,
    PickRunner, the answer path's order: charge the estimate, queue with its cap, give back
    if never started, re-size to the measured pass once it ran), with every duration divided
    by SCALE and the CURRENT constants (``estimate_pass_s``: 0.8 s fixed, 10 ms a token, two
    bytes a token). A pass does not take its estimate: it takes the production box's real
    time for English text (0.8 s plus 10 ms per four bytes, at most 2,048 tokens) times
    ``real_factor``. ``share_on=False`` turns the per-account budgets off and keeps
    everything else, the per-account queue cap included, so the difference is the share
    alone. Returns the third account's waits in simulated seconds (None: refused)."""
    window = 60.0 / SCALE
    share = RouterShare(
        24.0 / SCALE if share_on else 0.0, 12.0 / SCALE if share_on else 0.0, window
    )
    runner = PickRunner(
        workers=1,
        timeout_s=4 * 90.0 / SCALE,
        wait_s=60.0 / SCALE,
        max_waiting=16,
        seconds_per_token=0.010 / SCALE,
        fixed_s=0.8 / SCALE,
    )
    heavy_size, short_size = 10**6, 200
    end = time.monotonic() + seconds

    def real(size: int) -> float:
        return real_factor * (0.8 + min(size // 4 + 1, 2048) * 0.010) / SCALE

    async def ask(account: str, size: int) -> float | None:
        c = runner.estimate(size)
        charge = share.take(account, None, c, new=False)
        if not isinstance(charge, ShareCharge):
            return None
        ran: list[bool] = []
        took = real(size)
        start = time.monotonic()
        try:
            await runner.run(
                time.sleep,
                took,
                size=size,
                owner=account,
                max_queued=2,
                on_start=lambda: ran.append(True),
                on_done=lambda measured: share.settle(charge, measured),
            )
        except (TooManyQueued, RouterBusy):
            if not ran:
                share.give_back(charge)
            return None
        return (time.monotonic() - start - took) * SCALE  # the wait before its pass

    async def heavy(account: str) -> None:
        pending: set[asyncio.Task] = set()
        while time.monotonic() < end:
            pending.add(asyncio.create_task(ask(account, heavy_size)))
            await asyncio.sleep(0.002)
            pending = {t for t in pending if not t.done()}
        await asyncio.gather(*pending)

    async def light() -> list[float | None]:
        waits = []
        await asyncio.sleep(0.05)
        while time.monotonic() < end:
            waits.append(await ask("third", short_size))
            await asyncio.sleep(10.0 / SCALE)
        return waits

    results = await asyncio.gather(heavy("h1"), heavy("h2"), light())
    return results[2]


async def test_two_heavy_accounts_cannot_push_a_third_past_the_queue_timeout():
    waits = await simulate(share_on=True)
    assert waits and all(w is not None for w in waits), waits
    # At worst it waits for the one pass already running (about 21 s at the cap), never
    # the 60 s after which a waiting pick is refused.
    assert max(waits) < 45, waits


async def test_the_third_account_gets_through_when_passes_take_four_times_the_estimate():
    """Passes that really take 4x what they were estimated at (a slower box, a denser
    prompt than the estimate assumed): the budgets are re-sized to the measured time, so
    the heavy accounts are held to real router seconds and the third still gets through."""
    waits = await simulate(share_on=True, seconds=4.0, real_factor=4.0)
    assert waits and any(w is not None for w in waits), waits
    served = [w for w in waits if w is not None]
    assert max(served) < 60, waits


async def test_without_the_share_the_same_load_starves_the_third_account():
    """The same load, the per-account queue cap kept, the budgets off: the heavy accounts'
    passes fill the router and the third account's picks wait past the queue's timeout."""
    waits = await simulate(share_on=False, seconds=2.5)
    assert any(w is None or w >= 45 for w in waits), waits
