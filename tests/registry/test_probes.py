"""Health and capability checks: counting, reasons, and how little they spend."""

from __future__ import annotations

import pytest

from fugal_gateway.contracts import relay as contract
from fugal_gateway.registry.probes import (
    P_MODEL_MISMATCH,
    P_MODEL_NOT_LISTED,
    P_NODE_KEY,
    P_PROVIDER_KEY,
    P_PROVIDER_MISSING,
    P_SATURATED,
    P_SLOT_MISMATCH,
    P_TLS_PIN,
    P_UNHEALTHY,
    P_UNREACHABLE,
    ProbeConfig,
    ProbePlan,
    ProviderWire,
    reason_for_status,
    step,
)
from fugal_gateway.registry.store import HEALTHY, PROBATION, SUSPENDED
from tests.fakes.relay import FakeRelay
from tests.registry.conftest import M_OK, N_FAIL, NETUID, PRODUCT

CFG = ProbeConfig(fail_threshold=3, restore_threshold=2)


def run(state, results):
    oks = fails = 0
    seen = []
    for ok in results:
        state, oks, fails = step(state, oks, fails, ok, CFG)
        seen.append(state)
    return seen


# ------------------------------------------------------------------ the counting rule


def test_n_consecutive_failures_suspend():
    assert run(HEALTHY, [False, False, False]) == [HEALTHY, HEALTHY, SUSPENDED]


def test_a_success_in_between_resets_the_failure_count():
    assert run(HEALTHY, [False, False, True, False, False]) == [HEALTHY] * 5


def test_m_consecutive_successes_restore():
    assert run(SUSPENDED, [True, True]) == [SUSPENDED, HEALTHY]
    assert run(SUSPENDED, [True, False, True, True]) == [SUSPENDED, SUSPENDED, SUSPENDED, HEALTHY]


def test_a_new_worker_is_on_probation_until_m_successes():
    assert run(PROBATION, [True, True]) == [PROBATION, HEALTHY]
    assert run(PROBATION, [False, False, False]) == [PROBATION, PROBATION, SUSPENDED]


def test_status_codes_map_to_reasons():
    assert reason_for_status(200) == "ok"
    # docs/CONTRACTS.md section 7: 401 wrong node key, 421 unknown slot, 501 missing or
    # unknown provider, 429 saturated.
    # A 401 is the relay's only when the relay's own refusal is the body; the relay passes
    # a provider's 401 (the miner's key refused) through unchanged.
    assert reason_for_status(401, {"error": "bad_node_key"}) == P_NODE_KEY == "node_key_rejected"
    openai_401 = {"error": {"code": "invalid_api_key", "type": "invalid_request_error"}}
    assert reason_for_status(401, openai_401) == P_PROVIDER_KEY == "provider_key_rejected"
    assert reason_for_status(401) == P_PROVIDER_KEY  # no relay refusal in the body
    assert reason_for_status(421) == P_SLOT_MISMATCH
    assert reason_for_status(429) == P_SATURATED
    assert reason_for_status(501) == P_PROVIDER_MISSING == "provider_missing"
    assert reason_for_status(500) == "http_500"


@pytest.mark.parametrize(
    "kw",
    [
        {"health_interval_s": 0},
        {"capability_interval_s": -1},
        {"proving_interval_s": 1.5},
        {"fail_threshold": 0},
        {"restore_threshold": 0},
    ],
)
def test_probe_config_is_validated(kw):
    with pytest.raises(ValueError):
        ProbeConfig(**kw)


def test_default_rates_are_conservative():
    cfg = ProbeConfig()
    assert cfg.capability_interval_s >= 3600  # a healthy provider: at most one token an hour
    assert cfg.proving_interval_s >= 600


# ------------------------------------------------------------------ suspension, restoration


async def test_new_worker_is_ineligible_until_m_health_checks_pass(world):
    await world.register()
    await world.offer(1000)
    for _ in range(M_OK - 1):
        await world.probes(1)
        assert world.worker()["state"] == "pending"
        assert world.the_offer()["eligible"] is False
    await world.probes(1)
    assert world.worker()["state"] == "active"
    assert world.the_offer()["eligible"] is True


