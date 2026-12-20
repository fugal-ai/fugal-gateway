import json

import pytest
import sr25519

from fugal_gateway.chain import keys
from fugal_gateway.contracts.types import Principal, PrincipalKind
from fugal_gateway.credits.grants import StakeConfig
from fugal_gateway.credits.stake import (
    LinkError,
    NonceStore,
    WalletLinker,
    issue_challenge,
    parse_signature,
    verify_response,
)
from tests.fakes.supabase import LINK_WALLET, FakeSupabase

SECRET = "link-secret-FAKE"
ALICE_UID = "00000000-0000-0000-0000-00000000a11c"
BOB_UID = "00000000-0000-0000-0000-0000000000b0"
NOW = 1_800_000_000


def pair(seed: int):
    pub, sec = sr25519.pair_from_seed(bytes([seed]) * 32)
    return keys.ss58_encode(pub), (pub, sec)


CK, KP = pair(3)
OTHER_CK, OTHER_KP = pair(4)


def sign(kp, message: str, *, wrapped: bool = False) -> str:
    data = message.encode()
    if wrapped:
        data = b"<Bytes>" + data + b"</Bytes>"
    return "0x" + sr25519.sign(kp, data).hex()


def challenge(user=ALICE_UID, coldkey=CK, now=NOW, ttl=600):
    return issue_challenge(user, coldkey, secret=SECRET, now=now, ttl_s=ttl)


def verify(message, sig, user=ALICE_UID, coldkey=CK, now=NOW + 1):
    return verify_response(message, sig, user_id=user, coldkey=coldkey, secret=SECRET, now=now)


# ------------------------------------------------------------------- pure functions


def test_message_names_user_coldkey_nonce_expiry_and_is_shell_safe():
    c = challenge()
    assert ALICE_UID in c.message and CK in c.message and c.nonce in c.message
    assert "Expires: 2027-01-15T08:10:00Z" in c.message
    assert "'" not in c.message and '"' not in c.message
    cmd = c.as_json()["btcli_command"]
    # btcli 11.3.8: --wallet (global), coldkey by default (no --no-use-hotkey), --json
    assert cmd == f"btcli wallet sign --wallet YOUR_WALLET --message '{c.message}' --json"
    assert "<" not in cmd and ">" not in cmd and "--wallet-name" not in cmd
    assert "free" not in c.message.lower()
    assert "costs nothing and moves no funds" in c.message


def test_raw_signature_verifies():
    c = challenge()
    proof = verify(c.message, sign(KP, c.message))
    assert (proof.user_id, proof.coldkey, proof.nonce) == (ALICE_UID, CK, c.nonce)
    assert proof.signature_hex.startswith("0x") and len(proof.signature_hex) == 130


def test_wallet_wrapped_signature_verifies():
    c = challenge()
    assert verify(c.message, sign(KP, c.message, wrapped=True)).coldkey == CK


def test_expired_challenge_refused():
    c = challenge(ttl=60)
    sig = sign(KP, c.message)
    verify(c.message, sig, now=NOW + 59)
    with pytest.raises(LinkError) as e:
        verify(c.message, sig, now=NOW + 60)
    assert e.value.code == "expired"


def test_wrong_user_refused():
    # Alice's signed challenge cannot link her coldkey to Bob's account.
    c = challenge()
    with pytest.raises(LinkError) as e:
        verify(c.message, sign(KP, c.message), user=BOB_UID)
    assert e.value.code == "wrong_user" and e.value.status == 403


def test_wrong_coldkey_refused():
    c = challenge()
    with pytest.raises(LinkError) as e:
        verify(c.message, sign(KP, c.message), coldkey=OTHER_CK)
    assert e.value.code == "wrong_coldkey"


def test_signature_from_another_key_refused():
    c = challenge()
    with pytest.raises(LinkError) as e:
        verify(c.message, sign(OTHER_KP, c.message))
    assert e.value.code == "bad_signature"


def test_edited_or_forged_message_refused():
    c = challenge()
    # Push the expiry out: the HMAC tag no longer matches.
    edited = c.message.replace("2027-01-15T08:10:00Z", "2099-01-01T00:00:00Z")
    with pytest.raises(LinkError) as e:
        verify(edited, sign(KP, edited))
    assert e.value.code == "bad_challenge"
    forged = issue_challenge(ALICE_UID, CK, secret="attacker", now=NOW)
    with pytest.raises(LinkError) as e:
        verify(forged.message, sign(KP, forged.message))
    assert e.value.code == "bad_challenge"
    with pytest.raises(LinkError):
        verify("please link me", sign(KP, "please link me"))


def test_other_site_refused():
    c = issue_challenge(ALICE_UID, CK, secret=SECRET, now=NOW, host="evil.example")
    with pytest.raises(LinkError) as e:
        verify(c.message, sign(KP, c.message))
    assert e.value.code == "bad_challenge"


@pytest.mark.parametrize("bad", ["", "not-an-address", CK[:-1], 5, None])
def test_bad_coldkey_refused(bad):
    with pytest.raises(LinkError) as e:
        issue_challenge(ALICE_UID, bad, secret=SECRET, now=NOW)  # type: ignore[arg-type]
    assert e.value.code == "bad_address"


