"""What the weekly burn reads, and the one row it writes (``credits/burn.py`` is the
arithmetic; ``tools/burn_miner_revenue.py`` the command). Each reader takes its client from
the caller, so tests pass fakes and nothing here opens a connection by itself.

- ``WebLedger``: the site's database through PostgREST, as service_role (a sync
  ``httpx.Client``): ``gateway_settlements`` in a window, ``profiles`` balances, and
  ``alpha_burn_batches`` (read, and one insert).
- ``StripeFees``: Stripe's Balance Transactions API with a RESTRICTED read key.
- ``SubstrateBurnChain``: the chain, read only, through the bittensor SDK's substrate
  object: ``SubnetOwnerHotkey[netuid]``, the spot price, the TAO/USD price and one block's
  extrinsics and events.

A key is sent in a header and never appears in an error, a log line or the output: errors
name the call and the HTTP status only.

NOT VERIFIED AGAINST LIVE SERVICES from this package (no Stripe, Supabase or chain call was
made while writing it). The response shapes the tests use are illustrative, written from the
services' documentation and the subtensor source, not captured.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import httpx

from fugal_gateway.contracts.money import ceil_div
from fugal_gateway.credits.burn import (
    NETUID,
    PALLET,
    STRIPE_PAYMENT_TYPES,
    BlockRecord,
    BurnError,
    Window,
    iso,
)

PAGE_ROWS = 1000
STRIPE_PAGE = 100
STRIPE_URL = "https://api.stripe.com/v1/balance_transactions"
USER_CHUNK = 100
TIMEOUT_S = 30.0
SETTLEMENT_COLUMNS = "ref,user_id,bill_micro,tier,supplier_class,created_at"
BATCH_TABLE = "alpha_burn_batches"
# If the site chose an insert function instead of a plain insert (the parallel fugal-web
# change), name it here: ``insert_batch`` then calls ``/rpc/<name>`` with ``p_<column>``.
BATCH_RPC: str | None = None


class SourceError(RuntimeError):
    """A read or write that failed. The message names the call, never a key."""


def _check(r: httpx.Response, what: str) -> Any:
    if not 200 <= r.status_code < 300:
        raise SourceError(f"{what}: HTTP {r.status_code}")
    if not r.content:
        return None
    try:
        return r.json()
    except ValueError as e:
        raise SourceError(f"{what}: the answer is not JSON") from e


class WebLedger:
    """PostgREST as service_role."""

    def __init__(self, client: httpx.Client, url: str, service_key: str) -> None:
        if not url or not service_key:
            raise SourceError("the site database needs its URL and the service key")
        self._c = client
        self._base = url.rstrip("/") + "/rest/v1"
        self._headers = {
            "apikey": service_key,
            "Authorization": "Bearer " + service_key,
            "Accept": "application/json",
        }

    def _get(self, path: str, params: Sequence[tuple[str, str]], what: str) -> list[Any]:
        try:
            r = self._c.get(
                self._base + path, params=params, headers=self._headers, timeout=TIMEOUT_S
            )
        except httpx.HTTPError as e:
            raise SourceError(f"{what}: {type(e).__name__}") from e
        out = _check(r, what)
        if not isinstance(out, list):
            raise SourceError(f"{what}: expected a list of rows")
        return out

    def settlements(self, window: Window) -> list[Mapping[str, Any]]:
        """Every paid or stake settlement in the window, paged by ``ref`` (the class is
        filtered in ``sum_miner_revenue``, so rows without a class are seen and reported)."""
        rows: list[Mapping[str, Any]] = []
        offset = 0
        while True:
            params = [
                ("select", SETTLEMENT_COLUMNS),
                ("tier", "in.(paid,stake)"),
                ("bill_micro", "gt.0"),
                ("created_at", "gte." + iso(window.start)),
                ("created_at", "lt." + iso(window.end)),
                ("order", "ref.asc"),
                ("limit", str(PAGE_ROWS)),
                ("offset", str(offset)),
            ]
            page = self._get("/gateway_settlements", params, "gateway_settlements")
            rows += page
            if len(page) < PAGE_ROWS:
                return rows
            offset += PAGE_ROWS

    def balances(self, user_ids: Sequence[str]) -> list[Mapping[str, Any]]:
        """``profiles.credit_micro`` of the accounts given that are below zero."""
        out: list[Mapping[str, Any]] = []
        for i in range(0, len(user_ids), USER_CHUNK):
            chunk = user_ids[i : i + USER_CHUNK]
            params = [
                ("select", "id,credit_micro"),
                ("id", "in.(" + ",".join(chunk) + ")"),
                ("credit_micro", "lt.0"),
            ]
            out += self._get("/profiles", params, "profiles")
        return out

    def batches(self, window: Window) -> list[Mapping[str, Any]]:
        """Recorded burn batches whose window overlaps this one."""
        params = [
            ("select", "batch_id,window_from,window_to,extrinsic_hash"),
            ("window_from", "lt." + iso(window.end)),
            ("window_to", "gt." + iso(window.start)),
        ]
        return self._get("/" + BATCH_TABLE, params, BATCH_TABLE)

    def batch_with_hash(self, tx_hash: str) -> list[Mapping[str, Any]]:
        params = [("select", "batch_id,extrinsic_hash"), ("extrinsic_hash", "eq." + tx_hash)]
        return self._get("/" + BATCH_TABLE, params, BATCH_TABLE)

    def insert_batch(self, row: Mapping[str, Any]) -> Any:
        """One ``alpha_burn_batches`` row: a plain insert, or the site's insert function
        when ``BATCH_RPC`` names one. The table's own rules (no overlapping window, a hash
        once) refuse a duplicate even if two operators race."""
        if BATCH_RPC:
            path, body = "/rpc/" + BATCH_RPC, {"p_" + k: v for k, v in row.items()}
        else:
            path, body = "/" + BATCH_TABLE, dict(row)
        headers = {**self._headers, "Prefer": "return=representation"}
        try:
            r = self._c.post(self._base + path, json=body, headers=headers, timeout=TIMEOUT_S)
        except httpx.HTTPError as e:
            raise SourceError(f"{BATCH_TABLE} insert: {type(e).__name__}") from e
        return _check(r, f"{BATCH_TABLE} insert")


class StripeFees:
    """Stripe balance transactions, read with a restricted key (read access to Balance
    Transactions is all it needs)."""

    def __init__(self, client: httpx.Client, key: str) -> None:
        if not key:
            raise SourceError("Stripe needs a restricted read key")
        self._c = client
        self._headers = {"Authorization": "Bearer " + key}

    def transactions(
        self,
        start: dt.datetime,
        end: dt.datetime,
        types: Sequence[str] = STRIPE_PAYMENT_TYPES,
    ) -> list[Mapping[str, Any]]:
        """Balance transactions of ``types`` created in ``[start, end)``."""
        out: list[Mapping[str, Any]] = []
        for kind in types:
            after: str | None = None
            while True:
                params = [
                    ("type", kind),
                    ("created[gte]", str(int(start.timestamp()))),
                    ("created[lt]", str(int(end.timestamp()))),
                    ("limit", str(STRIPE_PAGE)),
                ]
                if after:
                    params.append(("starting_after", after))
                try:
                    r = self._c.get(
                        STRIPE_URL, params=params, headers=self._headers, timeout=TIMEOUT_S
                    )
                except httpx.HTTPError as e:
                    raise SourceError(f"stripe balance_transactions: {type(e).__name__}") from e
                page = _check(r, "stripe balance_transactions")
                data = page.get("data") if isinstance(page, Mapping) else None
                if not isinstance(data, list):
                    raise SourceError("stripe balance_transactions: no data list")
                out += data
                if not page.get("has_more") or not data:
                    break
                after = str(data[-1].get("id"))
        return out


# --------------------------------------------------------------------------- chain


class BurnChain(Protocol):
    """What the burn reads from the chain."""

    def finalized_block(self) -> int: ...

    def owner_hotkey(self, netuid: int, block: int) -> str: ...

    def spot_price_rao_per_alpha(self, netuid: int, block: int) -> int: ...

    def tao_usd_micro(self, netuid: int, block: int) -> int: ...

    def block_record(self, block: int) -> BlockRecord: ...


def _value(obj: Any) -> Any:
    return getattr(obj, "value", obj)


class SubstrateBurnChain:
    """``BurnChain`` over the SDK's substrate object (``bittensor.Subtensor(network)
    .substrate``, ``async_substrate_interface.SubstrateInterface``). Read only: it has no
    key and calls nothing that submits. The spot price and the TAO/USD price are read as
    the gateway's own reader reads them (``chain/substrate.py`` rules 4 and 5), with that
    module's helpers. It is NOT the gateway's chain reader, and does not construct one
    (``control.connect_chain`` builds the only one: ``tests/app/test_one_chain_reader.py``)."""

    def __init__(self, substrate: Any) -> None:
        self._s = substrate

    @classmethod
    def connect(cls, network: str) -> SubstrateBurnChain:
        try:
            import bittensor  # type: ignore[import-not-found]
        except ImportError as e:
            raise SourceError(
                "the bittensor SDK is not installed here: install bittensor==10.5.0, or pass "
                "--hotkey, --tao-usd and --limit-price (and for --record, run where it is)"
            ) from e
        return cls(bittensor.Subtensor(network=network).substrate)

    def _hash(self, block: int) -> str:
        h = self._s.get_block_hash(block)
        if not isinstance(h, str) or not h.startswith("0x"):
            raise SourceError(f"block {block}: no hash (pruned on this node?)")
        return h

    def finalized_block(self) -> int:
        n = self._s.get_block_number(self._s.get_chain_finalised_head())
        if isinstance(n, bool) or not isinstance(n, int):
            raise SourceError("finalized head: no block number")
        return n

    def owner_hotkey(self, netuid: int, block: int) -> str:
        v = _value(
            self._s.query(PALLET, "SubnetOwnerHotkey", [netuid], block_hash=self._hash(block))
        )
        if not isinstance(v, str) or not v:
            raise SourceError(f"SubnetOwnerHotkey[{netuid}]: no address")
        return v

    def spot_price_rao_per_alpha(self, netuid: int, block: int) -> int:
        v = _value(
            self._s.runtime_call(
                "SwapRuntimeApi", "current_alpha_price", [netuid], self._hash(block)
            )
        )
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise SourceError("SwapRuntimeApi.current_alpha_price: not a positive integer")
        return v  # TAO per alpha x 1e9, which is rao per alpha

    def tao_usd_micro(self, netuid: int, block: int) -> int:
        """The chain's TAO/USD at ``block``, for BUYING TAO: the larger of the runtime's
        accepted price (rule 5 of ``chain/substrate.py``, which climbs toward the feed a
        step per block and so lags a rally) and the feed itself, rounded UP to a
        microdollar, so the TAO amount is never overstated. A missing or stale feed is
        refused (pass ``--tao-usd``)."""
        from fugal_gateway.chain.substrate import TAO_USD_PRICE_MAX_AGE, tao_usd_price_at

        usd = _value(self._s.query(PALLET, "TaoUsdPrice", [], block_hash=self._hash(block)))
        if not isinstance(usd, Mapping):
            raise SourceError("the chain has no TAO/USD price: pass --tao-usd")
        try:
            accepted, feed, fed_at = (int(_value(usd[k])) for k in ("accepted", "feed", "fed_at"))
        except (KeyError, TypeError, ValueError) as e:
            raise SourceError("TaoUsdPrice: unreadable; pass --tao-usd") from e
        if fed_at > block or block - fed_at > TAO_USD_PRICE_MAX_AGE:
            raise SourceError(f"the chain's TAO/USD feed is stale at block {block}: pass --tao-usd")
        return ceil_div(max(tao_usd_price_at(accepted, feed, fed_at, block), feed), 1000)

    def block_record(self, block: int) -> BlockRecord:
        h = self._hash(block)
        got = self._s.get_block(block_hash=h)
        extrinsics = (got or {}).get("extrinsics") or []
        hashes = [_extrinsic_hash(x) for x in extrinsics]
        events = [_value(e) for e in (self._s.get_events(block_hash=h) or [])]
        return BlockRecord(number=block, extrinsic_hashes=hashes, events=events)


def _extrinsic_hash(x: Any) -> str:
    """An extrinsic's hash in the shapes the SDK has used: ``.value["extrinsic_hash"]``,
    ``["extrinsic_hash"]`` or an ``extrinsic_hash`` attribute (hex text or bytes)."""
    for source in (_value(x), x):
        if isinstance(source, Mapping) and source.get("extrinsic_hash"):
            h = source["extrinsic_hash"]
            return "0x" + bytes(h).hex() if isinstance(h, bytes | bytearray) else str(h)
    h = getattr(x, "extrinsic_hash", None)
    if isinstance(h, bytes | bytearray):
        return "0x" + bytes(h).hex()
    if isinstance(h, str):
        return h
    raise BurnError("an extrinsic in the block has no readable hash")


def owner_hotkey_or(
    chain: BurnChain | None, override: str | None, block: int | None
) -> tuple[str, str]:
    """The hotkey to burn through: ``--hotkey`` when given, else ``SubnetOwnerHotkey`` read
    at ``block``. Returns (address, where it came from)."""
    if override:
        return override, "--hotkey"
    if chain is None or block is None:
        raise BurnError("no chain to read the subnet owner hotkey from: pass --hotkey")
    return chain.owner_hotkey(NETUID, block), f"SubnetOwnerHotkey[{NETUID}] at block {block}"
