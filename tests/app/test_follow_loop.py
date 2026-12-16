"""The head follower as a loop (follow_loop.py) and the operator view's HOLD, resume and
rollback (opsview.py): files in the heads directory, so nothing needs a shell."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys

import pytest

from fugal_gateway import follow_loop
from fugal_gateway.opsview import OpsView
from fugal_gateway.sealed_serving import SealedServing
from tests.app import world as W

TOKEN = "operator-token-" + "f" * 40
OPS = {"authorization": "Bearer " + TOKEN, "x-forwarded-for": "203.0.113.9"}


class Runs:
    """A fake subprocess.run: records the follower's arguments."""

    def __init__(self, code=0, out=b"no new champion\n"):
        self.calls = []
        self.code, self.out = code, out

    def __call__(self, argv, **kw):
        self.calls.append(argv[2:])
        assert kw["timeout"] > 0 and kw["stderr"] == subprocess.STDOUT
        return subprocess.CompletedProcess(argv, self.code, stdout=self.out)


def test_a_tick_runs_the_follower_and_writes_its_status(tmp_path):
    runs = Runs(out=b"gate: champion aaaa beat the served bbbb\nSWITCHED\n")
    loop = follow_loop.FollowLoop(str(tmp_path), "/core/scripts/follow_champion.py", run=runs)
    assert loop.tick() == "ran"
    assert runs.calls == [[]]
    status = json.loads((tmp_path / "follow-loop.json").read_text())
    assert status["did"] == "ran" and status["exit_code"] == 0 and status["exit"] == "ok"
    assert status["lines"][-1] == "SWITCHED" and status["hold"] is None


def test_hold_stops_the_follower_and_resume_starts_it_again(tmp_path):
    runs = Runs()
    loop = follow_loop.FollowLoop(str(tmp_path), "/f.py", run=runs)
    text = follow_loop.set_hold(str(tmp_path), "bad champion\nsecond line")
    assert "bad champion second line" in text and (tmp_path / "HOLD").exists()
    assert loop.tick() == "held" and runs.calls == []
    assert follow_loop.state(str(tmp_path))["hold"].startswith("held by the operator")
    assert follow_loop.clear_hold(str(tmp_path)) and not follow_loop.clear_hold(str(tmp_path))
    assert loop.tick() == "ran" and runs.calls == [[]]


def test_a_rollback_request_runs_the_follower_rollback_once(tmp_path):
    runs = Runs()
    loop = follow_loop.FollowLoop(str(tmp_path), "/f.py", run=runs)
    follow_loop.request_rollback(str(tmp_path), "the new head misroutes")
    (tmp_path / "HOLD").write_text("held\n")  # a rollback runs even while held
    assert loop.tick() == "rollback"
    assert runs.calls == [["--rollback"]]
    assert not (tmp_path / "ROLLBACK-REQUEST").exists()
    assert loop.tick() == "held" and runs.calls == [["--rollback"]]


def test_a_follower_that_overruns_or_cannot_start_is_reported(tmp_path):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    loop = follow_loop.FollowLoop(str(tmp_path), "/f.py", run=slow)
    loop.tick()
    assert json.loads((tmp_path / "follow-loop.json").read_text())["exit_code"] == -1


def test_from_env_needs_the_heads_dir_and_the_core_tree(tmp_path):
    with pytest.raises(ValueError, match="FUGAL_HEADS_DIR"):
        follow_loop.from_env({})
    with pytest.raises(ValueError, match="FUGAL_CORE_DIR"):
        follow_loop.from_env({"FUGAL_HEADS_DIR": str(tmp_path / "heads")})
    core = tmp_path / "core" / "scripts"
    core.mkdir(parents=True)
    (core / "follow_champion.py").write_text("")
    env = {"FUGAL_HEADS_DIR": str(tmp_path / "heads"), "FUGAL_CORE_DIR": str(tmp_path / "core")}
    with pytest.raises(ValueError, match="at least"):
        follow_loop.from_env({**env, "FUGAL_FOLLOW_EVERY_S": "5"})
    loop = follow_loop.from_env({**env, "FUGAL_FOLLOW_EVERY_S": "120"})
    assert loop.every_s == 120 and loop.python == sys.executable


@pytest.fixture
async def ops_world(tmp_path):
    w = W.build_world(tmp_path)
    heads = tmp_path / "heads"
    heads.mkdir()
    ops = OpsView(hashlib.sha256(TOKEN.encode()).hexdigest(), heads_dir=str(heads))
    w.gw.sealed = SealedServing(ops=ops)
    yield w, heads
    await w.aclose()


async def _post(w, path, body=None, headers=OPS):
    async with w.client() as c:
        return await c.post(path, json=body, headers=headers)


async def test_the_operator_view_sets_and_clears_hold_and_asks_for_a_rollback(ops_world):
    w, heads = ops_world
    r = await _post(w, "/ops/v1/follow/hold", {"reason": "investigating"})
    assert r.status_code == 200 and "investigating" in (heads / "HOLD").read_text()
    r = await w.get("/ops/v1/follow", OPS)
    assert r.status_code == 200 and r.json()["hold"].startswith("held by the operator")
    r = await _post(w, "/ops/v1/follow/resume")
    assert r.status_code == 200 and r.json()["result"] is True and not (heads / "HOLD").exists()
    r = await _post(w, "/ops/v1/follow/rollback", {"reason": "bad picks"})
    assert r.status_code == 200 and (heads / "ROLLBACK-REQUEST").exists()


async def test_follow_actions_need_the_operator_token(ops_world):
    w, heads = ops_world
    r = await _post(w, "/ops/v1/follow/hold", {}, headers={"x-forwarded-for": "203.0.113.9"})
    assert r.status_code == 401 and not (heads / "HOLD").exists()
    r = await _post(w, "/ops/v1/follow/delete-everything")
    assert r.status_code == 404
    r = await _post(w, "/ops/v1/health")  # GET-only views are not POST targets
    assert r.status_code == 404
