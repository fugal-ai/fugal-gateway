"""A chain reader that falls back to a second node when the first lags or fails.

Why: OpenTensor's public archive (``wss://archive.chain.opentensor.ai``) ran hours behind
the chain on 2026-12-10/11 (two of its load-balanced backends stalled, and requests split
between backends even inside one websocket). The finalizer then saw a finalized head hours
old and every epoch went late. OnFinality's public endpoint was at the tip with full
history the whole time.

Every read but ``finalized_head`` is pinned to a block NUMBER, and a finalized block has the
same hash and state on every honest node, so answering a pinned read from another node
changes nothing a validator recomputes. What can differ is the head: a lagging node reports
an old one. So:

- ``finalized_head`` asks the primary; at most every ``check_s`` seconds it also asks the
  fallback, and when the fallback is more than ``max_lag_blocks`` ahead it answers with the
  fallback's head (and says so in the log). A primary that fails is replaced by the fallback
  for that call.
- a pinned read asks the primary first, then each fallback, on any failure but the ones in
  ``keep`` (the chain has no value at that block: every node would say the same). A lagging
  primary asked for a block it does not have yet fails (no block hash), so the read moves
  on.
- every fallback must report the primary's genesis hash before it is used, so a fallback
  can never make a mainnet reader read another network or the other way round.

Fallbacks are connected lazily: a fallback that is down at start-up does not stop the
process; it is tried again on the next need.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from .reader import ChainReader, Head, PoolInputs, SubnetLockState, SubnetTao

log = logging.getLogger("fugal_gateway.chain")

# OnFinality's public websocket: at the tip with full history (checked 2026-12-11). Public
# and rate-limited: the default fallback for mainnet, asked for the head at most once a
# minute and for pinned reads only when the primary fails.
ONFINALITY_FINNEY = "wss://bittensor-finney.api.onfinality.io/public-ws"
DEFAULT_MAX_LAG_BLOCKS = 10  # two minutes of blocks
DEFAULT_CHECK_S = 60.0


class FallbackGenesisMismatch(RuntimeError):
    """A fallback node reports another genesis hash than the primary."""


def _norm(genesis: str) -> str:
    return genesis.lower().removeprefix("0x")


class FallbackChainReader:
    """``ChainReader`` over a primary reader and lazily connected fallbacks (module
    docstring). ``fallbacks`` are (name, connect) pairs; the name goes into logs and
    ``status`` and must hold no secret (a URL without credentials)."""

    def __init__(
        self,
        primary: ChainReader,
        fallbacks: Sequence[tuple[str, Callable[[], ChainReader]]],
        *,
        keep: tuple[type[BaseException], ...] = (),
        max_lag_blocks: int = DEFAULT_MAX_LAG_BLOCKS,
        check_s: float = DEFAULT_CHECK_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_lag_blocks < 0:
            raise ValueError("max_lag_blocks must not be negative")
        self._primary = primary
        self._genesis = _norm(primary.genesis_hash())
        self._fallbacks = list(fallbacks)
        self._readers: dict[str, ChainReader] = {}
        self._keep = keep
        self._max_lag = max_lag_blocks
        self._check_s = check_s
        self._clock = clock
        self._lock = threading.RLock()
        self._next_check = 0.0
        self.fallback_heads = 0  # heads answered by a fallback
        self.fallback_reads = 0  # pinned reads answered by a fallback
        self.last_lag_blocks: int | None = None

    # ------------------------------------------------------------------ plumbing

    def _fallback(self, name: str, connect: Callable[[], ChainReader]) -> ChainReader:
        with self._lock:
            reader = self._readers.get(name)
            if reader is None:
                reader = connect()
                if _norm(reader.genesis_hash()) != self._genesis:
                    raise FallbackGenesisMismatch(
                        f"chain fallback {name} reports another genesis hash than the "
                        "primary; it is not used"
                    )
                self._readers[name] = reader
            return reader

    def _drop(self, name: str) -> None:
        with self._lock:
            self._readers.pop(name, None)

    def _from_fallbacks(self, method: str, *args: Any, first_error: BaseException) -> Any:
        last: BaseException = first_error
        for name, connect in self._fallbacks:
            try:
                value = getattr(self._fallback(name, connect), method)(*args)
            except self._keep:
                raise
            except FallbackGenesisMismatch as e:
                log.error("%s", e)
                last = e
                continue
            except Exception as e:
                self._drop(name)
                last = e
                continue
            return name, value
        raise last

    def _read(self, method: str, *args: Any) -> Any:
        try:
            return getattr(self._primary, method)(*args)
        except self._keep:
            raise
        except Exception as e:
            if not self._fallbacks:
                raise
            name, value = self._from_fallbacks(method, *args, first_error=e)
            self.fallback_reads += 1
            log.warning(
                "chain: %s answered by fallback %s (primary failed: %s)",
                method,
                name,
                type(e).__name__,
            )
            return value

    # --------------------------------------------------------------- ChainReader

    def genesis_hash(self) -> str:
        return "0x" + self._genesis

    def finalized_head(self) -> Head:
        try:
            head = self._primary.finalized_head()
        except self._keep:
            raise
        except Exception as e:
            if not self._fallbacks:
                raise
            name, fb = self._from_fallbacks("finalized_head", first_error=e)
            self.fallback_heads += 1
            log.warning(
                "chain: finalized head from fallback %s at block %d (primary failed: %s)",
                name,
                fb.block,
                type(e).__name__,
            )
            return fb
        now = self._clock()
        if not self._fallbacks or now < self._next_check:
            return head
        self._next_check = now + self._check_s
        try:
            name, fb = self._from_fallbacks("finalized_head", first_error=RuntimeError("none"))
        except Exception:
            return head  # no fallback answered: the primary's head stands
        self.last_lag_blocks = fb.block - head.block
        if fb.block - head.block > self._max_lag:
            self.fallback_heads += 1
            log.warning(
                "chain: primary's finalized head %d is %d blocks behind fallback %s; "
                "using the fallback's",
                head.block,
                fb.block - head.block,
                name,
            )
            # Until the next comparison, a lagging primary is not trusted for the head.
            self._next_check = now
            return fb
        return head

    def block_hash(self, block: int) -> str:
        return self._read("block_hash", block)

    def uid_of(self, netuid: int, hotkey: str, block: int) -> int | None:
        return self._read("uid_of", netuid, hotkey, block)

    def stake_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._read("stake_alpha_rao", netuid, coldkey, block)

    def locked_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._read("locked_alpha_rao", netuid, coldkey, block)

    def owner_locked_alpha_rao(
        self, netuid: int, coldkey: str, owner_hotkey: str, block: int
    ) -> int:
        return self._read("owner_locked_alpha_rao", netuid, coldkey, owner_hotkey, block)

    def subnet_lock_state(self, netuid: int, block: int) -> SubnetLockState:
        return self._read("subnet_lock_state", netuid, block)

    def subnet_tao(self, netuid: int, block: int) -> SubnetTao:
        return self._read("subnet_tao", netuid, block)

    def gamma_spent(
        self, netuid: int, service_hotkey: str, customer_hotkey: str, block: int
    ) -> int:
        return self._read("gamma_spent", netuid, service_hotkey, customer_hotkey, block)

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> PoolInputs:
        return self._read("pool_inputs", netuid, mechid, block)

    def status(self) -> dict[str, Any]:
        """For ``/health``: names only, never a credential."""
        return {
            "fallbacks": [name for name, _ in self._fallbacks],
            "fallback_heads": self.fallback_heads,
            "fallback_reads": self.fallback_reads,
            "last_lag_blocks": self.last_lag_blocks,
        }
