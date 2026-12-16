from datetime import date, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fugal_gateway.credits.grants import (
    RULE_VERSION,
    WINDOW_DAYS,
    GrantInputs,
    SnapRow,
    StakeConfig,
    alpha_text_to_rao_ceil,
    compute_grants,
    grant_basis,
    grant_for,
    usd_text_to_micro_floor,
    user_stakes,
    window,
    window_stakes,
)

RAO = 10**9
DAY = date(2026, 11, 26)
G = GrantInputs(budget_day_micro=10_000_000, per_user_cap_micro=1_000_000, min_stake_rao=RAO)


# ------------------------------------------------------------------- config


def test_from_env_parses_dollars_and_alpha_as_integers():
    cfg = StakeConfig.from_env(
        {
            "FUGAL_STAKE_BUDGET_DAY_USD": "25.50",
            "FUGAL_STAKE_PER_USER_CAP_USD": "0.75",
            "FUGAL_STAKE_MIN_ALPHA": "10.5",
            "FUGAL_STAKE_LOCKED_ONLY": "true",
            "FUGAL_STAKE_NETUID": "70",
            "FUGAL_WALLET_LINK_SECRET": "s3cret",
        }
    )
    assert cfg.budget_day_micro == 25_500_000
    assert cfg.per_user_cap_micro == 750_000
    assert cfg.min_stake_rao == 10_500_000_000
    assert cfg.locked_only is True and cfg.netuid == 70 and cfg.enabled
    assert "s3cret" not in repr(cfg)


def test_from_env_defaults_disable_the_pilot():
    cfg = StakeConfig.from_env({})
    assert cfg.budget_day_micro == 0 and not cfg.enabled and cfg.locked_only is False


def test_dollar_text_rounds_down_and_threshold_rounds_up():
    assert usd_text_to_micro_floor("0.0000019") == 1
    assert alpha_text_to_rao_ceil("0.0000000001") == 1
    assert alpha_text_to_rao_ceil("1") == RAO


@pytest.mark.parametrize(
    "env",
    [
        {"FUGAL_STAKE_BUDGET_DAY_USD": "-1"},
        {"FUGAL_STAKE_BUDGET_DAY_USD": "1e400x"},
        {"FUGAL_STAKE_LOCKED_ONLY": "maybe"},
    ],
)
def test_from_env_rejects_bad_values(env):
    with pytest.raises(ValueError):
        StakeConfig.from_env(env)


# ------------------------------------------------------------------- 7-day window


def days_back(n: int) -> date:
    return DAY - timedelta(days=n)


def rows(ck: str, rao: int, days=range(7), kind: str = "total", block: int = 900):
    return [SnapRow(ck, days_back(i), rao, block - i, kind) for i in days]


def ws(rs, kind="total"):
    return window_stakes(rs, DAY, kind=kind)


def test_window_is_seven_days_ending_on_the_grant_day():
    w = window(DAY)
    assert len(w) == WINDOW_DAYS == 7 and w[-1] == DAY and w[0] == days_back(6)


def test_steady_stake_counts_in_full():
    r = ws(rows("ck", 100 * RAO))
    assert not r.reason and r.per_coldkey == {"ck": 100 * RAO} and r.total == 100 * RAO
    assert len(r.valid_days) == 7 and r.skipped_days == ()


def test_one_day_spike_earns_nothing_extra():
    rs = rows("ck", 5 * RAO, range(1, 7)) + [SnapRow("ck", DAY, 10_000 * RAO, 1, "total")]
    assert ws(rs).per_coldkey["ck"] == 5 * RAO
    # a coldkey that only appears on the spike day earns nothing
    r = ws(rows("other", RAO) + [SnapRow("spike", DAY, 10_000 * RAO, 1, "total")])
    assert r.per_coldkey["spike"] == 0 and r.total == RAO


def test_coldkey_missing_on_a_day_other_coldkeys_have_counts_zero():
    rs = rows("a", 100 * RAO) + rows("b", 100 * RAO, [0, 1, 2, 4, 5, 6])  # b missing day 3
    r = ws(rs)
    assert r.per_coldkey == {"a": 100 * RAO, "b": 0}


