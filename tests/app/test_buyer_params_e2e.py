"""End to end: a named model carries the buyer's parameters or the request fails
plainly; a router pick says which it did not send; a model's catalog capabilities decide
what a named request may ask for (lab run 2026-11-29)."""

from __future__ import annotations

import copy

from . import world as W


async def test_a_router_pick_names_the_parameters_it_did_not_send(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(stop="5", seed=3))
    assert r.status_code == 200
    assert r.json()["fugal"]["ignored_params"] == ["seed", "stop"]


async def test_a_named_model_sends_the_stop_sequence(world):
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, stop="5"))
    assert r.status_code == 200
    assert world.openrouter.requests[-1].json["stop"] == ["5"]


async def test_nothing_can_carry_it_is_a_clear_400(world):
    """The small model's only route is an OpenAI-wire host without top_k allowlisted."""
    world.paid()
    r = await world.post("/v1/chat/completions", W.chat(model=W.OTHER_MODEL, top_k=5))
    assert r.status_code == 400
    message = r.json()["error"]["message"]
    assert "top_k" in message and W.OTHER_MODEL in message
    assert world.rows()[0]["bill_pico"] in (None, 0)


def _with_caps(monkeypatch, caps):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                p["capabilities"] = caps
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)


LUNA = {
    "efforts": ["none", "low", "medium", "high"],
    "tools_need_effort": "none",
    "source": "observed 2026-11-29 (test)",
}
TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]


async def test_a_named_request_the_model_cannot_do_is_refused_before_any_call(
    tmp_path, monkeypatch
):
    _with_caps(monkeypatch, LUNA)
    world = W.build_world(tmp_path)
    try:
        world.paid()
        r = await world.post(
            "/v1/chat/completions", W.chat(model=W.MODEL, reasoning={"effort": "max"})
        )
        assert r.status_code == 400 and "it accepts none, low, medium, high" in r.text
        r = await world.post(
            "/v1/chat/completions", W.chat(model=W.MODEL, tools=TOOLS, reasoning={"effort": "high"})
        )
        assert r.status_code == 400 and "only reasoning effort none" in r.text
        assert world.openrouter.calls == 0
    finally:
        await world.aclose()


async def test_the_one_valid_setting_is_applied_and_reported(tmp_path, monkeypatch):
    _with_caps(monkeypatch, LUNA)
    world = W.build_world(tmp_path)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, tools=TOOLS))
        assert r.status_code == 200, r.text
        assert r.json()["fugal"]["reasoning_applied"] == ["reasoning effort none (tools)"]
        assert world.openrouter.requests[-1].json["reasoning"] == {"effort": "none"}
    finally:
        await world.aclose()


async def test_a_zero_frame_with_a_zero_cost_settles_at_zero_without_a_lookup(
    tmp_path, request_lines
):
    """Item 6, decided 2026-11-29 (docs/CONTRACTS.md section 4): the supplier's only usage
    frame is the zero one WITH an explicit cost 0 and no content came: settled at zero by
    rule (it was estimated and billed before); nothing for the lookup flag to mark."""
    from fugal_gateway.config import GatewayConfig

    cfg = GatewayConfig(
        rate_limit_per_min=0,
        grace_s=0.3,
        journal_path="x",
        lookup_zero_cost_generations=True,
    )
    world = W.build_world(
        tmp_path,
        config=cfg,
        openrouter=W.answering(
            chunks=[],
            finish_reason="length",
            cost_text="0",
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        ),
    )
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=20))
        assert r.status_code == 200
        (row,) = world.rows()
        assert row["pricing_policy"] == "supplier_reported_nothing_used"
        assert (row["estimated"], row["input_tokens"], row["bill_pico"]) == (0, 0, 0)
        (line,) = request_lines()
        assert line["settled_zero"] == "supplier_reported_nothing_used"
        assert "generation_lookup" not in line and "usage_not_credible" not in line
    finally:
        await world.aclose()


async def test_a_zero_frame_without_a_cost_is_still_marked_for_the_lookup(tmp_path, request_lines):
    """The same zero frame from a reported-cost route but WITHOUT a cost: estimated and
    marked as before; with the lookup flag on, marked for the designed lookup."""
    from fugal_gateway.config import GatewayConfig

    cfg = GatewayConfig(
        rate_limit_per_min=0,
        grace_s=0.3,
        journal_path="x",
        lookup_zero_cost_generations=True,
    )
    world = W.build_world(
        tmp_path,
        config=cfg,
        openrouter=W.answering(
            chunks=[],
            finish_reason="length",
            cost_text=None,
            usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        ),
    )
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, max_tokens=20))
        assert r.status_code == 200
        (row,) = world.rows()
        assert row["estimated"] == 1 and row["input_tokens"] > 0 and row["bill_pico"] > 0
        (line,) = request_lines()
        assert line["generation_lookup"] == "not_built" and line["usage_not_credible"] is True
    finally:
        await world.aclose()


async def test_a_named_request_setting_a_refused_sampling_parameter_is_a_400(tmp_path, monkeypatch):
    _with_caps(
        monkeypatch,
        {"refuses_params": ["temperature", "top_p", "top_k"], "source": "documentation (test)"},
    )
    world = W.build_world(tmp_path)
    try:
        world.paid()
        r = await world.post("/v1/chat/completions", W.chat(model=W.MODEL, temperature=0.2))
        assert r.status_code == 400 and "does not accept temperature" in r.text
        assert world.openrouter.calls == 0
        ok = await world.post("/v1/chat/completions", W.chat(model=W.MODEL))
        assert ok.status_code == 200
    finally:
        await world.aclose()
