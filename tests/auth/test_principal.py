import logging

import pytest

from fugal_gateway.auth import Authenticator, AuthUnavailable, credential_from_headers
from fugal_gateway.billing.supabase import SupabaseBilling, SupabaseConfig
from fugal_gateway.contracts.types import PayTier, PrincipalKind
from tests.fakes.supabase import API_KEYS, AUTH_USER, SETTLE_REQUEST, FakeSupabase

KEY = "sk-fugal-SECRETPLAINTEXTKEY-aaaaaaaaaaaaaaaa"
OLD_KEY = "sk-fugu-SECRETOLDKEY-bbbbbbbbbbbbbbbb"
TOKEN = "eyJhbGciOiJIUzI1NiJ9.SECRET-ACCESS-TOKEN.signature"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def sb() -> FakeSupabase:
    s = FakeSupabase()
    s.add_user(TOKEN, "uid-alice", "alice@example.test")
    return s


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def auth(sb, clock):
    async with sb.client() as client:
        yield Authenticator(client, sb.config(), clock=clock)


# ------------------------------------------------------------------- headers


def test_credential_from_headers():
    assert credential_from_headers({"Authorization": "Bearer abc"}) == "abc"
    assert credential_from_headers({"authorization": "bearer  abc "}) == "abc"
    assert credential_from_headers({"x-api-key": " k "}) == "k"
    assert credential_from_headers({"Authorization": "Basic zzz", "X-Api-Key": "k"}) == "k"
    assert credential_from_headers({"Authorization": "Bearer "}) is None
    assert credential_from_headers({}) is None


# ------------------------------------------------------------------- supabase tokens


async def test_valid_token(auth, sb):
    p = await auth.resolve_principal(TOKEN)
    assert p is not None and p.user_id == "uid-alice"
    assert p.kind is PrincipalKind.SUPABASE and p.key_id is None


async def test_invalid_token_rejected_and_cached(auth, sb, clock):
    assert await auth.resolve_principal("not-a-real-token") is None
    assert await auth.resolve_principal("not-a-real-token") is None
    assert len(sb.calls_to(AUTH_USER)) == 1  # negative verdict cached
    clock.t += 61
    assert await auth.resolve_principal("not-a-real-token") is None
    assert len(sb.calls_to(AUTH_USER)) == 2


async def test_expired_token_rejected(auth, sb):
    sb.expire_token(TOKEN)
    assert await auth.resolve_principal(TOKEN) is None


async def test_token_positive_cache_60s(auth, sb, clock):
    assert await auth.resolve_principal(TOKEN) is not None
    sb.expire_token(TOKEN)
    clock.t += 59
    assert await auth.resolve_principal(TOKEN) is not None
    clock.t += 2
    assert await auth.resolve_principal(TOKEN) is None


async def test_token_outage_raises_and_is_not_cached(auth, sb):
    sb.fail(AUTH_USER, 503)
    with pytest.raises(AuthUnavailable):
        await auth.resolve_principal(TOKEN)
    sb.heal()
    assert (await auth.resolve_principal(TOKEN)).user_id == "uid-alice"


async def test_token_timeout_raises(auth, sb):
    sb.timeout(AUTH_USER)
    with pytest.raises(AuthUnavailable):
        await auth.resolve_principal(TOKEN)


async def test_auth_off_without_anon_key(sb, clock):
    async with sb.client() as client:
        a = Authenticator(client, sb.config(anon_key=""), clock=clock)
        assert await a.resolve_principal(TOKEN) is None
    assert sb.calls_to(AUTH_USER) == []


# ------------------------------------------------------------------- api keys


async def test_api_key_resolves(auth, sb):
    kid = sb.add_api_key(KEY, "uid-bob")
    p = await auth.resolve_headers({"x-api-key": KEY})
    assert p is not None and p.user_id == "uid-bob" and p.key_id == kid
    assert p.kind is PrincipalKind.API_KEY


async def test_old_prefix_accepted(auth, sb):
    sb.add_api_key(OLD_KEY, "uid-carol")
    assert (await auth.resolve_principal(OLD_KEY)).user_id == "uid-carol"


