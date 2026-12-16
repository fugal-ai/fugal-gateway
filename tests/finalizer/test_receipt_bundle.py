"""The receipt bundle with each epoch's ledger and the outage window (RECEIPT-SPEC-2026-12-15,
sections 2 and 3.2)."""

from __future__ import annotations

import base64
import hashlib
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from fugal_gateway.finalizer import FinalizerState, check_artifact
from fugal_gateway.finalizer.receipts import (
    BUNDLE_ORDER,
    RECEIPTS,
    RECEIPTS_MANIFEST,
    RECEIPTS_SIG,
    RELAYS,
    merkle_root,
)

from .helpers import ALICE, BOB, NETUID, serve

TD = "ab" * 32


def _stored(env, index):
    files = env.store.stored(env.epoch_id(index))
    for name in BUNDLE_ORDER:
        data = env.store.get(f"inference/v1/{env.epoch_id(index)}/{name}")
        if data is not None:
            files[name] = data
    return files


def _receipt(journal, rid, stamp, hotkey=ALICE):
    journal.record_receipt(
        rid,
        epoch_stamp=stamp,
        miner_hotkey=hotkey,
        td_pubkey=TD,
        payload_b64=base64.b64encode(f"payload-{rid}".encode()).decode(),
        signature_b64=base64.b64encode(b"s" * 64).decode(),
    )


def test_merkle_roots_follow_rfc_6962():
    a, b, c = b"a", b"b", b"c"
    h = lambda x: hashlib.sha256(x).digest()  # noqa: E731
    assert merkle_root([a]) == h(b"\x00a")
    assert merkle_root([a, b]) == h(b"\x01" + h(b"\x00a") + h(b"\x00b"))
    # Three leaves split at the largest power of two below 3 (2).
    assert merkle_root([a, b, c]) == h(b"\x01" + merkle_root([a, b]) + h(b"\x00c"))


def test_a_ledger_carries_its_bundle_and_pays_only_backed_earnings(env):
    j = env.journal
    backed = serve(j, hotkey=ALICE, earn_pico=2_000_000)
    unbacked = serve(j, hotkey=BOB, earn_pico=3_000_000)
    _receipt(j, backed, 10)
    fin = env.finalizer()
    fin.receipts_bundle = True
    attest = {"hotkey": ALICE, "td_pubkey": TD, "attestation": {"kind": "tdx", "quote": "00"}}
    fin.relays_for = lambda pairs: {
        p: {"attestation_info": attest, "tpm_intermediates": []} for p in pairs
    }
    env.head_to(1100)
    result = fin.tick()
    assert result.ok, result.actions()
    prefix = f"inference/v1/{env.epoch_id(10)}/"
    order = [k[len(prefix) :] for k in env.store.puts if k.startswith(prefix)]
    assert order[:4] == list(BUNDLE_ORDER) and order[-1] == "_FINALIZED"
    files = _stored(env, 10)
    summary = check_artifact(files, public_key=env.signer.public_key, netuid=NETUID)
    rows = [json.loads(x) for x in files["aggregated.jsonl"].splitlines()]
    earned = {r["miner_hotkey"]: r["earnings_ndollars"] for r in rows}
    assert earned == {ALICE: 2_000, BOB: 0}  # BOB's request had no receipt
    assert summary["total_earnings_ndollars"] == 2_000
    leaves = files[RECEIPTS].splitlines()
    assert len(leaves) == 1 and json.loads(leaves[0])["request_id"] == backed
    assert json.loads(leaves[0])["earnings_ndollars"] == 2_000
    relays = [json.loads(x) for x in files[RELAYS].splitlines()]
    assert relays == [
        {
            "schema": "fugal.inference.relay/1",
            "miner_hotkey": ALICE,
            "td_pubkey": TD,
            "attestation_info": attest,
            "tpm_intermediates": [],
        }
    ]
    m = json.loads(files[RECEIPTS_MANIFEST])
    assert m["ledger_manifest_sha256"] == hashlib.sha256(files["manifest.json"]).hexdigest()
    assert m["miners"] == [
        {
            "miner_hotkey": ALICE,
            "leaves": 1,
            "earnings_ndollars": 2_000,
            "merkle_root": merkle_root([leaves[0]]).hex(),
        }
    ]
    assert m["key_id"] == env.signer.key_id
    Ed25519PublicKey.from_public_bytes(env.signer.public_key).verify(
        base64.b64decode(files[RECEIPTS_SIG]), files[RECEIPTS_MANIFEST]
    )
    assert unbacked not in files[RECEIPTS].decode()


