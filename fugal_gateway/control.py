"""The control process's listener and chain reader, and its miner side.

Always, whatever is switched on: ``control_app`` (``GET /health``: every job's last run
and last error, the journal, and a block per feature that is on) served by
``ControlListener`` on the control port (loopback by default), behind the same Host check
as the buyer API; and ``connect_chain``, the one way the gateway gets a real chain reader.

``fugal-gateway control`` builds a ``MinerControl`` when miner supply is on
(``FUGAL_GATEWAY_MINERS=1``). It owns:

- the registry (``registry.Registry`` over ``registry.RegistryStore``) and its HTTP API,
  mounted on that same listener (it is meant to sit behind the reverse proxy on its own
  path) next to ``GET /health``;
- the registry's periodic work as separate jobs, so one failing does not stop the others:
  ``registry-terms``, ``registry-approved``, ``registry-chain``, ``registry-attest``,
  ``registry-probe`` and ``registry-snapshot``;
- ``miner-feedback``: served-request outcomes into the registry's reliability tallies;
- ``finalizer``: ``EpochFinalizer.tick()`` on a timer.

The three jobs that talk to relays or the chain (chain, attest, probe) take one lock, so
they run in the order the registry's own ``tick`` ran them and never interleave on a
worker's row. The snapshot job does not wait for them: it reads the store at one instant
and writes, so a slow attestation round cannot make the snapshot go stale.

The approved relay image list (real attestation) is re-read on the ``registry-approved``
timer: when the file's content changes it is parsed (a bad list is refused and the old
one stays), every attested worker is checked against it at once, those on an image no
longer listed are suspended (``Registry.revoke_unapproved``), and a snapshot is written
straight away. The snapshot job also re-reads the file and re-checks the workers before
every write, so no snapshot names a worker on a revoked image. No restart is needed.

Served-request feedback
-----------------------
The serving process learns how each miner call ended; the control process owns the
registry store. The outcomes cross in the request journal, which both processes already
share and which is the durable record of every miner call: a route attempt is one journal
row, with the worker id on it, and it ends SETTLED, REJECTED or ABANDONED.

"Finished and not yet in an epoch" is the window of rows still to count. ``ServedFeedback``
reads that window on a timer, counts each row it has not counted yet into
``RegistryStore.record_served``, and keeps the ids it has counted in a small file. The
finalizer reaches the journal through ``FeedbackJournal``, which runs one more pass right
before rows are assigned to an epoch, so no row leaves the window uncounted.

Nothing is lost when either process dies: the row is in the journal before the supplier is
called. The tallies and the cursor file are two files, so they cannot change in one
transaction: a crash between counting a batch and saving the cursor counts that batch (at
most ``FEEDBACK_BATCH`` rows) a second time. They are reliability counters, not money. The
ledger never waits for them: if a pass fails, the epoch still closes.

What counts: SETTLED and REJECTED are a served request, unless the row's pricing policy
says the upstream answered with another model or nothing was delivered; ABANDONED is a
failure, unless the reason is the gateway's own (the buyer left before any byte, the
journal deadline passed, an internal error). Those are counted as neither.

Attestation and the chain
-------------------------
``build_verifier`` is the only place a verifier is chosen. Mock attestation is refused by
configuration when the network setting names mainnet, by ``MockAttestationVerifier`` when
the connected chain's genesis is finney's, and by ``Registry`` again against the reader it
was given. ``GuardedChainReader`` remembers the genesis it first saw and refuses a
reconnection that lands on another chain. ``connect_chain`` is the only place the real
``SubstrateChainReader`` is constructed; tests pass a reader in through ``Seams``.

One reader per process. With miner supply on, the credit jobs (the gamma reader, the stake
grants) are handed the miner side's reader, the same instance. With it off they build
theirs with ``connect_chain`` too, on first use, as does the serving process for its
on-demand gamma read; those have no epoch clock, so their reader refuses ``pool_inputs``.

Never logged or put in a health answer: node secrets, signing key material, S3
credentials, request bodies.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import os
import socket
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from fugal_gateway.catalog import Catalog
from fugal_gateway.chain.reader import ChainReader, Head, PoolInputs, SubnetLockState, SubnetTao
from fugal_gateway.config import (
    CHAIN_FAKE,
    EPOCH_INTERVAL_ENV,
    ConfigError,
    CreditsConfig,
    MinerConfig,
)
from fugal_gateway.credits.grants import DayRecord
from fugal_gateway.credits.lockstore import LockStore, epoch_record
from fugal_gateway.finalizer import (
    ArtifactSigner,
    EpochClock,
    EpochFinalizer,
    FinalizerConfig,
    FinalizerState,
    JobResult,
    LocalDirPublisher,
    Publisher,
    PublishError,
    S3Publisher,
    SigningKeyError,
    StateError,
    SubnetEpochClock,
)
from fugal_gateway.finalizer.artifact import check_artifact
from fugal_gateway.finalizer.clock import EpochClockError
from fugal_gateway.finalizer.epoch import (
    BUILT,
    CLOSED,
    CLOSING,
    CONFLICT,
    DROPPED,
    PUBLISHED,
    atomic_write,
)
from fugal_gateway.finalizer.job import A_CONFLICT, A_DROPPED, A_RETRY
from fugal_gateway.finalizer.promo import bonus_pico, parse_bonus
from fugal_gateway.handlers.charge import (
    POLICY_MODEL_MISMATCH,
    POLICY_NOT_DELIVERED,
    POLICY_NOTHING_USED,
    POLICY_RECEIPT_REJECTED,
    POLICY_RELAY_CUT,
    POLICY_STREAM_CUT,
    POLICY_ZERO_WITH_CONTENT,
)
from fugal_gateway.handlers.jobs import JobRunner, PeriodicJob
from fugal_gateway.handlers.run import (
    ABANDON_ACCOUNTING,
    ABANDON_INTERNAL,
    RELAY_CANCELLED,
    parse_rejection_kind,
)
from fugal_gateway.ledger.journal import ANOMALY_MINER_ACCOUNTING, REASON_DEADLINE
from fugal_gateway.registry import (
    AttestationConfigError,
    AttestationVerifier,
    MockAttestationVerifier,
    OfferPolicy,
    ProbeConfig,
    ProbePlan,
    Registry,
    RegistryConfig,
    RegistryStore,
    RelayHttp,
    TdxAttestationVerifier,
    Terms,
    registry_routes,
    supply_switch,
)
from fugal_gateway.registry.netcheck import Resolver
from fugal_gateway.registry.ramp import Ramp
from fugal_gateway.registry.snapshot import write_snapshot
from fugal_gateway.registry.store import (
    ACCOUNTING_SHARE_BP,
    ACCOUNTING_SUSPEND,
    ACCOUNTING_WINDOW_S,
    REJECTION_HOLD_S,
    REJECTION_MIN_BUYERS,
    REJECTION_SHARE_BP,
    REJECTION_WINDOW_S,
    StoreError,
)
from fugal_gateway.registry.terms import TermsError
from fugal_gateway.wire.errors import json_response
from fugal_gateway.wire.middleware import LOOPBACK, browser_defences

log = logging.getLogger("fugal_gateway.control")

JOB_TERMS = "registry-terms"
JOB_APPROVED = "registry-approved"
JOB_CHAIN = "registry-chain"
JOB_ATTEST = "registry-attest"
JOB_PROBE = "registry-probe"
JOB_SNAPSHOT = "registry-snapshot"
JOB_FEEDBACK = "miner-feedback"
JOB_FINALIZER = "finalizer"

FEEDBACK_BATCH = 50
# How many of the newest epochs a conflict or a dropped epoch keeps /health degraded for.
ATTENTION_WINDOW_EPOCHS = 24
_TERMS_POINTER_VERSION = 1
_FEEDBACK_VERSION = 1


# --------------------------------------------------------------------------- small files


def load_probe_plan(path: str) -> ProbePlan | None:
    """Provider wires and paths from the relay image's ``upstreams.json``, or None when
    no file is configured (every provider is then asked the OpenAI way). The serving
    process and the control process must be given the same file."""
    if not path:
        return None
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(
            f"cannot read FUGAL_GATEWAY_RELAY_UPSTREAMS ({type(e).__name__})"
        ) from None
    except ValueError:
        raise ConfigError("FUGAL_GATEWAY_RELAY_UPSTREAMS is not JSON") from None
    try:
        return ProbePlan.from_upstreams(doc)
    except ValueError as e:
        raise ConfigError(f"FUGAL_GATEWAY_RELAY_UPSTREAMS: {e}") from None


def load_model_ids(path: str) -> dict[tuple[str, str], str]:
    """``FUGAL_GATEWAY_MINER_MODEL_IDS``: {provider: {product id: model id}} -> the offer
    policy's map. Empty without a file. Every id must be plain text without a customer-model
    shape the relay refuses (checked again per provider when routes are built)."""
    if not path:
        return {}
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(
            f"FUGAL_GATEWAY_MINER_MODEL_IDS is not usable ({type(e).__name__})"
        ) from None
    out: dict[tuple[str, str], str] = {}
    if not isinstance(doc, dict):
        raise ConfigError("FUGAL_GATEWAY_MINER_MODEL_IDS wants {provider: {product: model id}}")
    for provider, rows in doc.items():
        if not isinstance(rows, dict):
            raise ConfigError(f"FUGAL_GATEWAY_MINER_MODEL_IDS: {provider} wants an object")
        for product, model in rows.items():
            if not isinstance(model, str) or not model.strip():
                raise ConfigError(f"FUGAL_GATEWAY_MINER_MODEL_IDS: {provider}/{product} is empty")
            out[(str(provider), str(product))] = model.strip()
    return out


def load_deny_list(path: str) -> frozenset[str]:
    """``FUGAL_GATEWAY_MINERS_DENY_FILE``: one SS58 hotkey per line, ``#`` starts a comment,
    blank lines skipped (deploy/miners/deny.txt). A line that is not a hotkey refuses the
    whole file: a typo must not let a denied miner in. No path: nobody is denied."""
    if not path:
        return frozenset()
    from fugal_gateway.chain.keys import ss58_decode

    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(
            f"FUGAL_GATEWAY_MINERS_DENY_FILE is not readable ({type(e).__name__})"
        ) from None
    out: set[str] = set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            ss58_decode(line)
        except ValueError:
            raise ConfigError(
                f"FUGAL_GATEWAY_MINERS_DENY_FILE line {n} is not an SS58 hotkey"
            ) from None
        out.add(line)
    return frozenset(out)


def approved_entries(miners: MinerConfig) -> tuple[list[str], str]:
    """The approved relay images in force and a digest that changes when they may have:
    the plain file (``read_approved``), or with ``FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY`` set,
    the signed document (registry/approved_doc.py, owner decision D7)."""
    if not miners.approved_pubkey:
        path = miners.approved_path
        entries = read_approved(path)
        try:
            digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError as e:
            raise ConfigError(
                f"cannot read FUGAL_GATEWAY_RELAY_APPROVED ({type(e).__name__})"
            ) from None
        return entries, digest
    from fugal_gateway.registry import approved_doc

    if not approved_doc.present(miners.approved_path, miners.approved_seed_path):
        # Nothing pushed and no seed yet: no relay is admitted, and control still runs
        # (the reconciler, prices and the ledger do not wait for miners).
        log.error(
            "registry: no signed approved relay list yet; no relay is admitted until one is "
            "pushed (POST /ops/v1/miners/approved)"
        )
        return [], ""
    try:
        doc = approved_doc.load(
            miners.approved_path,
            miners.approved_seed_path,
            miners.approved_pubkey,
            network=miners.approved_network,
            min_issued_at=miners.approved_min_issued_at,
        )
    except approved_doc.ApprovedDocError as e:
        raise ConfigError(f"approved relay list: {e}") from None
    return list(doc.entries), doc.sha256


def read_approved(path: str) -> list[str]:
    """The approved relay images: one ``<measurement>:<compose hash>`` per line; blank
    lines and ``#`` comments are skipped. The verifier parses and checks the entries."""
    if not path:
        raise ConfigError(
            "FUGAL_GATEWAY_RELAY_APPROVED is not set: real attestation needs the file of "
            "approved relay images (one <measurement>:<compose hash> per line)"
        )
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise ConfigError(
            f"cannot read FUGAL_GATEWAY_RELAY_APPROVED ({type(e).__name__})"
        ) from None
    entries = [ln.split("#", 1)[0].strip() for ln in lines]
    return [e for e in entries if e]


