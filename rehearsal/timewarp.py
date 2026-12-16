"""Run the subnet's validator with its OWN wall clock running ``REHEARSAL_CLOCK_X`` times fast.

    <subnet python> rehearsal/timewarp.py neurons/validator.py --network ... (cwd: subnet)

Why: the rehearsal chain makes a block every 0.3 s; finney every 12 s. The validator asks
again for a pending mechanism-1 ledger from its wait for the next epoch on a wall-clock
cadence (a 30 s sleep, a 60 s retry), and the ledger's cutoff window, from the cutoff
(30 blocks before the weights deadline) to the last block a step may start (8 blocks
before it), is 22 blocks: 264 s on finney, about 7 s here. A cadence that fits that window
many times on finney cannot fit it at all here, so a run on the real clock says nothing
about whether the re-ask and the burn at the cutoff work. With the clock x20 the cadence is
about 4.5 s, which is the same ratio of cadence to block time as about 6 s blocks.

Only the validator module's own ``time`` is replaced: ``time.monotonic`` runs X times fast
and ``time.sleep`` sleeps 1/X as long. Nothing else in the process (the chain client,
asyncio, the mechanism-1 step's own 90 s budget, the ledger fetch) sees a different clock,
and no line of the validator is changed. It is a rehearsal device, not a code path.
"""

from __future__ import annotations

import os
import runpy
import sys
import time as _real_time
import types


def warped_time(factor: float) -> types.ModuleType:
    proxy = types.ModuleType("time")
    proxy.__dict__.update({k: getattr(_real_time, k) for k in dir(_real_time) if not k[:2] == "__"})
    start = _real_time.monotonic()

    def monotonic() -> float:
        return start + (_real_time.monotonic() - start) * factor

    def sleep(seconds: float) -> None:
        _real_time.sleep(max(0.0, float(seconds)) / factor)

    proxy.monotonic = monotonic
    proxy.sleep = sleep
    return proxy


def main() -> None:
    factor = float(os.environ.get("REHEARSAL_CLOCK_X", "1"))
    script = os.path.abspath(sys.argv[1])
    sys.argv = [script, *sys.argv[2:]]
    # The script's own directory, not this one, is first on the path (as when run directly).
    sys.path[0] = os.path.dirname(script)
    namespace = runpy.run_path(script, run_name="rehearsal_timewarp")
    if factor != 1:
        # run_path returns a copy of the globals; the functions' own globals are the live
        # ones (``main`` itself may be a CLI object, so take any function of the script).
        live = next(
            v.__globals__
            for v in namespace.values()
            if isinstance(v, types.FunctionType) and v.__code__.co_filename == script
        )
        live["time"] = warped_time(factor)
        if live["time"] is not namespace.get("time"):
            print(f"rehearsal timewarp: the validator's clock runs x{factor:g}", flush=True)
    namespace["main"]()


if __name__ == "__main__":
    main()
