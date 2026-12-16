# Stake credits and gamma payments: operations

For the owner. Four features, each off until you switch it on. With every switch off the
gateway behaves exactly as it did before this build (the stage 1 tests run unchanged
against it). Code: `fugal_gateway/handlers/credits.py` (wiring and control jobs),
`fugal_gateway/handlers/wallet.py` (routes and signed-request checks), the `CREDITS_ENV`
block in `fugal_gateway/config.py`.

These features sit on top of miner supply (`docs/MINERS_OPERATIONS.md`) and share three
things with it: the chain reader, the control process's port, and its `/health`. Each is
described once below and the two guides say the same thing about it.

**Who can be served by a miner.** A request for a named model paid from the stake
allowance can, and so can a hotkey-signed request paid from its gamma-funded account: both
are paid requests, the miner's earning goes into the journal row and into the epoch ledger
exactly as for paid credit (scaled by what was collected). A free-tier request never
reaches a miner, with or without these features, and neither does a router pick
(`fugal/auto`, or a model name the catalog does not list). This is what lets staking pay
for inference in alpha.

## What each feature does

**Hotkey requests** (`FUGAL_GATEWAY_HOTKEY_REQUESTS`, serve). A customer who has spent
gamma at our service hotkey signs each request with that hotkey (`btauth/1`), naming our
service hotkey as the receiver, and is billed from that hotkey's prepaid account. No free
tier. When the account is empty the gateway does one quick chain read for that hotkey
(rate limited) before refusing, so a customer whose spend just finalized is served at once.
It also serves `GET /services.json` and `GET /v1/wallet/balance`.

**Gamma reader** (`FUGAL_GATEWAY_GAMMA_READER`, control). Every minute it reads, at one
finalized block, how much gamma each known customer has spent at our service hotkey and
credits the growth to their account (1 gamma = $1). A chain or database failure credits
nothing that run; the next run catches up, and a total is never credited twice.

**Stake allowance** (`FUGAL_GATEWAY_STAKE_ALLOWANCE`, serve and control). Signed-in users
can link a Bittensor coldkey to their account, and a user with an allowance for today
spends it after their free answers and before their paid credit. `GET /v1/me` gains a
`stake_allowance` object. A charge bigger than what is left of the allowance is split:
the rest comes from paid credit.