async def test_health_suspension_and_restoration_counts(world):
    await world.make_active()
    world.relay.unhealthy = True
    for _ in range(N_FAIL - 1):
        await world.probes(1)
        assert world.worker()["state"] == "active"  # fewer than N failures: still served
    await world.probes(1)
    worker = world.worker()
    assert (worker["state"], worker["reason"]) == ("suspended", f"health:{P_UNHEALTHY}")
    assert world.the_offer()["reason"] == "no_active_worker"
    assert world.registry.build_snapshot()["workers"] == []

    world.relay.unhealthy = False
    for _ in range(M_OK - 1):
        await world.probes(1)
        assert world.worker()["state"] == "suspended"  # just back: not yet eligible
        assert world.registry.build_snapshot()["workers"] == []
    await world.probes(1)
    assert world.worker()["state"] == "active"
    assert len(world.registry.build_snapshot()["workers"]) == 1


async def test_a_failure_while_recovering_starts_the_count_again(world):
    await world.make_active()
    world.relay.unhealthy = True
    await world.probes(N_FAIL)
    world.relay.unhealthy = False
    await world.probes(M_OK - 1)
    world.relay.unhealthy = True
    await world.probes(1)
    world.relay.unhealthy = False
    await world.probes(M_OK - 1)
    assert world.worker()["state"] == "suspended"
    await world.probes(1)
    assert world.worker()["state"] == "active"


async def test_unreachable_relay_and_changed_tls_key(world):
    await world.make_active()
    world.relay.down = True
    await world.probes(N_FAIL)
    assert world.worker()["reason"] == f"health:{P_UNREACHABLE}"
    world.relay.down = False
    await world.probes(M_OK)
    assert world.worker()["state"] == "active"
    # The relay comes back with another TLS key: the pinned connection refuses it.
    world.relay.rotate_tls()
    await world.probes(N_FAIL)
    assert world.worker()["reason"] == f"health:{P_TLS_PIN}"


# ------------------------------------------------------------------ capability reasons


@pytest.mark.parametrize(
    ("switch", "reason"),
    [
        # The contract's codes: 501 the relay holds no key for the provider, 401 the
        # relay rejected the gateway's node key.
        ("key_missing", P_PROVIDER_MISSING),
        ("wrong_slot", P_SLOT_MISMATCH),
        ("saturated", P_SATURATED),
        ("wrong_node_key", P_NODE_KEY),
        # Seen on real TDX (testnet run 2026-11-27): the provider refuses the miner's key
        # with its own 401, which the relay passes through. Not the node key.
        ("provider_401", P_PROVIDER_KEY),
        ("model_echo", P_MODEL_MISMATCH),
        ("model_not_listed", P_MODEL_NOT_LISTED),
    ],
)
async def test_capability_failure_reasons(world, switch, reason):
    await world.make_active()
    assert world.the_offer()["eligible"] is True
    if switch == "key_missing":
        world.relay.key_missing = {"openai"}
    elif switch == "model_echo":
        world.relay.upstreams["openai"].model_echo = "some/other-model"
    elif switch == "model_not_listed":
        world.relay.models = {"openai": ["some/other-model"]}
    elif switch == "provider_401":
        up = world.relay.upstreams["openai"]
        up.statuses = [200] * up.calls + [401] * 50
        up.error_body = b'{"error":{"message":"Incorrect API key","code":"invalid_api_key"}}'
    else:
        setattr(world.relay, switch, True)
    # A healthy provider is only checked every capability_interval_s; step that far.
    step_s = world.registry.prober.config.capability_interval_s
    for _ in range(N_FAIL - 1):
        world.clock.advance(step_s)
        await world.registry.probe(world.clock.t)
        assert world.the_offer()["eligible"] is True
    world.clock.advance(step_s)
    await world.registry.probe(world.clock.t)
    offer = world.the_offer()
    assert (offer["eligible"], offer["reason"]) == (False, "provider_check_failing")
    assert offer["detail"] == reason
    assert world.worker()["providers"][0]["state"] == reason
    # The worker itself is still healthy; only this provider's routes are gone.
    assert world.worker()["state"] == "active"
    assert world.registry.build_snapshot()["workers"][0]["routes"] == []


async def test_capability_restoration_needs_m_successes(world):
    await world.make_active()
    world.relay.saturated = True
    step_s = world.registry.prober.config.capability_interval_s
    for _ in range(N_FAIL):
        world.clock.advance(step_s)
        await world.registry.probe(world.clock.t)
    assert world.the_offer()["eligible"] is False
    world.relay.saturated = False
    await world.probes(M_OK - 1)
    assert world.the_offer()["eligible"] is False
    await world.probes(1)
    assert world.the_offer()["eligible"] is True


# ------------------------------------------------------------------ what is sent, and how often


