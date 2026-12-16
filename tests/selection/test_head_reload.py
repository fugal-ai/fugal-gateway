"""In-process head reload (head_reload.py): a new head is loaded beside the served one,
checked, and swapped in; a head that fails is never served and the old one keeps serving."""

import gc
import json
import os
from types import SimpleNamespace

import pytest

from fugal_gateway.head_reload import HeadReloader, Refuse, landed_lam, read_pointer
from fugal_gateway.selection import CorePicker
from tests.selection.test_router_pick import MENU, StubFugal, compose

A, B, C = "a" * 64, "b" * 64, "c" * 64
M1, M2 = "1" * 64, "2" * 64


class Menu:
    def __init__(self, hash_, price_in):
        self.hash = hash_
        self.price_in = price_in

    def entry(self, entry_id):
        if entry_id not in MENU:
            raise KeyError(entry_id)
        return SimpleNamespace(price_in=self.price_in, price_out=10, call_out=0, pick_out=0)


def router(head, menu, protocol=5, lam=2.0, price_in=100):
    f = StubFugal(protocol=protocol, scores_are_odds=False)
    f.identity = {
        "source": "subnet",
        "head_sha256": head,
        "menu_hash": menu,
        "protocol": protocol,
        "lambda": lam,
        "scores_are_odds": False,
    }
    f.head = SimpleNamespace(menu=Menu(menu, price_in))
    return f


def point(d, head, menu, protocol=5, lam=2.0, record=True, **extra):
    p = {
        "version": 1,
        "head_sha256": head,
        "head": head + ".npz",
        "protocol": protocol,
        "epoch": "e00001234",
        "uid": 7,
        **extra,
    }
    if menu:
        p["menu_hash"], p["menu"] = menu, f"menus/{menu}.json"
    (d / "current.json").write_text(json.dumps(p))
    if record:
        (d / f"{head}.landed.json").write_text(json.dumps({"head_sha256": head, "lam": lam}))
    return str(d / "current.json")


def wrap(f):
    return CorePicker(f, compose_system=compose)


def reloader(picker, pointer, build):
    return HeadReloader(picker, pointer, build=build, wrap=wrap)


@pytest.fixture
def served():
    return wrap(router(A, M1))


async def test_no_pointer_and_an_unchanged_pointer_do_nothing(tmp_path, served):
    built = []
    r = reloader(served, str(tmp_path / "current.json"), lambda: built.append(1))
    assert await r.run_once() == "none"
    point(tmp_path, A, M1)
    assert await r.run_once() == "unchanged"
    assert built == [] and r.problems() == []


async def test_a_new_head_is_checked_and_swapped_in_without_a_restart(tmp_path, served):
    old = served._fugal
    new = router(B, M2, price_in=999)
    ptr = point(tmp_path, B, M2, lam=2.0)
    # A pick made on the old head just before the swap...
    before = served.pick("q", max_tokens=None, client_system=None)
    r = reloader(served, ptr, lambda: new)
    assert await r.run_once() == "applied"
    assert served._fugal is new and served.identity["head_sha256"] == B
    assert ("route", "What is 15% of 240?", None, True) in new.calls  # the check pick ran
    # ...is still priced from the menu that made it; a new pick from the new menu.
    assert served.pinned_price(before).in_pico == 100
    after = served.pick("q", max_tokens=None, client_system=None)
    assert served.pinned_price(after).in_pico == 999
    assert served.entry_price(after.entry_id).in_pico == 999
    assert r.applied[-1]["previous_head_sha256"] == A and r.applied[-1]["lam"] == 2.0
    assert await r.run_once() == "unchanged"
    del old


async def test_the_origin_of_a_pick_is_forgotten_with_the_pick(served):
    pick = served.pick("q", max_tokens=None, client_system=None)
    assert len(served._made_by) == 1
    del pick
    gc.collect()
    assert served._made_by == {}


@pytest.mark.parametrize(
    "case, words",
    [
        ("build fails", "did not load it (SystemExit)"),
        ("wrong menu", "loaded menu"),
        ("wrong lam", "landing record says"),
        ("no lam", "reports no lambda"),
        ("empty ranking", "ranked no model"),
        ("pick fails", "check route or pick failed (RuntimeError)"),
    ],
)
async def test_a_head_that_fails_is_not_served_and_not_retried(tmp_path, served, case, words):
    ptr = point(tmp_path, B, M2, lam=2.0)
    new = router(B, M2)
    if case == "wrong menu":
        new = router(B, M1)
    if case == "wrong lam":
        new = router(B, M2, lam=3.0)
    if case == "no lam":
        new.identity.pop("lambda")
    if case == "empty ranking":
        new.order, new.probs = [], []
    if case == "pick fails":

        def boom(*a, **k):
            raise RuntimeError("no")

        new.worker_request = boom
    builds = []

    def build():
        builds.append(1)
        if case == "build fails":
            raise SystemExit("head pointer names other bytes")  # what fugal-core does
        return new

    r = reloader(served, ptr, build)
    assert await r.run_once() == "failed"
    assert served.identity["head_sha256"] == A  # the old head keeps serving
    assert await r.run_once() == "skipped" and len(builds) == 1
    [problem] = r.problems()
    assert B[:16] in problem and words in problem and "keeps serving" in problem
    assert words in r.snapshot()["failed"][0]["why"]
    # The follower lands the next champion: that one is tried as usual.
    point(tmp_path, C, M2)
    r._build = lambda: router(C, M2)
    assert await r.run_once() == "applied" and served.identity["head_sha256"] == C
    assert r.problems() == []


