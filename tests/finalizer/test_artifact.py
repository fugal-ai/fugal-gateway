"""The bytes of an artifact: rounding, order, canonical form, integer types, checks."""

from __future__ import annotations

import base64
import hashlib
import json
import logging

import pytest

from fugal_gateway.contracts.types import canonical_json
from fugal_gateway.finalizer import artifact as A
from fugal_gateway.finalizer.artifact import (
    AGGREGATED,
    FINALIZED,
    MANIFEST,
    SIGNATURE,
    SUMMARY,
    UPLOAD_ORDER,
    ArtifactError,
    aggregate,
    build_artifact,
    check_artifact,
    pool_alpha_rao,
    pool_ndollars,
    strict_loads,
)
from fugal_gateway.finalizer.sign import verify_b64

from .helpers import ALICE, BOB, CHARLIE, NETUID, POOL, journal_row

EPOCH = {"epoch_id": "e00000010", "epoch_index": 10}
HASH_1100 = "0x" + "ab" * 32


def build(signer, rows, **over):
    args = dict(
        netuid=NETUID,
        epoch_index=10,
        epoch_id="e00000010",
        journal_rows=rows,
        pool=POOL,
        pinned_block=1100,
        pinned_block_hash=HASH_1100,
        published_at_block=1103,
        carried_from=[],
        sources={"earnings": "test journal"},
        signer=signer,
    )
    args.update(over)
    return build_artifact(**args)


# ------------------------------------------------------------------------ rounding


def test_each_request_is_rounded_down_then_the_group_is_summed():
    # Three requests of 1,999 picodollars. Each is 1 nanodollar rounded down, so the row
    # is 3. Summing first (5,997 pico) and rounding once would give 5: not what we do.
    rows = aggregate([journal_row(earn_pico=1_999) for _ in range(3)], **EPOCH)
    assert [r["earnings_ndollars"] for r in rows] == [3]

    # 2,500 + 2,500 pico -> 2 + 2 = 4 nanodollars (not 5).
    rows = aggregate([journal_row(earn_pico=2_500), journal_row(earn_pico=2_500)], **EPOCH)
    assert rows[0]["earnings_ndollars"] == 4


def test_rounding_edges():
    cases = [(0, 0), (1, 0), (999, 0), (1_000, 1), (1_001, 1), (1_999, 1), (2_000, 2)]
    for pico, nano in cases:
        assert aggregate([journal_row(earn_pico=pico)], **EPOCH)[0]["earnings_ndollars"] == nano
    # A thousand requests of 999 pico earn nothing in the artifact: each rounds to 0.
    rows = aggregate([journal_row(earn_pico=999) for _ in range(1000)], **EPOCH)
    assert rows[0]["earnings_ndollars"] == 0 and rows[0]["successful_requests"] == 1000


def test_counts_and_tokens_by_state():
    rows = aggregate(
        [
            journal_row(earn_pico=5_000, tokens=(100, 20), state="settled"),
            # Billing refused the buyer afterwards: served, but nothing was collected, so
            # the miner earns nothing on it.
            journal_row(earn_pico=7_000, tokens=(50, 5), state="rejected"),
            journal_row(state="abandoned"),
            journal_row(state="abandoned"),
        ],
        **EPOCH,
    )
    assert rows == [
        {
            "schema": "fugal.inference.aggregated/1",
            "epoch_id": "e00000010",
            "epoch_index": 10,
            "miner_hotkey": ALICE,
            "product": "anthropic/claude-x",
            "provider": "anthropic",
            "earnings_ndollars": 5,
            "successful_requests": 2,
            "failed_requests": 2,
            "input_tokens": 150,
            "output_tokens": 25,
        }
    ]


def test_a_group_with_only_failures_still_gets_a_row():
    rows = aggregate([journal_row(hotkey=BOB, state="abandoned")], **EPOCH)
    assert len(rows) == 1
    assert rows[0]["failed_requests"] == 1 and rows[0]["successful_requests"] == 0
    assert rows[0]["earnings_ndollars"] == 0 and rows[0]["input_tokens"] == 0