async def test_capability_check_goes_through_the_relay_with_the_default_token_cap(world):
    await world.make_active()
    upstream = world.relay.upstreams["openai"]
    sent = [r for r in world.relay.requests if r.method == "POST"]
    assert sent, "no capability request was made"
    headers = sent[0].headers
    assert headers[contract.H_NODE_KEY] == world.relay.node_secret
    assert headers[contract.H_PROVIDER] == "openai"
    assert headers[contract.H_SLOT] == world.relay.slots("openai")[0]
    assert headers[contract.H_UPSTREAM_MODEL] == PRODUCT
    assert len(headers[contract.H_REQUEST_ID]) == 26  # a ULID
    # The model list came first, then the default cap was asked for (16 tokens: OpenAI
    # refuses a 1-token cap on its reasoning models, walkthrough lab 2026-11-29).
    paths = [(r.method, r.path) for r in world.relay.requests if r.path.startswith("/v1/")]
    assert paths[:2] == [("GET", "/v1/models"), ("POST", "/v1/chat/completions")]
    body = upstream.requests[0].json
    assert body["max_tokens"] == 16 and body["stream"] is False and body["model"] == PRODUCT
    # The provider saw the miner's key and none of the gateway's headers.
    seen = upstream.requests[0].headers
    assert seen["authorization"] == "Bearer sk-test-not-a-real-key-1"
    assert not any(k.lower().startswith("x-fugal-") for k in seen)


async def test_a_bad_key_is_caught_by_the_free_step(world):
    """A 501 on the model list means the paid one-token request is never sent."""
    await world.register()
    await world.offer(1000)
    world.relay.key_missing = {"openai"}
    await world.probes(N_FAIL)
    assert world.relay.upstreams["openai"].calls == 0


async def test_paid_checks_are_rate_limited(world):
    await world.make_active()
    upstream = world.relay.upstreams["openai"]
    calls = upstream.calls
    assert calls == M_OK  # one per proving round, no more
    health_before = sum(1 for r in world.relay.requests if r.path == contract.HEALTH_PATH)
    # Healthy now: many health rounds later, still inside capability_interval_s...
    cfg = world.registry.prober.config
    for _ in range(5):
        world.clock.advance(cfg.health_interval_s)
        await world.registry.probe(world.clock.t)
    assert upstream.calls == calls
    health_after = sum(1 for r in world.relay.requests if r.path == contract.HEALTH_PATH)
    assert health_after == health_before + 5
    # ...and one more once the interval has passed.
    world.clock.advance(cfg.capability_interval_s)
    await world.registry.probe(world.clock.t)
    assert upstream.calls == calls + 1


async def test_checks_not_yet_due_are_not_run(world):
    await world.make_active()
    before = len(world.relay.requests)
    report = await world.registry.probe(world.clock.t)
    assert (report.health_checks, report.capability_checks) == (0, 0)
    assert len(world.relay.requests) == before


async def test_no_paid_check_without_an_offer_for_the_provider(world):
    await world.register()
    await world.probes(M_OK + 2)
    assert world.worker()["state"] == "active"
    assert world.relay.upstreams["openai"].calls == 0
    assert not [r for r in world.relay.requests if r.path.startswith("/v1/")]


async def test_capability_can_be_switched_off(tmp_path):
    from tests.registry.conftest import build_world

    world = build_world(tmp_path)
    world.registry.prober.config = ProbeConfig(
        health_interval_s=10, proving_interval_s=10, capability_enabled=False
    )
    await world.register()
    await world.offer(1000)
    await world.probes(4)
    assert world.relay.upstreams["openai"].calls == 0
    world.store.close()


async def test_nothing_is_sent_to_a_relay_that_did_not_attest(world):
    world.relay.bad_binding = "hotkey"
    assert (await world.register()).status_code == 422
    await world.offer(1000)
    seen = len(world.relay.requests)
    await world.probes(3)
    assert len(world.relay.requests) == seen  # no health check, no node key, no spend


async def test_nothing_is_sent_to_a_worker_the_operator_suspended(world):
    wid = await world.make_active()
    world.registry.suspend_worker(wid)
    seen = len(world.relay.requests)
    await world.probes(3)
    assert len(world.relay.requests) == seen


