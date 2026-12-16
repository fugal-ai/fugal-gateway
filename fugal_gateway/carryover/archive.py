"""The state archive: what moves from one TD to the next, packed and unpacked.

Design: docs/SEALED_STATE_CARRYOVER.md. Paths are relative to the encrypted volume's
mount (``/var/lib/fugal`` in the compose):

=============================  =========================================================
``journal/journal.sqlite``     the request journal (serve and control share it): every
                               row, settled or not, with its epoch assignment
``miners/registry.sqlite``     the registry: invites, workers, node secrets, offers,
                               probes, suspensions, replay guard, relay attestations
``miners/finalizer/``          the finalizer's epoch records and built artifacts
``miners/*`` (other files)     terms pointer and texts, served-feedback ids, the kill
                               switch, the signed approved relay list
``ledger/``                    every published epoch ledger and the index (public, signed)
``state/live-status-days.json``  the status page's day history
``heads/HOLD``                 the operator's hold on the head follower, if set
``data/prices.json``           the last refreshed prices (control refreshes them anyway)
=============================  =========================================================

Not carried, because each TD makes its own or they are rebuilt within minutes: the TLS
account and certificate (``tls/``), the secrets (pushed by the operator to each TD), the
registry snapshot (control writes one at start), the follower's heads (re-fetched from the
chain), the live files, the SayGM and parity status files.

The two databases are copied with SQLite's online backup API into a staging directory, then
checked with ``PRAGMA integrity_check``; the processes that write them are parked first
(gate.py), so the copy is the state as a clean restart would find it. The archive is an
uncompressed tar whose FIRST member is ``MANIFEST.json`` (every other member's size and
sha256, and a summary of counts that hold no secret). Unpacking refuses links, devices,
absolute or ``..`` names, members the manifest does not list, and any hash mismatch, and
writes into a staging directory before anything is moved into place.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import tarfile
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

SCHEMA = "fugal-gateway-state-archive/1"
MANIFEST = "MANIFEST.json"
JOURNAL = "journal/journal.sqlite"
REGISTRY = "miners/registry.sqlite"
MINERS = "miners"
LEDGER = "ledger"
SINGLE_FILES = ("state/live-status-days.json", "heads/HOLD", "data/prices.json")
# Single files that a process outside the state gate writes on its own (``live``): carried
# on a hand-off, but never a reason for ``fresh`` to refuse.
UNGATED_FILES = ("state/live-status-days.json",)
DATABASES = (JOURNAL, REGISTRY)
# Rebuilt by control at start; it holds node secrets, so it is not copied needlessly.
MINERS_SKIP = ("registry_snapshot.json",)
_SQLITE_SIDE = ("-wal", "-shm", "-journal")
MAX_MEMBERS = 200_000


class ArchiveError(RuntimeError):
    """The archive cannot be made or is refused. Never carries a value from the state."""


# --------------------------------------------------------------------------- helpers


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _skip(rel: str) -> bool:
    name = PurePosixPath(rel).name
    return (
        name.startswith(".")
        or any(name.endswith(s) for s in _SQLITE_SIDE)
        or name.endswith(".tmp")
        or rel in {f"{MINERS}/{n}" for n in MINERS_SKIP}
        or rel in DATABASES
    )


def _walk(root: Path, top: str) -> list[str]:
    base = root / top
    if not base.is_dir():
        return []
    out = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if not _skip(rel):
                out.append(rel)
    return out


def carried_paths(root: Path) -> list[str]:
    """Every plain file the archive takes from ``root`` (databases excluded: they are
    copied with the backup API)."""
    files = _walk(root, MINERS) + _walk(root, LEDGER)
    files += [f for f in SINGLE_FILES if (root / f).is_file() and not (root / f).is_symlink()]
    return sorted(set(files))


def backup_sqlite(src: Path, dst: Path) -> None:
    """A consistent copy of a live SQLite file (WAL included), checked."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    # A normal connection, not mode=ro: a WAL file whose -shm cannot be written opens badly
    # read-only. The writers are parked, and the backup only reads.
    s = sqlite3.connect(src, timeout=30)
    try:
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")
            ok = d.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            d.close()
    finally:
        s.close()
    if ok != "ok":
        raise ArchiveError(f"the copy of {src.name} fails its integrity check")


