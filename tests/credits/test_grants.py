"""The v8 lock allowance rule (credits/grants.py): config, the formula and its bounds,
the exclusion of Fugal Labs' wallets, the price, the day record."""

import dataclasses
import hashlib
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fugal_gateway.chain.keys import ss58_encode
from fugal_gateway.chain.reader import PoolInputs, SubnetLockState
from fugal_gateway.credits.grants import (
    RETIRED_STAKE_ENV,
    RULE_VERSION,
    WINDOW_DAYS,
    DayRecord,
    StakeConfig,
    allowance_micro,
    alpha_text_to_rao_ceil,
    build_day_record,
    compute_allowances,
    epochs_per_day,
    excluded_set,
    grant_alpha_price_ppb,
    grant_basis,
    lockers_reserve,
    parse_owner_coldkeys,
    pool_day_rao,
    public_shares,
    rao_to_micro,
    retired_stake_settings,
    user_locks,
)
from fugal_gateway.finalizer.artifact import pool_alpha_rao

RAO = 10**9
DAY = date(2026, 12, 20)


def addr(name: str) -> str:
    return ss58_encode(hashlib.sha256(name.encode()).digest())


OWNER_CK, OWNER_HK, LABS2 = addr("owner-ck"), addr("owner-hk"), addr("labs-2")
CK_A, CK_B = addr("a"), addr("b")


def pool(spot=2_208_630, moving=2_267_219, tao_usd=178_791_526) -> PoolInputs:
    return PoolInputs(
        emission_alpha_rao=360 * RAO,
        miner_share_ppb=410_002_288,
        mech_split_u16=32_767,
        alpha_price_tao_ppb=max(spot, moving),
        tao_usd_micro=tao_usd,
        alpha_price_spot_ppb=spot,
        alpha_price_moving_ppb=moving,
    )


# ------------------------------------------------------------------- config


def test_from_env_parses_the_rule_settings():
    cfg = StakeConfig.from_env(
        {
            "FUGAL_STAKE_MIN_ALPHA": "10.5",
            "FUGAL_STAKE_NETUID": "70",
            "FUGAL_OWNER_COLDKEYS": f" {LABS2} ,{OWNER_CK},{LABS2}",
            "FUGAL_WALLET_LINK_SECRET": "s3cret",
        }
    )
    assert cfg.min_stake_rao == 10_500_000_000 and cfg.netuid == 70
    assert cfg.owner_coldkeys == tuple(sorted({LABS2, OWNER_CK})) and cfg.enabled
    assert "s3cret" not in repr(cfg)
    assert RULE_VERSION == "lock-allowance/1" and WINDOW_DAYS == 1


def test_without_owner_coldkeys_the_rule_cannot_run():
    assert not StakeConfig.from_env({}).enabled


@pytest.mark.parametrize("text", ["5Gj9", "not-an-address", f"{OWNER_CK},xyz"])
def test_owner_coldkeys_are_checked(text):
    with pytest.raises(ValueError, match="FUGAL_OWNER_COLDKEYS"):
        parse_owner_coldkeys(text)


def test_the_pilots_settings_are_gone_and_reported_when_set():
    assert set(RETIRED_STAKE_ENV) == {
        "FUGAL_STAKE_BUDGET_DAY_USD",
        "FUGAL_STAKE_PER_USER_CAP_USD",
        "FUGAL_STAKE_LOCKED_ONLY",
    }
    env = {"FUGAL_STAKE_BUDGET_DAY_USD": "10", "FUGAL_STAKE_LOCKED_ONLY": " "}
    assert retired_stake_settings(env) == ["FUGAL_STAKE_BUDGET_DAY_USD"]
    cfg = StakeConfig.from_env(env)  # not read
    assert not hasattr(cfg, "budget_day_micro") and not hasattr(cfg, "per_user_cap_micro")


def test_alpha_threshold_rounds_up():
    assert alpha_text_to_rao_ceil("0.0000000001") == 1
    assert alpha_text_to_rao_ceil("1") == RAO


