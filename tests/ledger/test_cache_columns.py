"""The additive prompt-caching and usage-detail columns (2026-12-05): no schema version
bump; an older file gains them in place; what was recorded at open never changes and the
usage-time ones are fixed once usage is known. The previous build (b7b439c) opens and
operates a file that has them (tests/ledger/test_compat_with_main.py)."""

from __future__ import annotations

import dataclasses
import sqlite3

import pytest

from fugal_gateway.catalog import make_price_row
from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Charge, Cost, CostSource
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.ledger import journal as journal_mod

from .helpers import make_open

RETAIL = make_price_row("retail/x/sonnet", 2_000_000, 10_000_000, 100_000, 2_500_000, 4_000_000)


def test_the_cache_columns_are_written_and_frozen(tmp_path):
    with SqliteJournal(tmp_path / "j.sqlite") as j:
        row = dataclasses.replace(make_open(), retail=RETAIL, preset="zdr", route_ms=812)
        j.open(row)
        usage = Usage(
            input_tokens=10_000,
            output_tokens=50,
            cached_tokens=6_000,
            cache_write_tokens=3_000,
            cache_write_1h_tokens=1_000,
        )
        charge = Charge(
            cost_pico=5,
            bill_pico=6,
            policy="market",
            official_pico=9,
            capped=True,
            markup_bp=500,
        )
        j.usage_known(row.request_id, usage, Cost(5, CostSource.REPORTED), charge)
        got = j.get(row.request_id)
        assert (got["preset"], got["route_ms"]) == ("zdr", 812)
        assert (got["retail_cache_write_pico"], got["retail_cache_write_1h_pico"]) == (
            2_500_000,
            4_000_000,
        )
        assert (got["cache_write_tokens"], got["cache_write_1h_tokens"]) == (3_000, 1_000)
        assert (got["official_pico"], got["capped"], got["markup_bp"]) == (9, 1, 500)
        for sql in (
            "UPDATE requests SET preset = 'best'",
            "UPDATE requests SET cache_write_tokens = 1",
            "UPDATE requests SET official_pico = 1",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                j._conn.execute(sql)


def test_an_older_file_gains_the_columns_and_its_rows_read_as_null(tmp_path):
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    for statement in journal_mod._statements(journal_mod._SCHEMA):
        conn.execute(statement)
    conn.execute("PRAGMA user_version=3")
    old = make_open()
    vals = journal_mod._open_values(old)
    for later in (
        "upstream_class",
        "purchased_ever",
        "preset",
        "route_ms",
        "retail_cache_write_pico",
        "retail_cache_write_1h_pico",
    ):
        vals.pop(later)
    vals.update(state="open", opened_at_ms=1, deadline_at_ms=10**15)
    conn.execute(
        f"INSERT INTO requests ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})",
        vals,
    )
    conn.commit()
    conn.close()
    with SqliteJournal(path) as j:
        got = j.get(old.request_id)
        assert got["preset"] is None and got["cache_write_tokens"] is None
        # An older row's usage still becomes known and settles (no cache values needed).
        j.usage_known(
            old.request_id,
            Usage(input_tokens=1, output_tokens=1),
            Cost(1, CostSource.REPORTED),
            Charge(cost_pico=1, bill_pico=1, policy="legacy_margin"),
        )
        assert j.get(old.request_id)["cache_write_tokens"] == 0
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()