@pytest.mark.parametrize("state", ["open", "usage_known"])
def test_unfinished_rows_cannot_be_aggregated(state):
    with pytest.raises(ArtifactError, match="only finished rows"):
        aggregate([journal_row(state=state, earn_pico=1_000)], **EPOCH)


def test_the_same_request_twice_is_refused():
    row = journal_row(earn_pico=1_000)
    with pytest.raises(ArtifactError, match="appears twice"):
        aggregate([row, dict(row)], **EPOCH)


@pytest.mark.parametrize("bad", [1_000.0, True, -1, "1000", None])
def test_a_bad_amount_in_the_journal_is_refused(bad):
    row = journal_row(earn_pico=1_000)
    row["miner_earn_pico"] = bad
    with pytest.raises(ArtifactError):
        aggregate([row], **EPOCH)


@pytest.mark.parametrize("bad", [10.0, True, -1])
def test_a_bad_token_count_in_the_journal_is_refused(bad):
    row = journal_row(earn_pico=1_000, tokens=(10, 10))
    row["output_tokens"] = bad
    with pytest.raises(ArtifactError):
        aggregate([row], **EPOCH)


# ------------------------------------------------------------- provider and grouping


def test_provider_comes_from_the_registry_route_id():
    row = journal_row(worker="w:9", provider="openai", product="openai/gpt-x")
    assert row["route_id"] == "miner:w:9:openai:openai/gpt-x"  # a colon in the worker id
    assert A.provider_from_route_id(row) == "openai"


@pytest.mark.parametrize(
    "route_id", ["miner:w1:model-a", "openrouter:model-a", "miner:w1:", "miner:w1::x", "", None]
)
def test_an_unreadable_route_id_gives_unknown_and_an_error_in_the_log(route_id, caplog):
    row = journal_row(earn_pico=4_000)
    row["route_id"] = route_id
    caplog.set_level(logging.ERROR)
    rows = aggregate([row], **EPOCH)
    assert rows[0]["provider"] == "unknown"
    assert rows[0]["earnings_ndollars"] == 4  # the dollars are kept
    assert "no provider" in caplog.text


def test_one_row_per_hotkey_product_provider():
    rows = aggregate(
        [
            journal_row(hotkey=ALICE, product="p/a", provider="x", earn_pico=1_000),
            journal_row(hotkey=ALICE, product="p/a", provider="x", earn_pico=2_000, worker="w2"),
            journal_row(hotkey=ALICE, product="p/a", provider="y", earn_pico=4_000),
            journal_row(hotkey=ALICE, product="p/b", provider="x", earn_pico=8_000),
            journal_row(hotkey=BOB, product="p/a", provider="x", earn_pico=16_000),
        ],
        **EPOCH,
    )
    got = [(r["miner_hotkey"], r["product"], r["provider"], r["earnings_ndollars"]) for r in rows]
    # Two workers of one miner on the same product and provider share a row.
    assert got == [
        (BOB, "p/a", "x", 16),
        (ALICE, "p/a", "x", 3),
        (ALICE, "p/a", "y", 4),
        (ALICE, "p/b", "x", 8),
    ]


# ------------------------------------------------------------- order and exact bytes


