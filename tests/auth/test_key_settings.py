"""Per-key settings (``FUGAL_GATEWAY_KEY_SETTINGS``): the key's spend limit and spend, and
with ``FUGAL_GATEWAY_KEY_SUPPLIERS`` its supplier allow list (2026-12-14, launch gate 11:
presets removed, the old ``preset`` column is no longer read), read with the key; failing
closed on a value the gateway does not accept; the 10 s cache that makes an owner's edit
take effect quickly."""

from __future__ import annotations

import pytest

from fugal_gateway.auth import Authenticator, AuthUnavailable
from fugal_gateway.contracts.types import Principal, PrincipalKind
from tests.fakes.supabase import API_KEYS, FakeSupabase

KEY = "sk-fugal-SECRETPLAINTEXTKEY-settings-aaaa"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def sb() -> FakeSupabase:
    return FakeSupabase()


async def auth_for(sb, clock, **kw):
    return Authenticator(sb.client(), sb.config(), clock=clock, **kw)


async def test_settings_off_reads_two_columns_and_carries_no_setting(sb):
    sb.key_settings_columns = False  # before lane A's columns: must keep working
    sb.key_suppliers_column = False
    sb.add_api_key(KEY, "uid-bob", spend_limit_micro=5, spent_micro=9, allowed_suppliers=["x"])
    p = await (await auth_for(sb, Clock(), key_suppliers=True)).resolve_principal(KEY)
    assert p is not None and p.spend_limit_micro is None and p.allowed_suppliers is None
    assert not p.over_key_limit
    assert sb.calls_to(API_KEYS)[0].params["select"] == "id,user_id"


async def test_settings_on_reads_limit_and_spend_and_never_the_preset(sb):
    sb.key_suppliers_column = False  # before the 2026-12-14 column: must keep working
    sb.add_api_key(KEY, "uid-bob", preset="zdr", spend_limit_micro=500, spent_micro=499)
    p = await (await auth_for(sb, Clock(), key_settings=True)).resolve_principal(KEY)
    assert (p.spend_limit_micro, p.spent_micro) == (500, 499)
    assert p.allowed_suppliers is None  # the switch is off: every supplier
    assert not p.over_key_limit
    select = sb.calls_to(API_KEYS)[0].params["select"]
    assert "spend_limit_micro" in select
    assert "preset" not in select and "allowed_suppliers" not in select
    assert not hasattr(p, "preset")


async def test_no_limit_and_no_list_are_nulls(sb):
    sb.add_api_key(KEY, "uid-bob")
    a = await auth_for(sb, Clock(), key_settings=True, key_suppliers=True)
    p = await a.resolve_principal(KEY)
    assert (p.spend_limit_micro, p.spent_micro, p.allowed_suppliers) == (None, 0, None)
    assert not p.over_key_limit
    assert sb.calls_to(API_KEYS)[0].params["select"].endswith(",allowed_suppliers")


@pytest.mark.parametrize(("limit", "spent", "over"), [(0, 0, True), (10, 10, True), (10, 9, False)])
def test_over_the_limit_means_spent_reached_it(limit, spent, over):
    p = Principal("u", PrincipalKind.API_KEY, "k", spend_limit_micro=limit, spent_micro=spent)
    assert p.over_key_limit is over


async def test_settings_on_without_the_columns_is_an_outage_not_a_verdict(sb):
    sb.key_settings_columns = False
    sb.add_api_key(KEY, "uid-bob")
    with pytest.raises(AuthUnavailable):
        await (await auth_for(sb, Clock(), key_settings=True)).resolve_principal(KEY)


