"""What the gateway does when something is wrong: a supplier fails, the wrong model
answers, the ledger or sign-in is down, the buyer asks for something it cannot serve."""

import asyncio
import time

import pytest

from fugal_gateway.config import GatewayConfig
from fugal_gateway.wire.middleware import MAX_BODY
from tests.fakes.supabase import ACCOUNT_STATE, AUTH_USER
from tests.selection.helpers import grant
from tests.shape import assert_same_shape, load_fixture

from . import world as W
from .helpers import chat_frames, message_frames

ERR = load_fixture("error")
ERR_429 = load_fixture("error_rate_limited")
ERR_402 = load_fixture("error_worst_case")


def expected_error(r):
    """The error fixture for this answer: a 429 and a worst-case 402 carry more fields."""
    if r.status_code == 429:
        return ERR_429
    if r.json()["error"].get("code") == "worst_case_exceeds_balance":
        return ERR_402
    if r.json()["error"].get("code") == "router_busy":
        return load_fixture("error_router_busy")
    return ERR


ALL = {"x-test-all-suppliers": "1"}
NAMED = W.chat(model=W.MODEL)
CHEAPER_ROUTE = f"cheaper:{W.MODEL}"
UPSTREAM_SECRETS = ("insufficient_quota", "acct_upstream")


def error_of(r, status, type_):
    assert r.status_code == status, r.text
    assert_same_shape(r.json(), expected_error(r), "error")
    assert r.json()["error"]["type"] == type_
    return r.json()["error"]["message"]


# --------------------------------------------------------------------------- fallback


async def test_fallback_before_the_first_byte_goes_to_the_next_route(world, request_lines):
    world.paid()
    world.cheaper.statuses = [503]
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.status_code == 200
    meta = r.json()["fugal"]
    assert meta["supplier"] == "openrouter" and meta["final_model"] == W.MODEL
    assert r.json()["model"] == W.MODEL  # the model that answered, after the fallback too
    assert world.cheaper.calls == 1 and world.openrouter.calls == 1
    first, second = world.rows()
    # One journal row per attempt: the failed one abandoned, the served one settled.
    assert (first["route_id"], first["state"]) == (CHEAPER_ROUTE, "abandoned")
    assert (second["route_id"], second["state"]) == (f"openrouter:{W.MODEL}", "settled")
    assert first["request_id"] != second["request_id"]
    # The buyer is shown the id of the row that was settled, everywhere.
    assert meta["request_id"] == second["request_id"] == r.headers["x-request-id"]
    assert r.json()["id"] == "req_" + second["request_id"]
    assert list(world.settlements()) == ["gw:" + second["request_id"]]
    (line,) = request_lines()
    assert line["attempts"] == 2 and line["fallbacks"] == [CHEAPER_ROUTE]
    assert line["journal_id"] == second["request_id"] and line["outcome"] == "ok"
    # The failed route is remembered; nothing the upstream said reached the buyer.
    assert not any(s in r.text for s in UPSTREAM_SECRETS)


async def test_fallback_in_a_stream_happens_before_any_text(world):
    world.paid()
    world.cheaper.statuses = [500]
    r = await world.post("/v1/chat/completions", {**NAMED, "stream": True}, ALL)
    frames = chat_frames(r.content)
    assert "".join(f["choices"][0]["delta"].get("content", "") for f in frames) == "".join(W.ANSWER)
    meta = frames[-1]["fugal"]["meta"]
    first, second = world.rows()
    assert meta["supplier"] == "openrouter" and meta["request_id"] == second["request_id"]
    # Chunk ids were fixed when the stream opened, before the first supplier was called.
    assert {f["id"] for f in frames} == {"chatcmpl-" + first["request_id"]}
    # The model is the one that answered on every chunk: a fallback serves the same model.
    assert {f["model"] for f in frames} == {W.MODEL}
    assert b'"error"' not in r.content


async def test_a_router_pick_falls_back_only_to_the_pinned_route_never_another_model(world):
    grant(
        world.parity_root,
        world.gw.suppliers["cheaper"].routes()[0],
        world.picker.pick("q", max_tokens=None, client_system=None),
    )
    world.cheaper.statuses = [502]
    r = await world.post("/v1/chat/completions", W.chat(), ALL)
    meta = r.json()["fugal"]
    assert meta["supplier"] == "openrouter" and meta["parity_record"] is None
    # The pick's pinned model, not the entry id and not the failed route's spelling.
    assert r.json()["model"] == W.MODEL and meta["final_model"] == W.ENTRY
    first, second = world.rows()
    assert (first["route_id"], first["state"]) == (CHEAPER_ROUTE, "abandoned")
    assert second["route_pinned"] == 1 and second["upstream_model"] == W.MODEL
    assert {row["entry_id"] for row in world.rows()} == {W.ENTRY}
    assert world.host.calls == 0  # the supplier of some other model was never asked


