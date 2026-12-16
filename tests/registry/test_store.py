"""The registry database: durability settings, the node secret's isolation, replay."""

from __future__ import annotations

import pickle
import sqlite3
import stat

import pytest

from fugal_gateway.registry import NodeSecret, RegistryStore, Terms
from fugal_gateway.registry.store import (
    PROBATION,
    Replay,
    StaleWrite,
    StoreError,
    TooManyWorkers,
    WorkerRegistration,
)
from fugal_gateway.registry.terms import TermsError
from tests.fakes.relay import TestMiner
from tests.registry.conftest import T0

HK = TestMiner(seed=1).address
SECRET = "5e" * 32


def registration(ts=T0, *, endpoint="https://relay-1.test", secret=SECRET, td="a1" * 32):
    return WorkerRegistration(
        hotkey=HK,
        endpoint=endpoint,
        td_pubkey=td,
        tls_spki_sha256="b2" * 32,
        providers=(("openai", ("aaaaaaaaaaaa",)),),
        accepted_terms_version="v1",
        timestamp=ts,
        node_secret=NodeSecret(secret),
    )


@pytest.fixture
def store(tmp_path):
    s = RegistryStore(tmp_path / "registry.sqlite")
    s.invite(HK, T0)
    yield s
    s.close()


def test_database_is_private_wal_and_fully_synced(store):
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    conn = store._live()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert not conn.in_transaction  # every write is its own short transaction


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "registry.sqlite"
    first = RegistryStore(path)
    first.invite(HK, T0)
    row, changed = first.register_worker(registration(), "d1", T0, max_workers=8)
    first.close()
    again = RegistryStore(path)
    assert changed and again.worker(row.worker_id) == row
    assert again.node_secret(row.worker_id).reveal() == SECRET
    assert again.miner(HK).accepted_terms_version == "v1"
    again.close()
    with pytest.raises(StoreError):
        again.workers()


def test_unknown_schema_version_is_refused(tmp_path):
    path = tmp_path / "registry.sqlite"
    RegistryStore(path).close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(StoreError, match="version 99"):
        RegistryStore(path)


def test_node_secret_is_not_in_the_worker_tables(store):
    row, _ = store.register_worker(registration(), "d1", T0, max_workers=8)
    conn = store._live()
    for table in ("workers", "worker_providers", "miners", "offers", "signed_writes"):
        dump = repr([tuple(r) for r in conn.execute(f"SELECT * FROM {table}").fetchall()])
        assert SECRET not in dump, table
    assert SECRET not in repr(row) and SECRET not in repr(store.providers(row.worker_id))
    # It is in one place, behind one method.
    assert conn.execute("SELECT COUNT(*) FROM node_secrets").fetchone()[0] == 1
    assert store.node_secret(row.worker_id).reveal() == SECRET


def test_node_secret_never_prints():
    s = NodeSecret(SECRET)
    percent = "%s and %r" % (s, s)  # noqa: UP031 - the old style is what logging uses
    for text in (repr(s), str(s), f"{s}", f"{s!r}", percent, f"{[s]}", f"{ {'k': s} }"):
        assert SECRET not in text and "redacted" in text
    assert s.as_bytes() == bytes.fromhex(SECRET)
    assert s == NodeSecret(SECRET) and s != NodeSecret("77" * 32) and s != SECRET
    with pytest.raises(TypeError):
        pickle.dumps(s)
    with pytest.raises(TypeError):
        hash(s)


@pytest.mark.parametrize(
    "bad", ["", "5e" * 15, "5e" * 65, "5E" * 32, "zz" * 32, None, b"\x5e" * 32]
)
def test_bad_node_secret_error_does_not_echo_the_value(bad):
    with pytest.raises(ValueError) as caught:
        NodeSecret(bad)  # type: ignore[arg-type]
    if isinstance(bad, str) and bad:
        assert bad not in str(caught.value)


def test_replay_and_rollback_are_refused(store):
    store.register_worker(registration(T0), "d1", T0, max_workers=8)
    with pytest.raises(Replay):
        store.register_worker(registration(T0), "d1", T0 + 1, max_workers=8)
    with pytest.raises(StaleWrite):
        store.register_worker(registration(T0 - 5), "d0", T0 + 1, max_workers=8)
    with pytest.raises(StaleWrite):
        store.register_worker(registration(T0), "d-other", T0 + 1, max_workers=8)
    assert store.seen("d1") and not store.seen("d0")  # a refused write is not remembered