def _count(db: Path, sql: str) -> Any:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return conn.execute(sql).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def summarize(stage: Path) -> dict[str, Any]:
    """Counts a person can compare on both sides. No hotkey, no id, no amount."""
    out: dict[str, Any] = {}
    j = stage / JOURNAL
    if j.is_file():
        rows = _count(j, "SELECT state, COUNT(*) FROM requests GROUP BY state")
        out["journal_rows"] = dict(rows) if rows is not None else None
        unassigned = _count(
            j,
            "SELECT COUNT(*) FROM requests WHERE miner_hotkey IS NOT NULL AND epoch_index IS NULL",
        )
        out["journal_unassigned_miner_rows"] = unassigned[0][0] if unassigned else None
    r = stage / REGISTRY
    if r.is_file():
        for key, sql in (
            ("registry_miners", "SELECT COUNT(*) FROM miners"),
            ("registry_invited", "SELECT COUNT(*) FROM miners WHERE invited = 1"),
            ("registry_workers", "SELECT COUNT(*) FROM workers"),
            ("registry_offers", "SELECT COUNT(*) FROM offers"),
        ):
            got = _count(r, sql)
            out[key] = got[0][0] if got else None
    epochs = sorted((stage / MINERS / "finalizer" / "epochs").glob("*.json"))
    statuses: dict[str, int] = {}
    last = None
    for p in epochs:
        try:
            rec = json.loads(p.read_bytes())
            statuses[rec["status"]] = statuses.get(rec["status"], 0) + 1
            last = rec["epoch_index"]
        except (OSError, ValueError, KeyError, TypeError):
            statuses["unreadable"] = statuses.get("unreadable", 0) + 1
    out["finalizer_epochs"] = statuses
    out["finalizer_last_epoch"] = last
    out["ledger_files"] = len(_walk(stage, LEDGER))
    return out


# --------------------------------------------------------------------------- packing


def stage_state(root: Path, stage: Path) -> dict[str, Any]:
    """Copy the carried state of ``root`` into ``stage`` (emptied first) and return the
    manifest. The writers must be parked."""
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, mode=0o700)
    for db in DATABASES:
        if (root / db).is_file():
            backup_sqlite(root / db, stage / db)
    for rel in carried_paths(root):
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, dst)
    files = {}
    for rel in sorted(DATABASES + tuple(carried_paths(stage))):
        p = stage / rel
        if p.is_file():
            files[rel] = {"bytes": p.stat().st_size, "sha256": _sha256_file(p)}
    return {
        "schema": SCHEMA,
        "made_at": int(time.time()),
        "files": files,
        "summary": summarize(stage),
    }


def write_tar(stage: Path, manifest: dict[str, Any], out: BinaryIO) -> None:
    """``MANIFEST.json`` first, then the files in the manifest's order."""
    data = json.dumps(manifest, sort_keys=True, indent=1).encode()
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo(MANIFEST)
        info.size, info.mode, info.mtime = len(data), 0o600, manifest["made_at"]
        tar.addfile(info, io.BytesIO(data))
        for rel in manifest["files"]:
            p = stage / rel
            info = tarfile.TarInfo(rel)
            info.size, info.mode, info.mtime = p.stat().st_size, 0o600, manifest["made_at"]
            with open(p, "rb") as f:
                tar.addfile(info, f)


def _safe_name(name: str) -> str:
    p = PurePosixPath(name)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise ArchiveError("the archive holds a member with an unsafe name")
    top = p.parts[0]
    allowed = top in (MINERS, LEDGER) or name in DATABASES or name in SINGLE_FILES
    if not allowed:
        raise ArchiveError("the archive holds a member outside the carried state")
    return p.as_posix()