**Money: what is reserved and what is collected.** Every request goes through the same
exposure check as a session or API-key request (`docs/CONTRACTS.md` section 2a): before any
supplier is called its reservation (prompt plus `max_tokens` at the model's price, a
miner route at retail; a named model without `max_tokens` at 4096; a router request without
`max_tokens` at its entry's statistical bound, `docs/CONTRACTS.md` section 2a) must fit,
else 402. For a stake-tier request what can pay is today's remaining allowance plus the
paid credit; for a hotkey, its wallet balance. A router request without `max_tokens` is
sent with its entry's own budget and its reservation is a statistical bound, not a worst
case: an answer past it is charged in full. For a stake-tier request the excess comes from
credit and may run the balance into debt (collected down to zero, the miner part scaled);
for a hotkey whose wallet cannot cover it the wallet settle is refused (REJECTED, nothing
collected, nothing earned). Without that hold a hotkey request could cost more than the wallet holds, and
`settle_wallet_request` refuses to go below zero, so a miner who did the work would go
unpaid. What a miner earns follows what was collected: the stake part of a charge is
always collected, the paid part only down to a zero balance, and a wallet settle collects
in full or is refused (REJECTED, nothing collected). A free-tier user with an allowance
who names a model (the free tier is the router only) is paid from the allowance first,
then credit. The allowance is therefore read on every request while the pilot is on.

**Stake grants** (`FUGAL_GATEWAY_STAKE_GRANTS`, control). Once per UTC day it records the
stake of every linked coldkey at one finalized block, then shares the day's budget between
users in proportion to their eligible stake, capped per user. A chain failure writes no
snapshot and grants nothing; the job tries again at its next check the same day.

## Environment variables

All are listed by `fugal-gateway env`. "Both" means set it identically for `serve` and
`control`.

| Variable | Process | Default | Meaning |
|---|---|---|---|
| `FUGAL_GATEWAY_HOTKEY_REQUESTS` | both | 0 | switch: hotkey-signed requests. Control needs it to settle hotkey rows the reconciler replays |
| `FUGAL_SERVICE_HOTKEY` | both | none | our service hotkey (ss58). Required with hotkey requests (serve) and the gamma reader |
| `FUGAL_GAMMA_PREVIOUS_HOTKEYS` | both | none | service hotkeys used before a swap: still read and credited, listed in `/services.json`, never accepted as a receiver |
| `FUGAL_NETUID` | both | 70 | the subnet whose gamma is read |
| `FUGAL_GATEWAY_PUBLIC_URL` | serve | none | e.g. `https://fugalai.com`; the urls inside `/services.json`. Required with hotkey requests |
| `FUGAL_BTAUTH_MAX_AGE_S` | serve | 10 | oldest signed request accepted |
| `FUGAL_BTAUTH_SKEW_S` | serve | 2 | how far ahead of our clock a signed nonce may be |
| `FUGAL_GAMMA_REFRESH_COOLDOWN_S` | serve | 10 | per hotkey, at most one on-demand chain read this often |
| `FUGAL_GATEWAY_GAMMA_REFRESH_PER_MIN` | serve | 60 | on-demand chain reads per minute, all hotkeys together (0: no global limit) |
| `FUGAL_GATEWAY_GAMMA_READER` | control | 0 | switch: the gamma reader |
| `FUGAL_GATEWAY_GAMMA_INTERVAL_S` | control | 60 | seconds between gamma reader runs |
| `FUGAL_GATEWAY_STAKE_ALLOWANCE` | both | 0 | switch: stake tier, wallet-link routes, `/v1/me` fields. Control needs it to settle stake-tier rows |
| `FUGAL_WALLET_LINK_SECRET` | serve | random | signs wallet-link challenges. Set it: when unset, a restart voids challenges users are in the middle of signing. A secret: never print it |
| `FUGAL_WALLET_LINK_TTL_S` | serve | 600 | how long a challenge stays valid |
| `FUGAL_SITE_HOST` | serve | fugalai.com | the site named in the message users sign |
| `FUGAL_GATEWAY_STAKE_GRANTS` | control | 0 | switch: daily snapshot and grant |
| `FUGAL_GATEWAY_STAKE_GRANT_CHECK_S` | control | 900 | how often the job checks whether today is done |
| `FUGAL_STAKE_BUDGET_DAY_USD` | control | 0 | dollars shared out per UTC day (0 grants nothing; the job refuses to start) |
| `FUGAL_STAKE_PER_USER_CAP_USD` | control | 1 | most one user is granted per day |
| `FUGAL_STAKE_MIN_ALPHA` | control | 1 | least eligible stake that earns a grant |
| `FUGAL_STAKE_LOCKED_ONLY` | control | 0 | count only conviction-locked stake |
| `FUGAL_STAKE_NETUID` | control | 70 | the subnet whose stake counts |

Three variables are declared with miner supply and read here too (they are listed once,
in the miner block of `fugal-gateway env`, and described in `docs/MINERS_OPERATIONS.md`
section 2):

| Variable | Process | Default | What it means for these features |
|---|---|---|---|
| `FUGAL_GATEWAY_CHAIN_NETWORK` | both | none here | The chain to read: a bittensor network name (`finney`) or a `ws://` URL. **Required** for hotkey requests (serve), and for the gamma reader and the grant job in a control process that runs without miner supply. With miner supply on, control's credit jobs use the miner side's reader, whose network defaults to `finney` |
| `FUGAL_GATEWAY_CHAIN` | both | `substrate` | `substrate` is the real reader. `fake` is for tests; the command line refuses it |
| `FUGAL_GATEWAY_REGISTRY_HOST`, `FUGAL_GATEWAY_REGISTRY_PORT` | control | `127.0.0.1`, `8091` | The control port, where control serves its `/health` (see "Reading the control `/health`") |

### The chain reader

There is one chain reader in the gateway, the one miner supply uses
(`fugal_gateway/chain/substrate.py`, built only by `control.connect_chain`). It is chosen
by `FUGAL_GATEWAY_CHAIN` and `FUGAL_GATEWAY_CHAIN_NETWORK` and nothing else.
`FUGAL_GATEWAY_CHAIN_READER` (a `module:function` hook in an earlier build of these
features) is gone: a start with it set is refused, so nobody believes a reader of their
own is in use.

- **Control, miner supply on.** The gamma reader and the grant job read through the very
  reader the registry and the finalizer use: one connection, one genesis check, one
  `chain` block in `/health`.
- **Control, miner supply off.** The credit jobs build that same reader themselves, at
  their first read. A chain that is down at start does not stop control: the reconciler
  runs, and each credit job reports the failure and tries again at its next interval.
- **Serve, hotkey requests on.** The on-demand read builds it the same way, at the first
  read. Why serve needs the chain at all: the on-demand read after a no-credit answer is
  the only thing that discovers a NEW customer (it creates their account row); the
  control reader then covers every hotkey that has a row. While the chain is unreachable
  a new payer gets 402 and nothing else is affected.

The reader needs the `bittensor==10.5.0` package in the environment of every process that
builds it: control (as for miner supply), and **serve when hotkey requests are on**. Both
`--check` commands print a note when it is missing. The credit reads are taken at the
finalized head, so any node will do; with miner supply on the shared reader must be an
archive node, as the miner guide says.

Three variables name a subnet: `FUGAL_NETUID` (gamma), `FUGAL_STAKE_NETUID` (stake) and
miner supply's `FUGAL_GATEWAY_NETUID`. All default to 70. If the features that are on name
different subnets, `--check` prints a note; it does not refuse.

### What `--check` validates

Both `fugal-gateway serve --check` and `fugal-gateway control --check` validate all of
this and stop with a sentence (exit 2) on a problem, for example: hotkey requests on with
no service hotkey; hotkey requests on with no chain network; the gamma reader or grants on
in a control process with neither miner supply nor a chain network; grants on with a zero
budget; `FUGAL_GATEWAY_CHAIN=fake`; `FUGAL_GATEWAY_CHAIN_READER` still set; the control
port equal to the buyer port. The check does not connect the credit features' reader
(with miner supply on, `control --check` connects the miner side's, as before).

## Order to switch things on

1. **Database first.** Apply the schema on branch `feat/credits-schema` in the site repo
   (`fugal-web`): tables `wallet_accounts`, `wallet_links`, `stake_snapshots` (with its
   `stake_kind` column), functions `credit_gamma`, `settle_wallet_request`,
   `link_wallet`, `grant_stake_allowance`, `stake_allowance_state`, and `settle_request`
   accepting `p_tier = 'stake'` with `p_stake_micro`. Check: calling
   `stake_allowance_state` for any user id returns exactly one row of zeros.
2. **Stake allowance.** Set `FUGAL_GATEWAY_STAKE_ALLOWANCE=1` (and
   `FUGAL_WALLET_LINK_SECRET`) for both processes. Restart **control first**, then serve.
   Users can now link wallets; nobody has an allowance yet, so spending is unchanged.
3. **Stake grants.** In control: `FUGAL_GATEWAY_STAKE_GRANTS=1`, the budget, the cap, and
   `FUGAL_GATEWAY_CHAIN_NETWORK` unless miner supply is on there. `control --check`, then
   restart control. The first grants appear on the fourth day (the rule needs four days of
   snapshots in the last seven).
4. **Hotkey requests.** Set `FUGAL_GATEWAY_HOTKEY_REQUESTS=1` and `FUGAL_SERVICE_HOTKEY`
   for both processes; for serve also `FUGAL_GATEWAY_PUBLIC_URL`,
   `FUGAL_GATEWAY_CHAIN_NETWORK` and the `bittensor` package. Restart control first (so it
   can settle hotkey rows), then serve. Check `GET /services.json` (200,
   `Access-Control-Allow-Origin: *`) and that a request signed by a test hotkey that never
   spent anything gets 402, not 401.
5. **Gamma reader.** In control: `FUGAL_GATEWAY_GAMMA_READER=1`. Restart control and
   watch its log for `gamma run at block ...` lines, or `jobs.gamma-credit` in its
   `/health`.
6. **The chain steps below**, which are yours alone.

## Owner-only chain steps (not part of this build)

Nothing in the gateway sends a transaction. These two are done by you, with your keys:

**Enabling gamma on the subnet.** Before: the chain runtime is at a version that has gamma
(subtensor v493 or later, `docs/guides/gamma.mdx`); the gamma reader is running in control
against that chain and its runs report no error (it reads zero totals until someone
spends); `FUGAL_NETUID` is 70.

**Publishing the service document's url on chain** (`set-service` under the service
hotkey, `docs/guides/services.mdx`). Before: steps 4 and 5 above are live;
`https://<public url>/services.json` answers 200 from outside, with
`Access-Control-Allow-Origin: *`; its `publishers` lists netuid 70 with exactly the hotkey
you are publishing under (plus any previous ones); its `balance` url answers a signed
request; a small real spend from a test hotkey is credited within a minute and then
served. Customers spend only at hotkeys the document lists, so after a hotkey swap, put
the old hotkey in `FUGAL_GAMMA_PREVIOUS_HOTKEYS` before you publish under the new one.

## Reading the control `/health`

`fugal-gateway control` always serves `GET /health` on the control port,
`http://127.0.0.1:8091/health` by default (`FUGAL_GATEWAY_REGISTRY_HOST`,
`FUGAL_GATEWAY_REGISTRY_PORT`), whether or not miner supply is on. With miner supply on
the same port also carries the miner registry's API; with it off, `/health` is the only
route. Read it on the box (`curl 127.0.0.1:8091/health`); do not proxy it.

On a loopback bind the listener accepts a request only if its `Host` header names
loopback or a host listed in `FUGAL_GATEWAY_ALLOW_HOSTS` (the same rule, and the same
variable, as the buyer API); anything else is a 403.

`status`, `jobs` and `journal` are as the miner guide describes them (section 8). The
credit jobs appear in `jobs` beside every other job, under the names `gamma-credit` and
`stake-grants`, each with `last_run_at`, `last_run_age_s`, `last_error` and the rest. A
credit run that could not finish has `last_error` `CreditJobSkipped` and makes `status`
`degraded` until its next clean run. While a credit job is on there is also a `credits`
block (absent otherwise):

| Field | Meaning |
|---|---|
| `credits.chain.shared` | true: the jobs read through the miner side's reader (its details are in the top-level `chain` block). false: they built their own |
| `credits.chain.network`, `connected` | Own reader only: the network setting, and whether the first connection has been made |
| `credits.gamma_reader` | The last gamma run, null before the first: `block` (the finalized block read), `customers_read`, `credited` and `credited_micro` (accounts and microdollars credited that run), `failed` (credit calls that failed; retried next run) and `skipped` (why the run credited nothing, e.g. `chain unavailable`, `ledger unavailable`; null for a normal run) |
| `credits.stake_grants.done_day` | The UTC day whose grants are complete; null until today's run has finished |
| `credits.stake_grants.last` | The last grant run: `day`, `ok`, `users` (with a linked coldkey), `qualifying`, `granted`, `granted_micro`, `failed`, and `reason` (why nothing or not everything was granted) |

No hotkey, coldkey, user id or key appears in it.

## Daily budget and per-user cap

Each user's grant for a day is
`min(per-user cap, daily budget x user's eligible stake / total eligible stake)`, rounded
down to a microdollar. Eligible stake is the smallest amount a coldkey held across the
days of the last seven that have a snapshot (at least four), so stake borrowed for a day
earns nothing. Unused budget is not shared out again, and an unspent allowance lapses at
00:00 UTC.

*Illustration with made-up round numbers:* budget $10 a day, cap $2. Three linked users
with eligible stake 6,000, 3,000 and 1,000 alpha (total 10,000).

| User | Share of stake | Share of budget | Grant |
|---|---|---|---|
| A | 60% | $6.00 | $2.00 (capped) |
| B | 30% | $3.00 | $2.00 (capped) |
| C | 10% | $1.00 | $1.00 |

$5.00 is granted, so the cap, not the budget, binds here; the most the day can ever cost
is the budget. If C then makes requests costing $0.40, $0.60 of C's allowance is left
for the day; a $0.80 request after that takes $0.60 from the allowance and $0.20 from
paid credit, settled once.

## Turning a feature off

Unset its switch and restart the process(es) it applies to. Nothing in the database is
deleted: balances, links, snapshots and grants stay, and switching it on again resumes.

- **Hotkey requests.** Remove the service url from chain first, so nobody spends gamma at
  a service that will refuse them. Then signed requests are treated as having no
  credential (401) and `/services.json` and `/v1/wallet/balance` answer 404.
- **Stake allowance.** The stake tier is skipped (free, then paid) and the link routes
  answer 404.
- **Before switching a feature off in control**, check that `/health` shows
  `journal.unsettled` at 0: a hotkey or stake-tier request still waiting to settle is
  kept (never refused) and settles once the feature is on again, but it is not billed
  while it is off.
- **Grants / gamma reader.** The job stops at the next restart. Today's grant stays
  spendable until midnight UTC; gamma spent meanwhile is credited when the reader runs again.

## Routes and error bodies

Every error keeps the contract's envelope, `{"error": {"message", "type"}}`, with nothing
added. Each new failure also sends a machine-readable reason in the response header
`X-Fugal-Error-Code`.

| Route | Credential | 200 body |
|---|---|---|
| `GET /services.json` | none | the service document (`services.mdx`), `Access-Control-Allow-Origin: *` |
| `GET /v1/wallet/balance` | btauth/1 | `{"hotkey", "service_hotkey", "account", "credit_micro", "credit_usd"}` |
| `POST /v1/wallet/link/challenge` | browser session | `{"message", "nonce", "coldkey", "expires_at", "btcli_command"}` |
| `POST /v1/wallet/link/verify` | browser session | `{"linked": true, "coldkey", "user_id"}` |
| `GET /v1/me` | as before | as before, plus `stake_allowance`: `{"day", "granted_usd", "spent_usd", "remaining_usd", "resets"}`, or null if unreadable |

| Status | `type` | `X-Fugal-Error-Code` | When |
|---|---|---|---|
| 401 | `authentication_error` | `btauth_malformed` | a btauth header missing or unparseable, or a scheme other than sr25519 |
| 401 | `authentication_error` | `btauth_wrong_receiver` | not addressed to our service hotkey (including unbound, and a previous hotkey) |
| 401 | `authentication_error` | `btauth_stale` | nonce older than `FUGAL_BTAUTH_MAX_AGE_S` or too far ahead |
| 401 | `authentication_error` | `btauth_bad_signature` | signature does not verify over this method, path, body and nonce |
| 401 | `authentication_error` | `btauth_replayed` | this hotkey and nonce were already used |
| 401 | `authentication_error` | `btauth_required` | `/v1/wallet/balance` without a signature |
| 503 | `service_error` | `btauth_busy` | the replay store is full; retry shortly |
| 400 | `invalid_request_error` | `body_too_large` | a signed body over 1 MB |
| 402 | `insufficient_credit` | (none) | a hotkey with no credit, after the on-demand read |
| 402 | `insufficient_credit` | (none) | the request's worst case (prompt plus `max_tokens` at the model's price) does not fit in the wallet balance (hotkey) or the allowance plus credit (stake tier) left after the account's running requests; lower `max_tokens` or add credit |
| 429 | `rate_limit_error` | (none) | the account already has 8 answers running; or the address has had 20 credentials refused in a minute (a hotkey signature that fails counts as one) or has 4 checks running |
| 503 | `service_error` | (none) / `ledger_unavailable` | the wallet ledger could not be read (answer route / balance route) |
| 401 | `authentication_error` | `sign_in` | link route without a session |
| 403 | `permission_error` | `session_only` | link route with an API key |
| 429 | `rate_limit_error` | `rate_limited` | more than 20 link calls a minute for one user |
| 400 | `invalid_request_error` | `bad_address`, `bad_challenge`, `wrong_coldkey`, `expired`, `bad_signature`, `replayed`, `link_refused` | the link request is wrong; the message says how |
| 403 | `permission_error` | `wrong_user` | a challenge issued to another account |
| 409 | `invalid_request_error` | `coldkey_taken` | the coldkey is linked to another account |
| 503 | `service_error` | `ledger_unavailable`, `auth_unavailable` | the database or sign-in could not be reached |

A request carrying an `Authorization` or `x-api-key` credential is authenticated by that
credential alone, whatever `X-Bittensor-*` headers it also carries.

**Browser clients.** For an origin listed in `FUGAL_CORS_ORIGINS`, the preflight answer
allows the six `X-Bittensor-*` request headers and `X-Fugal-Supply` / `X-Fugal-Providers`
beside the credential headers, so a web page on that origin can send signed requests, and
answers expose `X-Fugal-Cost-USD`, `X-Fugal-Model-Fallback`, `X-Fugal-Error-Code` and
`X-Request-Id` to its scripts. An origin that is not listed gets none of this.
`/services.json` itself is readable from any origin.