async def test_no_fallback_after_the_first_byte_stream(world):
    world.paid()
    world.cheaper.cut_after = 1  # one text delta, then the connection drops
    r = await world.post("/v1/chat/completions", {**NAMED, "stream": True}, ALL)
    assert r.status_code == 200
    frames = chat_frames(r.content)
    assert frames[1]["choices"][0]["delta"]["content"] == W.ANSWER[0]
    assert_same_shape(frames[-1], ERR, "stream error frame")
    assert frames[-1]["error"]["type"] == "service_error"
    assert not any("meta" in f.get("fugal", {}) for f in frames)
    # No second supplier was called, and no second answer was spliced on.
    assert world.openrouter.calls == 0 and len(world.rows()) == 1
    (row,) = world.rows()
    # The buyer received part of an answer: priced from what was relayed, estimated.
    assert (row["state"], row["estimated"], row["pricing_policy"]) == ("settled", 1, "market")
    assert row["bill_pico"] > 0 and row["cost_source"] == "estimated"


async def test_no_fallback_after_the_first_byte_messages_stream(world):
    world.paid()
    world.cheaper.cut_after = 1
    r = await world.post("/v1/messages", W.messages(model=W.MODEL, stream=True), ALL)
    frames = message_frames(r.content)
    assert frames[-1]["event"] == "error"
    assert set(frames[-1]["data"]) == {"type", "error"}
    assert frames[-1]["data"]["error"]["type"] == "service_error"
    assert world.openrouter.calls == 0


async def test_no_fallback_after_the_first_byte_non_streaming_is_not_billed(world, request_lines):
    world.paid()
    world.cheaper.cut_after = 1
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    error_of(r, 503, "service_error")
    assert world.openrouter.calls == 0
    (row,) = world.rows()
    # The upstream produced something, so the usage is recorded; the buyer got an error
    # and none of the answer, so they are not billed for it.
    assert (row["state"], row["pricing_policy"], row["bill_pico"]) == (
        "settled",
        "not_delivered",
        0,
    )
    assert row["cost_pico"] > 0 and row["estimated"] == 1
    assert world.sb.balance(W.USER) == 5_000_000
    assert request_lines()[0]["outcome"] == "upstream_error"
    assert r.headers["x-request-id"] == row["request_id"]


async def test_every_route_failing_before_the_first_byte_is_a_503_and_nothing_is_charged(world):
    world.paid()
    world.cheaper.statuses = [503]
    world.openrouter.statuses = [429]
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    message = error_of(r, 503, "service_error")
    assert message == "The model provider is not available at the moment"
    assert not any(s in r.text for s in UPSTREAM_SECRETS)
    assert [row["state"] for row in world.rows()] == ["abandoned", "abandoned"]
    assert world.settlements() == {}

    world.openrouter.statuses = [200, 500]
    r = await world.post("/v1/chat/completions", {**W.chat(), "stream": True})
    frames = chat_frames(r.content)
    assert [f.get("fugal", {}).get("stage", {}).get("stage") for f in frames[:2]] == [None, "route"]
    assert_same_shape(frames[-1], ERR, "stream error frame")
    assert world.rows()[-1]["state"] == "abandoned"


async def test_a_supplier_that_keeps_failing_is_taken_out_of_rotation(world):
    world.paid()
    world.cheaper.statuses = [503] * 10
    for _ in range(3):
        r = await world.post("/v1/chat/completions", NAMED, ALL)
        assert r.json()["fugal"]["supplier"] == "openrouter"
    assert world.cheaper.calls == 3
    r = await world.post("/v1/chat/completions", NAMED, ALL)
    assert r.json()["fugal"]["supplier"] == "openrouter" and world.cheaper.calls == 3


# --------------------------------------------------------------------------- wrong model


