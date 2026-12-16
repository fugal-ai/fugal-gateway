"""The rehearsal's later phases: the earning rules on live requests, the block-based switch
of the ledger scorer, and the stale-weights measurement on the chain.

Called by ``rehearsal/run.py`` after the happy path and the measurements, with the chain,
the relay, the gateway and the miner still up.

- ``earnings``: one request the buyer can only partly pay (the balance is spent down
  elsewhere while the request is in flight, after its reservation was taken), and one
  whose provider, and so the miner's relay, reports far more usage than the request could
  have used. The journal, the request log and the signed ledger must show the scaled
  earning and the capped usage.
- ``activation``: validators with no scorer setting (``FUGAL_INFERENCE_SCORER`` unset),
  the activation block set a few epochs ahead through ``FUGAL_INFERENCE_LEDGER_ON_BLOCK``
  (the non-mainnet route): burn before it, the ledger from it; then
  ``FUGAL_INFERENCE_LEDGER_OFF_BLOCK``: burn again.
- ``stale_weights``: when the validators' last mechanism-1 weights are older than the
  chain's activity cutoff for the subnet, the chain pays mechanism 1's miner budget to
  nobody. Measured at the flip.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

from rehearsal.run import STRIDE, VALIDATORS, Rehearsal, StepFailed, wait_until

INFLATED = {"prompt_tokens": 5_000_000, "completion_tokens": 999_999, "total_tokens": 5_999_999}
SPENT_DOWN_TO_MICRO = 10


# ---------------------------------------------------------------------------- helpers


def provider_set(r: Rehearsal, **behaviour: Any) -> dict:
    import httpx

    with httpx.Client(verify=False, timeout=5) as c:  # noqa: S501 - our own stand-in
        resp = c.post(f"https://127.0.0.1:{r.ports['provider']}/_rehearsal/set", json=behaviour)
        resp.raise_for_status()
        return resp.json()


def epoch_rows(r: Rehearsal, epoch_index: int) -> list[dict]:
    path = r.out / "gw" / "journal.sqlite"
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM requests WHERE epoch_index = ? ORDER BY request_id", (epoch_index,)
        ).fetchall()
        return [dict(x) for x in rows]
    finally:
        con.close()


def settled_row(r: Rehearsal, rid: str) -> dict:
    return wait_until(
        f"request {rid} to settle with an epoch",
        lambda: (
            (x := r.journal_row(rid))
            and x["state"] in ("settled", "rejected")
            and x["epoch_index"] is not None
            and x
        ),
        400,
        2,
    )


def next_epoch_start(r: Rehearsal, *, margin: int = 5) -> int:
    e = r.epoch_of(r.block()) + 1
    r.wait_block(e * r.bpe + margin)
    return e


def all_burn(r: Rehearsal, line: dict) -> bool:
    """A submitted vector that is all to the burn UID (the burn-only path may submit it as
    a float weight; the ledger path as the integer 65535)."""
    weights = list(line.get("weights") or [])
    return (
        line.get("status") == "set"
        and list(line.get("uids") or []) == [r.burn_uid]
        and len(weights) == 1
        and float(weights[0]) > 0
    )


def paid_request(r: Rehearsal) -> dict:
    r.set_buyer()
    status, meta, _ = r.buy(stream=False)
    if status != 200 or meta.get("supplier") != "miner":
        raise StepFailed(f"the request was not served by the miner: {status} {meta}")
    return meta


# ---------------------------------------------------------------------------- earnings


def earnings(r: Rehearsal, happy: dict) -> None:
    from fugal_gateway.contracts.money import PriceRow, Usage, pico_to_nano_earning, price
    from fugal_gateway.finalizer.artifact import AGGREGATED, aggregate, effective_earn_pico
    from tests.app import world as W

    rep = r.report
    r.say("earnings: a buyer who can only partly pay, and a relay that over-reports usage")

    # ---- (a) partly paid: admitted on $5 (the reservation fits), the balance is spent
    # down to 10 micro elsewhere while the answer is still streaming, then it settles.
    r.set_buyer()
    provider_set(r, usage_delay_s=6.0)
    calls_before = r.provider_calls()["calls"]
    out: dict[str, Any] = {}

    def ask() -> None:
        out["status"], out["meta"], out["text"] = r.buy(stream=False)

    t = threading.Thread(target=ask)
    t.start()
    try:
        wait_until(
            "the partly paid request to reach the provider",
            lambda: r.provider_calls()["calls"] > calls_before,
            60,
            0.1,
        )
        r.set_buyer(credit_micro=SPENT_DOWN_TO_MICRO)  # spent elsewhere, after admission
        t.join(120)
    finally:
        provider_set(r, usage_delay_s=0.0)
    meta = out.get("meta") or {}
    if out.get("status") != 200 or meta.get("supplier") != "miner":
        raise StepFailed(f"the partly paid request was not served by the miner: {out}")
    partial = settled_row(r, meta["request_id"])
    eff = effective_earn_pico(partial)
    want = int(partial["miner_earn_pico"]) * SPENT_DOWN_TO_MICRO // int(partial["bill_micro"])
    rep.check(
        "earnings",
        "partly paid: collected is what the balance held (10 micro), the miner's effective "
        "earning is scaled by collected / bill, rounded down",
        partial["state"] == "settled"
        and partial["collected_micro"] == SPENT_DOWN_TO_MICRO < partial["bill_micro"]
        and eff == want < int(partial["miner_earn_pico"]),
        {
            k: partial[k]
            for k in (
                "request_id",
                "bill_micro",
                "collected_micro",
                "balance_micro",
                "miner_earn_pico",
                "epoch_index",
            )
        }
        | {"effective_earn_pico": eff},
    )
    rep.measure(
        "earnings.partly_paid",
        {
            "bill_micro": partial["bill_micro"],
            "collected_micro": partial["collected_micro"],
            "miner_earn_pico": partial["miner_earn_pico"],
            "effective_earn_pico": eff,
            "effective_ndollars": pico_to_nano_earning(eff),
            "full_ndollars": pico_to_nano_earning(int(partial["miner_earn_pico"])),
        },
    )

    # ---- (b) over-reported usage: the provider (so the relay) reports 5,000,000 prompt
    # tokens and 999,999 completion tokens for a short question with max_tokens 4096.
    anomalies_before = (
        r.serve_health().get("budget", {}).get("anomalies", {}).get("miner_usage_over_bound", 0)
    )
    provider_set(r, usage=INFLATED)
    try:
        meta = paid_request(r)
    finally:
        provider_set(r, usage=None)
    capped = settled_row(r, meta["request_id"])
    retail = W.RETAIL
    route_price = PriceRow(
        in_pico=retail.in_pico * (10_000 - 2000) // 10_000,
        out_pico=retail.out_pico * (10_000 - 2000) // 10_000,
    )
    bounded = Usage(input_tokens=int(capped["input_tokens"]), output_tokens=4096)
    log = (r.logs / "serve.log").read_text(errors="replace")
    line = next(
        (
            json.loads(ln[ln.index("request {") + len("request ") :])
            for ln in log.splitlines()
            if "miner_usage_capped" in ln and meta["request_id"] in ln and "request {" in ln
        ),
        {},
    )
    anomalies = (
        r.serve_health().get("budget", {}).get("anomalies", {}).get("miner_usage_over_bound", 0)
    )
    rep.check(
        "earnings",
        "over-reported usage: billed and earned at the bounds (input at the gateway's prompt "
        "estimate, output at the 4096 sent), collected in full",
        capped["state"] == "settled"
        and int(capped["output_tokens"]) == 4096
        and 0 < int(capped["input_tokens"]) < INFLATED["prompt_tokens"]
        and int(capped["miner_earn_pico"])
        == int(capped["cost_pico"])
        == price(route_price, bounded)
        and capped["collected_micro"] == capped["bill_micro"]
        and effective_earn_pico(capped) == int(capped["miner_earn_pico"]),
        {
            k: capped[k]
            for k in (
                "request_id",
                "input_tokens",
                "output_tokens",
                "miner_earn_pico",
                "bill_micro",
                "collected_micro",
                "epoch_index",
            )
        }
        | {"reported": INFLATED},
    )
    rep.check(
        "earnings",
        "over-reported usage: the request log carries the reported figures, the worker is "
        "faulted (usage_over_bound) and /health counts it",
        line.get("miner_usage_capped", {}).get("over") == ["input", "output"]
        and "usage_over_bound" in log
        and anomalies == anomalies_before + 1,
        {"miner_usage_capped": line.get("miner_usage_capped"), "anomaly_count": anomalies},
    )
    rep.measure(
        "earnings.usage_capped",
        {
            "reported_input": INFLATED["prompt_tokens"],
            "reported_output": INFLATED["completion_tokens"],
            "billed_input": capped["input_tokens"],
            "billed_output": capped["output_tokens"],
            "earning_at_bound_pico": capped["miner_earn_pico"],
            "earning_if_believed_pico": price(
                route_price,
                Usage(
                    input_tokens=INFLATED["prompt_tokens"],
                    output_tokens=INFLATED["completion_tokens"],
                ),
            ),
        },
    )

    # ---- the signed ledgers of those epochs hold exactly the effective earnings
    for e in sorted({int(partial["epoch_index"]), int(capped["epoch_index"])}):
        files = r.wait_ledger(e, timeout=400)
        got = [json.loads(x) for x in files[AGGREGATED].splitlines() if x.strip()]
        expect = aggregate(epoch_rows(r, e), epoch_id=r.epoch_id(e), epoch_index=e)
        mine = [x for x in got if x["miner_hotkey"] == r.hotkeys["dr_m1"]]
        rep.check(
            "earnings",
            f"the signed ledger of {r.epoch_id(e)} holds the effective earnings of the journal "
            "rows (scaled and capped), nothing more",
            got == expect and len(mine) == 1,
            {"ledger": mine, "from_journal": [x for x in expect if x in mine] or expect},
        )
    # The worker took one failure mark; it must still serve.
    meta = paid_request(r)
    rep.check(
        "earnings",
        "after one usage fault the worker still serves (one failure mark, not a suspension)",
        meta.get("supplier") == "miner",
        meta.get("request_id"),
    )


# ---------------------------------------------------------------------------- activation


def activation(r: Rehearsal, happy: dict) -> None:
    """Validators with no scorer setting; the activation block a few epochs ahead."""
    rep = r.report
    r.say("activation: the ledger scorer turned on, then off, by block (non-mainnet route)")

    def env(on: int, off: int | None = None) -> dict[str, str]:
        out = {"FUGAL_INFERENCE_SCORER": "", "FUGAL_INFERENCE_LEDGER_ON_BLOCK": str(on)}
        out["FUGAL_INFERENCE_LEDGER_OFF_BLOCK"] = "" if off is None else str(off)
        return out

    # Past the boundary by more than the finality lag: a request now is in epoch e1 (the
    # gateway assigns epochs from the finalized head, a few blocks behind).
    e1 = next_epoch_start(r, margin=40)
    on = (e1 + 1) * r.bpe
    off = (e1 + 2) * r.bpe
    rep.measure(
        "activation.blocks",
        {"before_epoch": e1, "on_block": on, "off_block": off, "blocks_per_epoch": r.bpe},
    )
    # A request in epoch e1, so the ledger the first "on" epoch scores pays the miner.
    meta1 = paid_request(r)
    before = r.run_validators("act-before", extra=env(on))
    rep.check(
        "activation",
        f"before the activation block ({on}): both validators burn, reason before_activation",
        all(
            all_burn(r, before[c])
            and "before_activation" in str(before[c].get("detail"))
            and int(before[c].get("epoch_index", -1)) == e1
            for c in VALIDATORS
        ),
        {c: (before[c].get("status"), before[c].get("detail")) for c in VALIDATORS},
    )
    rows_before = {c: r.weights_row(c) for c in VALIDATORS}

    # Epoch e1 + 1: its boundary IS the activation block. The ledger of e1 is scored.
    row1 = settled_row(r, meta1["request_id"])
    if int(row1["epoch_index"]) != e1:
        raise StepFailed(f"the request landed in epoch {row1['epoch_index']}, not {e1}")
    files = r.wait_ledger(e1, timeout=400)
    if r.block() >= (e1 + 1) * r.bpe + r.bpe // 2 - 30:
        raise StepFailed("the ledger of the activation epoch came too late to score")
    offline = r.offline_score(files, e1)
    meta2 = paid_request(r)  # for the epoch after, scored under "off"
    during = r.run_validators("act-on", extra=env(on))
    rep.check(
        "activation",
        "from the activation block: both validators score the ledger and submit the "
        "scorer's vector (miner paid, rest burned)",
        all(
            during[c].get("status") == "set"
            and list(during[c].get("uids") or []) == list(offline["uids"])
            and list(during[c].get("weights") or []) == list(offline["weights"])
            and r.uids["dr_m1"] in offline["uids"]
            for c in VALIDATORS
        ),
        {
            "validators": {
                c: (during[c].get("status"), during[c].get("uids"), during[c].get("weights"))
                for c in VALIDATORS
            },
            "offline": (offline["uids"], offline["weights"]),
            "rows_before": rows_before,
            "rows_now": {c: r.weights_row(c) for c in VALIDATORS},
        },
    )

    # Epoch e1 + 2: its boundary is the deactivation block; the ledger of e1 + 1 exists.
    row2 = settled_row(r, meta2["request_id"])
    files2 = r.wait_ledger(int(row2["epoch_index"]), timeout=400)
    after = r.run_validators("act-off", extra=env(on, off))
    rep.check(
        "activation",
        f"from the deactivation block ({off}): both validators burn again, reason "
        "deactivated, though a ledger paying the miner is published",
        int(row2["epoch_index"]) == e1 + 1
        and bool(files2)
        and all(
            all_burn(r, after[c])
            and "deactivated" in str(after[c].get("detail"))
            and int(after[c].get("epoch_index", -1)) == e1 + 2
            for c in VALIDATORS
        ),
        {
            "validators": {c: (after[c].get("status"), after[c].get("detail")) for c in VALIDATORS},
            "ledger_epoch": row2["epoch_index"],
            "rows_now": {c: r.weights_row(c) for c in VALIDATORS},
        },
    )


# ---------------------------------------------------------------------------- stale weights


def activity_cutoff(r: Rehearsal) -> dict:
    """The activity cutoff the v493 epoch applies: ActivityCutoffFactorMilli x tempo / 1000
    (the ActivityCutoff storage item is not read by the epoch)."""
    q, st, n = r.dri._q, r.st, r.netuid
    tempo = int(q(st, "Tempo", [n]))
    factor = int(q(st, "ActivityCutoffFactorMilli", [n]))
    return {
        "tempo": tempo,
        "factor_milli": factor,
        "cutoff_blocks": max(1, factor * tempo // 1000),
        "ActivityCutoff_storage (unused by the epoch)": int(q(st, "ActivityCutoff", [n])),
    }


def stale_weights(r: Rehearsal, happy: dict, *, split_label: str) -> dict:
    """Read every chain epoch from the validators' last mechanism-1 submission until well
    past the activity cutoff: what mechanism 1 paid its miners at each, and whether each
    validator was still active there (LastUpdate + cutoff >= epoch block)."""
    rep, st, n = r.report, r.st, r.netuid
    cut = activity_cutoff(r)
    cutoff = cut["cutoff_blocks"]
    last = {c: r.last_update(c) for c in VALIDATORS}
    start = min(last.values())
    end = max(last.values()) + cutoff + 4 * cut["tempo"]
    r.wait_block(end + 2, timeout=900)
    epochs = []
    for b in range(start + 1, end + 1):
        if int(r.dri._q(st, "LastEpochBlock", [n], block=b)) != b:
            continue
        m1 = r.dri._miner_emission(st, b, n + STRIDE) or []
        inc = r.dri._ints(r.dri._q(st, "Incentive", [n + STRIDE], block=b))
        active = {c: last[c] + cutoff >= b for c in VALIDATORS}
        epochs.append(
            {
                "epoch_block": b,
                "active": active,
                "paid_mech1_rao": sum(m1),
                "incentive_sum": sum(inc),
            }
        )
    fresh = [e for e in epochs if any(e["active"].values())]
    stale = [e for e in epochs if not any(e["active"].values())]
    result = {"split": split_label, "cutoff": cut, "last_update_mech1": last, "epochs": epochs}
    rep.measure(f"stale_weights.{split_label}", result)
    rep.check(
        "stale weights",
        f"({split_label}) mechanism 1 is paid while a validator's weights are within the "
        "activity cutoff and paid to NOBODY once both are past it (the chain epochs flip "
        "exactly at LastUpdate + cutoff)",
        bool(fresh)
        and bool(stale)
        and all(e["paid_mech1_rao"] > 0 for e in fresh)
        and all(e["paid_mech1_rao"] == 0 and e["incentive_sum"] == 0 for e in stale),
        {
            "cutoff_blocks": cutoff,
            "last_update": last,
            "fresh": [(e["epoch_block"], e["paid_mech1_rao"]) for e in fresh],
            "stale": [(e["epoch_block"], e["paid_mech1_rao"]) for e in stale],
        },
    )
    return result


def run_all(r: Rehearsal, happy: dict, phases: set[str]) -> None:
    import traceback

    for name, fn in (("earnings", earnings), ("activation", activation)):
        if name not in phases:
            continue
        try:
            fn(r, happy)
        except Exception as e:  # noqa: BLE001 - one phase's failure does not stop the next
            r.report.check(
                name,
                "ran to completion",
                False,
                f"{type(e).__name__}: {e}\n{traceback.format_exc()[-1200:]}",
            )


__all__ = ["activation", "earnings", "run_all", "stale_weights", "time"]
