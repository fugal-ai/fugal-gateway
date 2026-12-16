"""btauth/1 verification against subtensor v493 docs/guides/signed-requests.mdx.

Every key here is generated from a throwaway seed; nothing real is signed."""

import hashlib

import pytest
import sr25519
from starlette.datastructures import Headers

from fugal_gateway.auth import btauth
from fugal_gateway.auth.btauth import (
    H_CRYPTO,
    H_HOTKEY,
    H_NONCE,
    H_RECEIVER,
    H_SIGNATURE,
    H_VERSION,
    BadSignature,
    BtauthVerifier,
    HotkeySigner,
    InMemoryNonceStore,
    MalformedAuth,
    NonceStoreFull,
    ReplayedRequest,
    StaleRequest,
    WrongReceiver,
)
from fugal_gateway.chain import keys
from fugal_gateway.contracts.types import PrincipalKind

NOW = 1_752_076_800_000_000_000  # the specification's vector nonce, as "now"
S = 1_000_000_000
BODY = b'{"prompt": "hello"}'
TARGET = "/generate?stream=false"

CUSTOMER = HotkeySigner.from_seed(bytes([11]) * 32)
OTHER = HotkeySigner.from_seed(bytes([12]) * 32)
SERVICE = HotkeySigner.from_seed(bytes([21]) * 32).ss58
OTHER_SERVICE = HotkeySigner.from_seed(bytes([22]) * 32).ss58


class Clock:
    def __init__(self, t: int = NOW) -> None:
        self.t = t

    def __call__(self) -> int:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def seen() -> list[str]:
    return []


@pytest.fixture
def v(clock, seen) -> BtauthVerifier:
    return BtauthVerifier(SERVICE, clock_ns=clock, on_verified=seen.append)


def signed(
    signer=CUSTOMER, *, method="POST", target=TARGET, body=BODY, receiver=SERVICE, nonce=NOW
):
    return signer.headers(
        method=method, target=target, body=body, receiver=receiver, nonce_ns=nonce
    )


def check(v, headers, *, method="POST", target=TARGET, body=BODY):
    return v.verify(headers, body, method=method, target=target)


# --------------------------------------------------------------------------- payload


def test_payload_matches_the_specification_vector():
    alice = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    bob = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
    assert hashlib.sha256(BODY).hexdigest() == (
        "341c57448e531310fbbe83f44cea2a5e838bd9e8a6b82b269f01d0dbbc23c3cc"
    )
    expected = (
        "btauth/1\nsr25519\nPOST\n/generate?stream=false\n"
        "341c57448e531310fbbe83f44cea2a5e838bd9e8a6b82b269f01d0dbbc23c3cc\n"
        "1752076800000000000\n"
        f"{alice}\n{bob}"
    ).encode()
    got = btauth.build_payload(
        method="post",
        target=TARGET,
        body=BODY,
        nonce=1752076800000000000,
        sender=alice,
        receiver=bob,
    )
    assert got == expected
    assert not got.endswith(b"\n")
    unbound = btauth.build_payload(
        method="POST", target=TARGET, body=BODY, nonce=1, sender=alice, receiver=None
    )
    assert unbound.split(b"\n")[-1] == b"-"


def test_target_from_scope_keeps_the_wire_form():
    scope = {"path": "/a b", "raw_path": b"/a%20b", "query_string": b"q=1"}
    assert btauth.target_from_scope(scope) == "/a%20b?q=1"
    assert btauth.target_from_scope({"path": "/x", "raw_path": b"/x", "query_string": b""}) == "/x"


# --------------------------------------------------------------------------- happy path


def test_valid_request_is_a_hotkey_principal(v, seen):
    p = check(v, signed())
    assert p.kind is PrincipalKind.HOTKEY
    assert p.user_id == CUSTOMER.ss58
    assert p.key_id is None
    assert seen == [CUSTOMER.ss58]


def test_header_names_are_case_insensitive(v):
    h = {k.lower(): val for k, val in signed().items()}
    assert check(v, h).user_id == CUSTOMER.ss58
    h2 = Headers({k.upper(): val for k, val in signed(nonce=NOW + 1).items()})
    assert check(v, h2).user_id == CUSTOMER.ss58


def test_signer_emits_the_specified_headers():
    h = signed()
    assert set(h) == {H_VERSION, H_HOTKEY, H_RECEIVER, H_NONCE, H_SIGNATURE}
    assert h[H_VERSION] == "1" and h[H_NONCE] == str(NOW)
    assert h[H_SIGNATURE].startswith("0x") and h[H_SIGNATURE] == h[H_SIGNATURE].lower()
    assert len(h[H_SIGNATURE]) == 2 + 128
    assert H_CRYPTO not in h  # omitted for sr25519
    assert "secret_key" not in repr(CUSTOMER)


def test_empty_body_and_get(v):
    h = signed(method="GET", target="/v1/models", body=b"")
    assert check(v, h, method="GET", target="/v1/models", body=b"").user_id == CUSTOMER.ss58


