"""The sealed bundle (sealed_bundle.py): what may cross, how it is read, and where each
secret goes. A refusal never quotes a value."""

import ast
import json
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway import sealed_bundle as sb
from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError

SERVICE = "svc-CANARY-service-key-0001"
LINK = "link-CANARY-wallet-secret-0003"
VENICE = "venice-CANARY-key-0004"
OR_KEY = "sk-or-CANARY-router-key-0005"
OPS = "ops-CANARY-" + "a" * 40
LEDGER = (
    Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode()
)
VALUES = (SERVICE, LINK, VENICE, OR_KEY, OPS, LEDGER)


def doc(**over):
    d = {
        "supabase_service_key": SERVICE,
        "wallet_link_secret": LINK,
        "supplier_keys": {"venice": VENICE, "openrouter": OR_KEY},
        "ledger_signing_key": LEDGER,
        "operator_token": OPS,
        "acme_dns_token": "dns-CANARY-token-0006",
    }
    d.update(over)
    return {k: v for k, v in d.items() if v is not None}


@pytest.fixture(autouse=True)
def clean():
    sb.uninstall()
    yield
    sb.uninstall()


def refused(d, **kw):
    with pytest.raises(sb.BundleError) as e:
        sb.validate(d, **kw)
    text = str(e.value)
    for v in VALUES:
        assert v not in text  # a refusal names the field and the rule, never a value
    return text


# --------------------------------------------------------------------------- what may cross


def test_allowed_fields_are_exactly_the_reviewed_list():
    # Read from the source, as the relay's test does: adding a field is a failing test.
    tree = ast.parse(Path(sb.__file__).read_text(encoding="utf-8"))
    found = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "ALLOWED_FIELDS" for t in node.targets
        ):
            found = {e.value for e in node.value.args[0].elts}
    assert found == {
        "supabase_service_key",
        "wallet_link_secret",
        "supplier_keys",
        "ledger_signing_key",
        "operator_token",
        "acme_dns_token",
    }
    assert found == set(sb.ALLOWED_FIELDS)
    # The anon key is public: it is in the measured compose, never a secret field.
    assert "supabase_anon_key" not in found


def test_a_full_bundle_is_accepted_and_repr_shows_no_value():
    s = sb.validate(doc())
    assert s.env == {
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE,
        "FUGAL_WALLET_LINK_SECRET": LINK,
    }
    assert s.supplier_keys == {"venice": VENICE, "openrouter": OR_KEY}
    assert s.ledger_signing_key == LEDGER and s.acme_dns_token_present
    assert len(s.operator_token_sha256) == 64 and OPS not in s.operator_token_sha256
    for v in VALUES:
        assert v not in repr(s) and v not in s.describe()
    assert set(s.values()) == {SERVICE, LINK, VENICE, OR_KEY, LEDGER}


def test_the_least_bundle_is_the_service_key_and_the_operator_token():
    s = sb.validate({"supabase_service_key": SERVICE, "operator_token": OPS})
    assert s.env == {"FUGAL_SUPABASE_SERVICE_KEY": SERVICE} and s.supplier_keys == {}


@pytest.mark.parametrize(
    "bad, words",
    [
        (doc(base_url="https://elsewhere.test"), "unknown field"),
        (doc(FUGAL_GATEWAY_SUPPLIERS="/tmp/x.json"), "unknown field"),
        (doc(supabase_service_key=None), "missing"),
        (doc(operator_token=None), "missing"),
        (doc(schema="fugal-gateway-secrets/1"), "unknown field"),
        (doc(supabase_anon_key="anon-public-key-0002"), "unknown field"),
        (doc(openrouter_api_key=OR_KEY + "x"), "unknown field"),
        (doc(supplier_keys={}), "1 to"),
        (doc(supabase_service_key="short"), "supabase_service_key"),
        (doc(supabase_service_key=SERVICE + "\n"), "supabase_service_key"),
        (doc(supabase_service_key="has space in it"), "supabase_service_key"),
        (doc(supplier_keys=["venice"]), "supplier_keys"),
        (doc(supplier_keys={"Venice!": VENICE}), "not one"),
        (doc(supplier_keys={"venice": 12345678}), "supplier_keys[venice]"),
        (doc(ledger_signing_key="not a key at all"), "ledger_signing_key"),
        (doc(operator_token="too-short-token"), "operator_token"),
        (doc(supplier_keys={"venice": SERVICE}), "same secret"),
    ],
)
def test_refusals_name_the_field_never_the_value(bad, words):
    assert words in refused(bad)


def test_a_supplier_key_must_be_for_a_baked_supplier_when_the_list_is_on():
    assert sb.validate(doc(), baked_suppliers={"venice", "openrouter", "saygm"})
    text = refused(doc(), baked_suppliers={"venice", "saygm"})
    assert "baked supplier list" in text and "openrouter" not in text.split("has")[0]


def test_a_field_sent_twice_is_refused():
    raw = b'{"supabase_service_key": "aaaaaaaaaa", "supabase_service_key": "bbbbbbbbbb"}'
    with pytest.raises(sb.BundleError, match="twice"):
        sb.parse(raw)
    with pytest.raises(sb.BundleError, match="not JSON"):
        sb.parse(b"{not json")
    with pytest.raises(sb.BundleError, match="larger"):
        sb.parse(b" " * (sb.MAX_BUNDLE_BYTES + 1))