def test_aggregated_jsonl_exact_bytes(signer):
    art = build(
        signer,
        [
            # Given out of order on purpose.
            journal_row(
                hotkey=CHARLIE,
                product="openai/gpt-x",
                provider="openai",
                earn_pico=9_999,
                tokens=(7, 3),
            ),
            journal_row(
                hotkey=ALICE,
                product="anthropic/claude-x",
                provider="anthropic",
                earn_pico=1_500,
                tokens=(100, 20),
            ),
            journal_row(
                hotkey=BOB, product="anthropic/claude-x", provider="bedrock", state="abandoned"
            ),
            journal_row(
                hotkey=BOB,
                product="anthropic/claude-x",
                provider="anthropic",
                earn_pico=2_000_000,
                tokens=(1, 1),
            ),
        ],
    )
    # Sorted by (hotkey, product, provider) as code points: "5FH.." < "5FL.." < "5Gr..".
    # Keys sorted, no spaces, one "\n" after every line including the last.
    assert art.files[AGGREGATED] == (
        b'{"earnings_ndollars":2000,"epoch_id":"e00000010","epoch_index":10,"failed_requests":0,'
        b'"input_tokens":1,"miner_hotkey":"5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty",'
        b'"output_tokens":1,"product":"anthropic/claude-x","provider":"anthropic",'
        b'"schema":"fugal.inference.aggregated/1","successful_requests":1}\n'
        b'{"earnings_ndollars":0,"epoch_id":"e00000010","epoch_index":10,"failed_requests":1,'
        b'"input_tokens":0,"miner_hotkey":"5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty",'
        b'"output_tokens":0,"product":"anthropic/claude-x","provider":"bedrock",'
        b'"schema":"fugal.inference.aggregated/1","successful_requests":0}\n'
        b'{"earnings_ndollars":9,"epoch_id":"e00000010","epoch_index":10,"failed_requests":0,'
        b'"input_tokens":7,"miner_hotkey":"5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y",'
        b'"output_tokens":3,"product":"openai/gpt-x","provider":"openai",'
        b'"schema":"fugal.inference.aggregated/1","successful_requests":1}\n'
        b'{"earnings_ndollars":1,"epoch_id":"e00000010","epoch_index":10,"failed_requests":0,'
        b'"input_tokens":100,"miner_hotkey":"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",'
        b'"output_tokens":20,"product":"anthropic/claude-x","provider":"anthropic",'
        b'"schema":"fugal.inference.aggregated/1","successful_requests":1}\n'
    )
    assert art.summary["rows"] == 4
    assert art.summary["total_earnings_ndollars"] == 2000 + 0 + 9 + 1


def test_every_file_is_canonical_json_with_fixed_framing(signer):
    art = build(signer, [journal_row(earn_pico=3_000), journal_row(hotkey=BOB, earn_pico=5_000)])
    assert list(art.files) == list(UPLOAD_ORDER)
    assert UPLOAD_ORDER[-1] == "_FINALIZED"
    lines = art.files[AGGREGATED].split(b"\n")
    assert lines[-1] == b"" and len(lines) == 3
    for line, row in zip(lines[:-1], art.rows, strict=True):
        assert line == canonical_json(row)
        assert (
            line
            == json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        )
    assert art.files[SUMMARY] == canonical_json(art.summary)  # no trailing newline
    assert art.files[MANIFEST] == canonical_json(art.manifest)
    assert not art.files[SUMMARY].endswith(b"\n") and not art.files[MANIFEST].endswith(b"\n")
    assert b" " not in art.files[MANIFEST]

    # manifest: the two data files, in this order, by sha256 and size.
    assert art.manifest["files"] == [
        {
            "name": "aggregated.jsonl",
            "sha256": hashlib.sha256(art.files[AGGREGATED]).hexdigest(),
            "bytes": len(art.files[AGGREGATED]),
        },
        {
            "name": "epoch_summary.json",
            "sha256": hashlib.sha256(art.files[SUMMARY]).hexdigest(),
            "bytes": len(art.files[SUMMARY]),
        },
    ]
    assert art.manifest["published_at_block"] == 1103
    assert art.manifest["key_id"] == signer.key_id
    # manifest.sig: base64 of the signature over the exact manifest bytes.
    assert verify_b64(signer.public_key, art.files[MANIFEST], art.files[SIGNATURE])
    assert len(base64.b64decode(art.files[SIGNATURE], validate=True)) == 64
    # _FINALIZED: 64 hex characters, the sha256 of manifest.json, nothing else.
    assert art.files[FINALIZED] == hashlib.sha256(art.files[MANIFEST]).hexdigest().encode()
    assert len(art.files[FINALIZED]) == 64


def test_non_ascii_text_is_written_as_utf8_and_sorted_by_code_point(signer):
    art = build(
        signer,
        [
            journal_row(product="vendor/modèle", earn_pico=1_000),
            journal_row(product="vendor/model", earn_pico=1_000),
            journal_row(product="vendor/modelz", earn_pico=1_000),
        ],
    )
    assert [r["product"] for r in art.rows] == ["vendor/model", "vendor/modelz", "vendor/modèle"]
    assert "vendor/modèle".encode() in art.files[AGGREGATED]
    assert b"\\u" not in art.files[AGGREGATED]
    check_artifact(art.files, public_key=signer.public_key)


