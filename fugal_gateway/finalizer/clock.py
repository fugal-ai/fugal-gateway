"""Epoch identity: which epoch a block is in, where an epoch starts, and its id.

The subnet has ONE source of epoch identity, ``fugal_subnet.benchmarks.slicer``:

- ``epoch_index_for_block(block, blocks_per_epoch)``: the index is ``block // blocks_per_epoch``;
- ``blocks_per_epoch(config.EPOCH_INTERVAL)``: the block-aligned epoch length;
- ``epoch_id_for_block(epoch_index)``: the only way an epoch id is ever built.

The validator derives the same three values in ``neurons/validator.py`` (``_epoch_to_run``
and ``_epoch_boundary``: ``boundary_block = epoch_index * blocks_per_epoch``).

The control process has the subnet package installed; the serving process and the unit
tests do not. So everything in the finalizer depends on the small ``EpochClock`` protocol
below. ``SubnetEpochClock`` imports the subnet functions lazily, on first use, and never
formats an id itself. ``FakeEpochClock`` is for tests only.
"""

from __future__ import annotations

from typing import Any, Protocol


class EpochClockError(RuntimeError):
    """The subnet's epoch functions are missing or disagree with each other."""


class EpochClock(Protocol):
    def epoch_index_for_block(self, block: int) -> int:
        """The epoch that contains ``block``."""

    def boundary_block(self, epoch_index: int) -> int:
        """The first block of ``epoch_index``. Epoch E ends where E+1 starts."""

    def epoch_id(self, epoch_index: int) -> str:
        """The canonical id of the epoch, as the subnet writes it."""


def _index(n: Any, what: str) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"{what} must be a non-negative integer")
    return n


class SubnetEpochClock:
    """The real clock: every answer comes from the subnet package.

    ``blocks_per_epoch`` is read from the subnet's own config (``config.EPOCH_INTERVAL``
    through ``slicer.blocks_per_epoch``) unless given. Mainnet runs
    ``FUGAL_EPOCH_INTERVAL=4320`` (360 blocks); that variable must be set in the control
    process exactly as it is on the validators, or the two disagree on every boundary.

    The boundary block is ``epoch_index * blocks_per_epoch``, the same expression the
    validator's ``_epoch_boundary`` uses. That one multiplication is the only arithmetic
    here, and each call checks it against the subnet's ``epoch_index_for_block`` so a
    change in the subnet's rule is an error, not a silent disagreement.
    """

    def __init__(self, blocks_per_epoch: int | None = None) -> None:
        if blocks_per_epoch is not None and _index(blocks_per_epoch, "blocks_per_epoch") < 1:
            raise ValueError("blocks_per_epoch must be at least 1")
        self._given = blocks_per_epoch
        self._slicer: Any = None
        self._bpe: int | None = None

    def _load(self) -> tuple[Any, int]:
        if self._slicer is None or self._bpe is None:
            try:
                from fugal_subnet.benchmarks import slicer  # type: ignore[import-not-found]
            except ImportError as e:
                raise EpochClockError(
                    "the subnet package (fugal_subnet) is not installed in this process; "
                    "the epoch finalizer runs only in the control process"
                ) from e
            for name in ("epoch_id_for_block", "epoch_index_for_block", "blocks_per_epoch"):
                if not callable(getattr(slicer, name, None)):
                    raise EpochClockError(f"fugal_subnet.benchmarks.slicer has no {name}()")
            if self._given is None:
                try:
                    from fugal_subnet import config  # type: ignore[import-not-found]
                except ImportError as e:
                    raise EpochClockError("fugal_subnet.config is missing") from e
                bpe = slicer.blocks_per_epoch(config.EPOCH_INTERVAL)
            else:
                bpe = self._given
            if isinstance(bpe, bool) or not isinstance(bpe, int) or bpe < 1:
                raise EpochClockError("the subnet reports an unusable epoch length")
            self._slicer, self._bpe = slicer, bpe
        return self._slicer, self._bpe

    @property
    def blocks_per_epoch(self) -> int:
        return self._load()[1]

    def epoch_index_for_block(self, block: int) -> int:
        slicer, bpe = self._load()
        return int(slicer.epoch_index_for_block(_index(block, "block"), bpe))

    def boundary_block(self, epoch_index: int) -> int:
        slicer, bpe = self._load()
        boundary = _index(epoch_index, "epoch_index") * bpe
        here = int(slicer.epoch_index_for_block(boundary, bpe))
        before = int(slicer.epoch_index_for_block(boundary - 1, bpe)) if boundary > 0 else -1
        if here != epoch_index or before != epoch_index - 1:
            raise EpochClockError(
                f"block {boundary} is not the first block of epoch {epoch_index} under the "
                "subnet's epoch_index_for_block; the epoch rule has changed"
            )
        return boundary

    def epoch_id(self, epoch_index: int) -> str:
        slicer, _ = self._load()
        epoch_id = slicer.epoch_id_for_block(_index(epoch_index, "epoch_index"))
        if not isinstance(epoch_id, str) or not epoch_id or "/" in epoch_id:
            raise EpochClockError("the subnet returned an unusable epoch id")
        return epoch_id


class FakeEpochClock:
    """A deterministic clock for tests and nothing else.

    Its id format copies what the subnet produced when this was written (``e`` and the
    index padded to eight digits) so test vectors look like real ones, but it is not the
    source of truth and must never be wired into a running finalizer.
    """

    def __init__(self, blocks_per_epoch: int = 360) -> None:
        if _index(blocks_per_epoch, "blocks_per_epoch") < 1:
            raise ValueError("blocks_per_epoch must be at least 1")
        self.blocks_per_epoch = blocks_per_epoch

    def epoch_index_for_block(self, block: int) -> int:
        return _index(block, "block") // self.blocks_per_epoch

    def boundary_block(self, epoch_index: int) -> int:
        return _index(epoch_index, "epoch_index") * self.blocks_per_epoch

    def epoch_id(self, epoch_index: int) -> str:
        return f"e{_index(epoch_index, 'epoch_index'):08d}"
