"""The whole gateway-side loop, once, end to end: an invited miner registers a worker and
declares an offer; attestation and the checks pass; the snapshot is written; a buyer's
named-model request is served by that miner through the real app; the journal row settles
with the miner's earning; the chain's finalized head passes the epoch boundary; and the
finalizer publishes a signed ledger that holds the earning in nanodollars."""

from __future__ import annotations

import json

from fugal_gateway import control
from fugal_gateway.contracts.money import Usage, pico_to_nano_earning, price
from fugal_gateway.finalizer import check_artifact, verify_b64
from fugal_gateway.finalizer.artifact import (
    AGGREGATED,
    FINALIZED,
    MANIFEST,
    SIGNATURE,
    UPLOAD_ORDER,
    aggregate,
    provider_from_route_id,
)
from fugal_gateway.finalizer.publish import LocalDirPublisher
from tests.app import world as W
from tests.fakes.upstream import DEFAULT_USAGE

from .world import BLOCKS_PER_EPOCH, DISCOUNT_BP, MODEL, NETUID, PROVIDER, TERMS_VERSION

USAGE = Usage(
    input_tokens=DEFAULT_USAGE["prompt_tokens"], output_tokens=DEFAULT_USAGE["completion_tokens"]
)


def published(loop, epoch_id: str) -> dict[str, bytes]:
    root = loop.tmp / "ledger" / "inference" / "v1" / epoch_id
    return {name: (root / name).read_bytes() for name in UPLOAD_ORDER if (root / name).exists()}


async def test_the_whole_loop_from_invite_to_signed_ledger(loop, monkeypatch):
    puts: list[str] = []
    real_put = LocalDirPublisher.put

    def recording_put(self, key, data):
        real_put(self, key, data)
        puts.append(key)

    monkeypatch.setattr(LocalDirPublisher, "put", recording_put)

    # ---- the operator invites; the miner registers a worker and declares an offer
    assert (await loop.register()).status_code == 403  # not invited yet
    code, text = loop.cli("miners", "invite", loop.miner.address)
    assert code == 0 and "invited" in text
    registered = await loop.register()
    assert registered.status_code == 200, registered.text
    worker = registered.json()["worker"]
    worker_id = worker["worker_id"]
    assert worker["attestation"]["state"] == "ok"  # the mock verifier checked the binding
    assert (worker["state"], worker["reason"]) == ("pending", "health_probation")
    offered = await loop.offer()
    assert offered.status_code == 200, offered.text
    assert offered.json()["offer"]["eligible"] is False  # no healthy worker yet

    # ---- the control process's jobs: checks pass, the snapshot is written
    await loop.probes()
    status = await loop.status()
    assert status["workers"][0]["state"] == "active"
    assert status["offers"][0]["eligible"] is True
    assert status["terms"] == {
        "accepted_version": TERMS_VERSION,
        "current_version": TERMS_VERSION,
        "current": True,
    }
    assert (await loop.serve_health())["miners"]["routes"] == 0  # nothing written yet
    await loop.snapshot()
    miners_health = (await loop.serve_health())["miners"]
    assert (miners_health["snapshot"], miners_health["workers"], miners_health["routes"]) == (
        "ok",
        1,
        1,
    )

    # An epoch that ended before any miner request: an empty ledger, so that a
    # validator can tell "nothing earned" from "missing".
    assert await loop.job(control.JOB_FINALIZER)
    assert check_artifact(published(loop, "e00000001"))["rows"] == 0

    # ---- a paying buyer asks for the named model; the miner serves it
    loop.paid()
    before = loop.relay_calls()
    answer = await loop.ask(MODEL)
    assert answer.status_code == 200, answer.text
    meta = answer.json()["fugal"]
    assert meta["supplier"] == "miner"
    assert loop.relay_calls() == before + 1
    assert all(u.calls == 0 for u in loop.upstreams.by_host.values())
    # The relay injected the miner's own key; the gateway sent none of its own.
    sent = loop.relay.forwarded[-1].headers
    assert sent["authorization"].startswith("Bearer sk-test-not-a-real-key")
    assert not any(k.startswith("x-fugal-") for k in sent)

    # ---- the journal row: settled, with the miner's earning and who earned it
    (route,) = loop.gw.miners.routes()
    row = loop.row(meta["request_id"])
    earning = price(route.price, USAGE)
    assert earning > 0
    assert row["state"] == "settled"
    assert (row["miner_hotkey"], row["worker_id"]) == (loop.miner.address, worker_id)
    assert (row["route_id"], row["product_id"]) == (route.route_id, MODEL)
    assert (row["cost_pico"], row["miner_earn_pico"]) == (earning, earning)
    assert row["supplier_class"] == "miner" and row["pay_tier"] == "paid"
    # Retail less the miner's discount; the buyer pays the earning plus the markup.
    retail = W.RETAIL
    assert route.price.in_pico == retail.in_pico * (10_000 - DISCOUNT_BP) // 10_000
    assert earning < row["bill_pico"] <= price(retail, USAGE)
    assert list(loop.sb.settlements) == ["gw:" + meta["request_id"]]
    # The finalizer reads provider and product off this very row.
    assert provider_from_route_id(row) == PROVIDER

    # ---- served-request feedback reaches the registry's tallies
    tally = (await loop.status())["workers"][0]["reliability"]["ok"]
    assert await loop.job(control.JOB_FEEDBACK)
    assert (await loop.status())["workers"][0]["reliability"]["ok"] == tally + 1
    assert await loop.job(control.JOB_FEEDBACK)  # a second pass counts nothing twice
    assert (await loop.status())["workers"][0]["reliability"]["ok"] == tally + 1

    # ---- the finalized head passes the epoch boundary; the ledger is published
    assert await loop.job(control.JOB_FINALIZER)
    assert published(loop, "e00000002") == {}  # epoch 2 is not over at the finalized head
    loop.chain.advance(3 * BLOCKS_PER_EPOCH - loop.chain.finalized_head().block + 5)
    puts.clear()
    assert await loop.job(control.JOB_FINALIZER)

    files = published(loop, "e00000002")
    assert set(files) == set(UPLOAD_ORDER)
    # The artifact's five files, _FINALIZED last, then the unsigned ledger index.
    assert [k.rsplit("/", 1)[1] for k in puts] == [*UPLOAD_ORDER, "index.json"]
    assert puts[-2].endswith("/" + FINALIZED)  # the marker is the artifact's last file
    health = await loop.control_health()
    public_key = bytes.fromhex(health["finalizer"]["public_key"])
    summary = check_artifact(files, public_key=public_key, netuid=NETUID, epoch_index=2)
    assert verify_b64(public_key, files[MANIFEST], files[SIGNATURE])
    assert not verify_b64(public_key, files[MANIFEST] + b" ", files[SIGNATURE])
    assert json.loads(files[MANIFEST])["key_id"] == health["finalizer"]["key_id"]
    rows = [json.loads(line) for line in files[AGGREGATED].splitlines()]
    assert rows == aggregate([loop.row(meta["request_id"])], epoch_id="e00000002", epoch_index=2)
    (ledger_row,) = rows
    assert ledger_row["miner_hotkey"] == loop.miner.address
    assert (ledger_row["product"], ledger_row["provider"]) == (MODEL, PROVIDER)
    assert ledger_row["earnings_ndollars"] == pico_to_nano_earning(earning) > 0
    assert (ledger_row["successful_requests"], ledger_row["failed_requests"]) == (1, 0)
    assert summary["total_earnings_ndollars"] == ledger_row["earnings_ndollars"]
    assert summary["pinned_block"] == 3 * BLOCKS_PER_EPOCH
    assert loop.row(meta["request_id"])["epoch_index"] == 2

    # ---- the control process's own account of all this
    assert health["status"] == "ok"
    assert set(health["jobs"]) == {
        "reconcile",
        control.JOB_TERMS,
        control.JOB_APPROVED,
        control.JOB_CHAIN,
        control.JOB_ATTEST,
        control.JOB_PROBE,
        control.JOB_SNAPSHOT,
        control.JOB_FEEDBACK,
        control.JOB_FINALIZER,
    }
    for name in (control.JOB_PROBE, control.JOB_SNAPSHOT, control.JOB_FEEDBACK):
        assert health["jobs"][name]["runs"] >= 1 and health["jobs"][name]["last_error"] is None
        assert health["jobs"][name]["last_run_at"] is not None
    assert health["registry"]["workers"] == {"active": 1, "pending": 0, "suspended": 0}
    assert health["registry"]["attestation"] == "mock"
    assert health["finalizer"]["last_published"] == 2
    assert health["finalizer"]["last_tick"]["actions"] == [
        ["e00000002", "closed"],
        ["e00000002", "published"],
    ]
    # Counted once, by the pass before the epoch closed; the row has now left the window.
    assert (health["feedback"]["served"], health["feedback"]["window"]) == (1, 1)
    assert await loop.job(control.JOB_FEEDBACK)
    feedback = (await loop.control_health())["feedback"]
    assert (feedback["served"], feedback["failed"], feedback["window"]) == (1, 0, 0)
    assert health["registry"]["catalog_sha256"] == miners_health["catalog_sha256"]


