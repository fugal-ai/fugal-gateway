"""The finalizer job: one call per timer tick in the control process.

    finalizer = EpochFinalizer(config, journal=..., chain=..., clock=..., signer=...,
                               publisher=..., state=FinalizerState(path))
    result = finalizer.tick()        # call this every minute or so

What one tick does
------------------
1. Reads the FINALIZED head. Nothing below ever looks at a block past it, so nothing is
   closed or published for a block that could still be reorganised away. If the chain
   cannot be read the tick ends; the next one tries again.
2. Closes, in order, every epoch that is due and not yet closed (``epoch.close_epoch``).
   Epoch E is due once the finalized head has reached the first block of E+1.
3. Takes the oldest epoch that is closed and not settled, and settles it:

   - ON TIME (finalized head < cutoff): reads the pool inputs at the pinned block,
     builds the artifact, stores it in the state directory, uploads it (``_FINALIZED``
     last), and marks the epoch published. The pinned block is the first block of E+1.
     The cutoff is the first block of E+2 minus ``cutoff_margin_blocks`` (default 60):
     the validator scores epoch E when it completes E+1 and requires
     ``last block of E <= pinned_block <= published_at_block <= its current block``, so
     an artifact that is not there by then is of no use. An epoch with no rows
     publishes an empty artifact, so a validator can tell "nothing earned" from
     "missing".
   - LATE: nothing is published for E, ever. Its rows wait and go out in the next
     artifact that is published on time, which names E in ``carried_from`` (oldest
     first). A late epoch with no rows has nothing to carry and is not named. At most 3
     epochs are carried; if more are waiting, the OLDEST are dropped and each drop is
     logged as an error with the nanodollars lost, per miner.

   Then it moves to the next epoch, until one cannot be settled this tick.
4. Writes the ledger index, ``inference/v1/index.json`` (``index_bytes``): the published
   epochs, newest first, at most 200, for the site's /ledger page, when that list changed
   since the last successful write (and once after a start). Not signed, not part of any
   epoch's artifact; validators never read it. Written after the epochs are settled, so a
   failed write is logged and tried again next tick and never blocks, fails or undoes a
   publication, nor changes the tick's result.

``published_at_block`` in the manifest is the finalized head the artifact was built
under. A retry after a failed upload sends the same bytes, so the value does not move.

Failure and retry
-----------------
Every step is safe to repeat, and a failed step leaves the epoch where it was:

- journal busy or state write failed: the epoch is not closed; next tick closes it;
- chain down while building, or the chain has no valid pool at the pinned block (no
  fresh TAO/USD price, ``ChainDataUnavailable``): the epoch stays closed; next tick
  tries again, and if that never works the cutoff passes and the epoch is late;
- storage down while uploading: the built files stay in the state directory; next tick
  uploads the same bytes (files that already arrived are skipped);
- a crash after ``_FINALIZED`` was written but before the state said so: before an epoch
  that was built is ever called late, the store is asked whether ``_FINALIZED`` is there;
  if it is ours the epoch is marked published, so its rows are never carried as well.

If the cutoff passes while a step keeps failing, the epoch is late and its rows carry.
If the store holds a finalized artifact for the epoch that is NOT the one built here,
nothing is overwritten: the epoch is marked ``conflict``, an error is logged, its rows
are not carried (they may have been paid by the other artifact) and a person must look.

Secrets: the signing key lives in ``ArtifactSigner`` and is never logged. Log lines and
results carry epoch ids, block numbers, counts, amounts and exception class names only.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..chain.reader import ChainReader, Head
from ..contracts.types import canonical_json
from .artifact import (
    FINALIZED,
    MANIFEST,
    MAX_CARRIED,
    MECHID,
    PREFIX,
    ArtifactError,
    aggregate,
    build_artifact,
    check_artifact,
    ledger_earn_pico,
    provider_from_route_id,
)
from .clock import EpochClock
from .epoch import (
    BUILT,
    CLOSED,
    CLOSING,
    CONFLICT,
    DROPPED,
    LATE,
    PUBLISHED,
    EpochJournal,
    EpochRecord,
    FinalizerState,
    StateError,
    close_epoch,
)
from .promo import PromoBonus
from .publish import (
    ALREADY_PUBLISHED,
    ImmutableArtifactError,
    Publisher,
    publish_epoch,
    read_finalized,
)
from .receipts import backed_rows, build_bundle
from .sign import ArtifactSigner

log = logging.getLogger("fugal_gateway.finalizer")

DEFAULT_SOURCES: Mapping[str, str] = {
    "earnings": "gateway request journal",
    "pool_inputs": "chain state at pinned_block",
}

# The ledger index (docs/WEB_CONTRACT.md "Ledger index"): which epochs are published, for the
# site's /ledger page. Not signed and not part of any epoch's artifact; validators never read
# it. Finalized epochs only, newest first, at most INDEX_MAX.
INDEX_KEY = f"{PREFIX}/index.json"
SCHEMA_INDEX = "fugal.inference.index/1"
INDEX_MAX = 200


def index_bytes(netuid: int, records: list[EpochRecord]) -> bytes | None:
    """The index's canonical JSON from the state's records, or None while no epoch is
    published (the site reads a missing index as "nothing published yet")."""
    newest: dict[str, int] = {}
    for r in records:
        if r.status == PUBLISHED:
            newest[r.epoch_id] = r.epoch_index
    if not newest:
        return None
    epochs = sorted(newest.items(), key=lambda kv: kv[1], reverse=True)[:INDEX_MAX]
    return canonical_json(
        {
            "schema": SCHEMA_INDEX,
            "netuid": netuid,
            "mechid": MECHID,
            "epochs": [{"epoch_id": eid, "epoch_index": idx} for eid, idx in epochs],
        }
    )


# What happened to an epoch in a tick (`EpochOutcome.action`).
A_CLOSED = "closed"
A_PUBLISHED = "published"
A_ALREADY_PUBLISHED = "already_published"
A_LATE = "late"
A_DROPPED = "dropped"
A_CONFLICT = "conflict"
A_RETRY = "retry"


@dataclass(frozen=True)
class FinalizerConfig:
    netuid: int
    # An artifact for E goes out only while head < first block of E+2 minus this margin.
    cutoff_margin_blocks: int = 60
    first_epoch: int | None = None  # where to start; default: the newest epoch that has ended
    max_epochs_per_tick: int = 64
    # Receipts version 2: how long after epoch E ends (blocks past the first block of E+1)
    # closing E may wait for calls that may carry E to finish (``stamp_gate``).
    stamp_wait_blocks: int = 120
    sources: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_SOURCES))
    # The promo bonus on miner pay and the epochs it is paid in (finalizer/promo.py,
    # FUGAL_GATEWAY_MINER_PROMO_BONUS). The default pays none. An artifact takes the bonus
    # of ITS epoch for every row it pays, a carried epoch's rows included.
    bonus: PromoBonus = field(default_factory=PromoBonus)

    def __post_init__(self) -> None:
        for name in ("netuid", "cutoff_margin_blocks", "max_epochs_per_tick", "stamp_wait_blocks"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.max_epochs_per_tick < 1:
            raise ValueError("max_epochs_per_tick must be at least 1")
        if self.first_epoch is not None and (
            isinstance(self.first_epoch, bool)
            or not isinstance(self.first_epoch, int)
            or self.first_epoch < 0
        ):
            raise ValueError("first_epoch must be a non-negative integer")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.sources.items()):
            raise ValueError("sources maps text to text")
        if not isinstance(self.bonus, PromoBonus):
            raise ValueError("bonus must be a PromoBonus")


@dataclass(frozen=True)
class EpochOutcome:
    epoch_index: int
    epoch_id: str
    action: str
    detail: str = ""
    rows: int | None = None  # lines in aggregated.jsonl (published) or journal rows (others)
    total_ndollars: int | None = None


@dataclass(frozen=True)
class JobResult:
    """What a tick did. ``ok`` is False when something must be retried or looked at."""

    ok: bool
    head_block: int | None = None
    outcomes: tuple[EpochOutcome, ...] = ()
    error: str | None = None  # a tick-level failure: "busy", or an exception class name

    def actions(self) -> list[tuple[int, str]]:
        return [(o.epoch_index, o.action) for o in self.outcomes]


class EpochFinalizer:
    def __init__(
        self,
        config: FinalizerConfig,
        *,
        journal: EpochJournal,
        chain: ChainReader,
        clock: EpochClock,
        signer: ArtifactSigner,
        publisher: Publisher,
        state: FinalizerState,
        provider_of: Callable[[Mapping[str, Any]], str] = provider_from_route_id,
        stamp_gate: Callable[[int], bool] | None = None,
        receipts_bundle: bool = False,
        relays_for: Callable[[set[tuple[str, str]]], Mapping[tuple[str, str], Any]] | None = None,
    ) -> None:
        self.config = config
        # Receipts version 2 (RECEIPT-SPEC-2026-12-15 sections 2 and 3.2): publish the
        # receipt bundle with each ledger, put only receipt-backed earnings in the rows, and
        # use the outage window (a late ledger is published in its own directory up to the
        # next epoch's cutoff; nothing is carried). ``relays_for``: (hotkey, TD key) pairs ->
        # their stored attestation ({"attestation_info", "tpm_intermediates"}).
        self.receipts_bundle = receipts_bundle
        self.relays_for = relays_for
        # Receipts version 2: stamp_gate(E) says whether every call that may carry billing
        # epoch E has finished; closing E waits for it, at most stamp_wait_blocks.
        self.stamp_gate = stamp_gate
        self._journal, self._chain, self._clock = journal, chain, clock
        self._signer, self._publisher, self._state = signer, publisher, state
        self._provider_of = provider_of
        self._lock = threading.Lock()
        self._index_written: bytes | None = None  # what the last successful index put sent

    # ------------------------------------------------------------------- the tick

    def tick(self) -> JobResult:
        """Do whatever is due. Never raises for a chain, journal or storage failure: the
        result says what happened and the next tick picks up where this one stopped."""
        if not self._lock.acquire(blocking=False):
            return JobResult(ok=False, error="busy")
        try:
            return self._tick()
        finally:
            self._lock.release()

    def _tick(self) -> JobResult:
        try:
            head = self._chain.finalized_head()
            current = self._clock.epoch_index_for_block(head.block)
        except Exception as e:
            log.warning("finalizer: cannot read the finalized head (%s)", type(e).__name__)
            return JobResult(ok=False, error=type(e).__name__)
        outcomes: list[EpochOutcome] = []
        # Both always run: a close that failed must not hold back an older epoch's upload.
        self._close_due(head, current, outcomes)
        self._settle(head, outcomes)
        self._publish_index()
        ok = not any(o.action in (A_RETRY, A_CONFLICT, A_DROPPED) for o in outcomes)
        return JobResult(ok=ok, head_block=head.block, outcomes=tuple(outcomes))

    def _publish_index(self) -> None:
        """Write the ledger index when the published epochs changed (and once after a
        start, or after a failed write). Runs after the epochs are settled, so it never
        blocks, fails or undoes an epoch's publication: a failure is logged and the next
        tick writes it again. It changes nothing in the tick's result."""
        try:
            data = index_bytes(self.config.netuid, self._state.records())
            if data is None or data == self._index_written:
                return
            self._publisher.put(INDEX_KEY, data)
            self._index_written = data
        except Exception as e:  # class name only, as everywhere here
            log.warning(
                "finalizer: the ledger index was not written (%s); next tick tries again",
                type(e).__name__,
            )

    def _fail(self, outcomes: list[EpochOutcome], index: int, step: str, e: Exception) -> bool:
        # Class name only: a message may carry a URL, a path or a response body.
        log.warning(
            "finalizer: epoch index %d: %s failed (%s); will retry", index, step, type(e).__name__
        )
        rec = self._state.get(index)
        outcomes.append(
            EpochOutcome(index, rec.epoch_id if rec else "", A_RETRY, f"{step}: {type(e).__name__}")
        )
        return False

    # -------------------------------------------------------------------- closing

    def _next_to_close(self, due_max: int) -> int:
        last = self._state.last_index()
        if last is None:
            return due_max if self.config.first_epoch is None else self.config.first_epoch
        rec = self._state.get(last)
        nxt = last if rec is not None and rec.status == CLOSING else last + 1
        return max(nxt, self.config.first_epoch or 0)

    def _close_due(self, head: Head, current: int, outcomes: list[EpochOutcome]) -> bool:
        due_max = current - 1  # E is due once the finalized head is inside E+1 or later
        if due_max < 0:
            return True
        index = self._next_to_close(due_max)
        for _ in range(self.config.max_epochs_per_tick):
            if index > due_max:
                break
            try:
                boundary = self._clock.boundary_block(index + 1)
                if head.block < boundary:
                    raise RuntimeError("epoch is not over at the finalized head")
                if (
                    self.stamp_gate is not None
                    and head.block < boundary + self.config.stamp_wait_blocks
                    and not self.stamp_gate(index)
                ):
                    log.info("finalizer: epoch index %d waits for calls stamped with it", index)
                    break
                rec = close_epoch(self._journal, self._state, self._clock, index)
            except Exception as e:
                return self._fail(outcomes, index, "close", e)
            outcomes.append(EpochOutcome(index, rec.epoch_id, A_CLOSED, rows=rec.rows))
            index += 1
        return True

    # ------------------------------------------------------------------- settling

    def _settle(self, head: Head, outcomes: list[EpochOutcome]) -> bool:
        for _ in range(self.config.max_epochs_per_tick):
            rec = self._state.lowest_open()
            if rec is None:
                return True
            try:
                self._settle_one(rec, head, outcomes)
            except Exception as e:
                return self._fail(outcomes, rec.epoch_index, "publish", e)
        return True

    def _settle_one(self, rec: EpochRecord, head: Head, outcomes: list[EpochOutcome]) -> None:
        pinned = self._clock.boundary_block(rec.epoch_index + 1)
        if head.block < pinned:
            raise RuntimeError("epoch is not over at the finalized head")
        # The first block that is too late. With the receipt bundle (the outage window,
        # spec 3.2) a ledger missing E+1's cutoff is still scored in E+2: publish it, in its
        # own directory with its own pool, until E+2's cutoff.
        next_boundary = self._clock.boundary_block(
            rec.epoch_index + (3 if self.receipts_bundle else 2)
        )
        cutoff = next_boundary - self.config.cutoff_margin_blocks
        if cutoff <= pinned:
            raise RuntimeError("cutoff_margin_blocks leaves no time to publish an epoch")
        late = head.block >= cutoff

        files: dict[str, bytes] | None = None
        if rec.status == BUILT:
            files = self._load_built(rec)
            if late or files is None:
                # An upload may have finished without the state learning of it. Ask the
                # store before giving the rows to another artifact or building again.
                marker = read_finalized(self._publisher, rec.epoch_id)
                if marker is not None and marker == (rec.manifest_sha256 or "").encode():
                    self._state.mark_published(rec, note="found finalized in the store")
                    outcomes.append(self._outcome(rec, A_ALREADY_PUBLISHED, files))
                    return
                if marker is not None:
                    self._conflict(rec, outcomes)
                    return
            if files is None:
                log.error(
                    "finalizer: the built artifact for epoch %s is unreadable and nothing "
                    "is finalized in the store; building it again",
                    rec.epoch_id,
                )
                rec = self._state.put(
                    replace(
                        rec,
                        status=CLOSED,
                        carried_from=(),
                        published_at_block=None,
                        manifest_sha256=None,
                    )
                )
        if late and self.receipts_bundle:
            # Past the outage window too: never carried into a later ledger (spec 3.2), so
            # these earnings are lost, loudly.
            self._state.put(replace(rec, status=DROPPED, note=f"outage window closed at {cutoff}"))
            log.error(
                "finalizer: epoch %s missed the outage window (finalized head %d, cutoff %d); "
                "its %d rows are not paid",
                rec.epoch_id,
                head.block,
                cutoff,
                rec.rows or 0,
            )
            outcomes.append(EpochOutcome(rec.epoch_index, rec.epoch_id, A_DROPPED, rows=rec.rows))
            return
        if late:
            self._state.put(
                replace(
                    rec,
                    status=LATE,
                    carried_from=(),
                    published_at_block=None,
                    manifest_sha256=None,
                    note=f"cutoff block {cutoff} passed at {head.block}",
                )
            )
            log.warning(
                "finalizer: epoch %s is LATE (finalized head %d, cutoff %d); not published, "
                "%d rows carry to the next artifact",
                rec.epoch_id,
                head.block,
                cutoff,
                rec.rows or 0,
            )
            outcomes.append(EpochOutcome(rec.epoch_index, rec.epoch_id, A_LATE, rows=rec.rows))
            return

        if rec.status == CLOSED or files is None:
            rec, files = self._build(rec, head, pinned, outcomes)
        try:
            result = publish_epoch(self._publisher, rec.epoch_id, files)
        except ImmutableArtifactError:
            self._conflict(rec, outcomes)
            return
        self._state.mark_published(rec)
        action = A_ALREADY_PUBLISHED if result == ALREADY_PUBLISHED else A_PUBLISHED
        log.info("finalizer: epoch %s %s", rec.epoch_id, action)
        outcomes.append(self._outcome(rec, action, files))

    def _load_built(self, rec: EpochRecord) -> dict[str, bytes] | None:
        """The stored files if they are whole, ours and the ones the record names."""
        try:
            files = self._state.load_artifact(rec.epoch_id)
            check_artifact(
                files,
                public_key=self._signer.public_key,
                netuid=self.config.netuid,
                epoch_index=rec.epoch_index,
                epoch_id=rec.epoch_id,
            )
        except (StateError, ArtifactError):
            return None
        return files if files[FINALIZED] == (rec.manifest_sha256 or "").encode() else None

    def _outcome(
        self, rec: EpochRecord, action: str, files: Mapping[str, bytes] | None
    ) -> EpochOutcome:
        if files is None:
            return EpochOutcome(rec.epoch_index, rec.epoch_id, action, rows=rec.rows)
        summary = check_artifact(files)
        return EpochOutcome(
            rec.epoch_index,
            rec.epoch_id,
            action,
            rows=summary["rows"],
            total_ndollars=summary["total_earnings_ndollars"],
        )

    def _conflict(self, rec: EpochRecord, outcomes: list[EpochOutcome]) -> None:
        log.error(
            "finalizer: epoch %s is finalized in the store with DIFFERENT content. Nothing "
            "was overwritten; its %d rows are neither published here nor carried. A person "
            "must look.",
            rec.epoch_id,
            rec.rows or 0,
        )
        self._state.put(replace(rec, status=CONFLICT, note="store holds another artifact"))
        outcomes.append(EpochOutcome(rec.epoch_index, rec.epoch_id, A_CONFLICT, rows=rec.rows))

    # ------------------------------------------------------------------- building

    def _drop_beyond_limit(self, outcomes: list[EpochOutcome]) -> list[EpochRecord]:
        """The late epochs the next artifact will carry (at most 3, the newest). Older
        ones are given up, loudly."""
        pending = self._state.pending_carry()
        for old in pending[:-MAX_CARRIED] if len(pending) > MAX_CARRIED else []:
            rows = aggregate(
                self._journal.epoch_rows(old.epoch_index),
                epoch_id=old.epoch_id,
                epoch_index=old.epoch_index,
                provider_of=self._provider_of,
                bonus_bp=self.config.bonus.bp_for(old.epoch_index),
            )
            per_miner: dict[str, int] = {}
            for r in rows:
                per_miner[r["miner_hotkey"]] = (
                    per_miner.get(r["miner_hotkey"], 0) + r["earnings_ndollars"]
                )
            total = sum(per_miner.values())
            log.error(
                "finalizer: DROPPED epoch %s: %d nanodollars of miner earnings will not be "
                "paid (more than %d late epochs were waiting). Per miner: %s",
                old.epoch_id,
                total,
                MAX_CARRIED,
                ", ".join(f"{h}={n}" for h, n in sorted(per_miner.items())),
            )
            self._state.put(replace(old, status=DROPPED, dropped_ndollars=total))
            outcomes.append(
                EpochOutcome(
                    old.epoch_index, old.epoch_id, A_DROPPED, rows=old.rows, total_ndollars=total
                )
            )
        return pending[-MAX_CARRIED:]

    def _build(
        self, rec: EpochRecord, head: Head, pinned: int, outcomes: list[EpochOutcome]
    ) -> tuple[EpochRecord, dict[str, bytes]]:
        carried = [] if self.receipts_bundle else self._drop_beyond_limit(outcomes)
        pool = self._chain.pool_inputs(self.config.netuid, MECHID, pinned)
        pinned_hash = self._chain.block_hash(pinned)
        journal_rows: list[Mapping[str, Any]] = []
        for idx in [c.epoch_index for c in carried] + [rec.epoch_index]:
            journal_rows.extend(self._journal.epoch_rows(idx))
        receipts: Mapping[str, Mapping[str, Any]] = {}
        leafed: list[dict[str, Any]] = []
        # One figure per request for the rows AND the receipt leaves, so an honest ledger's
        # leaves still sum exactly to its rows when the epoch carries a bonus.
        bonus_bp = self.config.bonus.bp_for(rec.epoch_index)

        def earn_pico(row: Mapping[str, Any]) -> int:
            return ledger_earn_pico(row, bonus_bp)

        if self.receipts_bundle:
            fn = getattr(self._journal, "receipts_for", None)
            receipts = fn([r["request_id"] for r in journal_rows]) if callable(fn) else {}
            journal_rows, leafed = backed_rows(
                journal_rows, receipts, rec.epoch_index, earn_pico, self._provider_of
            )
        artifact = build_artifact(
            netuid=self.config.netuid,
            epoch_index=rec.epoch_index,
            epoch_id=rec.epoch_id,
            journal_rows=journal_rows,
            pool=pool,
            pinned_block=pinned,
            pinned_block_hash=pinned_hash,
            published_at_block=head.block,
            carried_from=[c.epoch_id for c in carried],
            # What the chain reader says about its own inputs (the two alpha prices and
            # the rule; the validator requires them) goes in next to the fixed entries.
            sources={**self.config.sources, **dict(getattr(pool, "sources", None) or {})},
            signer=self._signer,
            provider_of=self._provider_of,
            bonus_bp=bonus_bp,
        )
        files = dict(artifact.files)
        if self.receipts_bundle:
            pairs = {
                (receipts[r["request_id"]]["miner_hotkey"], receipts[r["request_id"]]["td_pubkey"])
                for r in leafed
            }
            relays = self.relays_for(pairs) if self.relays_for is not None and pairs else {}
            files.update(
                build_bundle(
                    netuid=self.config.netuid,
                    mechid=MECHID,
                    epoch_index=rec.epoch_index,
                    epoch_id=rec.epoch_id,
                    leafed=leafed,
                    receipts=receipts,
                    relays=relays,
                    provider_of=self._provider_of,
                    earn_pico=earn_pico,
                    manifest_bytes=files[MANIFEST],
                    signer=self._signer,
                )
            )
        # Files first, then the record that says they are there: a crash in between
        # leaves the epoch `closed`, and the next tick builds it again.
        self._state.save_artifact(rec.epoch_id, files)
        built = self._state.put(
            replace(
                rec,
                status=BUILT,
                carried_from=tuple(c.epoch_index for c in carried),
                published_at_block=head.block,
                manifest_sha256=artifact.manifest_sha256,
            )
        )
        return built, files

    # ------------------------------------------------------------------ read-only

    def artifact_files(self, epoch_index: int) -> dict[str, bytes] | None:
        """The files built for an epoch (the bytes that were or will be published), or
        None if nothing was built for it."""
        rec = self._state.get(epoch_index)
        if rec is None or rec.manifest_sha256 is None:
            return None
        return self._state.load_artifact(rec.epoch_id)