def test_the_same_inputs_give_the_same_bytes(signer):
    rows = [journal_row(earn_pico=3_000), journal_row(hotkey=BOB, earn_pico=5_000)]
    one = build(signer, rows)
    two = build(signer, list(reversed(rows)))  # the order rows arrive in does not matter
    assert one.files == two.files
    assert one.manifest_sha256 == two.manifest_sha256


def test_summary_fields(signer):
    art = build(
        signer,
        [journal_row(earn_pico=3_000)],
        carried_from=["e00000008", "e00000009"],
        pinned_block_hash="0x" + "AB" * 32,
    )
    assert art.summary == {
        "schema": "fugal.inference.summary/1",
        "netuid": 70,
        "mechid": 1,
        "epoch_id": "e00000010",
        "epoch_index": 10,
        "pinned_block": 1100,
        "pinned_block_hash": HASH_1100,  # lower-cased
        "emission_alpha_rao": 360_000_000_000,
        "miner_share_ppb": 410_000_000,
        "mech_split_u16": 32_768,
        "pool_alpha_rao": 73_801_126_115,
        "alpha_price_tao_ppb": 12_500_000,
        "tao_usd_micro": 412_340_000,
        "pool_ndollars": 380_389_454_278,
        "total_earnings_ndollars": 3,
        "rows": 1,
        "carried_from": ["e00000008", "e00000009"],
        "sources": {"earnings": "test journal"},
        "finalizer_version": A.FINALIZER_VERSION,
    }


def test_an_epoch_with_no_rows_is_an_empty_file_and_a_zero_total(signer):
    art = build(signer, [])
    assert art.files[AGGREGATED] == b""
    assert art.summary["rows"] == 0 and art.summary["total_earnings_ndollars"] == 0
    assert art.manifest["files"][0] == {
        "name": "aggregated.jsonl",
        "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "bytes": 0,
    }
    check_artifact(art.files, public_key=signer.public_key, netuid=70, epoch_index=10)


# ---------------------------------------------------------------------------- pool


def test_pool_formulas_on_hand_checked_cases():
    # 1000 alpha emitted, half to miners, the whole split: 500 alpha.
    assert pool_alpha_rao(1_000_000_000_000, 500_000_000, 65_535) == 500_000_000_000
    # 500 alpha at 0.002 TAO each with TAO at $300 is $300 = 3e11 nanodollars.
    assert pool_ndollars(500_000_000_000, 2_000_000, 300_000_000) == 300_000_000_000

    # Order of operations: divide by 1e9 FIRST, then apply the split.
    #   3 * 500_000_000 // 1e9 = 1   (1.5 rounded down)
    #   1 * 43_690 // 65_535   = 0   (0.67 rounded down)
    # Doing it in one division would give 3 * 5e8 * 43_690 // (1e9 * 65_535) = 1.
    assert pool_alpha_rao(3, 500_000_000, 43_690) == 0
    assert 3 * 500_000_000 * 43_690 // (10**9 * 65_535) == 1

    # pool_ndollars rounds down once, at the end: 7 * 3 * 5 = 105 -> 0; 1e15 exactly -> 1.
    assert pool_ndollars(7, 3, 5) == 0
    assert pool_ndollars(10**5, 10**5, 10**5) == 1
    assert pool_ndollars(10**5, 10**5, 10**5 - 1) == 0

    # The fixture pool: 360e9 * 0.41 = 147.6e9; * 32768 // 65535 = 73_801_126_115.
    assert 360_000_000_000 * 410_000_000 // 10**9 == 147_600_000_000
    assert 147_600_000_000 * 32_768 == 4_836_556_800_000_000
    assert 4_836_556_800_000_000 // 65_535 == 73_801_126_115
    assert pool_alpha_rao(360_000_000_000, 410_000_000, 32_768) == 73_801_126_115
    assert 73_801_126_115 * 12_500_000 == 922_514_076_437_500_000
    assert 922_514_076_437_500_000 * 412_340_000 == 380_389_454_278_238_750_000_000_000
    assert pool_ndollars(73_801_126_115, 12_500_000, 412_340_000) == 380_389_454_278