async def test_an_edit_to_the_key_applies_within_10_seconds(sb):
    clock = Clock()
    kid = sb.add_api_key(KEY, "uid-bob", spend_limit_micro=100, spent_micro=0)
    auth = await auth_for(sb, clock, key_settings=True, key_suppliers=True)
    assert not (await auth.resolve_principal(KEY)).over_key_limit
    sb.keys[kid].spent_micro = 100
    sb.keys[kid].allowed_suppliers = ["venice"]
    clock.t += 9
    p = await auth.resolve_principal(KEY)
    assert not p.over_key_limit and p.allowed_suppliers is None  # still cached
    clock.t += 2
    p = await auth.resolve_principal(KEY)
    assert p.over_key_limit and p.allowed_suppliers == frozenset({"venice"})


# --------------------------------------------------------------------------- supplier lists


@pytest.mark.parametrize(
    ("stored", "read"),
    [
        (None, None),  # NULL: every supplier
        (["venice"], frozenset({"venice"})),
        (["saygm", "venice", "saygm"], frozenset({"saygm", "venice"})),
        (["miner", "openrouter", "a.b_c-1"], frozenset({"miner", "openrouter", "a.b_c-1"})),
        ([], frozenset()),  # empty: NO supplier, never "every supplier"
    ],
)
async def test_the_supplier_list_is_read_with_the_key(sb, stored, read):
    sb.add_api_key(KEY, "uid-bob", allowed_suppliers=stored)
    a = await auth_for(sb, Clock(), key_settings=True, key_suppliers=True)
    assert (await a.resolve_principal(KEY)).allowed_suppliers == read


@pytest.mark.parametrize(
    "stored",
    [
        "venice",  # not an array
        {"venice": True},
        [None],
        [1],
        ["Venice"],  # not the catalogue's lower-case id shape
        ["ven ice"],
        [""],
        ["-venice"],
        ["x" * 65],
        [f"s{i}" for i in range(65)],  # more than 64
    ],
)
async def test_a_malformed_supplier_list_fails_closed(sb, stored):
    sb.add_api_key(KEY, "uid-bob", allowed_suppliers=stored)
    a = await auth_for(sb, Clock(), key_settings=True, key_suppliers=True)
    with pytest.raises(AuthUnavailable):  # 503, never "every supplier"
        await a.resolve_principal(KEY)


async def test_the_list_switch_on_without_the_column_is_an_outage(sb):
    sb.key_suppliers_column = False
    sb.add_api_key(KEY, "uid-bob")
    a = await auth_for(sb, Clock(), key_settings=True, key_suppliers=True)
    with pytest.raises(AuthUnavailable):
        await a.resolve_principal(KEY)


async def test_the_list_is_read_only_with_the_key_settings(sb):
    sb.add_api_key(KEY, "uid-bob", allowed_suppliers=["venice"])
    p = await (await auth_for(sb, Clock(), key_suppliers=True)).resolve_principal(KEY)
    assert p.allowed_suppliers is None
    assert sb.calls_to(API_KEYS)[0].params["select"] == "id,user_id"


# --------------------------------------------------------------------------- monthly limits


def test_the_spend_counts_only_in_its_own_utc_month():
    from datetime import UTC, datetime

    from fugal_gateway.auth.principal import _key_settings

    def spent(month, now):
        row = {"spend_limit_micro": 100, "spent_micro": 150, "spent_month": month}
        return _key_settings(row, now)["spent_micro"]

    dec = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    assert spent("2026-12-01", dec) == 150  # this month: counts
    assert spent("2026-11-01", dec) == 0  # last month's counter: reset
    assert spent("2025-12-01", dec) == 0  # a year ago, same month number
    assert spent(None, dec) == 150  # unknown month: counted (conservative)
    assert spent("2027-01-01", dec) == 150  # ahead of our clock: counted
    jan_first = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)  # 00:00 UTC on the 1st: a new month
    assert spent("2026-12-01", jan_first) == 0


async def test_a_malformed_month_fails_closed(sb):
    kid = sb.add_api_key(KEY, "uid-bob", spend_limit_micro=1)
    sb.keys[kid].spent_month = "December"
    with pytest.raises(AuthUnavailable):
        await (await auth_for(sb, Clock(), key_settings=True)).resolve_principal(KEY)
