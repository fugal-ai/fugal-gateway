"""Pick once per conversation (handlers/sticky.py): a fugal/auto conversation's later turns
reuse its first pick, with no router pass; a new conversation picks fresh."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from fugal_gateway.contracts.types import RouterPick, request_sha256
from fugal_gateway.handlers.sticky import StickyPicks
from fugal_gateway.selection.router_pick import CorePicker, PickError

from . import world as W


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def a_pick(entry: str = "m/a@low") -> RouterPick:
    req = {"model": entry.split("@")[0], "max_tokens": 4000}
    return RouterPick(
        entry_id=entry,
        request_fields=req,
        request_sha256=request_sha256(req),
        p_solve=0.7,
        ranked=(entry, "m/b@low"),
        scores_are_odds=False,
        system_prompt="house",
        timeout_s=60.0,
        temperature=None,
        alternatives=("m/b@low",),
    )


# ---- the cache itself


def test_off_by_default_holds_nothing():
    s = StickyPicks()
    s.put("conv-1", "h", a_pick())
    assert not s.enabled and s.get("conv-1", "h") is None and s.status()["entries"] == 0


def test_reuse_within_the_ttl_measured_from_the_last_use():
    clock = Clock()
    s = StickyPicks(3600, clock=clock)
    p = a_pick()
    s.put("conv-1", "h", p)
    clock.t += 3000
    assert s.get("conv-1", "h") is p  # a use restarts the conversation's time
    clock.t += 3000
    assert s.get("conv-1", "h") is p
    clock.t += 3601
    assert s.get("conv-1", "h") is None
    assert s.status()["expired"] == 1 and s.status()["entries"] == 0


def test_never_across_heads_or_conversations():
    s = StickyPicks(3600)
    s.put("conv-1", "head-a", a_pick())
    assert s.get("conv-2", "head-a") is None
    assert s.get("conv-1", "head-b") is None  # the head changed: fresh, and forgotten
    assert s.get("conv-1", "head-a") is None
    assert s.get(None, "head-a") is None


def test_bounded_least_recently_used_goes_first():
    s = StickyPicks(3600, max_entries=2)
    s.put("c1", "h", a_pick("m/1@low"))
    s.put("c2", "h", a_pick("m/2@low"))
    s.get("c1", "h")
    s.put("c3", "h", a_pick("m/3@low"))
    assert s.get("c2", "h") is None
    assert s.get("c1", "h").entry_id == "m/1@low"
    assert s.get("c3", "h").entry_id == "m/3@low"
    assert s.status()["entries"] == 2


# ---- CorePicker.repick: the call rebuilt for this turn, no forward pass


class StubFugal:
    identity = {"head_sha256": "ab" * 32, "protocol": 5, "scores_are_odds": False}

    def __init__(self) -> None:
        self.routes = 0
        self.request = {"model": "m/a", "max_tokens": 4000, "provider": {"order": ["x"]}}

    def route(self, *a: Any, **k: Any):
        self.routes += 1
        raise AssertionError("repick must not run the router")

    def worker_request(self, entry: str, max_tokens: int | None):
        req = copy.deepcopy(self.request)
        if max_tokens is not None and 0 < max_tokens < req["max_tokens"]:
            req["max_tokens"] = max_tokens
        return req

    def worker_timeout(self, request: Any, default: float = 180) -> float:
        return 99.0

    def worker_temperature(self, t: float | None) -> float | None:
        return None


def test_repick_rebuilds_the_call_for_this_turn():
    f = StubFugal()
    picker = CorePicker(f, compose_system=lambda cs: "house" + (" + " + cs if cs else ""))
    first = a_pick()
    first = RouterPick(
        **{
            **first.__dict__,
            "request_fields": f.worker_request("m/a@low", None),
            "request_sha256": request_sha256(f.worker_request("m/a@low", None)),
        }
    )
    again = picker.repick(first, max_tokens=100, client_system="be brief", temperature=0.3)
    assert f.routes == 0
    assert again.entry_id == first.entry_id and again.ranked == first.ranked
    assert again.request_fields["max_tokens"] == 100
    assert again.request_sha256 == first.request_sha256  # keyed on the entry's own call
    assert again.system_prompt == "house + be brief"
    assert again.timeout_s == 99.0 and again.temperature is None


def test_repick_refuses_when_the_entry_call_changed():
    f = StubFugal()
    picker = CorePicker(f, compose_system=lambda cs: "house")
    first = a_pick()  # its request hash is not the stub's entry request
    with pytest.raises(PickError):
        picker.repick(first, max_tokens=None, client_system=None)


# ---- end to end through the gateway


class RepickPicker(W.PricedPicker):
    def repick(self, first, *, max_tokens, client_system, temperature=None):
        self.calls.append(("repick", first.entry_id))
        return first


def turns(*texts: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for i, t in enumerate(texts):
        out.append({"role": "user", "content": t})
        if i < len(texts) - 1:
            out.append({"role": "assistant", "content": "ok"})
    return out


@pytest.fixture
async def sticky_world(tmp_path):
    w = W.build_world(tmp_path, picker=RepickPicker(entries=W.DEFAULT_ENTRIES, always=W.ENTRY))
    w.gw.sticky = StickyPicks(3600)
    yield w
    await w.aclose()


async def test_a_conversation_picks_once(sticky_world):
    w = sticky_world
    r1 = await w.post("/v1/chat/completions", {"model": "fugal/auto", "messages": turns("hi")})
    assert r1.status_code == 200, r1.text
    assert "pick_reused" not in r1.json()["fugal"]
    r2 = await w.post(
        "/v1/chat/completions", {"model": "fugal/auto", "messages": turns("hi", "and more?")}
    )
    assert r2.status_code == 200, r2.text
    meta = r2.json()["fugal"]
    assert meta["pick_reused"] is True and meta["route_ms"] == 0
    assert meta["final_model"] == r1.json()["fugal"]["final_model"]
    assert [c[0] for c in w.picker.calls] == ["pick", "repick"]
    # Another first message is another conversation: it picks fresh.
    r3 = await w.post("/v1/chat/completions", {"model": "fugal/auto", "messages": turns("new")})
    assert r3.status_code == 200 and "pick_reused" not in r3.json()["fugal"]
    assert [c[0] for c in w.picker.calls] == ["pick", "repick", "pick"]
    health = (await w.get("/health")).json()
    assert health["sticky_picks"]["hits"] == 1 and health["sticky_picks"]["entries"] == 2


async def test_off_every_turn_runs_the_router(world):
    for msgs in (turns("hi"), turns("hi", "and more?")):
        r = await world.post("/v1/chat/completions", {"model": "fugal/auto", "messages": msgs})
        assert r.status_code == 200 and "pick_reused" not in r.json()["fugal"]
    assert [c[0] for c in world.picker.calls] == ["pick", "pick"]


async def test_the_operator_health_reports_memory(world):
    mem = (await world.get("/health")).json()["memory"]
    assert set(mem) >= {"rss_mib", "peak_rss_mib"}
    if mem["rss_mib"] is not None:  # Linux
        assert 0 < mem["rss_mib"] <= mem["peak_rss_mib"]
