"""Relay image 4 lets router picks reach SayGM and Venice miners (2026-12-29).

Every entry of the pinned router menu (``deploy/pinned-head``) sets a reasoning effort. Under
relay image 3's list neither SayGM nor Venice documents a reasoning field, so
``pick_carry_problems`` refuses every pick on their miner routes (``vetted_miner_ok`` then
says no) and router picks never reach miners. Image 4's list (the one the compose names)
documents ``reasoning_effort`` on both, so each entry a miner can serve through them is
carried unchanged, the OpenRouter routing aside (``vetted_miner_ok`` drops it).

Live check 2026-12-29 (an internal note,
results-pinned.jsonl): each pair below answered 200 at the provider with the entry's exact
model, max_tokens and reasoning_effort.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fugal_gateway.control import load_model_ids, load_probe_plan
from fugal_gateway.suppliers.carry import pick_carry_problems, relay_request_fields

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"
IMAGE3 = load_probe_plan(str(DEPLOY / "relay-upstreams.image3.json"))
IMAGE4 = load_probe_plan(str(DEPLOY / "relay-upstreams.image4.json"))
IDS = load_model_ids(str(DEPLOY / "miner-model-ids.production.json"))


def _menu() -> list[dict]:
    current = json.loads((DEPLOY / "pinned-head" / "current.json").read_text())
    return json.loads((DEPLOY / "pinned-head" / current["menu"]).read_text())["entries"]


def _fields(entry: dict) -> dict:
    """The entry's pinned request less its OpenRouter routing, as ``vetted_miner_ok``
    checks it."""
    return {k: entry[k] for k in ("model", "max_tokens", "reasoning") if k in entry}


# (entry id, provider) pairs whose model the provider serves (miner-model-ids).
PAIRS = [(e["id"], p) for e in _menu() for p in ("saygm", "venice") if (p, e["model"]) in IDS]


def test_the_menu_entries_a_miner_can_serve_are_the_eight_expected():
    assert {e for e, _ in PAIRS} == {
        "anthropic/claude-fable-5.2@medium",
        "anthropic/claude-sonnet-5.5@high",
        "deepseek/deepseek-v4-flash@low",
        "deepseek/deepseek-v4.1-flash-1017@low",
        "openai/gpt-6-luna@low",
        "openai/gpt-6.1-terra@low",
        "openai/gpt-6.2-sol@low",
        "z-ai/glm-5.3-flash@low",
    }
    assert len(PAIRS) == 14  # SayGM 7, Venice 7 (Muse Ember is OpenRouter only)


@pytest.mark.parametrize("entry_id,provider", PAIRS)
def test_image_4_carries_each_pick_that_image_3_refused(entry_id, provider):
    entry = next(e for e in _menu() if e["id"] == entry_id)
    fields = _fields(entry)
    for plan, expect_ok in ((IMAGE3, False), (IMAGE4, True)):
        wire = plan.wire_for(provider)
        problems = pick_carry_problems(
            wire=wire.wire,
            provider=provider,
            request_fields=fields,
            temperature=None,
            reasoning_allowed=wire.reasoning,
            force_body=wire.force_body,
            force_siblings=wire.force_siblings,
            capabilities=None,  # an aggregator or marketplace: the catalog row is not applied
        )
        assert (problems == []) is expect_ok, (plan is IMAGE4, problems)
    # What image 4's relay is sent: the provider's own flat field, the menu's value.
    wire = IMAGE4.wire_for(provider)
    _, native, problems = relay_request_fields(
        {"reasoning": entry["reasoning"]},
        wire=wire.wire,
        provider=provider,
        reasoning_allowed=wire.reasoning,
        extra_allowlist=(),
        force_body=wire.force_body,
        force_siblings=wire.force_siblings,
    )
    assert problems == [] and native == {"reasoning_effort": entry["reasoning"]["effort"]}
