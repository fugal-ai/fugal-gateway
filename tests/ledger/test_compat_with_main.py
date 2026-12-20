"""The previous builds open and operate a journal this build wrote, with rows in every
state, and this build reads what it wrote back. This is what makes a gateway-to-gateway
rollback work: there is no schema version bump. Checked against ``main`` at 08143a0 (before
``upstream_class``), ``main`` at e5edd11 (the gateway release) and cff67d1 (this branch
before ``purchased_ever``, 2026-12-04), and b7b439c (this branch before the prompt-caching
and usage-detail columns, 2026-12-05), and c80f1b4 (tok/1-rails-burn, before
``stake_micro``, 2026-12-19), and a841748 (tok/3-feed, before ``demand_u_ppb``, 2026-12-19).

The previous build's code is taken with ``git archive`` into a temporary directory and run
as a subprocess with that copy first on the path. Skipped when the commit is not in the
local repository (a shallow CI checkout); it runs wherever the history is present."""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import tarfile

import pytest

from fugal_gateway.contracts.types import SupplierClass
from fugal_gateway.ledger import SqliteJournal

from .helpers import amounts, make_open, miner_route

MAIN = "08143a0"
# b7b439c: before the cache columns. c80f1b4: tok/1-rails-burn, the build this branch
# (tokenomics v8 G2a, the stake_micro column) sits on: what a rollback would run.
# a841748: tok/3-feed, the build tokenomics v8 G4 (the demand_u_ppb column) sits on.
PREVIOUS = (MAIN, "e5edd11", "cff67d1", "b7b439c", "c80f1b4", "a841748")
ROOT = pathlib.Path(__file__).resolve().parents[2]


def _main_tree(tmp_path: pathlib.Path, commit: str = MAIN) -> pathlib.Path:
    ok = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
    )
    if ok.returncode != 0:
        pytest.skip(f"commit {commit} is not in this checkout (shallow clone)")
    dest = tmp_path / "main"
    dest.mkdir()
    archive = tmp_path / "main.tar"
    subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "archive",
            "--format=tar",
            "-o",
            str(archive),
            commit,
            "fugal_gateway",
        ],
        check=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")
    return dest


def _rows_in_every_state(j: SqliteJournal) -> list[str]:
    ids = []
    # open (an account that bought credit)
    r = dataclasses.replace(make_open(kind="paid"), purchased_ever=True)
    j.open(r, demand_u_ppb=123_456_789)  # admitted with the demand fee on (rule 2)
    ids.append(r.request_id)
    # usage_known (waiting for billing; an account funded only by the starter credit)
    r = dataclasses.replace(make_open(kind="paid"), purchased_ever=False)
    j.open(r)
    j.usage_known(r.request_id, *amounts("paid"))
    ids.append(r.request_id)
    # settled, a miner row with its upstream class
    r = make_open(kind="miner")
    r = dataclasses.replace(
        r,
        route=dataclasses.replace(miner_route(), upstream_class=SupplierClass.MAKER),
        purchased_ever=True,
    )
    j.open(r)
    j.usage_known(r.request_id, *amounts("miner"))
    j.begin_billing(r.request_id)
    j.settled(r.request_id, 4_000_000)
    ids.append(r.request_id)
    # abandoned
    r = make_open(kind="free")
    j.open(r)
    j.abandon(r.request_id, "test")
    ids.append(r.request_id)
    # rejected
    r = make_open(kind="paid")
    j.open(r)
    j.usage_known(r.request_id, *amounts("paid"))
    j.rejected(r.request_id, "test")
    ids.append(r.request_id)
    return ids


@pytest.mark.parametrize("commit", PREVIOUS)
def test_the_previous_build_opens_and_operates_this_builds_journal(tmp_path, commit):
    main = _main_tree(tmp_path, commit)
    path = tmp_path / "journal.sqlite"
    with SqliteJournal(path) as j:
        ids = _rows_in_every_state(j)
    env = {**os.environ, "PYTHONPATH": str(main)}
    script = ROOT / "tests" / "ledger" / "compat" / "operate_old.py"
    done = subprocess.run(
        [sys.executable, str(script), str(path), *ids],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["module"].startswith(str(main))  # really the previous build's code
    assert out["schema_version"] == 3
    assert out["existing_states"] == ["abandoned", "open", "rejected", "settled", "usage_known"]
    assert out["new_states"] == ["settled", "abandoned", "rejected"]
    assert out["assigned"] >= 1 and out["epoch_rows"] == out["assigned"]
    # And this build reads everything back: its own upstream class and purchase facts kept
    # through the old build's transitions, the old build's rows without either (NULL:
    # unknown, which counts as no purchaser).
    with SqliteJournal(path) as j:
        assert j.get(ids[2])["upstream_class"] == "maker"
        assert [j.get(rid)["purchased_ever"] for rid in ids] == [1, 0, 1, None, None]
        assert j.get(ids[2])["state"] == "settled"
        assert j.get(ids[2])["stake_micro"] == 0  # settled by this build
        assert [j.get(rid)["demand_u_ppb"] for rid in ids] == [123_456_789] + [None] * 4
        for rid in out["new_ids"]:
            assert j.get(rid)["upstream_class"] is None
            assert j.get(rid)["purchased_ever"] is None
            if commit != "a841748":  # a841748 already writes stake_micro (0 here)
                assert j.get(rid)["stake_micro"] is None  # the old build's: unknown
            assert j.get(rid)["demand_u_ppb"] is None  # opened by the old build
        j.open(dataclasses.replace(make_open(kind="paid"), purchased_ever=True))  # keeps working
