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

Snapshots and grants
--------------------
Once per UTC day the snapshot job reads every linked coldkey's stake on the subnet at
ONE finalized block through the ``ChainReader`` protocol and inserts a
``stake_snapshots`` row per coldkey, once per day (a day that has rows is never
snapshotted again). The grant job then reads the last ``WINDOW_DAYS`` of snapshot rows
back from the database and computes every number from those rows alone (never from
memory or from the current links), so a rerun computes exactly what the first run did.
It calls ``grant_stake_allowance`` for each user; the first grant per (user, day)
stands.

A chain read failure writes no snapshot and grants nothing (and the result says so).
A crash midway is safe: rerunning the job for the same day skips the chain when the
day's snapshots are already stored and re-sends the same grants, which the database
ignores for users already granted.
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
    WINDOW_DAYS,
    GrantInputs,
    SnapRow,
    StakeConfig,
    compute_grants,
    grant_basis,
    stake_kind,
    user_stakes,
    window,
    window_stakes,
)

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
    r" Signing is free and is not a transaction\."
    r" Nonce: (?P<nonce>[A-Za-z0-9]{24}) \| Expires: (?P<expires>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"
    r" \| Tag: (?P<tag>[0-9a-f]{32})"
)
_HEX = re.compile(r"[0-9a-fA-F]+")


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
            "btcli_command": (
                "btcli wallet sign --wallet-name <your-wallet> --no-use-hotkey "
                f"--message '{self.message}'"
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
        "for the stake allowance. Signing is free and is not a transaction. "
        f"Nonce: {n} | Expires: {_iso(expires)} | Tag: {tag}"
    )
    if not _SHELL_SAFE.fullmatch(message) or not _MESSAGE.fullmatch(message):
        raise LinkError(400, "bad_challenge", "Could not build a safe message to sign.")
    return Challenge(message=message, nonce=n, coldkey=coldkey, user_id=user_id, expires_at=expires)


def parse_signature(text: Any) -> bytes:
    """Whatever a user may paste, as 64 signature bytes: hex with or without ``0x``, with
    white space inside (a wrapped terminal line), the JSON btcli prints with
    ``--json-output``, or the 65-byte form whose leading ``0x01`` marks sr25519."""
    bad = LinkError(400, "bad_signature", "That is not a signature (128 hex characters).")
    if not isinstance(text, str) or len(text) > 2000:
        raise bad
    s = text.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except ValueError:
            raise bad from None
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
class SnapshotResult:
    day: date
    ok: bool
    reason: str = ""
    block: int | None = None
    written: int = 0  # rows this run inserted
    already: int = 0  # rows already stored for the day (the day was snapshotted before)


@dataclass
class GrantJobResult:
    day: date
    ok: bool  # every grant was sent (or there was nothing to grant)
    reason: str = ""  # why nothing (or not everything) was granted
    snapshot: SnapshotResult | None = None
    users: int = 0  # users with at least one current link
    qualifying: int = 0  # users at or above the minimum stake
    total_stake_rao: int = 0
    budget_day_micro: int = 0
    valid_days: list[date] = field(default_factory=list)
    skipped_days: list[date] = field(default_factory=list)  # snapshot outages
    granted: dict[str, int] = field(default_factory=dict)  # user -> micro, as stored
    failed: list[str] = field(default_factory=list)  # users whose grant call failed
    shared_coldkeys: list[str] = field(default_factory=list)  # linked to >1 user: ignored

    @property
    def granted_micro(self) -> int:
        return sum(self.granted.values())


def _links_by_user(links: list[tuple[str, str]]) -> tuple[dict[str, list[str]], list[str]]:
    """user -> coldkeys. A coldkey linked to more than one user counts for nobody (the
    database makes that impossible; if it did not, stake would never be double counted).
    It still counts in the denominator, which comes from the snapshot rows."""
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


