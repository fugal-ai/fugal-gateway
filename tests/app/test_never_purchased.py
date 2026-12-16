"""An account that has never bought credit (its credit is only the one-time starter credit,
fugal-web 2026-12-04) is reserved at its worst case (``billing.exposure``,
``never_purchased``): its paid requests are reserved at their full worst case, a router
pick without ``max_tokens`` included (the full output budget the pick is sent with), and at
most 4 run at once (2 until 2026-12-05). Since 2026-12-05 an account whose database has
no purchase column yet (unknown) is held to the same rules: unknown takes the side that is
safe for money. Buyers and the free tier keep the rules they had."""

from __future__ import annotations

import pytest

from fugal_gateway.handlers import run as run_module
from tests.fakes.picker import FakeEntry

from . import world as W
from .test_exposure import bearer, refused, slow, together

# A full-budget answer on gpt-6.1-sol@high (budget 32000): what OpenRouter would report.
FULL_USAGE = {"prompt_tokens": 40, "completion_tokens": 32_000, "total_tokens": 32_040}
FULL_COST = "0.32005"  # 40 x $1.25/M + 32000 x $10/M
FULL_BILL_MICRO = 448_070  # x 1.4 (legacy_margin on the pinned call)
ONE_DOLLAR = 1_000_000

# The costliest real menu entry's shape (CONTRACTS.md 2a: about $7.18 at full budget).
ASTRA = "openai/gpt-6.2-astra@max"
ASTRA_ENTRY = FakeEntry(
    ASTRA,
    {
        "model": "openai/gpt-6.2-astra",
        "max_tokens": 128_000,
        "reasoning": {"effort": "max"},
        "provider": {"order": ["openai"], "allow_fallbacks": False},
    },
    0.004,
    3_000,
)
ASTRA_PRICES = (10_000_000, 40_000_000)  # $10 / $40 per million in / out


def starter(world: W.World, credit_micro: int = ONE_DOLLAR, *, bought: bool | None = False):
    """W.USER with no free answers left and ``credit_micro`` of credit. ``bought``: False a
    starter-only account, True a buyer, None a database without the purchase column."""
    world.paid(credit_micro=credit_micro)
    world.sb.purchased_column = bought is not None
    world.sb.purchased = {W.USER} if bought else set()


def full_budget_answers(world: W.World) -> None:
    world.openrouter.usage = dict(FULL_USAGE)
    world.openrouter.cost_text = FULL_COST


def call(wire: str, stream: bool) -> tuple[str, dict]:
    if wire == "openai":
        return "/v1/chat/completions", W.chat(stream=stream)
    # The Anthropic wire always carries max_tokens; a huge one is capped at the entry's.
    return "/v1/messages", W.messages(max_tokens=1_000_000, stream=stream)


def reservations(monkeypatch) -> list:
    seen: list = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire", ["openai", "anthropic"])
async def test_eight_router_requests_at_once_cannot_overdraw_one_dollar(world, wire, stream):
    starter(world)
    full_budget_answers(world)
    slow(world)
    path, body = call(wire, stream)
    rs = await together(world, [(path, body, bearer())] * 8)
    codes = sorted(r.status_code for r in rs)
    # 4 may run at once (2026-12-05); since the review of 394b210 each router request
    # without max_tokens gets an even share of the balance across the answers the account
    # may still start (about $0.25 each here, above the entry's floor), so 4 are served and
    # the rest are refused by the cap (429). The fake bills 32000 tokens whatever it was
    # sent: each bill is held to its reservation, and the balance never goes below zero.
    # (On /v1/messages max_tokens is always sent, capped at the entry's 32000: not fitted,
    # each held at ~$0.45, so the reservation admits 2.)
    served = 4 if wire == "openai" else 2
    assert codes.count(200) == served and set(codes) - {200} <= {402, 429}
    for r in rs:
        if r.status_code == 429:
            assert "running" in refused(r, 429, "rate_limit_error")
        elif r.status_code == 402:
            assert refused(r, 402, "insufficient_credit")
    rows = world.rows()
    assert len(rows) == served and world.openrouter.calls == served
    for row in rows:
        assert row["state"] == "settled" and 0 < row["bill_micro"] <= FULL_BILL_MICRO
        assert row["collected_micro"] == row["bill_micro"]  # all of it collected
        assert row["purchased_ever"] == 0
    assert world.sb.balance(W.USER) >= 0
    assert world.gw.exposure.reserved_pico(W.USER) == 0
    assert world.gw.exposure.running(W.USER) == 0


