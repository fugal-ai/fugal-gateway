"""Images count in the input estimate, the miner bound and so the reservation, each at
the most the answering model's maker documents for one image (``carry.IMAGE_TOKENS``; a
catalog override per model), URL and inline alike; a file part a route cannot bound makes
it decline."""

from __future__ import annotations

import copy

import pytest

from fugal_gateway.handlers import run as run_module
from fugal_gateway.suppliers.carry import (
    DEFAULT_IMAGE_TOKENS,
    IMAGE_TOKENS,
    content_problems,
    image_tokens_per,
    media_counts,
)

from . import world as W

URL = {"type": "image_url", "image_url": {"url": "https://img.example/cat.png"}}
INLINE = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 40_000}}


def _capture(monkeypatch):
    seen = []
    original = run_module.Run.start

    def start(self):
        seen.append(self.plan)
        original(self)

    monkeypatch.setattr(run_module.Run, "start", start)
    return seen


def _ask(image):
    body = W.chat(model=W.MODEL)
    body["messages"] = [
        {"role": "user", "content": [{"type": "text", "text": "What is it?"}, image]}
    ]
    return body


@pytest.mark.parametrize("image", [URL, INLINE])
async def test_an_image_reserves_its_documented_maximum(world, monkeypatch, image):
    world.paid()
    seen = _capture(monkeypatch)
    plain = W.chat(model=W.MODEL, messages=[{"role": "user", "content": "What is it?"}])
    assert (await world.post("/v1/chat/completions", plain)).status_code == 200
    assert (await world.post("/v1/chat/completions", _ask(image))).status_code == 200
    base, with_image = seen[-2].input_estimate, seen[-1].input_estimate
    # The image costs its per-image maximum, never the size of its URL or base64 bytes.
    per = IMAGE_TOKENS["openai"]  # W.MODEL is an OpenAI model with no catalog override
    assert per <= with_image - base < per + 64
    assert seen[-1].reserved_input_tokens >= with_image


async def test_a_catalog_override_sets_one_models_image_cost(tmp_path, monkeypatch):
    real = W.catalog_doc

    def doc():
        d = copy.deepcopy(real())
        for p in d["products"]:
            if p["id"] == W.MODEL:
                p["capabilities"] = {"image_tokens": 258, "source": "test"}
        return d

    monkeypatch.setattr(W, "catalog_doc", doc)
    world = W.build_world(tmp_path)
    try:
        world.paid()
        seen = _capture(monkeypatch)
        assert (await world.post("/v1/chat/completions", _ask(URL))).status_code == 200
        text_only = seen[-1].input_estimate - 258
        assert 0 < text_only < 400
    finally:
        await world.aclose()


def test_every_maker_has_a_documented_per_image_maximum_and_files_decline():
    # Documented maxima read 2026-11-29 (sources in carry.py): OpenAI gpt-4o-mini's tile
    # cost, Anthropic's high-resolution tier, Gemini's ultra_high.
    assert IMAGE_TOKENS == {"openai": 48169, "anthropic": 4784, "google": 2240}
    assert DEFAULT_IMAGE_TOKENS == max(IMAGE_TOKENS.values())
    assert image_tokens_per("anthropic/claude-x", None) == 4784
    assert image_tokens_per("google/gemini-x", None) == 2240
    assert image_tokens_per("example/open-8b", None) == DEFAULT_IMAGE_TOKENS
    assert image_tokens_per("openai/x", {"image_tokens": 36000}) == 36000
    file_msg = [{"role": "user", "content": [{"type": "file", "file": {"file_id": "f"}}]}]
    assert media_counts(file_msg) == (0, 1)
    for wire in ("openai", "anthropic", "gemini"):
        assert content_problems(wire, file_msg)


def test_the_production_catalog_sets_each_openai_models_documented_maximum():
    import json
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2]
    doc = json.loads((root / "deploy" / "catalog.production.json").read_text())
    got = {
        p["id"]: (p.get("capabilities") or {}).get("image_tokens")
        for p in doc["products"]
        if p["id"].startswith("openai/")
    }
    assert got == {
        "openai/gpt-6-luna": 36000,
        "openai/gpt-6.1-terra": 36000,
        "openai/gpt-6.1-sol": 36000,
        "openai/gpt-6.2-sol": 36000,
        "openai/gpt-6.2-astra": 36000,
        "openai/gpt-4o-mini": 48169,
        # Added 2026-12-08a with no capability row: each takes OpenAI's documented maximum
        # (carry.IMAGE_TOKENS, 48169), the larger, safe bound.
        "openai/gpt-5.6-sol": None,
        "openai/gpt-5.6-terra": None,
        "openai/gpt-5.6-luna": None,
        "openai/gpt-5.5": None,
        "openai/gpt-5.4": None,
        "openai/gpt-5.4-mini": None,
        # Added 2026-12-29a, likewise with no capability row.
        "openai/gpt-6-astra": None,
        "openai/gpt-6-sol": None,
        "openai/gpt-6.3-astra": None,
        "openai/gpt-5.2": None,
        "openai/gpt-5.4-pro": None,
        "openai/gpt-5.5-pro": None,
        "openai/gpt-5.4-nano": None,
        "openai/gpt-oss-120b": None,
    }
    from fugal_gateway.suppliers.carry import image_tokens_per

    assert image_tokens_per("openai/gpt-5.5", None) == 48169