def test_method_is_compared_uppercase(v):
    h = signed(method="post")
    assert check(v, h, method="POST").user_id == CUSTOMER.ss58


# --------------------------------------------------------------------------- tampering


@pytest.mark.parametrize(
    "field,kw",
    [
        ("method", {"method": "PUT"}),
        ("path", {"target": "/generate?stream=true"}),
        ("path-decoded", {"target": "/generate%3Fstream=false"}),
        ("body", {"body": b'{"prompt": "hellO"}'}),
    ],
)
def test_tampered_request_fails_the_signature(v, field, kw):
    with pytest.raises(BadSignature):
        check(v, signed(), **kw)


def test_tampered_nonce_fails_the_signature(v):
    h = signed()
    h[H_NONCE] = str(NOW + 1)
    with pytest.raises(BadSignature):
        check(v, h)


def test_tampered_time_cannot_refresh_an_old_signature(v, clock):
    old = signed(nonce=NOW - 60 * S)
    with pytest.raises(StaleRequest):
        check(v, old)
    old[H_NONCE] = str(NOW)  # re-date it: now fresh, but the signature covered the old time
    with pytest.raises(BadSignature):
        check(v, old)


def test_tampered_sender_fails(v):
    h = signed()
    h[H_HOTKEY] = OTHER.ss58
    with pytest.raises(BadSignature):
        check(v, h)


def test_tampered_receiver_is_refused(v):
    h = signed(receiver=OTHER_SERVICE)
    h[H_RECEIVER] = SERVICE  # point it at us after signing for someone else
    with pytest.raises(BadSignature):
        check(v, h)


def test_signature_from_another_key_fails(v):
    h = signed()
    h[H_SIGNATURE] = signed(OTHER)[H_SIGNATURE]
    with pytest.raises(BadSignature):
        check(v, h)
    h[H_SIGNATURE] = "0x" + "00" * 64
    with pytest.raises(BadSignature):
        check(v, h)


# --------------------------------------------------------------------------- receiver


def test_request_for_another_service_is_refused(v):
    with pytest.raises(WrongReceiver):
        check(v, signed(receiver=OTHER_SERVICE))


def test_unbound_request_is_refused(v):
    with pytest.raises(WrongReceiver):
        check(v, signed(receiver=None))
    h = signed(receiver=None)
    h[H_RECEIVER] = "-"
    with pytest.raises(WrongReceiver):
        check(v, h)


def test_receiver_checked_before_freshness_and_signature(v):
    h = signed(receiver=OTHER_SERVICE, nonce=NOW - 3600 * S)
    h[H_SIGNATURE] = "0x" + "00" * 64
    with pytest.raises(WrongReceiver):
        check(v, h)


# --------------------------------------------------------------------------- freshness


def test_freshness_window_boundaries(v):
    assert check(v, signed(nonce=NOW - 10 * S))  # exactly max_age old: accepted
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW - 10 * S - 1))
    assert check(v, signed(nonce=NOW + 2 * S))  # exactly the allowed skew: accepted
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW + 2 * S + 1))


def test_expired_and_future_timestamps(v):
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW - 3600 * S))
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW + 60 * S))


def test_window_is_configurable(clock):
    v = BtauthVerifier(SERVICE, clock_ns=clock, max_age_s=60, allowed_skew_s=0)
    assert check(v, signed(nonce=NOW - 59 * S))
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW + 1))


def test_stale_signature_is_not_checked_and_not_stored(clock):
    store = InMemoryNonceStore(clock_ns=lambda: 0)
    v = BtauthVerifier(SERVICE, clock_ns=clock, nonce_store=store)
    with pytest.raises(StaleRequest):
        check(v, signed(nonce=NOW - 3600 * S))
    assert len(store) == 0


# --------------------------------------------------------------------------- replay


def test_replay_is_refused(v, seen):
    h = signed()
    check(v, h)
    with pytest.raises(ReplayedRequest):
        check(v, h)
    assert seen == [CUSTOMER.ss58]


def test_same_nonce_from_two_hotkeys_is_fine(v):
    check(v, signed(CUSTOMER))
    check(v, signed(OTHER))


def test_bad_signature_does_not_poison_the_store(clock):
    store = InMemoryNonceStore()
    v = BtauthVerifier(SERVICE, clock_ns=clock, nonce_store=store)
    forged = signed()
    forged[H_SIGNATURE] = "0x" + "00" * 64
    with pytest.raises(BadSignature):
        check(v, forged)
    assert len(store) == 0
    assert check(v, signed()).user_id == CUSTOMER.ss58  # the real one still gets in


def test_nonce_store_expires_and_is_bounded():
    t = [0]
    store = InMemoryNonceStore(max_entries=2, clock_ns=lambda: t[0])
    assert store.claim("a", 1000)
    assert not store.claim("a", 1000)
    assert store.claim("b", 1000)
    with pytest.raises(NonceStoreFull):  # full of live keys: fail closed, forget nothing
        store.claim("c", 1000)
    t[0] = 1001 * 1_000_000
    assert store.claim("c", 1000)  # a and b expired
    assert store.claim("a", 1000)
    assert len(store) == 2