# ------------------------------------------------------------------- pool and price


def test_the_day_pool_is_twenty_of_the_finalizers_epoch_pools():
    p = pool()
    assert epochs_per_day(360) == 20
    one = pool_alpha_rao(p.emission_alpha_rao, p.miner_share_ppb, p.mech_split_u16)
    assert pool_day_rao(p, 20) == 20 * one == 1_475_985_714_340  # finney, block 9,756,260
    assert rao_to_micro(1_475_985_714_340, 2_208_630, 178_791_526) == 582_843_627


def test_alpha_is_priced_at_the_smaller_of_spot_and_moving():
    assert grant_alpha_price_ppb(pool(spot=100, moving=300)) == 100
    assert grant_alpha_price_ppb(pool(spot=500, moving=300)) == 300


def test_a_spot_push_at_the_snapshot_cannot_raise_the_day_pool():
    base = build(pool(spot=2_000_000, moving=2_000_000))
    pushed = build(pool(spot=9_000_000, moving=2_000_000))
    assert pushed.pool_day_micro == base.pool_day_micro


def test_a_reader_that_does_not_report_both_prices_cannot_price_a_grant():
    p = PoolInputs(1, 1, 1, 1, 1)
    with pytest.raises(ValueError, match="spot and moving"):
        grant_alpha_price_ppb(p)


@pytest.mark.parametrize("bpe", [0, 7201, True])
def test_epochs_per_day_needs_a_real_epoch(bpe):
    with pytest.raises(ValueError):
        epochs_per_day(bpe)


# ------------------------------------------------------------------- formula


def test_public_shares_clamp():
    assert public_shares(1000, 200, 500, 100) == (800, 400)
    assert public_shares(1000, 1200, 500, 0) == (0, 0)  # E holds more than the total
    assert public_shares(1000, 0, 2000, 0) == (1000, 1000)  # l_pub never above H_pub
    assert public_shares(1000, 0, 100, 300) == (1000, 0)


def test_allowance_worked_example():
    # pool $100, H_pub 1000 alpha, l_pub 250 (L = 1/4), a user with 100 alpha locked:
    # 100_000_000 * 100 * 750 / 1000**2 = 7_500_000
    assert allowance_micro(100_000_000, 100 * RAO, 1000 * RAO, 250 * RAO) == 7_500_000
    assert allowance_micro(100_000_000, 100 * RAO, 0, 0) == 0
    assert allowance_micro(100_000_000, 100 * RAO, 1000 * RAO, 1000 * RAO) == 0  # L = 1
    assert allowance_micro(100_000_000, RAO - 1, 1000 * RAO, 0, min_stake_rao=RAO) == 0


def test_lockers_reserve_is_pool_l_one_minus_l():
    assert lockers_reserve(1_000, 4, 1) == 1_000 * 1 * 3 // 16
    assert lockers_reserve(1_000, 0, 0) == 0
    assert lockers_reserve(1_000, 2, 1) == 250  # the maximum, L = 1/2


@settings(max_examples=300, deadline=None)
@given(
    pool_micro=st.integers(0, 10**12),
    total=st.integers(0, 10**16),
    excluded=st.integers(0, 10**16),
    locks=st.lists(st.integers(0, 10**15), max_size=12),
    owner_lock=st.integers(0, 10**15),
)
def test_grants_never_exceed_pool_l_one_minus_l(pool_micro, total, excluded, locks, owner_lock):
    """Sum of grants <= pool * L(1-L) <= pool / 4, whenever every user's lock is part of
    the public lock (which the job guarantees: same block, E not counted)."""
    total_locked = sum(locks) + owner_lock
    h, lp = public_shares(total, excluded, total_locked, owner_lock)
    by_user = {f"u{i}": v for i, v in enumerate(locks)}
    if sum(by_user.values()) > lp and lp < h:
        return  # not a state the chain can give (locked alpha is staked alpha)
    grants = [allowance_micro(pool_micro, v, h, lp) for v in by_user.values()]
    bound = 0 if h == 0 else pool_micro * lp * (h - lp) // (h * h)
    assert sum(grants) <= bound <= pool_micro // 4
    assert sum(grants) <= lockers_reserve(pool_micro, h, lp)