def test_the_ledger_key_is_read_from_memory_as_from_a_file(tmp_path):
    signer = ArtifactSigner.from_bytes(LEDGER.encode())
    path = tmp_path / "ledger.key"
    path.write_text(LEDGER)
    os.chmod(path, 0o600)
    assert signer.public_key == ArtifactSigner.from_file(path).public_key
    assert ArtifactSigner.from_bytes(b"ab" * 32).public_key  # 64 hex characters
    with pytest.raises(SigningKeyError):
        ArtifactSigner.from_bytes(b"nope")


# --------------------------------------------------------------------------- the files


def write(path: Path, d, mode=0o600):
    path.write_text(json.dumps(d))
    os.chmod(path, mode)
    return path


def test_read_bundle_reads_the_one_file_the_attest_service_writes(tmp_path):
    from fugal_gateway.attest import provision

    mem = tmp_path / "secrets"
    assert sb.read_bundle(str(mem / sb.BUNDLE_FILE)) is None
    store = provision.SecretStore(
        ("venice", "openrouter"), secrets_dir=str(mem), require_memory_fs=False
    )
    store.accept(doc())
    s = sb.read_bundle(str(mem / sb.BUNDLE_FILE), baked_suppliers={"venice", "openrouter"})
    assert s.source == str(mem / sb.BUNDLE_FILE)
    assert s.env["FUGAL_SUPABASE_SERVICE_KEY"] == SERVICE
    assert s.supplier_keys == {"venice": VENICE, "openrouter": OR_KEY}
    # The DNS token, alone, for the TLS front's lego; nothing else is written.
    assert sorted(p.name for p in mem.iterdir()) == [sb.ACME_TOKEN_FILE, sb.BUNDLE_FILE]
    assert (mem / sb.ACME_TOKEN_FILE).read_text() == "dns-CANARY-token-0006"
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in mem.iterdir())


def test_a_bundle_file_others_can_read_or_a_symlink_is_refused(tmp_path):
    loose = write(tmp_path / "loose.json", doc(), mode=0o644)
    with pytest.raises(sb.BundleError, match="readable by others"):
        sb.read_bundle(str(loose))
    real = write(tmp_path / "real.json", doc())
    (tmp_path / "link.json").symlink_to(real)
    with pytest.raises(sb.BundleError, match="symlink"):
        sb.read_bundle(str(tmp_path / "link.json"))
    (tmp_path / "dir.json").mkdir()
    with pytest.raises(sb.BundleError):
        sb.read_bundle(str(tmp_path / "dir.json"))


def test_wait_for_bundle_waits_then_refuses_with_a_sentence(tmp_path):
    mem = tmp_path / "mem.json"
    t = [0.0]
    naps = []

    def sleep(s):
        naps.append(s)
        t[0] += s
        if t[0] >= 4:
            write(mem, doc())

    s = sb.wait_for_bundle(str(mem), wait_s=30, sleep=sleep, clock=lambda: t[0])
    assert s.source == str(mem) and naps
    mem.unlink()
    t[0] = 0.0
    with pytest.raises(sb.BundleError, match="push the secrets first"):
        sb.wait_for_bundle(
            str(mem), wait_s=3, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0]
        )
    with pytest.raises(sb.BundleError, match="push the secrets first"):
        sb.wait_for_bundle(str(mem))  # no wait: refused at once
    # A bad bundle is refused at once, not waited out.
    write(mem, doc(extra="x"))
    with pytest.raises(sb.BundleError, match="unknown field"):
        sb.wait_for_bundle(str(mem), wait_s=1000, sleep=lambda s: pytest.fail("waited"))


def test_the_memory_copy_must_be_on_a_memory_filesystem(tmp_path):
    p = str(tmp_path / "mem.json")
    assert sb.memory_problem(p, fstype=lambda path: "tmpfs") is None
    assert "tmpfs" in sb.memory_problem(p, fstype=lambda path: "ext4")
    assert sb.memory_problem(p, fstype=lambda path: None)


# --------------------------------------------------------------------------- the process


def test_install_puts_env_secrets_in_the_environment_and_keeps_the_rest_in_memory():
    env = {"FUGAL_GATEWAY_JOURNAL": "/x"}
    assert sb.supplier_key("venice") is None and sb.ledger_signing_key() is None
    sb.install(sb.validate(doc()), env)
    assert env["FUGAL_SUPABASE_SERVICE_KEY"] == SERVICE
    assert env["FUGAL_WALLET_LINK_SECRET"] == LINK
    for v in (VENICE, OR_KEY, LEDGER, OPS):
        assert v not in env.values()  # never in the environment
    assert sb.supplier_key("venice") == VENICE
    assert sb.supplier_key("saygm") == ""  # installed, and no key: not the key file
    assert sb.ledger_signing_key() == LEDGER
    assert sb.operator_token_sha256() == sb.active().operator_token_sha256


@pytest.mark.parametrize(
    "name",
    [
        "FUGAL_SUPABASE_SERVICE_KEY",
        "OPENROUTER_API_KEY",
        "FUGAL_API_KEY",
        "FUGAL_GATEWAY_LEDGER_KEY_FILE",
        "FUGU_SUPABASE_SERVICE_KEY",
    ],
)
def test_a_secret_already_in_the_environment_is_refused(name):
    env = {name: "something-set-outside"}
    with pytest.raises(sb.BundleError, match=name):
        sb.install(sb.validate(doc()), env)
    assert sb.active() is None and "something-set-outside" == env[name]