async def test_a_v3_pointer_is_refused_and_v4_needs_no_landing_record(tmp_path, served):
    ptr = point(tmp_path, B, None, protocol=3)
    r = reloader(served, ptr, lambda: pytest.fail("built a v3 head"))
    assert await r.run_once() == "refused"
    assert "switched by hand" in r.problems()[0]
    ptr = point(tmp_path, C, M2, protocol=4, record=False)
    r._build = lambda: router(C, M2, protocol=4, lam=9.0)
    assert await r.run_once() == "applied" and served.identity["protocol"] == 4


async def test_a_v5_head_without_its_landing_record_is_refused(tmp_path, served):
    ptr = point(tmp_path, B, M2, record=False)
    r = reloader(served, ptr, lambda: pytest.fail("built without a record"))
    assert await r.run_once() == "failed"
    assert "no landing record" in r.problems()[0]


async def test_the_pointer_moving_while_loading_is_tried_again(tmp_path, served):
    ptr = point(tmp_path, B, M2)
    r = reloader(served, ptr, lambda: router(C, M2))  # fugal-core read a newer pointer
    assert await r.run_once() == "unchanged"
    assert r.failed == {} and served.identity["head_sha256"] == A


async def test_a_malformed_pointer_is_reported_and_nothing_changes(tmp_path, served):
    p = tmp_path / "current.json"
    r = reloader(served, str(p), lambda: pytest.fail("built"))
    for bad in (
        "{not json",
        json.dumps({"version": 2}),
        json.dumps({"version": 1, "head_sha256": B, "head": "x.npz", "protocol": 5}),
        json.dumps({"version": 1, "head_sha256": B, "head": B + ".npz", "protocol": 9}),
        json.dumps({"version": 1, "head_sha256": B, "head": B + ".npz", "protocol": 5}),
        json.dumps(
            {
                "version": 1,
                "head_sha256": B,
                "head": B + ".npz",
                "protocol": 5,
                "menu_hash": M2,
                "menu": f"menus/{M2}.json",
                "dir": "/somewhere/else",
            }
        ),
    ):
        p.write_text(bad)
        assert await r.run_once() == "refused"
        assert r.problems() and served.identity["head_sha256"] == A
    p.unlink()
    target = tmp_path / "real.json"
    point(tmp_path, B, M2)
    os.replace(tmp_path / "current.json", target)
    p.symlink_to(target)
    assert await r.run_once() == "refused" and "symlink" in r.problems()[0]


def test_read_pointer_and_landed_lam(tmp_path):
    point(tmp_path, B, M2, lam=7.5, dir=str(tmp_path))
    w = read_pointer(str(tmp_path / "current.json"))
    assert w.key == (B, M2, 5) and w.head_path == str(tmp_path / f"{B}.npz") and w.uid == 7
    assert landed_lam(w.head_path, B) == 7.5
    (tmp_path / f"{B}.landed.json").write_text(json.dumps({"head_sha256": A, "lam": 1}))
    with pytest.raises(Refuse, match="does not name this head"):
        landed_lam(w.head_path, B)
    (tmp_path / f"{B}.landed.json").write_text(json.dumps({"head_sha256": B, "lam": 0}))
    with pytest.raises(Refuse, match="no lam"):
        landed_lam(w.head_path, B)
    assert read_pointer(str(tmp_path / "absent.json")) is None


def test_a_picker_that_cannot_swap_is_refused():
    with pytest.raises(ValueError):
        HeadReloader(SimpleNamespace(identity={}), "/x")


# --------------------------------------------------------------------------- the last good head


async def test_an_applied_head_becomes_the_last_good_head(tmp_path, served):
    from fugal_gateway.head_reload import last_good_path, served_path

    new = router(B, M2)
    ptr = point(tmp_path, B, M2)
    r = reloader(served, ptr, lambda: new)
    assert await r.run_once() == "applied"
    assert json.loads(open(last_good_path(ptr)).read())["head_sha256"] == B
    doc = json.loads(open(served_path(ptr)).read())
    assert doc["head_sha256"] == B and doc["protocol"] == 5 and doc["from"] == "pointer"
    assert doc["epoch"] == "e00001234"