async def test_nothing_is_sent_when_the_miner_is_no_longer_admitted(world):
    await world.make_active()
    world.chain.register(NETUID, world.miner.address, uid=None, block=world.chain.advance(1))
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.refresh_chain(world.clock.t)
    seen = len(world.relay.requests)
    await world.probes(3)
    assert len(world.relay.requests) == seen
    # Back on the subnet: checks resume.
    world.chain.register(NETUID, world.miner.address, uid=11, block=world.chain.advance(1))
    world.clock.advance(world.registry.config.chain_interval_s)
    await world.registry.refresh_chain(world.clock.t)
    await world.probes(1)
    assert len(world.relay.requests) > seen


async def test_no_capability_check_while_the_health_check_is_failing(world):
    await world.make_active()
    calls = world.relay.upstreams["openai"].calls
    world.relay.unhealthy = True
    world.clock.advance(world.registry.prober.config.capability_interval_s)
    await world.registry.probe(world.clock.t)
    assert world.relay.upstreams["openai"].calls == calls


async def test_slots_take_turns(world):
    world.relay.api_keys = {"openai": ["sk-test-not-a-real-key-1", "sk-test-not-a-real-key-2"]}
    await world.make_active()
    used = [
        r.headers[contract.H_SLOT]
        for r in world.relay.requests
        if r.method == "POST" and r.path.startswith("/v1/")
    ]
    assert used[:2] == world.relay.slots("openai")
    keys = [r.headers["authorization"] for r in world.relay.upstreams["openai"].requests[:2]]
    assert keys == ["Bearer sk-test-not-a-real-key-1", "Bearer sk-test-not-a-real-key-2"]


async def test_probe_model_is_the_cheapest_offered_product(world):
    await world.register()
    await world.offer(1000, model="example/frontier-large")
    await world.offer(1000, model=PRODUCT)
    await world.offer(1000, model="example/no-such-model")
    await world.probes(1)
    assert world.relay.upstreams["openai"].requests[0].json["model"] == PRODUCT


async def test_a_check_that_cannot_run_counts_as_a_failure(world):
    """An error that is not an HTTP error must not leave a worker looking healthy."""
    await world.make_active()
    real_client = world.net.client

    def broken(endpoint, pin):
        raise RuntimeError("cannot build a client for this endpoint")

    world.net.client = broken  # type: ignore[method-assign]
    await world.probes(N_FAIL)
    assert world.worker()["reason"] == "health:probe_error"
    world.net.client = real_client  # type: ignore[method-assign]
    await world.probes(M_OK)
    assert world.worker()["state"] == "active"


async def test_one_broken_relay_does_not_stop_the_others(world):
    await world.make_active()
    second = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-2.test"))
    assert (await world.register(second)).status_code == 200
    world.relay.down = True
    await world.probes(M_OK)
    states = {w["endpoint"]: w["state"] for w in world.status()["workers"]}
    assert states["https://relay-2.test"] == "active"


# ------------------------------------------------------------------ the probe plan


def test_plan_from_upstreams_file():
    doc = {
        "schema": "fugal.inference.upstreams/1",
        "upstreams": [
            {
                "provider": "openai",
                "class": "maker",
                "host": "api.openai.com",
                "paths": ["/v1/chat/completions", "/v1/models"],
                "auth": "bearer",
                "wire": "openai",
            },
            {
                "provider": "anthropic",
                "class": "maker",
                "host": "api.anthropic.com",
                "paths": ["/v1/messages"],
                "auth": "x-api-key",
                "wire": "anthropic",
            },
            {
                "provider": "google",
                "class": "maker",
                "host": "generativelanguage.googleapis.com",
                "paths": ["/v1beta/models"],
                "auth": "x-goog-api-key",
                "wire": "gemini",
            },
            {
                "provider": "saygm_gemini",
                "class": "marketplace",
                "host": "api.saygm.com",
                "paths": ["/v1beta/models/"],
                "auth": "bearer",
                "wire": "gemini",
            },
            {
                "provider": "host-x",
                "class": "attested_host",
                "host": "llm.host-x.example",
                "paths": ["/api/v2/chat/completions"],
                "auth": "bearer",
                "wire": "openai",
            },
        ],
    }
    plan = ProbePlan.from_upstreams(doc)
    assert plan.wire_for("openai") == ProviderWire(
        "openai", "/v1/models", "/v1/chat/completions", "max_completion_tokens"
    )
    # No model-list path in the file: that step is skipped rather than refused by the relay.
    assert plan.wire_for("anthropic") == ProviderWire("anthropic", None, "/v1/messages")
    assert plan.wire_for("host-x") == ProviderWire("openai", None, "/api/v2/chat/completions")
    assert plan.wire_for("google").wire == "gemini"
    assert plan.wire_for("google").models_path == "/v1beta/models"
    # Relay image 4's saygm_gemini lists only the call prefix: no model-list step (the relay
    # would refuse it, and SayGM answers 404 there), the same generateContent call.
    assert plan.wire_for("saygm_gemini").wire == "gemini"
    assert plan.wire_for("saygm_gemini").models_path is None
    path, _, _ = plan.wire_for("saygm_gemini").chat_request("gemini-3.1-flash-lite")
    assert path == "/v1beta/models/gemini-3.1-flash-lite:generateContent"
    assert plan.wire_for("unlisted") == ProviderWire()

    path, headers, body = plan.wire_for("anthropic").chat_request("claude-x")
    assert path == "/v1/messages" and "anthropic-version" in headers
    assert body["max_tokens"] == 16 and body["model"] == "claude-x"
    path, _, body = plan.wire_for("google").chat_request("gemini-x")
    assert path == "/v1beta/models/gemini-x:generateContent"
    assert body["generationConfig"] == {"maxOutputTokens": 16}
    # OpenAI itself takes max_completion_tokens (it refuses max_tokens for its reasoning
    # models); another OpenAI-shaped host keeps max_tokens.
    _, _, body = plan.wire_for("openai").chat_request("gpt-x")
    assert "max_tokens" not in body and body["max_completion_tokens"] > 0
    _, _, body = plan.wire_for("host-x").chat_request("org/model")
    assert body["max_tokens"] == 16 and "max_completion_tokens" not in body
    _, _, body = plan.wire_for("unlisted").chat_request("m")
    assert body["max_tokens"] == 16


