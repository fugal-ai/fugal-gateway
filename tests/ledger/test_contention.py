"""Contention: many writers in this process (threads sharing a journal, threads with their
own, asyncio tasks), a writer in another process, and a control process reading rows and
assigning epochs, all on one file at once. Nothing is lost, nothing is assigned twice,
and `database is locked` never reaches a caller."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path

from fugal_gateway.ledger import Settler, SqliteJournal

from .fake_billing import FileBilling
from .helpers import BILL_PICO, COST_PICO, KINDS, amounts, make_open

REPO = Path(__file__).resolve().parents[2]
THREADS, PER_THREAD, OTHER_PROCESS = 8, 20, 60


def worker(*args: object) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-m", "tests.ledger.contention_worker", *map(str, args)],
        cwd=REPO,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout.readline().strip() == "READY"
    return child


def finish(child: subprocess.Popen) -> dict:
    out, _ = child.communicate(timeout=180)
    assert child.returncode == 0
    return json.loads(out)


def test_writers_in_two_processes_and_a_control_process_assigning_epochs(tmp_path):
    db, stop = tmp_path / "journal.sqlite", tmp_path / "stop"
    shared = SqliteJournal(db)
    assigner = worker("assigner", db, stop)
    other_writer = worker("writer", db, OTHER_PROCESS)

    written: list[tuple[str, str]] = []  # (request id, kind)
    abandoned: list[str] = []
    errors: list[str] = []
    start = threading.Barrier(THREADS)

    def write(index: int) -> None:
        # Half the threads share one journal (the server's case); half bring their own
        # connection, which makes SQLite's file locks do the arbitration in-process too.
        journal = shared if index % 2 == 0 else SqliteJournal(db)
        try:
            start.wait()
            for i in range(PER_THREAD):
                kind = KINDS[(index + i) % 3]
                row = make_open(kind=kind)
                journal.open(row)
                if i % 10 == 9:
                    journal.abandon(row.request_id, "upstream failed")
                    abandoned.append(row.request_id)
                    continue
                journal.usage_known(row.request_id, *amounts(kind))
                journal.usage_known(row.request_id, *amounts(kind))  # a repeat, for good measure
                journal.settled(row.request_id, 5000 + i)
                written.append((row.request_id, kind))
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
        finally:
            if journal is not shared:
                journal.close()

    threads = [threading.Thread(target=write, args=(i,)) for i in range(THREADS)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    theirs = finish(other_writer)
    stop.touch()
    assigned = finish(assigner)

    assert errors == [] and theirs["errors"] == [] and assigned["errors"] == []

    # No lost writes: every request every writer finished is there, SETTLED, intact.
    assert len(written) == THREADS * PER_THREAD - len(abandoned)
    assert len(theirs["ids"]) == OTHER_PROCESS
    rows = {r["request_id"]: dict(r) for r in shared._conn.execute("SELECT * FROM requests")}
    assert len(rows) == THREADS * PER_THREAD + OTHER_PROCESS
    for rid, kind in written:
        row = rows[rid]
        assert row["state"] == "settled" and row["cost_pico"] == COST_PICO
        assert row["bill_pico"] == (0 if kind == "free" else BILL_PICO)
    for rid in theirs["ids"]:
        assert rows[rid]["state"] == "settled"
    for rid in abandoned:
        assert rows[rid]["state"] == "abandoned"
    assert shared.anomalies() == []

    # Epochs: every served miner row is in exactly one, and the control process's own
    # count of what it assigned adds up to exactly those rows.
    miners = [r for r in rows.values() if r["miner_hotkey"] and r["state"] == "settled"]
    assert len(miners) >= 60
    assert all(r["epoch_index"] is not None for r in miners)
    assert sum(assigned["epochs"].values()) == len(miners)
    for epoch, count in assigned["epochs"].items():
        assert len(shared.epoch_rows(int(epoch))) == count
    assert shared.unassigned_miner_rows() == []
    assert all(r["epoch_index"] is None for r in rows.values() if r not in miners)
    shared.close()


async def test_many_asyncio_tasks_settling_at_once(tmp_path):
    db = tmp_path / "journal.sqlite"
    billing = FileBilling(tmp_path / "billing.sqlite")
    stop = tmp_path / "stop"
    assigner = worker("assigner", db, stop)
    n = 150
    with SqliteJournal(db) as journal:
        settler = Settler(journal, billing)

        async def request(i: int) -> str:
            kind = KINDS[i % 3]
            row = make_open(kind=kind)
            await asyncio.to_thread(journal.open, row)
            await asyncio.sleep(0)
            result = await settler.record_and_settle(row.request_id, *amounts(kind))
            assert result.status.value == "settled"
            return row.request_id

        ids = await asyncio.gather(*(request(i) for i in range(n)))
        stop.touch()
        assigned = await asyncio.to_thread(finish, assigner)

        assert assigned["errors"] == []
        assert len(set(ids)) == n and sorted(billing.effects()) == sorted(ids)
        assert len(billing.calls()) == n and billing.conflicts() == []
        assert journal.counts(totals=True)["settled"] == n
        assert sum(assigned["epochs"].values()) == n // 3
        assert journal.unassigned_miner_rows() == []