def test_remember_served_keeps_only_a_pointer_that_names_the_served_head(tmp_path):
    from fugal_gateway.head_reload import last_good_path, remember_served, served_path

    ptr = point(tmp_path, B, M2)
    assert not remember_served(ptr, router(A, M1).identity)  # serving another head
    assert not os.path.exists(last_good_path(ptr))
    assert json.loads(open(served_path(ptr)).read())["from"] == "other"
    assert remember_served(ptr, router(B, M2).identity)
    assert open(last_good_path(ptr), "rb").read() == open(ptr, "rb").read()
    # No pointer yet (the shipped head): only served.json.
    assert not remember_served(str(tmp_path / "none" / "current.json"), {})


def test_a_broken_head_at_restart_falls_back_to_the_last_good_head(tmp_path):
    from fugal_gateway.head_reload import last_good_path, start_router

    ptr = point(tmp_path, A, M1)
    open(last_good_path(ptr), "wb").write(open(ptr, "rb").read())  # A was good
    point(tmp_path, B, M2)  # the follower then landed B, which does not load
    good = router(A, M1)
    tried = []

    def build(path):
        tried.append(path)
        if path == ptr:
            raise SystemExit("head pointer names bbbb..., and it holds other bytes")
        return good

    started = start_router(ptr, build=build)
    assert tried == [ptr, last_good_path(ptr)]
    assert started.fugal is good and started.served_from == "last-good"
    assert (B, M2, 5) in started.failed and "SystemExit" in started.failed[(B, M2, 5)]
    assert "last good head" in started.problem


async def test_the_reload_does_not_load_again_a_head_that_failed_at_start(tmp_path):
    from fugal_gateway.head_reload import StartedRouter

    ptr = point(tmp_path, B, M2)
    picker = wrap(router(A, M1))
    r = reloader(picker, ptr, lambda: pytest.fail("loaded the failed head again"))
    started = StartedRouter(picker._fugal, "last-good", {(B, M2, 5): "did not load"}, "fell back")
    r.failed.update(started.failed)
    r.start_problem = started.problem
    assert await r.run_once() == "skipped"
    assert any("fell back" in p for p in r.problems())


def test_with_no_last_good_head_the_shipped_head_serves_and_only_nothing_stops(tmp_path):
    from fugal_gateway.head_reload import SHIPPED, start_router

    ptr = point(tmp_path, B, M2)
    shipped = router(C, None, protocol=4)

    def build(path):
        if path is not None:
            raise RuntimeError("broken")
        return shipped

    started = start_router(ptr, build=build)
    assert started.fugal is shipped and started.served_from == SHIPPED

    def nothing(path):
        raise RuntimeError("broken")

    with pytest.raises(RuntimeError, match="no head loads"):
        start_router(ptr, build=nothing)


def test_build_at_sets_the_pointer_for_one_load_only(monkeypatch):
    import sys
    import types

    from fugal_gateway.head_reload import build_at

    seen = []
    core = types.ModuleType("fugal.router")
    core.HEAD_POINTER = "/heads/current.json"

    class Fugal:
        def __init__(self):
            seen.append(core.HEAD_POINTER)

    core.Fugal = Fugal
    pkg = types.ModuleType("fugal")
    pkg.router = core
    monkeypatch.setitem(sys.modules, "fugal", pkg)
    monkeypatch.setitem(sys.modules, "fugal.router", core)
    build_at("/heads/last-good.json")
    build_at(None)
    assert seen == ["/heads/last-good.json", None]
    assert core.HEAD_POINTER == "/heads/current.json"


def test_a_fresh_start_serves_the_seed_until_the_follower_lands_a_head(tmp_path):
    from fugal_gateway.head_reload import SEED, start_router

    ptr = str(tmp_path / "heads" / "current.json")  # the follower has landed nothing
    os.makedirs(os.path.dirname(ptr))
    (tmp_path / "seed").mkdir()
    seed = point(tmp_path / "seed", A, M1)
    seeded = router(A, M1)
    tried = []

    def build(path):
        tried.append(path)
        if path == seed:
            return seeded
        raise AssertionError("only the seed should load")

    started = start_router(ptr, build=build, seed_pointer=seed)
    assert tried == [seed]
    assert started.fugal is seeded and started.served_from == SEED
    assert started.problem is None  # expected on a fresh TD, not a problem


def test_a_broken_follower_head_falls_back_to_the_seed_before_the_shipped_head(tmp_path):
    from fugal_gateway.head_reload import SEED, start_router

    ptr = point(tmp_path, B, M2)
    (tmp_path / "seed").mkdir()
    seed = point(tmp_path / "seed", A, M1)
    seeded = router(A, M1)

    def build(path):
        if path == seed:
            return seeded
        raise RuntimeError("broken")

    started = start_router(ptr, build=build, seed_pointer=seed)
    assert started.served_from == SEED and "seed head" in started.problem
    assert (B, M2, 5) in started.failed


async def test_the_follower_landing_the_served_head_keeps_it_as_last_good(tmp_path):
    from fugal_gateway.head_reload import last_good_path

    ptr = point(tmp_path, A, M1)
    picker = wrap(router(A, M1))
    r = reloader(picker, ptr, lambda: pytest.fail("no reload of the head already served"))
    assert await r.run_once() == "unchanged"
    assert os.path.isfile(last_good_path(ptr))
