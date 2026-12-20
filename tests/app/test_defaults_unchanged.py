"""With every credit feature off (the default, and production today), the gateway's
answers, plans, journal rows, balances, price feed and request log lines are exactly those
of the build before the tokenomics v8 serving code (``BASE``, ``main`` before the miners-only
rails). The same scenario (``compat/defaults_scenario.py``) runs once with that build's
``fugal_gateway`` (``git archive`` into a temporary directory, first on the path) and once
with this one; the two outputs must be identical. Skipped when the commit is not in the
local repository (a shallow CI checkout)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tarfile

import pytest

BASE = "f2a84db"  # main before tokenomics v8 (the parent of the miners-only rails)
ROOT = pathlib.Path(__file__).resolve().parents[2]
SCENARIO = pathlib.Path(__file__).resolve().parent / "compat" / "defaults_scenario.py"


def _base_tree(tmp_path: pathlib.Path) -> pathlib.Path:
    ok = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{BASE}^{{commit}}"], capture_output=True
    )
    if ok.returncode != 0:
        pytest.skip(f"commit {BASE} is not in this checkout (shallow clone)")
    dest = tmp_path / "base"
    dest.mkdir()
    archive = tmp_path / "base.tar"
    subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "archive",
            "--format=tar",
            "-o",
            str(archive),
            BASE,
            "fugal_gateway",
        ],
        check=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")
    return dest


def _run(code_root: pathlib.Path, scratch: pathlib.Path) -> dict:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(code_root), str(ROOT)])}
    done = subprocess.run(
        [sys.executable, "-I", "-c", _BOOT, str(code_root), str(ROOT), str(SCENARIO), str(scratch)],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


# ``-I`` keeps the script's own directory and the user's site off the path; the code tree
# goes first, then the repository (for ``tests``), then the venv's packages.
_BOOT = (
    "import runpy, sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; "
    "sys.argv = [sys.argv[3], sys.argv[4]]; runpy.run_path(sys.argv[0], run_name='__main__')"
)


def test_with_every_credit_feature_off_this_build_answers_as_the_base_did(tmp_path):
    base = _run(_base_tree(tmp_path), tmp_path / "s-base")
    now = _run(ROOT, tmp_path / "s-now")
    assert str(tmp_path / "base") in base["module"]
    assert base["module"] != now["module"]
    a, b = now["result"], base["result"]
    for part in ("responses", "planned", "rows", "balances", "log_fields", "log_values"):
        assert json.dumps(a[part], sort_keys=True) == json.dumps(b[part], sort_keys=True), part
    # The scenario did exercise a miner route and the paid tiers.
    assert any(any(rid.startswith("miner:") for rid in p[1]) for p in a["planned"])
    assert [r[0] for r in a["responses"]].count(402) >= 1
