"""Second processes for the contention test: `python -m tests.ledger.contention_worker ...`.

``writer DB N``
    Take N requests through open, usage_known and settled on this process's own journal,
    as fast as it can. Prints the ids it wrote and any error.

``assigner DB STOP_FILE``
    The control process: until STOP_FILE appears, read the served miner rows that have no
    epoch and assign them a few at a time, a new epoch per batch, re-reading each epoch
    afterwards. Prints what it assigned and any error.
"""

from __future__ import annotations

import json
import os
import sys
import time

from fugal_gateway.ledger import SqliteJournal

from .helpers import KINDS, amounts, make_open


def run_writer(db: str, n: int) -> None:
    ids, errors = [], []
    journal = SqliteJournal(db)
    print("READY", flush=True)
    for i in range(n):
        kind = KINDS[i % 3]
        row = make_open(kind=kind)
        try:
            journal.open(row)
            journal.usage_known(row.request_id, *amounts(kind))
            journal.settled(row.request_id, 1000 + i)
            ids.append(row.request_id)
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
    print(json.dumps({"ids": ids, "errors": errors}), flush=True)


def run_assigner(db: str, stop_file: str) -> None:
    epochs: dict[int, int] = {}
    errors: list[str] = []
    journal = SqliteJournal(db)
    print("READY", flush=True)
    epoch = 0
    while True:
        stopping = os.path.exists(stop_file)
        try:
            rows = journal.unassigned_miner_rows(limit=7)
            if rows:
                assigned = journal.assign_epoch(epoch, [r["request_id"] for r in rows])
                in_epoch = journal.epoch_rows(epoch)
                if assigned != len(rows) or len(in_epoch) != assigned:
                    errors.append(f"epoch {epoch}: read {len(rows)}, assigned {assigned}")
                # A second attempt at the same batch, as a retrying finalizer would make.
                if journal.assign_epoch(epoch + 1_000_000, [r["request_id"] for r in rows]):
                    errors.append(f"epoch {epoch}: rows were assigned twice")
                epochs[epoch] = assigned
                epoch += 1
            journal.counts()
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
            rows = []
        if stopping and not rows:
            break
        if not rows:
            time.sleep(0.002)
    print(json.dumps({"epochs": epochs, "errors": errors}), flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "writer":
        run_writer(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[1] == "assigner":
        run_assigner(sys.argv[2], sys.argv[3])
    else:
        raise SystemExit(f"unknown mode {sys.argv[1]!r}")
