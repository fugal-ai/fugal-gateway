"""The rehearsal's negative runs and the measurements that need extra epochs.

Called by ``rehearsal/run.py`` after the happy path, with the chain, the relay, the gateway
and the miner still up. Each run says what it expects, does one thing to the system, and
checks the outcome on chain, in the journal and in the Supabase stand-in. Order matters:
the over-subscription run lowers the chain's TAO/USD price, which climbs back only slowly,
so it is last.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
import traceback
from pathlib import Path
from typing import Any

from rehearsal.run import (
    STRIDE,
    TAO_USD,
    VALIDATORS,
    Rehearsal,
    StepFailed,
    wait_until,
)


def run_all(r: Rehearsal, happy: dict) -> None:
    for name, fn in (
        ("commit-reveal on", commit_reveal_on),
        # With the split unset: the tampered run's all-burn submission, then the pool check
        # inside the activity cutoff of that submission, then the same weights going stale.
        ("tampered artifact, split unset", tampered_split_unset),
        ("artifact missing (real clock)", lambda r, h: artifact_missing(r, h, clock_x=1)),
        ("artifact missing (validator clock x20)", lambda r, h: artifact_missing(r, h, clock_x=20)),
        ("wrong node key", wrong_node_key),
        ("over-subscription", over_subscription),
    ):
        r.say(f"negative / extra: {name}")
        try:
            fn(r, happy)
        except Exception as e:  # noqa: BLE001 - one run's failure does not stop the next
            r.report.check(
                f"neg {name}",
                "ran to completion",
                False,
                f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1200:]}",
            )


# ---------------------------------------------------------------------------- helpers


def next_epoch_start(r: Rehearsal, *, margin: int = 5) -> int:
    """Wait for the next epoch boundary (plus `margin` blocks); return the epoch index."""
    e = r.epoch_of(r.block()) + 1
    r.wait_block(e * r.bpe + margin)
    return e


def serve_dir(r: Rehearsal, name: str, root: Path) -> str:
    """A second static server over `root`, as a ledger store the validators read."""
    import sys

    from rehearsal.run import free_port

    port = free_port()
    r.procs.start(
        name,
        [
            sys.executable,
            "-m",
            "http.server",
            "--bind",
            "127.0.0.1",
            "--directory",
            str(root),
            str(port),
        ],
        env=r.base_env(),
        cwd=r.out,
    )
    url = f"http://127.0.0.1:{port}"
    wait_until(f"the {name} store", lambda: r.http().get(url + "/").status_code in (200, 404), 20)
    return url


def all_burn(r: Rehearsal, line: dict) -> bool:
    return (
        line.get("status") == "set"
        and list(line.get("uids") or []) == [r.burn_uid]
        and list(line.get("weights") or []) == [65535]
    )


# ---------------------------------------------------------------------------- runs


def commit_reveal_on(r: Rehearsal, happy: dict) -> None:
    """submit_u16 with commit-reveal on: the integer vector is committed (timelocked) under
    mechanism 1's own storage index. The reveal is computed for 12 s blocks, so on this
    0.3 s chain it is not expected inside the run; that is reported, not hidden."""
    rep, st, n = r.report, r.st, r.netuid
    r.dri._sudo(st, "sudo_set_commit_reveal_weights_enabled", {"netuid": n, "enabled": True})
    try:
        e = next_epoch_start(r)
        published = r.wait_ledger(e - 1, timeout=200)
        rows_before = {c: r.weights_row(c) for c in VALIDATORS}
        results = r.run_validators("commit-reveal")
        commits = {c: r.last_update(c) for c in VALIDATORS}
        events = {c: r.dri._commit_events(st, commits[c], r.hotkeys[c]) for c in VALIDATORS}
        rep.check(
            "neg commit-reveal",
            "submit_u16 with commit-reveal on: both commits land under index netuid+4096",
            all(
                results[c].get("status") == "set"
                and results[c].get("commit_reveal") is True
                and commits[c] >= e * r.bpe
                and events[c] == [n + STRIDE]
                for c in VALIDATORS
            ),
            {
                c: (results[c].get("status"), results[c].get("detail"), commits[c], events[c])
                for c in VALIDATORS
            },
        )
        rep.check(
            "neg commit-reveal",
            "the committed vector is the scorer's integer vector (not the float path)",
            all(
                results[c].get("weights")
                and all(isinstance(w, int) for w in results[c]["weights"])
                and sum(results[c]["weights"]) == 65535
                for c in VALIDATORS
            ),
            {c: (results[c].get("uids"), results[c].get("weights")) for c in VALIDATORS},
        )
        rep.measure(
            "commit_reveal.rows_unchanged_until_reveal",
            {c: rows_before[c] == r.weights_row(c) for c in VALIDATORS},
        )
        rep.measure("commit_reveal.ledger_epoch", published and r.epoch_id(e - 1))
    finally:
        r.dri._sudo(st, "sudo_set_commit_reveal_weights_enabled", {"netuid": n, "enabled": False})


def paid_ledger(r: Rehearsal) -> tuple[dict[str, bytes], int]:
    """One paid request served by the miner; wait for its epoch's ledger. Returns the
    files and the ledger epoch, early enough in the next epoch for --once validators."""
    for _attempt in range(3):
        r.set_buyer()
        status, meta, _ = r.buy(stream=False)
        if status != 200 or meta.get("supplier") != "miner":
            raise StepFailed(f"the request was not served by the miner: {status} {meta}")
        rid = meta["request_id"]
        row = wait_until(
            "the request's epoch",
            lambda rid=rid: (x := r.journal_row(rid)) and x["epoch_index"] is not None and x,
            400,
            2,
        )
        e = int(row["epoch_index"])
        files = r.wait_ledger(e, timeout=300)
        if r.block() < (e + 1) * r.bpe + r.bpe // 2 - 30:
            return files, e
    raise StepFailed("three ledgers in a row came too late in the next epoch to score")


def tampered_artifact(r: Rehearsal, happy: dict) -> None:
    """One byte of aggregated.jsonl changed: both validators refuse the ledger and burn."""
    rep = r.report
    # A ledger that holds a real row: one paid request, then its epoch's ledger.
    files, ledger_epoch = paid_ledger(r)
    epoch_id = r.epoch_id(ledger_epoch)
    root = r.out / "tampered"
    dest = root / "inference" / "v1" / epoch_id
    dest.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (dest / name).write_bytes(data)
    agg = bytearray(files["aggregated.jsonl"])
    i = agg.find(b'"earnings_ndollars":') + len(b'"earnings_ndollars":')
    if i < len(b'"earnings_ndollars":'):
        raise StepFailed("the ledger to tamper with has no earning row")
    agg[i] = ord("9") if agg[i] != ord("9") else ord("8")  # same size, one byte different
    (dest / "aggregated.jsonl").write_bytes(bytes(agg))
    rep.measure("tampered.changed", {"epoch": epoch_id, "offset": i, "size": len(agg)})
    url = serve_dir(r, "tampered-http", root)
    results = r.run_validators("tampered", extra={"FUGAL_INFERENCE_LEDGER_URL": url})
    rep.check(
        "neg tampered",
        "a ledger with one byte changed in aggregated.jsonl is refused and both validators burn",
        all(all_burn(r, results[c]) for c in VALIDATORS),
        {
            c: (
                results[c].get("status"),
                results[c].get("uids"),
                results[c].get("weights"),
                results[c].get("detail"),
            )
            for c in VALIDATORS
        },
    )
    rows = {c: r.weights_row(c) for c in VALIDATORS}
    rep.check(
        "neg tampered",
        "on chain: mechanism 1 is all to the burn UID",
        all(rows[c] == [(r.burn_uid, 65535)] for c in VALIDATORS),
        rows,
    )
    r.procs.stop("tampered-http")


def artifact_missing(r: Rehearsal, happy: dict, *, clock_x: int = 1) -> None:
    """No artifact at the store. Two validators:

    - a --once validator started past the scorer's cutoff: expected all-burn;
    - a long-running validator (no --once) started at the epoch boundary, as validators
      really run: it answers "pending" and asks again from its wait for the next epoch;
      expected to burn exactly once, at the cutoff, so last epoch's weights do not keep
      paying.

    ``clock_x`` runs the long-running validator's own clock that many times fast
    (``rehearsal/timewarp.py``): its re-ask cadence is in wall seconds (a 30 s sleep, a
    60 s retry) and the window it must land in is 22 blocks, 264 s on finney but about 7 s
    on this chain. With x1 the outcome is decided by that arithmetic; x20 gives the
    cadence-to-block ratio of about 6 s blocks.
    """
    rep = r.report
    tag = f"neg missing x{clock_x}"
    empty = r.out / "empty-store"
    empty.mkdir(exist_ok=True)
    url = serve_dir(r, "empty-http", empty)
    extra = {"FUGAL_INFERENCE_LEDGER_URL": url}

    # Pay the miner first, so "stale" is visible: weights that pay UID dr_m1 are on chain.
    paying = {c: r.weights_row(c) for c in VALIDATORS}
    rep.measure("missing.rows_before", paying)

    # The long-running validator, from the start of an epoch.
    e = next_epoch_start(r, margin=2)
    boundary = e * r.bpe
    env = r.validator_env("dr_val1", extra)
    env["REHEARSAL_CLOCK_X"] = str(clock_x)
    log_dir = Path(env["FUGAL_EPOCH_LOG_DIR"])
    before = len(read_lines(log_dir / "inference.jsonl"))
    from rehearsal.run import GW_ROOT

    r.procs.start(
        f"validator-dr_val1-loop-x{clock_x}",
        [
            r.subnet_py,
            str(GW_ROOT / "rehearsal" / "timewarp.py"),
            "neurons/validator.py",
            "--network",
            "ws://127.0.0.1:9944",
            "--netuid",
            str(r.netuid),
            "--coldkey",
            "dr_val1",
            "--hotkey",
            "default",
            "--mock",
        ],
        env=env,
        cwd=r.subnet,
    )
    # A --once validator for dr_val2, started late enough that its mechanism-1 step is past
    # the cutoff (deadline - 30).
    deadline = (e + 1) * r.bpe - 5
    cutoff = deadline - 30
    # Startup is about 4 s (13 blocks here); the collect block has passed, so the step
    # follows at once and lands between the cutoff and the deadline.
    r.wait_block(cutoff)
    late = r.run_validators(f"missing-late-x{clock_x}", coldkeys=("dr_val2",), extra=extra)[
        "dr_val2"
    ]
    rep.check(
        tag,
        "a --once validator past the cutoff with no artifact burns (not stale weights)",
        all_burn(r, late),
        {
            "status": late.get("status"),
            "uids": late.get("uids"),
            "weights": late.get("weights"),
            "block": late.get("block"),
            "cutoff": cutoff,
            "detail": late.get("detail"),
        },
    )
    r.wait_block(deadline + 6)
    loop_lines = read_lines(log_dir / "inference.jsonl")[before:]
    r.procs.stop(f"validator-dr_val1-loop-x{clock_x}")
    this_epoch = [ln for ln in loop_lines if int(ln.get("epoch_index", -1)) == e]
    landed = r.last_update("dr_val1")
    sets = [ln for ln in this_epoch if ln.get("status") == "set"]
    asks = [ln for ln in this_epoch if ln.get("status") in ("pending", "deferred")]
    burned = (
        len(sets) == 1
        and all_burn(r, sets[0])
        and cutoff <= int(sets[0].get("block", -1)) <= deadline
        and cutoff <= landed <= deadline + 5
        and len(asks) >= 1
    )
    rep.measure(
        f"missing.x{clock_x}.long_running",
        {
            "asks_before_cutoff": [(ln.get("status"), ln.get("block")) for ln in asks],
            "sets": [(ln.get("block"), ln.get("uids"), ln.get("weights")) for ln in sets],
            "cutoff": cutoff,
            "deadline": deadline,
            "last_update": landed,
        },
    )
    if clock_x == 1:
        # On the real clock the outcome is the cadence arithmetic: after a "pending" the next
        # ask is at least 60 s (about 200 blocks here) later, past the 22-block window from
        # the cutoff to the last block a step may start. Checked as that prediction, so a
        # change in either the cadence or the window shows up here; the behaviour itself is
        # checked by the x20 run.
        first_ask = int(asks[0].get("block", 0)) if asks else boundary
        bps = r.report.measurements.get("chain.blocks_per_second") or 3.333
        next_ask = first_ask + int(60 * bps)
        predicted_miss = next_ask > deadline - 8
        ok = (burned and not predicted_miss) or (predicted_miss and not sets)
        rep.check(
            tag,
            "on the real clock (0.3 s blocks) the outcome matches the re-ask cadence: "
            + (
                "the next ask after 'pending' falls past the cutoff window, so no burn "
                "this epoch (finney: a 264 s window, many asks)"
                if predicted_miss
                else "an ask falls in the cutoff window and burns once"
            ),
            ok,
            {
                "first_ask_block": first_ask,
                "earliest_next_ask_block": next_ask,
                "window": [cutoff, deadline - 8],
                "burned_once": burned,
                "lines": [(ln.get("status"), ln.get("block")) for ln in this_epoch],
            },
        )
        r.procs.stop("empty-http")
        return
    rep.check(
        tag,
        "a long-running validator with no artifact asks again while pending and burns "
        "exactly once, at the cutoff (not stale weights)",
        burned,
        {
            "epoch": e,
            "cutoff": cutoff,
            "deadline": deadline,
            "mechanism-1 lines this epoch": [
                (ln.get("status"), ln.get("block"), ln.get("detail", "")[:90]) for ln in this_epoch
            ],
            "LastUpdate[mech1] dr_val1": landed,
            "boundary": boundary,
            "row now": r.weights_row("dr_val1"),
            "row before": paying["dr_val1"],
        },
    )
    r.procs.stop("empty-http")


def _set_node_secret(r: Rehearsal, value: str | None) -> str:
    """Replace the worker's stored node secret in the registry database (fault injection);
    returns the value it had. The value is never printed."""
    db = r.out / "gw" / "miners" / "registry.sqlite"
    con = sqlite3.connect(str(db), timeout=30)
    try:
        (ref,) = con.execute(
            "SELECT node_secret_ref FROM workers WHERE worker_id = ?", (r.worker_id,)
        ).fetchone()
        (old,) = con.execute("SELECT secret FROM node_secrets WHERE ref = ?", (ref,)).fetchone()
        con.execute("UPDATE node_secrets SET secret = ? WHERE ref = ?", (value, ref))
        con.commit()
        return old
    finally:
        con.close()


def _next_snapshot(r: Rehearsal) -> None:
    snap = r.out / "gw" / "miners" / "registry_snapshot.json"
    written = snap.stat().st_mtime
    wait_until("the next snapshot", lambda: snap.stat().st_mtime > written + 0.5, 30, 0.5)


def wrong_node_key(r: Rehearsal, happy: dict) -> None:
    """The gateway holds a node key the relay does not (fault injection: the stored secret is
    changed in the registry database while control runs). Expected: the relay answers 401,
    the gateway faults the worker, the buyer's request fails cleanly (nothing else serves
    this model: a stream that opened answers with an error frame and no text), the journal
    row is abandoned, and the buyer is not charged. Then the right key is put back and the
    worker must serve again."""
    rep = r.report
    original = _set_node_secret(r, "0" * 64)
    try:
        _next_snapshot(r)
        settled_before = dict(r.supabase_state()["settlements"])
        calls_before = r.provider_calls()["calls"]
        status, meta, text = r.buy(stream=True)
        time.sleep(2)
        new = {
            k: v for k, v in r.supabase_state()["settlements"].items() if k not in settled_before
        }
        rid = meta.get("request_id")
        row = r.journal_row(rid) if rid else None
        clean = (status != 200 or (meta.get("stream_error") and not text)) and (
            row is None or row["state"] == "abandoned"
        )
        rep.check(
            "neg node key",
            "the request fails cleanly (an error frame, no text, row abandoned) and nothing "
            "reaches the provider",
            bool(clean) and r.provider_calls()["calls"] == calls_before,
            {
                "status": status,
                "stream_error": meta.get("stream_error"),
                "text": text,
                "journal": row and {k: row[k] for k in ("state", "miner_hotkey", "bill_pico")},
            },
        )
        rep.check(
            "neg node key",
            "the buyer is not charged (no new spend)",
            not new,
            {"new settlements": new},
        )
        log = (r.logs / "serve.log").read_text(errors="replace")
        rep.check(
            "neg node key",
            "the gateway records the relay's 401 as a node-key fault",
            "node_key_rejected" in log,
            [ln for ln in log.splitlines() if "node_key" in ln][-2:],
        )
    finally:
        _set_node_secret(r, original)
    started = time.time()

    def serves_again():
        status, meta, _ = r.buy(stream=False)
        return status == 200 and meta.get("supplier") == "miner"

    try:
        wait_until("the worker to serve again", serves_again, 240, 10)
        ok = True
    except StepFailed:
        ok = False
    rep.check(
        "neg node key",
        "with the right key back, the worker passes its checks and serves again",
        ok,
        f"after {time.time() - started:.0f}s; miners list: "
        + r.gw("miners", "list").stdout.strip()[-300:],
    )


def tampered_split_unset(r: Rehearsal, happy: dict) -> None:
    """The emission split is unset first. Then: the tampered ledger (both validators burn);
    the pool check with no split (the chain divides the miner budget evenly, which
    65535 // count states to within one part in 65535), read from the block those all-burn
    weights landed, inside the activity cutoff; then the same weights going stale."""
    from rehearsal import phases

    r.set_split(None)
    try:
        tampered_artifact(r, happy)
        landed = max(r.last_update(c) for c in VALIDATORS)
        b = landed + 1
        r.wait_block(b + 1)
        r.measure_pool_vs_paid(b, label="split unset", after=landed)
        phases.stale_weights(r, happy, split_label="split unset, all-burn weights")
    finally:
        r.set_split([65535 - 6553, 6553])


def over_subscription(r: Rehearsal, happy: dict) -> None:
    """Miner dollars above the pool: the TAO/USD feed is lowered until the pool is below what
    one request earned. Expected: the miner's weight is all of 65535 but for dust (the burn
    gets only rounding), and the vector still sums to 65535."""
    from fugal_subnet.inference import pool

    from fugal_gateway.contracts.money import pico_to_nano_earning

    rep, st, n = r.report, r.st, r.netuid
    # The smallest split mechanism 1 can have, and the smallest whole TAO/USD price, so the
    # pool is below what a request or two earns even at this chain's alpha price.
    r.set_split([65534, 1])
    r.wait_block(r.block() + 2)
    inputs = pool.read_inputs(st, n, r.block() - 1, mechid=1, blocks_per_epoch=r.bpe)
    alpha_rao = pool.pool_alpha_rao(inputs)
    earned = pico_to_nano_earning(int(happy["row"]["miner_earn_pico"]))
    # tao_usd_micro so that the pool is about a quarter of one request's earning.
    target_micro = max(
        1, earned * pool.NDOLLAR_DIVISOR // 4 // max(1, alpha_rao * inputs.alpha_price_tao_ppb)
    )
    r.tao_usd = target_micro * 1000
    rep.measure(
        "oversubscription.feed",
        {"tao_usd_micro": target_micro, "earning_ndollars": earned, "pool_alpha_rao": alpha_rao},
    )
    wait_until(
        "the low feed on chain",
        lambda: int(r.dri._q(st, "TaoUsdPrice")["accepted"]) == r.tao_usd,
        60,
    )
    try:
        r.set_buyer()
        status, meta, _ = r.buy(stream=False)
        if status != 200 or meta.get("supplier") != "miner":
            raise StepFailed(f"the over-subscription request was not served: {status} {meta}")
        rid = meta["request_id"]
        row = wait_until(
            "the request's epoch",
            lambda: (x := r.journal_row(rid)) and x["epoch_index"] is not None and x,
            400,
            2,
        )
        e_req = int(row["epoch_index"])
        files = r.wait_ledger(e_req, timeout=300)
        if r.block() >= (e_req + 1) * r.bpe + r.bpe // 2 - 30:
            raise StepFailed("the over-subscribed ledger came too late in the next epoch to score")
        summary = json.loads(files["epoch_summary.json"])
        rep.measure("oversubscription.summary", summary)
        if summary["total_earnings_ndollars"] <= summary["pool_ndollars"]:
            raise StepFailed(
                "the ledger is not over-subscribed: "
                f"{summary['total_earnings_ndollars']} <= {summary['pool_ndollars']}"
            )
        offline = r.offline_score(files, e_req)
        results = r.run_validators("oversubscribed")
        w = dict(zip(offline["uids"], offline["weights"], strict=True))
        miner = r.uids["dr_m1"]
        rep.check(
            "neg oversubscribed",
            "the miner's weight scales to the whole vector and the burn is dust",
            w.get(miner, 0) >= 65535 - 1 and sum(offline["weights"]) == 65535,
            {
                "offline": w,
                "pool_ndollars": summary["pool_ndollars"],
                "total_earnings_ndollars": summary["total_earnings_ndollars"],
            },
        )
        rep.check(
            "neg oversubscribed",
            "both validators submitted that vector",
            all(
                results[c].get("status") == "set"
                and list(results[c].get("uids")) == list(offline["uids"])
                and list(results[c].get("weights")) == list(offline["weights"])
                for c in VALIDATORS
            ),
            {
                c: (results[c].get("status"), results[c].get("uids"), results[c].get("weights"))
                for c in VALIDATORS
            },
        )
    finally:
        r.tao_usd = TAO_USD
        r.set_split([65535 - 6553, 6553])


def read_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


__all__ = ["run_all", "shutil"]
