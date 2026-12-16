"""The epoch finalizer: turns the request journal into the signed per-epoch artifact that
validators compute miner weights from (docs/CONTRACTS.md, section 8).

It runs in the gateway's control process. ``job.EpochFinalizer.tick`` is the entry point;
``artifact`` holds the byte-level rules, ``epoch`` the closing rule and durable state,
``publish`` the stores, ``sign`` the manifest key and ``clock`` the epoch identity.
"""

from .artifact import (
    FINALIZER_VERSION,
    UPLOAD_ORDER,
    ArtifactError,
    EpochArtifact,
    build_artifact,
    check_artifact,
)
from .clock import EpochClock, FakeEpochClock, SubnetEpochClock
from .epoch import EpochRecord, FinalizerState, StateError, close_epoch
from .job import EpochFinalizer, EpochOutcome, FinalizerConfig, JobResult
from .publish import (
    ImmutableArtifactError,
    LocalDirPublisher,
    Publisher,
    PublishError,
    S3Publisher,
    publish_epoch,
)
from .sign import ArtifactSigner, SigningKeyError, key_id_for, verify_b64

__all__ = [
    "FINALIZER_VERSION",
    "UPLOAD_ORDER",
    "ArtifactError",
    "ArtifactSigner",
    "EpochArtifact",
    "EpochClock",
    "EpochFinalizer",
    "EpochOutcome",
    "EpochRecord",
    "FakeEpochClock",
    "FinalizerConfig",
    "FinalizerState",
    "ImmutableArtifactError",
    "JobResult",
    "LocalDirPublisher",
    "PublishError",
    "Publisher",
    "S3Publisher",
    "SigningKeyError",
    "StateError",
    "SubnetEpochClock",
    "build_artifact",
    "check_artifact",
    "close_epoch",
    "key_id_for",
    "publish_epoch",
    "verify_b64",
]
