# Ported from the Fugal production server (openfugu-core `openfugu/fugu2.py`, Apache-2.0):
# `verify_supabase_token`, `verify_api_key`, `API_KEY_PREFIXES`, `_auth_value` and
# `resolve_principal`, rewritten as async httpx code.
"""Who is calling: an ``sk-fugal-`` API key or a Supabase access token.

- The credential comes from ``Authorization: Bearer <v>`` or ``x-api-key: <v>``.
- A credential starting with one of ``API_KEY_PREFIXES`` is an API key and is ONLY looked
  up by SHA-256 hash in ``api_keys`` (never sent to the Auth API). Anything else is a
  Supabase access token, checked by ``GET /auth/v1/user`` (Supabase verifies signature and
  expiry server-side, so no JWT library is needed).
- Both verdicts, positive and negative ("invalid"), are cached. A Supabase token's
  positive verdict for 60 s; an API key's for 10 s (``API_KEY_TTL_S``), because a key's
  revocation, supplier list and spend limit are edited by its owner and must take effect
  within about 10 s (a revoked key keeps working, and a key's ``spent_micro`` is read, at most
  10 s late). A negative verdict for 60 s, so repeating a bad credential costs Supabase
  one call a minute.
- With key settings on (``FUGAL_GATEWAY_KEY_SETTINGS=1``) the API-key lookup also reads
  the key's ``spend_limit_micro`` and ``spent_micro`` into the ``Principal``, and with
  ``FUGAL_GATEWAY_KEY_SUPPLIERS=1`` as well its supplier list (``allowed_suppliers``,
  2026-12-14, launch gate 11; docs/migrations/2026-12-14-key-suppliers.sql). Both off by
  default: the lookup must not name columns the database does not have yet. The key's old
  ``preset`` column is no longer read (presets were removed). The cache holds
  at most 2000 verdicts and forgets the least recently used one first, so a flood of
  made-up credentials cannot wipe the verdicts of real users.
- An outage is not a verdict: it is not cached and raises ``AuthUnavailable`` so the app
  answers 503 instead of telling a user their valid key is wrong.
- **One lookup per credential at a time** (2026-12-06, launch rehearsal B8a): requests
  that need the same credential's verdict while it is being looked up wait for that one
  lookup and share its verdict (or its error); they make no call of their own. A caller
  may pass ``lookup_slot``: called only when THIS call starts the real lookup (a cache miss
  with none in flight), it returns the per-address slot (``Exposure.auth_slot``) or raises
  the refusal; the slot is given back when the lookup ends. Cache hits and waiters take no
  slot. If the caller doing the lookup goes away, its lookup ends with it and the waiters
  look again (one of them takes a slot). No verdict is served past its time to live: an
  API key's revocation still applies within 10 s (plus one lookup's duration, as before).
- Made-up credentials from one address are limited before they reach this module (the
  app's per-address limits ahead of authentication).
- Cache entries are keyed by the credential's SHA-256, so the raw credential is not kept
  in memory after the call. Nothing here logs a credential or a header value.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import httpx

from fugal_gateway.billing.supabase import LedgerError, SupabaseConfig, SupabaseRest
from fugal_gateway.contracts.types import Principal, PrincipalKind

log = logging.getLogger(__name__)

API_KEY_PREFIX = "sk-fugal-"
# Keys minted before the rename carry "sk-fugu-". The prefix only says "this is an API
# key"; authentication is the hash lookup.
API_KEY_PREFIXES = (API_KEY_PREFIX, "sk-fugu-")

CACHE_TTL_S = 60.0
API_KEY_TTL_S = 10.0  # revocation, supplier-list and spend-limit edits apply within this
NEGATIVE_TTL_S = 60.0
_CACHE_MAX = 2000

# Auth API statuses that are a verdict on the token (bad, expired, user gone). Anything
# else (5xx, 408, 429, transport errors) means "could not tell".
_TOKEN_REJECTED = frozenset({400, 401, 403, 404, 422})


class AuthUnavailable(RuntimeError):
    """The identity could not be checked (Supabase down or slow). Not a verdict."""


@dataclass(frozen=True)
class ApiKeyMatch:
    user_id: str
    key_id: str
    spend_limit_micro: int | None = None
    spent_micro: int = 0
    allowed_suppliers: frozenset[str] | None = None


KEY_COLUMNS = "id,user_id"
KEY_SETTINGS_COLUMNS = "id,user_id,spend_limit_micro,spent_micro,spent_month"
# The key's supplier allow list (2026-12-14, launch gate 11): a Postgres ``text[]`` of
# supplier ids, NULL for "every supplier" (docs/migrations/2026-12-14-key-suppliers.sql).
KEY_SUPPLIERS_COLUMN = "allowed_suppliers"
# What a supplier id in the list may look like (the catalogue's ``supplier_id``s: lower
# case, digits, ``.``, ``_``, ``-``), and how many ids a list may hold. Anything else is a
# malformed row and fails closed (503), never "every supplier".
_SUPPLIER_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_KEY_SUPPLIERS = 64


def _allowed_suppliers(v: object) -> frozenset[str] | None:
    """``api_keys.allowed_suppliers`` -> the key's supplier allow list. NULL is None: every
    supplier (the default). A JSON array of supplier ids is that set; an EMPTY array is the
    empty set: no supplier, so every request of the key is refused ``400
    no_allowed_supplier`` and costs nothing (fail closed: a list the owner emptied never
    widens to "every supplier"; the migration's check also refuses storing one). Anything
    else (not an array, a non-text item, an id of the wrong shape, too many) raises
    ``LedgerError``: the lookup is unusable, so the caller answers 503, never "every
    supplier"."""
    if v is None:
        return None
    if not isinstance(v, list) or len(v) > MAX_KEY_SUPPLIERS:
        raise LedgerError("api_keys.allowed_suppliers: expected an array of supplier ids")
    out: set[str] = set()
    for item in v:
        if not isinstance(item, str) or not _SUPPLIER_ID.match(item):
            raise LedgerError("api_keys.allowed_suppliers: expected an array of supplier ids")
        out.add(item)
    return frozenset(out)


def _month(v: object) -> tuple[int, int] | None:
    """``api_keys.spent_month`` (a date, the first day of the UTC month the counter is for)
    as (year, month); None when null. Anything else fails closed (``LedgerError``)."""
    if v is None:
        return None
    try:
        d = date.fromisoformat(str(v)[:10])
    except ValueError:
        raise LedgerError("api_keys.spent_month: expected a date") from None
    return d.year, d.month


def _micro(v: object, what: str, *, nullable: bool) -> int | None:
    """A bigint column from PostgREST (a JSON integer or digit text); refuses anything else
    (``LedgerError``: the lookup is unusable, so the caller answers 503, never "no limit")."""
    if v is None and nullable:
        return None
    if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    raise LedgerError(f"api_keys.{what}: expected a non-negative integer")


def _key_settings(row: Mapping[str, object], now: datetime | None = None) -> dict[str, object]:
    """The key's settings. Spend limits are MONTHLY (reset 00:00 UTC on the 1st): the
    counter counts only when ``spent_month`` is the current UTC month (or later); a counter
    from an earlier month is 0, since the database resets it at the next settlement. A
    null ``spent_month`` is taken as the current month (conservative: the spend counts).
    The supplier list is read only when the row carries the column (the lookup selected it:
    ``FUGAL_GATEWAY_KEY_SUPPLIERS``); without it, every supplier."""
    return {
        "allowed_suppliers": _allowed_suppliers(row.get(KEY_SUPPLIERS_COLUMN))
        if KEY_SUPPLIERS_COLUMN in row
        else None,
        "spend_limit_micro": _micro(
            row.get("spend_limit_micro"), "spend_limit_micro", nullable=True
        ),
        "spent_micro": _monthly(row, now or datetime.now(UTC)),
    }


def _monthly(row: Mapping[str, object], now: datetime) -> int:
    spent = _micro(row.get("spent_micro") or 0, "spent_micro", nullable=False) or 0
    month = _month(row.get("spent_month"))
    current = (now.astimezone(UTC).year, now.astimezone(UTC).month)
    return spent if month is None or month >= current else 0


@dataclass(frozen=True)
class KeyUsage:
    """One API key's own row for ``GET /v1/key``: its name, its MONTHLY spend limit (None:
    no limit) and what it has spent this UTC month (0 once the month has turned), in
    microdollars, read fresh (not from the verdict cache)."""

    name: str
    spend_limit_micro: int | None
    spent_micro: int


KEY_USAGE_COLUMNS = "name,spend_limit_micro,spent_micro,spent_month"


async def read_key_usage(
    rest: SupabaseRest, *, user_id: str, key_id: str, now: datetime | None = None
) -> KeyUsage | None:
    """The key ``key_id`` of ``user_id`` (``KeyUsage``), or None when no such unrevoked key
    exists (revoked since its verdict was cached). Needs the key-settings columns
    (``FUGAL_GATEWAY_KEY_SETTINGS``). Raises ``LedgerError`` if the read fails or a column
    is malformed (the app answers 503, never "no limit")."""
    rows = await rest.call(
        "/api_keys",
        params={
            "id": "eq." + key_id,
            "user_id": "eq." + user_id,
            "revoked_at": "is.null",
            "select": KEY_USAGE_COLUMNS,
        },
    )
    if not rows or not isinstance(rows, list) or not isinstance(rows[0], Mapping):
        return None
    row = rows[0]
    name = row.get("name")
    if not isinstance(name, str):
        raise LedgerError("api_keys.name: expected text")
    return KeyUsage(
        name=name,
        spend_limit_micro=_micro(row.get("spend_limit_micro"), "spend_limit_micro", nullable=True),
        spent_micro=_monthly(row, now or datetime.now(UTC)),
    )


def credential_from_headers(headers: Mapping[str, str]) -> str | None:
    """The caller's credential: ``Authorization: Bearer`` first, then ``x-api-key``.
    Works with a plain dict (any header case) or a case-insensitive mapping."""
    lowered = {k.lower(): v for k, v in headers.items()}
    auth = (lowered.get("authorization") or "").strip()
    if auth[:7].lower() == "bearer ":
        v = auth[7:].strip()
        if v:
            return v
    v = (lowered.get("x-api-key") or "").strip()
    return v or None


def is_api_key(credential: str) -> bool:
    return credential.startswith(API_KEY_PREFIXES)


def _digest(credential: str) -> str:
    return hashlib.sha256(credential.encode()).hexdigest()


async def verify_supabase_token(
    client: httpx.AsyncClient, config: SupabaseConfig, access_token: str
) -> str | None:
    """A Supabase access token -> its user id, or None if Supabase rejects it.
    Raises ``AuthUnavailable`` if Supabase cannot be asked. The anon key is the public
    client key."""
    if not config.auth_enabled:
        return None
    try:
        r = await client.get(
            config.url.rstrip("/") + "/auth/v1/user",
            headers={"apikey": config.anon_key, "Authorization": "Bearer " + access_token},
            timeout=config.timeout_s,
        )
    except httpx.HTTPError as e:
        raise AuthUnavailable(f"supabase auth: {type(e).__name__}") from None
    if r.status_code in _TOKEN_REJECTED:
        return None
    if r.status_code != 200:
        raise AuthUnavailable(f"supabase auth: HTTP {r.status_code}")
    try:
        info = r.json()
    except ValueError:
        raise AuthUnavailable("supabase auth: body is not JSON") from None
    uid = info.get("id") if isinstance(info, dict) else None
    return uid if isinstance(uid, str) and uid else None


async def verify_api_key(
    rest: SupabaseRest,
    key: str,
    *,
    settings: bool = False,
    suppliers: bool = False,
    now: datetime | None = None,
) -> ApiKeyMatch | None:
    """An ``sk-fugal-`` key -> its user and key id, or None. Looked up by SHA-256 hash,
    which is all the database stores; ``revoked_at=is.null`` is applied in the query so a
    revoked key is never matched. ``settings``: also read the key's spend limit and spent
    amount; ``suppliers`` (with ``settings``): also its supplier allow list. Raises
    ``LedgerError`` if the lookup fails or a setting is malformed."""
    if not is_api_key(key):
        return None
    rows = await rest.call(
        "/api_keys",
        params={
            "key_hash": "eq." + _digest(key),
            "revoked_at": "is.null",
            "select": (
                KEY_SETTINGS_COLUMNS + ("," + KEY_SUPPLIERS_COLUMN if suppliers else "")
                if settings
                else KEY_COLUMNS
            ),
        },
    )
    if not rows or not isinstance(rows, list) or not isinstance(rows[0], Mapping):
        return None
    uid, kid = rows[0].get("user_id"), rows[0].get("id")
    if not (isinstance(uid, str) and isinstance(kid, str)):
        return None
    if not settings:
        return ApiKeyMatch(user_id=uid, key_id=kid)
    return ApiKeyMatch(user_id=uid, key_id=kid, **_key_settings(rows[0], now))  # type: ignore[arg-type]


class Authenticator:
    """Resolves a credential to a ``Principal`` with the verdict cache (60 s for a token,
    10 s for an API key, 60 s for "invalid"; least recently used evicted first).

    ``client`` is the shared httpx client; ``clock`` a monotonic seconds source (tests
    replace it). API keys need the service key; Supabase tokens need the anon key. A
    credential whose path is not configured resolves to None.

    Concurrent calls for one credential share one lookup (``lookup_slot``, module
    docstring)."""

    # ``resolve_principal`` / ``resolve_headers`` take ``lookup_slot`` (handlers.caller).
    single_flight = True

    def __init__(
        self,
        client: httpx.AsyncClient,
        config: SupabaseConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        ttl_s: float = CACHE_TTL_S,
        api_key_ttl_s: float = API_KEY_TTL_S,
        negative_ttl_s: float = NEGATIVE_TTL_S,
        max_entries: int = _CACHE_MAX,
        key_settings: bool = False,
        key_suppliers: bool = False,
    ) -> None:
        self._client = client
        self._config = config
        self._rest = SupabaseRest(client, config) if config.ledger_enabled else None
        self._clock = clock
        self._ttl = ttl_s
        self._api_key_ttl = min(api_key_ttl_s, ttl_s)
        self._negative_ttl = negative_ttl_s
        self._key_settings = key_settings
        # The supplier list is part of the key settings: read only with them on.
        self._key_suppliers = key_settings and key_suppliers
        self._max = max_entries
        self._cache: OrderedDict[str, tuple[float, Principal | None]] = OrderedDict()
        # The lookup in progress per credential digest, shared by every caller asking for
        # that credential meanwhile.
        self._inflight: dict[str, asyncio.Future[Principal | None]] = {}

    def _cached(self, digest: str, now: float) -> tuple[bool, Principal | None]:
        hit = self._cache.get(digest)
        if hit is None:
            return False, None
        if hit[0] <= now:
            del self._cache[digest]
            return False, None
        self._cache.move_to_end(digest)
        return True, hit[1]

    def _store(self, digest: str, now: float, p: Principal | None) -> None:
        if p is None:
            ttl = self._negative_ttl
        elif p.kind is PrincipalKind.API_KEY:
            ttl = self._api_key_ttl
        else:
            ttl = self._ttl
        self._cache[digest] = (now + ttl, p)
        self._cache.move_to_end(digest)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)

    async def resolve_principal(
        self,
        credential: str | None,
        *,
        lookup_slot: Callable[[], Any] | None = None,
        wait_slot: Callable[[], Any] | None = None,
    ) -> Principal | None:
        """API key first (its prefix is unambiguous and the check is one indexed lookup),
        otherwise a Supabase token. None means "not authenticated" (answer 401).
        Raises ``AuthUnavailable`` if the check could not be made (answer 503).

        ``lookup_slot``: called only when this call starts the real lookup; it returns an
        object with ``release()`` (given back when the lookup ends) or raises, and then
        nothing is looked up. A call that finds the verdict cached, or a lookup of the same
        credential in flight, never calls it and shares that lookup's verdict or error."""
        if not credential:
            return None
        digest = _digest(credential)
        now = self._clock()
        hit, p = self._cached(digest, now)
        if hit:
            return p
        loop = asyncio.get_running_loop()
        while (shared := self._inflight.get(digest)) is not None:
            # ``wait_slot``: a bounded place to wait (review 2), or it raises (429).
            waiting = wait_slot() if wait_slot is not None else None
            try:
                return await asyncio.shield(shared)
            except asyncio.CancelledError:
                me = asyncio.current_task()
                if not shared.cancelled() or (me is not None and me.cancelling()):
                    raise  # this caller is being cancelled, not the shared lookup
            finally:
                if waiting is not None:
                    waiting.release()
            # The caller that was looking it up went away (its lookup was cancelled with
            # it): look again, cached first, then share or start a new lookup.
            hit, p = self._cached(digest, self._clock())
            if hit:
                return p
        slot = lookup_slot() if lookup_slot is not None else None  # may raise (429)
        shared = loop.create_future()
        self._inflight[digest] = shared
        try:
            p = await self._lookup(credential, digest)
        except asyncio.CancelledError:
            shared.cancel()  # the waiters look again
            raise
        except BaseException as e:
            shared.set_exception(e)
            shared.exception()  # retrieved here too, in case nobody waited
            raise
        else:
            shared.set_result(p)
            return p
        finally:
            if self._inflight.get(digest) is shared:
                del self._inflight[digest]
            if slot is not None:
                slot.release()

    async def _lookup(self, credential: str, digest: str) -> Principal | None:
        """The one real lookup of ``credential``; stores and returns its verdict."""
        now = self._clock()
        if is_api_key(credential):
            if self._rest is None:
                return None
            try:
                m = await verify_api_key(
                    self._rest,
                    credential,
                    settings=self._key_settings,
                    suppliers=self._key_suppliers,
                )
            except LedgerError as e:
                log.warning("api key lookup unavailable: %s", e)
                raise AuthUnavailable("api key lookup unavailable") from None
            p = (
                None
                if m is None
                else Principal(
                    user_id=m.user_id,
                    kind=PrincipalKind.API_KEY,
                    key_id=m.key_id,
                    spend_limit_micro=m.spend_limit_micro,
                    spent_micro=m.spent_micro,
                    allowed_suppliers=m.allowed_suppliers,
                )
            )
        else:
            try:
                uid = await verify_supabase_token(self._client, self._config, credential)
            except AuthUnavailable as e:
                log.warning("supabase token check unavailable: %s", e)
                raise
            p = None if uid is None else Principal(user_id=uid, kind=PrincipalKind.SUPABASE)
        self._store(digest, now, p)
        return p

    async def resolve_headers(
        self,
        headers: Mapping[str, str],
        *,
        lookup_slot: Callable[[], Any] | None = None,
        wait_slot: Callable[[], Any] | None = None,
    ) -> Principal | None:
        return await self.resolve_principal(
            credential_from_headers(headers), lookup_slot=lookup_slot, wait_slot=wait_slot
        )