def test_outage_day_is_skipped_not_zero():
    rs = rows("a", 100 * RAO, [0, 1, 2, 4, 5, 6]) + rows("b", 50 * RAO, [0, 1, 2, 4, 5, 6])
    r = ws(rs)  # day 3: the job did not run, no rows at all
    assert not r.reason
    assert r.skipped_days == (days_back(3),) and len(r.valid_days) == 6
    assert r.per_coldkey == {"a": 100 * RAO, "b": 50 * RAO}


def test_minimum_is_taken_over_the_valid_days_only():
    rs = rows("a", 100 * RAO, [0, 2, 6]) + rows("a", 7 * RAO, [4])
    r = ws(rs)  # days 1, 3 and 5 are outages
    assert len(r.valid_days) == 4 and r.per_coldkey["a"] == 7 * RAO


def test_fewer_than_four_valid_days_grants_nothing():
    r = ws(rows("a", 100 * RAO, [0, 2, 5]))
    assert r.reason == "only 3 of 7 days have snapshots (need 4)" and r.total == 0
    assert r.per_coldkey == {} and len(r.skipped_days) == 4
    assert not ws(rows("a", 100 * RAO, [0, 2, 4, 5])).reason


def test_grant_day_must_have_snapshots():
    r = ws(rows("a", 100 * RAO, range(1, 7)))
    assert r.reason == "no snapshot stored for the grant day"


def test_mixed_kinds_refused():
    rs = rows("a", 100 * RAO, range(1, 7)) + rows("a", 100 * RAO, [0], kind="locked")
    assert ws(rs).reason == "the window mixes total and locked-only snapshots"
    assert ws(rs, kind="locked").reason == "the window mixes total and locked-only snapshots"


def test_kind_must_match_the_rule():
    r = ws(rows("a", 100 * RAO, kind="locked"), kind="total")
    assert "locked stake but the rule counts total" in r.reason
    assert not ws(rows("a", 100 * RAO, kind="locked"), kind="locked").reason


def test_rows_outside_the_window_are_ignored():
    rs = rows("a", 100 * RAO) + [SnapRow("a", days_back(7), 0, 1, "locked")]
    r = ws(rs)
    assert not r.reason and r.per_coldkey == {"a": 100 * RAO}


def test_user_stake_sums_current_links_and_unlinked_stay_in_total():
    r = ws(rows("a", 100 * RAO) + rows("b", 50 * RAO) + rows("gone", 850 * RAO))
    stakes = user_stakes({"u1": ["a", "b", "a"], "u2": []}, r.per_coldkey)
    assert stakes == {"u1": 150 * RAO, "u2": 0}
    assert r.total == 1000 * RAO


# ------------------------------------------------------------------- grant maths


def test_proportional_with_cap_and_threshold():
    stakes = {"a": 600 * RAO, "b": 300 * RAO, "c": 99 * RAO, "tiny": RAO - 1}
    g = GrantInputs(budget_day_micro=1_000_000, per_user_cap_micro=500_000, min_stake_rao=RAO)
    out = compute_grants(stakes, 1000 * RAO, g)
    # tiny is below the threshold: no grant, but it stays in the denominator
    assert out == {"a": 500_000, "b": 300_000, "c": 99_000}


def test_zero_total_grants_nothing():
    assert compute_grants({}, 0, G) == {}
    assert compute_grants({"a": 0, "b": 0}, 0, G) == {}
    assert grant_for(5, 0, G) == 0


def test_all_below_threshold_grants_nothing():
    assert compute_grants({"a": RAO - 1}, RAO - 1, G) == {}


def test_rejects_bad_inputs():
    with pytest.raises(ValueError):
        compute_grants({"a": 1.5}, 2, G)  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        compute_grants({"a": -1}, 2, G)
    with pytest.raises(ValueError):
        compute_grants({"a": 3, "b": 3}, 5, G)  # users exceed the total they are part of