def test_plan_refuses_a_file_that_is_not_an_upstreams_document():
    with pytest.raises(ValueError, match="upstreams.json"):
        ProbePlan.from_upstreams({"schema": "fugal.inference.upstreams/1", "upstreams": []})
    with pytest.raises(ValueError):
        ProbePlan.from_upstreams({"upstreams": [{"provider": "x"}]})


def test_wire_reads_model_lists_and_echoes():
    openai = ProviderWire()
    assert openai.model_ids({"data": [{"id": "a"}, {"id": "b"}, "junk"]}) == ["a", "b"]
    assert openai.model_ids(["not", "a", "dict"]) == []
    assert openai.echo({"model": "a"}) == "a" and openai.echo({}) is None
    gemini = ProviderWire("gemini", "/v1beta/models", "/x")
    assert gemini.model_ids({"models": [{"name": "models/g-1"}]}) == ["g-1"]
    assert gemini.echo({"modelVersion": "g-1"}) == "g-1"


# ------------------------------------------------------------------ a provider still proving


async def test_a_provider_still_proving_says_so_in_plain_words_and_keeps_its_reason(world):
    """Walkthrough 2026-11-28: a provider coming back after a failure read
    ``provider_check_failing``, which miners took for a failure. The reason code stays (the
    subnet's miner tooling reads it); the detail and the hint now say it is still proving,
    how many checks it needs and how far apart they run."""
    await world.make_active()
    world.relay.key_missing = {"openai"}
    for _ in range(N_FAIL):  # a healthy provider is checked every capability_interval_s
        world.clock.advance(world.registry.prober.config.capability_interval_s)
        await world.registry.probe(world.clock.t)
    failing = world.the_offer()
    assert (failing["eligible"], failing["reason"]) == (False, "provider_check_failing")
    assert failing["detail"] == P_PROVIDER_MISSING
    assert "Nothing has failed" not in failing["hint"]  # a real failure keeps its hint

    world.relay.key_missing = set()
    await world.probes(1)  # one check passes; M_OK are needed
    proving = world.the_offer()
    assert (proving["eligible"], proving["reason"]) == (False, "provider_check_failing")
    assert proving["detail"] == f"proving: 1 of {M_OK} checks passed"
    from fugal_gateway.registry.api import _duration

    every = _duration(world.registry.prober.config.proving_interval_s)
    assert proving["hint"].startswith("Nothing has failed: this provider is still proving")
    assert f"{M_OK} capability checks" in proving["hint"]
    assert f"about every {every}," in proving["hint"]
    assert f"1 of {M_OK} have passed" in proving["hint"]

    await world.probes(M_OK - 1)
    assert world.the_offer()["eligible"] is True


def test_duration_words():
    from fugal_gateway.registry.api import _duration

    assert _duration(600) == "10 minutes"
    assert _duration(60) == "1 minute"
    assert _duration(45) == "45 seconds"
    assert _duration(7200) == "2 hours"
