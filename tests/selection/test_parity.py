"""Parity records on disk: what makes one eligible, and every way one fails to be."""

import base64
import copy
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway import schemas
from fugal_gateway.contracts.types import ParityRecord, canonical_json
from fugal_gateway.selection.parity import (
    MAX_RECORD_BYTES,
    FileParityIndex,
    ParityError,
    VerifiedParityRecord,
    key_id_for,
    load_public_key,
    public_key_bytes,
    record_path,
    sign_record,
    signing_bytes,
    verify_record,
    write_record,
)

from .helpers import (
    PUBLIC_KEYS,
    TRUSTED,
    TRUSTED_ID,
    UNTRUSTED,
    UNTRUSTED_ID,
    break_signature,
    record_doc,
    signed,
)

H1 = "11" * 32
H2 = "22" * 32


def index(root, **kw):
    kw.setdefault("reload_interval_s", 0)
    return FileParityIndex(root, PUBLIC_KEYS, **kw)


def put(root, doc, *, at=None):
    """Write ``doc`` as it is (no checks) at its own path, or at ``at`` = (hash, route)."""
    h, rid = at or (doc["entry_request_sha256"], doc["route"]["route_id"])
    path = record_path(root, h, rid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json(doc))
    return path


# --------------------------------------------------------------------------- the good case


def test_a_signed_passing_record_is_eligible(tmp_path):
    doc = signed(record_doc(request_hash=H1, route_id="maker-a"))
    schemas.validate("parity_record", doc)
    write_record(tmp_path, doc)
    idx = index(tmp_path)
    rec = idx.eligible(H1, "maker-a")
    assert isinstance(rec, ParityRecord) and isinstance(rec, VerifiedParityRecord)
    assert (rec.record_id, rec.entry_id, rec.verdict, rec.key_id) == (
        "parity-0001",
        "m/a@high",
        "pass",
        TRUSTED_ID,
    )
    assert (rec.entry_request_sha256, rec.route_id) == (H1, "maker-a")
    assert (rec.upstream_model, rec.supplier_class, rec.mode) == ("m/a", "maker", "live")
    assert idx.rejected == {} and len(idx) == 1
    # Only that pair.
    assert idx.eligible(H2, "maker-a") is None
    assert idx.eligible(H1, "maker-b") is None


def test_the_signature_is_over_canonical_json_without_the_signature_field():
    body = record_doc(request_hash=H1, route_id="r")
    doc = signed(body)
    assert signing_bytes(doc) == canonical_json(body)
    TRUSTED.public_key().verify(base64.b64decode(doc["signature"]["ed25519"]), canonical_json(body))
    assert doc["signature"]["key_id"] == TRUSTED_ID


def test_sign_record_does_not_touch_its_input_and_replaces_an_old_signature():
    body = record_doc(request_hash=H1, route_id="r")
    before = copy.deepcopy(body)
    first = sign_record(body, UNTRUSTED, UNTRUSTED_ID)
    assert body == before
    second = sign_record(first, TRUSTED, TRUSTED_ID)
    assert second["signature"]["key_id"] == TRUSTED_ID
    rec, problem = verify_record(second, {TRUSTED_ID: TRUSTED.public_key()})
    assert rec.verdict == "pass" and problem is None


def test_sign_record_accepts_raw_key_bytes_and_derives_a_key_id():
    seed = bytes(range(32))
    key = Ed25519PrivateKey.from_private_bytes(seed)
    doc = sign_record(record_doc(request_hash=H1, route_id="r"), seed)
    kid = doc["signature"]["key_id"]
    assert kid == key_id_for(key.public_key()) and kid.startswith("ed25519:")
    rec, problem = verify_record(doc, {kid: key.public_key()})
    assert problem is None and rec.key_id == kid


def test_sign_record_refuses_a_record_that_breaks_the_schema():
    body = record_doc(request_hash="not-a-hash", route_id="r")
    with pytest.raises(ParityError, match="schema"):
        sign_record(body, TRUSTED, TRUSTED_ID)
    with pytest.raises(ParityError):
        sign_record(record_doc(request_hash=H1, route_id="r"), b"too short")


# --------------------------------------------------------------------------- never eligible


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"verdict": "mock", "mode": "mock"}, "verdict is 'mock'"),
        ({"verdict": "fail", "passed": False}, "verdict is 'fail'"),
        ({"verdict": "mock"}, "verdict is 'mock'"),
        ({"passed": False}, "test.passed is false"),
        ({"mode": "mock"}, "run.mode is not live"),
        ({"approval_ref": None}, "approval_ref is missing"),
        ({"approval_ref": "  "}, "approval_ref is missing"),
    ],
)
def test_correctly_signed_records_that_grant_nothing(tmp_path, over, why):
    put(tmp_path, signed(record_doc(request_hash=H1, route_id="r", **over)))
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert why in idx.rejected[f"{H1}/r.json"]