# --------------------------------------------------------------------------- terms


def _terms_text_path(miners: MinerConfig, version: str) -> Path:
    return Path(miners.terms_dir) / f"{version}.txt"


def set_terms(miners: MinerConfig, version: str, source: str, *, url: str = "") -> Terms:
    """Make ``version`` the current miner terms, with the text in the file ``source``.

    The text is copied into the state directory, so editing the source file later
    changes nothing, and a version names one text for good: setting an existing version
    again with other bytes is refused (miners signed that version for the text they
    read). The pointer is replaced atomically; a running control process picks it up at
    its next ``registry-terms`` pass.
    """
    try:
        raw = Path(source).read_bytes()
    except OSError as e:
        raise ConfigError(f"cannot read the terms text file ({type(e).__name__})") from None
    try:
        terms = Terms.from_text(version, raw, url=url)
    except TermsError as e:
        raise ConfigError(f"terms: {e}") from None
    kept = _terms_text_path(miners, terms.version)
    try:
        if kept.exists():
            if hashlib.sha256(kept.read_bytes()).hexdigest() != terms.text_sha256:
                raise ConfigError(
                    f"terms version {terms.version!r} was already set with another text; a "
                    "changed text needs a new version"
                )
        else:
            atomic_write(kept, raw)
        pointer = {
            "v": _TERMS_POINTER_VERSION,
            "version": terms.version,
            "text_sha256": terms.text_sha256,
            "url": terms.url,
            "set_at": int(time.time()),
        }
        atomic_write(
            Path(miners.terms_pointer), json.dumps(pointer, sort_keys=True, indent=1).encode()
        )
    except OSError as e:
        raise ConfigError(f"cannot write the terms ({type(e).__name__})") from None
    return terms


