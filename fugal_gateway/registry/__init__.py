"""The miner registry: which relays exist, whether each is genuine and healthy, and what
each offers at what price. See docs/CONTRACTS.md section 7.

It runs in the control process (``Registry``, ``registry_routes``) and publishes a
snapshot the serving process reads (``load_snapshot``, ``PinnedTransport``).
"""

from .api import (
    Registry,
    RegistryConfig,
    RegistryError,
    normalize_endpoint,
    registry_routes,
)
from .attest import (
    AttestationConfigError,
    AttestationResult,
    AttestationSubject,
    AttestationVerifier,
    MockAttestationVerifier,
    PinnedRelayHttp,
    PinnedTransport,
    RelayHttp,
    SpkiMismatch,
    TdxAttestationVerifier,
    check_spki,
    is_pin_mismatch,
    spki_sha256,
)
from .offers import OfferPolicy, OfferReason, OfferStatus, evaluate
from .probes import ProbeConfig, ProbePlan, Prober
from .snapshot import (
    RegistrySnapshot,
    SnapshotError,
    SnapshotMalformed,
    SnapshotMissing,
    SnapshotRoute,
    SnapshotStale,
    SnapshotWorker,
    load_snapshot,
    write_snapshot,
)
from .store import NodeSecret, RegistryStore
from .terms import Terms

__all__ = [
    "AttestationConfigError",
    "AttestationResult",
    "AttestationSubject",
    "AttestationVerifier",
    "MockAttestationVerifier",
    "NodeSecret",
    "OfferPolicy",
    "OfferReason",
    "OfferStatus",
    "PinnedRelayHttp",
    "PinnedTransport",
    "ProbeConfig",
    "ProbePlan",
    "Prober",
    "Registry",
    "RegistryConfig",
    "RegistryError",
    "RegistrySnapshot",
    "RegistryStore",
    "RelayHttp",
    "SnapshotError",
    "SnapshotMalformed",
    "SnapshotMissing",
    "SnapshotRoute",
    "SnapshotStale",
    "SnapshotWorker",
    "SpkiMismatch",
    "TdxAttestationVerifier",
    "Terms",
    "check_spki",
    "evaluate",
    "is_pin_mismatch",
    "load_snapshot",
    "normalize_endpoint",
    "registry_routes",
    "spki_sha256",
    "write_snapshot",
]