async def snapshot_day(
    *,
    day: date,
    coldkeys: list[str],
    chain: ChainReader,
    rest: SupabaseRest,
    config: StakeConfig,
) -> SnapshotResult:
    """Snapshot ``day`` ONCE: if any row is already stored for the day, nothing is read
    or written, so the window's rows are frozen and a rerun computes the same grants
    (a coldkey linked after the day's snapshot simply has no row that day). Otherwise
    every coldkey is read at one finalized block and inserted in one statement; any chain
    failure writes nothing. The value is total stake, or conviction-locked stake when
    ``config.locked_only``, and the row says which."""
    stored = await rpc.read_snapshots(rest, day, day)
    res = SnapshotResult(day=day, ok=True, already=len(stored))
    if stored:
        return res
    todo = list(dict.fromkeys(coldkeys))
    if not todo:
        res.reason = "no linked coldkeys; nothing to snapshot"
        return res
    kind = stake_kind(config.locked_only)

    def read_all() -> tuple[int, list[rpc.Snapshot]]:
        head = chain.finalized_head()
        read = chain.locked_alpha_rao if config.locked_only else chain.stake_alpha_rao
        rows = []
        for ck in todo:
            v = read(config.netuid, ck, head.block)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError("chain returned a non-integer stake")
            rows.append(SnapRow(coldkey=ck, day=day, alpha_rao=v, block=head.block, kind=kind))
        return head.block, rows

    try:
        block, rows = await asyncio.to_thread(read_all)
    except Exception as e:  # noqa: BLE001 - any chain failure means "write nothing"
        log.warning("stake snapshot: chain read failed: %s", type(e).__name__)
        res.ok = False
        res.reason = f"chain read failed ({type(e).__name__}); no snapshot written"
        return res
    res.block = block
    try:
        await rpc.insert_snapshots(rest, rows)
        res.written = len(rows)
    except LedgerError as e:
        if e.status != 409:
            raise
        # A concurrent run inserted first. First write wins; the grant step re-reads.
        res.reason = "another run wrote today's snapshot first; using it"
    return res


async def run_grant_job(
    *,
    day: date,
    chain: ChainReader,
    rest: SupabaseRest,
    config: StakeConfig,
    today: date | None = None,
) -> GrantJobResult:
    """Snapshot (only when ``day`` is today, UTC), compute and grant for ``day``.

    The numbers come only from the stored snapshot rows of the window (see
    ``grants``); the current links only decide WHO receives a grant. So a rerun for the
    same day sends the same grants, and the database keeps the first grant per (user,
    day) anyway. Supabase failures while reading links or snapshots propagate (nothing
    has been granted at that point); a failed grant call for one user is recorded in
    ``failed`` and the others still go out, so a rerun finishes the job.
    """
    g = GrantInputs(
        budget_day_micro=config.budget_day_micro,
        per_user_cap_micro=config.per_user_cap_micro,
        min_stake_rao=config.min_stake_rao,
    )
    res = GrantJobResult(day=day, ok=True, budget_day_micro=g.budget_day_micro)
    if not config.enabled:
        res.ok, res.reason = False, "stake allowance disabled (budget or cap is 0)"
        return res

    by_user, res.shared_coldkeys = _links_by_user(await rpc.list_wallet_links(rest))
    res.users = sum(1 for cks in by_user.values() if cks)
    all_coldkeys = sorted({ck for cks in by_user.values() for ck in cks} | set(res.shared_coldkeys))

    if day == (today or utc_today()):
        res.snapshot = await snapshot_day(
            day=day, coldkeys=all_coldkeys, chain=chain, rest=rest, config=config
        )
        if not res.snapshot.ok:
            res.ok, res.reason = False, res.snapshot.reason + "; nothing granted"
            return res

    days = window(day, WINDOW_DAYS)
    rows = await rpc.read_snapshots(rest, days[0], days[-1])
    ws = window_stakes(rows, day, kind=stake_kind(config.locked_only))
    res.valid_days, res.skipped_days = list(ws.valid_days), list(ws.skipped_days)
    if ws.reason:
        res.ok, res.reason = False, ws.reason + "; nothing granted"
        return res

    stakes = user_stakes(by_user, ws.per_coldkey)
    res.total_stake_rao = ws.total
    res.qualifying = sum(1 for s in stakes.values() if s > 0 and s >= g.min_stake_rao)
    grants = compute_grants(stakes, ws.total, g)
    if not grants:
        res.reason = "no user qualifies" if res.qualifying == 0 else "every grant rounds to zero"
        return res

    for uid, micro in grants.items():
        basis = grant_basis(
            ws=ws,
            stake_rao=stakes[uid],
            g=g,
            grant_micro=micro,
            coldkeys=by_user[uid],
            rows=rows,
            netuid=config.netuid,
        )
        try:
            res.granted[uid] = await rpc.grant_stake_allowance(
                rest, user_id=uid, day=day, micro=micro, basis=basis
            )
        except LedgerError as e:
            log.warning("stake grant failed for one user: %s", e)
            res.failed.append(uid)
    if res.failed:
        res.ok = False
        res.reason = f"{len(res.failed)} grant call(s) failed; rerun the job for this day"
    return res
