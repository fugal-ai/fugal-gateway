#!/usr/bin/env python3
"""Which fugal-subnet files go into the sealed gateway image (deploy/tdx/subnet-files.txt).

    python deploy/tdx/subnet_closure.py --subnet <fugal-subnet checkout>            # check
    python deploy/tdx/subnet_closure.py --subnet <fugal-subnet checkout> --write    # rewrite

Every byte in the image is measured surface, so the image carries the fugal_subnet modules
the gateway can import, not the whole package (the validator, the miner and the benchmark
pools stay out). The list is not chosen by hand:

1. The roots are every ``fugal_subnet`` module this repository's own code imports
   (``fugal_gateway/**/*.py``, read with ``ast``), plus EXTRA_ROOTS below.
2. The closure follows every module-level import of a ``fugal_subnet`` module (what
   ``import`` itself executes). The subnet also imports a lot lazily, inside functions,
   and following all of that pulls in the whole validator. A lazy import is followed only
   when its target is in FOLLOW_LAZY (the attestation paths the gateway calls:
   ``verify.unwrap_attestation`` needs ``scale`` and ``tee.tpm``, ``provision`` needs
   ``tee.v4_options``). Every lazy import left out is written into subnet-files.txt as a
   comment, so a reviewer sees what the image cannot reach.
3. DATA lists the non-Python files those modules open by path.

Standard library only. The check fails when subnet-files.txt is not what this script
writes for the pinned subnet commit (deploy/tdx/pins.json), which is how a subnet bump
that needs a new file shows up before the image is built.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
OUT = HERE / "subnet-files.txt"

# Modules no gateway file imports yet but the sealed image needs: the guest agent client
# (quotes, for the attest service of build step 5).
EXTRA_ROOTS = ("fugal_subnet.tee.dstack_client",)

# Lazy (inside a function) imports that are followed. Everything else lazy stays out.
FOLLOW_LAZY = frozenset(
    {
        "fugal_subnet.protocol_schedule",
        "fugal_subnet.scale",
        "fugal_subnet.tee.tpm",
        "fugal_subnet.tee.v4_options",
    }
)

# Files opened by path from the modules above (fugal_subnet/tee/tpm.py: _ROOTS_DIR).
DATA = (
    "fugal_subnet/tee/roots/google_ek_ak_intermediate_us-central1.der",
    "fugal_subnet/tee/roots/google_ek_ak_root.der",
)

HEADER = (
    "# Written by deploy/tdx/subnet_closure.py for the subnet commit in pins.json.\n"
    "# Do not edit by hand. One path per line, relative to the fugal-subnet root.\n"
)


def _names(node: ast.Import | ast.ImportFrom, package: str) -> set[str]:
    """The fugal_subnet modules (or module.symbol names) one import statement names."""
    found: set[str] = set()
    if isinstance(node, ast.Import):
        return {a.name for a in node.names if a.name.split(".")[0] == "fugal_subnet"}
    if node.level:
        base = package.split(".")
        if node.level > 1:
            base = base[: -(node.level - 1)]
        prefix = ".".join(base)
        target = f"{prefix}.{node.module}" if node.module else prefix
    else:
        target = node.module or ""
    if target.split(".")[0] != "fugal_subnet":
        return found
    found.add(target)
    # `from fugal_subnet.tee import verify` names a module, not only a symbol.
    found.update(f"{target}.{alias.name}" for alias in node.names)
    return found


def _imports(tree: ast.Module, module: str, is_package: bool) -> tuple[set[str], set[str]]:
    """(module-level imports, every import anywhere) of fugal_subnet names in ``tree``."""
    package = module if is_package else module.rpartition(".")[0]
    everywhere: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            everywhere |= _names(node, package)
    top: set[str] = set()

    def visit(stmts: list[ast.stmt]) -> None:
        for node in stmts:
            if isinstance(node, ast.Import | ast.ImportFrom):
                top.update(_names(node, package))
            elif isinstance(node, ast.If | ast.Try | ast.With):
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []))
                for handler in getattr(node, "handlers", []):
                    visit(handler.body)

    visit(tree.body)
    return top, everywhere


def _file_for(subnet: Path, module: str) -> tuple[Path, bool] | None:
    rel = Path(*module.split("."))
    if (subnet / rel / "__init__.py").is_file():
        return rel / "__init__.py", True
    if (subnet / rel.with_suffix(".py")).is_file():
        return rel.with_suffix(".py"), False
    return None  # a symbol, not a module


def gateway_roots(repo: Path = REPO) -> set[str]:
    roots: set[str] = set(EXTRA_ROOTS)
    for path in sorted((repo / "fugal_gateway").rglob("*.py")):
        module = ".".join(path.relative_to(repo).with_suffix("").parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # Every gateway import is a root, lazy or not: the gateway imports the subnet only
        # inside functions, by design (it runs without the package in tests).
        roots |= _imports(tree, module, path.name == "__init__.py")[1]
    return roots


def closure(subnet: Path, roots: set[str]) -> tuple[list[str], list[str]]:
    """(files for the image, the lazy imports left out as "target (from module)")."""
    files: set[Path] = set()
    left_out: set[tuple[str, str]] = set()
    todo = sorted(roots)
    seen: set[str] = set()
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        # Importing a.b.c runs a/__init__.py and a/b/__init__.py first.
        parts = module.split(".")
        todo.extend(".".join(parts[:i]) for i in range(1, len(parts)))
        hit = _file_for(subnet, module)
        if hit is None:
            continue
        rel, is_package = hit
        files.add(rel)
        tree = ast.parse((subnet / rel).read_text(encoding="utf-8"), filename=str(rel))
        top, everywhere = _imports(tree, module, is_package)
        todo.extend(sorted(top))
        for name in sorted(everywhere - top):
            if name in FOLLOW_LAZY:
                todo.append(name)
            elif _file_for(subnet, name) is not None:
                left_out.add((name, module))
    for name in DATA:
        if not (subnet / name).is_file():
            raise SystemExit(f"{name}: not in the subnet checkout")
        files.add(Path(name))
    shipped = {".".join(p.with_suffix("").parts).removesuffix(".__init__") for p in files}
    lazy = sorted(f"{t} (from {m})" for t, m in left_out if t not in shipped)
    return sorted(p.as_posix() for p in files), lazy


def render(subnet: Path, repo: Path = REPO) -> str:
    files, lazy = closure(subnet, gateway_roots(repo))
    out = HEADER + "".join(f"{name}\n" for name in files)
    out += "# Lazy imports in those files that are NOT in the image (validator paths):\n"
    return out + "".join(f"#   {name}\n" for name in lazy)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--subnet", required=True, type=Path, help="a fugal-subnet checkout")
    ap.add_argument("--write", action="store_true", help="rewrite subnet-files.txt")
    args = ap.parse_args(argv)
    text = render(args.subnet.resolve())
    if args.write:
        OUT.write_text(text, encoding="utf-8")
        print(f"wrote {OUT}")
        return 0
    if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
        print(f"{OUT} is not what the subnet checkout gives; run with --write", file=sys.stderr)
        return 1
    print(f"{OUT} matches the subnet checkout")
    return 0


if __name__ == "__main__":
    sys.exit(main())