def load_terms(miners: MinerConfig) -> Terms:
    """The current terms, as ``set_terms`` left them. Refuses a pointer whose kept text
    is missing or no longer has the hash that was set."""
    try:
        pointer = json.loads(Path(miners.terms_pointer).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(
            "no miner terms are set: run `fugal-gateway miners terms --version <label> "
            "--file <text file>` first"
        ) from None
    except (OSError, ValueError) as e:
        raise ConfigError(f"the terms pointer is unreadable ({type(e).__name__})") from None
    if not isinstance(pointer, dict) or pointer.get("v") != _TERMS_POINTER_VERSION:
        raise ConfigError("the terms pointer is of an unknown version")
    version, url = pointer.get("version"), pointer.get("url") or ""
    try:
        terms = Terms.from_file(version, _terms_text_path(miners, str(version)), url=str(url))
    except (OSError, TermsError) as e:
        raise ConfigError(f"the terms text for the current version is unusable ({e})") from None
    if terms.text_sha256 != pointer.get("text_sha256"):
        raise ConfigError(
            f"the kept text of terms version {terms.version!r} has changed since it was set; "
            "set the terms again under a new version"
        )
    return terms


# --------------------------------------------------------------------------- the chain


def _genesis(reader: ChainReader) -> str:
    g = reader.genesis_hash()
    if not isinstance(g, str) or not g:
        raise ConfigError("the chain did not report a genesis hash")
    return g.lower().removeprefix("0x")


class GuardedChainReader:
    """One chain reader for the whole control process.

    The registry reads the chain from worker threads and the finalizer from its own, and
    a substrate connection is one socket: every call here holds a lock. After a call
    fails, the connection is thrown away and made again before the next call (a
    long-lived websocket does drop), and the new connection must report the genesis hash
    the first one did, so a reader that was checked as "not mainnet" can never quietly
    become a mainnet one, or the other way round. ``keep`` lists failures that say
    nothing about the connection (the chain has no data for that block).

    ``pool=False`` is a reader built without the subnet's epoch length (a process with no
    epoch clock: only the credit features read through it). It refuses ``pool_inputs``,
    whose emission figure is per epoch, instead of answering with a wrong one.
    """

    def __init__(
        self,
        connect: Callable[[], ChainReader],
        *,
        keep: tuple[type[BaseException], ...] = (),
        pool: bool = True,
    ) -> None:
        self._connect = connect
        self._keep = keep
        self._pool = pool
        self._lock = threading.RLock()
        self._inner: ChainReader | None = connect()
        self._genesis = _genesis(self._inner)
        self.reconnects = 0

    def _call(self, name: str, *args: Any) -> Any:
        with self._lock:
            if self._inner is None:
                inner = self._connect()
                if _genesis(inner) != self._genesis:
                    raise ConfigError(
                        "the chain connection now reports another genesis hash than at "
                        "start-up; refusing to read from a different network"
                    )
                self._inner = inner
                self.reconnects += 1
                log.warning("chain: reconnected (%d so far)", self.reconnects)
            try:
                return getattr(self._inner, name)(*args)
            except self._keep:
                raise
            except Exception:
                self._inner = None  # the next call connects again
                raise

    def genesis_hash(self) -> str:
        return "0x" + self._genesis

    def finalized_head(self) -> Head:
        return self._call("finalized_head")

    def block_hash(self, block: int) -> str:
        return self._call("block_hash", block)

    def uid_of(self, netuid: int, hotkey: str, block: int) -> int | None:
        return self._call("uid_of", netuid, hotkey, block)

    def stake_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._call("stake_alpha_rao", netuid, coldkey, block)

    def locked_alpha_rao(self, netuid: int, coldkey: str, block: int) -> int:
        return self._call("locked_alpha_rao", netuid, coldkey, block)

    def owner_locked_alpha_rao(
        self, netuid: int, coldkey: str, owner_hotkey: str, block: int
    ) -> int:
        return self._call("owner_locked_alpha_rao", netuid, coldkey, owner_hotkey, block)

    def subnet_lock_state(self, netuid: int, block: int) -> SubnetLockState:
        return self._call("subnet_lock_state", netuid, block)

    def subnet_tao(self, netuid: int, block: int) -> SubnetTao:
        return self._call("subnet_tao", netuid, block)

    def gamma_spent(
        self, netuid: int, service_hotkey: str, customer_hotkey: str, block: int
    ) -> int:
        return self._call("gamma_spent", netuid, service_hotkey, customer_hotkey, block)

    def pool_inputs(self, netuid: int, mechid: int, block: int) -> PoolInputs:
        if not self._pool:
            raise RuntimeError(
                "this chain reader was built without the subnet's epoch length: it reads "
                "no pool inputs"
            )
        return self._call("pool_inputs", netuid, mechid, block)


def connect_chain(miners: MinerConfig, blocks_per_epoch: int | None) -> ChainReader:
    """The real chain reader. The ONLY place ``SubstrateChainReader`` is constructed, for
    miner supply and for the credit features alike; no test reaches it (tests pass a
    reader through ``Seams``, or replace this function).

    ``blocks_per_epoch`` is the epoch clock's epoch length. None is a process without an
    epoch clock (the serving process; a control process with miner supply off): the
    reader then serves every read but ``pool_inputs``."""
    from fugal_gateway.chain.substrate import (
        ChainDataUnavailable,
        ChainReadError,
        SubstrateChainReader,
    )

    pool = blocks_per_epoch is not None
    bpe = blocks_per_epoch if blocks_per_epoch is not None else 1  # unused: pool_inputs is off

    def connector(network: str) -> Callable[[], ChainReader]:
        def connect() -> ChainReader:
            return SubstrateChainReader.connect(network, blocks_per_epoch=bpe)

        return connect

    def guarded(network: str) -> Callable[[], ChainReader]:
        return lambda: GuardedChainReader(
            connector(network), keep=(ChainDataUnavailable,), pool=pool
        )

    try:
        primary = guarded(miners.chain_network)()
        fallbacks = miners.chain_fallbacks()
        if not fallbacks:
            return primary
        from fugal_gateway.chain.fallback import FallbackChainReader

        return FallbackChainReader(
            primary,
            [(url, guarded(url)) for url in fallbacks],
            keep=(ChainDataUnavailable,),
            max_lag_blocks=miners.chain_max_lag_blocks,
        )
    except ConfigError:
        raise
    except Exception as e:
        # The reader's own errors are sentences without secrets; anything else (the
        # SDK's, the socket's) is named by class only.
        why = str(e) if isinstance(e, ChainReadError) else type(e).__name__
        raise ConfigError(
            f"cannot read the chain at FUGAL_GATEWAY_CHAIN_NETWORK={miners.chain_network!r}: {why}"
        ) from None


STAMP_SKEW_MS = 5_000  # a call opened this soon after a new epoch was written may carry the old


def _stamp_gate(journal: Any, firsts: Mapping[int, int]) -> Callable[[int], bool]:
    """The finalizer's stamp gate (receipts version 2): epoch E may close once epoch E+1
    has been written into a snapshot and no miner call opened before then (plus a small
    skew) is still running, since only those can carry E."""

    def gate(epoch_index: int) -> bool:
        first = firsts.get(epoch_index + 1)
        if first is None:
            return False  # E+1 not written yet: calls are still being stamped E
        return journal.open_miner_rows_opened_before(first + STAMP_SKEW_MS) == 0

    return gate


def subnet_epoch_clock(miners: MinerConfig) -> SubnetEpochClock:
    """The real epoch clock, checked: the subnet package must be installed, and the
    epoch interval it read must be the one this process was configured with."""
    if not miners.epoch_interval:
        raise ConfigError(
            f"{EPOCH_INTERVAL_ENV} is not set: the epoch finalizer needs it set exactly as "
            "the validators set it (mainnet: 4320), or the two disagree on every boundary"
        )
    clock = SubnetEpochClock()
    try:
        clock.blocks_per_epoch  # noqa: B018 - loads the subnet package, or says why not
        from fugal_subnet import config as subnet_config  # type: ignore[import-not-found]
    except (EpochClockError, ImportError) as e:
        raise ConfigError(
            "the epoch finalizer needs the subnet package (fugal_subnet) in the control "
            f"process's environment: {e}"
        ) from None
    seen = getattr(subnet_config, "EPOCH_INTERVAL", None)
    if not miners.epoch_interval.isdigit() or seen != int(miners.epoch_interval):
        raise ConfigError(
            f"the subnet package read an epoch interval of {seen!r} but {EPOCH_INTERVAL_ENV} "
            f"is {miners.epoch_interval!r} here: set it (whole seconds) in the process "
            "environment before start-up"
        )
    return clock


def blocks_per_epoch_of(clock: EpochClock) -> int:
    """The epoch length the chain reader must be given: the clock's own."""
    bpe = getattr(clock, "blocks_per_epoch", None)
    if isinstance(bpe, bool) or not isinstance(bpe, int) or bpe < 1:
        raise ConfigError("the epoch clock does not report a usable epoch length")
    return bpe


# --------------------------------------------------------------------------- attestation


def build_verifier(miners: MinerConfig, chain: ChainReader) -> AttestationVerifier:
    """The attestation verifier for this configuration. The only place one is chosen.

    ``mock`` builds ``MockAttestationVerifier``, which reads the chain's genesis and
    refuses finney's; an unreadable chain is a refusal too. ``real`` builds the TDX
    verifier and makes it ready now, so a missing subnet package or a bad approved list
    stops the start with a sentence instead of failing every relay later.
    """
    try:
        if miners.mock_attestation:
            return MockAttestationVerifier(chain)
        verifier = TdxAttestationVerifier(
            approved_entries(miners)[0],
            pccs_url=miners.pccs_url or None,
            allow_empty=bool(miners.approved_pubkey),
        )
        verifier.ensure_ready()
        return verifier
    except AttestationConfigError as e:
        raise ConfigError(f"attestation ({miners.attestation}): {e}") from None
    except ConfigError:
        raise
    except Exception as e:
        # For mock this is a chain whose genesis could not be read: no genesis, no mock.
        raise ConfigError(
            f"attestation ({miners.attestation}): the verifier could not be set up "
            f"({type(e).__name__})"
        ) from None


# --------------------------------------------------------------------------- the ledger


def build_signer(miners: MinerConfig) -> ArtifactSigner:
    from fugal_gateway import sealed_bundle

    sealed = sealed_bundle.ledger_signing_key()
    if sealed is not None:
        # The sealed bundle is installed: the key is in memory, never in a file.
        if not sealed:
            raise ConfigError(
                "the sealed bundle holds no ledger_signing_key: push one to sign the epoch ledger"
            )
        try:
            return ArtifactSigner.from_bytes(sealed.encode())
        except SigningKeyError as e:
            raise ConfigError(str(e)) from None
    if not miners.ledger_key_file:
        raise ConfigError(
            "FUGAL_GATEWAY_LEDGER_KEY_FILE is not set: name the file holding the ed25519 "
            "key that signs the epoch ledger"
        )
    try:
        return ArtifactSigner.from_file(miners.ledger_key_file)
    except SigningKeyError as e:
        raise ConfigError(str(e)) from None


def build_publisher(miners: MinerConfig, env: Mapping[str, str]) -> Publisher:
    """Where the epoch ledger is published: a local directory or an S3-compatible
    bucket, exactly one of them. S3 credentials are read here and go nowhere else."""
    if miners.ledger_dir and miners.ledger_s3:
        raise ConfigError(
            "set FUGAL_GATEWAY_LEDGER_DIR or the FUGAL_GATEWAY_LEDGER_S3_* variables, not both"
        )
    if miners.ledger_dir:
        root = Path(miners.ledger_dir).expanduser()
        if not root.is_dir() or not os.access(root, os.W_OK | os.X_OK):
            raise ConfigError(f"FUGAL_GATEWAY_LEDGER_DIR is not a writable directory: {root}")
        return LocalDirPublisher(root)
    if miners.ledger_s3:
        try:
            return S3Publisher(
                endpoint=miners.ledger_s3_endpoint,
                bucket=miners.ledger_s3_bucket,
                region=miners.ledger_s3_region,
                access_key_id=(env.get("FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID") or "").strip(),
                secret_access_key=(
                    env.get("FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY") or ""
                ).strip(),
                key_prefix=miners.ledger_s3_prefix,
            )
        except PublishError as e:
            raise ConfigError(f"epoch ledger storage: {e}") from None
    raise ConfigError(
        "no place to publish the epoch ledger: set FUGAL_GATEWAY_LEDGER_DIR (a directory) "
        "or the FUGAL_GATEWAY_LEDGER_S3_* variables"
    )


class FinalizerRetrying(RuntimeError):
    """A finalizer step failed and will be tried again at the next tick."""


class FinalizerConflict(RuntimeError):
    """The store holds another finalized artifact for an epoch. A person must look."""


class FinalizerDroppedEarnings(RuntimeError):
    """More late epochs were waiting than can be carried; the oldest were given up."""


# --------------------------------------------------------------------------- feedback

# Reasons a journal row was abandoned that say nothing about the miner.
NOT_THE_MINERS = frozenset({REASON_DEADLINE, RELAY_CANCELLED, ABANDON_INTERNAL, ABANDON_ACCOUNTING})
_NOT_SERVED = (
    POLICY_MODEL_MISMATCH,
    POLICY_RECEIPT_REJECTED,
    POLICY_NOT_DELIVERED,
    POLICY_STREAM_CUT,
    POLICY_RELAY_CUT,
    POLICY_ZERO_WITH_CONTENT,
)
# Settled rows that count toward the worker's suspension (``record_stream_cut``, a run of
# ``STREAM_CUT_SUSPEND`` with no served request between): the relay's own cut marker, and
# content delivered with an explicit zero usage report.
_CUT_FAULTS = (POLICY_RELAY_CUT, POLICY_ZERO_WITH_CONTENT)


def served_outcome(row: Mapping[str, Any]) -> bool | None:
    """How a finished miner row counts for the worker: True served, False failed, None
    neither (see the module docstring)."""
    state = row.get("state")
    if state == "abandoned":
        return None if (row.get("abandon_reason") or "") in NOT_THE_MINERS else False
    if state in ("settled", "rejected"):
        if row.get("pricing_policy") == POLICY_NOTHING_USED:
            return None  # the supplier reported nothing used and nothing came: neither
        return row.get("pricing_policy") not in _NOT_SERVED
    return None


class ServedFeedback:
    """Counts finished miner rows into the registry's reliability tallies, once each.

    ``run_once`` is blocking (SQLite and one small file); call it in a thread. It is safe
    from several threads: the feedback job and the finalizer's close both call it.
    """

    def __init__(
        self,
        journal: Any,
        store: RegistryStore,
        path: str | os.PathLike[str],
        *,
        batch: int = FEEDBACK_BATCH,
    ) -> None:
        self._journal, self._store = journal, store
        self._path = Path(path)
        self._batch = max(1, int(batch))
        self._lock = threading.Lock()
        self._counted = self._load()
        self._served_window: dict[tuple[str, str], collections.deque] = {}
        self.served = 0
        self.failed = 0
        self.neither = 0
        self.last_pass_at: float | None = None

    def _load(self) -> set[str]:
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
            if doc.get("v") != _FEEDBACK_VERSION:
                raise ValueError("unknown version")
            ids = doc["counted"]
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError("counted is not a list of ids")
            return set(ids)
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, KeyError, AttributeError, TypeError) as e:
            # Starting empty counts the rows still in the window once more: at most one
            # epoch's worth of reliability marks, never money.
            log.error(
                "feedback: the cursor file is unreadable (%s); starting empty", type(e).__name__
            )
            return set()

    def _save(self, counted: set[str]) -> None:
        doc = {"v": _FEEDBACK_VERSION, "counted": sorted(counted)}
        atomic_write(self._path, json.dumps(doc, separators=(",", ":")).encode())

    @property
    def window(self) -> int:
        """Rows counted and still waiting for their epoch."""
        return len(self._counted)

    def run_once(self) -> int:
        """Count every finished miner row not counted yet. Returns how many were new."""
        with self._lock:
            rows = self._journal.unassigned_miner_rows(include_abandoned=True)
            live = {r["request_id"] for r in rows}
            counted = self._counted & live  # rows now in an epoch have left the window
            pruned = len(counted) != len(self._counted)
            self._counted = counted
            new = [r for r in rows if r["request_id"] not in counted]
            kinds = self._anomaly_kinds([r["request_id"] for r in new])
            for start in range(0, len(new), self._batch):
                for r in new[start : start + self._batch]:
                    outcome = served_outcome(r)  # at any price (registry/ramp.py, 2026-12-23)
                    worker = r.get("worker_id")
                    if outcome is None or not isinstance(worker, str) or not worker:
                        self.neither += 1
                    else:
                        self._store.record_served(worker, outcome)
                        self._count_anomalies(r, worker, kinds.get(r["request_id"], set()))
                        policy = r.get("pricing_policy")
                        if policy in _CUT_FAULTS:
                            # The relay's own cut marker (never a break or a timeout), or
                            # content with an explicit zero usage report: toward the
                            # worker's suspension (STREAM_CUT_SUSPEND in a row).
                            if self._store.record_stream_cut(
                                worker, int(time.time()), reason=str(policy)
                            ):
                                log.warning(
                                    "feedback: worker %s suspended after repeated %s",
                                    worker,
                                    policy,
                                )
                        if outcome:
                            self.served += 1
                        else:
                            self.failed += 1
                    counted.add(r["request_id"])
                # Saved after every batch: a crash before this line re-counts the batch.
                self._save(counted)
            if pruned and not new:
                self._save(counted)
            self.last_pass_at = time.time()
            self._check_rejections(self.last_pass_at)
            return len(new)

    def _count_anomalies(self, row: Mapping[str, Any], worker: str, kinds: set[str]) -> None:
        """The rolling windows behind two suspensions, kept in this process (a restart
        starts them over):

        - usage over its bound, per worker and model: the worker is suspended at
          ``ACCOUNTING_SUSPEND`` or more in ``ACCOUNTING_WINDOW_S`` AND more than
          ``ACCOUNTING_SHARE_BP`` of its served requests for that model there;
        Provider 400s another route served are judged separately (``_check_rejections``)."""
        now = time.time()
        key = (worker, str(row.get("product_id") or ""))
        q = self._served_window.setdefault(key, collections.deque())
        anomalous = ANOMALY_MINER_ACCOUNTING in kinds
        q.append((now, anomalous))
        while q and q[0][0] < now - ACCOUNTING_WINDOW_S:
            q.popleft()
        bad = sum(1 for _, a in q if a)
        if anomalous and bad >= ACCOUNTING_SUSPEND and bad * 10_000 > ACCOUNTING_SHARE_BP * len(q):
            if self._store.suspend_health(worker, "usage_over_bound", int(now)):
                log.warning(
                    "feedback: worker %s suspended: usage over its bound on %d of %d requests "
                    "for %s in the last hour",
                    worker,
                    bad,
                    len(q),
                    key[1],
                )
            q.clear()

    def _check_rejections(self, now: float) -> None:
        """Provider 400s another route served, judged afresh from the journal over the last
        ``REJECTION_WINDOW_S`` each pass (nothing kept here, so a restart loses nothing).
        Per (worker, provider, model): held out (that offer only, ``hold_offer``) when at
        least ``REJECTION_MIN_BUYERS`` distinct paying buyers (not free tier, and an account
        that has bought credit: journal ``purchased_ever = 1``) saw refusals, the refusals
        are more than ``REJECTION_SHARE_BP`` of refusals plus the worker's own successes on
        that model, and not every worker seen on that provider and model refused the same
        request shape (the provider's rule, not the account's: nobody is held)."""
        read_r = getattr(self._journal, "rejections_since", None)
        read_s = getattr(self._journal, "miner_successes_since", None)
        if not callable(read_r) or not callable(read_s):
            return
        since = int((now - REJECTION_WINDOW_S) * 1000)
        try:
            refusals = read_r(since)
            successes = read_s(since, _NOT_SERVED)
        except Exception as e:
            log.error("feedback: rejections not read (%s)", type(e).__name__)
            return
        evidence: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
        shapes: dict[tuple[str, str, str], set[str]] = {}  # (provider, product, shape) -> workers
        seen: dict[tuple[str, str], set[str]] = {}  # (provider, product) -> workers
        for r in refusals:
            parsed = parse_rejection_kind(str(r["kind"]))
            if parsed is None or r.get("pay_tier") == "free":
                continue
            worker, provider, _product_hash, shape = parsed
            product = str(r.get("product_id") or "")
            # Every refusal shows which workers refuse which shape (that only ever SPARES a
            # worker: the provider's rule). Only a buyer who has bought credit is evidence
            # against one: an account funded only by the starter credit (or unknown, NULL)
            # costs nothing to make, so it neither counts as a buyer nor tips the share.
            shapes.setdefault((provider, product, shape), set()).add(worker)
            seen.setdefault((provider, product), set()).add(worker)
            if r.get("purchased_ever") != 1:
                continue
            evidence.setdefault((worker, provider, product), []).append(
                (str(r.get("principal_id") or ""), shape)
            )
        served: dict[tuple[str, str, str], int] = {}
        for s in successes:
            parts = str(s.get("route_id") or "").split(":", 3)
            if len(parts) != 4:
                continue
            key = (str(s.get("worker_id") or ""), parts[2], str(s.get("product_id") or ""))
            served[key] = served.get(key, 0) + int(s.get("n") or 0)
            seen.setdefault((parts[2], key[2]), set()).add(key[0])
        held = {
            (h["worker_id"], h["provider"], h["product_id"])
            for h in self._store.offer_holds(int(now))
        }
        for (worker, provider, product), items in evidence.items():
            if (worker, provider, product) in held:
                continue
            buyers = {b for b, _ in items if b}
            refused, ok = len(items), served.get((worker, provider, product), 0)
            if len(buyers) < REJECTION_MIN_BUYERS:
                continue
            if refused * 10_000 <= REJECTION_SHARE_BP * (refused + ok):
                continue  # it serves that model fine for others
            others = seen.get((provider, product), set())
            if len(others) >= 2 and all(
                shapes.get((provider, product, shape), set()) >= others for _, shape in items
            ):
                continue  # every worker refuses it: the provider's rule
            if len(others) < 2 and self._capability_passes(worker, provider):
                # A sole worker on the provider: no peer to compare with, so the gateway's
                # own capability probe decides. It passes: the account works for the
                # provider, so the refusals are about request shapes, not this worker.
                continue
            reason = (
                f"Held for an hour: your {provider} account refused {refused} requests for "
                f"{product} from {len(buyers)} different buyers that another worker then "
                f"served, while it served {ok} itself (a model or request shape this account "
                "does not accept). Your other models and providers are not affected; this "
                "one is offered again after the hold."
            )
            self._store.hold_offer(worker, provider, product, reason, int(now), REJECTION_HOLD_S)
            log.warning(
                "feedback: worker %s %s %s held: %d refusals from %d buyers, %d served",
                worker,
                provider,
                product,
                refused,
                len(buyers),
                ok,
            )

    def _capability_passes(self, worker: str, provider: str) -> bool:
        """Whether the gateway's own capability probe currently passes for this worker's
        provider (the registry's ``cap_state``). Probes are per provider: they show the
        account itself works."""
        try:
            return any(
                p.provider == provider and p.cap_state == "healthy"
                for p in self._store.providers(worker)
            )
        except Exception as e:
            log.error("feedback: capability state not read (%s)", type(e).__name__)
            return False

    def _anomaly_kinds(self, request_ids: Sequence[str]) -> dict[str, set[str]]:
        read = getattr(self._journal, "anomaly_kinds", None)
        if not callable(read) or not request_ids:
            return {}
        try:
            return read(request_ids)
        except Exception as e:  # the tallies never block on this
            log.error("feedback: anomaly kinds not read (%s)", type(e).__name__)
            return {}

    def view(self) -> dict[str, Any]:
        last = self.last_pass_at
        return {
            "served": self.served,
            "failed": self.failed,
            "neither": self.neither,
            "window": self.window,
            "last_pass_age_s": None if last is None else int(time.time() - last),
        }


