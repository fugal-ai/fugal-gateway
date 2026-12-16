"""Reviewer-style properties after the bounds change (sweep findings 1 and 2):

- on a miner route the buyer's bill never exceeds the reservation (the miner route's
  retail price at the input bound and the cap), and the miner's earning never exceeds the
  bill (so ``collected >= earning`` whenever the bill is collected);
- the pinned aggregator route's billing does not depend on the new settings (tolerance,
  allowance): normal answers are billed exactly as before."""

from __future__ import annotations

import random

from fugal_gateway.billing.exposure import input_bound, worst_case
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import (
    Cost,
    CostSource,
    PayTier,
    SupplierClass,
    SupplierRoute,
)
from fugal_gateway.handlers.charge import Bill, decide
from fugal_gateway.handlers.run import bound_usage
from fugal_gateway.stream.relay import StreamResult


def _miner(miner_row):
    return SupplierRoute(
        "m",
        "miner",
        SupplierClass.MINER,
        "p",
        "p",
        CostSource.PRICED,
        price=miner_row,
        miner_hotkey="5F",
        worker_id="w",
        upstream_class=SupplierClass.MAKER,
    )


def test_property_bill_within_reservation_and_earning_within_bill():
    rng = random.Random(20261129)
    pricing = PricingConfig.from_env(
        {"FUGAL_PRICING_POLICY": "aggregator=market", "FUGAL_BILL_MARKUP_BP_BY_CLASS": "miner=0"}
    )
    for _ in range(5_000):
        retail = PriceRow(rng.randint(1, 20_000_000), rng.randint(1, 80_000_000))
        keep = rng.randint(1, 10_000)
        row = PriceRow(retail.in_pico * keep // 10_000 or 1, retail.out_pico * keep // 10_000 or 1)
        route = _miner(row)
        cap = rng.randint(1, 8_000)
        bound = input_bound(
            rng.randint(10, 50_000), margin_bp=12_500, allowance=rng.choice((0, 2048))
        )
        reported = Usage(
            input_tokens=rng.randint(1, bound * 2), output_tokens=rng.randint(0, cap * 2)
        )
        usage, _ = bound_usage(reported, input_bound=bound, output_bound=cap)
        from fugal_gateway.contracts.money import price

        result = StreamResult(
            usage=usage,
            cost=Cost(price(row, usage), CostSource.PRICED),
            completed=True,
            accepted=True,
            first_byte_sent=True,
        )
        d = decide(
            route, result, retail=retail, pay_tier=PayTier.PAID, pricing=pricing, delivered=True
        )
        assert isinstance(d, Bill)
        _, reserved = worst_case(
            [route], retail, Usage(input_tokens=bound, output_tokens=cap), pricing
        )
        assert d.charge.bill_pico <= reserved
        assert d.charge.miner_earn_pico <= d.charge.bill_pico


_AGG_SCRIPT = r"""
import json, random, sys
from fugal_gateway.billing.pricing import PricingConfig
from fugal_gateway.contracts.money import PriceRow, Usage
from fugal_gateway.contracts.types import Cost, CostSource, PayTier, SupplierClass, SupplierRoute
from fugal_gateway.handlers.charge import decide
from fugal_gateway.stream.relay import StreamResult

rng = random.Random(7)
agg = SupplierRoute("openrouter:x", "openrouter", SupplierClass.AGGREGATOR, "x", "x",
                    CostSource.REPORTED, pinned=True)
out = []
for policy in ({}, {"FUGAL_PRICING_POLICY": "aggregator=market"}):
    pricing = PricingConfig.from_env(policy)
    for _ in range(1000):
        usage = Usage(input_tokens=rng.randint(1, 100_000), output_tokens=rng.randint(0, 50_000),
                      cached_tokens=0)
        result = StreamResult(usage=usage, cost=Cost(rng.randint(1, 10**9), CostSource.REPORTED),
                              completed=True, accepted=True, first_byte_sent=True)
        d = decide(agg, result, retail=PriceRow(1_250_000, 10_000_000), pay_tier=PayTier.PAID,
                   pricing=pricing, delivered=True)
        c = d.charge
        out.append([d.usage.input_tokens, d.usage.output_tokens, c.cost_pico, c.bill_pico,
                    c.miner_earn_pico, c.policy, c.estimated])
json.dump(out, sys.stdout)
"""


def test_pinned_aggregator_billing_is_bit_identical_to_main(tmp_path):
    """Normal answers on the pinned aggregator route: the same charges as ``main`` at
    c49755a (run from a ``git archive`` of it; skipped in a shallow checkout)."""
    import json
    import pathlib
    import subprocess
    import sys
    import tarfile

    import pytest

    root = pathlib.Path(__file__).resolve().parents[2]
    main = "c49755a"
    if (
        subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"{main}^{{commit}}"], capture_output=True
        ).returncode
        != 0
    ):
        pytest.skip(f"commit {main} is not in this checkout (shallow clone)")
    dest = tmp_path / "main"
    dest.mkdir()
    archive = tmp_path / "main.tar"
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "archive",
            "--format=tar",
            "-o",
            str(archive),
            main,
            "fugal_gateway",
        ],
        check=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(dest, filter="data")

    def run(path):
        env = {"PYTHONPATH": str(path), "PATH": "/usr/bin:/bin"}
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import sys; sys.path.insert(0, "
                + repr(str(path))
                + "); exec("
                + repr(_AGG_SCRIPT)
                + ")",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        return json.loads(done.stdout)

    assert run(dest) == run(root)
