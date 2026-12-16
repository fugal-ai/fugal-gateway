"""The manifest key: read from a file, never shown, and what its signatures prove."""

from __future__ import annotations

import base64
import hashlib
import logging
import pickle

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError, key_id_for, verify_b64

from .helpers import TEST_SEED

MESSAGE = b'{"epoch_id":"e00000010","schema":"fugal.inference.manifest/1"}'


def pem_of(seed: bytes) -> bytes:
    return Ed25519PrivateKey.from_private_bytes(seed).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def secrets_of(seed: bytes) -> list[str]:
    """Every spelling of the private key that must never show up anywhere."""
    pem_body = "".join(pem_of(seed).decode().strip().splitlines()[1:-1])
    return [seed.hex(), seed.hex().upper(), base64.b64encode(seed).decode(), pem_body]


@pytest.mark.parametrize("form", ["raw", "hex", "hex_newline", "pem"])
def test_every_file_form_gives_the_same_key(tmp_path, form):
    content = {
        "raw": TEST_SEED,
        "hex": TEST_SEED.hex().encode(),
        "hex_newline": TEST_SEED.hex().encode() + b"\n",
        "pem": pem_of(TEST_SEED),
    }[form]
    path = tmp_path / "k"
    path.write_bytes(content)
    path.chmod(0o600)
    signer = ArtifactSigner.from_file(path)
    expected_public = (
        Ed25519PrivateKey.from_private_bytes(TEST_SEED)
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    assert signer.public_key == expected_public
    assert signer.public_key_hex == expected_public.hex()


def test_key_id_is_16_hex_of_sha256_of_the_raw_public_key(signer):
    assert signer.key_id == hashlib.sha256(signer.public_key).hexdigest()[:16]
    assert signer.key_id == key_id_for(signer.public_key)
    assert len(signer.key_id) == 16
    with pytest.raises(ValueError):
        key_id_for(b"short")


def test_signature_is_base64_of_64_bytes_and_verifies(signer):
    sig = signer.sign_b64(MESSAGE)
    assert len(base64.b64decode(sig, validate=True)) == 64
    assert sig == base64.b64encode(signer.sign(MESSAGE))  # standard alphabet, padded
    assert len(sig) == 88 and sig.endswith(b"==") and b"\n" not in sig
    assert verify_b64(signer.public_key, MESSAGE, sig)
    assert verify_b64(signer.public_key, MESSAGE, sig.decode())
    assert signer.sign_b64(MESSAGE) == sig  # deterministic: a re-run gives the same file


def test_signature_fails_on_any_changed_byte_of_the_message(signer):
    sig = signer.sign_b64(MESSAGE)
    for i in range(len(MESSAGE)):
        for bit in (0x01, 0x80):
            changed = bytearray(MESSAGE)
            changed[i] ^= bit
            assert not verify_b64(signer.public_key, bytes(changed), sig), i
    assert not verify_b64(signer.public_key, MESSAGE + b"\n", sig)
    assert not verify_b64(signer.public_key, MESSAGE[:-1], sig)


def test_signature_fails_on_any_changed_byte_of_the_signature(signer):
    raw = signer.sign(MESSAGE)
    for i in range(len(raw)):
        changed = bytearray(raw)
        changed[i] ^= 0x01
        assert not verify_b64(signer.public_key, MESSAGE, base64.b64encode(bytes(changed))), i


def test_signature_fails_for_another_key_and_for_sloppy_base64(signer, tmp_path):
    other_path = tmp_path / "other"
    other_path.write_bytes(hashlib.sha256(b"another test key").digest())
    other = ArtifactSigner.from_file(other_path)
    sig = signer.sign_b64(MESSAGE)
    assert not verify_b64(other.public_key, MESSAGE, sig)
    assert not verify_b64(signer.public_key, MESSAGE, sig + b"\n")
    assert not verify_b64(signer.public_key, MESSAGE, sig.rstrip(b"="))
    assert not verify_b64(signer.public_key, MESSAGE, base64.urlsafe_b64encode(b"\xff" * 64))
    assert not verify_b64(b"not a key", MESSAGE, sig)


def test_there_is_no_way_to_pass_the_key_inline():
    with pytest.raises(SigningKeyError):
        ArtifactSigner(TEST_SEED)  # type: ignore[arg-type]
    with pytest.raises(SigningKeyError):
        ArtifactSigner.from_file(TEST_SEED)  # type: ignore[arg-type]  # bytes are not a path
    with pytest.raises(SigningKeyError):
        ArtifactSigner.from_file("")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        TEST_SEED[:31],
        TEST_SEED + b"\x00",
        TEST_SEED.hex().encode()[:-1] + b"g",  # 64 characters, not hex
        b"-----BEGIN PRIVATE KEY-----\n"
        + base64.b64encode(TEST_SEED)
        + b"\n-----END PRIVATE KEY-----\n",
        b"x" * 10_000,
    ],
)
def test_a_bad_key_file_is_refused_without_echoing_it(tmp_path, content, caplog):
    path = tmp_path / "bad.key"
    path.write_bytes(content)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(SigningKeyError) as err:
        ArtifactSigner.from_file(path)
    shown = str(err.value) + repr(err.value) + caplog.text
    assert str(path) in str(err.value)
    for secret in secrets_of(TEST_SEED) + [TEST_SEED.hex()[:-1]]:
        assert secret not in shown
    # No chained exception is shown with it either.
    assert err.value.__cause__ is None
    assert err.value.__context__ is None or err.value.__suppress_context__


def test_a_key_of_another_kind_is_refused(tmp_path):
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path / "ec.pem"
    path.write_bytes(pem)
    with pytest.raises(SigningKeyError, match="not an ed25519 key"):
        ArtifactSigner.from_file(path)


def test_a_missing_key_file_names_the_path_only(tmp_path):
    with pytest.raises(SigningKeyError, match="cannot read"):
        ArtifactSigner.from_file(tmp_path / "nope.key")


def test_the_key_is_not_in_repr_str_or_pickle_or_logs(key_file, caplog):
    caplog.set_level(logging.DEBUG)
    signer = ArtifactSigner.from_file(key_file)
    signer.sign_b64(MESSAGE)
    shown = repr(signer) + str(signer) + caplog.text + repr(vars(type(signer)).keys())
    for secret in secrets_of(TEST_SEED):
        assert secret not in shown
    assert signer.key_id in repr(signer)
    assert not hasattr(signer, "__dict__")  # nothing to dump by accident
    with pytest.raises(TypeError):
        pickle.dumps(signer)


def test_a_loosely_permissioned_key_file_is_warned_about(tmp_path, caplog):
    path = tmp_path / "loose.key"
    path.write_bytes(TEST_SEED)
    path.chmod(0o644)
    caplog.set_level(logging.WARNING)
    ArtifactSigner.from_file(path)
    assert "0600" in caplog.text
    for secret in secrets_of(TEST_SEED):
        assert secret not in caplog.text