@pytest.mark.parametrize("bad", [1.0, True, -1, "1", None])
def test_pool_formulas_refuse_anything_but_a_non_negative_int(bad):
    with pytest.raises(ArtifactError):
        pool_alpha_rao(bad, 1, 1)
    with pytest.raises(ArtifactError):
        pool_alpha_rao(1, bad, 1)
    with pytest.raises(ArtifactError):
        pool_ndollars(1, 1, bad)


# ------------------------------------------------- schema and integer type checks

ROW_INTS = [
    "epoch_index",
    "earnings_ndollars",
    "successful_requests",
    "failed_requests",
    "input_tokens",
    "output_tokens",
]
SUMMARY_INTS = [
    "netuid", "mechid", "epoch_index", "pinned_block", "emission_alpha_rao", "miner_share_ppb",
    "mech_split_u16", "pool_alpha_rao", "alpha_price_tao_ppb", "tao_usd_micro", "pool_ndollars",
    "total_earnings_ndollars", "rows",
]  # fmt: skip
MANIFEST_INTS = ["netuid", "mechid", "epoch_index", "published_at_block"]


@pytest.fixture
def good(signer):
    art = build(signer, [journal_row(earn_pico=3_000)])
    return dict(art.rows[0]), dict(art.summary), json.loads(art.files[MANIFEST])


def test_the_good_objects_pass(good):
    row, summary, manifest = good
    A.validate_row(row)
    A.validate_summary(summary)
    A.validate_manifest(manifest)


@pytest.mark.parametrize("field", ROW_INTS)
def test_row_integers_reject_floats_and_booleans(good, field):
    row = good[0]
    # 1.0 would pass JSON Schema's "integer"; it must not pass here.
    for bad in (float(row[field]), 1.0, 1.5, True, False, "1", None, -1):
        with pytest.raises(ArtifactError):
            A.validate_row({**row, field: bad})


@pytest.mark.parametrize("field", SUMMARY_INTS)
def test_summary_integers_reject_floats_and_booleans(good, field):
    summary = good[1]
    for bad in (float(summary[field]), 1.0, True, False, "1", None, -1):
        with pytest.raises(ArtifactError):
            A.validate_summary({**summary, field: bad})


@pytest.mark.parametrize("field", MANIFEST_INTS)
def test_manifest_integers_reject_floats_and_booleans(good, field):
    manifest = good[2]
    for bad in (float(manifest[field]), 1.0, True, False, "1", None, -1):
        with pytest.raises(ArtifactError):
            A.validate_manifest({**manifest, field: bad})
    for bad in (1.0, True, float(manifest["files"][0]["bytes"])):
        files = [dict(manifest["files"][0], bytes=bad), manifest["files"][1]]
        with pytest.raises(ArtifactError):
            A.validate_manifest({**manifest, "files": files})


def test_schema_violations_are_refused(good):
    row, summary, manifest = good
    with pytest.raises(ArtifactError):
        A.validate_row({**row, "extra": 1})
    with pytest.raises(ArtifactError):
        A.validate_row({k: v for k, v in row.items() if k != "provider"})
    with pytest.raises(ArtifactError):
        A.validate_row({**row, "miner_hotkey": "0x1234"})
    with pytest.raises(ArtifactError):
        A.validate_row({**row, "schema": "fugal.inference.aggregated/2"})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "mechid": 0})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "miner_share_ppb": 1_000_000_001})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "mech_split_u16": 65_536})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "pinned_block_hash": "0x" + "AB" * 32})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "carried_from": ["a", "b", "c", "d"]})
    with pytest.raises(ArtifactError, match="repeats"):
        A.validate_summary({**summary, "carried_from": ["a", "a"]})
    with pytest.raises(ArtifactError, match="carry itself"):
        A.validate_summary({**summary, "carried_from": ["e00000010"]})
    with pytest.raises(ArtifactError):
        A.validate_summary({**summary, "sources": {"x": 1}})
    with pytest.raises(ArtifactError, match="does not follow"):
        A.validate_summary({**summary, "pool_alpha_rao": summary["pool_alpha_rao"] + 1})
    with pytest.raises(ArtifactError, match="does not follow"):
        A.validate_summary({**summary, "pool_ndollars": summary["pool_ndollars"] - 1})
    with pytest.raises(ArtifactError, match="aggregated.jsonl then"):
        A.validate_manifest({**manifest, "files": list(reversed(manifest["files"]))})
    with pytest.raises(ArtifactError):
        A.validate_manifest({**manifest, "files": manifest["files"][:1]})


