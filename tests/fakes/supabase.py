"""In-memory fake of the Supabase HTTP surface the gateway uses, for ``httpx.MockTransport``.

Usage::

    sb = FakeSupabase()
    sb.add_user("tok-alice", "uuid-alice")          # a valid access token
    key_id = sb.add_api_key("sk-fugal-abc", "uuid-alice")
    sb.set_credit("uuid-alice", 4_250_000)           # microdollars
    client = sb.client()                             # httpx.AsyncClient on the fake
    config = sb.config()                             # SupabaseConfig pointing at it

Endpoints (paths are the dict keys of ``FakeSupabase.ENDPOINTS``):

- ``GET  /auth/v1/user``            needs ``apikey`` = anon or service key; 200 with
  ``{"id", "email", "user_metadata"}``, 401 for an unknown token, 403 for an expired one.
- ``GET  /rest/v1/api_keys``        PostgREST filter ``key_hash=eq.<sha256>``,
  ``revoked_at=is.null``, ``select=id,user_id``.
  Or ``id=eq.<key_id>`` (and ``user_id=eq.``) with ``select=name,...`` (``GET /v1/key``).
- ``PATCH /rest/v1/api_keys``       ``id=eq.<key_id>``, body ``{"last_used_at"}``; 204.
- ``POST /rest/v1/rpc/account_state``   ``{"p_user"}`` -> one row (schema.sql), or ``[]``
  for a user with no profile. The row carries ``purchased_ever`` unless ``purchased_column``
  is False (a database before the starter credit): true for every user while
  ``purchased`` is None (the default: every test account has bought credit), else true
  only for the users in ``purchased``.
- ``POST /rest/v1/rpc/platform_spend``  ``{}`` -> one row summed over every user.
- ``POST /rest/v1/rpc/account_bill_today`` ``{"p_user"}`` -> what the user was billed today
  (micro), a bare JSON integer (lane A's ``usage_daily.bill_micro``).
- ``GET  /rest/v1/api_keys`` with ``select=...,preset,spend_limit_micro,spent_micro``
  (site redesign, lane A's columns): those columns, or a 400 like PostgREST's "column does
  not exist" while ``key_settings_columns`` is False (a database before lane A); and
  ``allowed_suppliers`` (2026-12-14), the same 400 while ``key_suppliers_column`` is False.
- ``POST /rest/v1/rpc/settle_request``  ``{"p_ref", "p_user", "p_cost_micro",
  "p_bill_micro", "p_tier", "p_stake_micro"?}`` plus, optionally, lane A's detail
  parameters (``p_key_id``, ``p_model``, ``p_supplier``, ``p_supplier_class``,
  ``p_input_tokens``, ``p_output_tokens``; recorded in ``details``, and a new settlement
  adds its bill to the key's ``spent_micro``). While ``settle_detail_params`` is False
  they are refused with PostgREST's 404 for an unknown signature (an older function).
  -> the balance as a JSON integer. Modelled
  on ``record_spend`` (usage_daily +1 request and +cost for every call, credit -bill), and
  idempotent on ``p_ref``: a replay returns the CURRENT balance and changes nothing. The
  real function is written by another lane; this is the behaviour the gateway relies on.

Stake allowance (lane s2; the real functions are written by the database lane, this is
the behaviour the gateway relies on):

- ``POST /rest/v1/rpc/link_wallet``  ``{"p_user", "p_coldkey", "p_msg", "p_sig"}``; a coldkey
  already linked to ANOTHER user answers 409 (unique violation), the same pair is a no-op.
- ``GET  /rest/v1/wallet_links``  ``select`` (``user_id``, ``coldkey``, ``verified_at``),
  ``order``, ``limit``, ``offset``.
- ``GET  /rest/v1/gateway_settlements``  ``ref=eq.<ref>``, ``select``: the stored settlement
  (``bill_micro`` is the part charged to credit, ``stake_micro`` the allowance's).
- ``GET  /rest/v1/stake_snapshots``  ``and=(day.gte.<d>,day.lte.<d>)``, ``limit``, ``offset``;
  rows carry ``stake_kind`` ('total' | 'locked').
- ``POST /rest/v1/stake_snapshots``  a list of rows; any (coldkey, day) already stored
  makes the whole insert answer 409 and write nothing.
- ``POST /rest/v1/rpc/grant_stake_allowance``  ``{"p_user", "p_day", "p_micro", "p_basis"}``
  -> that day's ``granted_micro``; the first grant for a (user, day) stands.
- ``POST /rest/v1/rpc/stake_allowance_state``  ``{"p_user"}`` -> exactly one row
  ``{"day", "granted_micro", "spent_micro", "remaining_micro"}`` for ``today`` (zeros
  with no grant).
- ``settle_request`` with ``p_tier = "stake"`` draws ``p_stake_micro`` from today's allowance
  and ``p_bill_micro`` from credit. A stake part over the remaining allowance answers 400
  with ``details: "insufficient_allowance"``; the bill part is applied even when the
  credit does not cover it (the balance can go negative; ``settle_request`` never raises
  ``insufficient_credit``). A stake-tier replay is the same settlement when user, cost,
  tier and key (``p_key_id``) match, whatever the amounts or their split; otherwise 400
  ``details: "replay_mismatch"`` (the database's rule, fugal-web PR #107).

Every ``/rest/v1`` call needs ``apikey`` and ``Authorization: Bearer`` equal to the service
key, else 401.

Failure injection: ``fail(path, status)`` makes every call to ``path`` answer ``status``;
``timeout(path)`` makes it raise ``httpx.ReadTimeout``; ``fail_all(status)`` and
``timeout_all()`` hit every endpoint; ``heal()`` clears them all.

Each request is recorded in ``calls`` as a ``Call`` (method, path, params, body, and
whether its credentials were accepted). Header values are NOT recorded, so a test can
print ``calls`` without leaking a key. ``calls_to(path)`` filters.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import httpx

from fugal_gateway.billing.supabase import SupabaseConfig

BASE_URL = "https://fake-project.supabase.test"
ANON_KEY = "anon-key-FAKE-not-a-secret-1111"
SERVICE_KEY = "service-key-FAKE-must-never-be-logged-2222"

AUTH_USER = "/auth/v1/user"
API_KEYS = "/rest/v1/api_keys"
BILL_TODAY = "/rest/v1/rpc/account_bill_today"
DETAIL_PARAMS = (
    "p_key_id",
    "p_model",
    "p_supplier",
    "p_supplier_class",
    "p_input_tokens",
    "p_output_tokens",
)
ACCOUNT_STATE = "/rest/v1/rpc/account_state"
PLATFORM_SPEND = "/rest/v1/rpc/platform_spend"
SETTLE_REQUEST = "/rest/v1/rpc/settle_request"
RECORD_DETAIL = "/rest/v1/rpc/record_settlement_detail"
LINK_WALLET = "/rest/v1/rpc/link_wallet"
GRANT_STAKE = "/rest/v1/rpc/grant_stake_allowance"
STAKE_STATE = "/rest/v1/rpc/stake_allowance_state"
WALLET_LINKS = "/rest/v1/wallet_links"
STAKE_SNAPSHOTS = "/rest/v1/stake_snapshots"
GATEWAY_SETTLEMENTS = "/rest/v1/gateway_settlements"
# What a link's verified_at reads as when a test did not set one: long before any snapshot.
OLD_LINK = "2026-01-01T00:00:00+00:00"


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    params: dict[str, str]
    body: Any
    authorized: bool


@dataclass
class _Key:
    id: str
    user_id: str
    key_hash: str
    revoked_at: str | None = None
    last_used_at: str | None = None
    preset: str | None = None
    spend_limit_micro: int | None = None
    spent_micro: int = 0
    spent_month: str | None = None  # first day of the UTC month the counter is for
    name: str = "Default"  # api_keys.name (not null, default 'Default')
    # api_keys.allowed_suppliers (2026-12-14): None is NULL (every supplier); a list is the
    # JSON array PostgREST returns for a text[].
    allowed_suppliers: list[Any] | None = None


@dataclass
class _Settlement:
    user_id: str
    cost_micro: int
    bill_micro: int
    tier: str
    stake_micro: int = 0


@dataclass
class FakeSupabase:
    anon_key: str = ANON_KEY
    service_key: str = SERVICE_KEY
    base_url: str = BASE_URL
    today: date = field(default_factory=lambda: datetime.now(UTC).date())

    users: dict[str, dict[str, Any]] = field(default_factory=dict)  # token -> user json
    expired: set[str] = field(default_factory=set)
    keys: dict[str, _Key] = field(default_factory=dict)  # key id -> row
    credit: dict[str, int] = field(default_factory=dict)  # user id -> credit_micro
    usage: dict[tuple[str, date], list[int]] = field(default_factory=dict)  # [reqs, cost]
    settlements: dict[str, _Settlement] = field(default_factory=dict)  # p_ref -> row
    details: dict[str, dict[str, Any]] = field(default_factory=dict)  # p_ref -> detail params
    # p_ref -> the Usage page's detail (record_settlement_detail), written once
    details_written: dict[str, dict[str, Any]] = field(default_factory=dict)
    bills: dict[tuple[str, date], int] = field(default_factory=dict)  # billed today (micro)
    key_settings_columns: bool = True  # api_keys has preset / spend_limit_micro / spent_micro
    key_suppliers_column: bool = True  # api_keys has allowed_suppliers (2026-12-14)
    # account_state returns purchased_ever (fugal-web 2026-12-04, starter credit) when True;
    # False models a database before it (the column absent: unknown, which the gateway
    # treats as never bought since 2026-12-05). ``purchased``: None, every user bought (the
    # default world is a paying customer's); a set, only those users.
    purchased_column: bool = True
    purchased: set[str] | None = None
    purchased_null: bool = False  # the column present, its value null
    settle_detail_params: bool = True  # settle_request takes the detail parameters
    # record_settlement_detail exists (2026-12-05, the Usage page's detail); False: an older
    # web database, which answers PostgREST's 404 for an unknown function.
    detail_function: bool = True
    # stake allowance
    links: dict[str, tuple[str, str, str]] = field(default_factory=dict)  # coldkey -> (u,msg,sig)
    # coldkey -> wallet_links.verified_at (ISO text); a link without one reads as verified
    # long before any snapshot (``OLD_LINK``).
    link_verified: dict[str, str] = field(default_factory=dict)
    snapshots: dict[tuple[str, date], tuple[int, int, str]] = field(default_factory=dict)
    grants: dict[tuple[str, date], tuple[int, Any]] = field(default_factory=dict)  # ->(micro,basis)
    stake_spent: dict[tuple[str, date], int] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    _fail: dict[str, int] = field(default_factory=dict)
    _timeout: set[str] = field(default_factory=set)
    _fail_all: int | None = None
    _timeout_all: bool = False

    ENDPOINTS = (
        AUTH_USER,
        API_KEYS,
        BILL_TODAY,
        ACCOUNT_STATE,
        PLATFORM_SPEND,
        SETTLE_REQUEST,
        RECORD_DETAIL,
        LINK_WALLET,
        GRANT_STAKE,
        STAKE_STATE,
        WALLET_LINKS,
        STAKE_SNAPSHOTS,
        GATEWAY_SETTLEMENTS,
    )

    # ------------------------------------------------------------------ setup

    def add_user(self, token: str, user_id: str, email: str = "") -> None:
        self.users[token] = {"id": user_id, "email": email, "user_metadata": {}}
        self.credit.setdefault(user_id, 0)

    def expire_token(self, token: str) -> None:
        self.expired.add(token)

    def add_api_key(
        self,
        plaintext: str,
        user_id: str,
        *,
        preset: str | None = None,
        spend_limit_micro: int | None = None,
        spent_micro: int = 0,
        spent_month: str | None = None,
        name: str = "Default",
        allowed_suppliers: list[Any] | None = None,
    ) -> str:
        key_id = f"key-{len(self.keys) + 1:04d}"
        digest = hashlib.sha256(plaintext.encode()).hexdigest()
        self.keys[key_id] = _Key(
            id=key_id,
            user_id=user_id,
            key_hash=digest,
            preset=preset,
            spend_limit_micro=spend_limit_micro,
            spent_micro=spent_micro,
            spent_month=spent_month,
            name=name,
            allowed_suppliers=allowed_suppliers,
        )
        self.credit.setdefault(user_id, 0)
        return key_id

    def revoke_key(self, key_id: str) -> None:
        self.keys[key_id].revoked_at = datetime.now(UTC).isoformat()

    def set_credit(self, user_id: str, micro: int) -> None:
        self.credit[user_id] = micro

    def set_usage(
        self, user_id: str, requests: int, cost_micro: int, day: date | None = None
    ) -> None:
        self.usage[(user_id, day or self.today)] = [requests, cost_micro]

    def add_link(self, user_id: str, coldkey: str, verified_at: str | None = None) -> None:
        self.links[coldkey] = (user_id, "", "")
        if verified_at is not None:
            self.link_verified[coldkey] = verified_at
        else:
            self.link_verified.pop(coldkey, None)

    def set_snapshot(
        self, coldkey: str, day: date, alpha_rao: int, block: int = 1, kind: str = "total"
    ) -> None:
        self.snapshots[(coldkey, day)] = (alpha_rao, block, kind)

    def set_allowance(
        self, user_id: str, granted_micro: int, spent_micro: int = 0, day: date | None = None
    ) -> None:
        d = day or self.today
        self.grants[(user_id, d)] = (granted_micro, {})
        self.stake_spent[(user_id, d)] = spent_micro

    def stake_remaining(self, user_id: str, day: date | None = None) -> int:
        d = day or self.today
        granted = self.grants.get((user_id, d), (0, None))[0]
        return granted - self.stake_spent.get((user_id, d), 0)

    # ------------------------------------------------------------------ failures

    def fail(self, path: str, status: int = 503) -> None:
        self._fail[path] = status

    def timeout(self, path: str) -> None:
        self._timeout.add(path)

    def fail_all(self, status: int = 503) -> None:
        self._fail_all = status

    def timeout_all(self) -> None:
        self._timeout_all = True

    def heal(self) -> None:
        self._fail.clear()
        self._timeout.clear()
        self._fail_all = None
        self._timeout_all = False

    # ------------------------------------------------------------------ wiring

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport())

    def config(self, **overrides: Any) -> SupabaseConfig:
        base: dict[str, Any] = {
            "url": self.base_url,
            "anon_key": self.anon_key,
            "service_key": self.service_key,
        }
        base.update(overrides)
        return SupabaseConfig(**base)

    def calls_to(self, path: str) -> list[Call]:
        return [c for c in self.calls if c.path == path]

    def balance(self, user_id: str) -> int:
        return self.credit.get(user_id, 0)

    # ------------------------------------------------------------------ handler

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        authorized = self._authorized(request, path)
        self.calls.append(Call(request.method, path, params, body, authorized))

        if self._timeout_all or path in self._timeout:
            raise httpx.ReadTimeout("fake supabase timeout", request=request)
        status = self._fail.get(path, self._fail_all)
        if status is not None:
            return _json(status, {"message": "injected failure"})
        if not authorized:
            return _json(401, {"message": "Invalid API key"})

        if path == AUTH_USER:
            return self._auth_user(request)
        if path == API_KEYS and request.method == "GET":
            return self._api_keys_get(params)
        if path == API_KEYS and request.method == "PATCH":
            return self._api_keys_patch(params, body)
        if path == BILL_TODAY and request.method == "POST":
            uid = (body or {}).get("p_user")
            return _json(200, self.bills.get((uid, self.today), 0))
        if path == ACCOUNT_STATE and request.method == "POST":
            return self._account_state(body or {})
        if path == PLATFORM_SPEND and request.method == "POST":
            return self._platform_spend()
        if path == SETTLE_REQUEST and request.method == "POST":
            return self._settle(body or {})
        if path == RECORD_DETAIL and request.method == "POST":
            return self._record_detail(body or {})
        if path == LINK_WALLET and request.method == "POST":
            return self._link_wallet(body or {})
        if path == GRANT_STAKE and request.method == "POST":
            return self._grant(body or {})
        if path == STAKE_STATE and request.method == "POST":
            return self._stake_state(body or {})
        if path == WALLET_LINKS and request.method == "GET":
            columns = params.get("select", "user_id,coldkey").split(",")
            rows = [
                {
                    c: {
                        "user_id": u,
                        "coldkey": ck,
                        "verified_at": self.link_verified.get(ck, OLD_LINK),
                    }[c]
                    for c in columns
                }
                for ck, (u, _, _) in sorted(self.links.items())
            ]
            return _json(200, _page(rows, params))
        if path == GATEWAY_SETTLEMENTS and request.method == "GET":
            return self._settlements_get(params)
        if path == STAKE_SNAPSHOTS and request.method == "GET":
            return self._snapshots_get(params)
        if path == STAKE_SNAPSHOTS and request.method == "POST":
            return self._snapshots_post(body)
        return _json(404, {"message": "not found"})

    def _authorized(self, request: httpx.Request, path: str) -> bool:
        apikey = request.headers.get("apikey", "")
        if path.startswith("/auth/v1/"):
            return apikey in (self.anon_key, self.service_key)
        bearer = request.headers.get("authorization", "")
        return apikey == self.service_key and bearer == "Bearer " + self.service_key

    def _auth_user(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if token in self.expired:
            return _json(403, {"code": 403, "error_code": "bad_jwt", "msg": "token expired"})
        user = self.users.get(token)
        if user is None:
            return _json(401, {"code": 401, "msg": "invalid JWT"})
        return _json(200, user)

    def _api_keys_get(self, params: dict[str, str]) -> httpx.Response:
        want = params.get("key_hash", "")
        by_id = params.get("id", "")
        if not want.startswith("eq.") and not by_id.startswith("eq."):
            return _json(400, {"message": "fake needs key_hash=eq. or id=eq."})
        columns = params.get("select", "id,user_id").split(",")
        settings = {"preset", "spend_limit_micro", "spent_micro", "spent_month"}
        if not set(columns) <= {"id", "user_id", "name", "allowed_suppliers"} | settings:
            return _json(400, {"code": "42703", "message": "column does not exist"})
        if settings & set(columns) and not self.key_settings_columns:
            return _json(400, {"code": "42703", "message": "column does not exist"})
        if "allowed_suppliers" in columns and not self.key_suppliers_column:
            return _json(400, {"code": "42703", "message": "column does not exist"})
        user = params.get("user_id", "")
        rows = [
            {c: {"user_id": k.user_id}.get(c, getattr(k, c)) for c in columns}
            for k in self.keys.values()
            if (k.key_hash == want[3:] if want else k.id == by_id[3:])
            and (not user or k.user_id == user[3:])
            and (params.get("revoked_at") != "is.null" or k.revoked_at is None)
        ]
        return _json(200, rows)

    def _api_keys_patch(self, params: dict[str, str], body: Any) -> httpx.Response:
        kid = params.get("id", "")[3:]
        if kid in self.keys and isinstance(body, dict):
            self.keys[kid].last_used_at = body.get("last_used_at")
        return httpx.Response(204)

    def _account_state(self, body: dict[str, Any]) -> httpx.Response:
        uid = body.get("p_user")
        if uid not in self.credit:
            return _json(200, [])
        reqs, cost = self.usage.get((uid, self.today), [0, 0])
        row: dict[str, Any] = {
            "credit_micro": self.credit[uid],
            "requests_today": reqs,
            "cost_micro_today": cost,
        }
        if self.purchased_column:
            bought = self.purchased is None or uid in self.purchased
            row["purchased_ever"] = None if self.purchased_null else bought
        return _json(200, [row])

    def _platform_spend(self) -> httpx.Response:
        today_cost = month_cost = today_reqs = 0
        for (_, day), (reqs, cost) in self.usage.items():
            if day == self.today:
                today_cost += cost
                today_reqs += reqs
            if (day.year, day.month) == (self.today.year, self.today.month):
                month_cost += cost
        return _json(
            200,
            [
                {
                    "cost_micro_today": today_cost,
                    "cost_micro_month": month_cost,
                    "requests_today": today_reqs,
                }
            ],
        )

    def _record_detail(self, body: dict[str, Any]) -> httpx.Response:
        """``record_settlement_detail(p_ref, p_user, p_detail)``: written once, beside the
        user's own settlement (``update ... where ref = p_ref and user_id = p_user and
        detail is null``); true when written."""
        if not self.detail_function:
            return _json(404, {"code": "PGRST202", "message": "function not found"})
        ref, uid, detail = body.get("p_ref"), body.get("p_user"), body.get("p_detail")
        if not isinstance(detail, dict):
            return _json(400, {"message": "detail must be a JSON object", "details": "bad_detail"})
        s = self.settlements.get(ref)
        if s is None or s.user_id != uid or ref in self.details_written:
            return _json(200, False)
        self.details_written[ref] = detail
        return _json(200, True)

    def _settle(self, body: dict[str, Any]) -> httpx.Response:
        ref, uid, tier = body.get("p_ref"), body.get("p_user"), body.get("p_tier")
        cost, bill = body.get("p_cost_micro"), body.get("p_bill_micro")
        ok = (
            isinstance(ref, str)
            and ref
            and isinstance(uid, str)
            and tier in ("free", "stake", "paid")
            and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (cost, bill))
        )
        detail = {k: v for k, v in body.items() if k in DETAIL_PARAMS}
        if detail and not self.settle_detail_params:
            return _json(404, {"code": "PGRST202", "message": "function not found"})
        kid = detail.get("p_key_id")
        if kid is not None and (kid not in self.keys or self.keys[kid].user_id != uid):
            return _err400("bad_key")  # lane A: the key must be one of the user's
        stake = body.get("p_stake_micro", 0) if tier == "stake" else 0
        if ok and not (isinstance(stake, int) and not isinstance(stake, bool) and stake >= 0):
            ok = False
        if not ok:
            return _json(400, {"code": "P0001", "message": "bad settle_request arguments"})
        if ref in self.settlements:  # replay: change nothing, report the current balance
            prev = self.settlements[ref]
            if tier == "stake" and (
                prev.user_id != uid
                or prev.cost_micro != cost
                or prev.tier != tier
                or self.details.get(ref, {}).get("p_key_id") != kid
            ):
                return _err400("replay_mismatch")
            return _json(200, self.balance(prev.user_id))
        if stake > 0 and stake > self.stake_remaining(uid):
            return _err400("insufficient_allowance")
        if stake > 0:
            key = (uid, self.today)
            self.stake_spent[key] = self.stake_spent.get(key, 0) + stake
        self.settlements[ref] = _Settlement(uid, cost, bill, tier, stake)
        if detail:
            self.details[ref] = detail
            key = self.keys.get(detail.get("p_key_id") or "")
            if key is not None:
                month = self.today.replace(day=1).isoformat()
                if key.spent_month != month:  # a new month: the counter starts again
                    key.spent_micro, key.spent_month = 0, month
                key.spent_micro += bill
        row = self.usage.setdefault((uid, self.today), [0, 0])
        row[0] += 1
        row[1] += cost
        if bill > 0:
            self.credit[uid] = self.credit.get(uid, 0) - bill
            self.bills[(uid, self.today)] = self.bills.get((uid, self.today), 0) + bill
        return _json(200, self.balance(uid))

    # ------------------------------------------------------------------ stake allowance

    def _link_wallet(self, body: dict[str, Any]) -> httpx.Response:
        uid, ck = body.get("p_user"), body.get("p_coldkey")
        msg, sig = body.get("p_msg"), body.get("p_sig")
        if not all(isinstance(v, str) and v for v in (uid, ck, msg, sig)):
            return _json(400, {"code": "P0001", "message": "bad link_wallet arguments"})
        held = self.links.get(ck)
        if held is not None and held[0] != uid:
            return _json(409, {"code": "23505", "message": "duplicate key value"})
        self.links[ck] = (uid, msg, sig)
        self.link_verified[ck] = datetime.now(UTC).isoformat()
        return httpx.Response(204)

    def _settlements_get(self, params: dict[str, str]) -> httpx.Response:
        """``gateway_settlements`` read by ``ref=eq.`` (service role), the columns asked."""
        ref = params.get("ref", "")
        if not ref.startswith("eq."):
            return _json(400, {"message": "fake needs ref=eq."})
        s = self.settlements.get(ref[3:])
        if s is None:
            return _json(200, [])
        columns = params.get("select", "ref").split(",")
        values = {
            "ref": ref[3:],
            "user_id": s.user_id,
            "cost_micro": s.cost_micro,
            "bill_micro": s.bill_micro,
            "tier": s.tier,
            "stake_micro": s.stake_micro,
        }
        return _json(200, [{c: values[c] for c in columns}])

    def _grant(self, body: dict[str, Any]) -> httpx.Response:
        uid, day, micro = body.get("p_user"), body.get("p_day"), body.get("p_micro")
        if not (
            isinstance(uid, str)
            and isinstance(day, str)
            and isinstance(micro, int)
            and not isinstance(micro, bool)
            and micro > 0
            and isinstance(body.get("p_basis"), dict)
        ):
            return _json(400, {"code": "P0001", "message": "bad grant arguments"})
        g = self.grants.setdefault((uid, date.fromisoformat(day)), (micro, body["p_basis"]))
        return _json(200, g[0])

    def _stake_state(self, body: dict[str, Any]) -> httpx.Response:
        uid = body.get("p_user")
        granted = self.grants.get((uid, self.today), (0, None))[0]
        spent = self.stake_spent.get((uid, self.today), 0)
        row = {
            "day": self.today.isoformat(),
            "granted_micro": granted,
            "spent_micro": spent,
            "remaining_micro": max(0, granted - spent),
        }
        return _json(200, [row])

    def _snapshots_get(self, params: dict[str, str]) -> httpx.Response:
        lo, hi = date.min, date.max
        rng = params.get("and", "")
        if rng.startswith("(") and rng.endswith(")"):
            for part in rng[1:-1].split(","):
                col, op, val = part.split(".", 2)
                if col == "day" and op == "gte":
                    lo = date.fromisoformat(val)
                elif col == "day" and op == "lte":
                    hi = date.fromisoformat(val)
        rows = [
            {"coldkey": ck, "day": d.isoformat(), "alpha_rao": a, "block": b, "stake_kind": k}
            for (ck, d), (a, b, k) in sorted(
                self.snapshots.items(), key=lambda kv: (kv[0][1], kv[0][0])
            )
            if lo <= d <= hi
        ]
        return _json(200, _page(rows, params))

    def _snapshots_post(self, body: Any) -> httpx.Response:
        rows = body if isinstance(body, list) else [body]
        keys = [(r["coldkey"], date.fromisoformat(r["day"])) for r in rows]
        if any(k in self.snapshots for k in keys) or len(set(keys)) != len(keys):
            return _json(409, {"code": "23505", "message": "duplicate key value"})
        for k, r in zip(keys, rows, strict=True):
            self.snapshots[k] = (r["alpha_rao"], r["block"], r["stake_kind"])
        return httpx.Response(201)


def _err400(detail: str) -> httpx.Response:
    return _json(400, {"code": "P0001", "message": "refused", "details": detail})


def _page(rows: list[dict[str, Any]], params: dict[str, str]) -> list[dict[str, Any]]:
    off = int(params.get("offset", "0"))
    lim = int(params.get("limit", str(len(rows))))
    return rows[off : off + lim]


def _json(status: int, obj: Any) -> httpx.Response:
    return httpx.Response(
        status, content=json.dumps(obj).encode(), headers={"content-type": "application/json"}
    )


# =========================================================================== lane s34
# Hotkey (wallet) accounts paid with gamma: ``credit_gamma``, ``settle_wallet_request``
# and the ``wallet_accounts`` table. Kept as a separate block (another lane adds RPCs to
# this file too): the base handler already records the call, applies failure injection
# and checks the service key, then answers 404 for paths it does not know; this wrapper
# takes over exactly those 404s for the three paths below.
#
# - ``POST /rest/v1/rpc/credit_gamma`` ``{"p_netuid", "p_service_hotkey",
#   "p_customer_hotkey", "p_new_total" (integer chain units, 10^9 per gamma), "p_block"}``
#   -> one row ``{"balance_micro", "credited_micro"}``. Compare-and-set per
#   (netuid, service, customer): a higher total credits ``new // 1000 - old // 1000``
#   microdollars (sub-microdollar remainders carry over) and creates the account if
#   needed; a total that is not higher credits 0; a higher total at an older block than
#   the cursor's raises (``stale_block``); a zero total creates no cursor and no account.
# - ``POST /rest/v1/rpc/settle_wallet_request`` ``{"p_ref", "p_hotkey", "p_cost_micro",
#   "p_bill_micro"}`` -> the balance. Idempotent on ``p_ref`` (a matching replay returns the
#   current balance). Raises (400 with a ``details`` code, as PostgREST reports a raising
#   function): ``no_account`` for an unknown hotkey, ``insufficient_credit`` for a bill
#   above the balance, ``ref_mismatch`` for a replay with other values.
# - ``GET /rest/v1/wallet_accounts`` filters ``hotkey=eq.``, ``select``, ``order=hotkey.asc``,
#   ``limit``, ``offset``.
#
# ``wallet_commit_then_timeout(path)`` makes the next call to ``path`` apply its effect and
# then raise ``httpx.ReadTimeout`` (a committed transaction whose reply was lost).

CREDIT_GAMMA = "/rest/v1/rpc/credit_gamma"
SETTLE_WALLET = "/rest/v1/rpc/settle_wallet_request"
WALLET_ACCOUNTS = "/rest/v1/wallet_accounts"
WALLET_ENDPOINTS = (CREDIT_GAMMA, SETTLE_WALLET, WALLET_ACCOUNTS)
_NOT_FOUND = json.dumps({"message": "not found"}).encode()


def _wallet_state(self: FakeSupabase) -> dict[str, Any]:
    st = self.__dict__.get("_wallet")
    if st is None:
        st = {
            "credit": {},  # hotkey -> credit_micro
            "totals": {},  # (netuid, service, customer) -> (total units, block)
            "settlements": {},  # ref -> (hotkey, cost, bill)
            "commit_then_timeout": set(),
        }
        self.__dict__["_wallet"] = st
    return st


def _set_wallet_credit(self: FakeSupabase, hotkey: str, micro: int) -> None:
    _wallet_state(self)["credit"][hotkey] = micro


def _wallet_balance(self: FakeSupabase, hotkey: str) -> int | None:
    return _wallet_state(self)["credit"].get(hotkey)


def _gamma_total(self: FakeSupabase, netuid: int, service: str, customer: str):
    return _wallet_state(self)["totals"].get((netuid, service, customer))


def _wallet_commit_then_timeout(self: FakeSupabase, path: str) -> None:
    _wallet_state(self)["commit_then_timeout"].add(path)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _raise(detail: str, message: str) -> httpx.Response:
    return _json(400, {"code": "P0001", "message": message, "details": detail})


def _credit_gamma(self: FakeSupabase, body: dict[str, Any]) -> httpx.Response:
    st = _wallet_state(self)
    netuid, svc, cust = (
        body.get("p_netuid"),
        body.get("p_service_hotkey"),
        body.get("p_customer_hotkey"),
    )
    block, total = body.get("p_block"), body.get("p_new_total")
    ok = (
        _is_int(netuid)
        and isinstance(svc, str)
        and svc
        and isinstance(cust, str)
        and cust
        and _is_int(block)
        and _is_int(total)
        and total >= 0
        and set(body)
        <= {"p_netuid", "p_service_hotkey", "p_customer_hotkey", "p_new_total", "p_block"}
    )
    if not ok:
        return _json(400, {"code": "P0001", "message": "bad credit_gamma arguments"})
    key = (netuid, svc, cust)
    old, old_block = st["totals"].get(key, (0, -1))
    credited = 0
    if total > old:
        if block < old_block:
            return _raise("stale_block", "higher total at an older block")
        credited = total // 1000 - old // 1000
        st["totals"][key] = (total, block)
        st["credit"][cust] = st["credit"].get(cust, 0) + credited
    return _json(200, [{"balance_micro": st["credit"].get(cust, 0), "credited_micro": credited}])


def _settle_wallet(self: FakeSupabase, body: dict[str, Any]) -> httpx.Response:
    st = _wallet_state(self)
    ref, hk = body.get("p_ref"), body.get("p_hotkey")
    cost, bill = body.get("p_cost_micro"), body.get("p_bill_micro")
    ok = (
        isinstance(ref, str)
        and ref
        and isinstance(hk, str)
        and hk
        and all(_is_int(v) and v >= 0 for v in (cost, bill))
    )
    if not ok:
        return _json(400, {"code": "P0001", "message": "bad settle_wallet_request arguments"})
    if ref in st["settlements"]:
        if st["settlements"][ref] != (hk, cost, bill):
            return _raise("ref_mismatch", "replay does not match")
        return _json(200, st["credit"].get(hk, 0))
    if hk not in st["credit"]:
        return _raise("no_account", "no account for this hotkey")
    have = st["credit"][hk]
    if bill > have:
        return _raise("insufficient_credit", "insufficient balance")
    st["settlements"][ref] = (hk, cost, bill)
    st["credit"][hk] = have - bill
    return _json(200, st["credit"][hk])


def _wallet_accounts(self: FakeSupabase, params: dict[str, str]) -> httpx.Response:
    credit = _wallet_state(self)["credit"]
    rows = sorted(credit.items())
    want = params.get("hotkey")
    if want is not None:
        if not want.startswith("eq."):
            return _json(400, {"message": "fake needs hotkey=eq."})
        rows = [r for r in rows if r[0] == want[3:]]
    offset, limit = int(params.get("offset", "0")), params.get("limit")
    rows = rows[offset:] if limit is None else rows[offset : offset + int(limit)]
    cols = (params.get("select") or "hotkey,credit_micro").split(",")
    full = [{"hotkey": hk, "credit_micro": c} for hk, c in rows]
    return _json(200, [{k: r[k] for k in cols if k in r} for r in full])


_base_handler = FakeSupabase.handler


def _handler_with_wallet(self: FakeSupabase, request: httpx.Request) -> httpx.Response:
    resp = _base_handler(self, request)
    path = request.url.path
    if path not in WALLET_ENDPOINTS or resp.status_code != 404 or resp.content != _NOT_FOUND:
        return resp
    body = json.loads(request.content) if request.content else {}
    if path == CREDIT_GAMMA and request.method == "POST":
        out = _credit_gamma(self, body or {})
    elif path == SETTLE_WALLET and request.method == "POST":
        out = _settle_wallet(self, body or {})
    elif path == WALLET_ACCOUNTS and request.method == "GET":
        out = _wallet_accounts(self, dict(request.url.params))
    else:
        return resp
    pending = _wallet_state(self)["commit_then_timeout"]
    if path in pending:
        pending.discard(path)
        raise httpx.ReadTimeout("fake supabase: committed, reply lost", request=request)
    return out


FakeSupabase.handler = _handler_with_wallet  # type: ignore[method-assign]
FakeSupabase.set_wallet_credit = _set_wallet_credit  # type: ignore[attr-defined]
FakeSupabase.wallet_balance = _wallet_balance  # type: ignore[attr-defined]
FakeSupabase.gamma_total = _gamma_total  # type: ignore[attr-defined]
FakeSupabase.wallet_commit_then_timeout = _wallet_commit_then_timeout  # type: ignore[attr-defined]