async def test_an_aggregator_echo_mismatch_is_billed_counted_and_not_penalised(world, caplog):
    # An aggregator may spell the same model differently (no real response was available
    # to check the format against): the answer is billed, the route stays in rotation.
    world.paid()
    world.openrouter.model_echo = "someone/else-entirely"
    for _ in range(4):
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200
    assert world.openrouter.calls == 4  # three mismatches did not open the circuit
    rows = world.rows()
    assert {(row["state"], row["pricing_policy"]) for row in rows} == {("settled", "legacy_margin")}
    assert all(row["bill_pico"] == 576_800_000 for row in rows)
    warned = [r_ for r_ in caplog.records if "model echo mismatch" in r_.getMessage()]
    assert len(warned) == 4 and "someone/else-entirely" in warned[0].getMessage()
    assert "billed (echo not enforced" in warned[0].getMessage()
    health = (await world.get("/health")).json()
    assert health["budget"]["anomalies"]["model_echo_mismatch"] == 4


async def test_with_echo_enforcement_a_mismatch_is_not_billed_and_marks_the_route_failed(
    tmp_path, caplog
):
    world = W.build_world(
        tmp_path, config=GatewayConfig(rate_limit_per_min=0, grace_s=0.3, enforce_model_echo=True)
    )
    try:
        world.paid()
        world.openrouter.model_echo = "someone/else-entirely"
        r = await world.post("/v1/chat/completions", W.chat())
        assert r.status_code == 200  # the answer had already gone out when the stream ended
        (row,) = world.rows()
        assert (row["state"], row["pricing_policy"]) == ("settled", "model_mismatch")
        assert row["bill_pico"] == 0 and row["miner_earn_pico"] == 0
        assert row["cost_pico"] == 412_000_000  # what the supplier cost us is still recorded
        assert world.sb.balance(W.USER) == 5_000_000
        s = world.settlements()["gw:" + row["request_id"]]
        assert (s.bill_micro, s.cost_micro) == (0, 412)
        warned = [r_ for r_ in caplog.records if "model echo mismatch" in r_.getMessage()]
        assert warned and "someone/else-entirely" in warned[0].getMessage()
        assert row["request_id"] in warned[0].getMessage()
        # Three in a row open the route's circuit: the pinned route is gone, so is auto.
        for _ in range(2):
            await world.post("/v1/chat/completions", W.chat())
        r = await world.post("/v1/chat/completions", W.chat())
        error_of(r, 503, "service_error")
        assert world.openrouter.calls == 3
        assert {row["pricing_policy"] for row in world.rows()} == {"model_mismatch"}
    finally:
        await world.aclose()


async def test_a_dated_snapshot_of_the_model_is_not_a_mismatch(world):
    world.paid()
    world.openrouter.model_echo = W.MODEL + "-2026-11-01"
    await world.post("/v1/chat/completions", W.chat())
    assert world.rows()[0]["pricing_policy"] == "legacy_margin"


# --------------------------------------------------------------------------- no cost reported


async def test_no_cost_reported_is_priced_from_the_routes_row_and_marked_estimated(world):
    world.paid()
    world.openrouter.cost_text = None
    r = await world.post("/v1/chat/completions", W.chat())
    row = world.row(r.json()["fugal"]["request_id"])
    cost = 12 * 1_250_000 + 5 * 10_000_000  # the pinned entry's menu price
    assert (row["cost_pico"], row["cost_source"], row["estimated"]) == (cost, "estimated", 1)
    assert row["bill_pico"] == cost * 14 // 10 and row["state"] == "settled"
    assert r.json()["fugal"]["cost"] == 0.000065

    # A named model on the same supplier has no price row of its own: the retail row.
    r = await world.post("/v1/chat/completions", NAMED)
    row = world.row(r.json()["fugal"]["request_id"])
    assert (row["cost_pico"], row["cost_source"], row["estimated"]) == (cost, "estimated", 1)
    assert row["retail_row_id"] == W.RETAIL.row_id


# --------------------------------------------------------------------------- allowance, auth


