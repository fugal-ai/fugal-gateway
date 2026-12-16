#!/usr/bin/env python3
"""The sealed gateway's dstack app-compose.json: render it, freeze it, check it.

    python3 deploy/tdx/app_compose.py check                       # the compose as it stands
    python3 deploy/tdx/app_compose.py freeze --tag gateway-tdx-v2026.12.20
    python3 deploy/tdx/app_compose.py verify FILE [--against FROZEN]
    python3 deploy/tdx/app_compose.py hash FILE

The compose hash in the TD's event log (RTMR3) is sha256 of app-compose.json's raw bytes.
dstack-cloud's `prepare` writes that file with ``json.dump(obj, indent=2)``, the fields in
a fixed order, the compose and prelaunch script embedded as strings. ``render`` writes the
same bytes from this repository alone (checked against fugal-subnet's frozen relay compose,
whose hash 95f8572b... it reproduces), so a reader gets the compose hash from git without
the dstack tool, and the release script can refuse a TD whose `prepare` output differs.

``freeze`` writes deploy/tdx/app-compose.frozen-<tag>.json from docker-compose.yaml and
prelaunch.sh, after ``check``: images pinned by digest and not the placeholder, no value
left in <angle brackets>, the attestation bound to the name the TLS front serves, no
variable interpolation, no env_file, no mock flags. A frozen file is never edited; the
next release writes a new one.

Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPOSE = HERE / "docker-compose.yaml"
PRELAUNCH = HERE / "prelaunch.sh"
NAME = "fugal-gateway"

# The application settings, in the order dstack-cloud writes them (design §3: as for the
# relay). The compose text and prelaunch script are filled in by render().
SETTINGS: dict[str, object] = {
    "manifest_version": 2,
    "name": NAME,
    "runner": "docker-compose",
    "docker_compose_file": None,
    "gateway_enabled": False,
    "public_logs": False,
    "public_sysinfo": False,
    "public_tcbinfo": False,
    "key_provider_id": "",
    "allowed_envs": [],
    "no_instance_id": False,
    "secure_time": False,
    "key_provider": "tpm",
    "storage_fs": "ext4",
    "pre_launch_script": None,
}

PLACEHOLDER = "0" * 64
IMAGE_LINE = re.compile(r"^\s*image:\s*(\S+)\s*$", re.MULTILINE)
PINNED = re.compile(r"^[a-z0-9.\-/]+@sha256:([0-9a-f]{64})$")
# A release (gateway-tdx-v2026.12.20) or a test release on a test name
# (gateway-tdx-test-2026.12.15); either may carry one letter for a second one that day.
TAG = re.compile(r"^gateway-tdx-(v|test-)\d{4}\.\d{2}\.\d{2}[a-z]?$")


def render(compose_text: str, prelaunch_text: str) -> bytes:
    obj = dict(SETTINGS)
    obj["docker_compose_file"] = compose_text
    obj["pre_launch_script"] = prelaunch_text
    return json.dumps(obj, indent=2).encode("utf-8")


def compose_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def check_compose(text: str, allow_placeholder: bool = False) -> list[str]:
    """Problems with a compose text, as sentences; empty when it may be frozen."""
    problems = []
    images = IMAGE_LINE.findall(text)
    if not images:
        problems.append("no image: line")
    for image in images:
        m = PINNED.match(image)
        if not m:
            problems.append(f"image not pinned by digest: {image}")
        elif m.group(1) == PLACEHOLDER and not allow_placeholder:
            problems.append(f"image digest is the placeholder: {image}")
    if "$" in text:
        problems.append(
            "a '$' in the compose: dstack has no .env, so interpolation is not measured"
        )
    if re.search(r"^\s*env_file\s*:", text, re.MULTILINE):
        problems.append("env_file is not allowed (allowed_envs is empty)")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    if "--mock" in code:
        problems.append("a --mock flag in the compose")
    if re.search(r"^\s*privileged\s*:\s*true", text, re.MULTILINE):
        problems.append("a privileged container")
    if "docker.sock" in text:
        problems.append("the Docker socket is mounted")
    for value in re.findall(r"<[^<>\n]+>", code):
        if not allow_placeholder:
            problems.append(f"a value is still a placeholder: {value}")
    tls_name = re.search(r"FUGAL_TLS_NAME[=:]\s*(\S+)", code)
    bound = re.search(r"FUGAL_ATTEST_PUBLIC_HOST[=:]\s*(\S+)", code)
    if tls_name and bound and tls_name.group(1) != bound.group(1):
        problems.append(
            "FUGAL_ATTEST_PUBLIC_HOST differs from FUGAL_TLS_NAME: the attestation would bind "
            "a key for another name than the one the TLS front serves"
        )
    return problems


def check_app_compose(raw: bytes, allow_placeholder: bool = False) -> list[str]:
    """Problems with an app-compose.json's bytes; empty when they are a release's."""
    try:
        obj = json.loads(raw)
    except ValueError as e:
        return [f"not JSON: {e}"]
    problems = []
    if list(obj) != list(SETTINGS):
        problems.append(f"fields or their order differ from dstack-cloud's: {list(obj)}")
    for key, want in SETTINGS.items():
        if want is not None and obj.get(key) != want:
            problems.append(f"{key} is {obj.get(key)!r}, must be {want!r}")
    compose = obj.get("docker_compose_file")
    prelaunch = obj.get("pre_launch_script")
    if not isinstance(compose, str) or not isinstance(prelaunch, str):
        return problems + ["docker_compose_file or pre_launch_script is not a string"]
    problems += check_compose(compose, allow_placeholder)
    if json.dumps(obj, indent=2).encode("utf-8") != raw:
        problems.append("bytes are not json.dumps(indent=2) of their own fields (re-serialised?)")
    return problems


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def cmd_check(args: argparse.Namespace) -> int:
    problems = check_compose(_read(COMPOSE), allow_placeholder=args.allow_placeholder)
    raw = render(_read(COMPOSE), _read(PRELAUNCH))
    for p in problems:
        print(f"PROBLEM: {p}")
    print(f"compose hash if frozen now: {compose_hash(raw)}")
    return 1 if problems else 0


def cmd_freeze(args: argparse.Namespace) -> int:
    if not TAG.match(args.tag):
        print(
            "tag must look like gateway-tdx-v2026.12.20 or gateway-tdx-test-2026.12.15 "
            f"(or ...20b): {args.tag}"
        )
        return 2
    out = HERE / f"app-compose.frozen-{args.tag}.json"
    if out.exists():
        print(f"{out.name} exists: a frozen compose is never rewritten")
        return 1
    raw = render(_read(COMPOSE), _read(PRELAUNCH))
    problems = check_app_compose(raw)
    for p in problems:
        print(f"PROBLEM: {p}")
    if problems:
        return 1
    out.write_bytes(raw)
    print(f"wrote {out.name}")
    print(f"compose_hash={compose_hash(raw)}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    raw = Path(args.file).read_bytes()
    problems = check_app_compose(raw, allow_placeholder=args.allow_placeholder)
    if args.against and Path(args.against).read_bytes() != raw:
        problems.append(f"bytes differ from {args.against}")
    for p in problems:
        print(f"PROBLEM: {p}")
    print(f"compose_hash={compose_hash(raw)}")
    return 1 if problems else 0


def cmd_hash(args: argparse.Namespace) -> int:
    print(compose_hash(Path(args.file).read_bytes()))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="check docker-compose.yaml; print the hash it would have")
    p.add_argument("--allow-placeholder", action="store_true")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("freeze", help="write app-compose.frozen-<tag>.json")
    p.add_argument("--tag", required=True)
    p.set_defaults(func=cmd_freeze)
    p = sub.add_parser("verify", help="check an app-compose.json (e.g. dstack-cloud's output)")
    p.add_argument("file")
    p.add_argument("--against", help="a frozen file the bytes must equal")
    p.add_argument("--allow-placeholder", action="store_true")
    p.set_defaults(func=cmd_verify)
    p = sub.add_parser("hash", help="print sha256 of a file's raw bytes")
    p.add_argument("file")
    p.set_defaults(func=cmd_hash)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