def test_a_wrong_signature_is_refused(tmp_path):
    put(tmp_path, break_signature(signed(record_doc(request_hash=H1, route_id="r"))))
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert "signature does not verify" in idx.rejected[f"{H1}/r.json"]


def test_an_unknown_key_is_refused(tmp_path):
    put(tmp_path, signed(record_doc(request_hash=H1, route_id="r"), UNTRUSTED, UNTRUSTED_ID))
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert "not pinned" in idx.rejected[f"{H1}/r.json"]


def test_claiming_a_pinned_key_id_does_not_help_another_key(tmp_path):
    put(tmp_path, signed(record_doc(request_hash=H1, route_id="r"), UNTRUSTED, TRUSTED_ID))
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert "signature does not verify" in idx.rejected[f"{H1}/r.json"]


def test_a_fail_edited_into_a_pass_is_refused(tmp_path):
    doc = signed(record_doc(request_hash=H1, route_id="r", verdict="fail", passed=False))
    doc["verdict"] = "pass"
    doc["test"]["passed"] = True
    put(tmp_path, doc)
    assert index(tmp_path).eligible(H1, "r") is None


def _mutations():
    """One edit to each signed part of a genuine record."""
    yield "record_id", lambda d: d.__setitem__("record_id", "parity-9999")
    yield "entry_id", lambda d: d.__setitem__("entry_id", "m/b@high")
    yield "route.upstream_model", lambda d: d["route"].__setitem__("upstream_model", "m/b")
    yield "route.supplier_class", lambda d: d["route"].__setitem__("supplier_class", "reseller")
    yield "route.upstream_host", lambda d: d["route"].__setitem__("upstream_host", "evil.test")
    yield "sample.n", lambda d: d["sample"].__setitem__("n", 1)
    yield "candidate.correct", lambda d: d["candidate"].__setitem__("correct", 200)
    yield "test.margin_bp", lambda d: d["test"].__setitem__("margin_bp", 9999)
    yield "run.approval_ref", lambda d: d["run"].__setitem__("approval_ref", "forged")
    yield "run.started_at", lambda d: d["run"].__setitem__("started_at", "2030-01-01T00:00:00Z")
    yield "menu_hash_at_run", lambda d: d.__setitem__("menu_hash_at_run", "abc")


@pytest.mark.parametrize(
    ("name", "edit"), list(_mutations()), ids=lambda x: x if isinstance(x, str) else ""
)
def test_editing_any_signed_field_breaks_the_record(tmp_path, name, edit):
    doc = signed(record_doc(request_hash=H1, route_id="r"))
    edit(doc)
    schemas.validate("parity_record", doc)  # still well formed; only the signature is off
    put(tmp_path, doc)
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert "signature does not verify" in idx.rejected[f"{H1}/r.json"]


def test_a_record_for_another_route_grants_nothing_here_or_there(tmp_path):
    put(tmp_path, signed(record_doc(request_hash=H1, route_id="route-x")), at=(H1, "route-y"))
    idx = index(tmp_path)
    assert idx.eligible(H1, "route-y") is None
    assert idx.eligible(H1, "route-x") is None
    assert "not at the path" in idx.rejected[f"{H1}/route-y.json"]


def test_a_record_for_another_request_hash_grants_nothing_here(tmp_path):
    doc = signed(record_doc(request_hash=H2, route_id="r"))
    put(tmp_path, doc, at=(H1, "r"))  # copied into the current hash's directory
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None and idx.eligible(H2, "r") is None
    # In its own directory it is a genuine record, for its own hash only.
    put(tmp_path, doc)
    assert idx.eligible(H2, "r") is not None
    assert idx.eligible(H1, "r") is None


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[1, 2]",
        b'{"schema": "fugal.parity/1"}',
        b'{"verdict": NaN}',
        b"\xff\xfe",
    ],
)
def test_junk_files_are_skipped_not_fatal(tmp_path, raw):
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="good")))
    path = record_path(tmp_path, H1, "junk")
    path.write_bytes(raw)
    idx = index(tmp_path)
    assert idx.eligible(H1, "junk") is None
    assert idx.eligible(H1, "good") is not None
    assert f"{H1}/junk.json" in idx.rejected


def test_an_oversized_file_is_not_parsed(tmp_path):
    path = record_path(tmp_path, H1, "big")
    path.parent.mkdir(parents=True)
    path.write_bytes(b" " * (MAX_RECORD_BYTES + 1))
    idx = index(tmp_path)
    assert idx.eligible(H1, "big") is None
    assert "too large" in idx.rejected[f"{H1}/big.json"]


def test_extra_fields_are_refused_by_the_schema(tmp_path):
    doc = signed(record_doc(request_hash=H1, route_id="r"))
    doc["note"] = "trust me"
    put(tmp_path, doc)
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    assert "schema" in idx.rejected[f"{H1}/r.json"]


