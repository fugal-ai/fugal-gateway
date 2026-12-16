"""The lab re-test on main 124f1aa (2026-11-29): capability rows that match what the makers
accept, a loader that refuses a row contradicting itself, the router's full list of what it
did not send, and /v1/messages answering ``stop_sequence``."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from fugal_gateway.catalog import CatalogError, load_catalog
from fugal_gateway.catalog.capabilities import contradictions
from fugal_gateway.suppliers.carry import relay_request_fields
from tests.fakes.upstream import FakeUpstream

from . import world as W

ROOT = pathlib.Path(__file__).resolve().parents[2]
PROD = ROOT / "deploy" / "catalog.production.json"
EXAMPLE = ROOT / "data" / "catalog.example.json"


def _caps(path, pid):
    return load_catalog(path).products[pid].capabilities


# ------------------------------------------------------------------ 2. capability rows


def test_production_rows_match_what_openai_accepts():
    luna = _caps(PROD, "openai/gpt-6-luna")
    assert luna["refuses_params"] == ["stop"] and "unsupported_parameter" in luna["source"]
    for pid in ("openai/gpt-6.1-sol", "openai/gpt-6.2-sol", "openai/gpt-6.2-astra"):
        assert _caps(PROD, pid)["efforts"] == ["low", "medium", "high", "xhigh"], pid
    assert _caps(PROD, "openai/gpt-6.1-terra")["efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    for p in load_catalog(PROD).products.values():
        if p.capabilities:
            assert "2026-11-" in p.capabilities["source"], p.id  # every row is dated


def test_the_example_catalog_holds_the_haiku_and_gemini_rows():
    haiku = _caps(EXAMPLE, "anthropic/claude-haiku-5.5")
    assert set(haiku["refuses_params"]) >= {"temperature", "top_p"}
    assert "deprecated for this model" in haiku["source"]
    gemini = _caps(EXAMPLE, "google/gemini-3.8-flash")
    assert gemini["efforts"] == ["low", "high"] and gemini["probe"]["effort"] == "low"


def test_shipped_catalogs_have_no_contradicting_row():
    for path in (PROD, EXAMPLE):
        for p in load_catalog(path).products.values():
            assert contradictions(p.capabilities) == [], p.id


@pytest.mark.parametrize(
    ("caps", "words"),
    [
        ({"efforts": ["low", "high"], "tools_need_effort": "none"}, "tools_need_effort none"),
        ({"efforts": ["low", "high"], "probe": {"effort": "none"}}, "probe effort none"),
        ({"efforts": ["low", "high"], "effort_map": {"low": "high"}}, "already accepts"),
        ({"efforts": ["low", "high"], "effort_map": {"max": "xhigh"}}, "not among efforts"),
        ({"efforts": []}, "efforts is empty"),
        ({"efforts": ["none"], "thinking": "adaptive"}, "allow only none"),
    ],
)
def test_a_row_that_contradicts_itself_fails_start_up(tmp_path, caps, words):
    doc = json.loads(EXAMPLE.read_text())
    for p in doc["products"]:
        if p["id"] == "example/frontier-large":
            p["capabilities"] = {**caps, "source": "test 2026-11-29"}
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(CatalogError, match="contradict themselves") as e:
        load_catalog(path)
    assert words in str(e.value)


def _with_caps(monkeypatch, caps):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                p["capabilities"] = caps
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)


async def test_a_named_stop_on_luna_is_the_gateways_clear_400(tmp_path, monkeypatch):
    _with_caps(monkeypatch, _caps(PROD, "openai/gpt-6-luna"))
    world = W.build_world(tmp_path)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stop=["x"]))
        assert r.status_code == 400
        assert r.json()["error"]["message"] == f"{W.MODEL}: this model does not accept stop"
        assert world.openrouter.calls == 0
    finally:
        await world.aclose()


def test_a_relay_route_to_the_maker_declines_luna_with_stop():
    _, _, problems = relay_request_fields(
        {"stop": ["x"]},
        wire="openai",
        provider="openai",
        reasoning_allowed={},
        extra_allowlist=(),
        capabilities=_caps(PROD, "openai/gpt-6-luna"),
    )
    assert "stop (this model refuses it)" in problems


# ------------------------------------------------------------------ 4. ignored_params


async def test_the_router_lists_everything_it_did_not_send_on_chat(world):
    world.paid()
    body = W.chat(
        temperature=0.2,
        top_p=0.5,
        stop=["x"],
        seed=3,
        reasoning={"effort": "low"},
        max_completion_tokens=50,
        user="u-1",
        tool_choice="required",  # without tools: not sent
    )
    # Images on the router are refused since 2026-12-05 (test_router_media.py).
    r = await world.post("/v1/chat/completions", body)
    assert r.status_code == 200, r.text
    assert r.json()["fugal"]["ignored_params"] == [
        "max_completion_tokens",
        "reasoning",
        "seed",
        "stop",
        "temperature",
        "tool_choice",
        "top_p",
        "user",
    ]


async def test_the_router_keeps_tools_and_their_choice_off_the_list_on_chat(world):
    world.paid()
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
    r = await world.post(
        "/v1/chat/completions", W.chat(tools=tools, tool_choice="auto", max_tokens=40)
    )
    assert r.status_code == 200, r.text
    assert "ignored_params" not in r.json()["fugal"]
    assert world.openrouter.requests[-1].json["tool_choice"] == "auto"


async def test_the_router_lists_everything_it_did_not_send_on_messages(world):
    world.paid()
    body = W.messages(
        temperature=0.3,
        top_k=40,
        stop_sequences=["x"],
        thinking={"type": "enabled", "budget_tokens": 1024},
        tools=[{"name": "t", "input_schema": {"type": "object"}}],
        tool_choice={"type": "any"},
        metadata={"user_id": "u"},
    )
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200, r.text
    assert r.json()["fugal"]["ignored_params"] == [
        "metadata",
        "stop_sequences",
        "temperature",
        "thinking",
        "tool_choice",
        "top_k",
    ]
    assert "tool_choice" not in world.openrouter.requests[-1].json


# ------------------------------------------------------------------ 5. stop_sequence


@pytest.fixture
def ends_at_a_stop_sequence(monkeypatch):
    """The fake upstream reports, as OpenRouter does, a native stop_sequence end."""
    original = FakeUpstream._chunk

    def chunk(self, model, delta, finish=None):
        raw = original(self, model, delta, finish)
        if finish != "stop":
            return raw
        obj = json.loads(raw[len(b"data: ") :])
        obj["choices"][0]["native_finish_reason"] = "stop_sequence"
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    monkeypatch.setattr(FakeUpstream, "_chunk", chunk)


async def test_messages_answers_stop_sequence_with_the_matched_text(world, ends_at_a_stop_sequence):
    world.paid()
    body = W.messages(model=W.MODEL, stop_sequences=["END"])
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200, r.text
    assert (r.json()["stop_reason"], r.json()["stop_sequence"]) == ("stop_sequence", "END")
    chat = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stop=["END"]))
    assert chat.json()["choices"][0]["finish_reason"] == "stop"  # OpenAI's vocabulary


async def test_streamed_messages_answer_stop_sequence_too(world, ends_at_a_stop_sequence):
    world.paid()
    body = W.messages(model=W.MODEL, stop_sequences=["END", "STOP"], stream=True)
    r = await world.post("/v1/messages", body)
    assert r.status_code == 200
    deltas = [
        json.loads(line[len("data: ") :])
        for line in r.text.splitlines()
        if line.startswith("data: ") and '"message_delta"' in line
    ]
    # Two sequences and the provider did not name which: the reason, without the text.
    assert deltas[-1]["delta"] == {"stop_reason": "stop_sequence", "stop_sequence": None}


async def test_a_natural_end_is_still_end_turn(world):
    world.paid()
    r = await world.post("/v1/messages", W.messages(model=W.MODEL, stop_sequences=["END"]))
    assert (r.json()["stop_reason"], r.json()["stop_sequence"]) == ("end_turn", None)
