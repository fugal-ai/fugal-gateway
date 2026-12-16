#!/usr/bin/env python3
"""Fetch the pinned router backbones into a directory, checking every byte.

    python3 -I fetch_backbones.py --pins pins.json --out /backbones
    python3 -I fetch_backbones.py --pins pins.json --out DIR --from ~/.cache/huggingface/hub

Runs inside the image build (deploy/tdx/Dockerfile, stage `backbones`), so the weights are
in the image and therefore in the measurement: boot does not depend on Hugging Face, and a
reader's story is "the weights are in the image". It can also run on a workstation.

Every file of every backbone in pins.json is downloaded from
``https://huggingface.co/<model>/resolve/<revision>/<file>`` (or copied from a local
Hugging Face cache with ``--from``) and must match the sha256 in pins.json, or the script
exits non-zero and writes nothing in place. Files land as ``<out>/<dir>/<file>``, mode 0444,
directories 0555, so the bytes AND the modes are the same on every machine.

Standard library only (the build stage has nothing else).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path

HF = "https://huggingface.co"
CHUNK = 1 << 20
TRIES = 4


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _download(url: str, dest: Path) -> None:
    last: Exception | None = None
    for attempt in range(TRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fugal-gateway-build"})
            with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
                shutil.copyfileobj(resp, out, CHUNK)
            return
        except OSError as e:  # URLError and timeouts are OSError
            last = e
            time.sleep(2**attempt)
    raise SystemExit(f"download failed after {TRIES} tries: {url}: {last}")


def _from_cache(cache: Path, model: str, revision: str, name: str) -> Path | None:
    snap = cache / f"models--{model.replace('/', '--')}" / "snapshots" / revision / name
    return snap if snap.is_file() else None


def fetch(pins: dict, out: Path, cache: Path | None = None) -> list[str]:
    """Fetch every pinned backbone into ``out``; returns the directories written."""
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for bb in pins["backbones"]:
        final = out / bb["dir"]
        if final.exists():
            raise SystemExit(f"{final} exists; fetch into an empty directory")
        tmp = out / f".{bb['dir']}.partial"
        if tmp.exists():
            shutil.rmtree(tmp)
        tmp.mkdir()
        for name, expected in sorted(bb["files"].items()):
            if "/" in name or name.startswith("."):
                raise SystemExit(f"{bb['id']}: bad file name in pins: {name!r}")
            dest = tmp / name
            local = _from_cache(cache, bb["model"], bb["revision"], name) if cache else None
            if local is not None:
                shutil.copyfile(local, dest)
            else:
                _download(f"{HF}/{bb['model']}/resolve/{bb['revision']}/{name}", dest)
            got = _sha256(dest)
            if got != expected:
                raise SystemExit(
                    f"{bb['id']} {name}: sha256 {got} is not the pinned {expected}; nothing "
                    "was written in place"
                )
            os.chmod(dest, 0o444)
            print(f"{bb['id']} {name} ok", flush=True)
        os.chmod(tmp, 0o555)
        tmp.rename(final)
        written.append(str(final))
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pins", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--from", dest="cache", type=Path, help="a local Hugging Face hub cache")
    args = ap.parse_args(argv)
    pins = json.loads(args.pins.read_text(encoding="utf-8"))
    for d in fetch(pins, args.out, args.cache):
        print(f"wrote {d}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
