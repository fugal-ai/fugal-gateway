"""A rate-limited account costs no ledger read, and a refusal for the running cap does not
use up the account's answers per minute (review of 2026-12-05, findings 1 and 2).

The per-minute limit depends on the account, which is known only once the ledger has been
read. The limiter remembers the last limit it applied to each account and checks it before
the read (the largest limit for an account it has not seen), so a flood from a limited
account reads the ledger at most its limit plus one times a window. A request refused
because the account already has its maximum running is refused before it is counted."""

from __future__ import annotations

import pytest

from fugal_gateway.config import GatewayConfig
from fugal_gateway.handlers.limits import RateLimiter

from . import world as W
from .test_exposure import bearer, slow, together
from .test_never_purchased import starter


@pytest.fixture
async def small(tmp_path):
    cfg = GatewayConfig(
        rate_limit_per_min=2,
        rate_limit_new_per_min=3,
        rate_limit_paid_per_min=4,
        max_running_unpurchased=2,  # the reviewer's probe: 2 at once
        grace_s=0.3,
        journal_path="x",
    )
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


def ledger_reads(world) -> int:
    return len([c for c in world.sb.calls if "account_state" in c.path])


@pytest.mark.parametrize("account, limit", [("free_only", 2), ("never_bought", 3), ("bought", 4)])
async def test_a_flood_from_a_limited_account_reads_the_ledger_a_bounded_number_of_times(
    small, account, limit
):
    if account == "never_bought":
        starter(small, 5_000_000, bought=False)
    elif account == "bought":
        starter(small, 5_000_000, bought=True)
    statuses = [(await small.post("/v1/chat/completions", W.chat())).status_code for _ in range(40)]
    assert statuses.count(200) == limit
    assert statuses.count(429) == 40 - limit
    assert ledger_reads(small) <= limit + 1


async def test_the_early_refusal_names_the_accounts_own_limit(small):
    starter(small, 5_000_000, bought=False)
    for _ in range(3):
        assert (await small.post("/v1/chat/completions", W.chat())).status_code == 200
    reads = ledger_reads(small)
    r = await small.post("/v1/messages", W.messages())
    assert r.status_code == 429
    err = r.json()["error"]
    assert (err["code"], err["limit"]) == ("answers_per_min", 3)
    assert "3" in err["message"]
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert ledger_reads(small) == reads  # refused before the read


async def test_an_unseen_account_is_checked_against_the_largest_limit():
    limiter = RateLimiter(600)
    assert limiter.applied("u|new") == 600
    limiter.hit("u|seen", 3)
    assert limiter.applied("u|seen") == 3
    limiter.remember("u|other", 60)
    assert limiter.applied("u|other") == 60
    assert not limiter.blocked("u|other", 60)  # remembering counts nothing


def test_the_remembered_limit_is_forgotten_with_the_window():
    limiter = RateLimiter(600, max_keys=2)
    limiter.hit("a", 3)
    limiter.hit("b", 4)
    limiter.hit("c", 5)  # evicts "a"
    assert limiter.applied("a") == 600
    assert (limiter.applied("b"), limiter.applied("c")) == (4, 5)


async def test_an_account_that_buys_credit_waits_at_most_one_window(small):
    """At its old limit when it buys: refused under the old limit (no read) until the
    window lets one in; that request reads the account and applies the new limit."""
    clock = [1000.0]
    small.gw.user_limiter = RateLimiter(
        small.gw.config.answers_per_min_ceiling, clock=lambda: clock[0]
    )
    starter(small, 5_000_000, bought=False)
    for _ in range(3):
        assert (await small.post("/v1/chat/completions", W.chat())).status_code == 200
    small.sb.purchased.add(W.USER)  # bought credit
    clock[0] += 30
    assert (await small.post("/v1/chat/completions", W.chat())).status_code == 429
    clock[0] += 30  # the first three leave the window
    for _ in range(4):
        assert (await small.post("/v1/chat/completions", W.chat())).status_code == 200
    assert (await small.post("/v1/chat/completions", W.chat())).status_code == 429


