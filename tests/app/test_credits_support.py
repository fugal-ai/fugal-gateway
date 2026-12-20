"""Shared pieces for the credit tests (no tests here): a gateway from fakes with the credit
features wired in through ``handlers.credits.build_serve_credits``, signing helpers, and
a hand-turned clock. Nothing reaches a network or a chain: the chain is
``tests.fakes.chain.FakeChain`` and the ledger ``tests.fakes.supabase.FakeSupabase``."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fugal_gateway.app import build_app
from fugal_gateway.auth.btauth import HotkeySigner
from fugal_gateway.handlers.credits import build_serve_credits
from fugal_gateway.ledger import Reconciler, Settler
from tests.fakes.chain import FakeChain
from tests.fakes.miners import FakeMinerSupplier, miner_answering
from tests.fakes.supabase import _wallet_state

from . import world as W

SERVICE = HotkeySigner.from_seed(bytes([1]) * 32)  # this gateway's service hotkey
OLD_SERVICE = HotkeySigner.from_seed(bytes([4]) * 32)  # the one it was published under before
CUSTOMER = HotkeySigner.from_seed(bytes([2]) * 32)  # a customer who spends gamma
STRANGER = HotkeySigner.from_seed(bytes([5]) * 32)
COLD = HotkeySigner.from_seed(bytes([3]) * 32)  # a coldkey a user links
COLD_TAKEN = HotkeySigner.from_seed(bytes([6]) * 32)
PUBLIC_URL = "https://gw.test"
NETUID = 70
GAMMA = 10**9  # chain units per gamma; one gamma is one dollar
OTHER_TOKEN = "tok-carol-CANARY-ACCESS-TOKEN"
OTHER_USER = "00000000-0000-4000-8000-0000000ca201"

COST_MICRO, BILL_MICRO = 412, 577  # the fake OpenRouter's $0.000412, x 1.4, rounded up
# A fake miner route (``tests.fakes.miners``, $1 / $8 per million) for the default usage of
# 12 in and 5 out at 0.40 / 3.20 per million (``tests.fakes.miners.MINER_PRICE``): cost 20.8
# micro (21 rounded up), billed at cost + 5% (the market policy), 21.84, rounded up: 22.
MINER_COST_MICRO, MINER_BILL_MICRO = 21, 22

HOTKEY_ENV = {
    "FUGAL_GATEWAY_HOTKEY_REQUESTS": "1",
    "FUGAL_SERVICE_HOTKEY": SERVICE.ss58,
    "FUGAL_GAMMA_PREVIOUS_HOTKEYS": OLD_SERVICE.ss58,
    "FUGAL_GATEWAY_PUBLIC_URL": PUBLIC_URL,
    # Required with hotkey requests: the chain the gateway's one reader would connect to.
    # Nothing here connects: ``build_credit_world`` always passes a reader in, a FakeChain
    # for a test that reads the chain and ``UnreachableChain`` for every other.
    "FUGAL_GATEWAY_CHAIN_NETWORK": "ws://chain.invalid:9944",
}
STAKE_ENV = {
    "FUGAL_GATEWAY_STAKE_ALLOWANCE": "1",
    "FUGAL_WALLET_LINK_SECRET": "link-secret-CANARY-0000",
    # The stake tier needs every Fugal price capped at the official one (the
    # cheapest-route guard): production's policy (deploy/env/pricing.market-2026-11-28.env).
    "FUGAL_PRICING_POLICY": "aggregator=market",
}


class UnreachableChain:
    """A chain reader that never connects: every read raises, as the lazily connected
    real reader does while the chain is down."""

    def __getattr__(self, name: str):
        def read(*args, **kwargs):
            raise ConnectionError("no chain in this test")

        return read


class Clock:
    """Monotonic seconds, moved by hand."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def build_credit_world(
    tmp: Path,
    env: Mapping[str, str],
    *,
    chain: FakeChain | None = None,
    clock: Clock | None = None,
    miners: int = 0,
    **world_kw: Any,
) -> W.World:
    """``tests/app/world.py``'s gateway, with the credit features ``env`` switches on wired
    in exactly as ``cli.build_gateway`` wires them (billing, settler, runtime, app).
    ``miners``: that many fake miner workers serving ``W.MODEL`` (``tests.fakes.miners``;
    worker ids ``w1``, ``w2``, ...; their upstreams in ``w.extra["miners"]``), since a
    stake-tier or hotkey request is served by miners only (tokenomics v8)."""
    if miners:
        ups = [miner_answering(chunks=list(W.ANSWER)) for _ in range(miners)]
        more = {
            f"w{i + 1}": FakeMinerSupplier(f"w{i + 1}", up, product_id=W.MODEL)
            for i, up in enumerate(ups)
        }
        world_kw["more_suppliers"] = {**world_kw.get("more_suppliers", {}), **more}
    w = W.build_world(tmp, **world_kw)
    w.extra["miners"] = [
        s.upstream
        for s in (world_kw.get("more_suppliers") or {}).values()
        if isinstance(s, FakeMinerSupplier)
    ]
    w.sb.add_user(OTHER_TOKEN, OTHER_USER)
    billing, rt = build_serve_credits(
        env,
        w.http,
        w.sb.config(),
        w.gw.billing,
        chain=chain if chain is not None else UnreachableChain(),
        refresh_clock=clock or Clock(),
    )
    w.gw.billing = billing
    w.gw.settler = Settler(w.journal, billing)
    w.gw.reconciler = Reconciler(w.journal, w.gw.settler, replay_after_s=0.0, backoff_base_s=0.01)
    w.gw.credits = rt
    w.app = build_app(w.gw, run_jobs=False)
    w.extra.update(chain=chain, clock=clock, rt=rt)
    return w


def signed_headers(
    path: str,
    raw: bytes,
    *,
    signer: HotkeySigner = CUSTOMER,
    receiver: str | None = None,
    method: str = "POST",
    nonce_ns: int | None = None,
) -> dict[str, str]:
    h = signer.headers(
        method=method,
        target=path,
        body=raw,
        receiver=SERVICE.ss58 if receiver is None else receiver,
        nonce_ns=nonce_ns,
    )
    if method == "POST":
        h["content-type"] = "application/json"
    return h


async def send(w: W.World, path: str, raw: bytes, headers: Mapping[str, str], method: str = "POST"):
    async with w.client() as c:
        r = await c.request(method, path, content=raw, headers=dict(headers))
    await w.settle()
    return r


async def signed(w: W.World, path: str, body: Any = None, *, method: str = "POST", **kw: Any):
    raw = b"" if body is None else json.dumps(body).encode()
    return await send(w, path, raw, signed_headers(path, raw, method=method, **kw), method)


def wallet_settlements(sb) -> dict[str, tuple[str, int, int]]:
    return dict(_wallet_state(sb)["settlements"])


def stale_ns(seconds: float) -> int:
    return time.time_ns() - int(seconds * 1e9)


class SpySelector:
    """The world's selector, recording each ``SelectionInput``."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.inputs: list[Any] = []

    def select(self, inp):
        self.inputs.append(inp)
        return self.inner.select(inp)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)
