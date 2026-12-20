"""burn_miner_revenue: the weekly buy-and-burn of the dollars collected on miner routes
(tokenomics v8, rule 3; design spec 4.4 C). Run by hand by the owner. It holds no wallet key
and signs nothing: it prints the ``add_stake_burn`` call for the owner to submit, then
records the burn from the chain once it is in a block.

    # what it would read; sends nothing, reads no key (the default)
    python -m tools.burn_miner_revenue --from 2026-12-12T00:00:00Z --to 2026-12-19T00:00:00Z
    # read the site database, Stripe and the chain; print the amounts, the call and the plan
    python -m tools.burn_miner_revenue --live --from ... --to ... --plan-out plan.json
    # after the owner's extrinsic is in a finalized block: write the alpha_burn_batches row
    # from that plan (nothing is recomputed; a burn above the planned TAO is refused)
    python -m tools.burn_miner_revenue --live --record --plan plan.json --block 9800000 \\
        --tx 0x... --from ... --to ...

The window is ``[--from, --to)`` in UTC, and must have ended. A window that overlaps a
recorded batch is refused, so no dollar is burned twice. The arithmetic and its rules
(what counts, what was collected, the realized card-fee ratio, the slippage limit) are in
``fugal_gateway/credits/burn.py``; the readers in ``fugal_gateway/credits/burn_sources.py``.

Environment (needed by ``--live`` only, never printed):

    FUGAL_SUPABASE_URL          the site database
    FUGAL_SUPABASE_SERVICE_KEY  its service_role key
    FUGAL_STRIPE_READ_KEY       a Stripe RESTRICTED key with read access to Balance
                                Transactions (not the secret key); not needed by --record

The chain is read (read only) through the bittensor SDK when the hotkey, the TAO/USD price
or the limit is not given on the command line, and always for ``--record`` (the event, and
``SubnetOwnerHotkey[70]`` at its block, whatever ``--hotkey`` says). The chain's TAO/USD is
the larger of its accepted price and its feed, rounded up (fewer TAO, never more);
``--tao-usd`` overrides it and the output says which was used.

Not deducted, so the owner checks them before signing (``credits/burn.py``): admin or
goodwill credit that cancelled a debt, leftover starter credit a purchaser spent at miners,
refunds and disputes booked after the window, and Stripe fees not on a charge (dispute fees,
Radar, monthly or payout fees). Refunds and disputes booked IN the window are taken off.

Exit: 0 done; 1 a source failed (nothing written); 2 refused (flags, keys, an overlap).
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from collections.abc import Mapping, Sequence
from typing import TextIO

import httpx

from fugal_gateway.credits import burn as B
from fugal_gateway.credits.burn_sources import (
    BurnChain,
    SourceError,
    StripeFees,
    SubstrateBurnChain,
    WebLedger,
    owner_hotkey_or,
)

ENV_URL = "FUGAL_SUPABASE_URL"
ENV_SERVICE_KEY = "FUGAL_SUPABASE_SERVICE_KEY"
ENV_STRIPE_KEY = "FUGAL_STRIPE_READ_KEY"


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m tools.burn_miner_revenue",
        description="Weekly burn of miner-route revenue: prints the add_stake_burn call; "
        "never signs.",
    )
    p.add_argument("--from", dest="start", required=True, help="window start, UTC ISO 8601")
    p.add_argument("--to", dest="end", required=True, help="window end (exclusive), UTC ISO 8601")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="the default")
    mode.add_argument("--live", action="store_true", help="read the sources")
    p.add_argument("--record", action="store_true", help="write the batch row (needs --live)")
    p.add_argument("--block", type=int, help="with --record: the block holding the burn")
    p.add_argument("--tx", help="with --record: the burn extrinsic's hash (0x...)")
    p.add_argument("--plan", help="with --record: the plan step's PLAN-JSON (a file)")
    p.add_argument("--plan-out", help="plan step: also write the PLAN-JSON to this file")
    p.add_argument("--tao-usd", help="TAO price in dollars (default: the chain's)")
    p.add_argument("--hotkey", help="hotkey to burn through (default: SubnetOwnerHotkey[70])")
    p.add_argument(
        "--limit-price", type=int, help="limit in rao per alpha (default: spot + slippage)"
    )
    p.add_argument("--max-slippage-bps", type=int, default=B.DEFAULT_MAX_SLIPPAGE_BPS)
    p.add_argument(
        "--collected-micro",
        type=int,
        help="what was collected, from the gateway journal (default: gross less the debt bound)",
    )
    p.add_argument(
        "--assume-fee-bps",
        type=int,
        help="the card-fee ratio to use ONLY when Stripe shows no charge in the window or the "
        "30 days before it (never replaces realized fees)",
    )
    p.add_argument("--network", default="finney", help="chain to read (finney or ws://...)")
    return p.parse_args(list(argv))


def _dry_run(
    args: argparse.Namespace, window: B.Window, env: Mapping[str, str], out: TextIO
) -> int:
    have = {
        name: bool((env.get(name) or "").strip())
        for name in (ENV_URL, ENV_SERVICE_KEY, ENV_STRIPE_KEY)
    }
    trailing = window.end - dt.timedelta(days=B.TRAILING_FEE_DAYS)
    lines = [
        "DRY RUN: nothing was read or sent. With --live it would:",
        f"  1. read gateway_settlements with tier in (paid, stake), bill_micro > 0, created_at "
        f"in {window.text()}; sum bill_micro over supplier_class = 'miner'",
        "  2. read profiles.credit_micro < 0 of those accounts (the bound on what was not "
        "collected)"
        if args.collected_micro is None
        else f"  2. take {args.collected_micro} micro as collected (--collected-micro)",
        "  3. read Stripe balance transactions (charge, payment) created in the window, or "
        f"from {B.iso(trailing)} if it has none; fee ratio = min(1, fee / amount)"
        + (
            ""
            if args.assume_fee_bps is None
            else f"; {args.assume_fee_bps} bps only if neither has a charge"
        ),
        "     and take off the refunds and disputes Stripe booked in the window",
        "  4. burn = floor(collected x (1 - ratio)); TAO = floor(burn / TAO price), rounded down",
        "  5. read alpha_burn_batches and refuse if a recorded window overlaps this one",
        "  6. print the add_stake_burn call (netuid 70) for you to sign",
        "",
        "environment: " + ", ".join(f"{k} {'set' if v else 'MISSING'}" for k, v in have.items()),
    ]
    out.write("\n".join(lines) + "\n")
    return 0


def _missing_keys(env: Mapping[str, str], *, record: bool = False) -> list[str]:
    names = (ENV_URL, ENV_SERVICE_KEY) if record else (ENV_URL, ENV_SERVICE_KEY, ENV_STRIPE_KEY)
    return [n for n in names if not (env.get(n) or "").strip()]


def _amounts(
    args: argparse.Namespace, window: B.Window, ledger: WebLedger, stripe: StripeFees
) -> tuple[B.MinerRevenue, B.Collected, B.FeeRatio, int]:
    rows = ledger.settlements(window)
    revenue = B.sum_miner_revenue(rows, window)
    debt = None
    if args.collected_micro is None:
        debt = B.debt_micro(ledger.balances(list(revenue.users)))
    refunds, _ = B.stripe_refunds_micro(
        stripe.transactions(window.start, window.end, B.STRIPE_REFUND_TYPES)
    )
    collected = B.collected_base(
        revenue, debt_bound=debt, override=args.collected_micro, refunds_micro=refunds
    )
    in_window = B.stripe_fee_ratio(
        stripe.transactions(window.start, window.end), B.FEE_SOURCE_WINDOW
    )
    trailing = None
    if not in_window.charges:
        start = window.end - dt.timedelta(days=B.TRAILING_FEE_DAYS)
        trailing = B.stripe_fee_ratio(stripe.transactions(start, window.end), B.FEE_SOURCE_TRAILING)
    try:
        fees = B.pick_fee_ratio(in_window, trailing)
    except B.BurnError:
        if args.assume_fee_bps is None:
            raise
        fees = B.assumed_fee_ratio(args.assume_fee_bps)  # only when Stripe has no charge
    burn = B.net_burn_micro(collected.collected_micro, fees)
    return revenue, collected, fees, burn


def main(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    *,
    http: httpx.Client | None = None,
    chain: BurnChain | None = None,
    now: dt.datetime | None = None,
) -> int:
    env = os.environ if env is None else env
    out = out or sys.stdout
    args = parse_args(argv)
    try:
        window = B.parse_window(args.start, args.end, now=now or dt.datetime.now(dt.UTC))
        if args.hotkey:
            B.check_hotkey(args.hotkey)
        if args.record and not args.live:
            raise B.BurnError("--record writes a row: it needs --live")
        if args.record and (args.block is None or not args.tx or not args.plan):
            raise B.BurnError("--record needs --plan, --block and --tx")
        if not args.live:
            return _dry_run(args, window, env, out)
        missing = _missing_keys(env, record=args.record)
        if missing:
            raise B.BurnError("--live needs " + ", ".join(missing) + " in the environment")
    except B.BurnError as e:
        out.write(f"refused: {e}\n")
        return 2

    owns_http = http is None
    client = http or httpx.Client()
    try:
        ledger = WebLedger(client, env[ENV_URL].strip(), env[ENV_SERVICE_KEY].strip())
        if args.record:
            return _record(args, window, ledger, chain, out)
        stripe = StripeFees(client, env[ENV_STRIPE_KEY].strip())
        return _live(args, window, ledger, stripe, chain, out)
    except B.BurnError as e:
        out.write(f"refused: {e}\n")
        return 2
    except SourceError as e:
        out.write(f"failed: {e}\nNothing was written.\n")
        return 1
    finally:
        if owns_http:
            client.close()


def _refuse_overlap(window: B.Window, ledger: WebLedger) -> None:
    hits = B.overlapping(window, ledger.batches(window))
    if hits:
        shown = ", ".join(f"[{h.get('window_from')}, {h.get('window_to')})" for h in hits)
        raise B.BurnError(f"the window overlaps recorded burn batches: {shown}")


def _record(
    args: argparse.Namespace,
    window: B.Window,
    ledger: WebLedger,
    chain: BurnChain | None,
    out: TextIO,
) -> int:
    """Write the batch row from the plan step's figures and the chain's event."""
    try:
        with open(args.plan, encoding="utf-8") as f:
            planned = B.parse_plan(f.read())
    except OSError as e:
        raise B.BurnError(f"--plan: cannot read {args.plan} ({type(e).__name__})") from e
    if planned.window != window:
        raise B.BurnError(
            f"--plan is for {planned.window.text()}, not {window.text()}: give the same window"
        )
    _refuse_overlap(window, ledger)
    tx = str(args.tx).strip().lower()
    if ledger.batch_with_hash(tx if tx.startswith("0x") else "0x" + tx):
        raise B.BurnError(f"extrinsic {args.tx} is already recorded")
    chain = chain or SubstrateBurnChain.connect(args.network)
    event = B.find_burn_event(chain.block_record(args.block), args.tx)
    # Always the chain's owner hotkey at the burn's block, whatever --hotkey says.
    owner = chain.owner_hotkey(planned.netuid, args.block)
    row = B.batch_row(planned, event, block=args.block, tx_hash=args.tx, owner_hotkey=owner)
    ledger.insert_batch(row)
    out.write("recorded one alpha_burn_batches row:\n")
    for k, v in row.items():
        out.write(f"  {k:<26} {v}\n")
    return 0


def _live(
    args: argparse.Namespace,
    window: B.Window,
    ledger: WebLedger,
    stripe: StripeFees,
    chain: BurnChain | None,
    out: TextIO,
) -> int:
    _refuse_overlap(window, ledger)
    revenue, collected, fees, burn = _amounts(args, window, ledger, stripe)

    if burn == 0:
        out.write(
            f"window {window.text()}: {revenue.rows} miner rows, collected base "
            f"${B.usd_text(collected.collected_micro)}: nothing to burn.\n"
        )
        return 0
    need_chain = not (args.hotkey and args.tao_usd and args.limit_price is not None)
    block = None
    if need_chain:
        chain = chain or SubstrateBurnChain.connect(args.network)
        block = chain.finalized_block()
    if args.tao_usd:
        tao_usd, tao_src = B.parse_usd_micro(args.tao_usd, "--tao-usd", round_up=True), "--tao-usd"
    else:
        assert chain is not None and block is not None
        tao_usd = chain.tao_usd_micro(B.NETUID, block)
        tao_src = f"chain at block {block}: max(accepted, feed), rounded up"
    if args.limit_price is not None:
        if args.limit_price < 1:
            raise B.BurnError("--limit-price must be at least 1 rao per alpha")
        limit, limit_src = args.limit_price, "--limit-price"
    else:
        assert chain is not None and block is not None
        spot = chain.spot_price_rao_per_alpha(B.NETUID, block)
        limit = B.limit_price(spot, args.max_slippage_bps)
        limit_src = f"spot {spot} at block {block} + {args.max_slippage_bps} bps"
    hotkey, hotkey_src = owner_hotkey_or(chain if need_chain else None, args.hotkey, block)
    warnings = []
    if args.hotkey and need_chain and chain is not None and block is not None:
        owner = chain.owner_hotkey(B.NETUID, block)
        if owner != args.hotkey:
            warnings.append(f"WARNING: --hotkey is not SubnetOwnerHotkey[70] ({owner})")
    plan = B.BurnPlan(
        window=window,
        revenue=revenue,
        collected=collected,
        fees=fees,
        burn_micro=burn,
        tao_usd_micro=tao_usd,
        tao_usd_source=tao_src,
        tao_rao=B.tao_rao_for(burn, tao_usd),
        limit_rao_per_alpha=limit,
        limit_source=limit_src,
        hotkey=hotkey,
        hotkey_source=hotkey_src,
        network=args.network,
    )
    out.write("\n".join([*warnings, *B.render_plan(plan)]) + "\n")
    if args.plan_out:
        with open(args.plan_out, "w", encoding="utf-8") as f:
            f.write(B.plan_json(plan) + "\n")
        out.write(f"plan written to {args.plan_out}\n")
    return 0


def run(argv: Sequence[str] | None = None) -> int:
    return main(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(run())