def test_replay_store_keeps_keys_for_the_whole_window(clock):
    mono = [0]
    store = InMemoryNonceStore(clock_ns=lambda: mono[0])
    v = BtauthVerifier(SERVICE, clock_ns=clock, nonce_store=store)
    h = signed(nonce=NOW + 2 * S)  # signed at the edge of the future skew
    check(v, h)
    clock.t += 11 * S
    mono[0] += 11 * S  # 11 s later the nonce is 9 s old: still fresh, must still be held
    with pytest.raises(ReplayedRequest):
        check(v, h)


def test_custom_nonce_store_is_used(clock):
    class Shared:
        def __init__(self):
            self.keys = set()

        def claim(self, key, ttl_ms):
            assert ttl_ms > 0
            if key in self.keys:
                return False
            self.keys.add(key)
            return True

    shared = Shared()
    a = BtauthVerifier(SERVICE, clock_ns=clock, nonce_store=shared)
    b = BtauthVerifier(SERVICE, clock_ns=clock, nonce_store=shared)
    h = signed()
    check(a, h)
    with pytest.raises(ReplayedRequest):  # a second worker sharing the store
        check(b, h)


# --------------------------------------------------------------------------- shape


@pytest.mark.parametrize("missing", [H_VERSION, H_HOTKEY, H_NONCE, H_SIGNATURE])
def test_missing_header(v, missing):
    h = signed()
    del h[missing]
    with pytest.raises(MalformedAuth):
        check(v, h)


@pytest.mark.parametrize(
    "header,value",
    [
        (H_VERSION, "2"),
        (H_NONCE, "-5"),
        (H_NONCE, "0" + str(NOW)),  # leading zero: not canonical
        (H_NONCE, str(NOW) + ".0"),
        (H_NONCE, " " + str(NOW)),
        (H_HOTKEY, "not-an-address"),
        (H_SIGNATURE, "deadbeef"),
        (H_SIGNATURE, "0x" + "AB" * 64),  # must be lowercase
        (H_SIGNATURE, "00" * 64),  # must carry 0x
    ],
)
def test_malformed_values(v, header, value):
    h = signed()
    h[header] = value
    with pytest.raises(MalformedAuth):
        check(v, h)


@pytest.mark.parametrize("scheme", ["ed25519", "hashed", "hashed-ed25519", "sr25519", "rsa"])
def test_crypto_header_is_refused(v, scheme):
    # sr25519 omits the header; anything present conflicts with the trusted scheme.
    h = signed()
    h[H_CRYPTO] = scheme
    with pytest.raises(MalformedAuth):
        check(v, h)


def test_duplicate_header_is_refused(v):
    pairs = list(signed().items()) + [(H_HOTKEY.lower(), OTHER.ss58)]
    with pytest.raises(MalformedAuth):
        check(v, pairs)
    raw = [(k.lower().encode(), val.encode()) for k, val in pairs]
    with pytest.raises(MalformedAuth):
        check(v, Headers(raw=raw))


def test_other_network_address_is_malformed(v):
    h = signed()
    h[H_HOTKEY] = keys.ss58_encode(CUSTOMER.public_key, prefix=0)
    with pytest.raises(MalformedAuth):
        check(v, h)


def test_errors_are_auth_errors_with_statuses():
    for cls in (MalformedAuth, WrongReceiver, StaleRequest, ReplayedRequest, BadSignature):
        assert issubclass(cls, btauth.AuthError) and cls.status == 401
    assert NonceStoreFull.status == 503


def test_misconfigured_verifier():
    with pytest.raises(keys.KeyError_):
        BtauthVerifier("not-an-address")
    with pytest.raises(ValueError):
        BtauthVerifier(SERVICE, max_age_s=0)


# --------------------------------------------------------------------------- wallet form


def test_wallet_wrapped_signature_is_accepted(v):
    """The specification lets a verifier tolerate ``<Bytes>payload</Bytes>`` signatures
    (the reference SDK does, for Polkadot-JS signRaw); the shared key helper accepts them.
    Our signer never produces that form."""
    h = signed()
    payload = btauth.build_payload(
        method="POST",
        target=TARGET,
        body=BODY,
        nonce=NOW,
        sender=CUSTOMER.ss58,
        receiver=SERVICE,
    )
    wrapped = sr25519.sign(
        (CUSTOMER.public_key, CUSTOMER.secret_key), b"<Bytes>" + payload + b"</Bytes>"
    )
    h[H_SIGNATURE] = "0x" + wrapped.hex()
    assert check(v, h).user_id == CUSTOMER.ss58
    ours = bytes.fromhex(signed(nonce=NOW + 1)[H_SIGNATURE][2:])
    raw_payload = btauth.build_payload(
        method="POST",
        target=TARGET,
        body=BODY,
        nonce=NOW + 1,
        sender=CUSTOMER.ss58,
        receiver=SERVICE,
    )
    assert sr25519.verify(ours, raw_payload, CUSTOMER.public_key)