class FeedbackJournal:
    """The journal as the finalizer reaches it: the same three reads and writes, with
    one more feedback pass right before rows are assigned to an epoch. A pass that fails
    is logged and the assignment goes ahead: the ledger never waits for the tallies."""

    def __init__(self, journal: Any, feedback: ServedFeedback) -> None:
        self._journal, self._feedback = journal, feedback

    def unassigned_miner_rows(self, **kw: Any) -> Sequence[Mapping[str, Any]]:
        return self._journal.unassigned_miner_rows(**kw)

    def assign_epoch(self, epoch_index: int, request_ids: Sequence[str]) -> int:
        try:
            self._feedback.run_once()
        except Exception as e:
            log.error(
                "feedback: the pass before closing epoch index %d failed (%s); rows closing "
                "now may go uncounted in the reliability tallies",
                epoch_index,
                type(e).__name__,
            )
        return self._journal.assign_epoch(epoch_index, request_ids)

    def epoch_rows(self, epoch_index: int) -> Sequence[Mapping[str, Any]]:
        return self._journal.epoch_rows(epoch_index)

    def receipts_for(self, request_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        fn = getattr(self._journal, "receipts_for", None)
        return fn(request_ids) if callable(fn) else {}

    def open_miner_rows_opened_before(self, at_ms: int) -> int:
        fn = getattr(self._journal, "open_miner_rows_opened_before", None)
        return fn(at_ms) if callable(fn) else 0

    def payer_split(self, epoch_index: int | None = None) -> dict[str, int]:
        return self._journal.payer_split(epoch_index)

    def miner_answers_by_hotkey(self, not_served: Sequence[str]) -> dict[str, int]:
        """The new-miner ramp's read (registry/ramp.py), passed through."""
        return self._journal.miner_answers_by_hotkey(not_served)


# --------------------------------------------------------------------------- assembly


@dataclass
class Seams:
    """Doubles for tests. The command line passes none of them, so a running control
    process always has the real chain reader, the subnet's epoch clock, pinned TLS to
    relays, the system resolver and the wall clock."""

    chain: ChainReader | None = None
    epoch_clock: EpochClock | None = None
    relay_http: RelayHttp | None = None
    resolver: Resolver | None = None
    clock: Callable[[], float] = time.time
    publisher: Publisher | None = None


# The pool gate (2026-12-13): miner supply closes for the rest of an epoch when collected
# miner earnings reach this share of the epoch's pool (in-flight answers settle after the
# reading, hence the margin); the pool is re-read from the chain this often.
POOL_CLOSE_BP = 9_500
POOL_REFRESH_S = 300


def pool_switch_open(taken_nd: int, pool_nd: int) -> bool:
    """Whether a switch is open: ``taken`` below ``POOL_CLOSE_BP`` of ``pool`` (exactly
    ``taken * 10_000 // pool < POOL_CLOSE_BP``, the one gate's own test)."""
    return pool_nd > 0 and taken_nd * 10_000 < POOL_CLOSE_BP * pool_nd


@dataclass
class MinerControl:
    """Everything miner-side the control process runs. Built by ``build_miner_control``."""

    miners: MinerConfig
    catalog: Catalog
    store: RegistryStore
    registry: Registry
    chain: ChainReader
    genesis: str
    signer: ArtifactSigner
    finalizer: EpochFinalizer
    finalizer_state: FinalizerState
    feedback: ServedFeedback
    blocks_per_epoch: int
    app: Any = None  # the registry API and /health, as an ASGI app (set by build)
    _relay_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _terms_key: tuple[int, int] | None = None
    _approved_digest: str | None = None  # sha256 of the approved list file last loaded
    # epoch index -> when a snapshot first named it (ms), for the finalizer's stamp gate.
    epoch_first_written_ms: dict[int, int] = field(default_factory=dict)
    _snapshot_view: dict[str, Any] = field(default_factory=dict)
    _finalizer_view: dict[str, Any] = field(default_factory=dict)
    # The epoch pool in nanodollars and when it was read (2026-12-13, the pool gate).
    _pool_cache: tuple[int, int] | None = None
    # The new-miner ramp (2026-12-16, registry/ramp.py); off unless FUGAL_GATEWAY_MINER_RAMP.
    ramp: Ramp = field(default_factory=Ramp)
    # The last good ramp inputs (answers per hotkey, collected per hotkey this epoch), kept
    # for a pass whose journal read fails.
    _ramp_inputs: tuple[dict[str, int], dict[str, int]] | None = None
    _ramp_view: dict[str, Any] = field(default_factory=dict)
    # Control's local record of the lock allowance (credits/lockstore.py): the day
    # records the grant job writes and the per-epoch records written here after each
    # published epoch. ``lock_day`` is the accessor the rest of the gateway uses.
    lock_store: LockStore | None = None
    _lock_view: dict[str, Any] = field(default_factory=lambda: {"last_error": None})
    # Whether the pool's two switches (lockers', buyers') are written: with a stake feature
    # on. The demand fee alone (FUGAL_GATEWAY_DEMAND_FEE) opens the lock records but leaves
    # the snapshot as it was (version 4, one gate), so it never changes miner supply.
    stake_switches: bool = True
    # Rule 2's demand measure (credits/demand.py ``DemandWriter``) when the demand fee is on:
    # computed after every finalizer tick from the lock records and written for serve.
    demand: Any = None

    # ---- jobs

    def jobs(self) -> list[PeriodicJob]:
        m = self.miners
        return [
            PeriodicJob(JOB_TERMS, m.registry_tick_s, self.reload_terms),
            PeriodicJob(JOB_APPROVED, m.registry_tick_s, self.reload_approved),
            PeriodicJob(JOB_CHAIN, m.registry_tick_s, self.refresh_chain),
            PeriodicJob(JOB_ATTEST, m.registry_tick_s, self.refresh_attestations),
            PeriodicJob(JOB_PROBE, m.registry_tick_s, self.probe),
            # An empty snapshot is a valid one, and the serving process wants a fresh
            # file as soon as this process is up. Writing it calls nothing.
            PeriodicJob(
                JOB_SNAPSHOT, float(m.snapshot_interval_s), self.write_snapshot, run_at_start=True
            ),
            PeriodicJob(JOB_FEEDBACK, m.feedback_interval_s, self.count_served),
            PeriodicJob(JOB_FINALIZER, m.finalizer_interval_s, self.finalize),
        ]

    def _terms_file_key(self) -> tuple[int, int] | None:
        try:
            s = os.stat(self.miners.terms_pointer)
        except OSError:
            return None
        return (s.st_mtime_ns, s.st_size)

    async def reload_terms(self) -> None:
        """Pick up terms set with ``fugal-gateway miners terms`` while this runs."""
        key = self._terms_file_key()
        if key == self._terms_key:
            return
        terms = load_terms(self.miners)  # raises: the old terms stay in force
        self._terms_key = key
        if terms != self.registry.terms:
            self.registry.terms = terms
            log.info("registry: current terms version is now %s", terms.version)

    def _reload_approved(self) -> bool:
        """Load the approved relay image list again if the file's content changed.
        Returns whether the list itself changed. Raises (``ConfigError``,
        ``AttestationConfigError``) on an unreadable or bad file: the old list stays."""
        reload = getattr(self.registry.verifier, "reload_approved", None)
        listed = self.miners.approved_path or self.miners.approved_seed_path
        if not callable(reload) or not listed:
            return False  # mock attestation has no image list
        entries, digest = approved_entries(self.miners)
        if digest == self._approved_digest or (not entries and self.miners.approved_pubkey):
            # (signed mode with nothing pushed yet: no list to load; a plain empty file is
            # refused by the verifier below and the old list stays)
            return False
        changed = bool(reload(entries))
        self._approved_digest = digest
        if changed:
            log.warning("registry: the approved relay image list changed; re-checking workers")
        return changed

    async def reload_approved(self) -> None:
        """The ``registry-approved`` job. A changed list is applied at once: workers on a
        revoked image are suspended and a snapshot without them is written now."""
        if self._reload_approved():
            revoked = self.registry.revoke_unapproved()
            log.warning("registry: %d worker(s) suspended for a revoked relay image", len(revoked))
            await self.write_snapshot()

    async def refresh_chain(self) -> None:
        async with self._relay_lock:
            await self.registry.refresh_chain(self.registry.now())

    async def refresh_attestations(self) -> None:
        async with self._relay_lock:
            await self.registry.refresh_attestations(self.registry.now())

    async def probe(self) -> None:
        async with self._relay_lock:
            await self.registry.probe(self.registry.now())

    async def write_snapshot(self) -> None:
        try:
            self._reload_approved()
        except Exception as e:  # noqa: BLE001 - the old list stays; the job reports it
            log.error("registry: approved relay list not reloaded (%s)", type(e).__name__)
        now = self.registry.now()
        for inc in self.store.activate_due_offers(now):
            log.info(
                "registry: price increase active for %s %s via %s; %d workers' counters reset",
                inc.hotkey,
                inc.model,
                inc.provider,
                len(inc.workers_reset),
            )
        # The head's epoch is READ first (the pool gate counts the promo bonus of the open
        # rows by it) and RECORDED as written where it always was, once the snapshot that
        # names it is built: an early record could let the stamp gate close an epoch that
        # no snapshot had yet moved on from.
        epoch = await asyncio.to_thread(self.head_epoch)
        pool = await asyncio.to_thread(self.pool_state, now, epoch)
        doc = self.registry.build_snapshot(now, pool=pool)
        if self.ramp.enabled:
            doc = await asyncio.to_thread(self._apply_ramp, doc)
        if epoch is not None:
            self.epoch_first_written_ms.setdefault(epoch, now * 1000)
            doc = {**doc, "epoch_index": epoch}
        if supply_switch.is_off(self.miners.supply_off_path):
            # The operator's kill switch (registry/supply_switch.py): a snapshot with no
            # worker, so even a serving process that does not read the switch serves none.
            doc = {**doc, "workers": []}
        await asyncio.to_thread(write_snapshot, self.miners.snapshot_path, doc)
        self._snapshot_view = {
            "written_at": now,
            "workers": len(doc["workers"]),
            "routes": sum(len(w["routes"]) for w in doc["workers"]),
            "pool": pool,
            "supply": supply_switch.state(self.miners.supply_off_path)["supply"],
        }

    def _apply_ramp(self, doc: dict[str, Any]) -> dict[str, Any]:
        """Each worker's ``ramp`` (registry/ramp.py): its hotkey's successful answers over
        the journal's history and the buyer dollars collected on its answers since the last
        epoch closed. A failed read keeps the last good inputs; with none, every hotkey is
        taken as new (tier 0), never as proven."""
        from fugal_gateway.registry.ramp import collected_by_hotkey

        journal = self.finalizer._journal
        try:
            answers = journal.miner_answers_by_hotkey((*_NOT_SERVED, POLICY_NOTHING_USED))
            collected = collected_by_hotkey(journal.unassigned_miner_rows())
            self._ramp_inputs = (answers, collected)
        except Exception as e:  # noqa: BLE001 - the ramp fails toward the smaller share
            log.error("ramp: the journal could not be read (%s)", type(e).__name__)
            answers, collected = self._ramp_inputs or ({}, {})
        out, by_hotkey = self.ramp.apply(doc, answers, collected)
        self.registry.ramp_by_hotkey = by_hotkey
        self._ramp_view = self.ramp.view(by_hotkey)
        return out

    def billing_epoch(self, now: int) -> int | None:
        """The epoch of the finalized head: what the serving process stamps on each relay
        call (receipts version 2, ``x-fugal-epoch``) until the next snapshot. Also records
        when each epoch was first written (``epoch_first_written_ms``): a call opened
        before epoch E+1 was first written may carry E, so the finalizer waits for those
        calls to finish before it closes E (``FinalizerConfig.stamp_gate``)."""
        epoch = self.head_epoch()
        if epoch is not None:
            self.epoch_first_written_ms.setdefault(epoch, now * 1000)
        return epoch

    def head_epoch(self) -> int | None:
        """The epoch of the finalized head, read only (nothing is recorded); None, logged,
        when the chain cannot say."""
        try:
            head = self.chain.finalized_head()
            return self.finalizer._clock.epoch_index_for_block(head.block)
        except Exception as e:  # noqa: BLE001 - no epoch this time; receipts say why
            log.error("registry: the billing epoch could not be read (%s)", type(e).__name__)
            return None

    def pool_state(self, now: int, epoch: int | None = None) -> dict[str, Any]:
        """How full this epoch's miner pool is (2026-12-13, owner plan M6), and the two
        switches of the lockers' set-aside (tokenomics v8, rule 3, 2026-12-19).

        ``epoch`` is the epoch of the finalized head (``head_epoch``). When the ledger of
        that epoch, or of the one before it (whose rows are still here until the finalizer
        closes it), carries a promo bonus (``finalizer.promo``), each qualifying row is
        counted with it, as the finalizer will pay it, so the gate still closes before the
        pool is passed. The bonus is never on a lock-allowance request, so it is all in
        the buyers' part: it can close the buyers' switch sooner and never touches the
        lockers' reserve. With the epoch unknown (None) a configured bonus is counted.

        ``open`` / ``fill_bp`` (unchanged): the earnings miners have collected since the
        last epoch closed (``unassigned_miner_rows``, each as the finalizer will count it)
        over the pool the chain gives at the finalized head (re-read every
        ``POOL_REFRESH_S``; the earnings every call, i.e. every snapshot, 30 s). At
        ``POOL_CLOSE_BP`` the snapshot closes miner supply until the next epoch, so no miner
        is quietly paid below its price by a pool that every miner's earnings are scaled
        down to fit.

        With a stake feature on (the lock records are open), also, for the OPEN epoch,
        from the same rows split by who paid (``journal.payer_split_row``: lockers =
        the part a lock allowance paid, buyers = the rest) and the lockers' reserve of the
        pool under TODAY's day record (``DayRecord.reserve``; 0 when today has no usable
        record):

            lockers_open = lockers + buyers           < 95% of pool   (== ``open``)
            buyers_open  = buyers + max(reserve, lockers) < 95% of pool

        so buyers can never take the part of the pool the lockers may still claim, and
        lockers can always reach it. Failure (the chain, the journal or the lock records
        unreadable): ``open`` and ``lockers_open`` fail OPEN, as the one gate always did
        (earnings past the pool are then scaled as before); ``buyers_open`` fails CLOSED
        (buyers go to Fugal's own routes, which is harmless; buyers entering the lockers'
        reserve is not). With no stake feature on the switches are left out (the snapshot
        stays version 4): both are then ``open`` (lockers 0, reserve 0)."""
        from fugal_gateway.contracts.money import pico_to_nano_earning
        from fugal_gateway.finalizer.artifact import (
            MECHID,
            pool_alpha_rao,
            pool_ndollars,
        )
        from fugal_gateway.ledger.journal import payer_split_row

        switches = getattr(self, "lock_store", None) is not None and getattr(
            self, "stake_switches", True
        )
        try:
            if self._pool_cache is None or now - self._pool_cache[1] >= POOL_REFRESH_S:
                head = self.chain.finalized_head()
                inputs = self.chain.pool_inputs(self.miners.netuid, MECHID, head.block)
                alpha = pool_alpha_rao(
                    inputs.emission_alpha_rao, inputs.miner_share_ppb, inputs.mech_split_u16
                )
                self._pool_cache = (
                    pool_ndollars(alpha, inputs.alpha_price_tao_ppb, inputs.tao_usd_micro),
                    now,
                )
            pool_nd = self._pool_cache[0]
            # One read; each row's effective earning (what the finalizer pays, rounded down
            # to a nanodollar as before) split into its lockers' part and the rest, each
            # part rounded down to a nanodollar: lockers + buyers == earned exactly.
            earned = lockers = 0
            bonus_bp = self.finalizer.config.bonus.bp_for_open_rows(epoch)
            for r in self.finalizer._journal.unassigned_miner_rows():
                lock_pico, effective_pico = payer_split_row(r)
                eff_nd = pico_to_nano_earning(
                    effective_pico + bonus_pico(r, effective_pico, bonus_bp)
                )
                earned += eff_nd
                lockers += min(eff_nd, pico_to_nano_earning(lock_pico))
            reserve = self._todays_reserve(pool_nd, now) if switches else 0
        except Exception as e:  # noqa: BLE001 - an unreadable pool never stops the snapshot
            log.error(
                "pool gate: the pool or the earnings could not be read (%s)", type(e).__name__
            )
            out: dict[str, Any] = {"open": True, "fill_bp": None}
            if switches:
                out.update(lockers_open=True, buyers_open=False)
            return out
        if pool_nd <= 0:
            out = {"open": False, "fill_bp": None}
            if switches:
                out.update(lockers_open=False, buyers_open=False)
            return out
        fill = earned * 10_000 // pool_nd
        out = {"open": fill < POOL_CLOSE_BP, "fill_bp": fill}
        if switches:
            buyers = earned - lockers
            out.update(lockers_open=pool_switch_open(lockers + buyers, pool_nd))
            out.update(buyers_open=pool_switch_open(buyers + max(reserve, lockers), pool_nd))
            out.update(lockers_nd=lockers, buyers_nd=buyers, reserve_nd=reserve)
        return out

    def _todays_reserve(self, pool_nd: int, now: int) -> int:
        """The lockers' reserve of ``pool_nd`` under the day record of the UTC day ``now``
        falls in (the grant job's clock): 0 when that day has no usable record (not taken
        yet, or found not grantable: its lockers have no allowance). Raises when the lock
        records cannot be read (the caller then closes the buyers' switch)."""
        from datetime import UTC, datetime

        store = self.lock_store
        if store is None:
            return 0
        day = datetime.fromtimestamp(now, UTC).date()
        record = store.usable_day(day)
        return 0 if record is None else record.reserve(pool_nd)

    async def count_served(self) -> None:
        await asyncio.to_thread(self.feedback.run_once)

    async def finalize(self) -> None:
        result = await asyncio.to_thread(self._tick)
        actions = {o.action for o in result.outcomes}
        if A_CONFLICT in actions:
            raise FinalizerConflict
        if A_DROPPED in actions:
            raise FinalizerDroppedEarnings
        if A_RETRY in actions or (result.error is not None and result.error != "busy"):
            raise FinalizerRetrying

    def _tick(self) -> JobResult:
        result = self.finalizer.tick()
        # Read in the finalizer's own thread, right after it ran: nothing else writes
        # the state, so /health never walks it while it changes.
        self._finalizer_view = self._summarise(result)
        self.record_lock_epochs()
        if self.demand is not None:
            self.demand.tick()  # never raises; its failure is in /health (demand_fee)
        return result

    def demand_now(self) -> tuple[int | None, int | None]:
        """The open epoch's index and the buyers' room of its pool (credits/demand.py:
        ``usable - reserve`` of the pool the pool gate last read, under TODAY's day record),
        each None when it cannot be read now (the demand measure then falls back to the
        newest epoch record). Never raises."""
        from fugal_gateway.credits.demand import room_ndollars

        now = self.registry.now()
        epoch: int | None = None
        try:
            head = self.chain.finalized_head()
            epoch = self.finalizer._clock.epoch_index_for_block(head.block)
        except Exception as e:  # noqa: BLE001 - the newest record's index + 1 instead
            log.error("demand fee: the open epoch could not be read (%s)", type(e).__name__)
        room: int | None = None
        cache = self._pool_cache
        if cache is not None and cache[0] > 0:
            try:
                room = room_ndollars(cache[0], self._todays_reserve(cache[0], now))
            except Exception as e:  # noqa: BLE001 - the newest record's room instead
                log.error("demand fee: today's reserve could not be read (%s)", type(e).__name__)
        return epoch, room

    # ---- the lock allowance's records

    def lock_day(self, day: date | None = None) -> DayRecord | None:
        """The lock allowance's day record (credits/grants.py ``DayRecord``): the given
        UTC day's, or with None the newest. It carries the day's L (``l_numerator`` /
        ``l_denominator``), ``pool_day_rao`` / ``pool_day_micro`` and ``reserve(pool)``.
        None when there is none: no stake feature on (no store), not yet taken, or the day
        was found not grantable (its L is never served)."""
        store = self.lock_store
        if store is None:
            return None
        try:
            return store.usable_day(day) if day is not None else store.latest_day()
        except Exception as e:  # noqa: BLE001 - "no record" rather than a failure
            log.error("lock records: the day record could not be read (%s)", type(e).__name__)
            return None

    def record_lock_epochs(self, recent: int = ATTENTION_WINDOW_EPOCHS) -> int:
        """Write the per-epoch lock record (credits/lockstore.py ``EpochRecord``) of every
        recently PUBLISHED epoch that has none: the pool the finalizer used (its summary's
        ``pool_ndollars``), the L of the epoch's own UTC day (none: unknown, reserve 0),
        the lockers' reserve of that pool, and the journal's payer split of the epoch's
        settled miner earnings. Idempotent (the first record of an epoch stands). NEVER
        raises: it runs after the finalizer's tick, whose result stands whatever happens
        here; a failure is logged, shown in ``/health`` (``lock_records.last_error``) and
        retried on the next tick. Returns how many were written."""
        store = self.lock_store
        split = getattr(self.finalizer._journal, "payer_split", None)
        if store is None or not callable(split):
            return 0
        written = 0
        try:
            for rec in self.finalizer_state.records()[-recent:]:
                if rec.status != PUBLISHED or store.epoch(rec.epoch_index) is not None:
                    continue
                files = self.finalizer.artifact_files(rec.epoch_index)
                if files is None:
                    continue
                summary = check_artifact(files)
                end_block = self.finalizer._clock.boundary_block(rec.epoch_index + 1) - 1
                store.put_epoch(
                    epoch_record(
                        epoch_index=rec.epoch_index,
                        end_block=end_block,
                        pool_ndollars=summary["pool_ndollars"],
                        day=store.day_for_epoch_end(end_block),
                        split=split(rec.epoch_index),
                    )
                )
                written += 1
            self._lock_view = {"last_error": None}
        except Exception as e:  # noqa: BLE001 - a record never touches the finalizer
            log.error(
                "lock records: epoch records not written (%s); next tick tries again",
                type(e).__name__,
            )
            self._lock_view = {"last_error": type(e).__name__}
        return written

    def _summarise(self, result: JobResult | None) -> dict[str, Any]:
        records = self.finalizer_state.records()
        newest = records[-1].epoch_index if records else None
        recent = [
            r
            for r in records
            if newest is not None and r.epoch_index > newest - ATTENTION_WINDOW_EPOCHS
        ]
        published = [r.epoch_index for r in records if r.status == PUBLISHED]
        view: dict[str, Any] = {
            "epochs_recorded": len(records),
            "last_closed": max(
                (r.epoch_index for r in records if r.status != CLOSING), default=None
            ),
            "last_published": max(published, default=None),
            "open": [r.epoch_id for r in records if r.status in (CLOSING, CLOSED, BUILT)],
            "late_waiting": [r.epoch_id for r in self.finalizer_state.pending_carry()],
            "conflict": [r.epoch_id for r in recent if r.status == CONFLICT],
            "dropped": [r.epoch_id for r in recent if r.status == DROPPED],
        }
        # The promo bonus in force (finalizer/promo.py): null when none is set, so an
        # operator with no shell can see what the ledgers of which epochs carry.
        bonus = self.finalizer.config.bonus
        view["promo_bonus"] = (
            {"bp": bonus.bp, "first_epoch": bonus.first_epoch, "last_epoch": bonus.last_epoch}
            if bonus.bp
            else None
        )
        # The standing bonus (no end; outside the promo run only): null when none is set.
        view["standing_bonus"] = (
            {"bp": bonus.standing_bp, "first_epoch": bonus.standing_first_epoch}
            if bonus.standing_bp
            else None
        )
        if result is not None:
            view["last_tick"] = {
                "ok": result.ok,
                "head_block": result.head_block,
                "error": result.error,
                "actions": [[o.epoch_id or o.epoch_index, o.action] for o in result.outcomes],
            }
        return view

    # ---- health

    def health(self) -> dict[str, Any]:
        """The miner blocks of the control ``/health``. Counts, ids, block numbers and
        public keys only."""
        now = self.registry.now()
        miners = {m.hotkey: m for m in self.store.miners()}
        states: Counter[str] = Counter()
        for w in self.store.workers():
            m = miners.get(w.hotkey)
            if m is not None:
                states[self.registry.worker_state(w, m, now)[0]] += 1
        snapshot = dict(self._snapshot_view)
        if snapshot:
            snapshot["age_s"] = now - snapshot["written_at"]
        return {
            "registry": {
                "netuid": self.miners.netuid,
                "attestation": self.miners.attestation,
                "terms_version": self.registry.terms.version,
                "catalog_version": self.catalog.version,
                "catalog_sha256": self.catalog.sha256,
                "miners": len(miners),
                "invited": sum(1 for m in miners.values() if m.invited),
                # Open entry (2026-12-16): "open" or "invite"; how many hotkeys are denied.
                "entry": "open" if self.registry.config.open_entry else "invite",
                "denied": len(self.registry.config.denied_hotkeys),
                "workers": {s: states.get(s, 0) for s in ("active", "pending", "suspended")},
                "snapshot": snapshot or None,
            },
            "feedback": self.feedback.view(),
            "ramp": self._ramp_view or self.ramp.view({}),
            "finalizer": {
                "key_id": self.signer.key_id,
                "public_key": self.signer.public_key_hex,
                "blocks_per_epoch": self.blocks_per_epoch,
                **self._finalizer_view,
            },
            "chain": {
                "reader": self.miners.chain,
                "network": self.miners.chain_network,
                "genesis": self.genesis,
                "reconnects": getattr(self.chain, "reconnects", 0),
                # Only with a fallback node (chain/fallback.py): what it answered.
                **({"fallback": self.chain.status()} if hasattr(self.chain, "status") else {}),
            },
            # Only with a stake feature on (the lock records' store is open).
            **({"lock_records": dict(self._lock_view)} if self.lock_store is not None else {}),
            # Only with the demand fee on.
            **({"demand_fee": self.demand.view()} if self.demand is not None else {}),
        }

    def needs_attention(self) -> bool:
        v = self._finalizer_view
        return bool(v.get("conflict") or v.get("dropped") or v.get("late_waiting"))

    def close(self) -> None:
        self.store.close()
        if self.lock_store is not None:
            try:
                self.lock_store.close()
            except Exception as e:  # noqa: BLE001 - closing the rest must not depend on it
                log.error("lock records: close failed (%s)", type(e).__name__)


def jobs_view(runner: JobRunner) -> dict[str, dict[str, Any]]:
    """Every job's schedule, last run and last error, for the control ``/health``."""
    now = runner.clock()
    out: dict[str, dict[str, Any]] = {}
    for job in runner.jobs:
        s = runner.state[job.name]
        out[job.name] = {
            "interval_s": job.interval_s,
            "runs": s.runs,
            "failures": s.failures,
            "last_error": s.last_error,
            "last_run_at": None if s.last_run_at is None else int(s.last_run_at),
            "last_run_age_s": None if s.last_run_at is None else int(now - s.last_run_at),
            "last_duration_ms": None
            if s.last_duration_s is None
            else int(s.last_duration_s * 1000),
        }
    return out


def control_app(
    control: MinerControl | None,
    runner: JobRunner,
    reconciler: Any,
    *,
    extra: Callable[[], Mapping[str, Any]] | None = None,
) -> Starlette:
    """The control process's HTTP surface: ``GET /health`` always, and the registry API
    (signed writes by miners, public reads) when miner supply is on (``control`` is the
    miner side; None when it is off). There is no admin route: invites, terms and
    suspensions are ``fugal-gateway miners`` subcommands on the box.

    ``/health`` lists every job in the runner, whichever package registered it: the
    reconciler, the miner jobs, the credit jobs. ``extra`` returns further blocks for it
    (the credit features' ``credits`` block); a key is present only while its feature is
    on, so the answer with a feature off is the answer from before it existed."""

    async def health(request: Request) -> Response:
        status = "ok"
        jobs = jobs_view(runner)
        if any(j["last_error"] for j in jobs.values()):
            status = "degraded"
        try:
            journal = await reconciler.health()
        except Exception as e:
            log.error("control health: journal unavailable (%s)", type(e).__name__)
            journal, status = None, "degraded"
        blocks: dict[str, Any] = {}
        if control is not None:
            try:
                blocks.update(control.health())
            except Exception as e:
                log.error("control health: registry unavailable (%s)", type(e).__name__)
                status = "degraded"
            if control.needs_attention():
                status = "degraded"
        if extra is not None:
            try:
                blocks.update(extra())
            except Exception as e:
                log.error("control health: a feature block is unavailable (%s)", type(e).__name__)
                status = "degraded"
        return json_response(200, {"status": status, "jobs": jobs, "journal": journal, **blocks})

    async def http_error(request: Request, exc: Exception) -> Response:
        code = exc.status_code if isinstance(exc, HTTPException) else 500
        message = {404: "not found", 405: "method not allowed"}.get(code, "internal error")
        return json_response(code, {"error": {"message": message, "type": "invalid_request_error"}})

    routes = [Route("/health", health, methods=["GET"])]
    if control is not None:
        routes = [*registry_routes(control.registry), *routes]
    return Starlette(routes=routes, exception_handlers={HTTPException: http_error})


def build_miner_control(
    miners: MinerConfig,
    env: Mapping[str, str],
    *,
    journal: Any,
    catalog: Catalog,
    seams: Seams | None = None,
) -> MinerControl:
    """Assemble the miner side of the control process. Opens the registry database and
    the finalizer's state directory, reads the chain's genesis and the signing key file,
    and (for real attestation) imports the subnet package. Sends nothing to a relay and
    publishes nothing: that starts with the jobs."""
    seams = seams or Seams()
    epoch_clock = seams.epoch_clock or subnet_epoch_clock(miners)
    bpe = blocks_per_epoch_of(epoch_clock)
    if miners.finalizer_cutoff_blocks >= bpe:
        raise ConfigError(
            f"FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS is {miners.finalizer_cutoff_blocks} but an "
            f"epoch is {bpe} blocks: that leaves no time to publish an epoch's ledger"
        )
    if seams.chain is not None:
        chain: ChainReader = GuardedChainReader(lambda: seams.chain)  # type: ignore[arg-type,return-value]
    elif miners.chain == CHAIN_FAKE:
        raise ConfigError(
            "FUGAL_GATEWAY_CHAIN=fake is for tests, which pass their fake reader in: the "
            "command line cannot run it. Use substrate (the default) and point "
            "FUGAL_GATEWAY_CHAIN_NETWORK at the chain, a local one for a rehearsal"
        )
    else:
        chain = connect_chain(miners, bpe)
    verifier = build_verifier(miners, chain)
    if miners.terms_version:
        # Measured settings (the sealed TD): make that version current. Setting the same
        # version and text again changes nothing a miner signed.
        set_terms(miners, miners.terms_version, miners.terms_file, url=miners.terms_url)
    terms = load_terms(miners)
    plan = load_probe_plan(miners.upstreams_path)
    signer = build_signer(miners)
    publisher = seams.publisher or build_publisher(miners, env)

    try:
        store = RegistryStore(miners.registry_db)
    except (StoreError, sqlite3.Error, OSError) as e:
        raise ConfigError(
            f"the registry database {miners.registry_db} cannot be opened ({type(e).__name__})"
        ) from None
    # The lock allowance's local records (credits/lockstore.py): opened, and the file
    # made, only with a stake feature on, so miner supply alone has no new file and no new
    # way to fail at start.
    credits = CreditsConfig.from_env(env)
    lock_store: LockStore | None = None
    stake_switches = credits.stake.enabled or credits.grants.enabled
    # The demand fee (rule 2) reads the per-epoch records too, so it opens the store as well
    # (with the lock off there are no day records: every reserve is 0).
    if stake_switches or credits.demand.enabled:
        try:
            lock_store = LockStore(miners.lock_records_path)
        except (sqlite3.Error, OSError) as e:
            store.close()
            raise ConfigError(
                f"the lock records {miners.lock_records_path} cannot be opened ({type(e).__name__})"
            ) from None
    epoch_firsts: dict[int, int] = {}
    try:
        registry = Registry(
            store=store,
            chain=chain,
            verifier=verifier,
            terms=terms,
            catalog=catalog,
            http=seams.relay_http,
            config=RegistryConfig(
                netuid=miners.netuid,
                attest_interval_s=miners.attest_interval_s,
                attest_max_age_s=miners.attest_max_age_s,
                allow_private_endpoints=miners.allow_private,
                snapshot_path=miners.snapshot_path,
                min_relay_version=miners.min_relay_version,
                snapshot_interval_s=miners.snapshot_interval_s,
                tick_s=miners.registry_tick_s,
                client_address_header=miners.client_address_header or None,
                open_entry=miners.open_entry,
                denied_hotkeys=load_deny_list(miners.deny_path),
            ),
            offer_policy=OfferPolicy(
                increase_delay_s=miners.offer_increase_delay_s,
                upstream_models=load_model_ids(miners.model_ids_path),
                refused_providers=frozenset(miners.refused_providers),
                accepted_providers=frozenset(miners.accepted_providers),
            ),
            probe_config=ProbeConfig(
                health_interval_s=miners.probe_health_s,
                capability_interval_s=miners.probe_capability_s,
                proving_interval_s=miners.probe_proving_s,
            ),
            probe_plan=plan,
            clock=seams.clock,
            resolver=seams.resolver,
            # The price refresh's state file (same setting the refresh job writes to):
            # read only, to keep a model its supplier no longer lists out of the
            # provider check (registry/api.py ``_probe_model``).
            prices_path=(env.get("FUGAL_GATEWAY_PRICES") or "").strip(),
        )
        registry.verifier_ready()
        feedback = ServedFeedback(journal, store, miners.feedback_path)
        state = FinalizerState(miners.finalizer_state_dir)
        finalizer = EpochFinalizer(
            FinalizerConfig(
                netuid=miners.netuid,
                cutoff_margin_blocks=miners.finalizer_cutoff_blocks,
                first_epoch=miners.finalizer_first_epoch,
                bonus=parse_bonus(miners.promo_bonus, miners.standing_bonus),
            ),
            journal=FeedbackJournal(journal, feedback),
            chain=chain,
            clock=epoch_clock,
            signer=signer,
            publisher=publisher,
            state=state,
        )
        if miners.receipts != "off":
            finalizer.stamp_gate = _stamp_gate(journal, epoch_firsts)
        if miners.receipts == "required":
            # The receipt bundle and the outage window (RECEIPT-SPEC sections 2, 3.2).
            finalizer.receipts_bundle = True
            finalizer.relays_for = store.relay_attestations
    except (AttestationConfigError, StateError, ValueError) as e:
        store.close()
        if lock_store is not None:
            lock_store.close()
        if isinstance(e, ConfigError):
            raise
        raise ConfigError(f"miner control: {e}") from None
    except BaseException:
        store.close()
        if lock_store is not None:
            lock_store.close()
        raise
    control = MinerControl(
        miners=miners,
        catalog=catalog,
        store=store,
        registry=registry,
        chain=chain,
        genesis=chain.genesis_hash(),
        signer=signer,
        finalizer=finalizer,
        finalizer_state=state,
        feedback=feedback,
        blocks_per_epoch=bpe,
        epoch_first_written_ms=epoch_firsts,
        ramp=Ramp.from_settings(miners.ramp, miners.ramp_tiers),
        lock_store=lock_store,
        stake_switches=stake_switches,
    )
    if credits.demand.enabled and lock_store is not None:
        from fugal_gateway.credits.demand import DemandWriter, demand_path

        store_ = lock_store
        control.demand = DemandWriter(
            records=lambda n: store_.epochs(last=n),
            current=control.demand_now,
            path=demand_path(miners.state_dir),
            window_epochs=credits.demand.window_epochs,
        )
    control._terms_key = control._terms_file_key()
    control._finalizer_view = control._summarise(None)
    return control


# --------------------------------------------------------------------------- the listener


class ControlListener:
    """The control process's own socket, in its event loop: ``/health`` always, and the
    registry API when miner supply is on.

    Behind the buyer listener's Host rule (``wire.middleware.browser_defences``): on a
    loopback bind the Host header must name loopback or one of ``allow_hosts``
    (``FUGAL_GATEWAY_ALLOW_HOSTS``), so a web page cannot reach ``/health`` through a
    name that resolves to 127.0.0.1. A reverse proxy that passes the public Host through
    needs that host listed. No CORS origin is allowed here.

    The socket is bound here, so a port that is taken is a ``ConfigError`` with a
    sentence. When the server ends by itself (it takes SIGINT and SIGTERM while it
    runs), ``stop`` is set, which ends the control process's jobs too.
    """

    def __init__(
        self,
        app: Any,
        host: str,
        port: int,
        *,
        allow_hosts: Sequence[str] = (),
        what: str = "the registry API",
    ) -> None:
        self.app = guard_hosts(app, host, allow_hosts)
        self.host, self.port, self.what = host, port, what
        self._server: Any = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def _bind(self) -> socket.socket:
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
        except OSError as e:
            sock.close()
            raise ConfigError(
                f"cannot bind {self.what} to {self.host}:{self.port} ({type(e).__name__})"
            ) from None
        self.port = sock.getsockname()[1]
        return sock

    async def start(self, stop: asyncio.Event) -> None:
        import uvicorn

        sock = self._bind()
        config = uvicorn.Config(self.app, log_level="warning", access_log=False, lifespan="off")
        self._server = uvicorn.Server(config)

        async def serve() -> None:
            try:
                await self._server.serve(sockets=[sock])
            finally:
                if not self._stopping:
                    log.warning("control listener ended; stopping the control process")
                stop.set()

        self._task = asyncio.create_task(serve(), name="control-listener")
        while not self._server.started and not self._task.done():
            await asyncio.sleep(0.01)
        if self._task.done():
            failed = None if self._task.cancelled() else self._task.exception()
            raise ConfigError(
                f"{self.what} listener stopped while starting"
                + (f" ({type(failed).__name__})" if failed is not None else "")
            )
        log.info("%s listening on %s:%d", self.what, self.host, self.port)

    async def stop(self) -> None:
        self._stopping = True
        if self._server is not None:
            self._server.should_exit = True
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def guard_hosts(app: Any, host: str, allow_hosts: Sequence[str] = ()) -> Any:
    """``app`` behind the buyer listener's Host check, for a listener bound to ``host``."""
    return browser_defences(app, allow_hosts=allow_hosts, loopback_bind=host in LOOPBACK)


RegistryListener = ControlListener  # the name from when only miner supply had a listener
