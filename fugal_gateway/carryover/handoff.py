"""The hand-off itself: fence, export, import, fresh start, ledger seed, reclaim.

Design and the operator's steps: docs/SEALED_STATE_CARRYOVER.md. This runs in the attest
container (the only process that is up in every state), behind the operator token on the
provisioning port. The routes are in ``routes.py``; this module holds the rules.

The rules that keep the guarantees:

- **Sealed both ways.** The source exports only to a key bound in a quote that passes the
  relay-grade checks (DCAP, not debug, the TPM half, the event log replayed to RTMR3) AND
  names a base and compose hash on the signed peers list. The target imports only an
  envelope whose source quote passes the same checks against the same list, over the
  ephemeral key that seals the archive. Plain state never leaves a TD; the operator moves
  ciphertext.
- **One owner at a time.** The source must be fenced and both writers parked before it
  packs; after packing it is ``handed_off`` and its writers never start again. The target's
  writers wait until the import is placed. So one journal moves whole and exactly one TD
  closes and publishes each epoch: the finalizer's records, built artifacts and published
  ledger travel with the journal, and the target continues where the source stopped.
- **Exactly once.** Unsettled rows move as rows; the target's reconciler settles them as a
  restarted process would (billing is idempotent on the request id). The source never
  settles again.
- **Rollback.** The hand-back is the same protocol the other way (the peers list names both
  composes). ``reclaim`` lets a handed-off TD take its own state back without an import;
  it is only safe while the successor has not served (before the IP moved) and is then
  deleted.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from . import archive, channel, gate, peers

MAX_ARCHIVE_BYTES = 16 << 30
_MAX_PENDING = 8


class CarryoverError(RuntimeError):
    """Refused. ``status`` is the HTTP status the route answers with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- peer checks


class PeerVerifier(Protocol):
    mock: bool

    def check(self, blob: bytes, expected: bytes, entries: Sequence[str]) -> str:
        """Verify another TD's attestation over ``expected`` against ``entries``. Returns
        ``<base>:<compose hash>``; raises ``CarryoverError`` otherwise."""


class TdxPeerVerifier:
    """The relay verifier's quote checks (registry/attest.py ``TdxAttestationVerifier``),
    with the peers list as the approved list. ``blocks``: stand-ins, tests only."""

    mock = False

    def __init__(self, *, pccs_url: str | None = None, blocks: Any = None) -> None:
        self.pccs_url = pccs_url
        self.blocks = blocks

    def check(self, blob: bytes, expected: bytes, entries: Sequence[str]) -> str:
        from fugal_gateway.registry.attest import AttestationConfigError, TdxAttestationVerifier

        v = TdxAttestationVerifier(list(entries), pccs_url=self.pccs_url, blocks=self.blocks)
        try:
            v.ensure_ready()
            result = v._verify_quote({"kind": "tdx", "quote": blob.hex()}, expected)
        except AttestationConfigError as e:
            raise CarryoverError(f"this TD cannot verify quotes: {e}", 500) from None
        if result.unverifiable:
            raise CarryoverError("Intel's collateral could not be fetched; try again", 503)
        if not result.ok:
            raise CarryoverError(f"the other TD's attestation is refused: {result.reason}", 403)
        return f"{result.measurement}:{result.compose_hash}"


class MockPeerVerifier:
    """Rehearsals only (a mock attest service): the binding is checked, nothing else."""

    mock = True

    def check(self, blob: bytes, expected: bytes, entries: Sequence[str]) -> str:
        from fugal_gateway.attest import sealed

        try:
            quote, _events = sealed.split_attestation(blob)
            got = sealed.quote_fields(quote)["report_data"]
        except sealed.AttestError:
            raise CarryoverError("the other TD's attestation does not parse", 403) from None
        if got != expected.hex():
            raise CarryoverError("the other TD's quote does not bind this exchange", 403)
        return "mock:mock"


# --------------------------------------------------------------------------- the service