def test_an_empty_epoch_publishes_an_empty_bundle(env):
    fin = env.finalizer()
    fin.receipts_bundle = True
    env.head_to(1100)
    assert fin.tick().ok
    files = _stored(env, 10)
    assert files[RECEIPTS] == b"" and files[RELAYS] == b""
    assert json.loads(files[RECEIPTS_MANIFEST])["miners"] == []


def test_the_outage_window_publishes_a_late_ledger_in_its_own_directory(env):
    """Past E+1's cutoff, a ledger is still published (scored in E+2) until E+2's cutoff;
    nothing is carried into the next ledger."""
    j = env.journal
    rid = serve(j, hotkey=ALICE, earn_pico=1_000_000)
    _receipt(j, rid, 10)
    fin = env.finalizer()
    fin.receipts_bundle = True
    # Epochs of 100 blocks, margin 80: the normal cutoff for epoch 10 is 1120; the outage
    # window runs to 1220.
    env.head_to(1150)
    result = fin.tick()
    assert (10, "published") in result.actions(), result.actions()
    summary = check_artifact(_stored(env, 10))
    assert summary["carried_from"] == [] and summary["total_earnings_ndollars"] == 1_000
    assert FinalizerState(env.state_dir).get(10).status == "published"


def test_an_oversize_leaf_is_dropped_and_earns_nothing(env):
    """Review S2: one leaf over the validator's 4096-byte cap would refuse the whole bundle;
    it is dropped instead and its row earns nothing, so leaves still sum to rows."""
    j = env.journal
    ok = serve(j, hotkey=ALICE, earn_pico=2_000_000)
    big = serve(j, hotkey=BOB, earn_pico=3_000_000)
    _receipt(j, ok, 10)
    j.record_receipt(
        big,
        epoch_stamp=10,
        miner_hotkey=BOB,
        td_pubkey=TD,
        payload_b64=base64.b64encode(b"x" * 4000).decode(),
        signature_b64=base64.b64encode(b"s" * 64).decode(),
    )
    fin = env.finalizer()
    fin.receipts_bundle = True
    env.head_to(1100)
    assert fin.tick().ok
    files = _stored(env, 10)
    rows = {
        json.loads(x)["miner_hotkey"]: json.loads(x) for x in files["aggregated.jsonl"].splitlines()
    }
    assert rows[BOB]["earnings_ndollars"] == 0 and rows[ALICE]["earnings_ndollars"] == 2_000
    assert all(len(x) <= 4096 for x in files[RECEIPTS].splitlines())
    assert big not in files[RECEIPTS].decode()


def test_an_oversize_relay_document_is_omitted(env):
    j = env.journal
    rid = serve(j, hotkey=ALICE, earn_pico=1_000_000)
    _receipt(j, rid, 10)
    fin = env.finalizer()
    fin.receipts_bundle = True
    huge = {"attestation": {"kind": "tdx", "quote": "00" * (200 << 10)}}
    fin.relays_for = lambda pairs: {p: {"attestation_info": huge} for p in pairs}
    env.head_to(1100)
    assert fin.tick().ok
    files = _stored(env, 10)
    assert files[RELAYS] == b""  # omitted: that key's leaves back nothing at the validator
    assert json.loads(files[RECEIPTS_MANIFEST])["miners"][0]["leaves"] == 1
