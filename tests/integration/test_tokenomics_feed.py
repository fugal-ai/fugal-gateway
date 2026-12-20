"""The public tokenomics feed end to end, in the whole loop of ``world.py`` (the serving
gateway and the control process built by the command line's own builders, sharing one miner
state directory): control writes the file from the day record the grant job stored, the
finalizer's published epochs and a fresh read of the subnet's TAO; serve answers it without
a chain read."""

from __future__ import annotations

import os

import httpx
import pytest

from fugal_gateway.credits import feed as F
from fugal_gateway.credits.grants import lockers_reserve
from fugal_gateway.finalizer.artifact import check_artifact
from fugal_gateway.finalizer.epoch import PUBLISHED
from fugal_gateway.handlers import tokenomics as T
from tests.integration.test_credits_miners import (  # noqa: F401 - the fixture
    GRANTS_ENV,
    close_epoch_2,
    connects,
    grant_lock,
)

from .world import BLOCKS_PER_EPOCH, NETUID, build_loop

FEED_ENV = {**GRANTS_ENV, "FUGAL_GATEWAY_TOKENOMICS_FEED": "1"}


async def get_feed(loop, headers=None) -> httpx.Response:
    transport = httpx.ASGITransport(app=loop.app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        return await c.get("/v1/tokenomics/live", headers=headers or {})


@pytest.mark.usefixtures("connects")
async def test_control_writes_the_feed_and_serve_answers_it_without_the_chain(tmp_path):
    loop = build_loop(tmp_path, env=FEED_ENV)
    try:
        # Before the first day record: control writes nothing, serve answers 404.
        assert not await loop.job(F.JOB_FEED)
        jobs = (await loop.control_health())["jobs"]
        assert jobs[F.JOB_FEED]["last_error"] == "NoDayRecord"
        assert (await get_feed(loop)).status_code == 404

        await loop.make_active()
        await grant_lock(loop, alpha=100)
        loop.chain.set_subnet_tao(NETUID, pool_rao=265_859_470_940, in_emission_rao=59_996)
        await close_epoch_2(loop)

        assert await loop.job(F.JOB_FEED)
        assert os.path.exists(F.feed_path(loop.miners.state_dir))
        record = loop.ctx.miners.lock_day()
        head = loop.chain.finalized_head().block

        # The serving process cached "no file" for up to 30 s (one file read per 30 s
        # however many callers): a fresh reader stands for that time having passed.
        loop.gw.tokenomics = T.FeedFile(loop.gw.tokenomics.path)
        calls = len(loop.chain.calls)
        r = await get_feed(loop)
        assert len(loop.chain.calls) == calls  # serve read no chain
        assert r.status_code == 200, r.text
        doc = r.json()
        assert doc["as_of_block"] == record.block
        assert doc["owner_hotkey"] == record.owner_hotkey
        assert doc["total_alpha_staked"] == F.whole(record.total_alpha_staked_rao)
        assert doc["public_alpha"] == F.whole(record.h_pub_rao)
        assert doc["public_alpha_locked"] == F.whole(record.l_pub_rao) == "100.000000000"
        assert doc["public_locked_share"] == F.fraction(record.l_pub_rao, record.h_pub_rao)
        assert doc["daily_pool_alpha"] == F.whole(record.pool_day_rao)
        assert doc["daily_lockers_share_alpha"] == F.whole(
            lockers_reserve(record.pool_day_rao, record.h_pub_rao, record.l_pub_rao)
        )
        assert doc["pool_tao"] == "265.859470940"
        assert doc["tao_in_per_day_projection"] == "0.431971200"
        assert doc["tao_as_of_block"] == head  # newer than the day record
        assert head > record.block
        assert doc["day_is_current"] is True and doc["unearned_alpha_fate"] == "burn"
        assert set(doc) == set(F.KNOWN_FIELDS)

        # The burned total: epoch 2 is published, but the head is in epoch 3, when the
        # validators score epoch 2's ledger: it is not counted yet.
        miners = loop.ctx.miners
        published = [
            r.epoch_index for r in miners.finalizer_state.records() if r.status == PUBLISHED
        ]
        assert max(published) == 2
        assert doc["burned_through_epoch"] is None or doc["burned_through_epoch"] < 2

        # Once epoch 4 has started, epoch 2's burn can have happened: it is counted, with
        # the validator's rule, from its own artifact.
        loop.chain.advance(BLOCKS_PER_EPOCH)
        assert await loop.job(F.JOB_FEED)
        loop.gw.tokenomics = T.FeedFile(loop.gw.tokenomics.path)
        doc = (await get_feed(loop)).json()
        expected = 0
        for index in published:
            files = miners.finalizer.artifact_files(index)
            expected += F.unearned_alpha_rao(check_artifact(files), F.earnings_by_hotkey(files))
        assert expected > 0
        assert doc["alpha_burned_unearned_total"] == F.whole(expected)
        assert (doc["burned_since_epoch"], doc["burned_through_epoch"]) == (
            min(published),
            max(published),
        )
        assert doc["burned_epochs_counted"] == len(published)
        assert doc["burned_epochs_unreadable"] == 0
    finally:
        await loop.aclose()


@pytest.mark.usefixtures("connects")
async def test_with_the_switch_off_there_is_no_job_and_no_route(tmp_path):
    loop = build_loop(tmp_path, env=GRANTS_ENV)
    try:
        assert F.JOB_FEED not in (await loop.control_health())["jobs"]
        assert loop.gw.tokenomics is None
        assert (await get_feed(loop)).status_code == 404
        assert not (tmp_path / F.FILENAME).exists()
        assert not os.path.exists(F.feed_path(loop.miners.state_dir))
    finally:
        await loop.aclose()