class Carryover:
    """One per attest process. ``quote`` is this TD's quote source (``sealed.QuoteSource``);
    ``ledger_public_key`` returns the ledger key's public half from the pushed bundle."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        quote: Callable[[bytes], bytes],
        verifier: PeerVerifier,
        peers_pubkey: str,
        network: str,
        ledger_public_key: Callable[[], bytes | None] = lambda: None,
        writers: Sequence[str] = gate.WRITERS,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.root = Path(root)
        self.dir = gate.carry_dir(self.root)
        self.quote = quote
        self.verifier = verifier
        self.peers_pubkey = peers_pubkey
        self.network = network
        self.ledger_public_key = ledger_public_key
        self.writers = tuple(writers)
        self.now = now
        self._key = channel.new_private_key()
        self.public = channel.public_bytes(self._key)
        self._pending: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        gate.init_state(self.root)

    # ---------------------------------------------------------------- reading

    def _doc(self) -> dict[str, Any]:
        doc = gate.read_state(self.root)
        if doc is None:
            doc = gate.init_state(self.root)
        return doc

    def _peers(self) -> peers.Peers:
        try:
            raw = (self.dir / "peers.json").read_bytes()
        except FileNotFoundError:
            raise CarryoverError(
                "no signed peers list is installed (PUT /carryover/peers)"
            ) from None
        try:
            return peers.verify(raw, self.peers_pubkey, network=self.network, now=int(self.now()))
        except peers.PeersError as e:
            raise CarryoverError(f"the installed peers list: {e}") from None

    def status(self) -> dict[str, Any]:
        doc = self._doc()
        fenced_at = doc.get("fenced_at")
        out: dict[str, Any] = {
            "state": doc["state"],
            "since": doc["since"],
            "first_epoch": doc.get("first_epoch"),
            "source": doc.get("source"),
            "successor": doc.get("successor"),
            "history": doc.get("history", [])[-10:],
            "carryover_pubkey": self.public.hex(),
            "parked": gate.all_parked(self.root, int(fenced_at or 0), self.writers),
            "mock": self.verifier.mock,
        }
        try:
            out["peers"] = self._peers().view()
        except CarryoverError as e:
            out["peers"] = {"error": str(e)}
        return out

    # ---------------------------------------------------------------- both sides

    def install_peers(self, raw: bytes) -> dict[str, Any]:
        try:
            p = peers.verify(raw, self.peers_pubkey, network=self.network, now=int(self.now()))
        except peers.PeersError as e:
            raise CarryoverError(str(e), 400) from None
        gate._atomic_write(self.dir / "peers.json", raw)
        return p.view()

    # ---------------------------------------------------------------- the target

    def attest(self, nonce_hex: str) -> dict[str, Any]:
        """A quote binding this TD's carryover key, for the source to check."""
        state = self._doc()["state"]
        if state not in (gate.AWAITING, gate.IMPORTING, gate.HANDED_OFF):
            raise CarryoverError(f"this TD is {state}: it takes no state now")
        try:
            nonce = channel.parse_nonce(nonce_hex)
        except channel.ChannelError as e:
            raise CarryoverError(str(e), 400) from None
        blob = self.quote(channel.target_report_data(self.public, nonce))
        with self._lock:
            self._pending[nonce_hex] = None
            while len(self._pending) > _MAX_PENDING:
                self._pending.popitem(last=False)
        return {"attestation": blob.hex(), "pubkey": self.public.hex(), "nonce": nonce_hex}

    def import_file(self, sealed_path: Path) -> dict[str, Any]:
        with self._lock:
            return self._import(sealed_path)

    def _import(self, sealed_path: Path) -> dict[str, Any]:
        doc = self._doc()
        if doc["state"] not in (gate.AWAITING, gate.IMPORTING, gate.HANDED_OFF):
            raise CarryoverError(f"this TD is {doc['state']}: it takes no state now")
        if doc["state"] == gate.HANDED_OFF:
            parked = gate.all_parked(self.root, int(doc.get("fenced_at") or 0), self.writers)
            if not all(parked.values()):
                raise CarryoverError(f"the writers have not parked: {parked}")
        entries = self._peers().entries
        approved: dict[str, str] = {}

        def check(header: dict[str, Any]) -> None:
            nonce_hex = header["nonce"]
            if self._pending.pop(nonce_hex, "absent") is not None:
                raise CarryoverError("that nonce was not attested by this TD, or was used", 403)
            expected = channel.source_report_data(
                bytes.fromhex(header["epk"]), self.public, bytes.fromhex(nonce_hex)
            )
            approved["image"] = self.verifier.check(
                bytes.fromhex(header["source_attestation"]), expected, entries
            )

        plain = self.dir / "incoming.tar"
        try:
            with open(sealed_path, "rb") as src, open(plain, "wb") as dst:
                header = channel.open_stream(
                    src,
                    dst,
                    private_key=self._key,
                    check_header=check,
                    max_bytes=MAX_ARCHIVE_BYTES,
                )
        except channel.ChannelError as e:
            plain.unlink(missing_ok=True)
            raise CarryoverError(str(e), 400) from None
        except BaseException:
            plain.unlink(missing_ok=True)
            raise
        gate.write_state(self.root, gate.IMPORTING, note="placing an imported state")
        stage = self.dir / "stage-import"
        try:
            with open(plain, "rb") as f:
                manifest = archive.read_tar(f, stage)
        except archive.ArchiveError as e:
            gate.write_state(self.root, doc["state"], note=f"import refused: {e}")
            raise CarryoverError(str(e), 400) from None
        finally:
            plain.unlink(missing_ok=True)
        aside = self.dir / f"superseded-{int(self.now())}"
        moved = archive.set_aside(self.root, archive.present_state(self.root), aside)
        archive.place(stage, manifest, self.root)
        shutil.rmtree(stage, ignore_errors=True)
        source = {
            "image": approved.get("image"),
            "at": int(self.now()),
            "made_at": manifest.get("made_at"),
            "summary": manifest.get("summary"),
            "files": len(manifest["files"]),
            "set_aside": moved,
            "from_release": header.get("release"),
        }
        gate.write_state(
            self.root,
            gate.LIVE,
            note="state imported",
            source=source,
            successor=None,
            first_epoch=None,
            fenced_at=None,
        )
        return source

    def fresh(self, first_epoch: int | None) -> dict[str, Any]:
        """A TD that starts with no carried state: the first TD, or the bridge from a
        release that cannot export. ``first_epoch``: the first epoch this TD may close."""
        with self._lock:
            doc = self._doc()
            if doc["state"] != gate.AWAITING:
                raise CarryoverError(f"this TD is {doc['state']}; fresh is only for awaiting")
            held = [p for p in archive.present_state(self.root) if not p.startswith(archive.LEDGER)]
            held = [p for p in held if not p.startswith(f"{archive.MINERS}/finalizer/")]
            # Written every minute by processes that never wait for the state gate (the
            # live loop's status days): present on any TD that has been up a minute, and not
            # state anyone could lose (the first rehearsal TD, 2026-12-15, refused fresh).
            held = [p for p in held if p not in archive.UNGATED_FILES]
            if held:
                raise CarryoverError(f"this TD already holds state ({len(held)} files)")
            if first_epoch is not None and (
                isinstance(first_epoch, bool) or not isinstance(first_epoch, int) or first_epoch < 0
            ):
                raise CarryoverError("first_epoch is a non-negative integer", 400)
            return gate.write_state(
                self.root, gate.LIVE, note="fresh start", first_epoch=first_epoch
            )

    def seed_ledger(self, tar_path: Path) -> dict[str, Any]:
        """Take the previous TD's PUBLISHED epochs (public, signed files) so this TD serves
        them and its finalizer counts them as published. Every epoch is checked as a
        validator checks it, with this TD's own ledger key: a seed cannot add an epoch the
        ledger key did not sign. Only while awaiting (control is parked)."""
        with self._lock:
            if self._doc()["state"] != gate.AWAITING:
                raise CarryoverError("a ledger seed is taken only while awaiting")
            pk = self.ledger_public_key()
            if not pk:
                raise CarryoverError("push the secrets (with ledger_signing_key) first")
            from .ledger_seed import seed

            try:
                return seed(tar_path, self.root, pk)
            except ValueError as e:
                raise CarryoverError(str(e), 400) from None

    # ---------------------------------------------------------------- the source

    def fence(self) -> dict[str, Any]:
        with self._lock:
            doc = self._doc()
            if doc["state"] == gate.FENCED:
                return doc
            if doc["state"] != gate.LIVE:
                raise CarryoverError(f"this TD is {doc['state']}; only a live TD is fenced")
            return gate.write_state(
                self.root,
                gate.FENCED,
                note="fenced by the operator",
                fenced_at=int(self.now()),
            )

    def unfence(self) -> dict[str, Any]:
        with self._lock:
            doc = self._doc()
            if doc["state"] != gate.FENCED:
                raise CarryoverError(f"this TD is {doc['state']}; only a fenced TD is unfenced")
            return gate.write_state(self.root, gate.LIVE, note="unfenced", fenced_at=None)

    def reclaim(self, confirm: str) -> dict[str, Any]:
        with self._lock:
            doc = self._doc()
            if doc["state"] != gate.HANDED_OFF:
                raise CarryoverError("only a handed-off TD reclaims its state")
            if confirm != "the successor never served":
                raise CarryoverError(
                    "reclaim discards everything the successor did: confirm with "
                    '"the successor never served"',
                    400,
                )
            return gate.write_state(
                self.root, gate.LIVE, note="reclaimed by the operator", fenced_at=None
            )

    def export(self, answer: Any, *, supersede: bool = False) -> tuple[Path, dict[str, Any]]:
        """Pack the state and seal it to the target in ``answer`` (what its
        ``/carryover/attest`` returned). Returns the envelope's path and the record."""
        with self._lock:
            return self._export(answer, supersede)

    def _export(self, answer: Any, supersede: bool) -> tuple[Path, dict[str, Any]]:
        doc = self._doc()
        if doc["state"] not in (gate.FENCED, gate.HANDED_OFF):
            raise CarryoverError(f"this TD is {doc['state']}; fence it first")
        if not isinstance(answer, dict):
            raise CarryoverError("give the target's /carryover/attest answer", 400)
        try:
            target_pub = bytes.fromhex(str(answer.get("pubkey", "")))
            blob = bytes.fromhex(str(answer.get("attestation", "")))
            nonce = channel.parse_nonce(answer.get("nonce"))
        except (ValueError, channel.ChannelError):
            raise CarryoverError("the target's answer is malformed", 400) from None
        if len(target_pub) != 32 or not blob:
            raise CarryoverError("the target's answer has no key or no attestation", 400)
        if target_pub == self.public:
            raise CarryoverError("a TD does not hand its state to itself", 400)
        prior = doc.get("successor") or {}
        if (
            doc["state"] == gate.HANDED_OFF
            and prior.get("target_pub") != target_pub.hex()
            and not supersede
        ):
            raise CarryoverError(
                "this state was already handed to another TD key. If that TD never imported "
                "it (it was deleted or restarted before the import), export again with "
                "supersede; never let two TDs import the same state"
            )
        parked = gate.all_parked(self.root, int(doc.get("fenced_at") or 0), self.writers)
        if not all(parked.values()):
            raise CarryoverError(f"the writers have not parked yet: {parked}")
        entries = self._peers().entries
        image = self.verifier.check(blob, channel.target_report_data(target_pub, nonce), entries)

        stage = self.dir / "stage-export"
        plain = self.dir / "outgoing.tar"
        out = self.dir / "outgoing.sealed"
        try:
            manifest = archive.stage_state(self.root, stage)
            with open(plain, "wb") as f:
                archive.write_tar(stage, manifest, f)
            with open(plain, "rb") as src, open(out, "wb") as dst:
                channel.seal_stream(
                    src, dst, target_pub=target_pub, nonce=nonce, source_quote=self.quote
                )
                dst.flush()
                os.fsync(dst.fileno())
        except archive.ArchiveError as e:
            raise CarryoverError(str(e), 500) from None
        finally:
            plain.unlink(missing_ok=True)
            shutil.rmtree(stage, ignore_errors=True)
        record = {
            "image": image,
            "target_pub": target_pub.hex(),
            "at": int(self.now()),
            "summary": manifest["summary"],
            "files": len(manifest["files"]),
            "envelope_bytes": out.stat().st_size,
        }
        gate.write_state(
            self.root,
            gate.HANDED_OFF,
            note="state exported" + (" (superseding an earlier export)" if supersede else ""),
            successor=record,
            fenced_at=doc.get("fenced_at"),
        )
        return out, record
