"""The public tokenomics feed's ``allowance_min_locked_alpha`` (2026-12-21, optional): the
smallest total a user's linked wallets must lock for the day's grant, from the day record
(the grant job's ``FUGAL_STAKE_MIN_ALPHA`` as recorded at the snapshot), shown only with the
grant job on. Fakes only."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest

from fugal_gateway.credits import feed as F
from fugal_gateway.credits.grants import StakeConfig, allowance_micro
from fugal_gateway.handlers import tokenomics as T
from tests.credits.test_feed import NOW, day_record, tao
from tests.credits.test_grants import RAO


def doc(rec=None, *, grants_on=True) -> dict:
    return F.build_document(
        rec or day_record(), tao(), F.NO_BURN, written_at=NOW, grants_on=grants_on
    )


def test_on_it_is_the_day_records_minimum_in_the_feeds_format():
    rec = day_record(min_stake_rao=RAO)
    assert doc(rec)["allowance_min_locked_alpha"] == "1.000000000"
    rec = day_record(min_stake_rao=12 * RAO + 345)
    assert doc(rec)["allowance_min_locked_alpha"] == "12.000000345"


def test_off_the_field_is_absent():
    assert "allowance_min_locked_alpha" not in doc(grants_on=False)


def test_a_zero_minimum_still_needs_a_lock_above_zero():
    assert doc(day_record(min_stake_rao=0))["allowance_min_locked_alpha"] == "0.000000001"


@pytest.mark.parametrize("minimum", [0, 1, RAO, 5 * RAO + 1])
def test_it_is_exactly_the_threshold_the_grant_uses(minimum):
    """At the shown figure a grant can be non-zero; one rao below it, never."""
    rec = day_record(min_stake_rao=minimum)
    shown = F._rao(doc(rec)["allowance_min_locked_alpha"])
    big = 10**12
    kw = {"pool_micro": big, "h_pub": 10 * big, "l_pub": big, "min_stake_rao": minimum}
    assert allowance_micro(l_u=shown * 10**6, **kw) >= 0
    assert allowance_micro(l_u=max(shown, 1), **{**kw, "pool_micro": 10**18}) > 0
    assert allowance_micro(l_u=shown - 1, **kw) == 0


def test_it_follows_the_config_the_grant_job_records():
    cfg = StakeConfig.from_env({"FUGAL_STAKE_MIN_ALPHA": "2.5"})
    rec = day_record(min_stake_rao=cfg.min_stake_rao)
    assert doc(rec)["allowance_min_locked_alpha"] == "2.500000000"


@pytest.mark.parametrize("on", [True, False])
def test_the_writer_passes_the_switch(tmp_path, on):
    w = F.FeedWriter(
        chain=SimpleNamespace(
            finalized_head=lambda: SimpleNamespace(block=1500), subnet_tao=lambda n, b: tao()
        ),
        lock_day=lambda: day_record(min_stake_rao=3 * RAO),
        burned=SimpleNamespace(total=lambda e: F.NO_BURN),
        epoch_of=lambda b: 0,
        path=str(tmp_path / F.FILENAME),
        clock=lambda: NOW,
        grants_on=on,
    )
    written = json.loads((w.run_once(), (tmp_path / F.FILENAME).read_text())[1])
    if on:
        assert written["allowance_min_locked_alpha"] == "3.000000000"
    else:
        assert "allowance_min_locked_alpha" not in written


def test_a_bad_value_in_the_file_drops_only_that_field(tmp_path):
    d = doc()
    for bad in ("0.000000000", "1", 5, None):
        path = tmp_path / F.FILENAME
        path.write_text(json.dumps({**d, "allowance_min_locked_alpha": bad}))
        body = T.FeedFile(str(path), wall=lambda: NOW + 60).body()
        assert body is not None, bad
        served = json.loads(body)
        assert "allowance_min_locked_alpha" not in served
        assert served["public_alpha_locked"] == d["public_alpha_locked"]
    with pytest.raises(ValueError):
        F.check_document({**d, "allowance_min_locked_alpha": "0.000000000"})


def test_served_as_written_and_dropped_by_an_older_reader(tmp_path):
    d = doc(day_record(min_stake_rao=RAO))
    F.write_document(str(tmp_path / F.FILENAME), d)
    served = json.loads(T.FeedFile(str(tmp_path / F.FILENAME), wall=lambda: NOW + 60).body())
    assert served["allowance_min_locked_alpha"] == "1.000000000"
    older = {k: d[k] for k in F.REQUIRED_FIELDS}
    assert F.check_document(older) == older
    assert dataclasses.replace(day_record(), min_stake_rao=RAO).min_stake_rao == RAO