async def test_free_allotment_used_and_no_credit_is_a_402(world):
    world.sb.set_usage(W.USER, 20, 0)
    r = await world.post("/v1/chat/completions", W.chat())
    assert "free answers for today" in error_of(r, 402, "insufficient_credit")
    assert world.openrouter.calls == 0 and world.rows() == [] and world.picker.calls == []


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/messages"])
async def test_with_the_free_tier_off_the_402_only_says_credit_is_needed(world, path):
    # Launch setting: FUGAL_FREE_DAILY_REQS=0, FUGAL_FREE_DAILY_USD=0. Same status, type,
    # shape and (absent) error.code / X-Fugal-Error-Code as with a free tier: only the text
    # changes, so the site's Playground (it keys off 402 and error.code) is unaffected.
    from fugal_gateway.billing.supabase import SupabaseBilling

    by_kind = world.gw.settler._billing  # tests only: swap the Supabase billing underneath
    off = SupabaseBilling(
        world.http, world.sb.config(free_daily_reqs=0, free_daily_pico=0, free_monthly_pico=0)
    )
    by_kind._billing_for = lambda kind: off
    body = W.chat() if path.endswith("completions") else W.messages()
    r = await world.post(path, body)
    msg = error_of(r, 402, "insufficient_credit")
    assert msg == "this account has no credit: add credit at https://fugalai.com/credits"
    assert "code" not in r.json()["error"] and "x-fugal-error-code" not in r.headers
    assert world.openrouter.calls == 0 and world.rows() == []


async def test_ledger_unavailable_is_a_503_not_a_402(world):
    world.sb.fail(ACCOUNT_STATE, 503)
    r = await world.post("/v1/messages", W.messages())
    assert "billing is temporarily unavailable" in error_of(r, 503, "service_error")
    assert world.openrouter.calls == 0 and world.rows() == []
    world.sb.heal()
    assert (await world.post("/v1/messages", W.messages())).status_code == 200


async def test_an_auth_outage_is_a_503_and_is_never_cached_as_invalid(world):
    world.sb.fail(AUTH_USER, 500)
    r = await world.post("/v1/chat/completions", W.chat())
    error_of(r, 503, "service_error")
    world.sb.timeout(AUTH_USER)
    error_of(await world.post("/v1/chat/completions", W.chat()), 503, "service_error")
    error_of(
        await world.get("/v1/me", {"authorization": "Bearer " + W.TOKEN}), 503, "service_error"
    )
    world.sb.heal()
    assert (await world.post("/v1/chat/completions", W.chat())).status_code == 200


async def test_a_bad_credential_is_a_401(world):
    for headers in (
        {"authorization": "Bearer not-a-token"},
        {"x-api-key": "sk-fugal-unknown-key"},
        {"authorization": "Basic abc"},
    ):
        async with world.client() as c:
            r = await c.post("/v1/chat/completions", json=W.chat(), headers=headers)
        error_of(r, 401, "authentication_error")
    assert world.rows() == [] and world.openrouter.calls == 0


# --------------------------------------------------------------------------- bad requests


async def test_a_model_field_that_is_not_text_is_a_400(world):
    # What an unknown model ID means is in test_model_field.py; this is not an id at all.
    for model in (["fugal/auto"], {"id": "x"}, 7, "x" * 201):
        r = await world.post("/v1/chat/completions", W.chat(model=model))
        error_of(r, 400, "invalid_request_error")
    assert world.rows() == [] and world.picker.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        # (The old X-Fugal-Supply values are refused with their own code, preset_removed:
        # tests/app/test_key_suppliers.py.)
        {"x-fugal-providers": ""},
        {"x-fugal-providers": "reseller,,maker"},
        {"x-fugal-providers": "reseller;maker"},
        {"x-fugal-providers": "<script>"},
        {"x-fugal-providers": "no-such-supplier"},
        {"x-fugal-providers": ",".join(["maker"] * 40)},
    ],
)
async def test_malformed_buyer_headers_are_a_400(world, headers):
    r = await world.post("/v1/chat/completions", W.chat(), headers)
    error_of(r, 400, "invalid_request_error")
    assert world.rows() == [] and world.openrouter.calls == 0


@pytest.mark.parametrize(
    "body",
    [
        {"messages": []},
        {"messages": "hello"},
        {"messages": [{"role": "user", "content": "   "}]},
        {"query": 7},
    ],
)
async def test_a_body_with_nothing_to_answer_is_a_400(world, body):
    for path in ("/v1/chat/completions", "/v1/messages"):
        error_of(await world.post(path, body), 400, "invalid_request_error")
    assert world.rows() == []


async def test_tools_that_are_not_a_list_of_definitions_are_a_400(world):
    body = W.chat(tools="ls")
    error_of(await world.post("/v1/chat/completions", body), 400, "invalid_request_error")
    assert world.rows() == []


