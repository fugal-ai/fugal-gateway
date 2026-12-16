"""Run by test_charge_once in a child process: ``python -m tests.app.crash_driver DIR POINT
[stream]``.

Adapted from the ledger lane's ``tests/ledger/crash_driver.py``. That one drives the
journal and the settler directly; this one sends a real request through the whole
gateway (the ASGI app, the fake router, the OpenRouter adapter over a fake upstream) and
kills the process with ``os._exit`` at POINT. No cleanup runs and nothing is flushed:
what the next process finds in DIR is what a crash leaves.

Points, in the order the request reaches them:

``before_billing``   usage is durable (USAGE_KNOWN); ``Billing.settle`` has not run
``after_billing``    ``Billing.settle`` returned (the charge exists); ``settled`` has not run
``none``             no crash
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from tests.ledger.fake_billing import FileBilling

from . import world as W

EXIT_CRASH = 70
POINTS = ("before_billing", "after_billing", "none")


def billing_path(tmp: Path) -> Path:
    return tmp / "billing.sqlite"


class CrashingBilling(FileBilling):
    def __init__(self, path: Path, point: str) -> None:
        super().__init__(path)
        self.point = point

    def _crash_at(self, here: str) -> None:
        if here == self.point:
            os._exit(EXIT_CRASH)

    async def settle(self, **kw):
        self._crash_at("before_billing")
        balance = await super().settle(**kw)
        self._crash_at("after_billing")
        return balance


async def run(tmp: Path, point: str, stream: bool) -> None:
    os.environ["OPENROUTER_API_KEY"] = W.OPENROUTER_KEY
    world = W.build_world(tmp, billing=CrashingBilling(billing_path(tmp), point))
    path = "/v1/messages" if stream else "/v1/chat/completions"
    body = W.messages(stream=True) if stream else W.chat()
    r = await world.post(path, body)
    print(r.status_code, flush=True)
    await world.aclose()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1]), sys.argv[2], len(sys.argv) > 3))