coldkeys_st = st.dictionaries(
    st.text(min_size=1, max_size=3), st.integers(min_value=0, max_value=10**17), max_size=30
)
inputs_st = st.builds(
    GrantInputs,
    budget_day_micro=st.integers(min_value=0, max_value=10**12),
    per_user_cap_micro=st.integers(min_value=0, max_value=10**12),
    min_stake_rao=st.integers(min_value=0, max_value=10**15),
)


@st.composite
def links_st(draw):
    """Per-coldkey stake, and a partition of SOME of the coldkeys among users (the rest
    are unlinked but stay in the total)."""
    per = draw(coldkeys_st)
    owner = {ck: draw(st.sampled_from(["u1", "u2", "u3", "u4", None])) for ck in per}
    links: dict[str, list[str]] = {}
    for ck, u in owner.items():
        if u is not None:
            links.setdefault(u, []).append(ck)
    return per, links


@given(links_st(), inputs_st)
def test_grants_never_exceed_budget_or_cap(world, g):
    per, links = world
    stakes = user_stakes(links, per)
    out = compute_grants(stakes, sum(per.values()), g)
    assert sum(out.values()) <= g.budget_day_micro
    assert all(0 < v <= g.per_user_cap_micro for v in out.values())
    assert all(stakes[u] >= g.min_stake_rao and stakes[u] > 0 for u in out)


@given(links_st(), inputs_st)
def test_unlinking_never_raises_anyone_elses_grant(world, g):
    per, links = world
    total = sum(per.values())
    before = compute_grants(user_stakes(links, per), total, g)
    if not links:
        return
    dropped = sorted(links)[0]
    after = compute_grants(
        user_stakes({u: c for u, c in links.items() if u != dropped}, per), total, g
    )
    assert all(after.get(u, 0) == before.get(u, 0) for u in links if u != dropped)


@given(
    st.dictionaries(st.text(min_size=1, max_size=4), st.integers(0, 10**17), max_size=40), inputs_st
)
def test_more_stake_never_means_a_smaller_grant(stakes, g):
    out = compute_grants(stakes, sum(stakes.values()), g)
    ranked = sorted(stakes, key=lambda u: stakes[u])
    for lo, hi in zip(ranked, ranked[1:], strict=False):
        assert out.get(lo, 0) <= out.get(hi, 0)


@given(links_st(), inputs_st)
def test_basis_recomputes_every_grant(world, g):
    per, links = world
    rs = [SnapRow(ck, DAY, v, 9, "total") for ck, v in per.items()]
    if not rs:
        return
    w = window_stakes(rs, DAY, kind="total", min_valid_days=1)
    stakes = user_stakes(links, w.per_coldkey)
    for user, micro in compute_grants(stakes, w.total, g).items():
        b = grant_basis(
            ws=w,
            stake_rao=stakes[user],
            g=g,
            grant_micro=micro,
            coldkeys=links[user],
            rows=rs,
            netuid=70,
        )
        again = min(
            b["per_user_cap_micro"], b["budget_day_micro"] * b["stake_rao"] // b["total_stake_rao"]
        )
        assert again == micro == b["grant_micro"]
        assert sum(r[2] for r in b["snapshots"]) == b["stake_rao"]


def test_basis_fields():
    rs = rows("ck", 7 * RAO, [0, 1, 2, 4, 5, 6], kind="locked", block=1000) + rows(
        "other", 63 * RAO, [0, 1, 2, 4, 5, 6], kind="locked"
    )
    w = window_stakes(rs, DAY, kind="locked")
    b = grant_basis(
        ws=w, stake_rao=7 * RAO, g=G, grant_micro=1_000_000, coldkeys=["ck"], rows=rs, netuid=70
    )
    assert b["rule"] == RULE_VERSION and b["block"] == 1000 and b["stake_kind"] == "locked"
    assert b["total_stake_rao"] == 70 * RAO
    assert b["skipped_days"] == [days_back(3).isoformat()] and len(b["valid_days"]) == 6
    assert b["snapshots"][0] == ["ck", days_back(6).isoformat(), 7 * RAO, 994]
    assert {r[0] for r in b["snapshots"]} == {"ck"}  # only the user's own rows
