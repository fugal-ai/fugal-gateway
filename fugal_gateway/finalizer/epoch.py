"""Closing an epoch, and the finalizer's own durable state.

Closing
-------
Epoch E closes when the FINALIZED head first reaches the first block of E+1. Closing
assigns E, in ONE journal transaction (``Journal.assign_epoch``), to every miner row
that is finished (settled, rejected or abandoned) and not yet in an epoch. The journal
refuses to re-assign a row, so each row lands in exactly one epoch, and a row that
finishes after E closed is simply picked up when E+1 closes.

Why there is a state directory
------------------------------
The journal says which rows are in an epoch but not that an epoch is closed (an empty
epoch has no rows), nor what became of it. Three facts must survive a restart, or money
is paid twice or not at all:

1. E is closed. Without it a restarted process would close E again and pull later rows
   into an epoch whose artifact may already be public.
2. The exact files built for E, including ``published_at_block``. Re-running E then
   re-publishes the same bytes instead of building new ones.
3. What became of E: published (and which late epochs it carried), late (its rows wait
   for the next artifact), dropped, or in conflict.

Each epoch has one small JSON record, replaced atomically, and the five built files:

    <state_dir>/epochs/<epoch_index, 10 digits>.json
    <state_dir>/artifacts/<epoch_id>/<file>

Record status, in order:

    closing   intent written; rows may or may not be assigned yet (redo the assignment)
    closed    rows assigned; nothing built
    built     the five files are on disk; ``carried_from`` and the manifest hash fixed
    published ``_FINALIZED`` is in the store (terminal)
    late      the cutoff passed first; nothing was published; rows wait to be carried
    carried   a late epoch whose rows went out in ``published_in`` (terminal)
    dropped   a late epoch whose rows were given up: more than 3 were waiting (terminal)
    conflict  the store holds a finalized artifact for this epoch that is not ours
              (terminal; needs a person). Neither its rows nor the late epochs in its
              ``carried_from`` are carried again.

Keep this directory on the same disk as the journal and back them up together. If it is
lost, late epochs that were waiting to be carried are forgotten (their dollars are not
paid), and an epoch that already has rows in the journal but no record here is refused
with ``StateError`` rather than guessed at.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from .artifact import BUNDLE_ORDER, UPLOAD_ORDER, ArtifactError, epoch_prefix, upload_order
from .clock import EpochClock

log = logging.getLogger("fugal_gateway.finalizer")

CLOSING = "closing"
CLOSED = "closed"
BUILT = "built"
PUBLISHED = "published"
LATE = "late"
CARRIED = "carried"
DROPPED = "dropped"
CONFLICT = "conflict"
STATUSES = (CLOSING, CLOSED, BUILT, PUBLISHED, LATE, CARRIED, DROPPED, CONFLICT)
TERMINAL = (PUBLISHED, LATE, CARRIED, DROPPED, CONFLICT)

_RECORD_VERSION = 1


class StateError(RuntimeError):
    """The finalizer's state is missing, damaged or contradicts the journal."""


class EpochJournal(Protocol):
    """The slice of ``SqliteJournal`` the finalizer uses."""

    def unassigned_miner_rows(
        self, *, include_abandoned: bool = False
    ) -> Sequence[Mapping[str, Any]]: ...

    def assign_epoch(self, epoch_index: int, request_ids: Sequence[str]) -> int: ...

    def epoch_rows(self, epoch_index: int) -> Sequence[Mapping[str, Any]]: ...