async def test_an_oversized_body_is_refused_before_anything_is_spent(world):
    # Answers take up to FUGAL_GATEWAY_MAX_BODY_BYTES (16 MiB since 2026-12-13); the router
    # query endpoint keeps the 1 MiB JSON limit.
    answer_limit = world.gw.config.max_body_bytes
    assert answer_limit == 16 * 1024 * 1024
    big = W.chat(prompt="PROMPT-CANARY " + "x" * (answer_limit + 10))
    for path in ("/v1/chat/completions", "/v1/messages"):
        r = await world.post(path, big)
        assert error_of(r, 400, "invalid_request_error") == "empty or oversized request body"
    r = await world.post("/v1/route", W.chat(prompt="PROMPT-CANARY " + "x" * (MAX_BODY + 10)))
    assert error_of(r, 400, "invalid_request_error") == "empty or oversized request body"
    async with world.client() as c:
        r = await c.post(
            "/v1/chat/completions",
            content=b"not json at all",
            headers={"authorization": "Bearer " + W.TOKEN},
        )
    error_of(r, 400, "invalid_request_error")
    assert world.rows() == [] and world.openrouter.calls == 0 and world.picker.calls == []


async def test_a_route_query_over_8000_characters_is_refused(world):
    r = await world.post("/v1/route", {"query": "PROMPT-CANARY " + "x" * 8000}, anonymous=True)
    error_of(r, 400, "invalid_request_error")
    r = await world.post("/v1/route", {"messages": [{"role": "assistant", "content": "x"}]})
    error_of(r, 400, "invalid_request_error")
    assert world.picker.calls == []


# --------------------------------------------------------------------------- limits


async def test_route_is_rate_limited_per_address(world):
    assert world.gw.config.route_rate_limit_per_min == 12
    async with world.client() as c:
        for _ in range(12):
            assert (await c.post("/v1/route", json={"query": W.PROMPT})).status_code == 200
        r = await c.post("/v1/route", json={"query": W.PROMPT})
        error_of(r, 429, "rate_limit_error")
        # Another caller behind the local reverse proxy has their own allowance.
        other = {"x-forwarded-for": "203.0.113.9, 10.0.0.1"}
        assert (
            await c.post("/v1/route", json={"query": W.PROMPT}, headers=other)
        ).status_code == 200
    assert len(world.picker.calls) == 13


async def test_answers_are_rate_limited_per_user_when_configured(tmp_path):
    world = W.build_world(
        tmp_path,
        config=GatewayConfig(rate_limit_per_min=2, grace_s=0.3, journal_path="unused"),
    )
    try:
        for _ in range(2):
            assert (await world.post("/v1/chat/completions", W.chat())).status_code == 200
        r = await world.post("/v1/chat/completions", W.chat())
        error_of(r, 429, "rate_limit_error")
        # Another user is not affected.
        async with world.client() as c:
            r = await c.post(
                "/v1/chat/completions", json=W.chat(), headers={"x-api-key": W.API_KEY}
            )
        assert r.status_code == 200
        await world.settle()
    finally:
        await world.aclose()


# --------------------------------------------------------------------------- the pick


class SlowPicker(W.PricedPicker):
    def pick(self, query, *, max_tokens, client_system):
        time.sleep(1.0)
        return super().pick(query, max_tokens=max_tokens, client_system=client_system)


class BrokenPicker(W.PricedPicker):
    def pick(self, query, *, max_tokens, client_system):
        raise RuntimeError("PROMPT-CANARY must never be echoed from an exception: " + query)


async def test_a_pick_that_overruns_its_deadline_is_a_503(tmp_path):
    cfg = GatewayConfig(
        rate_limit_per_min=0,
        pick_timeout_s=0.05,
        pick_wait_s=0.05,
        pick_workers=1,
        journal_path="x",
    )
    world = W.build_world(tmp_path, config=cfg, picker=SlowPicker(always=W.ENTRY))
    try:
        started = time.monotonic()
        r = await world.post("/v1/chat/completions", W.chat())
        assert "router is busy" in error_of(r, 503, "service_error")
        assert time.monotonic() - started < 0.8  # answered at the deadline, not after the pick
        assert world.rows() == [] and world.openrouter.calls == 0
        # The loop was never blocked: a second request is refused on time as well, while
        # the first pick's thread still holds the only slot.
        r = await world.post("/v1/chat/completions", W.chat())
        error_of(r, 503, "service_error")
        for _ in range(100):  # the thread ends by itself and gives its slot back
            if world.gw.picks.running == 0:
                break
            await asyncio.sleep(0.05)
        assert world.gw.picks.running == 0
    finally:
        await world.aclose()