def test_replay_memory_is_pruned(tmp_path):
    store = RegistryStore(tmp_path / "r.sqlite", replay_retention_s=100)
    store.invite(HK, T0)
    store.register_worker(registration(T0), "d1", T0, max_workers=8)
    store.register_worker(registration(T0 + 200), "d2", T0 + 200, max_workers=8)
    assert not store.seen("d1") and store.seen("d2")
    # The pruned body still cannot come back: its timestamp is older than the last one.
    with pytest.raises(StaleWrite):
        store.register_worker(registration(T0), "d1", T0 + 201, max_workers=8)
    store.close()


def keys(store, wid) -> dict[str, str]:
    """The keys a check would have been made against: the worker's current ones."""
    w = store.worker(wid)
    return {"td_pubkey": w.td_pubkey, "tls_spki_sha256": w.tls_spki_sha256}


def test_worker_cap(store):
    store.register_worker(registration(T0), "d1", T0, max_workers=1)
    with pytest.raises(TooManyWorkers):
        store.register_worker(
            registration(T0, endpoint="https://relay-2.test"), "d2", T0, max_workers=1
        )
    assert len(store.workers(HK)) == 1 and not store.seen("d2")


def test_changed_identity_starts_the_worker_over(store):
    row, changed = store.register_worker(registration(T0), "d1", T0, max_workers=8)
    wid = row.worker_id
    store.record_attestation(wid, **keys(store, wid), ok=True, reason="", now=T0)
    store.record_health(
        wid,
        **keys(store, wid),
        state="healthy",
        reason="",
        ok_streak=2,
        fail_streak=0,
        ok=True,
        now=T0,
    )

    # The same relay registered again (say, to accept new terms): nothing starts over.
    row, changed = store.register_worker(registration(T0 + 1), "d2", T0 + 1, max_workers=8)
    assert not changed and (row.attest_state, row.health_state) == ("ok", "healthy")

    # A new TD key or a new node secret is a new machine as far as trust goes.
    for n, kw in enumerate(({"td": "a9" * 32}, {"secret": "77" * 32}), start=2):
        store.record_attestation(wid, **keys(store, wid), ok=True, reason="", now=T0)
        row, changed = store.register_worker(
            registration(T0 + n, **kw), f"d{n + 1}", T0 + n, max_workers=8
        )
        assert changed
        assert (row.attest_state, row.health_state, row.attested_at) == ("pending", PROBATION, None)
    assert store.node_secret(wid).reveal() == "77" * 32
    conn = store._live()
    assert conn.execute("SELECT COUNT(*) FROM node_secrets").fetchone()[0] == 1  # old ones gone


def test_failed_attestation_puts_health_back_on_probation(store):
    row, _ = store.register_worker(registration(T0), "d1", T0, max_workers=8)
    wid = row.worker_id
    store.record_attestation(
        wid, **keys(store, wid), ok=True, reason="", now=T0, measurement="m", compose_hash="c"
    )
    store.record_health(
        wid,
        **keys(store, wid),
        state="healthy",
        reason="",
        ok_streak=5,
        fail_streak=0,
        ok=True,
        now=T0,
    )
    store.record_capability(
        wid,
        "openai",
        **keys(store, wid),
        state="healthy",
        reason="",
        ok_streak=5,
        fail_streak=0,
        ok=True,
        now=T0,
    )
    store.record_attestation(wid, **keys(store, wid), ok=False, reason="nonce_mismatch", now=T0 + 9)
    w = store.worker(wid)
    assert (w.attest_state, w.attest_reason, w.attested_at) == ("failed", "nonce_mismatch", T0)
    assert (w.health_state, w.ok_streak) == (PROBATION, 0)
    assert store.providers(wid)[0].cap_state == PROBATION


def test_terms():
    terms = Terms.from_text("2026-11", "text\n")
    assert terms.accepted_by("2026-11") and not terms.accepted_by("2026-10")
    assert not terms.accepted_by(None)
    assert terms.public() == {"version": "2026-11", "text_sha256": terms.text_sha256}
    assert Terms.from_text("v1", "text\n", url="https://x.test/t").public()["url"]
    assert Terms.from_text("v2", "other\n").text_sha256 != terms.text_sha256
    for version, text in (("", "t"), ("bad version", "t"), ("v1", "  \n")):
        with pytest.raises(TermsError):
            Terms.from_text(version, text)


def test_terms_hash_is_the_file_hash(tmp_path):
    import hashlib

    path = tmp_path / "terms.md"
    path.write_bytes(b"# Terms\r\n\r\nExact bytes.\n")
    terms = Terms.from_file("2026-11", path)
    assert terms.text_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