@given(st.integers(1, 10**15), st.integers(1, 10**15), st.integers(0, 10**15))
def test_more_lock_never_means_a_smaller_grant(a, b, lp):
    h = a + b + lp
    lo, hi = sorted((a, b))
    assert allowance_micro(10**9, lo, h, lp) <= allowance_micro(10**9, hi, h, lp)


# ------------------------------------------------------------------- exclusion


def lock_state(block=1000, locks=None, total=1000 * RAO) -> SubnetLockState:
    locks = dict(locks or {})
    return SubnetLockState(
        block=block,
        subnet_owner_coldkey=OWNER_CK,
        subnet_owner_hotkey=OWNER_HK,
        total_alpha_staked_rao=total,
        total_owner_hotkey_locked_rao=sum(locks.values()),
        owner_locks=locks,
    )


def build(p=None, locks=None, owners=(LABS2,), stakes=None, linked=(CK_A, CK_B)) -> DayRecord:
    state = lock_state(locks=locks or {OWNER_CK: 300 * RAO, CK_A: 100 * RAO, CK_B: 50 * RAO})
    return build_day_record(
        day=DAY,
        block=1000,
        netuid=70,
        inputs=p or pool(),
        state=state,
        excluded_stakes=stakes or {OWNER_CK: 400 * RAO, LABS2: 100 * RAO},
        owner_coldkeys=owners,
        linked_coldkeys=linked,
        n_epochs=20,
        min_stake_rao=RAO,
    )


def test_the_subnet_owner_is_always_excluded():
    assert excluded_set([LABS2], OWNER_CK) == tuple(sorted({LABS2, OWNER_CK}))
    assert excluded_set([], OWNER_CK) == (OWNER_CK,)


def test_the_day_record_excludes_fugal_labs_from_both_sides():
    r = build()
    assert r.excluded_coldkeys == tuple(sorted({OWNER_CK, LABS2}))
    assert r.excluded_stake_rao == 500 * RAO and r.excluded_locked_rao == 300 * RAO
    assert r.h_pub_rao == 500 * RAO and r.l_pub_rao == 150 * RAO
    assert (r.l_numerator, r.l_denominator) == (150 * RAO, 500 * RAO)
    assert dict(r.locks) == {CK_A: 100 * RAO, CK_B: 50 * RAO}
    assert r.rule == RULE_VERSION and r.pool_day_rao == pool_day_rao(pool(), 20)


def test_reads_at_another_block_or_a_missing_stake_are_refused():
    with pytest.raises(ValueError, match="another block"):
        build_day_record(
            day=DAY,
            block=999,
            netuid=70,
            inputs=pool(),
            state=lock_state(),
            excluded_stakes={OWNER_CK: 0},
            owner_coldkeys=(),
            linked_coldkeys=(),
            n_epochs=20,
            min_stake_rao=RAO,
        )
    with pytest.raises(ValueError, match="excluded wallet"):
        build(stakes={OWNER_CK: 0})


def test_a_linked_fugal_wallet_earns_nothing_and_is_not_counted():
    r = build(linked=(CK_A, OWNER_CK))
    per = {CK_A: 100 * RAO, OWNER_CK: 300 * RAO}
    ls = user_locks({"user": [CK_A, OWNER_CK], "labs": [LABS2]}, per, r.excluded_coldkeys)
    assert ls == {"user": 100 * RAO, "labs": 0}
    assert sum(ls.values()) <= r.l_pub_rao
    grants = compute_allowances(r, ls)
    assert "labs" not in grants
    assert grants["user"] == r.pool_day_micro * 100 * RAO * (350 * RAO) // (500 * RAO) ** 2


