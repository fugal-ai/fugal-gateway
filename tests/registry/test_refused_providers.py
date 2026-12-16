"""FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS: the operator refuses miner offers through a
provider (launch: openrouter) without touching the relay image or its upstream list.

A relay whose image lists the provider is still admitted and serves its other providers;
a new offer through the refused provider is a 403 with a stable code and a hint; an offer
stored before the setting makes no route and says why; withdrawing it still works.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from fugal_gateway.config import ConfigError, MinerConfig
from fugal_gateway.registry.offers import (
    HINTS,
    PROVIDER_NOT_ACCEPTED_HINT,
    OfferPolicy,
    OfferReason,
    ProviderView,
    WorkerView,
    evaluate,
)
from fugal_gateway.registry.store import OfferRow
from tests.fakes.relay import FakeRelay, TestMiner
from tests.registry.conftest import M_OK, PRODUCT, T0, build_world

OR_PRODUCT = "example/open-70b"  # has an openrouter route in the example catalog
HK = TestMiner(seed=1).address


def refuse(world, *providers: str) -> None:
    world.registry.offer_policy = dataclasses.replace(
        world.registry.offer_policy, refused_providers=frozenset(providers)
    )


def two_provider_relay(world) -> FakeRelay:
    """The launch shape: one relay holding an OpenAI key and an OpenRouter key."""
    relay = world.relay
    relay.api_keys = {"openai": ["sk-test-1"], "openrouter": ["sk-or-test-1"]}
    relay.__post_init__()
    return relay


def snapshot_routes(world) -> list[tuple[str, str]]:
    world.registry.write_snapshot()
    raw = json.loads(world.snapshot_path.read_text())
    return sorted((r["provider"], r["product_id"]) for w in raw["workers"] for r in w["routes"])


@pytest.fixture
def world(tmp_path):
    w = build_world(tmp_path)
    yield w
    w.store.close()


# ------------------------------------------------------------------ evaluate


def _offer(provider: str) -> OfferRow:
    return OfferRow(
        hotkey=HK,
        provider=provider,
        model=OR_PRODUCT,
        discount_bp=500,
        active_from=T0,
        pending_discount_bp=None,
        pending_active_at=None,
        withdrawn_at=None,
        signed_ts=T0,
        updated_at=T0,
    )


def test_a_refused_provider_makes_no_route_even_when_everything_else_holds(world):
    view = WorkerView(
        "wk_a",
        HK,
        True,
        "",
        {"openrouter": ProviderView(slots=("aaaaaaaaaaaa",), healthy=True)},
    )
    open_policy = OfferPolicy()
    assert evaluate(_offer("openrouter"), world.catalog, [view], open_policy).eligible
    st = evaluate(
        _offer("openrouter"),
        world.catalog,
        [view],
        OfferPolicy(refused_providers=frozenset({"openrouter"})),
    )
    assert (st.reason, st.routes, st.eligible) == (OfferReason.PROVIDER_NOT_ACCEPTED, (), False)
    assert st.hint == PROVIDER_NOT_ACCEPTED_HINT == HINTS[OfferReason.PROVIDER_NOT_ACCEPTED]


# ------------------------------------------------------------------ over HTTP


async def test_admission_passes_and_only_the_refused_provider_is_turned_away(world):
    two_provider_relay(world)
    refuse(world, "openrouter")
    resp = await world.register()
    assert resp.status_code == 200, resp.text  # a relay listing openrouter is admitted
    assert (await world.offer(1000)).status_code == 200  # openai: as before

    resp = await world.offer(1000, provider="openrouter", model=OR_PRODUCT)
    assert resp.status_code == 403
    err = resp.json()["error"]
    assert err["code"] == "provider_not_accepted"
    assert err["message"] == "offers through provider openrouter are not accepted"
    assert err["hint"] == PROVIDER_NOT_ACCEPTED_HINT
    assert world.store.offer(world.miner.address, "openrouter", OR_PRODUCT) is None

    await world.probes(M_OK)
    assert world.worker()["state"] == "active"
    assert snapshot_routes(world) == [("openai", PRODUCT)]


async def test_an_offer_stored_before_the_setting_serves_nothing_and_can_be_withdrawn(world):
    two_provider_relay(world)
    assert (await world.register()).status_code == 200
    assert (await world.offer(1000)).status_code == 200
    resp = await world.offer(1000, provider="openrouter", model=OR_PRODUCT)
    assert resp.status_code == 200, resp.text
    await world.probes(M_OK)
    assert snapshot_routes(world) == [("openai", PRODUCT), ("openrouter", OR_PRODUCT)]

    refuse(world, "openrouter")
    assert snapshot_routes(world) == [("openai", PRODUCT)]
    offers = {o["provider"]: o for o in world.status()["offers"]}
    assert (offers["openrouter"]["eligible"], offers["openrouter"]["reason"]) == (
        False,
        "provider_not_accepted",
    )
    assert offers["openai"]["eligible"] is True
    resp = await world.withdraw(provider="openrouter", model=OR_PRODUCT)
    assert resp.status_code == 200, resp.text


async def test_without_the_setting_nothing_changes(world):
    two_provider_relay(world)
    assert (await world.register()).status_code == 200
    resp = await world.offer(1000, provider="openrouter", model=OR_PRODUCT)
    assert resp.status_code == 200, resp.text


# ------------------------------------------------------------------ configuration


def test_the_variable_is_parsed_sorted_and_checked():
    assert MinerConfig.from_env({}).refused_providers == ()
    cfg = MinerConfig.from_env(
        {"FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS": " openrouter, ,engy,openrouter"}
    )
    assert cfg.refused_providers == ("engy", "openrouter")
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS": "Open Router"})


# ------------------------------------------------------------------ the allow list


def test_the_allow_list_refuses_every_provider_it_does_not_name(world):
    """FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS (owner decision D2, 2026-12-14: Venice, SayGM
    and OpenRouter only): a provider a later relay image adds is refused until named."""
    view = WorkerView(
        "wk_a",
        HK,
        True,
        "",
        {"openrouter": ProviderView(slots=("aaaaaaaaaaaa",), healthy=True)},
    )
    accept = OfferPolicy(accepted_providers=frozenset({"venice", "saygm", "openrouter"}))
    assert evaluate(_offer("openrouter"), world.catalog, [view], accept).eligible
    assert not accept.refuses("saygm") and accept.refuses("anthropic")
    assert accept.refuses("a-provider-image-4-adds")
    st = evaluate(
        _offer("openrouter"),
        world.catalog,
        [view],
        OfferPolicy(accepted_providers=frozenset({"venice", "saygm"})),
    )
    assert (st.reason, st.eligible) == (OfferReason.PROVIDER_NOT_ACCEPTED, False)
    # The refused list wins over the allow list.
    both = OfferPolicy(
        accepted_providers=frozenset({"openrouter"}), refused_providers=frozenset({"openrouter"})
    )
    assert both.refuses("openrouter")
    # No list at all refuses nothing.
    assert not OfferPolicy().refuses("anything")


async def test_over_http_the_allow_list_turns_away_an_unnamed_provider(world):
    two_provider_relay(world)
    world.registry.offer_policy = dataclasses.replace(
        world.registry.offer_policy, accepted_providers=frozenset({"openrouter"})
    )
    assert (await world.register()).status_code == 200
    resp = await world.offer(1000)  # openai: not named
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "provider_not_accepted"
    resp = await world.offer(1000, provider="openrouter", model=OR_PRODUCT)
    assert resp.status_code == 200, resp.text


def test_the_allow_list_variable_is_parsed_sorted_and_checked():
    assert MinerConfig.from_env({}).accepted_providers == ()
    cfg = MinerConfig.from_env(
        {"FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS": "venice, saygm,openrouter,venice"}
    )
    assert cfg.accepted_providers == ("openrouter", "saygm", "venice")
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS"):
        MinerConfig.from_env({"FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS": "Venice AI"})


def test_with_relay_image_2_the_launch_lists_accept_only_openrouter_and_saygm():
    """#40 merges with the provider lists on while relays run image 2 (no venice): of every
    provider image 2 lists, only openrouter and saygm are accepted."""
    import pathlib

    from fugal_gateway.config import MinerConfig

    root = pathlib.Path(__file__).resolve().parents[2]
    env = {}
    for line in (root / "deploy" / "env" / "control.miners.env").read_text().splitlines():
        if line and not line.startswith("#"):
            k, _, v = line.partition("=")
            env[k] = v
    cfg = MinerConfig.from_env(env)
    policy = OfferPolicy(
        refused_providers=frozenset(cfg.refused_providers),
        accepted_providers=frozenset(cfg.accepted_providers),
    )
    for fixture in (root / "tests" / "fixtures" / "relay").glob("upstreams_*.json"):
        image2 = {u["provider"] for u in json.loads(fixture.read_text())["upstreams"]}
        assert "venice" not in image2
        assert {p for p in image2 if not policy.refuses(p)} == {"openrouter", "saygm"}