def read_tar(src: BinaryIO, stage: Path) -> dict[str, Any]:
    """Unpack into ``stage`` (emptied first), checking every member against the manifest.
    Returns the manifest."""
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, mode=0o700)
    manifest: dict[str, Any] | None = None
    seen: set[str] = set()
    try:
        with tarfile.open(fileobj=src, mode="r|") as tar:
            for n, member in enumerate(tar):
                if n > MAX_MEMBERS:
                    raise ArchiveError("the archive has too many members")
                if not member.isfile():
                    raise ArchiveError("the archive holds something that is not a plain file")
                f = tar.extractfile(member)
                if f is None:
                    raise ArchiveError("an archive member cannot be read")
                if n == 0:
                    if member.name != MANIFEST or member.size > 64 << 20:
                        raise ArchiveError(f"the archive's first member is not {MANIFEST}")
                    try:
                        manifest = json.loads(f.read())
                    except ValueError:
                        raise ArchiveError("the manifest is not JSON") from None
                    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
                        raise ArchiveError(f"the manifest is not {SCHEMA}")
                    if not isinstance(manifest.get("files"), dict):
                        raise ArchiveError("the manifest lists no files")
                    continue
                assert manifest is not None
                name = _safe_name(member.name)
                want = manifest["files"].get(name)
                if name in seen or not isinstance(want, dict):
                    raise ArchiveError("the archive holds a member its manifest does not list")
                seen.add(name)
                dst = stage / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                h, size = hashlib.sha256(), 0
                with open(dst, "wb") as out:
                    for block in iter(lambda f=f: f.read(1 << 20), b""):
                        h.update(block)
                        size += len(block)
                        out.write(block)
                    out.flush()
                    os.fsync(out.fileno())
                if size != want.get("bytes") or h.hexdigest() != want.get("sha256"):
                    raise ArchiveError("an archive member does not match its manifest entry")
    except tarfile.TarError:
        raise ArchiveError("the archive is not a readable tar") from None
    if manifest is None:
        raise ArchiveError("the archive is empty")
    if seen != set(manifest["files"]):
        raise ArchiveError("the archive lacks files its manifest lists")
    for db in DATABASES:
        p = stage / db
        if p.is_file():
            conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
            try:
                ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.Error:
                ok = "unreadable"
            finally:
                conn.close()
            if ok != "ok":
                raise ArchiveError(f"{db} fails its integrity check")
    return manifest


# --------------------------------------------------------------------------- placing


def present_state(root: Path) -> list[str]:
    """What state ``root`` already holds (relative paths), databases included."""
    out = [db for db in DATABASES if (root / db).exists()]
    out += [db + s for db in DATABASES for s in _SQLITE_SIDE if (root / (db + s)).exists()]
    out += carried_paths(root)
    snap = root / MINERS / MINERS_SKIP[0]
    if snap.exists():
        out.append(snap.relative_to(root).as_posix())
    return sorted(set(out))


def set_aside(root: Path, names: Iterable[str], aside: Path) -> int:
    """Move existing state out of the way (kept on the encrypted volume, never deleted
    here). Returns how many files moved."""
    moved = 0
    for rel in names:
        src = root / rel
        if not src.exists():
            continue
        dst = aside / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        moved += 1
    return moved


def place(stage: Path, manifest: dict[str, Any], root: Path) -> None:
    """Move the staged files into ``root``. Databases last, so a reader that finds the
    journal finds everything else beside it."""
    order = [r for r in manifest["files"] if r not in DATABASES] + [
        r for r in DATABASES if r in manifest["files"]
    ]
    dirs: set[Path] = set()
    for rel in order:
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(stage / rel, 0o600)
        os.replace(stage / rel, dst)
        dirs.add(dst.parent)
    for d in sorted(dirs):
        _fsync_dir(d)
