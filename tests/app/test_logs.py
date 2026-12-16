"""Logging: one structured line per request, and never a body, a prompt, an answer, a
key or an Authorization value. The second half is enforced for EVERY test in this
directory by the autouse fixture in conftest.py; the tests here check that the fixture
bites, and what the line does hold."""

import json
import logging

import pytest

from . import world as W
from .conftest import CANARIES, leaked

ALLOWED_KEYS = {
    "generation_lookup",
    "reasoning_applied",
    "usage_details_inconsistent",
    "miner_accounting",
    "not_completed",
    "usage_not_credible",
    "upstream_logging",
    "stream_cut",
    "miner_row_above_list",
    "supply_tier",
    "preset",
    "upstream_class",
    "attempts",
    "reserved_pico",
    "shortfall_pico",
    "bill_pico",
    "cached_tokens",
    "client_gone",
    "cost_pico",
    "cost_source",
    "entry",
    "estimated",
    "fallbacks",
    "first_text_ms",
    "input_tokens",
    "ip",
    "journal_id",
    "key_id",
    "miner_earn_pico",
    "model_echo",
    "model_fallback",
    "outcome",
    "output_tokens",
    "pay_tier",
    "pick_ms",
    "pinned",
    "policy",
    "principal",
    "product",
    "request_id",
    "requested_model",
    "route",
    "settle",
    "shape",
    "status",
    "stream",
    "supplier",
    "supplier_class",
    "tier",
    "total_ms",
    "upstream_model",
    "upstream_ms",
    "user_id",
}


def record(message: str, *args) -> logging.LogRecord:
    return logging.LogRecord("some.logger", logging.INFO, __file__, 1, message, args, None)


@pytest.mark.parametrize("canary", CANARIES)
def test_the_leak_check_bites(canary):
    assert leaked([record("harmless line, ids only: %s", "01JDEXAMPLE")]) == []
    assert leaked([record("oops " + canary)])
    assert leaked([record("oops %s", "x" + canary + "y")])
    assert leaked([record("oops %s", {"nested": [canary]})])


async def test_one_structured_line_per_request_with_ids_tokens_money_timings_outcome(
    world, request_lines
):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(system=W.SYSTEM))
    assert r.status_code == 200
    (line,) = request_lines()
    assert set(line) <= ALLOWED_KEYS
    rid = r.json()["fugal"]["request_id"]
    assert line["request_id"] == line["journal_id"] == rid
    assert (line["user_id"], line["principal"]) == (W.USER, "supabase")
    assert (line["product"], line["entry"]) == ("fugal/auto", W.ENTRY)
    assert line["route"] == f"openrouter:pinned:{W.ENTRY}" and line["pinned"] is True
    assert (line["supplier"], line["supplier_class"]) == ("openrouter", "aggregator")
    assert (line["input_tokens"], line["output_tokens"], line["cached_tokens"]) == (12, 5, 0)
    assert (line["cost_pico"], line["bill_pico"]) == (412_000_000, 576_800_000)
    assert all(isinstance(line[k], int) for k in ("cost_pico", "bill_pico", "miner_earn_pico"))
    assert (line["policy"], line["estimated"], line["pay_tier"]) == ("legacy_margin", False, "paid")
    assert (line["outcome"], line["status"], line["settle"]) == ("ok", 200, "settled")
    assert all(line[k] >= 0 for k in ("total_ms", "pick_ms", "upstream_ms", "first_text_ms"))
    assert line["client_gone"] is False and line["attempts"] == 1


async def test_a_refused_request_is_one_line_too(world, request_lines):
    await world.post("/v1/chat/completions", W.chat(), anonymous=True)
    await world.post("/v1/chat/completions", W.chat(model=["not", "text"]))
    await world.post("/v1/messages", {"messages": []})
    await world.post("/v1/chat/completions", W.chat(), {"x-fugal-supply": "nope"})
    lines = request_lines()
    assert [(line["status"], line["outcome"]) for line in lines] == [
        (401, "authentication_error"),
        (400, "invalid_request_error"),
        (400, "invalid_request_error"),
        (400, "preset_removed"),  # an old supply header asking for a narrower supply
    ]
    assert all(set(line) <= ALLOWED_KEYS for line in lines)
    assert "user_id" not in lines[0] and lines[1]["user_id"] == W.USER


async def test_an_api_key_request_logs_the_key_id_never_the_key(world, request_lines, caplog):
    async with world.client() as c:
        r = await c.post("/v1/messages", json=W.messages(), headers={"x-api-key": W.API_KEY})
    assert r.status_code == 200
    await world.settle()
    (line,) = request_lines()
    assert (line["key_id"], line["principal"], line["user_id"]) == (
        "key-0001",
        "api_key",
        W.KEY_USER,
    )
    assert W.API_KEY not in caplog.text


async def test_failures_log_classes_and_ids_only(world, caplog, request_lines):
    world.paid()
    world.openrouter.statuses = [401]  # the fake upstream answers with an account error body
    r = await world.post("/v1/chat/completions", W.chat(system=W.SYSTEM))
    assert r.status_code == 503
    world.openrouter.cut_after = 1
    await world.post("/v1/chat/completions", W.chat(stream=True))
    world.openrouter.cut_after = None
    world.openrouter.model_echo = "wrong/model"
    await world.post("/v1/chat/completions", W.chat())
    outcomes = [line["outcome"] for line in request_lines()]
    # An aggregator's echo is not enforced: logged, counted, billed (the operator runbook).
    assert outcomes == ["upstream_failed", "upstream_error", "ok"]
    assert request_lines()[2]["model_echo"] == "wrong/model"
    assert "wrong/model" in caplog.text  # an upstream id may be logged; its words may not
    for line in request_lines():
        json.dumps(line)  # plain JSON, nothing exotic
