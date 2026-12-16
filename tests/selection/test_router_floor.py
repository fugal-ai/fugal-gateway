"""The router's safety floor (router_floor.py): a new head is served only if it scores at
least the served head on our labelled test set; otherwise the served head keeps serving and
the operator view says why."""

import hashlib
import json

import pytest

from fugal_gateway.config import ConfigError
from fugal_gateway.head_reload import HeadReloader
from fugal_gateway.router_floor import FloorError, RouterFloor, from_env, load, parse, score
from tests.selection.test_head_reload import M1, M2, A, B, point, router, wrap


def rows(*items):
    return "\n".join(json.dumps(i) for i in items).encode()


SET = [
    {"qid": "q1", "text": "one", "labels": {"x@low": 1, "y@low": 0}},
    {"qid": "q2", "text": "two", "labels": {"x@low": 0, "y@low": 1}},
    {"qid": "q3", "text": "three", "labels": {"x@low": 1, "y@low": 1}},
]


class Ranker:
    """A picker stand-in: picks ``always`` for every question."""

    def __init__(self, head, always):
        self.identity = {"head_sha256": head}
        self.always = always
        self.calls = 0

    def ranking(self, text):
        self.calls += 1
        return [{"model": self.always}, {"model": "other"}]


def test_parse_and_hash(tmp_path):
    data = rows(*SET)
    path = tmp_path / "set.jsonl"
    path.write_bytes(data)
    items, sha = load(str(path), hashlib.sha256(data).hexdigest())
    assert [i.qid for i in items] == ["q1", "q2", "q3"] and len(sha) == 64
    with pytest.raises(FloorError, match="the compose names"):
        load(str(path), "0" * 64)
    for bad in (
        b"not json",
        rows({"qid": "a", "text": "t"}),
        rows({"qid": "a", "text": "t", "labels": {"x": 2}}),
        rows(SET[0], SET[0]),
        b"",
    ):
        with pytest.raises(FloorError):
            parse(bad)


def test_score_counts_unlabelled_picks_as_wrong():
    items = parse(rows(*SET))
    assert score(Ranker(A, "x@low").ranking, items) == {
        "n": 3,
        "right": 2,
        "accuracy": round(2 / 3, 6),
        "unlabelled": 0,
    }
    assert score(Ranker(A, "z@low").ranking, items)["unlabelled"] == 3


async def test_judge_passes_ties_and_refuses_worse():
    floor = RouterFloor(parse(rows(*SET)), "f" * 64)
    served = Ranker(A, "x@low")  # 2/3
    assert await floor.judge(Ranker(B, "y@low"), served) is None  # 2/3: a tie passes
    why = await floor.judge(Ranker("c" * 64, "z@low"), served)
    assert why.startswith("below the safety floor: 0.0% right on our 3-question test set")
    assert served.calls == 3  # the incumbent is scored once
    assert floor.snapshot()["last"]["passed"] is False


def test_from_env(tmp_path):
    assert from_env({}) is None
    data = rows(*SET)
    (tmp_path / "s.jsonl").write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    env = {
        "FUGAL_GATEWAY_ROUTER_FLOOR": str(tmp_path / "s.jsonl"),
        "FUGAL_GATEWAY_ROUTER_FLOOR_SHA256": sha,
    }
    assert len(from_env(env).items) == 3
    with pytest.raises(ConfigError):
        from_env({"FUGAL_GATEWAY_ROUTER_FLOOR_SHA256": sha})
    with pytest.raises(ConfigError):
        from_env({"FUGAL_GATEWAY_ROUTER_FLOOR": str(tmp_path / "s.jsonl")})
    with pytest.raises(ConfigError):
        from_env({**env, "FUGAL_GATEWAY_ROUTER_FLOOR_SHA256": "1" * 64})


class Floor:
    def __init__(self, why):
        self.why = why
        self.judged = []

    async def judge(self, candidate, incumbent):
        self.judged.append((candidate.identity["head_sha256"], incumbent.identity["head_sha256"]))
        return self.why

    def snapshot(self):
        return {"stub": True}


async def test_the_reload_keeps_the_served_head_below_the_floor(tmp_path):
    served = wrap(router(A, M1))
    ptr = point(tmp_path, B, M2)
    floor = Floor("below the safety floor: test")
    r = HeadReloader(served, ptr, build=lambda: router(B, M2), wrap=wrap, floor=floor)
    assert await r.run_once() == "failed"
    assert served.identity["head_sha256"] == A
    assert floor.judged == [(B, A)]
    assert any("below the safety floor" in p for p in r.problems())
    assert r.snapshot()["floor"] == {"stub": True}
    assert await r.run_once() == "skipped"  # not scored again while the pointer names it


async def test_the_reload_serves_a_head_at_or_above_the_floor(tmp_path):
    served = wrap(router(A, M1))
    ptr = point(tmp_path, B, M2)
    r = HeadReloader(served, ptr, build=lambda: router(B, M2), wrap=wrap, floor=Floor(None))
    assert await r.run_once() == "applied"
    assert served.identity["head_sha256"] == B