async def test_a_restarted_control_process_republishes_nothing_and_counts_nothing_twice(
    loop, tmp_path
):
    """The state that must survive a restart does: the same journal, registry database,
    finalizer state and feedback cursor give the same ledger and the same tallies."""
    from fugal_gateway import cli

    from .world import FakeEpochClock, FakeResolver

    await loop.make_active()
    loop.paid()
    meta = (await loop.ask(MODEL)).json()["fugal"]
    assert meta["supplier"] == "miner"
    assert await loop.job(control.JOB_FEEDBACK)
    tally = (await loop.status())["workers"][0]["reliability"]
    loop.chain.advance(3 * BLOCKS_PER_EPOCH - loop.chain.finalized_head().block + 5)
    assert await loop.job(control.JOB_FINALIZER)
    first = published(loop, "e00000002")
    assert set(first) == set(UPLOAD_ORDER)

    await loop.ctx.aclose()  # the control process stops ...
    loop.ctx = cli.build_control(  # ... and starts again over the same files
        loop.config,
        loop.env,
        http=loop.sb.client(),
        miners=loop.miners,
        seams=control.Seams(
            chain=loop.chain,
            epoch_clock=FakeEpochClock(BLOCKS_PER_EPOCH),
            relay_http=loop.relay_net,
            resolver=FakeResolver(),
            clock=loop.clock,
        ),
    )
    assert await loop.job(control.JOB_FEEDBACK)
    assert await loop.job(control.JOB_FINALIZER)
    assert published(loop, "e00000002") == first
    assert (await loop.status())["workers"][0]["reliability"] == tally
    health = await loop.control_health()
    assert health["finalizer"]["last_published"] == 2 and health["status"] == "ok"