async def test_unknown_api_key(auth, sb):
    assert await auth.resolve_principal("sk-fugal-unknown-key") is None
    # an API key is never sent to the Auth API as if it were a token
    assert sb.calls_to(AUTH_USER) == []
    assert len(sb.calls_to(API_KEYS)) == 1


async def test_revoked_key_cached_10s_then_rejected(auth, sb, clock):
    kid = sb.add_api_key(KEY, "uid-bob")
    assert await auth.resolve_principal(KEY) is not None
    sb.revoke_key(kid)
    clock.t += 9
    assert await auth.resolve_principal(KEY) is not None  # inside the cache window
    clock.t += 2
    assert await auth.resolve_principal(KEY) is None
    clock.t += 1
    assert await auth.resolve_principal(KEY) is None
    assert len(sb.calls_to(API_KEYS)) == 2  # the negative verdict is cached too


async def test_api_key_lookup_outage_raises(auth, sb):
    sb.add_api_key(KEY, "uid-bob")
    sb.fail(API_KEYS, 500)
    with pytest.raises(AuthUnavailable):
        await auth.resolve_principal(KEY)
    sb.heal()
    assert await auth.resolve_principal(KEY) is not None


async def test_api_key_needs_service_key(sb, clock):
    sb.add_api_key(KEY, "uid-bob")
    async with sb.client() as client:
        a = Authenticator(client, sb.config(service_key=""), clock=clock)
        assert await a.resolve_principal(KEY) is None


async def test_empty_credential(auth, sb):
    assert await auth.resolve_principal(None) is None
    assert await auth.resolve_principal("") is None
    assert sb.calls == []


# ------------------------------------------------------------------- no secrets in logs


async def test_no_secret_in_logs_or_errors(sb, clock, caplog):
    caplog.set_level(logging.DEBUG)  # root: catches httpx, our modules, everything
    kid = sb.add_api_key(KEY, "uid-bob")
    sb.set_credit("uid-bob", 1_000_000)
    errors: list[str] = []
    async with sb.client() as client:
        cfg = sb.config()
        a = Authenticator(client, cfg, clock=clock)
        b = SupabaseBilling(client, cfg, clock=clock)
        await a.resolve_principal(KEY)
        await a.resolve_principal(TOKEN)
        await a.resolve_principal(OLD_KEY)
        await a.resolve_principal("bogus-token-SECRET-xyz")
        sb.revoke_key(kid)
        clock.t += 61
        await a.resolve_principal(KEY)
        sb.fail_all(503)
        clock.t += 61
        for cred in (KEY, TOKEN):
            try:
                await a.resolve_principal(cred)
            except AuthUnavailable as e:
                errors.append(repr(e))
        principal = (await a.resolve_principal(None)) or _bob()
        await b.allowance(principal)
        await b.touch_key(principal)
        try:
            await b.settle(
                ref="r1", principal=principal, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
            )
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
        sb.heal()
        sb.timeout(SETTLE_REQUEST)
        try:
            await b.settle(
                ref="r2", principal=principal, cost_micro=1, bill_micro=2, pay_tier=PayTier.PAID
            )
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
        errors.append(repr(cfg))

    assert len(errors) == 5
    text = caplog.text + "\n".join(errors)
    assert caplog.records  # the capture is live: something was logged
    for secret in (KEY, OLD_KEY, TOKEN, "bogus-token-SECRET-xyz", sb.service_key, sb.anon_key):
        assert secret not in text
    assert "Bearer" not in text


def _bob():
    from fugal_gateway.contracts.types import Principal

    return Principal(user_id="uid-bob", kind=PrincipalKind.API_KEY, key_id="key-0001")


def test_config_repr_hides_keys():
    cfg = SupabaseConfig(url="https://x.test", anon_key="ANONSECRET", service_key="SVCSECRET")
    assert "ANONSECRET" not in repr(cfg) and "SVCSECRET" not in repr(cfg)