async def test_running_cap_refusals_do_not_use_up_the_minute(small):
    """Limit 3 a minute, 2 at once: three at once give two answers and one 429 for the
    running cap; the next request alone is answered (it was refused, not counted)."""
    starter(small, 5_000_000, bought=False)
    slow(small, 0.3)
    rs = await together(small, [("/v1/chat/completions", W.chat(), bearer())] * 3)
    assert sorted(r.status_code for r in rs) == [200, 200, 429]
    (refused,) = [r for r in rs if r.status_code == 429]
    assert refused.json()["error"]["code"] == "too_many_running"
    assert refused.headers["retry-after"] == "5"
    slow(small, 0.0)
    r = await small.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200, r.text
    assert len(small.gw.user_limiter._hits["u|" + W.USER]) == 3


# ---------------------------------------------------------------------------------------
# Review of b7b439c, finding A: a running slot is taken BEFORE the ledger read, against the
# cap last applied to the account (the largest cap for one not seen in the last window).


@pytest.fixture
async def roomy(tmp_path):
    """Per-minute limits out of the way, so only the running cap refuses."""
    cfg = GatewayConfig(
        rate_limit_per_min=600,
        rate_limit_new_per_min=600,
        rate_limit_paid_per_min=600,
        max_running_unpurchased=2,
        grace_s=0.3,
        journal_path="x",
    )
    w = W.build_world(tmp_path, config=cfg)
    yield w
    await w.aclose()


def slow_ledger(world, seconds: float) -> None:
    """Every allowance read takes ``seconds`` (a slow ledger)."""
    import asyncio

    inner = world.gw.billing._billing_for

    def billing_for(kind):
        b = inner(kind)
        if b is None or getattr(b, "_slowed", False):
            return b
        allowance = b.allowance

        async def slow_allowance(principal):
            await asyncio.sleep(seconds)
            return await allowance(principal)

        b.allowance = slow_allowance
        b._slowed = True
        return b

    world.gw.billing._billing_for = billing_for


async def test_slots_full_then_a_flood_reads_the_ledger_no_more(roomy):
    """A never-bought account (2 at once) with two long answers holding its slots, then
    30 requests one after another: 30 refusals for the running cap and no ledger read."""
    import asyncio

    starter(roomy, 5_000_000, bought=False)
    slow(roomy, 1.0)
    async with roomy.client() as c:
        held = [
            asyncio.create_task(c.post("/v1/chat/completions", json=W.chat(), headers=bearer()))
            for _ in range(2)
        ]
        for _ in range(100):
            if roomy.gw.exposure.running(W.USER) == 2 and ledger_reads(roomy) == 2:
                break
            await asyncio.sleep(0.01)
        reads = ledger_reads(roomy)
        codes = []
        for _ in range(30):
            r = await c.post("/v1/chat/completions", json=W.chat(), headers=bearer())
            codes.append((r.status_code, r.json()["error"]["code"]))
        assert codes == [(429, "too_many_running")] * 30
        assert ledger_reads(roomy) == reads  # refused before the read, every time
        assert [r.status_code for r in await asyncio.gather(*held)] == [200, 200]
    await roomy.settle()
    assert roomy.gw.exposure.running(W.USER) == 0


async def test_a_concurrent_burst_against_a_slow_ledger_reads_a_bounded_number_of_times(roomy):
    """A free-only account (2 at once) sends 40 at once while each ledger read takes 50 ms:
    at most the ceiling's worth of reads (an account not seen yet), not 40."""
    slow_ledger(roomy, 0.05)
    slow(roomy, 0.2)
    rs = await together(roomy, [("/v1/chat/completions", W.chat(), bearer())] * 40)
    codes = [r.status_code for r in rs]
    # Two hold the account's two slots (answered, or refused for the free tier's spend
    # ceiling while the other is in flight); the rest are the running cap's 429.
    assert codes.count(429) == 38, codes
    ceiling = roomy.gw.exposure.ceiling()
    assert ledger_reads(roomy) <= ceiling
    assert roomy.gw.exposure.running(W.USER) == 0
    # The account's cap is now remembered: a second burst reads at most that many.
    before = ledger_reads(roomy)
    rs = await together(roomy, [("/v1/chat/completions", W.chat(), bearer())] * 40)
    assert [r.status_code for r in rs].count(429) == 38
    assert ledger_reads(roomy) - before <= 2


