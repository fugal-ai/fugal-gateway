"""Stake allowance, gateway side: wallet link, daily stake snapshot, daily grant job.

Wallet link
-----------
The user proves control of a coldkey by signing a one-line message the gateway issued.
The message names the site, the coldkey, the Fugal user id, a random server nonce and an
expiry, and carries an HMAC tag over all of them, so:

- a signature made for one account cannot be used to link the coldkey to another (the
  user id is inside the signed bytes and must equal the caller's);
- a message the gateway did not issue (or one edited after issue) fails the tag;
- an expired message is refused, and a nonce is accepted once per process (a replay
  inside the TTL on another process would only re-link the same coldkey to the same
  user, which ``link_wallet`` treats as a no-op).

The message uses only characters that are safe inside single quotes in a shell, so the
same text works with a browser wallet (``signRaw`` wraps it in ``<Bytes>``) and with
``btcli wallet sign`` (raw bytes); ``chain/keys.py`` accepts both forms. Idea (not code)
from fugal-bot-controller ``app/auth.py``.

Snapshot and grants
-------------------
Once per UTC day the grant job (``run_grant_job``) takes one finalized block, reads at it
everything the day needs (the pool inputs, the subnet's locks, Fugal Labs' own stake),
stores a day record in control's local store (``credits.lockstore``), inserts one
``stake_snapshots`` row (kind ``locked``) per linked coldkey, and grants each user
``credits.grants.allowance_micro``. Nothing is written unless every read succeeded. A
rerun for a day with a record reads no chain and sends the same grants; the database keeps
the first grant per (user, day). The rule and its bound are in ``credits.grants``.
"""

from __future__ import annotations

import asyncio
import hashlib
import heapq
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from fugal_gateway.billing.supabase import LedgerError, SupabaseRest
from fugal_gateway.chain import keys
from fugal_gateway.chain.reader import ChainReader
from fugal_gateway.contracts.types import Principal

from . import rpc
from .grants import (
    KIND_LOCKED,
    SECONDS_PER_BLOCK,
    DayRecord,
    SnapRow,
    StakeConfig,
    build_day_record,
    compute_allowances,
    excluded_set,
    grant_basis,
    granted_links,
    user_locks,
)
from .lockstore import LockStore

log = logging.getLogger(__name__)

# =========================================================================== wallet link

NONCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
NONCE_LEN = 24
_USER_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_SHELL_SAFE = re.compile(r"[A-Za-z0-9 .,:|/_-]+")
_MESSAGE = re.compile(
    r"(?P<host>[a-z0-9.-]{1,253}) asks you to link Bittensor wallet"
    r" (?P<coldkey>[1-9A-HJ-NP-Za-km-z]{40,60})"
    r" to Fugal account (?P<user>[A-Za-z0-9-]{1,64}) for the stake allowance\."
    r" Signing is not a transaction: it costs nothing and moves no funds\."
    r" Nonce: (?P<nonce>[A-Za-z0-9]{24}) \| Expires: (?P<expires>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"
    r" \| Tag: (?P<tag>[0-9a-f]{32})"
)
_HEX = re.compile(r"[0-9a-fA-F]+")
_JSON_SIG = re.compile(r'"(signed_message|signature)"\s*:\s*"([0-9a-fA-Fx\s]+)"')


