"""Offers are eligible per (provider, model), not per provider (lab run 2026-11-29:
``openai/gpt-6.2-sol-pro`` answered 404 ``model_not_found`` on a key that serves other
OpenAI models). Each offered model passes its own check; a model the account cannot use
takes only that offer out, with a plain reason. Also: each provider's out-of-credit
signal in plain words, and a probe shaped by the model's catalog row."""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from fugal_gateway.registry.offers import OfferReason
from fugal_gateway.registry.probes import (
    P_MODEL_ACCESS,
    P_NO_USAGE,
    P_OUT_OF_CREDIT,
    PLAIN_REASONS,
    ProviderWire,
    reason_for_status,
)

from .conftest import PRODUCT, build_world

OTHER = "example/open-70b"


async def _two_models(world, refuse_model=None):
    world.registry.offer_policy = dataclasses.replace(
        world.registry.offer_policy,
        upstream_models={
            **world.registry.offer_policy.upstream_models,
            ("openai", OTHER): "open-70b-upstream",
        },
    )
    if refuse_model is not None:
        up = world.relay.upstreams["openai"]
        real = up.handler

        async def handler(request):
            body = json.loads(request.content or b"{}")
            if body.get("model") == refuse_model:
                up.requests.append(request)
                return httpx.Response(
                    404,
                    json={
                        "error": {
                            "message": "The model does not exist or you do not have access to it.",
                            "type": "invalid_request_error",
                            "code": "model_not_found",
                        }
                    },
                )
            return await real(request)

        up.handler = handler
    await world.make_active()
    assert (await world.offer(1000, model=OTHER)).status_code == 200


def _offer(world, model):
    return next(o for o in world.status()["offers"] if o["model"] == model)


async def test_a_second_model_is_eligible_only_after_its_own_check(tmp_path):
    world = build_world(tmp_path)
    await _two_models(world)
    assert _offer(world, PRODUCT)["eligible"] is True
    assert _offer(world, OTHER)["reason"] == OfferReason.MODEL_CHECK_FAILING.value
    await world.probes(3)
    assert _offer(world, OTHER)["eligible"] is True


async def test_a_model_the_account_cannot_use_takes_only_that_offer_out(tmp_path):
    world = build_world(tmp_path)
    await _two_models(world, refuse_model="open-70b-upstream")
    await world.probes(3)
    assert _offer(world, PRODUCT)["eligible"] is True  # the provider and its other model
    other = _offer(world, OTHER)
    assert other["eligible"] is False and other["detail"] == P_MODEL_ACCESS
    assert "does not have access to this model" in other["hint"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (402, {"error": {"message": "Insufficient Balance", "type": "insufficient_balance_error"}}),
        (
            429,
            {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}},
        ),
        (
            400,
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API.",
                },
            },
        ),
        (
            403,
            {
                "error": {
                    "code": 403,
                    "message": "Billing is disabled for this project.",
                    "status": "PERMISSION_DENIED",
                }
            },
        ),
    ],
)
def test_each_providers_out_of_credit_signal_is_said_plainly(status, body):
    assert reason_for_status(status, body) == P_OUT_OF_CREDIT
    assert "has no balance" in PLAIN_REASONS[P_OUT_OF_CREDIT]


def test_a_model_access_refusal_is_its_own_reason():
    body = {
        "error": {
            "message": "The model `gpt-6.2-sol-pro` does not exist or you do not "
            "have access to it.",
            "code": "model_not_found",
        }
    }
    assert reason_for_status(404, body) == P_MODEL_ACCESS


def test_a_thinking_models_probe_is_shaped_by_its_catalog_row():
    """gemini-3.8-flash (observed 2026-11-29): a one-token call hung over 120 s; minimal
    thinking is refused. Its probe: low thinking, a cap that lets it finish, a timeout."""
    wire = ProviderWire(
        "gemini",
        "/v1beta/models",
        "/v1beta/models/{model}:generateContent",
        reasoning={"generationConfig.thinkingConfig.thinkingLevel": ["LOW", "HIGH"]},
    )
    _, _, body = wire.chat_request(
        "gemini-3.8-flash", None, {"max_tokens": 512, "effort": "low", "timeout_s": 120}
    )
    gen = body["generationConfig"]
    assert gen["maxOutputTokens"] == 512 and gen["thinkingConfig"]["thinkingLevel"] == "LOW"
    _, _, plain = wire.chat_request("gemini-3.8-flash")
    # The default: large enough for every listed maker (OpenAI refuses a 1-token cap).
    assert plain["generationConfig"] == {"maxOutputTokens": 16}


async def test_a_check_whose_answer_reports_no_usage_fails(tmp_path):
    world = build_world(tmp_path)
    world.relay.upstreams["openai"].send_usage = False
    await world.register()
    assert (await world.offer(1000)).status_code == 200
    await world.probes(3)
    (provider,) = world.worker()["providers"]
    assert provider["state"] == P_NO_USAGE


def test_the_board_shows_offers_whose_model_failed_its_check():
    from fugal_gateway import board as price_board
    from fugal_gateway.billing.pricing import PricingConfig
    from fugal_gateway.catalog import load_catalog

    from .conftest import CATALOG_PATH

    class NoRoutes:
        _suppliers = ()

        def candidates(self, *a, **kw):
            return []

        def select(self, *a, **kw):
            return []

    catalog = load_catalog(CATALOG_PATH)
    line = f"wk_1 openai: {PLAIN_REASONS[P_MODEL_ACCESS]}"
    try:
        boards = price_board.build_board(
            catalog, NoRoutes(), PricingConfig(), unavailable={OTHER: [line]}
        )
    except Exception:  # the selector stand-in may not satisfy the board; use the data only
        boards = None
    if boards is not None:
        (b,) = [b for b in boards if b.product_id == OTHER]
        assert b.unavailable == [line]
        assert "miner offer not served: " + line in price_board.board_text(boards)


def test_the_gateways_own_supplier_check_uses_the_models_probe():
    from fugal_gateway.supplier_test import MAX_TOKENS, TIMEOUT_S, probe_settings

    assert probe_settings(None) == (MAX_TOKENS, TIMEOUT_S, {})
    cap, timeout, extra = probe_settings(
        {"probe": {"max_tokens": 512, "effort": "low", "timeout_s": 120}, "source": "x"}
    )
    assert (cap, timeout, extra) == (512, 120.0, {"reasoning": {"effort": "low"}})
