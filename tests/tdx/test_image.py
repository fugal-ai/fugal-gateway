"""The sealed gateway image (deploy/tdx/, build step 3): its pins and generated files stay
what the generators write, and the Dockerfiles keep the rules that make the build
reproducible. Nothing here builds an image or reaches a network."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TDX = ROOT / "deploy" / "tdx"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"tdx_{name}", TDX / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


lock_requirements = _load("lock_requirements")
subnet_closure = _load("subnet_closure")
fetch_backbones = _load("fetch_backbones")

PINS = json.loads((TDX / "pins.json").read_text(encoding="utf-8"))


# --- requirements.txt ---------------------------------------------------------------------


def test_requirements_is_what_the_lock_gives():
    assert (TDX / "requirements.txt").read_text(encoding="utf-8") == lock_requirements.render()


def _requirements() -> dict[str, tuple[str, str]]:
    lines = (TDX / "requirements.txt").read_text(encoding="utf-8").splitlines()
    out: dict[str, tuple[str, str]] = {}
    for line, nxt in zip(lines, lines[1:], strict=False):
        m = re.match(r"^([a-z0-9-]+) @ (https://\S+) \\$", line)
        if m:
            h = re.match(r"^    --hash=sha256:([0-9a-f]{64})$", nxt)
            assert h, f"{m.group(1)} has no sha256 on the next line"
            assert m.group(1) not in out
            out[m.group(1)] = (m.group(2), h.group(1))
    return out


def test_every_package_is_one_amd64_wheel_by_url_and_hash():
    reqs = _requirements()
    body = [
        ln
        for ln in (TDX / "requirements.txt").read_text().splitlines()
        if ln and not ln.startswith("#")
    ]
    assert len(body) == 2 * len(reqs), "every line is a URL line or its hash line"
    for name, (url, _sha) in reqs.items():
        wheel = url.rsplit("/", 1)[-1]
        assert wheel.endswith(".whl"), name
        assert url.startswith(
            (
                "https://files.pythonhosted.org/",
                "https://download.pytorch.org/",
                "https://download-r2.pytorch.org/",  # where uv.lock records the CPU wheels
            )
        )
        assert "macosx" not in wheel and "win" not in wheel and "aarch64" not in wheel, wheel
        assert "musllinux" not in wheel, wheel


def test_the_router_libraries_are_the_ones_arm_serves_with():
    reqs = _requirements()
    assert re.match(
        r"^https://download(-r2)?\.pytorch\.org/whl/cpu/torch-2\.12\.1%2Bcpu-", reqs["torch"][0]
    )
    assert "cp312-cp312-manylinux" in reqs["torch"][0] and "x86_64" in reqs["torch"][0]
    assert "/transformers-5.13.0-" in reqs["transformers"][0]
    assert "/tokenizers-0.22.2-" in reqs["tokenizers"][0]
    assert "/numpy-2.5.1-" in reqs["numpy"][0]
    assert "/dcap_qvl-0.6.3-" in reqs["dcap-qvl"][0]
    # No CUDA wheels slipped in through a PyPI torch.
    assert not [n for n in reqs if n.startswith(("nvidia-", "cuda-", "triton"))]


def test_the_gateways_own_dependencies_are_all_there():
    reqs = _requirements()
    for name in ("httpx", "starlette", "uvicorn", "cryptography", "python-ulid", "uvloop"):
        assert name in reqs, name


def test_the_image_group_is_not_installed_by_uv_sync():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "default-groups" not in text, "uv sync would then install torch for the tests"


# --- subnet-files.txt ---------------------------------------------------------------------


def test_subnet_files_names_the_attestation_code_and_nothing_of_the_validator():
    lines = (TDX / "subnet-files.txt").read_text(encoding="utf-8").splitlines()
    files = [ln for ln in lines if ln and not ln.startswith("#")]
    assert lines[0].startswith("# Written by deploy/tdx/subnet_closure.py")
    assert files == sorted(files)
    assert all(f.startswith("fugal_subnet/") for f in files)
    for must in (
        "fugal_subnet/tee/provision.py",
        "fugal_subnet/tee/verify.py",
        "fugal_subnet/tee/attestation.py",
        "fugal_subnet/tee/dstack_client.py",
        "fugal_subnet/tee/tpm.py",
        "fugal_subnet/config.py",
        "fugal_subnet/benchmarks/slicer.py",
    ):
        assert must in files, must
    for never in ("fugal_subnet/tee/harness.py", "fugal_subnet/graders.py", "neurons/"):
        assert not any(f.startswith(never) for f in files), never


def _tree(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_closure_follows_module_imports_and_only_allowed_lazy_ones(tmp_path, monkeypatch):
    _tree(
        tmp_path,
        {
            "fugal_subnet/__init__.py": "",
            "fugal_subnet/config.py": "import os\n",
            "fugal_subnet/scale.py": "",
            "fugal_subnet/heavy.py": "import bittensor\n",
            "fugal_subnet/tee/__init__.py": "",
            "fugal_subnet/tee/tpm.py": "",
            "fugal_subnet/tee/verify.py": (
                "from fugal_subnet.config import X\n"
                "def f():\n    from fugal_subnet import scale\n"
                "    from fugal_subnet.tee import tpm\n"
                "def g():\n    from fugal_subnet import heavy\n"
            ),
            "fugal_subnet/tee/roots/google_ek_ak_intermediate_us-central1.der": "x",
            "fugal_subnet/tee/roots/google_ek_ak_root.der": "x",
        },
    )
    files, lazy = subnet_closure.closure(tmp_path, {"fugal_subnet.tee.verify"})
    assert "fugal_subnet/config.py" in files  # module level
    assert "fugal_subnet/scale.py" in files and "fugal_subnet/tee/tpm.py" in files  # allowed
    assert "fugal_subnet/heavy.py" not in files  # lazy, not allowed
    assert lazy == ["fugal_subnet.heavy (from fugal_subnet.tee.verify)"]
    assert "fugal_subnet/__init__.py" in files and "fugal_subnet/tee/__init__.py" in files


def test_the_gateway_imports_of_the_subnet_are_roots():
    roots = subnet_closure.gateway_roots()
    for module in ("fugal_subnet.tee.provision", "fugal_subnet.tee.verify", "fugal_subnet.config"):
        assert module in roots


# --- pins.json ----------------------------------------------------------------------------


def test_pins_are_exact():
    assert HEX40.match(PINS["fugal_core"]["commit"])
    assert HEX40.match(PINS["fugal_subnet"]["commit"])
    assert re.match(r"^moby/buildkit:v[\d.]+@sha256:[0-9a-f]{64}$", PINS["buildkit"])
    ids = [b["id"] for b in PINS["backbones"]]
    # v1 (stock Qwen3-0.6B: the 0.6B fallback head) and the launch router's Qwen3.5-0.8B
    # (2026.12.17a); the v2 LoRA backbone left with the follower.
    assert ids == ["v1", "launch-q35"]
    for bb in PINS["backbones"]:
        assert HEX40.match(bb["revision"])
        assert bb["dir"] == f"{bb['model'].split('/')[-1]}@{bb['revision']}"
        assert all(HEX64.match(h) for h in bb["files"].values())
    assert sorted(PINS["backbones"][0]["files"]) == sorted(
        [
            "config.json",
            "model.safetensors",
            "tokenizer.json",
            "tokenizer_config.json",
            "merges.txt",
            "vocab.json",
        ]
    )
    launch = PINS["backbones"][1]
    assert (launch["model"], launch["revision"]) == (
        "Qwen/Qwen3.5-0.8B",
        "2fc06364715b967f1860aea9cf38778875588b17",
    )
    assert "model.safetensors-00001-of-00001.safetensors" in launch["files"]


def test_backbone_v1_is_fugal_cores_contract():
    # fugal-core fugal/success_contract.py REVISION and BACKBONE_FILES (2026-12-14).
    v1 = PINS["backbones"][0]
    assert (v1["model"], v1["revision"]) == (
        "Qwen/Qwen3-0.6B",
        "c1899de289a04d12100db370d81485cdf75e47ca",
    )
    assert v1["files"]["model.safetensors"].startswith("f47f71177f32bcd1")


def test_the_image_points_the_router_at_the_baked_backbones():
    text = (TDX / "Dockerfile").read_text(encoding="utf-8")
    v1, launch = PINS["backbones"]
    assert f"FUGAL_MODEL=/opt/backbones/{v1['dir']}" in text
    assert "FUGAL_MODEL_V2" not in text
    compose = (TDX / "docker-compose.yaml").read_text(encoding="utf-8")
    assert f"FUGAL_MODEL: /opt/backbones/{launch['dir']}" in compose


# --- Dockerfiles --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.tls"])
def test_dockerfiles_pin_everything_by_digest(name):
    text = (TDX / name).read_text(encoding="utf-8")
    assert re.match(r"^# syntax=docker/dockerfile:[\d.]+@sha256:[0-9a-f]{64}\n", text)
    for line in text.splitlines():
        if line.startswith("FROM "):
            ref = line.split()[1]
            assert ref.startswith("${BASE}") or re.search(r"@sha256:[0-9a-f]{64}$", ref), line
        if line.startswith("ARG BASE="):
            assert re.search(r"@sha256:[0-9a-f]{64}$", line), line
    for banned in (
        "apt-get",
        "apk add",
        "useradd",
        "groupadd",
        "RUN pip",
        "-m pip",
        "curl ",
        "wget ",
    ):
        assert banned not in text, banned
    assert "ADD " not in text, "ADD fetches with mtimes and modes of its own; COPY or a script"


def test_the_gateway_image_runs_as_a_number_and_installs_by_hash():
    text = (TDX / "Dockerfile").read_text(encoding="utf-8")
    assert "USER 10001:10001" in text
    assert "--require-hashes --no-deps" in text
    assert "UV_NO_CACHE=1" in text and "UV_COMPILE_BYTECODE=0" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text


def test_every_copy_source_is_in_the_staged_context():
    # stage.sh puts this repo under gateway/; the sources must exist here.
    for name in ("Dockerfile", "Dockerfile.tls"):
        for line in (TDX / name).read_text(encoding="utf-8").splitlines():
            if not line.startswith("COPY ") or "--from=" in line:
                continue
            parts = [p for p in line.split()[1:] if not p.startswith("--")]
            for src in parts[:-1]:
                if src.startswith("gateway/"):
                    assert (ROOT / src.removeprefix("gateway/")).exists(), src
                else:
                    assert src in ("core", "subnet", "data"), src


def test_stage_exports_what_the_dockerfile_reads():
    text = (TDX / "stage.sh").read_text(encoding="utf-8")
    assert 'archive --format=tar "$full" fugal_gateway NOTICE deploy/tdx' in text
    for name in ("catalog", "suppliers", "saygm-attestation"):
        assert f"deploy/{name}.production.json" in text
    # Every deploy/ file the Dockerfile copies is exported (a missing one fails the build
    # with "not found" in CI, as the miner files did on PR #41's first run).
    import re as _re

    docker = (TDX / "Dockerfile").read_text(encoding="utf-8")
    copied = set(_re.findall(r"gateway/(deploy/[A-Za-z0-9_.-]+)", docker))
    assert copied, "the Dockerfile copies no deploy/ file"
    for path in copied:
        assert path in text, path
    assert "core.autocrlf=false" in text


# --- fetch_backbones.py -------------------------------------------------------------------


def _fake_pins(files: dict[str, bytes]) -> dict:
    return {
        "backbones": [
            {
                "id": "v1",
                "model": "Org/Model",
                "revision": "a" * 40,
                "dir": "Model@" + "a" * 40,
                "files": {n: hashlib.sha256(b).hexdigest() for n, b in files.items()},
            }
        ]
    }


def _fake_cache(root: Path, files: dict[str, bytes]) -> Path:
    snap = root / "models--Org--Model" / "snapshots" / ("a" * 40)
    snap.mkdir(parents=True)
    for name, data in files.items():
        (snap / name).write_bytes(data)
    return root


def test_fetch_checks_every_byte_and_fixes_modes(tmp_path):
    files = {"config.json": b"{}", "model.safetensors": b"weights"}
    cache = _fake_cache(tmp_path / "cache", files)
    out = tmp_path / "out"
    fetch_backbones.fetch(_fake_pins(files), out, cache)
    final = out / ("Model@" + "a" * 40)
    assert (final / "model.safetensors").read_bytes() == b"weights"
    assert stat.S_IMODE(os.stat(final / "config.json").st_mode) == 0o444
    assert stat.S_IMODE(os.stat(final).st_mode) == 0o555


def test_fetch_refuses_a_wrong_byte_and_writes_nothing_in_place(tmp_path):
    files = {"config.json": b"{}"}
    pins = _fake_pins(files)
    cache = _fake_cache(tmp_path / "cache", {"config.json": b"{ }"})
    with pytest.raises(SystemExit, match="is not the pinned"):
        fetch_backbones.fetch(pins, tmp_path / "out", cache)
    assert not (tmp_path / "out" / ("Model@" + "a" * 40)).exists()


def test_fetch_refuses_a_path_in_a_file_name(tmp_path):
    pins = _fake_pins({"../x": b""})
    with pytest.raises(SystemExit, match="bad file name"):
        fetch_backbones.fetch(pins, tmp_path / "out", tmp_path)