@pytest.mark.parametrize(
    "body, path, status",
    [
        (b"{not json", "/v1/chat/completions", 400),
        (
            {"model": "no/such-model", "messages": [{"role": "user", "content": "hi"}]},
            "/v1/chat/completions",
            404,
        ),
        ({"model": "fugal/auto", "messages": []}, "/v1/messages", 400),
    ],
)
async def test_no_slot_leaks_on_an_early_return(roomy, body, path, status):
    async with roomy.client() as c:
        for _ in range(12):  # more than any cap: a leaked slot would turn these into 429s
            if isinstance(body, bytes):
                r = await c.post(
                    path, content=body, headers={**bearer(), "content-type": "application/json"}
                )
            else:
                r = await c.post(path, json=body, headers=bearer())
            assert r.status_code == status, r.text
    assert roomy.gw.exposure.running(W.USER) == 0


async def test_no_slot_leaks_when_the_ledger_is_down_or_the_account_cannot_pay(roomy):
    roomy.sb.fail("/rest/v1/rpc/account_state", 500)
    for _ in range(10):
        assert (await roomy.post("/v1/chat/completions", W.chat())).status_code == 503
    assert roomy.gw.exposure.running(W.USER) == 0
    roomy.sb.heal()
    starter(roomy, 0, bought=False)
    named = {"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
    for _ in range(10):
        assert (await roomy.post("/v1/chat/completions", named)).status_code == 402
    assert roomy.gw.exposure.running(W.USER) == 0


def test_a_stale_remembered_cap_holds_back_for_at_most_one_window():
    """An account remembered at the never-bought cap (2) that then buys credit: refused
    under 2 only while the memory is fresh; after one window its row is read again."""
    from fugal_gateway.billing.exposure import (
        CAP_MEMORY_S,
        Exposure,
        ExposureLimits,
        ExposureRefused,
    )
    from fugal_gateway.contracts.types import PayTier

    clock = [0.0]
    ex = Exposure(
        ExposureLimits(paid_max_running=8, unpurchased_max_running=2), clock=lambda: clock[0]
    )
    a = ex.provisional("acct")
    ex.confirm(a, PayTier.PAID, readings=_bought(False))  # never bought: cap 2
    b = ex.provisional("acct")
    ex.confirm(b, PayTier.PAID, readings=_bought(False))
    with pytest.raises(ExposureRefused):
        ex.provisional("acct")  # remembered cap 2: no read
    clock[0] += CAP_MEMORY_S + 1
    c = ex.provisional("acct")  # forgotten: the ceiling (8), so its row is read
    assert ex.confirm(c, PayTier.PAID, readings=_bought()) is c  # bought now: cap 8
    for h in (a, b, c):
        h.release()
    assert ex.running("acct") == 0


def test_confirm_refuses_and_releases_above_the_true_cap():
    from fugal_gateway.billing.exposure import Exposure, ExposureLimits, ExposureRefused
    from fugal_gateway.contracts.types import PayTier

    ex = Exposure(ExposureLimits(free_max_running=2, paid_max_running=8))
    holds = [ex.provisional("acct") for _ in range(3)]  # unseen: the ceiling, 8
    ex.confirm(holds[0], PayTier.FREE)
    ex.confirm(holds[1], PayTier.FREE)
    with pytest.raises(ExposureRefused) as e:
        ex.confirm(holds[2], PayTier.FREE)
    assert e.value.status == 429
    assert ex.running("acct") == 2  # the refused one gave its slot back
    with pytest.raises(ExposureRefused):
        ex.provisional("acct")  # the cap 2 is remembered
    for h in holds:
        h.release()
    assert ex.running("acct") == 0


def _bought(bought: bool = True):
    from fugal_gateway.billing.allowance import AccountState, FreeTierLimits, LedgerReadings

    return LedgerReadings(
        account=AccountState(
            credit_micro=1, requests_today=0, cost_micro_today=0, purchased_ever=bought
        ),
        platform=None,
        limits=FreeTierLimits(daily_reqs=0, daily_pico=0, monthly_pico=0),
    )