@dataclass(frozen=True)
class EpochRecord:
    epoch_index: int
    epoch_id: str
    status: str
    rows: int | None = None  # journal rows assigned to this epoch (served and failed)
    carried_from: tuple[int, ...] = ()  # epoch indexes this epoch's artifact carries
    published_at_block: int | None = None
    manifest_sha256: str | None = None
    published_in: int | None = None  # for `carried`: the epoch whose artifact took the rows
    dropped_ndollars: int | None = None
    note: str = ""
    v: int = field(default=_RECORD_VERSION)

    def to_bytes(self) -> bytes:
        d = asdict(self)
        d["carried_from"] = list(self.carried_from)
        return json.dumps(d, sort_keys=True, indent=1).encode() + b"\n"

    @classmethod
    def from_bytes(cls, data: bytes) -> EpochRecord:
        d = json.loads(data)
        if d.get("v") != _RECORD_VERSION or d.get("status") not in STATUSES:
            raise ValueError("unknown record version or status")
        d["carried_from"] = tuple(d.get("carried_from", ()))
        for key in ("epoch_index", "rows", "published_at_block", "published_in"):
            if d.get(key) is not None and type(d[key]) is not int:
                raise ValueError(f"{key} is not an integer")
        return cls(**d)


def atomic_write(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` so that a crash leaves either the old file or the new
    one, never a mix: temporary file, fsync, rename, fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class FinalizerState:
    """The state directory. One process owns it; records are cached in memory and every
    change is written through before it is visible."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self._epochs = self.root / "epochs"
        self._artifacts = self.root / "artifacts"
        self._epochs.mkdir(parents=True, exist_ok=True)
        self._artifacts.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self._records: dict[int, EpochRecord] = {}
        for p in sorted(self._epochs.glob("*.json")):
            try:
                rec = EpochRecord.from_bytes(p.read_bytes())
            except (OSError, ValueError, TypeError) as e:
                raise StateError(f"finalizer state record {p.name} is unreadable") from e
            if p.name != self._name(rec.epoch_index):
                raise StateError(f"finalizer state record {p.name} names another epoch")
            self._records[rec.epoch_index] = rec
        # A published epoch's record is the single source of truth for what it carried.
        # If the process died before the carried epochs' own records were updated, finish
        # that now.
        for rec in list(self._records.values()):
            if rec.status == PUBLISHED:
                self._mark_carried(rec)

    @staticmethod
    def _name(epoch_index: int) -> str:
        return f"{epoch_index:010d}.json"

    # ------------------------------------------------------------------ records

    def get(self, epoch_index: int) -> EpochRecord | None:
        return self._records.get(epoch_index)

    def last_index(self) -> int | None:
        return max(self._records) if self._records else None

    def records(self) -> list[EpochRecord]:
        return [self._records[i] for i in sorted(self._records)]

    def put(self, record: EpochRecord) -> EpochRecord:
        if record.status not in STATUSES:
            raise StateError(f"unknown status {record.status!r}")
        old = self._records.get(record.epoch_index)
        if old is not None and old.status in (PUBLISHED, CARRIED, DROPPED, CONFLICT):
            if old != record:
                raise StateError(
                    f"epoch {record.epoch_index} is {old.status}; its record does not change"
                )
            return old
        try:
            atomic_write(self._epochs / self._name(record.epoch_index), record.to_bytes())
        except OSError as e:
            raise StateError(f"cannot write finalizer state: {type(e).__name__}") from e
        self._records[record.epoch_index] = record
        return record

    def _mark_carried(self, published: EpochRecord) -> None:
        for idx in published.carried_from:
            rec = self._records.get(idx)
            if rec is not None and rec.status == LATE:
                self.put(replace(rec, status=CARRIED, published_in=published.epoch_index))

    def mark_published(self, record: EpochRecord, note: str = "") -> EpochRecord:
        """One atomic write makes the epoch published AND fixes what it carried."""
        out = self.put(replace(record, status=PUBLISHED, note=note))
        self._mark_carried(out)
        return out

    def pending_carry(self) -> list[EpochRecord]:
        """Late epochs with rows that no published artifact has carried, oldest first.

        An epoch named in the ``carried_from`` of a PUBLISHED epoch is taken. So is one
        named by a CONFLICT epoch: the store holds a finalized artifact for that epoch that
        is not ours, and it may have paid the carried rows as well as the epoch's own. Its
        own rows are deliberately not carried; neither are the ones it carried (a person
        must look), or they would be paid again by the next artifact, for example after the
        state directory is restored from a backup taken before they were marked."""
        taken = {
            i
            for r in self._records.values()
            if r.status in (PUBLISHED, CONFLICT)
            for i in r.carried_from
        }
        return [
            self._records[i]
            for i in sorted(self._records)
            if self._records[i].status == LATE
            and (self._records[i].rows or 0) > 0
            and i not in taken
        ]

    def lowest_open(self) -> EpochRecord | None:
        """The oldest epoch that is closed or built and not yet settled either way."""
        for i in sorted(self._records):
            if self._records[i].status in (CLOSED, BUILT):
                return self._records[i]
        return None

    # ---------------------------------------------------------------- artifacts

    def _artifact_dir(self, epoch_id: str) -> Path:
        epoch_prefix(epoch_id)  # refuses ids that are not a plain name
        return self._artifacts / epoch_id

    def save_artifact(self, epoch_id: str, files: Mapping[str, bytes]) -> None:
        try:
            order = upload_order(files)
        except ArtifactError as e:
            raise StateError(str(e)) from None
        d = self._artifact_dir(epoch_id)
        try:
            for name in order:
                atomic_write(d / name, files[name])
        except OSError as e:
            raise StateError(f"cannot write the built artifact: {type(e).__name__}") from e

    def load_artifact(self, epoch_id: str) -> dict[str, bytes]:
        d = self._artifact_dir(epoch_id)
        try:
            files = {name: (d / name).read_bytes() for name in UPLOAD_ORDER}
            if (d / BUNDLE_ORDER[0]).exists():
                files.update({name: (d / name).read_bytes() for name in BUNDLE_ORDER})
            return files
        except OSError as e:
            raise StateError(
                f"the built artifact for {epoch_id} is missing from the state directory"
            ) from e


def close_epoch(
    journal: EpochJournal, state: FinalizerState, clock: EpochClock, epoch_index: int
) -> EpochRecord:
    """Close ``epoch_index``: assign it to every finished, unassigned miner row in one
    journal transaction, then record that it is closed. Idempotent: an epoch that is
    already closed (or further along) is returned untouched, so nothing joins it later.

    The caller decides WHEN (only once the finalized head has reached the next epoch's
    first block) and closes epochs in order.
    """
    rec = state.get(epoch_index)
    if rec is None:
        if journal.epoch_rows(epoch_index):
            raise StateError(
                f"the journal already has rows in epoch {epoch_index} but the finalizer "
                "state has no record of it. The state directory was lost or replaced. "
                "Restore it, or set first_epoch past this epoch; refusing to guess."
            )
        try:
            epoch_id = clock.epoch_id(epoch_index)
            epoch_prefix(epoch_id)
        except ArtifactError as e:
            raise StateError(str(e)) from e
        rec = state.put(EpochRecord(epoch_index=epoch_index, epoch_id=epoch_id, status=CLOSING))
    if rec.status != CLOSING:
        return rec
    ids = [r["request_id"] for r in journal.unassigned_miner_rows(include_abandoned=True)]
    receipts_for = getattr(journal, "receipts_for", None)
    if callable(receipts_for):
        # Receipts version 2: a row whose call was stamped with a LATER billing epoch
        # (x-fugal-epoch) waits for that epoch; its receipt names it.
        stamps = {rid: row["epoch_stamp"] for rid, row in receipts_for(ids).items()}
        ids = [i for i in ids if stamps.get(i, epoch_index) <= epoch_index]
    newly = journal.assign_epoch(epoch_index, ids)
    rows = len(journal.epoch_rows(epoch_index))
    log.info(
        "finalizer: closed epoch %s (index %d): %d rows (%d assigned now)",
        rec.epoch_id,
        epoch_index,
        rows,
        newly,
    )
    return state.put(replace(rec, status=CLOSED, rows=rows))