@pytest.mark.parametrize(
    "data",
    [
        b'{"a":1.0}',
        b'{"a":1e3}',
        b'{"a":true}',
        b'{"a":NaN}',
        b'{"a": 1}',  # a space: not canonical
        b'{"b":1,"a":2}',  # keys out of order
        b'{"a":1,"a":2}',  # a repeated key
        b'{"a":1}\n',
        b'{"a":"\\u00e8"}',  # an escape where the character belongs
        b"\xff",
        b"",
    ],
)
def test_strict_loads_refuses_anything_but_canonical_integer_json(data):
    with pytest.raises(ArtifactError):
        strict_loads(data, "test")


def test_strict_loads_accepts_canonical_json():
    assert strict_loads(b'{"a":1,"b":["x",2]}', "test") == {"a": 1, "b": ["x", 2]}
    assert strict_loads('{"a":"è"}'.encode(), "test") == {"a": "è"}


def test_a_float_or_boolean_from_the_chain_cannot_reach_an_artifact(signer):
    from dataclasses import replace

    for field in (
        "emission_alpha_rao",
        "miner_share_ppb",
        "mech_split_u16",
        "alpha_price_tao_ppb",
        "tao_usd_micro",
    ):
        for bad in (float(getattr(POOL, field)), True):
            with pytest.raises(ArtifactError):
                build(signer, [], pool=replace(POOL, **{field: bad}))
    for bad in (1100.0, True):
        with pytest.raises(ArtifactError):
            build(signer, [], pinned_block=bad)
        with pytest.raises(ArtifactError):
            build(signer, [], published_at_block=bad)
        with pytest.raises(ArtifactError):
            build(signer, [], netuid=bad)
        with pytest.raises(ArtifactError):
            build(signer, [], epoch_index=bad)


# ------------------------------------------------------------------- check_artifact


def test_check_artifact_fails_on_any_changed_byte_of_any_file(signer):
    art = build(signer, [journal_row(earn_pico=3_000), journal_row(hotkey=BOB, earn_pico=5_000)])
    check_artifact(art.files, public_key=signer.public_key)
    for name in UPLOAD_ORDER:
        original = art.files[name]
        for i in range(len(original)):
            changed = bytearray(original)
            changed[i] ^= 0x01
            with pytest.raises(ArtifactError):
                check_artifact({**art.files, name: bytes(changed)}, public_key=signer.public_key)
        for other in (original + b"\n", original[:-1], b""):
            if other != original:
                with pytest.raises(ArtifactError):
                    check_artifact({**art.files, name: other}, public_key=signer.public_key)