class LinkError(ValueError):
    """A wallet-link request the app should refuse. ``status`` is the HTTP status and
    ``code`` a stable machine-readable reason; ``message`` is safe to show the user."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Challenge:
    message: str
    nonce: str
    coldkey: str
    user_id: str
    expires_at: int  # unix seconds

    def as_json(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "nonce": self.nonce,
            "coldkey": self.coldkey,
            "expires_at": _iso(self.expires_at),
            # btcli 11.x: ``--wallet`` is the global wallet option and ``wallet sign`` signs
            # with the coldkey unless ``--use-hotkey`` is given; ``--json`` prints
            # ``signed_message``, which ``parse_signature`` reads from the pasted output.
            # (Older btcli spelled the wallet option ``--wallet-name``.) No angle brackets
            # in the placeholder: ``<`` is a shell redirection.
            "btcli_command": (
                f"btcli wallet sign --wallet YOUR_WALLET --message '{self.message}' --json"
            ),
        }


@dataclass(frozen=True)
class LinkProof:
    """A verified response: what ``link_wallet`` stores."""

    user_id: str
    coldkey: str
    nonce: str
    expires_at: int
    message: str
    signature_hex: str


def _iso(t: int) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp())


def _tag(secret: str, host: str, user_id: str, coldkey: str, nonce: str, expires: int) -> str:
    data = "|".join(("fugal-wallet-link/1", host, user_id, coldkey, nonce, str(expires)))
    return hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()[:32]


def _check_coldkey(coldkey: Any) -> str:
    if not isinstance(coldkey, str):
        raise LinkError(400, "bad_address", "That is not a Bittensor address.")
    try:
        keys.ss58_decode(coldkey)
    except keys.KeyError_:
        raise LinkError(400, "bad_address", "That is not a Bittensor address.") from None
    return coldkey


def issue_challenge(
    user_id: str,
    coldkey: str,
    *,
    secret: str,
    now: int,
    ttl_s: int = 600,
    host: str = "fugalai.com",
    nonce: str | None = None,
) -> Challenge:
    """The message the user signs with ``coldkey``. Pure apart from the random nonce
    (pass ``nonce`` to make it deterministic)."""
    if not secret:
        raise ValueError("a challenge needs a secret")
    if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        raise LinkError(400, "bad_user", "This account id cannot be used for a wallet link.")
    _check_coldkey(coldkey)
    n = nonce or "".join(secrets.choice(NONCE_ALPHABET) for _ in range(NONCE_LEN))
    expires = int(now) + int(ttl_s)
    tag = _tag(secret, host, user_id, coldkey, n, expires)
    message = (
        f"{host} asks you to link Bittensor wallet {coldkey} to Fugal account {user_id} "
        "for the stake allowance. Signing is not a transaction: it costs nothing and moves "
        "no funds. "
        f"Nonce: {n} | Expires: {_iso(expires)} | Tag: {tag}"
    )
    if not _SHELL_SAFE.fullmatch(message) or not _MESSAGE.fullmatch(message):
        raise LinkError(400, "bad_challenge", "Could not build a safe message to sign.")
    return Challenge(message=message, nonce=n, coldkey=coldkey, user_id=user_id, expires_at=expires)


def parse_signature(text: Any) -> bytes:
    """Whatever a user may paste, as 64 signature bytes: hex with or without ``0x``, with
    white space inside (a wrapped terminal line), the whole JSON object btcli prints with
    ``--json`` (``{"signed_message": ..., "signer_address": ...}``, indented over several
    lines, or with the hex wrapped), or the 65-byte form whose leading ``0x01`` marks
    sr25519."""
    bad = LinkError(400, "bad_signature", "That is not a signature (128 hex characters).")
    if not isinstance(text, str) or len(text) > 2000:
        raise bad
    s = text.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except ValueError:
            # The output of ``btcli ... --json`` copied from a terminal that wrapped the
            # long hex line: the string holds line breaks, which JSON does not allow.
            m = _JSON_SIG.search(s)
            obj = {"signed_message": m.group(2)} if m else None
        s = (obj.get("signed_message") or obj.get("signature")) if isinstance(obj, dict) else None
        if not isinstance(s, str):
            raise bad
    s = "".join(s.split())
    if s[:2] in ("0x", "0X"):
        s = s[2:]
    if not _HEX.fullmatch(s) or len(s) not in (128, 130):
        raise bad
    raw = bytes.fromhex(s)
    if len(raw) == 65:
        if raw[0] != 0x01:
            raise LinkError(400, "bad_signature", "Only sr25519 wallets can be linked.")
        raw = raw[1:]
    return raw


def verify_response(
    message: Any,
    signature: Any,
    *,
    user_id: str,
    coldkey: str,
    secret: str,
    now: int,
    host: str = "fugalai.com",
) -> LinkProof:
    """Check a signed challenge for ``user_id`` and ``coldkey``. Pure. Raises
    ``LinkError`` with a code: bad_challenge, wrong_user, wrong_coldkey, expired,
    bad_address, bad_signature."""
    _check_coldkey(coldkey)
    m = _MESSAGE.fullmatch(message) if isinstance(message, str) else None
    if m is None:
        raise LinkError(400, "bad_challenge", "That is not a wallet-link message from us.")
    if m["user"] != user_id:
        raise LinkError(403, "wrong_user", "That message was issued for a different account.")
    if m["coldkey"] != coldkey:
        raise LinkError(400, "wrong_coldkey", "That message names a different wallet.")
    if m["host"] != host:
        raise LinkError(400, "bad_challenge", "That message was issued for a different site.")
    expires = _parse_iso(m["expires"])
    want = _tag(secret, host, user_id, coldkey, m["nonce"], expires)
    if not hmac.compare_digest(want, m["tag"]):
        raise LinkError(400, "bad_challenge", "That message was not issued by us or was edited.")
    if int(now) >= expires:
        raise LinkError(400, "expired", "That message has expired. Ask for a new one.")
    sig = parse_signature(signature)
    try:
        ok = keys.verify_sr25519(coldkey, message.encode("utf-8"), sig)
    except keys.KeyError_:
        ok = False
    if not ok:
        raise LinkError(400, "bad_signature", "The signature does not match this wallet.")
    return LinkProof(
        user_id=user_id,
        coldkey=coldkey,
        nonce=m["nonce"],
        expires_at=expires,
        message=message,
        signature_hex="0x" + sig.hex(),
    )


class NonceStore:
    """Single-use nonces, in memory, forgotten after expiry. One per process. An expired
    nonce never needs remembering: ``verify_response`` already refuses its message."""

    def __init__(self, max_entries: int = 100_000) -> None:
        self._used: dict[str, int] = {}
        self._heap: list[tuple[int, str]] = []
        self._max = max_entries

    def consume(self, nonce: str, expires_at: int, now: int) -> bool:
        """True the first time; False if already used."""
        while self._heap and (self._heap[0][0] <= now or len(self._used) >= self._max):
            exp, n = heapq.heappop(self._heap)
            if self._used.get(n) == exp:
                del self._used[n]
        if nonce in self._used:
            return False
        self._used[nonce] = expires_at
        heapq.heappush(self._heap, (expires_at, nonce))
        return True

    def release(self, nonce: str) -> None:
        """Give a nonce back after a transient failure, so the user need not re-sign."""
        self._used.pop(nonce, None)


class WalletLinker:
    """The handlers the app mounts (no routes here). Bodies are parsed JSON objects.

    - ``challenge(principal, {"coldkey"})`` -> the message to sign
    - ``verify(principal, {"coldkey", "message", "signature"})`` -> ``{"linked": true}``

    Both raise ``LinkError`` (status, code, message) for the app to answer with.
    """

    def __init__(
        self,
        rest: SupabaseRest | None,
        config: StakeConfig,
        *,
        nonces: NonceStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.rest = rest
        self.config = config
        self._secret = config.link_secret or secrets.token_hex(32)
        self.nonces = nonces or NonceStore()
        self._clock = clock

    def challenge(self, principal: Principal, body: Mapping[str, Any]) -> dict[str, Any]:
        c = issue_challenge(
            principal.user_id,
            body.get("coldkey"),  # type: ignore[arg-type]
            secret=self._secret,
            now=int(self._clock()),
            ttl_s=self.config.challenge_ttl_s,
            host=self.config.site_host,
        )
        return c.as_json()

    async def verify(self, principal: Principal, body: Mapping[str, Any]) -> dict[str, Any]:
        now = int(self._clock())
        proof = verify_response(
            body.get("message"),
            body.get("signature"),
            user_id=principal.user_id,
            coldkey=body.get("coldkey"),  # type: ignore[arg-type]
            secret=self._secret,
            now=now,
            host=self.config.site_host,
        )
        if not self.nonces.consume(proof.nonce, proof.expires_at, now):
            raise LinkError(400, "replayed", "That message was already used. Ask for a new one.")
        if self.rest is None:
            self.nonces.release(proof.nonce)
            raise LinkError(503, "ledger_unavailable", "Wallet linking is not available.")
        try:
            await rpc.link_wallet(
                self.rest,
                user_id=proof.user_id,
                coldkey=proof.coldkey,
                message=proof.message,
                signature_hex=proof.signature_hex,
            )
        except LedgerError as e:
            if e.status == 409:
                raise LinkError(
                    409, "coldkey_taken", "That wallet is already linked to another account."
                ) from e
            if e.status in (400, 422):
                raise LinkError(400, "link_refused", "The wallet link was refused.") from e
            self.nonces.release(proof.nonce)
            log.warning("link_wallet failed: %s", e)
            raise LinkError(503, "ledger_unavailable", "Try again in a moment.") from e
        return {"linked": True, "coldkey": proof.coldkey, "user_id": proof.user_id}


# =========================================================================== jobs


def utc_today(clock: Callable[[], float] = time.time) -> date:
    return datetime.fromtimestamp(clock(), UTC).date()


@dataclass
class GrantJobResult:
    day: date
    ok: bool  # every grant was sent (or there was nothing to grant)
    reason: str = ""  # why nothing (or not everything) was granted
    # Where the day record came from: "chain" (read now, at the finalized head), "record"
    # (stored earlier: no chain read), "rebuilt" (control's store had lost it; read again
    # at the block of the stored snapshot rows). None when there is none.
    source: str | None = None
    block: int | None = None
    not_grantable: bool = False  # the day cannot be granted without a person (see reason)
    snapshot_written: int = 0  # stake_snapshots rows this run inserted
    snapshot_rows: int = 0  # the day's rows as stored
    users: int = 0  # users granted from: the snapshot's links that still stand
    qualifying: int = 0  # users with a lock at or above the minimum
    h_pub_rao: int = 0
    l_pub_rao: int = 0
    pool_day_micro: int = 0
    granted: dict[str, int] = field(default_factory=dict)  # user -> micro, as stored
    failed: list[str] = field(default_factory=list)  # users whose grant call failed
    shared_coldkeys: list[str] = field(default_factory=list)  # linked to >1 user: ignored
    dropped_links: int = 0  # snapshot links no longer standing (unlinked or moved): no grant
    late_s: int | None = None  # how long after 00:00 UTC the day's snapshot block was read
    subnet_owner_configured: bool | None = None  # SubnetOwner is in FUGAL_OWNER_COLDKEYS

    @property
    def granted_micro(self) -> int:
        return sum(self.granted.values())


def _links_by_user(links: list[tuple[str, str]]) -> tuple[dict[str, list[str]], list[str]]:
    """user -> coldkeys. A coldkey linked to more than one user counts for nobody (the
    database makes that impossible; if it did not, a lock would never be double counted)."""
    owners: dict[str, set[str]] = {}
    for uid, ck in links:
        owners.setdefault(ck, set()).add(uid)
    shared = sorted(ck for ck, us in owners.items() if len(us) > 1)
    by_user: dict[str, list[str]] = {}
    for uid, ck in links:
        cks = by_user.setdefault(uid, [])
        if ck not in shared and ck not in cks:
            cks.append(ck)
    return by_user, shared


def read_day(
    *,
    day: date,
    chain: ChainReader,
    config: StakeConfig,
    coldkeys: list[str],
    n_epochs: int,
    owners: Mapping[str, str],
    block: int | None = None,
    clock: Callable[[], float] = time.time,
) -> DayRecord:
    """Every chain read the day needs, at ONE block (the finalized head, or ``block``):
    the pool inputs, the subnet's lock state (which holds every lock pointed at the owner
    hotkey, so ``coldkeys``' locks come from it), and the stake of each excluded wallet.
    Raises on any failure; nothing is written here. ``owners`` (coldkey -> user at the
    snapshot) goes into the record as it is."""
    from fugal_gateway.finalizer.artifact import MECHID

    head = chain.finalized_head().block
    now = int(clock())
    b = head if block is None else block
    # When the block was read: now for the head; for an older block, estimated back from
    # the head at 12 s a block.
    taken_at = now - max(0, head - b) * SECONDS_PER_BLOCK
    inputs = chain.pool_inputs(config.netuid, MECHID, b)
    state = chain.subnet_lock_state(config.netuid, b)
    excluded = excluded_set(config.owner_coldkeys, state.subnet_owner_coldkey)
    stakes = {}
    for ck in excluded:
        v = chain.stake_alpha_rao(config.netuid, ck, b)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("chain returned a non-integer stake")
        stakes[ck] = v
    return build_day_record(
        day=day,
        block=b,
        netuid=config.netuid,
        inputs=inputs,
        state=state,
        excluded_stakes=stakes,
        owner_coldkeys=config.owner_coldkeys,
        linked_coldkeys=coldkeys,
        n_epochs=n_epochs,
        min_stake_rao=config.min_stake_rao,
        owners=owners,
        taken_at=taken_at,
    )


async def run_grant_job(
    *,
    day: date,
    chain: ChainReader,
    rest: SupabaseRest,
    config: StakeConfig,
    store: LockStore,
    n_epochs: int,
    today: date | None = None,
    clock: Callable[[], float] = time.time,
) -> GrantJobResult:
    """The day's snapshot and grants (rule 1, ``credits.grants``), safe to repeat.

    1. The day record. Stored (``store.day``): used as it is, NO chain read. Not stored
       and the day has no ``stake_snapshots`` rows: on today only, every read is made at
       one finalized block (``read_day``); any failure writes nothing and the next check
       tries again with a fresh block. Not stored but rows exist (control's store was
       lost): the record is read again AT the rows' block (an archive node can), and must
       agree with the rows; otherwise the day is not grantable and says why.
    2. The record is stored, THEN the ``stake_snapshots`` rows (kind ``locked``, the
       owner-pointed lock of each coldkey linked at the snapshot) are inserted from it.
    3. Grants are computed from the record and the stored rows alone, and sent; the
       database keeps the first grant per user and day. WHO is granted is the snapshot's
       coldkey -> user map (``DayRecord.owners``), each pair only while its link still
       stands (``grants.granted_links``): a coldkey unlinked or moved to another account
       after the snapshot earns nothing more that day, so a lock is never granted twice.
       A coldkey linked after the day's snapshot has no row and earns from the next day.
       A record rebuilt after the store was lost takes the links as they are at the
       rebuild, for the snapshot's coldkeys; a link verified after the snapshot was taken
       (``wallet_links.verified_at``) is never granted for the day, on any path.

    Supabase failures while reading links or rows propagate (nothing granted yet); a
    failed grant call for one user is recorded in ``failed`` and the rest still go out."""
    res = GrantJobResult(day=day, ok=True)
    if not config.enabled:
        res.ok, res.reason = False, "FUGAL_OWNER_COLDKEYS is not set; nothing granted"
        return res
    links, verified_at = await rpc.list_wallet_links_verified(rest)
    by_user, res.shared_coldkeys = _links_by_user(links)
    linked = sorted({ck for cks in by_user.values() for ck in cks} | set(res.shared_coldkeys))
    owners_now = {ck: uid for uid, cks in by_user.items() for ck in cks}
    is_today = day == (today or utc_today(clock))

    def refuse(reason: str, *, not_grantable: bool = False) -> GrantJobResult:
        res.ok, res.reason, res.not_grantable = False, reason, not_grantable
        return res

    record = await asyncio.to_thread(store.day, day)
    refused = await asyncio.to_thread(store.refused, day)
    if refused:
        return refuse(refused, not_grantable=True)
    stored = await rpc.read_snapshots(rest, day, day)
    if record is not None:
        res.source = "record"
    elif not is_today:
        return refuse(f"no day record for {day.isoformat()}; only today's snapshot is taken")
    elif stored:
        res.source = "rebuilt"
        blocks = sorted({r.block for r in stored})
        if len(blocks) != 1:
            return refuse("the day's snapshot rows name several blocks", not_grantable=True)
        try:
            record = await asyncio.to_thread(
                read_day,
                day=day,
                chain=chain,
                config=config,
                coldkeys=[r.coldkey for r in stored],
                n_epochs=n_epochs,
                owners={
                    r.coldkey: owners_now[r.coldkey] for r in stored if r.coldkey in owners_now
                },
                block=blocks[0],
                clock=clock,
            )
        except Exception as e:  # noqa: BLE001 - reported; nothing is written
            log.warning("lock grants: rebuilding the day record failed: %s", type(e).__name__)
            return refuse(
                f"control's day record is missing and the chain could not be read at the "
                f"snapshot's block {blocks[0]} ({type(e).__name__}; an archive node is needed); "
                "the day is not grantable",
                not_grantable=True,
            )
        if any(r.kind != KIND_LOCKED or record.locks.get(r.coldkey) != r.alpha_rao for r in stored):
            return refuse(
                f"the day's snapshot rows disagree with the chain at block {blocks[0]}; the "
                "day is not grantable",
                not_grantable=True,
            )
        record = await asyncio.to_thread(store.put_day, record)
    else:
        res.source = "chain"
        try:
            record = await asyncio.to_thread(
                read_day,
                day=day,
                chain=chain,
                config=config,
                coldkeys=linked,
                n_epochs=n_epochs,
                owners=owners_now,
                clock=clock,
            )
        except Exception as e:  # noqa: BLE001 - any chain failure means "write nothing"
            log.warning("lock grants: chain read failed: %s", type(e).__name__)
            return refuse(f"chain read failed ({type(e).__name__}); nothing written")
        record = await asyncio.to_thread(store.put_day, record)
    res.block, res.h_pub_rao, res.l_pub_rao = record.block, record.h_pub_rao, record.l_pub_rao
    res.pool_day_micro, res.late_s = record.pool_day_micro, record.late_s
    res.subnet_owner_configured = record.subnet_owner_coldkey in config.owner_coldkeys

    if not stored and record.locks:
        rows = [
            SnapRow(coldkey=ck, day=day, alpha_rao=v, block=record.block, kind=KIND_LOCKED)
            for ck, v in sorted(record.locks.items())
        ]
        try:
            await rpc.insert_snapshots(rest, rows)
            res.snapshot_written = len(rows)
        except LedgerError as e:
            if e.status != 409:
                raise
            log.warning("lock grants: another run wrote today's snapshot rows first")
        stored = await rpc.read_snapshots(rest, day, day)
    res.snapshot_rows = len(stored)
    if any(r.kind != KIND_LOCKED or r.block != record.block for r in stored):
        reason = (
            "the day's snapshot rows are not the day record's (another kind or block); the "
            "day is not grantable"
        )
        # Kept with the record, so its L is never served as the day's (``LockStore``).
        await asyncio.to_thread(store.mark_refused, day, reason)
        return refuse(reason, not_grantable=True)

    per_coldkey = {r.coldkey: r.alpha_rao for r in stored}
    # A link verified after the day's snapshot is never granted for the day (the rebuilt
    # record's owners are the links standing at the rebuild: ``granted_links``).
    granted_by = granted_links(record, links, verified_at)
    res.users = len(granted_by)
    res.dropped_links = len(record.owners) - sum(len(c) for c in granted_by.values())
    l_by_user = user_locks(granted_by, per_coldkey, record.excluded_coldkeys)
    res.qualifying = sum(1 for v in l_by_user.values() if v > 0 and v >= record.min_stake_rao)
    grants = compute_allowances(record, l_by_user)
    if not grants:
        res.reason = "no user qualifies" if res.qualifying == 0 else "every grant rounds to zero"
        return res
    for uid, micro in grants.items():
        basis = grant_basis(
            record=record,
            l_u=l_by_user[uid],
            grant_micro=micro,
            coldkeys=granted_by[uid],
            per_coldkey=per_coldkey,
        )
        try:
            res.granted[uid] = await rpc.grant_stake_allowance(
                rest, user_id=uid, day=day, micro=micro, basis=basis
            )
        except LedgerError as e:
            log.warning("lock grant failed for one user: %s", e)
            res.failed.append(uid)
    if res.failed:
        res.ok = False
        res.reason = f"{len(res.failed)} grant call(s) failed; rerun the job for this day"
    return res