def test_files_outside_a_hash_directory_are_ignored(tmp_path):
    doc = signed(record_doc(request_hash=H1, route_id="r"))
    (tmp_path / "r.json").write_bytes(canonical_json(doc))
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "r.json").write_bytes(canonical_json(doc))
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None and idx.rejected == {}


def test_no_directory_and_no_keys_mean_nothing_is_eligible(tmp_path):
    assert index(tmp_path / "absent").eligible(H1, "r") is None
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="r")))
    assert FileParityIndex(tmp_path, {}, reload_interval_s=0).eligible(H1, "r") is None


# --------------------------------------------------------------------------- reload


def test_reloads_when_a_file_is_added_changed_or_removed(tmp_path):
    idx = index(tmp_path)
    assert idx.eligible(H1, "r") is None
    path = write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="r")))
    assert idx.eligible(H1, "r") is not None
    # Changed: the same pair is re-run and fails.
    write_record(
        tmp_path, signed(record_doc(request_hash=H1, route_id="r", verdict="fail", passed=False))
    )
    assert idx.eligible(H1, "r") is None
    write_record(
        tmp_path, signed(record_doc(request_hash=H1, route_id="r", record_id="parity-0002"))
    )
    assert idx.eligible(H1, "r").record_id == "parity-0002"
    path.unlink()
    assert idx.eligible(H1, "r") is None


def test_the_directory_is_checked_at_most_once_per_interval(tmp_path):
    t = [0.0]
    idx = FileParityIndex(tmp_path, PUBLIC_KEYS, reload_interval_s=5.0, clock=lambda: t[0])
    assert idx.eligible(H1, "r") is None
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="r")))
    t[0] = 4.9
    assert idx.eligible(H1, "r") is None
    t[0] = 5.0
    assert idx.eligible(H1, "r") is not None
    # reload() does not wait.
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="r2")))
    assert idx.eligible(H1, "r2") is None
    idx.reload()
    assert idx.eligible(H1, "r2") is not None


# --------------------------------------------------------------------------- paths and keys


def test_route_ids_with_slashes_nest_and_cannot_climb(tmp_path):
    rid = "relay/5Fabc/openai:gpt"
    assert record_path(tmp_path, H1, rid) == tmp_path / H1 / "relay" / "5Fabc" / "openai:gpt.json"
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id=rid)))
    assert index(tmp_path).eligible(H1, rid) is not None
    for bad in ["", "../x", "a/../b", "/abs", "a//b", "a/", ".", "a\\b", "a\x00b"]:
        with pytest.raises(ParityError):
            record_path(tmp_path, H1, bad)
    for bad_hash in ["", "abc", "AB" * 32, "../" + "1" * 61]:
        with pytest.raises(ParityError):
            record_path(tmp_path, bad_hash, "r")


def test_a_record_whose_route_id_is_not_a_file_name_grants_nothing(tmp_path):
    doc = signed(record_doc(request_hash=H1, route_id="../escape"))
    path = tmp_path / H1 / "x.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(canonical_json(doc))
    idx = index(tmp_path)
    assert idx.eligible(H1, "../escape") is None
    assert "file name" in idx.rejected[f"{H1}/x.json"]


def test_public_key_formats():
    raw = public_key_bytes(TRUSTED.public_key())
    for form in (raw, raw.hex(), base64.b64encode(raw).decode(), TRUSTED.public_key()):
        assert public_key_bytes(load_public_key(form)) == raw
    for bad in (b"short", "zz" * 32, "not base64 !!", base64.b64encode(b"x" * 31).decode(), 7):
        with pytest.raises(ParityError):
            load_public_key(bad)
    with pytest.raises(ParityError):
        FileParityIndex("/nonexistent", {"k": "nope"})


# --------------------------------------------------------------------------- expiry


def test_records_expire_only_when_an_age_limit_is_set(tmp_path):
    started = "2026-11-26T12:00:00+00:00"
    at = 1795694400.0  # that instant, in Unix seconds
    assert json.loads(json.dumps(at)) == at
    write_record(tmp_path, signed(record_doc(request_hash=H1, route_id="r", started_at=started)))
    now = [at + 3600]
    assert index(tmp_path, now=lambda: now[0]).eligible(H1, "r") is not None  # no limit
    idx = index(tmp_path, max_age_s=86400.0, now=lambda: now[0])
    assert idx.eligible(H1, "r") is not None
    now[0] = at + 86401
    assert idx.eligible(H1, "r") is None  # no file changed; the record aged out


def test_with_an_age_limit_an_undated_record_grants_nothing(tmp_path):
    write_record(
        tmp_path, signed(record_doc(request_hash=H1, route_id="r", started_at="last tuesday"))
    )
    assert index(tmp_path).eligible(H1, "r") is not None
    idx = index(tmp_path, max_age_s=86400.0)
    assert idx.eligible(H1, "r") is None
    assert "started_at" in idx.rejected[f"{H1}/r.json"]