def test_check_artifact_catches_consistent_looking_lies(signer):
    """Files that are each well-formed and re-hashed, but wrong against each other."""
    art = build(signer, [journal_row(earn_pico=3_000), journal_row(hotkey=BOB, earn_pico=5_000)])

    def reseal(files):
        summary = json.loads(files[SUMMARY])
        manifest = dict(art.manifest)
        manifest["files"] = [
            {"name": n, "sha256": hashlib.sha256(files[n]).hexdigest(), "bytes": len(files[n])}
            for n in (AGGREGATED, SUMMARY)
        ]
        manifest["epoch_id"], manifest["epoch_index"] = summary["epoch_id"], summary["epoch_index"]
        m = canonical_json(manifest)
        return {
            **files,
            MANIFEST: m,
            SIGNATURE: signer.sign_b64(m),
            FINALIZED: hashlib.sha256(m).hexdigest().encode(),
        }

    def with_summary(**over):
        return reseal({**art.files, SUMMARY: canonical_json({**art.summary, **over})})

    check_artifact(reseal(dict(art.files)), public_key=signer.public_key)  # the helper is sound
    with pytest.raises(ArtifactError, match="sum of the rows"):
        check_artifact(with_summary(total_earnings_ndollars=9), public_key=signer.public_key)
    with pytest.raises(ArtifactError, match="number of lines"):
        check_artifact(with_summary(rows=3), public_key=signer.public_key)
    with pytest.raises(ArtifactError, match="another epoch"):
        check_artifact(with_summary(epoch_id="e00000011"), public_key=signer.public_key)

    lines = art.files[AGGREGATED].split(b"\n")[:-1]
    swapped = reseal({**art.files, AGGREGATED: lines[1] + b"\n" + lines[0] + b"\n"})
    with pytest.raises(ArtifactError, match="out of order"):
        check_artifact(swapped, public_key=signer.public_key)
    doubled = reseal(
        {
            **art.files,
            AGGREGATED: lines[0] + b"\n" + lines[0] + b"\n" + lines[1] + b"\n",
            SUMMARY: canonical_json({**art.summary, "rows": 3, "total_earnings_ndollars": 13}),
        }
    )
    with pytest.raises(ArtifactError, match="repeats a group"):
        check_artifact(doubled, public_key=signer.public_key)

    with pytest.raises(ArtifactError, match="another netuid"):
        check_artifact(art.files, netuid=71)
    with pytest.raises(ArtifactError, match="another epoch_index"):
        check_artifact(art.files, epoch_index=11)
    with pytest.raises(ArtifactError, match="five files"):
        check_artifact({k: v for k, v in art.files.items() if k != FINALIZED})


def test_check_artifact_refuses_another_signer(signer, tmp_path):
    from fugal_gateway.finalizer import ArtifactSigner

    path = tmp_path / "other"
    path.write_bytes(hashlib.sha256(b"another test key").digest())
    other = ArtifactSigner.from_file(path)
    art = build(signer, [journal_row(earn_pico=3_000)])
    with pytest.raises(ArtifactError, match="does not verify"):
        check_artifact(art.files, public_key=other.public_key)


@pytest.mark.parametrize("bad_id", ["", "a/b", "..", "."])
def test_an_epoch_id_that_is_not_a_plain_name_is_refused(signer, bad_id):
    with pytest.raises(ArtifactError):
        build(signer, [], epoch_id=bad_id)


# ------------------------------------------------------- the alpha price in sources

PRICE_SOURCES = {
    "price_alpha_spot_ppb": "12500000",
    "price_alpha_moving_ppb": "11900000",
    "price_alpha_rule": "max_spot_moving/1",
}


def test_price_sources_are_written_and_must_match_the_chosen_price(signer):
    art = build(signer, [], sources={"earnings": "test journal", **PRICE_SOURCES})
    assert art.summary["sources"]["price_alpha_rule"] == "max_spot_moving/1"
    assert art.summary["alpha_price_tao_ppb"] == max(12_500_000, 11_900_000)

    # The moving price is the larger one here, so 12_500_000 is not max(spot, moving).
    wrong = {**PRICE_SOURCES, "price_alpha_moving_ppb": "12500001"}
    with pytest.raises(ArtifactError, match="not max"):
        build(signer, [], sources=wrong)


@pytest.mark.parametrize(
    "sources",
    [
        {k: v for k, v in PRICE_SOURCES.items() if k != "price_alpha_rule"},
        {k: v for k, v in PRICE_SOURCES.items() if k != "price_alpha_moving_ppb"},
        {**PRICE_SOURCES, "price_alpha_rule": "spot/1"},
        {**PRICE_SOURCES, "price_alpha_spot_ppb": "12500000.0"},
        {**PRICE_SOURCES, "price_alpha_spot_ppb": "012500000"},
        {**PRICE_SOURCES, "price_alpha_spot_ppb": "-1"},
        {**PRICE_SOURCES, "price_alpha_spot_ppb": ""},
    ],
)
def test_half_stated_or_malformed_price_sources_are_refused(signer, sources):
    with pytest.raises(ArtifactError):
        build(signer, [], sources=sources)
