"""``X-Fugal-Held-USD`` (2026-12-06, launch rehearsal E13): what a paid request holds from
the balance while it runs (its reservation, whole micro-dollars), on every paid answer,
streamed or not, either endpoint; on a worst-case 402, what it would have held. So a page
can show the gateway's own figure instead of computing one."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts.money import PICO_PER_MICRO
from fugal_gateway.handlers import run as run_module

from . import world as W

HELD = "x-fugal-held-usd"


def usd(micro: int) -> str:
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_a_paid_answer_states_what_it_held(world, monkeypatch, stream, path):
    world.paid()
    seen: list[int] = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan.hold.reserved_pico)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    if path == "/v1/messages":
        body = W.messages(model=W.MODEL, max_tokens=100, stream=stream)
    else:
        body = W.chat(model=W.MODEL, max_tokens=100, stream=stream)
    r = await world.post(path, body)
    assert r.status_code == 200, r.text
    (held,) = seen
    assert held > 0 and held % PICO_PER_MICRO == 0
    assert r.headers[HELD] == usd(held // PICO_PER_MICRO)


async def test_a_free_answer_holds_nothing_and_says_nothing(world):
    r = await world.post("/v1/chat/completions", W.chat())
    assert r.status_code == 200
    assert world.rows()[-1]["pay_tier"] == "free"
    assert HELD not in r.headers


async def test_a_worst_case_402_states_what_it_would_have_held(world):
    world.paid(credit_micro=1_000)  # $0.001
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=32_000))
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "worst_case_exceeds_balance"
    need = r.headers[HELD]
    assert float(need) > 0.001  # more than the balance: why it was refused
    # The same request at the largest max_tokens that fits holds no more than the balance.
    fit = r.json()["error"]["max_tokens_fit"]
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=fit))
    assert r.status_code == 200, r.text
    assert float(r.headers[HELD]) <= 0.001


async def test_a_503_after_admission_states_what_was_held(world):
    """Present whenever a reservation was made (review 2): a supplier outage after admission
    is a 503 that still says what had been held (and released)."""
    world.paid()
    world.openrouter.statuses = [503] * 10
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=100))
    assert r.status_code == 503
    assert float(r.headers[HELD]) > 0


async def test_a_free_request_turned_paid_402_states_the_full_hold(world):
    """The 402's figure is the full worst case admit compared (kills mutant M23): the same
    request from an account that pays holds exactly that."""
    from .test_exposure import use_billing

    world.sb.set_credit(W.USER, 1_000)  # $0.001
    use_billing(world, free_monthly_pico=1)  # no free room: admit turns it paid
    body = W.chat(max_tokens=4_000)
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 402 and r.json()["error"]["code"] == "worst_case_exceeds_balance"
    need = r.headers[HELD]
    world.paid(credit_micro=50_000_000)
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 200, r.text
    assert r.headers[HELD] == need


async def test_a_brake_refusal_after_admission_states_what_was_held(world):
    """A never-bought account with free answers left whose request admission turns paid,
    its brake already past the limit: refused 402 after the reservation, and says it."""
    world.sb.set_credit(W.USER, 5_000_000)
    world.sb.purchased_column = True
    world.sb.purchased = set()
    world.sb.set_usage(W.USER, 19, 0)
    world.gw._absorbed[W.USER] = world.gw.config.unpurchased_absorb_limit_pico * 10
    from .test_exposure import use_billing

    use_billing(world, free_monthly_pico=1)  # no free room: admission turns it paid
    r = await world.post("/v1/chat/completions", W.chat(max_tokens=10))
    assert r.status_code == 402 and r.json()["error"]["code"] == "starter_allowance_used"
    assert float(r.headers[HELD]) > 0