def test_parse_signature_accepts_what_users_paste():
    raw = sr25519.sign(KP, b"x")
    h = raw.hex()
    assert parse_signature(h) == raw
    assert parse_signature("0x" + h) == raw
    assert parse_signature(h[:64] + "\n  " + h[64:]) == raw
    assert parse_signature(json.dumps({"signed_message": h, "signer_address": CK})) == raw
    assert parse_signature("01" + h) == raw
    for bad in ("zz", h[:-2], "02" + h, "{", 5, "x" * 3000, '{"signer_address": "x"}'):
        with pytest.raises(LinkError):
            parse_signature(bad)


def test_parse_signature_takes_the_whole_btcli_json_output_as_pasted():
    """``btcli wallet sign ... --json`` prints an indented object (rich's print_json);
    pasted whole, with its line breaks, or with the long hex wrapped by the terminal."""
    raw = sr25519.sign(KP, b"x")
    h = raw.hex()
    pasted = json.dumps({"signed_message": h, "signer_address": CK}, indent=2) + "\n"
    assert "\n" in pasted.strip()
    assert parse_signature(pasted) == raw
    wrapped = pasted.replace(h, h[:70] + "\n" + h[70:])
    assert parse_signature(wrapped) == raw


def test_parse_signature_takes_a_bare_hex_signature():
    raw = sr25519.sign(KP, b"x")
    assert parse_signature(raw.hex()) == raw
    assert parse_signature("  0x" + raw.hex() + "\n") == raw


def test_a_challenge_signed_from_the_btcli_json_output_links():
    c = challenge()
    sig = sign(KP, c.message)[2:]
    out = json.dumps({"signed_message": sig, "signer_address": CK}, indent=2)
    assert verify(c.message, out).coldkey == CK


def test_nonce_store_single_use_and_expiry():
    ns = NonceStore()
    assert ns.consume("n1", expires_at=100, now=0)
    assert not ns.consume("n1", expires_at=100, now=1)
    ns.release("n1")
    assert ns.consume("n1", expires_at=100, now=2)
    assert ns.consume("n2", expires_at=50, now=2)
    assert ns.consume("n3", expires_at=200, now=60)  # n2 is pruned once expired
    assert "n2" not in ns._used


# ------------------------------------------------------------------- handlers


ALICE = Principal(user_id=ALICE_UID, kind=PrincipalKind.SUPABASE)
BOB = Principal(user_id=BOB_UID, kind=PrincipalKind.API_KEY, key_id="k")


class Clock:
    def __init__(self, t: float = NOW) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def env():
    sb = FakeSupabase()
    clock = Clock()
    async with sb.client() as client:
        from fugal_gateway.billing.supabase import SupabaseRest

        linker = WalletLinker(
            SupabaseRest(client, sb.config()), StakeConfig(link_secret=SECRET), clock=clock
        )
        yield sb, linker, clock


async def test_handler_links_and_stores_the_proof(env):
    sb, linker, _ = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    sig = sign(KP, c["message"], wrapped=True)
    out = await linker.verify(ALICE, {"coldkey": CK, "message": c["message"], "signature": sig})
    assert out == {"linked": True, "coldkey": CK, "user_id": ALICE_UID}
    uid, msg, stored_sig = sb.links[CK]
    assert uid == ALICE_UID and msg == c["message"]
    assert keys.verify_sr25519(CK, msg.encode(), stored_sig)  # anyone can re-verify


async def test_handler_refuses_replay(env):
    sb, linker, _ = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    body = {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
    await linker.verify(ALICE, body)
    with pytest.raises(LinkError) as e:
        await linker.verify(ALICE, body)
    assert e.value.code == "replayed"
    assert len(sb.calls_to(LINK_WALLET)) == 1


async def test_handler_refuses_a_challenge_replayed_by_another_user(env):
    sb, linker, _ = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    body = {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
    with pytest.raises(LinkError) as e:
        await linker.verify(BOB, body)
    assert e.value.code == "wrong_user"
    assert sb.links == {}


async def test_handler_expiry(env):
    sb, linker, clock = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    clock.t += 601
    with pytest.raises(LinkError) as e:
        await linker.verify(
            ALICE, {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
        )
    assert e.value.code == "expired"


async def test_handler_coldkey_taken_by_another_account(env):
    sb, linker, _ = env
    sb.add_link(BOB_UID, CK)
    c = linker.challenge(ALICE, {"coldkey": CK})
    with pytest.raises(LinkError) as e:
        await linker.verify(
            ALICE, {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
        )
    assert (e.value.status, e.value.code) == (409, "coldkey_taken")


async def test_handler_transient_failure_gives_the_nonce_back(env):
    sb, linker, _ = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    body = {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
    sb.fail(LINK_WALLET, 503)
    with pytest.raises(LinkError) as e:
        await linker.verify(ALICE, body)
    assert e.value.status == 503
    sb.heal()
    assert (await linker.verify(ALICE, body))["linked"] is True


async def test_challenges_from_a_restarted_process_with_a_random_secret_fail(env):
    sb, linker, clock = env
    c = linker.challenge(ALICE, {"coldkey": CK})
    other = WalletLinker(linker.rest, StakeConfig(), clock=clock)  # random secret
    with pytest.raises(LinkError) as e:
        await other.verify(
            ALICE, {"coldkey": CK, "message": c["message"], "signature": sign(KP, c["message"])}
        )
    assert e.value.code == "bad_challenge"
