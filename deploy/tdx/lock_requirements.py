#!/usr/bin/env python3
"""Write deploy/tdx/requirements.txt (the sealed image's Python packages) from uv.lock.

    uv run python deploy/tdx/lock_requirements.py            # check, exit 1 on a difference
    uv run python deploy/tdx/lock_requirements.py --write    # rewrite the file

Nothing is chosen here. The set is the gateway's own dependencies plus the `image` group
(pyproject.toml: CPU torch, transformers, numpy, tokenizers, dcap-qvl), with every version
and hash read out of uv.lock, the file the tests install from. For each package the script
names exactly ONE wheel, by its full URL and sha256, for the image's platform: CPython 3.12,
Linux x86-64, glibc 2.36 (Debian bookworm, the base image). The image then installs with
`--require-hashes --no-deps` from those URLs: no index is asked anything, nothing is resolved
and nothing is compiled, so two builds fetch the same bytes. tests/tdx/ fails when
requirements.txt is not what this script writes.

The pattern is fugal-subnet's deploy/relay/lock_requirements.py; the difference is the
direct URLs (torch comes from download.pytorch.org, everything else from PyPI, and a URL
leaves no room for an index to answer with another file).
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote

from packaging.markers import Marker
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename

HERE = Path(__file__).resolve().parent
LOCK = HERE.parent.parent / "uv.lock"
OUT = HERE / "requirements.txt"
PROJECT = "fugal-gateway"
GROUP = "image"

TARGET = {
    "implementation_name": "cpython",
    "implementation_version": "3.12.0",
    "os_name": "posix",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "platform_release": "",
    "platform_system": "Linux",
    "platform_version": "",
    "python_full_version": "3.12.0",
    "python_version": "3.12",
    "sys_platform": "linux",
    "extra": "",
}
GLIBC_MINOR = 36  # Debian bookworm


def _platforms() -> list[str]:
    out: list[str] = []
    for minor in range(GLIBC_MINOR, 4, -1):
        out.append(f"manylinux_2_{minor}_x86_64")
        out += {17: ["manylinux2014_x86_64"], 12: ["manylinux2010_x86_64"]}.get(minor, [])
        if minor == 5:
            out.append("manylinux1_x86_64")
    return out


# Best first: the order pip and uv prefer, restricted to manylinux (never a bare linux_x86_64).
_TAGS: list[Tag] = list(cpython_tags((3, 12), ["cp312"], _platforms())) + list(
    compatible_tags((3, 12), "cp312", _platforms())
)
_RANK = {tag: i for i, tag in enumerate(_TAGS)}


def _rank(filename: str) -> int | None:
    _name, _version, _build, tags = parse_wheel_filename(filename)
    ranks = [_RANK[t] for t in tags if t in _RANK]
    return min(ranks) if ranks else None


def _applies(dep: dict) -> bool:
    return "marker" not in dep or Marker(dep["marker"]).evaluate(TARGET)


def _package(by_name: dict[str, list[dict]], dep: dict) -> dict:
    candidates = by_name[dep["name"]]
    if "version" in dep:
        candidates = [p for p in candidates if p["version"] == dep["version"]]
    if len(candidates) != 1:
        raise SystemExit(f"uv.lock: cannot tell which {dep['name']} is meant ({len(candidates)})")
    return candidates[0]


def closure(lock: dict) -> dict[str, dict]:
    """{name: package table} for the project's dependencies, the image group, and everything
    they need on the image's platform."""
    by_name: dict[str, list[dict]] = {}
    for package in lock["package"]:
        by_name.setdefault(package["name"], []).append(package)
    project = _package(by_name, {"name": PROJECT})
    todo = [d for d in project.get("dependencies", []) if _applies(d)]
    todo += [d for d in project.get("dev-dependencies", {}).get(GROUP, []) if _applies(d)]
    if not any(d["name"] == "torch" for d in todo):
        raise SystemExit(f"uv.lock: the {GROUP!r} group is missing (pyproject.toml)")
    out: dict[str, dict] = {}
    while todo:
        dep = todo.pop()
        package = _package(by_name, dep)
        for extra in dep.get("extra", []):
            todo += [
                d for d in package.get("optional-dependencies", {}).get(extra, []) if _applies(d)
            ]
        if dep["name"] in out:
            if out[dep["name"]] is not package:
                raise SystemExit(f"uv.lock: two versions of {dep['name']} apply to the image")
            continue
        out[dep["name"]] = package
        todo += [d for d in package.get("dependencies", []) if _applies(d)]
    return out


def best_wheel(package: dict) -> dict:
    ranked = []
    for wheel in package.get("wheels", []):
        rank = _rank(unquote(wheel["url"].rsplit("/", 1)[-1]))
        if rank is not None:
            ranked.append((rank, wheel["url"], wheel))
    if not ranked:
        raise SystemExit(
            f"{package['name']} {package['version']}: uv.lock has no wheel for the image's "
            "platform; the image must not build from source"
        )
    return min(ranked)[2]


def render(lock_text: str | None = None) -> str:
    lock = tomllib.loads(LOCK.read_text(encoding="utf-8") if lock_text is None else lock_text)
    lines = [
        "# Written by deploy/tdx/lock_requirements.py from uv.lock. Do not edit by hand:",
        "# change pyproject.toml / uv.lock, then run that script with --write.",
        "# One wheel per package, by URL and sha256, for CPython 3.12 on linux x86-64 (glibc",
        "# 2.36). Installed with --require-hashes --no-deps: this is the whole set.",
    ]
    for name, package in sorted(closure(lock).items()):
        wheel = best_wheel(package)
        lines.append(f"{name} @ {wheel['url']} \\")
        lines.append(f"    --hash={wheel['hash']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    text = render()
    if "--write" in sys.argv[1:]:
        OUT.write_text(text, encoding="utf-8")
        print(f"wrote {OUT}")
        return 0
    if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
        print(f"{OUT} is not what uv.lock gives; run with --write", file=sys.stderr)
        return 1
    print(f"{OUT} matches uv.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main())
