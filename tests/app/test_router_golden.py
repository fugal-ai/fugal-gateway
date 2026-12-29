"""The router's pinned request is byte-for-byte ``main``'s (final review of PR #13).

For each request in ``router_golden.py`` (both endpoints; tools, every kind of
``tool_choice``, system prompts, sampling parameters, stop sequences,
reasoning, streaming) the status and every body sent upstream must equal the golden file
recorded from ``main`` at dd1e52d. Any change to those bytes fails here; a change that is
meant must re-record the file (``router_golden.py`` says how) and be reviewed as a change
to the measured product.

The second test re-derives the golden file from dd1e52d itself (``git archive``, run in a
subprocess with that tree first on the path), so the file cannot drift from ``main``. It
is skipped when the commit is not in the checkout (a shallow clone)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tarfile

import pytest

from .router_golden import capture

MAIN = "dd1e52d"
ROOT = pathlib.Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "outbound" / f"router_golden_main_{MAIN}.json"


def _golden() -> dict:
    return json.loads(GOLDEN.read_text())


def _without_pick_limit(captured: dict) -> dict:
    """The capture with the one meant change since main taken out (owner decision
    2026-12-29): a pinned call to OpenRouter also carries the pick's bill cap as
    ``provider.max_price``, added last inside ``provider``. Asserted present on every call,
    then removed, so every other byte is still held to main's."""
    out = json.loads(json.dumps(captured))
    for case in out.values():
        for sent in case.get("sent", []):
            if "openrouter.ai" not in sent.get("url", ""):
                continue
            body = json.loads(sent["body"])
            limit = body["provider"].pop("max_price")
            assert set(limit) == {"prompt", "completion"}, limit
            sent["body"] = json.dumps(body)
    return out


async def test_the_router_sends_mains_bytes(tmp_path):
    got = _without_pick_limit(await capture(tmp_path))
    want = _golden()
    assert sorted(got) == sorted(want)
    differ = [k for k in want if got[k] != want[k]]
    assert not differ, f"router request bytes changed from main {MAIN}: {differ}"


def test_the_golden_file_is_mains(tmp_path):
    ok = subprocess.run(
        ["git", "-C", str(ROOT), "cat-file", "-e", f"{MAIN}^{{commit}}"], capture_output=True
    )
    if ok.returncode != 0:
        pytest.skip(f"commit {MAIN} is not in this checkout (shallow clone)")
    tree = tmp_path / "main"
    tree.mkdir()
    archive = tmp_path / "main.tar"
    subprocess.run(
        ["git", "-C", str(ROOT), "archive", "--format=tar", "-o", str(archive), MAIN]
        + ["fugal_gateway", "tests"],
        check=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(tree, filter="data")
    (tree / "tests" / "app" / "router_golden.py").write_text(
        (ROOT / "tests" / "app" / "router_golden.py").read_text()
    )
    out = tmp_path / "golden.json"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from tests.app.router_golden import main; main(sys.argv[2])"
    )
    run = subprocess.run(
        [sys.executable, "-c", code, str(tree), str(out)],
        cwd=tree,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    assert f"fugal_gateway from {tree / 'fugal_gateway'}" in run.stderr
    assert json.loads(out.read_text()) == _golden()
