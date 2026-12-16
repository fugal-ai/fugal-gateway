"""The hand-off end to end on two fake TDs: the state moves whole, exactly one TD publishes
each epoch, unsettled rows settle once, the miner stays registered, and every way to read or
forge the state outside an approved TD is refused."""

from __future__ import annotations

import json
import secrets
import tarfile

import pytest

from fugal_gateway.carryover import archive, gate, handoff
from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import Charge, Cost, CostSource, JournalOpen, PayTier
from fugal_gateway.finalizer import FinalizerState
from fugal_gateway.finalizer.epoch import PUBLISHED
from tests.finalizer.helpers import serve

from .helpers import (
    ENTRY,
    HK,
    NODE_SECRET,
    OTHER_SEED,
    FakeHardware,
    chain,
    make_hw_td,
    peers_doc,
    register_miner,
)


def _unsettled_row(journal) -> str:
    """A miner call that was answered but not yet settled when the TD stopped."""
    from ulid import ULID

    from fugal_gateway.contracts.money import PriceRow
    from fugal_gateway.contracts.types import (
        Principal,
        PrincipalKind,
        SupplierClass,
        SupplierRoute,
        TrustTier,
    )

    rid = str(ULID())
    route = SupplierRoute(
        route_id="miner:w1:anthropic:anthropic/claude-x",
        supplier_id="miner",
        cls=SupplierClass.MINER,
        product_id="anthropic/claude-x",
        upstream_model="anthropic/claude-x",
        cost_source=CostSource.PRICED,
        price=PriceRow(in_pico=1, out_pico=1),
        miner_hotkey=HK,
        worker_id="w1",
    )
    journal.open(
        JournalOpen(
            request_id=rid,
            principal=Principal(
                user_id="00000000-0000-4000-8000-000000000001",
                kind=PrincipalKind.API_KEY,
                key_id="key-1",
                tier=TrustTier.ALL,
            ),
            product_id="anthropic/claude-x",
            route=route,
            pay_tier=PayTier.PAID,
        )
    )
    journal.usage_known(
        rid,
        Usage(input_tokens=10, output_tokens=2),
        Cost(1000, CostSource.PRICED),
        Charge(cost_pico=1000, bill_pico=1000, miner_earn_pico=1000, policy="market"),
    )
    return rid


@pytest.fixture
def world(tmp_path):
    """The old TD live with: epoch 9 published (2 rows), one finished row waiting for epoch
    10, one answered-but-unsettled row, and UID 23's stand-in invited and registered."""
    hw = FakeHardware()
    old = make_hw_td(tmp_path, "old", hw)
    new = make_hw_td(tmp_path, "new", hw)
    old.carry.fresh(None)  # the first TD
    j = old.journal()
    serve(j, earn_pico=2_000_000)
    serve(j, earn_pico=3_000_000)
    c = chain(head=1010)  # epoch 10 running; 9 is due and on time
    res = old.finalizer(j, c).tick()
    assert (9, "published") in res.actions()
    waiting = serve(j, earn_pico=5_000_000)  # finished after 9 closed: belongs to 10
    unsettled = _unsettled_row(j)
    j.close()
    reg = old.registry()
    worker = register_miner(reg)
    reg.close()
    doc = peers_doc()
    old.carry.install_peers(doc)
    new.carry.install_peers(doc)
    return hw, old, new, worker, waiting, unsettled


def _handoff(old, new):
    old.carry.fence()
    old.park()
    answer = new.carry.attest(secrets.token_hex(32))
    path, record = old.carry.export(answer)
    return new.carry.import_file(path), record


