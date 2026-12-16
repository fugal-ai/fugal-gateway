"""Venice E2EE: the protocol's crypto, the attestation check, the status file
(fugal_gateway/attest/venice_e2ee.py).

The fixtures under tests/fixtures/venice_e2ee/2026-12-15 are real, recorded 2026-12-15 in
the owner-approved paid test: ``GET /api/v1/tee/attestation`` answers as received (gzip),
for ``e2ee-qwen3-8-27b`` (NEAR AI) and ``e2ee-kimi-k3-1-pro-p`` (Phala); two response
signatures (``GET /api/v1/tee/signature``); and one exchange made THROUGH the gateway's
adapter (exchange-*.json: the encrypted requests, the raw answers and the throwaway client
keys that open them). DCAP is a stand-in here (it needs Intel collateral over the network);
the quote parsing is the copy of the subnet's offsets in test_saygm.Blocks, and with the
subnet package installed the last verification test runs the real building blocks.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from fugal_gateway.attest import venice_e2ee as e2ee
from tests.attest.test_saygm import Blocks

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests" / "fixtures" / "venice_e2ee" / "2026-12-15"
QWEN = "e2ee-qwen3-8-27b"
KIMI = "e2ee-kimi-k3-1-pro-p"


def raw_attestation(name: str) -> bytes:
    return gzip.decompress((FIX / f"attestation-{name.removeprefix('e2ee-')}.json.gz").read_bytes())


def doc_of(name: str) -> dict:
    return json.loads(raw_attestation(name))


def check(doc: dict | bytes, model: str, *, nonce: bytes | None = None, blocks=None):
    d = json.loads(doc) if isinstance(doc, bytes) else doc
    n = nonce if nonce is not None else bytes.fromhex(d["nonce"])
    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return e2ee.verify_attestation(raw, n, model, blocks or Blocks(), "https://pccs.test")


# --------------------------------------------------------------- keccak and keys


def test_keccak256_vectors():
    assert e2ee.keccak256(b"").hex() == (
        "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    )
    assert e2ee.keccak256(b"abc").hex() == (
        "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    )
    # Across the 136-byte rate boundary.
    assert len({e2ee.keccak256(b"x" * n) for n in (135, 136, 137, 272)}) == 4


@pytest.mark.parametrize("model", [QWEN, KIMI])
def test_the_recorded_keys_hash_to_their_signing_address(model):
    d = doc_of(model)
    key = e2ee.model_key(d.get("signing_key") or d["signing_public_key"])
    assert e2ee.eth_address(key) == d["signing_address"].lower()


def test_model_key_forms():
    priv = ec.generate_private_key(ec.SECP256K1())
    full = e2ee.point_bytes(priv.public_key()).hex()
    assert e2ee.point_bytes(e2ee.model_key(full)) == bytes.fromhex(full)
    assert e2ee.point_bytes(e2ee.model_key(full[2:])) == bytes.fromhex(full)  # bare x || y
    assert e2ee.point_bytes(e2ee.model_key("0x" + full)) == bytes.fromhex(full)
    for bad in ("", "zz", full[:-2], "05" + full[2:], "04" + "00" * 64, 7, None):
        with pytest.raises(e2ee.E2EEError):
            e2ee.model_key(bad)


def test_encrypt_opens_only_with_the_model_key_and_replies_only_with_the_client_key():
    tee = ec.generate_private_key(ec.SECP256K1())
    sealed = e2ee.encrypt("hello, enclave", tee.public_key())
    assert e2ee.looks_encrypted(sealed) and "hello" not in sealed
    assert len(sealed) == e2ee.MIN_CIPHERTEXT_HEX + 2 * len("hello, enclave")
    assert e2ee._open(sealed, tee) == "hello, enclave"  # the TEE's side
    with pytest.raises(e2ee.E2EEError):
        e2ee._open(sealed, ec.generate_private_key(ec.SECP256K1()))
    client = e2ee.ClientKey()
    reply = e2ee.encrypt("hi back", e2ee.model_key(client.public_hex))
    assert client.decrypt(reply) == "hi back"
    assert "private" in repr(client) and client.public_hex not in repr(client)
    tampered = reply[:-2] + ("00" if reply[-2:] != "00" else "11")
    for bad in (tampered, "plain text", reply[:100]):
        with pytest.raises(e2ee.E2EEError):
            client.decrypt(bad)


def test_the_recorded_real_answers_open_with_their_client_keys():
    ex = json.loads((FIX / "exchange-qwen3-8-27b.json").read_text())
    stream, whole = ex["calls"]
    k_stream, k_whole = (
        e2ee.ClientKey(ec.derive_private_key(int(h, 16), ec.SECP256K1())) for h in ex["client_keys"]
    )
    assert stream["headers"]["x-venice-tee-client-pub-key"] == k_stream.public_hex
    text, thought = "", ""
    for line in stream["response"].splitlines():
        if not line.startswith("data: ") or line.endswith("[DONE]"):
            continue
        for c in json.loads(line[6:]).get("choices") or []:
            d = c.get("delta") or {}
            if d.get("content"):
                text += k_stream.decrypt(d["content"])
            if d.get("reasoning_content"):
                thought += k_stream.decrypt(d["reasoning_content"])
    assert text.strip() == "ORCHID" and thought
    msg = json.loads(whole["response"])["choices"][0]["message"]
    assert k_whole.decrypt(msg["content"]).strip() == "ORCHID"
    # Every role's content left the gateway as ciphertext, assistant included.
    for call in (stream, whole):
        for m in json.loads(call["request"])["messages"]:
            assert e2ee.looks_encrypted(m["content"]), m["role"]
        assert "ORCHID" not in call["request"]


def test_the_recorded_signatures_verify_against_the_attested_keys():
    sigs = json.loads((FIX / "signatures.json").read_text())
    for name, s in sigs.items():
        key = e2ee.model_key(s["signing_key"])
        assert e2ee.eth_address(key) == s["signing_address"] == s["signature_address"], name
        assert e2ee.signature_ok(s["text"], s["signature"], key), name
        assert not e2ee.signature_ok(s["text"] + " ", s["signature"], key), name
        assert not e2ee.signature_ok(s["text"], s["signature"][:-4], key), name
        other = ec.generate_private_key(ec.SECP256K1()).public_key()
        assert not e2ee.signature_ok(s["text"], s["signature"], other), name


# --------------------------------------------------------------- attestation


@pytest.mark.parametrize("model,provider", [(QWEN, "near-ai"), (KIMI, "phala")])
def test_the_recorded_attestations_verify(model, provider):
    blocks = Blocks()
    v = check(raw_attestation(model), model, blocks=blocks)
    assert v.ok, v.reason
    assert v.tee_provider == provider and v.gpus == 8 and v.gpu_arch in ("HOPPER", "BLACKWELL")
    assert v.signing_address == doc_of(model)["signing_address"].lower()
    assert blocks.dcap_calls == 1


def _nonce_swapped(d: dict, nonce: bytes) -> dict:
    d = dict(d)
    d["nonce"] = nonce.hex()
    payload = json.loads(d["nvidia_payload"])
    payload["nonce"] = nonce.hex()
    for e in payload["evidence_list"]:
        e["nonce"] = nonce.hex()
    d["nvidia_payload"] = json.dumps(payload)
    return d


def _with(model: str, **change) -> dict:
    d = doc_of(model)
    d.update(change)
    return d


@pytest.mark.parametrize(
    "doc,model,nonce,reason",
    [
        (lambda: doc_of(QWEN), KIMI, None, e2ee.R_MODEL),
        (lambda: doc_of(QWEN), QWEN, b"\1" * 32, e2ee.R_NONCE),
        (lambda: _with(QWEN, verified=False), QWEN, None, e2ee.R_NOT_VERIFIED),
        (lambda: _with(QWEN, tee_hardware="amd-sev"), QWEN, None, e2ee.R_NOT_TDX),
        (lambda: _with(QWEN, signing_address="0x" + "11" * 20), QWEN, None, e2ee.R_ADDRESS),
        (lambda: _with(QWEN, signing_key="04" + "00" * 64), QWEN, None, e2ee.R_KEY),
        (lambda: _with(QWEN, signing_algo="ed25519"), QWEN, None, e2ee.R_KEY),
        # signing_key and signing_public_key disagree: refused, whichever is the real one.
        (lambda: _with(QWEN, signing_public_key=doc_of(KIMI)["signing_public_key"]), QWEN,
         None, e2ee.R_KEY),
        (lambda: _with(QWEN, intel_quote="not a quote"), QWEN, None, e2ee.R_MALFORMED),
        (lambda: _with(QWEN, intel_quote="00" * 10), QWEN, None, e2ee.R_QUOTE),
        # A fresh nonce the quote was not made for: the report data no longer binds.
        (lambda: _nonce_swapped(doc_of(QWEN), b"\2" * 32), QWEN, b"\2" * 32,
         e2ee.R_REPORT_DATA),
        (lambda: _with(QWEN, gpu_evidence_omitted=True), QWEN, None, e2ee.R_GPU),
        (lambda: _with(QWEN, nvidia_payload="{}"), QWEN, None, e2ee.R_GPU),
        (lambda: _with(QWEN, nvidia_payload=json.dumps(
            {**json.loads(doc_of(QWEN)["nvidia_payload"]), "evidence_list": []})), QWEN, None,
         e2ee.R_GPU),
    ],
)  # fmt: skip
def test_each_check_refuses(doc, model, nonce, reason):
    v = check(doc(), model, nonce=nonce)
    assert not v.ok and v.reason == reason and not v.unverifiable


def test_a_gpu_whose_evidence_names_another_nonce_is_refused():
    d = doc_of(QWEN)
    payload = json.loads(d["nvidia_payload"])
    payload["evidence_list"][3]["nonce"] = "ab" * 32
    d["nvidia_payload"] = json.dumps(payload)
    assert check(d, QWEN).reason == e2ee.R_GPU


def test_debug_and_dcap_failures():
    assert check(doc_of(QWEN), QWEN, blocks=Blocks(debug=True)).reason == e2ee.R_DEBUG
    assert check(doc_of(QWEN), QWEN, blocks=Blocks(dcap=False)).reason == e2ee.R_DCAP
    assert check(doc_of(QWEN), QWEN, blocks=Blocks(dcap_raises=OSError())).reason == e2ee.R_DCAP
    v = check(doc_of(QWEN), QWEN, blocks=Blocks(dcap_raises=Blocks.CollateralUnavailable()))
    assert v.reason == e2ee.R_COLLATERAL and v.unverifiable


def test_a_base64_quote_is_read_too():
    d = doc_of(KIMI)
    d["intel_quote"] = base64.b64encode(bytes.fromhex(d["intel_quote"])).decode()
    assert check(d, KIMI).ok


def test_real_subnet_blocks_agree_on_the_fixtures(monkeypatch):
    """With the subnet package installed (the control environment), the real quote parsing
    gives the same verdicts. DCAP is stubbed: it needs the network."""
    pytest.importorskip("fugal_subnet.tee.attestation")
    pytest.importorskip("dcap_qvl")
    from fugal_gateway.attest import saygm

    blocks = saygm.load_blocks()
    monkeypatch.setattr(blocks, "verify_dcap", lambda q, pccs_url=None: True)
    for model in (QWEN, KIMI):
        v = check(raw_attestation(model), model, blocks=blocks)
        assert v.ok and v.compose_hash and v.app_id, model


# --------------------------------------------------------------- status file


def ok(model=QWEN) -> e2ee.Verdict:
    return check(raw_attestation(model), model)


def test_status_transitions():
    first = e2ee.next_entry(None, ok(), 1000)
    assert first["verified_at"] == 1000 and first["signing_key"].startswith("04")
    flaky = e2ee.next_entry(first, e2ee.Verdict(False, e2ee.R_UNREACHABLE, True), 1300)
    assert flaky["signing_key"] == first["signing_key"] and flaky["verified_at"] == 1000
    assert flaky["last_reason"] == e2ee.R_UNREACHABLE and flaky["checked_at"] == 1300
    bad = e2ee.next_entry(flaky, e2ee.Verdict(False, e2ee.R_DCAP), 1600)
    assert bad["signing_key"] is None and bad["verified_at"] is None


def write(tmp_path, entries: dict, **top) -> str:
    path = str(tmp_path / "venice-e2ee.json")
    doc = {"version": 1, "supplier_id": "venice", "host": "api.venice.ai", "models": entries}
    doc.update(top)
    e2ee.write_status(path, doc)
    return path


def test_reader_hands_out_a_key_only_while_fresh(tmp_path):
    now = [10_000.0]
    path = write(tmp_path, {QWEN: e2ee.next_entry(None, ok(), 10_000)})
    r = e2ee.StatusReader(path, max_age_s=900, clock=lambda: now[0], reread_s=0)
    k = r.key_for(QWEN)
    assert k is not None and k.key_hex == ok().signing_key
    assert r.key_for(KIMI) is None
    now[0] = 10_900
    assert r.key_for(QWEN) is not None
    now[0] = 10_901
    assert r.key_for(QWEN) is None
    now[0] = 9_000  # from the future: not trusted either
    assert r.key_for(QWEN) is None
    assert oct(os.stat(path).st_mode & 0o777) == "0o644"


def test_reader_refuses_a_key_its_file_does_not_tie_to_its_address(tmp_path):
    entry = e2ee.next_entry(None, ok(), 10_000)
    entry["signing_key"] = ok(KIMI).signing_key  # another model's key, same address
    path = write(tmp_path, {QWEN: entry})
    r = e2ee.StatusReader(path, clock=lambda: 10_000, reread_s=0)
    assert r.key_for(QWEN) is None


@pytest.mark.parametrize(
    "content", ["", "{", "[]", '{"version": 2, "supplier_id": "venice", "models": {}}']
)
def test_reader_treats_a_bad_file_as_no_key(tmp_path, content):
    path = tmp_path / "s.json"
    path.write_text(content)
    assert e2ee.StatusReader(str(path), reread_s=0).key_for(QWEN) is None
    assert e2ee.StatusReader(str(tmp_path / "missing.json"), reread_s=0).key_for(QWEN) is None


def test_health_shows_each_model(tmp_path):
    path = write(tmp_path, {QWEN: e2ee.next_entry(None, ok(), 10_000)})
    h = e2ee.StatusReader(path, clock=lambda: 10_000, reread_s=0).health([QWEN, KIMI])
    assert h["models"][QWEN]["attested"] is True and h["models"][KIMI]["attested"] is False
    assert "signing_key" not in json.dumps(h)


# --------------------------------------------------------------- refresh


def venice_mock(answers: dict, seen: list) -> httpx.AsyncClient:
    """Venice's attestation endpoint, answering each model from ``answers`` (bytes or an
    HTTP status)."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        a = answers[request.url.params["model"]]
        if isinstance(a, int):
            return httpx.Response(a, json={"error": "x"})
        return httpx.Response(200, content=a)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_refresh_writes_the_status_and_keeps_a_key_through_our_own_failure(
    tmp_path, monkeypatch
):
    path = str(tmp_path / "status.json")
    nonce = bytes.fromhex(doc_of(QWEN)["nonce"])
    monkeypatch.setattr(e2ee.secrets, "token_bytes", lambda n: nonce)
    seen: list[httpx.Request] = []
    client = venice_mock({QWEN: raw_attestation(QWEN)}, seen)
    v = await e2ee.refresh(
        [QWEN],
        status_path=path,
        read_key=lambda: "sk-test",
        blocks=Blocks(),
        pccs_url="https://pccs.test",
        client=client,
        now=lambda: 5000,
    )
    assert v[QWEN].ok
    assert seen[0].url.path == "/api/v1/tee/attestation"
    assert seen[0].url.params["nonce"] == nonce.hex()
    assert seen[0].headers["authorization"] == "Bearer sk-test"
    st = e2ee.read_status(path)
    assert st["models"][QWEN]["verified_at"] == 5000
    # Venice down: the key stays (it ages out on its own) ...
    client = venice_mock({QWEN: 503}, seen)
    v = await e2ee.refresh(
        [QWEN], status_path=path, read_key=lambda: "k", blocks=Blocks(), pccs_url=None,
        client=client, now=lambda: 5300,
    )  # fmt: skip
    assert v[QWEN].unverifiable
    st = e2ee.read_status(path)["models"][QWEN]
    assert st["verified_at"] == 5000 and st["signing_key"]
    # ... a definite failure withdraws it.
    client = venice_mock({QWEN: raw_attestation(KIMI)}, seen)
    v = await e2ee.refresh(
        [QWEN], status_path=path, read_key=lambda: "k", blocks=Blocks(), pccs_url=None,
        client=client, now=lambda: 5600,
    )  # fmt: skip
    assert v[QWEN].reason == e2ee.R_MODEL
    assert e2ee.read_status(path)["models"][QWEN]["signing_key"] is None


async def test_refresh_without_a_key_attests_nothing(tmp_path):
    seen: list = []
    v = await e2ee.refresh(
        [QWEN], status_path=str(tmp_path / "s.json"), read_key=lambda: "", blocks=Blocks(),
        pccs_url=None, client=venice_mock({}, seen), now=lambda: 1,
    )  # fmt: skip
    assert not v[QWEN].ok and not seen