async def test_a_router_that_raises_is_a_503_and_its_message_goes_nowhere(tmp_path):
    world = W.build_world(tmp_path, picker=BrokenPicker(always=W.ENTRY))
    try:
        r = await world.post("/v1/chat/completions", W.chat())
        assert "PROMPT-CANARY" not in r.text
        error_of(r, 503, "service_error")
        assert world.rows() == []
    finally:
        await world.aclose()


# --------------------------------------------------------------------------- the journal


async def test_no_journal_no_service(world, monkeypatch):
    def refuse(row, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(world.journal, "open", refuse)
    r = await world.post("/v1/chat/completions", W.chat())
    error_of(r, 503, "service_error")
    assert world.openrouter.calls == 0  # the supplier is never called without a journal row


async def test_a_call_is_cut_off_before_its_journal_rows_deadline(tmp_path, request_lines):
    world = W.build_world(
        tmp_path, openrouter=W.answering(chunks=["ANSWER-CANARY a", "b", "c"], delay_s=0.3)
    )
    try:
        world.paid()
        world.gw.attempt_cap_s = 0.45  # as if the row's OPEN deadline were this close
        r = await world.post("/v1/chat/completions", W.chat())
        assert "did not finish answering in time" in error_of(r, 503, "service_error")
        (row,) = world.rows()
        # Accounted for before the reconciler could abandon the row: usage is recorded,
        # and the buyer, who got an error and no answer, is not billed.
        assert (row["state"], row["pricing_policy"], row["bill_pico"]) == (
            "settled",
            "not_delivered",
            0,
        )
        assert request_lines()[0]["outcome"] == "timeout"
    finally:
        await world.aclose()


# --------------------------------------------------------------------------- the unexpected


async def test_an_unexpected_error_is_a_500_in_the_envelope_and_says_nothing(
    world, monkeypatch, request_lines
):
    def explode(model_id):
        raise RuntimeError("PROMPT-CANARY internal detail that must not leak: " + W.TOKEN)

    monkeypatch.setattr(type(world.gw.catalog), "product", lambda self, m: explode(m))
    r = await world.post("/v1/chat/completions", W.chat())
    assert error_of(r, 500, "service_error") == "internal error"
    assert "CANARY" not in r.text
    (line,) = request_lines()
    assert (line["status"], line["outcome"]) == (500, "internal_error")
    assert world.rows() == [] and world.openrouter.calls == 0


async def test_a_bug_between_the_journal_and_the_supplier_closes_the_row(world, monkeypatch):
    from fugal_gateway.handlers import run as run_module

    def explode(self, route):
        raise RuntimeError("PROMPT-CANARY bug")

    monkeypatch.setattr(run_module.Plan, "upstream_request", explode)
    for body in (W.chat(), W.chat(stream=True)):
        r = await world.post("/v1/chat/completions", body)
        assert "CANARY" not in r.text
    assert r.status_code == 200 and b'"error"' in r.content  # the stream had opened
    assert [row["state"] for row in world.rows()] == ["abandoned", "abandoned"]
    assert world.openrouter.calls == 0 and world.settlements() == {}


async def test_health_says_degraded_when_the_journal_cannot_be_read(world, monkeypatch):
    async def broken():
        raise OSError("disk gone")

    monkeypatch.setattr(world.gw.reconciler, "health", broken)
    health = (await world.get("/health")).json()
    assert health["status"] == "degraded" and health["journal"] is None
    assert health["router"] == dict(world.picker.identity)


async def test_health_counts_what_the_journal_still_owes(world):
    from tests.fakes.supabase import SETTLE_REQUEST

    world.paid()
    world.sb.fail(SETTLE_REQUEST, 503)
    await world.post("/v1/chat/completions", W.chat())
    world.sb.fail(SETTLE_REQUEST, 400)
    await world.post("/v1/chat/completions", W.chat())
    journal = (await world.get("/health")).json()["journal"]
    assert (journal["open"], journal["unsettled"], journal["rejected"]) == (0, 1, 1)
    assert journal["unsettled_stuck"] == 0 and "reconciler" in journal


async def test_a_messages_stream_names_the_model_after_a_fallback(world):
    world.paid()
    world.cheaper.statuses = [503]
    body = {**W.messages(model=W.MODEL), "stream": True}
    r = await world.post("/v1/messages", body, ALL)
    assert r.status_code == 200
    assert b'"model": "' + W.MODEL.encode() + b'"' in r.content.split(b"\n\n")[0]
    assert world.cheaper.calls == 1 and world.openrouter.calls == 1