async def test_buyers_are_admitted_on_the_full_worst_case_too(world):
    """Since the review of ba2fb42 (the lead's decision): a buyer's router pick is reserved
    at its full budget as well (it was the statistical bound, max(4096, 4 x mean) = 10000
    tokens, and $1 admitted 7 full-budget answers, the balance going about $2.14 below
    zero). Since the review of 394b210 a router request without max_tokens gets an even
    share of the balance (at least the entry's 10000-token floor): of 8 at once on $1, the
    ones whose floor still fits are served, the balance never below zero."""
    starter(world, bought=True)
    world.openrouter.per_request = lambda body: (
        {"prompt_tokens": 40, "completion_tokens": int(body["max_tokens"])},
        "%.12f" % ((40 * 1_250_000 + int(body["max_tokens"]) * 10_000_000) / 1e12),
    )
    slow(world)
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 8)
    codes = sorted(r.status_code for r in rs)
    # The first, alone, gets its entry's full budget (it fits, review of b6625cb); the
    # next ones an even share of what is left, at least the floor, while it lasts.
    assert codes.count(200) >= 3 and set(codes) <= {200, 402}
    assert all(10_000 <= q.json["max_tokens"] <= 32_000 for q in world.openrouter.requests)
    assert world.sb.balance(W.USER) >= 0


@pytest.mark.parametrize("unknown", ["column_missing", "null"])
async def test_an_unknown_purchase_cannot_overdraw_either(world, unknown):
    """2026-12-05 (it was the buyers' rule, and the $1 account above ended near -$2.14): a
    database without the column, or one that returns it as null, is held to the starter
    rules: at most 4 at once, the balance never below zero."""
    starter(world, bought=None if unknown == "column_missing" else True)
    world.sb.purchased_null = unknown == "null"
    full_budget_answers(world)
    slow(world)
    rs = await together(world, [("/v1/chat/completions", W.chat(), bearer())] * 8)
    assert sorted(r.status_code for r in rs).count(200) == 4
    assert world.sb.balance(W.USER) >= 0


async def test_reservations_and_admissions_are_identical_for_unknown_and_never_bought(
    tmp_path, monkeypatch
):
    """The same requests from a starter-only account (purchased_ever false) and from a
    database without the column are reserved alike and admitted alike (2026-12-05: it was
    alike with a buyer's): router, router with max_tokens, named model."""
    got = {}
    for bought in (False, None):
        (tmp_path / str(bought)).mkdir()
        world = W.build_world(tmp_path / str(bought))
        try:
            seen = reservations(monkeypatch)
            starter(world, 5 * ONE_DOLLAR, bought=bought)
            for body in (W.chat(), W.chat(max_tokens=2_000), W.chat(model=W.MODEL)):
                r = await world.post("/v1/chat/completions", body)
                assert r.status_code == 200
            got[bought] = [(p.max_tokens, p.hold.reserved_pico, p.pay_tier) for p in seen]
        finally:
            await world.aclose()
    assert got[False] == got[None]


async def test_the_free_tier_is_unchanged_for_a_starter_account(tmp_path, monkeypatch):
    """A starter account with free answers left is served on the free tier with the same
    in-flight estimate as a buyer's, and nothing is reserved against its credit."""
    got = {}
    for bought in (True, False):
        (tmp_path / str(bought)).mkdir()
        world = W.build_world(tmp_path / str(bought))
        try:
            seen = reservations(monkeypatch)
            world.sb.set_credit(W.USER, ONE_DOLLAR)
            world.sb.purchased_column = True
            world.sb.purchased = {W.USER} if bought else set()
            r = await world.post("/v1/chat/completions", W.chat())
            assert r.status_code == 200
            (plan,) = seen
            got[bought] = (
                plan.pay_tier,
                plan.max_tokens,
                plan.hold.free_estimate_pico,
                plan.hold.reserved_pico,
            )
        finally:
            await world.aclose()
    assert got[True] == got[False] and got[True][0].value == "free" and got[True][3] == 0


async def test_a_router_request_that_fits_exactly_is_served_one_micro_less_is_refused(
    world, monkeypatch
):
    seen = reservations(monkeypatch)
    starter(world, 5 * ONE_DOLLAR)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    full = seen[-1].hold.reserved_pico
    assert seen[-1].max_tokens == 32_000 and full > 32_000 * 10_000_000  # the full budget
    # Alone, a request whose full budget fits gets it (review of b6625cb); below it, the
    # share of what is left, at least the floor (max(4096, 4 x the entry's mean 2500) =
    # 10000): $0.30 does not cover the full budget's ~$0.45.
    world.sb.set_credit(W.USER, 1_000_000)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200 and seen[-1].max_tokens == 32_000
    world.sb.set_credit(W.USER, 300_000)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200, r.text
    assert 10_000 <= seen[-1].max_tokens < 32_000
    assert world.openrouter.requests[-1].json["max_tokens"] == seen[-1].max_tokens
    assert r.json()["fugal"]["max_tokens_applied"] == seen[-1].max_tokens
    # Under the floor's worth ($0.10 against about $0.14 for 10000 tokens): refused.
    calls = world.openrouter.calls
    world.sb.set_credit(W.USER, 100_000)
    r = await world.post("/v1/chat/completions", W.chat())
    message = refused(r, 402, "insufficient_credit")
    assert "never less than 10000 tokens" in message
    assert "Set max_tokens to a smaller value so the request fits" in message
    assert "32000 tokens" in message and "fugalai.com/credits" in message
    assert world.openrouter.calls == calls  # refused before any supplier
    # Setting max_tokens lets it fit.
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=2_000))
    assert r.status_code == 200


