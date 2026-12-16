"""Pinned head mode and the router's input cap (pinned_head.py, owner decision 2026-12-16).

Unset (the default) changes nothing. Set, the gateway serves exactly the head baked into the
image, refuses anything that could replace it, and names it in /health and in the record
the /attestation document reads."""

from __future__ import annotations

import json

import pytest

from fugal_gateway import pinned_head as ph
from fugal_gateway.attest.service import read_router
from fugal_gateway.config import ConfigError, SealedConfig
from fugal_gateway.head_reload import HeadReloader
from fugal_gateway.selection import CorePicker
from tests.selection.test_head_reload import M1, M2, point, router, wrap
from tests.selection.test_router_pick import compose

H = "d" * 64


def env_for(tmp_path, *, sha=H, **extra):
    heads = tmp_path / "image-head"
    heads.mkdir(exist_ok=True)
    pointer = point(heads, H, M1, lam=12.0)
    return {
        ph.PINNED_ENV: pointer,
        ph.PINNED_SHA_ENV: sha,
        ph.SERVED_RECORD_ENV: str(tmp_path / "state" / "served.json"),
        **extra,
    }


def capped(f, cap=2048):
    f.identity = {**f.identity, "input_cap_tokens": cap, "backbone_revision": "2fc0636"}
    return f


def test_unset_changes_nothing():
    assert ph.pinned_problem({}) is None
    assert ph.configured_cap({}) is None and ph.cap_problem({}, None) is None
    assert ph.follow_refused({}) is None
    cfg = SealedConfig.from_env({})
    assert (cfg.pinned_head, cfg.router_max_input_tokens) == ("", "")
    env = {}
    assert ph.apply_cap(env) is None and env == {}


@pytest.mark.parametrize(
    "extra, words",
    [
        ({ph.PINNED_SHA_ENV: "zz"}, "must be the head's sha256"),
        ({"FUGAL_GATEWAY_HEAD_RELOAD_S": "60"}, "FUGAL_GATEWAY_HEAD_RELOAD_S"),
        ({"FUGAL_GATEWAY_SEED_POINTER": "/app/data/seed/current.json"}, "SEED_POINTER"),
        ({"FUGAL_CORE_HEAD": "/x.npz"}, "FUGAL_CORE_HEAD"),
        ({"FUGAL_HEAD_POINTER": "/var/lib/fugal/heads/current.json"}, "FUGAL_HEAD_POINTER"),
        ({ph.SERVED_RECORD_ENV: ""}, "FUGAL_GATEWAY_SERVED_RECORD"),
    ],
)
def test_what_could_replace_a_pinned_head_is_refused(tmp_path, extra, words):
    env = {**env_for(tmp_path), **extra}
    assert words in (ph.pinned_problem(env) or "")


def test_a_reload_switched_off_is_allowed(tmp_path):
    assert ph.pinned_problem({**env_for(tmp_path), "FUGAL_GATEWAY_HEAD_RELOAD_S": "0"}) is None


def test_the_sha_alone_is_refused():
    assert "without" in ph.pinned_problem({ph.PINNED_SHA_ENV: H})


def test_the_pinned_head_loads_and_is_recorded(tmp_path):
    env = env_for(tmp_path, **{ph.CAP_ENV: "2048"})
    built = []

    def build(pointer):
        built.append(pointer)
        return capped(router(H, M1, lam=12.0))

    fugal = ph.load_pinned(env, build=build)
    assert built == [env[ph.PINNED_ENV]]
    assert env[ph.CORE_CAP_ENV] == "2048"  # handed to fugal-core
    picker = CorePicker(fugal, compose_system=compose, pinned=True)
    assert picker.identity["pinned"] is True and picker.identity["head_sha256"] == H
    with pytest.raises(RuntimeError, match="never replaced"):
        picker.replace(router(H, M2))
    ph.write_served(env[ph.SERVED_RECORD_ENV], picker.identity)
    doc = json.loads(open(env[ph.SERVED_RECORD_ENV]).read())
    assert (doc["epoch"], doc["from"], doc["input_cap_tokens"]) == ("pinned", "pinned", 2048)
    # The attestation document names the pinned head (schema unchanged: epoch "pinned").
    assert read_router(env[ph.SERVED_RECORD_ENV]) == {
        "head_sha256": H,
        "protocol": 5,
        "epoch": "pinned",
        "backbone": "2fc0636",
    }


@pytest.mark.parametrize(
    "case, words",
    [
        ("other sha", "says"),
        ("other head", "not the pinned pointer's"),
        ("other menu", "not the pinned pointer's"),
        ("other lam", "landing record says 12.0"),
        ("other cap", "at most 4096 tokens"),
        ("no cap", "reports no input cap"),
        ("build fails", r"did not load \(SystemExit"),
    ],
)
def test_anything_but_exactly_the_pinned_head_refuses_the_start(tmp_path, case, words):
    env = env_for(tmp_path, **{ph.CAP_ENV: "2048"})
    f = capped(router(H, M1, lam=12.0))
    if case == "other sha":
        env[ph.PINNED_SHA_ENV] = "e" * 64
    elif case == "other head":
        f = capped(router("e" * 64, M1, lam=12.0))
    elif case == "other menu":
        f = capped(router(H, M2, lam=12.0))
    elif case == "other lam":
        f = capped(router(H, M1, lam=3.0))
    elif case == "other cap":
        f = capped(f, 4096)
    elif case == "no cap":
        f.identity.pop("input_cap_tokens")

    def build(pointer):
        if case == "build fails":
            raise SystemExit("unsupported profile_id")
        return f

    with pytest.raises(ConfigError, match=words):
        ph.load_pinned(env, build=build)


def test_a_missing_landing_record_refuses_a_v5_head(tmp_path):
    env = env_for(tmp_path)
    (tmp_path / "image-head" / f"{H}.landed.json").unlink()
    with pytest.raises(ConfigError, match="landing record"):
        ph.load_pinned(env, build=lambda p: router(H, M1, lam=12.0))


def test_the_follower_will_not_run_beside_a_pinned_head(tmp_path):
    from fugal_gateway import cli

    class Out:
        text = ""

        def write(self, s):
            self.text += s

    with pytest.raises(ConfigError, match="follower must not run"):
        cli.cmd_follow(type("A", (), {"once": True})(), env_for(tmp_path), Out())


def test_bad_cap_settings_are_refused():
    for raw in ("0", "x", "40000"):
        with pytest.raises(ConfigError, match=ph.CAP_ENV):
            ph.configured_cap({ph.CAP_ENV: raw})


async def test_the_reload_refuses_a_head_fit_under_another_cap(tmp_path):
    served = wrap(capped(router("a" * 64, M1)))
    ptr = point(tmp_path, "b" * 64, M2, lam=2.0)
    r = HeadReloader(
        served, ptr, build=lambda: capped(router("b" * 64, M2), 512), wrap=wrap, input_cap=2048
    )
    assert await r.run_once() == "failed"
    assert "at most 512 tokens" in r.problems()[0]
    assert served.identity["head_sha256"] == "a" * 64
    ok = HeadReloader(
        served, ptr, build=lambda: capped(router("b" * 64, M2)), wrap=wrap, input_cap=2048
    )
    assert await ok.run_once() == "applied"
