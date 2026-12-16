"""The bridge from a TD that cannot export (releases up to gateway-tdx-v2026.12.15d): seed a
new TD with the epochs the old TD already PUBLISHED.

Those files are public and signed: anyone can fetch them from the old TD's ``/ledger``. So
taking them needs no sealed channel, only the validator's own check: every epoch must pass
``finalizer.artifact.check_artifact`` under this TD's ledger key (the same key, pushed to
both TDs; owner decision D5). A seed therefore cannot add or change an epoch the ledger key
did not sign. Each seeded epoch is written into the ledger folder (served at ``/ledger``)
and recorded as ``published`` in the finalizer's state, so this TD never closes it again and
its index lists it.

The tar holds ``inference/v1/<epoch_id>/<file>`` exactly as the old TD serves them
(``index.json`` is ignored: the finalizer writes its own).
"""

from __future__ import annotations

import json
import tarfile
from pathlib import Path, PurePosixPath
from typing import Any

from fugal_gateway.finalizer.artifact import (
    BUNDLE_ORDER,
    FINALIZED,
    MANIFEST,
    PREFIX,
    UPLOAD_ORDER,
    ArtifactError,
    check_artifact,
)
from fugal_gateway.finalizer.epoch import PUBLISHED, EpochRecord, FinalizerState, StateError
from fugal_gateway.finalizer.publish import LocalDirPublisher, PublishError, publish_epoch

from . import archive

MAX_FILE = 256 << 20
MAX_EPOCHS = 400
_NAMES = set(UPLOAD_ORDER) | set(BUNDLE_ORDER)


def _read(tar_path: Path) -> dict[str, dict[str, bytes]]:
    epochs: dict[str, dict[str, bytes]] = {}
    try:
        with tarfile.open(tar_path, "r:*") as tar:
            for m in tar:
                if m.isdir():
                    continue
                if not m.isfile() or m.size > MAX_FILE:
                    raise ValueError("the seed holds something that is not a small plain file")
                parts = PurePosixPath(m.name.lstrip("./")).parts
                if parts == tuple(PREFIX.split("/")) + ("index.json",):
                    continue
                if (
                    len(parts) != 4
                    or "/".join(parts[:2]) != PREFIX
                    or parts[3] not in _NAMES
                    or parts[2] in ("", ".", "..")
                ):
                    raise ValueError("the seed holds a file outside inference/v1/<epoch>/")
                f = tar.extractfile(m)
                if f is None:
                    raise ValueError("a seed member cannot be read")
                epochs.setdefault(parts[2], {})[parts[3]] = f.read()
                if len(epochs) > MAX_EPOCHS:
                    raise ValueError("the seed holds too many epochs")
    except tarfile.TarError:
        raise ValueError("the seed is not a readable tar") from None
    if not epochs:
        raise ValueError("the seed holds no epoch")
    return epochs


def seed(tar_path: Path, root: Path, ledger_public_key: bytes) -> dict[str, Any]:
    epochs = _read(tar_path)
    checked: list[tuple[int, str, dict[str, bytes], dict[str, Any]]] = []
    for epoch_id, files in sorted(epochs.items()):
        try:
            summary = check_artifact(files, public_key=ledger_public_key, epoch_id=epoch_id)
        except ArtifactError as e:
            raise ValueError(f"epoch {epoch_id} does not check: {e}") from None
        manifest = json.loads(files[MANIFEST])
        checked.append((summary["epoch_index"], epoch_id, files, manifest))
    netuids = {m["netuid"] for _i, _e, _f, m in checked}
    if len(netuids) != 1:
        raise ValueError("the seed mixes subnets")
    publisher = LocalDirPublisher(root / archive.LEDGER)
    state = FinalizerState(root / archive.MINERS / "finalizer")
    done = []
    for index, epoch_id, files, manifest in sorted(checked):
        marker = files[FINALIZED].decode()
        old = state.get(index)
        if old is not None and (old.status != PUBLISHED or old.manifest_sha256 != marker):
            raise ValueError(f"epoch {epoch_id} is already recorded here differently")
        try:
            publish_epoch(publisher, epoch_id, files)
        except PublishError as e:
            raise ValueError(f"epoch {epoch_id} cannot be written: {e}") from None
        if old is None:
            try:
                state.put(
                    EpochRecord(
                        epoch_index=index,
                        epoch_id=epoch_id,
                        status=PUBLISHED,
                        published_at_block=manifest.get("published_at_block"),
                        manifest_sha256=marker,
                        note="seeded from the previous TD's published ledger",
                    )
                )
            except StateError as e:
                raise ValueError(str(e)) from None
        done.append(index)
    return {"seeded_epochs": len(done), "first": min(done), "last": max(done)}