def test_the_state_moves_whole_and_the_new_td_continues(world):
    _hw, old, new, worker, waiting, unsettled = world
    source, record = _handoff(old, new)

    assert gate.read_state(new.root)["state"] == gate.LIVE
    assert gate.read_state(old.root)["state"] == gate.HANDED_OFF
    assert source["image"] == ENTRY and record["image"] == ENTRY
    assert source["summary"] == record["summary"]
    assert source["summary"]["registry_invited"] == 1

    # The registry: still invited, the worker and its node secret intact.
    reg = new.registry()
    assert reg.miner(HK).invited
    assert reg.node_secret(worker).reveal() == NODE_SECRET
    reg.close()

    # The journal: the unsettled row is still unsettled (the new reconciler settles it,
    # once); the finished row still waits for epoch 10.
    j = new.journal()
    assert j.get(unsettled)["state"] == "usage_known"
    assert [r["request_id"] for r in j.unassigned_miner_rows()] == [waiting]

    # The finalizer: 9 stays published (same bytes, never rebuilt); 10 closes here.
    state = FinalizerState(new.root / "miners" / "finalizer")
    assert state.get(9).status == PUBLISHED
    old_files = {
        p.relative_to(old.root / "ledger"): p.read_bytes()
        for p in (old.root / "ledger").rglob("*")
        if p.is_file()
    }
    assert old_files and all(
        (new.root / "ledger" / rel).read_bytes() == data for rel, data in old_files.items()
    )
    res = new.finalizer(j, chain(head=1110)).tick()
    assert res.actions() == [(10, "closed"), (10, "published")]
    assert [r["request_id"] for r in j.epoch_rows(10)] == [waiting]
    j.close()


def test_export_waits_for_the_writers_to_park(world):
    _hw, old, new, *_ = world
    old.carry.fence()
    answer = new.carry.attest(secrets.token_hex(32))
    with pytest.raises(handoff.CarryoverError, match="parked"):
        old.carry.export(answer)
    assert gate.read_state(old.root)["state"] == gate.FENCED


def test_a_live_td_does_not_export(world):
    _hw, old, new, *_ = world
    answer = new.carry.attest(secrets.token_hex(32))
    with pytest.raises(handoff.CarryoverError, match="fence it first"):
        old.carry.export(answer)


def test_no_export_to_an_image_off_the_peers_list(world, tmp_path):
    hw, old, _new, *_ = world
    rogue = make_hw_td(tmp_path, "rogue", hw, image="33" * 32 + ":" + "44" * 32)
    rogue.carry.install_peers(peers_doc())
    old.carry.fence()
    old.park()
    with pytest.raises(handoff.CarryoverError, match="peers list"):
        old.carry.export(rogue.carry.attest(secrets.token_hex(32)))
    assert gate.read_state(old.root)["state"] == gate.FENCED


def test_no_export_to_a_key_the_quote_does_not_bind(world):
    _hw, old, new, *_ = world
    old.carry.fence()
    old.park()
    answer = new.carry.attest(secrets.token_hex(32))
    answer["pubkey"] = secrets.token_bytes(32).hex()  # the operator swaps in their own key
    with pytest.raises(handoff.CarryoverError, match="report_data"):
        old.carry.export(answer)


def test_a_forged_state_is_refused(world, tmp_path):
    """Anyone can encrypt to the target's public key. Without a source quote from an
    approved TD over the ephemeral key, nothing is imported."""
    _hw, _old, new, *_ = world
    from fugal_gateway.carryover import channel

    answer = new.carry.attest(secrets.token_hex(32))
    forged = tmp_path / "forged.sealed"
    stage = tmp_path / "forged-stage"
    (stage / "journal").mkdir(parents=True)
    with open(forged, "wb") as dst:
        channel.seal_stream(
            open(__file__, "rb"),
            dst,
            target_pub=bytes.fromhex(answer["pubkey"]),
            nonce=bytes.fromhex(answer["nonce"]),
            source_quote=FakeHardware().source(),  # another "hardware": no valid MAC
        )
    with pytest.raises(handoff.CarryoverError, match="hardware"):
        new.carry.import_file(forged)
    assert gate.read_state(new.root)["state"] == gate.AWAITING
    assert not new.journal_path.exists()


def test_a_tampered_envelope_is_refused_and_nothing_is_placed(world, tmp_path):
    _hw, old, new, *_ = world
    old.carry.fence()
    old.park()
    path, _ = old.carry.export(new.carry.attest(secrets.token_hex(32)))
    data = bytearray(path.read_bytes())
    data[-100] ^= 1
    bad = tmp_path / "bad.sealed"
    bad.write_bytes(bytes(data))
    with pytest.raises(handoff.CarryoverError, match="does not open"):
        new.carry.import_file(bad)
    assert gate.read_state(new.root)["state"] == gate.AWAITING
    assert not new.journal_path.exists()