def test_a_lock_on_another_hotkey_counts_zero():
    # CK_B's lock points elsewhere: it is not in the owner-hotkey lock map at all.
    state = SubnetLockState(1000, OWNER_CK, OWNER_HK, 1000 * RAO, 100 * RAO, {CK_A: 100 * RAO})
    assert state.owner_locked(CK_B) == 0


def test_users_locks_above_the_public_lock_are_refused():
    r = build()
    with pytest.raises(ValueError, match="exceed"):
        compute_allowances(r, {"u": r.l_pub_rao + 1})


@settings(max_examples=200, deadline=None)
@given(
    labs=st.integers(0, 10**14),
    users=st.lists(st.integers(0, 10**14), min_size=1, max_size=8),
    other=st.integers(0, 10**14),
    labs_stake=st.integers(0, 10**15),
)
def test_users_locks_never_exceed_the_public_lock(labs, users, other, labs_stake):
    """Sigma l_u <= l_pub with Fugal's wallets locked, linked and excluded."""
    cks = [addr(f"user-{i}") for i in range(len(users))]
    locks = {OWNER_CK: labs, **dict(zip(cks, users, strict=True))}
    if other:
        locks[addr("unlinked")] = other
    total = sum(locks.values()) + labs_stake + 10**9
    state = SubnetLockState(1000, OWNER_CK, OWNER_HK, total, sum(locks.values()), locks)
    r = build_day_record(
        day=DAY,
        block=1000,
        netuid=70,
        inputs=pool(),
        state=state,
        excluded_stakes={OWNER_CK: labs + labs_stake},
        owner_coldkeys=(),
        linked_coldkeys=[*cks, OWNER_CK],
        n_epochs=20,
        min_stake_rao=0,
    )
    by_user = {f"u{i}": [ck] for i, ck in enumerate(cks)} | {"labs": [OWNER_CK]}
    ls = user_locks(by_user, r.locks, r.excluded_coldkeys)
    assert sum(ls.values()) <= r.l_pub_rao
    assert sum(compute_allowances(r, ls).values()) <= r.pool_day_micro // 4


# ------------------------------------------------------------------- record and basis


def test_day_record_round_trips_through_json():
    r = build()
    assert DayRecord.from_json(r.to_json()) == r
    assert '"locks":{' in r.to_json()


def test_basis_recomputes_the_grant():
    r = build()
    per = dict(r.locks)
    ls = user_locks({"u": [CK_A, CK_B]}, per, r.excluded_coldkeys)
    g = compute_allowances(r, ls)["u"]
    b = grant_basis(record=r, l_u=ls["u"], grant_micro=g, coldkeys=[CK_B, CK_A], per_coldkey=per)
    assert b["rule"] == RULE_VERSION and b["block"] == 1000
    assert b["coldkeys"] == sorted([CK_A, CK_B])
    assert (
        b["grant_micro"]
        == g
        == (b["pool_day_micro"] * b["l_u"] * (b["h_pub"] - b["l_pub"]) // b["h_pub"] ** 2)
    )
    assert b["pool_day_rao"] == r.pool_day_rao and b["alpha_price_ppb"] == 2_208_630
    assert sum(v for _, v in b["locks"]) == b["l_u"]


def test_only_the_snapshots_links_that_still_stand_are_granted():
    from fugal_gateway.credits.grants import granted_links

    r = dataclasses.replace(build(), owners={CK_A: "a", CK_B: "b"})
    assert granted_links(r, [("a", CK_A), ("b", CK_B)]) == {"a": [CK_A], "b": [CK_B]}
    # moved to another account, unlinked, a new link, a coldkey now shared: none counts
    now = [("d", CK_A), ("b", CK_B), ("e", CK_B), ("f", LABS2)]
    assert granted_links(r, now) == {}
    assert granted_links(r, [("b", CK_B)]) == {"b": [CK_B]}