async def test_the_costliest_entry_is_refused_at_one_dollar_unless_max_tokens_fits(
    world, monkeypatch
):
    monkeypatch.setitem(W.MENU_PRICES, ASTRA, ASTRA_PRICES)
    world.picker.entries = (*world.picker.entries, ASTRA_ENTRY)
    world.picker.always = ASTRA
    seen = reservations(monkeypatch)
    # On $1 it is fitted to the balance (review of 2dae554): about 17,000 of the 128000
    # tokens, above the entry's floor (max(4096, 4 x its mean 3000) = 12000).
    starter(world)
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200 and 12_000 <= seen[-1].max_tokens < 128_000, r.text
    # On $0.10 even the floor does not fit: refused, before anything is called.
    starter(world, 100_000)
    calls = world.openrouter.calls
    for path, body in (
        ("/v1/chat/completions", W.chat()),
        ("/v1/chat/completions", W.chat(stream=True)),
    ):
        r = await world.post(path, body)
        message = refused(r, 402, "insufficient_credit")
        assert "128000 tokens" in message and "Set max_tokens" in message
    assert world.openrouter.calls == calls
    # 1000 output tokens at $40/M fit in $0.10.
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=1_000))
    assert r.status_code == 200 and seen[-1].max_tokens == 1_000
    # A buyer with the same $0.10 is held to the same rule.
    world.sb.purchased.add(W.USER)
    world.sb.set_credit(W.USER, 100_000)
    r = await world.post("/v1/chat/completions", W.chat())
    assert "128000 tokens" in refused(r, 402, "insufficient_credit")


async def test_a_named_model_over_the_balance_says_lower_max_tokens(world):
    starter(world, 100_000)  # $0.10; 32000 output tokens of the model cost about $0.45
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=32_000))
    assert "lower max_tokens or add credit" in refused(r, 402, "insufficient_credit")
    assert world.rows() == []


async def test_a_starter_account_runs_at_most_four_named_requests(world):
    starter(world, 50 * ONE_DOLLAR)
    slow(world)
    body = W.chat(model=W.MODEL, max_tokens=64)
    rs = await together(world, [("/v1/chat/completions", body, bearer())] * 6)
    assert sorted(r.status_code for r in rs) == [200] * 4 + [429, 429]


async def test_the_running_cap_is_configurable(tmp_path):
    from fugal_gateway.config import GatewayConfig

    world = W.build_world(
        tmp_path,
        config=GatewayConfig(rate_limit_per_min=0, grace_s=0.3, max_running_unpurchased=3),
    )
    try:
        starter(world, 50 * ONE_DOLLAR)
        slow(world)
        body = W.chat(model=W.MODEL, max_tokens=64)
        rs = await together(world, [("/v1/chat/completions", body, bearer())] * 5)
        assert sorted(r.status_code for r in rs) == [200, 200, 200, 429, 429]
    finally:
        await world.aclose()


def test_the_setting_is_read_from_the_environment():
    from fugal_gateway.config import GatewayConfig

    assert GatewayConfig().max_running_unpurchased == 4  # 2 until 2026-12-05
    assert GatewayConfig.from_env({}).max_running_unpurchased == 4
    cfg = GatewayConfig.from_env({"FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED": "2"})
    assert cfg.max_running_unpurchased == 2


async def test_a_missing_purchase_column_is_a_health_problem_for_the_operator(world):
    """Deploying this build before the web schema adds the column holds every customer to
    the never-bought rules: the operator's /health says so plainly (never the public
    view), from the first account read until a read returns the column."""
    from fugal_gateway.billing.supabase import PROBLEM_NO_PURCHASED_COLUMN

    assert (await world.get("/health")).json()["problems"] == []
    world.sb.purchased_column = False
    assert (await world.post("/v1/chat/completions", W.chat())).status_code == 200
    local = (await world.get("/health")).json()
    assert local["problems"] == [PROBLEM_NO_PURCHASED_COLUMN]
    assert "schema first" in PROBLEM_NO_PURCHASED_COLUMN
    public = (await world.get("/health", {"x-forwarded-for": "203.0.113.9"})).json()
    assert "problems" not in public
    world.sb.purchased_column = True
    assert (await world.post("/v1/chat/completions", W.chat())).status_code == 200
    assert (await world.get("/health")).json()["problems"] == []