def test_an_envelope_imports_once(world):
    _hw, old, new, *_ = world
    old.carry.fence()
    old.park()
    path, _ = old.carry.export(new.carry.attest(secrets.token_hex(32)))
    copy = path.read_bytes()
    new.carry.import_file(path)
    path.write_bytes(copy)
    with pytest.raises(handoff.CarryoverError, match="takes no state"):
        new.carry.import_file(path)


def test_a_second_target_needs_supersede(world, tmp_path):
    hw, old, new, *_ = world
    _handoff(old, new)
    other = make_hw_td(tmp_path, "other", hw)
    other.carry.install_peers(peers_doc())
    answer = other.carry.attest(secrets.token_hex(32))
    with pytest.raises(handoff.CarryoverError, match="supersede"):
        old.carry.export(answer)
    path, _ = old.carry.export(answer, supersede=True)
    assert other.carry.import_file(path)["image"] == ENTRY


def test_rollback_is_the_hand_back(world):
    """After the move the new TD serves a row; handing back carries it to the old TD."""
    _hw, old, new, *_ = world
    _handoff(old, new)
    j = new.journal()
    served_on_new = serve(j, earn_pico=7_000_000)
    j.close()
    new.carry.fence()
    new.park()
    answer = old.carry.attest(secrets.token_hex(32))
    path, _ = new.carry.export(answer)
    old.carry.import_file(path)
    assert gate.read_state(old.root)["state"] == gate.LIVE
    assert gate.read_state(new.root)["state"] == gate.HANDED_OFF
    j = old.journal()
    assert j.get(served_on_new) is not None
    j.close()
    # The old TD's own pre-hand-off files were set aside on its volume, never deleted.
    assert list((old.root / "carryover").glob("superseded-*/journal/journal.sqlite"))


def test_reclaim_needs_the_words(world):
    _hw, old, new, *_ = world
    _handoff(old, new)
    with pytest.raises(handoff.CarryoverError, match="confirm"):
        old.carry.reclaim("yes")
    assert old.carry.reclaim("the successor never served")["state"] == gate.LIVE


def test_unfence_before_export(world):
    _hw, old, *_ = world
    old.carry.fence()
    assert old.carry.unfence()["state"] == gate.LIVE


def test_a_peers_list_signed_by_another_key_is_refused(world):
    _hw, old, *_ = world
    with pytest.raises(handoff.CarryoverError, match="signature"):
        old.carry.install_peers(peers_doc(seed=OTHER_SEED))


def test_the_archive_refuses_members_outside_the_state(tmp_path):
    bad = tmp_path / "bad.tar"
    with tarfile.open(bad, "w") as tar:
        import io

        data = json.dumps({"schema": archive.SCHEMA, "files": {"etc/passwd": {}}}).encode()
        info = tarfile.TarInfo(archive.MANIFEST)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("etc/passwd")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with open(bad, "rb") as f, pytest.raises(archive.ArchiveError, match="outside"):
        archive.read_tar(f, tmp_path / "stage")


def test_the_snapshot_and_sqlite_side_files_are_not_carried(world):
    _hw, old, *_ = world
    (old.root / "miners" / "registry_snapshot.json").write_text("{}")
    carried = archive.carried_paths(old.root)
    assert "miners/registry_snapshot.json" not in carried
    assert not any(p.endswith(("-wal", "-shm")) for p in carried)
    assert any(p.startswith("miners/finalizer/") for p in carried)


def test_rows_still_in_the_write_ahead_log_are_carried(world):
    """A reader (the live container) can hold the journal open, so its WAL is not yet
    checkpointed when the state is packed. The backup reads through it."""
    _hw, old, new, *_ = world
    j = old.journal()
    j._live().execute("PRAGMA wal_autocheckpoint=0")
    late = serve(j, earn_pico=1_000_000)
    assert (old.root / "journal" / "journal.sqlite-wal").stat().st_size > 0
    try:
        _handoff(old, new)
    finally:
        j.close()
    nj = new.journal()
    assert nj.get(late) is not None
    nj.close()
