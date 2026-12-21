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

**Miners only (tokenomics v8, 2026-12-19).** The other way round holds too: a request paid
from the stake allowance, and every hotkey-signed request, is served by subnet miners
**only**, never by a supplier Fugal pays dollars for (an allowance is free to the user and
gamma was burned on chain, so neither may turn into company cash spent upstream). The
answer path keeps only miner routes for them before anything is reserved
(`handlers/answer.py` `miners_only_rail`); a miner that fails is followed by another miner,
never by another supplier. What happens when no miner can serve:

| Payer | Miner route left | No miner route left |
|---|---|---|
| Stake allowance, named model | served by a miner priced below Fugal's cheapest route for the model (the cheapest-route guard, below), paid from the allowance (then credit; never credit for an account that never bought any) | paid tier over every route if the account has any credit; else 402 `allowance_needs_miner` |
| Stake allowance, the lockers' switch closed, or the last minutes before 00:00 UTC | | as "no miner route left" (midnight: 402 `allowance_midnight` with Retry-After when there is no credit) |
| Card credit or hotkey, the buyers' switch closed | | served by Fugal's routes; a hotkey gets the 503 `hotkey_needs_miner` |
| Stake allowance, miners left but the reservation cannot hold them | | paid tier over the other routes if the account has credit (else the ordinary 402) |
| Stake allowance, `fugal/auto` | never uses the allowance: paid tier if the account has credit, else 402 `allowance_not_for_router` | same |
| Hotkey (gamma), named model | served by a miner | miners serve the model but none is usable now: 503 `hotkey_needs_miner` (retry); no miner serves it: 400 `hotkey_no_miner_for_model` |
| Hotkey (gamma), `fugal/auto` | 400 `router_not_for_hotkey`, before the router runs | same |
| Card credit, free tier | unchanged | unchanged |

The allowance never makes an account worse off than having none: whenever it cannot pay, the
request goes on exactly as a paid request would. An account that has never bought credit
may spend its ALLOWANCE at miners (owner decision 2026-12-19: the lock is enough), but its
starter credit still never reaches a miner (`docs/MINERS_OPERATIONS.md` section 11): such a
request is allowance-only (below). A hotkey account counts as having bought credit. The
wallet is never charged for a refused hotkey request.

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

**Stake grants** (`FUGAL_GATEWAY_STAKE_GRANTS`, control; tokenomics v8 rule 1). Once per
UTC day, within about a minute of 00:00 UTC, it takes one finalized block and reads at it
the day's miner pool, `TotalAlphaStaked`, every lock pointed at the subnet owner's hotkey
and the stake of Fugal Labs' own wallets (`FUGAL_OWNER_COLDKEYS` and the chain's subnet
owner). Only when every read succeeded does it store the day record (control's local file
`<FUGAL_GATEWAY_MINERS_DIR>/lock_records.sqlite`), insert one `stake_snapshots` row per
linked coldkey (`stake_kind = 'locked'`, its lock pointed at the owner hotkey) and grant
each user a share of the day's pool (see "The daily allowance" below). A failed read writes
nothing; the job tries again at its next check with a fresh block. It needs miner supply
on in the same control process: the pool is read through the miner side's reader.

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
| `FUGAL_GATEWAY_STAKE_GRANTS` | control | 0 | switch: daily lock snapshot and grant. Needs `FUGAL_GATEWAY_MINERS=1` and `FUGAL_OWNER_COLDKEYS` |
| `FUGAL_GATEWAY_STAKE_GRANT_CHECK_S` | control | 60 | how often the job checks whether today is done (the snapshot lands within about this long of 00:00 UTC) |
| `FUGAL_OWNER_COLDKEYS` | control | none | Fugal Labs' own coldkeys, comma-separated SS58: excluded from public alpha and from every user's lock (the chain's subnet owner is always added). Required with the grant job |
| `FUGAL_STAKE_MIN_ALPHA` | control | 1 | least alpha locked to the owner hotkey that earns a grant |
| `FUGAL_STAKE_NETUID` | control | 70 | the subnet whose locks count |
| `FUGAL_GATEWAY_DEMAND_FEE` | both | 0 | switch: rule 2, the demand fee (see "The demand fee"). Control computes `u` from its per-epoch lock records (the switch opens that store even with the lock off; the snapshot stays version 4) and writes it into `FUGAL_GATEWAY_MINERS_DIR`, so control needs `FUGAL_GATEWAY_MINERS=1`; serve reads it from that directory. Off: no fee, today's prices exactly |
| `FUGAL_DEMAND_WINDOW_EPOCHS` | control | 140 | closed epochs `u` is measured over (seven days of 72-minute epochs) |
| `FUGAL_FEE_CEILING_BPS` | serve (and control, for the feed) | 5000 | the fee's ceiling: the share of the gap between a route's cost and the official price buyers pay at full demand (rule 2's one half). 0 to 9999 |
| `FUGAL_CARD_FEE_BPS` | serve | 0 | the card share: a card-funded request's cost becomes `ceil(cost / (1 - c))`, never above the official price. 0 changes nothing (decided 0 at launch). Hotkey wallets and the stake tier never pay it. 0 to 9999 |
| `FUGAL_GATEWAY_TOKENOMICS_FEED` | both | 0 | switch: the public counts feed `GET /v1/tokenomics/live` (see "The public tokenomics feed"). Control writes it, so control needs `FUGAL_GATEWAY_MINERS=1` and `FUGAL_GATEWAY_STAKE_GRANTS=1`; serve reads it from `FUGAL_GATEWAY_MINERS_DIR`, so serve needs `FUGAL_GATEWAY_MINERS=1` and that directory. Off: the route answers 404 and nothing is written |

The pilot's `FUGAL_STAKE_BUDGET_DAY_USD`, `FUGAL_STAKE_PER_USER_CAP_USD` and
`FUGAL_STAKE_LOCKED_ONLY` are removed (the v8 grant is a share of the miner pool, with no
budget or cap). Still set while a stake feature is on, they stop the start with a sentence
naming them.

Three variables are declared with miner supply and read here too (they are listed once,
in the miner block of `fugal-gateway env`, and described in `docs/MINERS_OPERATIONS.md`
section 2):

| Variable | Process | Default | What it means for these features |
|---|---|---|---|
| `FUGAL_GATEWAY_CHAIN_NETWORK` | both | none here | The chain to read: a bittensor network name (`finney`) or a `ws://` URL. **Required** for hotkey requests (serve), and for the gamma reader in a control process that runs without miner supply (the grant job always runs with miner supply). With miner supply on, control's credit jobs use the miner side's reader, whose network defaults to `finney` |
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
- **Control, miner supply off.** The gamma reader builds that same reader itself, at its
  first read (the grant job cannot run here: it needs the miner side's reader, the only one
  that reads the pool). A chain that is down at start does not stop control: the reconciler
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
in a control process with neither miner supply nor a chain network; grants on without
miner supply or without `FUGAL_OWNER_COLDKEYS`; a removed pilot setting still set;
`FUGAL_GATEWAY_CHAIN=fake`; `FUGAL_GATEWAY_CHAIN_READER` still set; the control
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
3. **Stake grants.** In control (with miner supply on there): `FUGAL_GATEWAY_STAKE_GRANTS=1`
   and `FUGAL_OWNER_COLDKEYS`. `control --check`, then restart control. The first grants
   are made at the next check (today's snapshot, if none is stored yet); a wallet linked
   after a day's snapshot earns from the next day. `python -m tools.check_lock_reads`
   prints the chain values the job reads, to compare with an explorer.
4. **Hotkey requests.** Set `FUGAL_GATEWAY_HOTKEY_REQUESTS=1` and `FUGAL_SERVICE_HOTKEY`
   for both processes; for serve also `FUGAL_GATEWAY_PUBLIC_URL`,
   `FUGAL_GATEWAY_CHAIN_NETWORK` and the `bittensor` package. Restart control first (so it
   can settle hotkey rows), then serve. Check `GET /services.json` (200,
   `Access-Control-Allow-Origin: *`) and that a request signed by a test hotkey that never
   spent anything gets 402, not 401.
5. **Public tokenomics feed (optional).** After step 3 has stored a day record, set
   `FUGAL_GATEWAY_TOKENOMICS_FEED=1` for both processes. `control --check` and
   `serve --check`, then restart control, then serve. Check `jobs.tokenomics-feed` in the
   control `/health` (no `last_error`) and `GET /v1/tokenomics/live` (200; 404 until the
   first file is written, and for up to 30 s after it, while serve's cache of "no file"
   lasts).
6. **The demand fee (optional; rule 2).** Upgrade both processes first (either order: an
   older serve ignores the file, and a newer serve with no file uses `u = 0`). Then set
   `FUGAL_GATEWAY_DEMAND_FEE=1` in control (`control --check`, restart): after its next
   finalizer tick `<FUGAL_GATEWAY_MINERS_DIR>/demand_u.json` exists and the control
   `/health` shows `demand_fee` with no `last_error`. Then set it in serve (`serve
   --check`, restart): the operator `/health` shows `demand_fee.source: "file"`. With
   `FUGAL_GATEWAY_TOKENOMICS_FEED` on, the feed's `buyers_pool_usage_u` and
   `demand_fee_share` fill in. It computes to 0 until buyers use miner routes.
7. **Gamma reader.** In control: `FUGAL_GATEWAY_GAMMA_READER=1`. Restart control and
   watch its log for `gamma run at block ...` lines, or `jobs.gamma-credit` in its
   `/health`.
8. **The chain steps below**, which are yours alone.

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

## Weekly burn of miner revenue (tokenomics v8, by hand)

Each week the dollars collected on miner routes buy alpha and burn it. The owner runs
`python -m tools.burn_miner_revenue` (logic in `fugal_gateway/credits/burn.py`; readers in
`credits/burn_sources.py`). It holds no wallet key and signs nothing.

1. Dry run (the default): `--from 2026-12-12T00:00:00Z --to 2026-12-19T00:00:00Z` prints
   what it would read; nothing is read or sent.
2. Plan: `--live --plan-out plan.json` (needs `FUGAL_SUPABASE_URL`,
   `FUGAL_SUPABASE_SERVICE_KEY` and `FUGAL_STRIPE_READ_KEY`, a Stripe restricted key with
   read access to Balance Transactions; none is ever printed). It sums `bill_micro` over
   `gateway_settlements` rows with `supplier_class = 'miner'` and tier `paid` or `stake` in
   the window (`[from, to)`, UTC, ended). On a `stake` row `bill_micro` holds only the
   part charged to paid credit (the part an allowance paid is `stake_micro`, which is not
   summed), so the burn counts card dollars only: allowance dollars were never received
   from anyone, and this is intended. It then takes off what those accounts still owe (the web
   database does not record the balance after each charge, so the debt is the bound on what
   was not collected; `--collected-micro` replaces it with the gateway journal's figure);
   takes off every refund and dispute Stripe booked in the window; applies the realized
   card-fee ratio from Stripe (the window, else the trailing 30 days; `--assume-fee-bps`
   only when neither has a charge, never in place of realized fees); and prints the TAO
   amount, the `SubtensorModule.add_stake_burn` call (as `btcli stake burn ... --wallet
   YOUR_WALLET` and as polkadot.js arguments, with a `limit` of the spot price plus
   `--max-slippage-bps`, 200: all or nothing) and a `PLAN-JSON` line, also written to the
   `--plan-out` file. The chain is read (read only) for the owner hotkey, the spot price
   and the TAO/USD price unless `--hotkey`, `--limit-price` and `--tao-usd` are given; the
   chain's TAO/USD is the larger of its accepted price (which lags a rally) and its feed,
   rounded up, and the output says which price was used. Rows settled without a
   `supplier_class` (`FUGAL_GATEWAY_SETTLE_DETAIL` off) are reported and not counted. Gamma
   (hotkey) requests settle in `wallet_settlements` and are never counted: that alpha was
   burned already.
3. Submit the call yourself. Once it is in a finalized block, record it from the plan:
   `--live --record --plan plan.json --block N --tx 0x...` with the same window. Nothing is
   recomputed: the row holds the planned dollars and the event's TAO and alpha. It is
   refused when the event is not on netuid 70, when it went through any hotkey other than
   `SubnetOwnerHotkey[70]` read from chain at that block (whatever `--hotkey` says), when it
   spent more TAO than planned (less is fine), when the hash is already recorded, or when
   the window overlaps a recorded batch.

**Not deducted: check these before signing.** Each one can make the burn larger than the
dollars actually received:
- goodwill or admin credit the site granted that cancelled a debt (the charge then looks
  collected);
- starter credit a purchaser still had and spent at miners (counted as paid);
- refunds and disputes booked after the window ends;
- Stripe fees that are not on a charge: dispute fees, Radar, monthly or payout fees.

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
| `credits.stake_grants.problems` | What a person should look at: a day that cannot be granted (control's day record was lost and the chain could not be read again at the stored snapshot's block, so point the reader at an archive node; or the stored rows disagree with the record); today's snapshot still missing, or taken, more than 15 minutes after 00:00 UTC (the job keeps retrying every check); the chain's subnet owner coldkey not in `FUGAL_OWNER_COLDKEYS`. Empty normally |
| `credits.stake_grants.last` | The last grant run: `day`, `ok`, `source` (`chain`: read now; `record`: the stored day record, no chain read; `rebuilt`: the record was read again at the stored rows' block), `block` (the snapshot block), `late_s` (how long after 00:00 UTC the snapshot block was read), `users` (granted from: the snapshot's links that still stand), `dropped_links` (snapshot links unlinked or moved since: no grant that day), `qualifying` (locks at or above the minimum), `granted`, `granted_micro`, `pool_day_micro` (the day's miner pool in microdollars), `subnet_owner_configured` (false: the chain's subnet owner coldkey is not in `FUGAL_OWNER_COLDKEYS`; it is excluded anyway), `failed`, and `reason` (why nothing or not everything was granted) |

No hotkey, coldkey, user id or key appears in it.

## The daily allowance (tokenomics v8, rule 1)

At the day's snapshot block, with E = `FUGAL_OWNER_COLDKEYS` plus the chain's subnet owner:

```
H_pub    = TotalAlphaStaked[70] - stake of E                     (public alpha)
l_pub    = locked to the owner hotkey - E's locks, at most H_pub  (public alpha locked)
l_u      = the user's linked coldkeys' locks to the owner hotkey, E's excluded
grant_u  = floor(pool_day x l_u x (H_pub - l_pub) / H_pub^2)     (0 below FUGAL_STAKE_MIN_ALPHA)
pool_day = 20 x the finalizer's epoch pool, priced at min(spot, moving) alpha price x TAO/USD
```

So with `L = l_pub / H_pub` the day's grants add up to at most `pool_day x L x (1 - L)`,
never more than a quarter of the pool. Who is granted is fixed at the snapshot too: the
day record keeps which account each coldkey was linked to, and a coldkey unlinked or moved
to another account after the snapshot earns nothing more that day (no lock is granted
twice); a coldkey linked after it earns from the next day. A lock pointed at any other hotkey counts zero.
Every input is in each grant's `basis`, and the day record holds the values the grants were
computed from, so a rerun for the day (a restart, a failed grant call) reads no chain and
sends the same grants; the database keeps the first grant per user and day. An unspent
allowance lapses at 00:00 UTC.

*Illustration with made-up round numbers:* a $500 day pool, 200,000 public alpha of which
40,000 is locked to the owner hotkey (L = 1/5). A user with 1,000 alpha locked gets
`500 x 1,000 x 160,000 / 200,000^2 = $2.00`; all lockers together at most
`500 x 1/5 x 4/5 = $80`.

If control's local file is lost but the day's rows are in the database, the job does not
take a second snapshot: it reads the chain again at the rows' block (this needs an archive
node) and checks the rows against it; if it cannot, the day shows in
`credits.stake_grants.problems`. (Who owned each coldkey is then taken from the links as
they are at the rebuild; a link whose `verified_at` is later than the snapshot's time is
never granted for that day, on any path, so a coldkey linked between the snapshot and the
rebuild earns from the next day only. Re-verifying a wallet, even by the same user, sets
`verified_at` to now, so a grant for that day that is retried afterwards leaves that link
out for the day; it earns again from the next day.) A day found not grantable keeps its record for
audit, but its L is never used for the lockers' reserve; nor is an older day's: an epoch of
a day with no usable record has L unknown and a reserve of 0.

## Serving the allowance (tokenomics v8, rules 1 and 3)

**The lockers' set-aside: two switches.** Control writes, every 30 s, two pool switches
into the registry snapshot beside the pool gate (`control.py` `pool_state`). For the open
epoch, from the settled miner earnings split by who paid (the lockers' part is what a lock
allowance paid, the buyers' the rest) and the lockers' reserve `pool x L x (1 - L)` under
today's day record (0 when today has none yet):

```
lockers_open = lockers + buyers                < 95% of the epoch pool   (the old gate)
buyers_open  = buyers + max(reserve, lockers)  < 95% of the epoch pool
```

So buyers never take the part of the pool the lockers may still claim, and lockers can
always reach it. The earnings are read on every write; the chain's pool every 300 s. If the
chain, the journal or control's lock records cannot be read, `lockers_open` stays open (as
the gate always did) and `buyers_open` closes: card and hotkey buyers then go to Fugal's own
routes, which is harmless; buyers entering the reserve is not. A relay offers miner routes
while either switch is open, and the answer path drops them for a request whose payer's
switch is closed (an allowance: `lockers_open`; card credit and hotkeys: `buyers_open`).
`GET /v1/prices` shows what a buyer can get (`buyers_open`). Both appear in control's
`/health` under `registry.snapshot.pool` with the amounts (`lockers_nd`, `buyers_nd`, `reserve_nd`).

**How exact the switches are.** They are a reading refreshed every 30 s, not a count per
request (the owner's choice). Buyers can overshoot the reserve boundary by: what settles
within one 30 s refresh; every buyer request already in flight when the switch closes
(they finish and settle); and the pool's dollar value moving during its 300 s cache (the
alpha or TAO price). An overshoot never pays a miner more than the pool: the epoch then
trims every miner's pay pro rata, as the single gate always did.

**Snapshot versions, upgrade and rollback.** With no stake feature on (production today)
control writes neither switch and the snapshot stays version 4: lockers and the reserve
are 0, so both switches would equal the gate, and every serving build reads the file. **With
a stake feature on, control writes snapshot version 5. A `serve` older than this change, or
one rolled back to such a build, reads version 5 as malformed and offers NO miner routes to
anyone** (buyers, lockers and hotkeys alike). So:

1. Upgrade `serve` before switching a stake feature on in `control`.
2. Before rolling `serve` back to an older build, switch the stake features off in
   `control` and restart it (it then writes version 4 again).

A new `serve` reads both versions (a version 4 file means both switches are the one gate),
so while no stake feature is on the two processes restart in either order and keep their
miners.

**The cheapest-route guard.** An allowance pays a miner only when that miner bills less
than every route Fugal itself sells the model on, FOR ANY REQUEST. The rule compares rates,
not one total: for every token class (input, cache read, cache write, 1-hour cache write,
output) and every context tier (each long-context threshold either side has), the miner's
rate plus its markup, rounded up, must be at or below the lowest rate any of Fugal's own
routes bills for that class and tier (its cost rate plus the class markup, rounded down,
capped at the official rate, or the margin rate for a margin-priced class), and strictly
below on input and on output (`billing/rate_guard.py`). That minimum is at or below Fugal's
real price at every request shape, so a miner that passes is cheaper for every request; it
may refuse a miner that would have been cheaper for some requests. Fugal's routes are
priced at what Fugal sells at now: the lower, rate by rate, of the catalog row and the
refreshed price (the price book). **The allowance works only on models where Fugal has a
route with a listed price** (a catalog row or a refreshed price-book row). A route whose
cost is only reported after the call and that has neither (OpenRouter's plain routes)
contributes no rate: its real bill can be anywhere below the official price, so nothing
safe can be compared against it. On a model whose only Fugal routes are such routes the
allowance is not used: the request falls back as when no miner qualifies, and the request
log says why (`stake_guard: allowance_no_priced_fugal_route`; `allowance_no_fugal_route`
when Fugal has no route at all). When miners offer the model and Fugal has a priced
route but no miner is priced below it, the request log says `stake_skipped:
miner_price_above_fugal` (`no_miner` when no miner route was available at all). At the time of writing (`deploy/catalog.production.json`,
2026-12-19) that excludes nine products, served only through OpenRouter:
`google/gemini-3.1-flash-lite`, `google/gemini-3.1-pro-preview`,
`google/gemini-3.5-flash-lite`, `google/gemini-3.8-flash`, `google/gemini-4-carbon`,
`google/gemini-4-hydrogen`, `google/gemini-4-neon`, `x-ai/grok-4.3`, `x-ai/grok-4.7`;
adding a price row (or a price-book entry) for their route brings them in. A reported-cost
route that does have a row (SayGM, whose row is its offer floor) is priced by that row:
settlement uses the reported cost, which today runs at or above the floor, so the guard is
conservative for it; it would be wrong only if the supplier's floor dropped between two
price-book refreshes. The stake tier also refuses to start unless aggregator routes are
priced by `market` (`FUGAL_PRICING_POLICY=aggregator=market`): under the default
`legacy_margin` (cost x 1.4, uncapped) Fugal's prices would sit above the official ones. The
guarantee is in picodollars: once each bill is rounded up to whole microdollars for
settlement, a small request can tie, or the two can differ by one microdollar. The guard is
checked for every miner route on its own, so a dear miner never serves an allowance, not
even as failover when a cheap one is busy. Fugal's routes are the catalog's whatever the
key allows or whichever circuit is open: the guard is a price ceiling, not an availability
check. A model the catalog gives no non-miner route is never paid from an allowance. This
stops a locker running its own miner from pricing it near the official price, or picking a
request shape where it is dearer than Fugal, and paying itself from its allowance. Note
that resellers count: a miner priced above the cheapest reseller's rates never serves an
allowance.

**Lockers who never bought credit.** Such an account's allowance-funded request at a miner
is **allowance-only**: admitted only while the worst cases of its running allowance
requests (and its other holds) fit the allowance left today; never split onto credit; the
starter-credit brake does not apply to it (it never touches starter credit). If the
allowance is short at settlement (another request spent it meanwhile), the settlement
takes what is left, the credit part is 0, the journal records only that as collected and
the miner is paid for that part alone. An account that has bought credit keeps the split:
allowance first, the rest from credit, and the whole charge on credit when the allowance
shrank before settlement. Either way a request that uses any allowance is billed at the
miner's base price (one price per request). A stake-tier settlement without explicit
flags is refused before anything is sent, so no code path can default an account that
never bought credit onto its starter credit.

**Midnight UTC.** The database debits the allowance of the UTC day a settlement starts, so
an allowance-funded request must finish, and settle, on the day it was admitted
(`billing/stake_window.py`):

- No request is admitted on the allowance in the last minutes before 00:00 UTC: 4 attempts
  x `FUGAL_GATEWAY_NAMED_TIMEOUT_S` + `FUGAL_GATEWAY_GRACE_S` + the settlement's 15 s, at
  least 5 minutes (745 s, about 12.5 minutes, with the defaults). In that window the request
  is paid from credit, or refused 402 `allowance_midnight` (Retry-After: seconds to
  midnight) when the account has none.
- A request admitted on the allowance must END by 00:00 UTC less a settlement margin (the
  grace read + the run's 15 s watchdog margin + the 15 s settlement call + 5 s: 45 s with
  the defaults). An answer still streaming then is cut, exactly as a stream that reaches
  its time cap is cut, and billed for what was delivered, on day D; no failover attempt
  starts after it. A relay that ignores the cut is abandoned by the run's watchdog before
  midnight; an abandoned journal row is never billed, on any day (the customer is not
  charged and the miner earns nothing on it).
- What remains: a settlement that fails and is retried by the journal after midnight
  settles against the later day. For an account that never bought credit that can leave
  that one request uncollected: the customer is not charged and the miner is not paid for
  it. It is never charged to credit.

## The public tokenomics feed (tokenomics v8, G3)

`GET /v1/tokenomics/live`, unauthenticated, read by the site's public page. **Counts
only:** alpha and TAO amounts and shares. No token price, no dollar figure, no market value
(owner decision, 2026-12-19); from the feed alone no alpha price or dollar amount can be
derived. The field list and where each number comes from are in `docs/WEB_CONTRACT.md`
("Public tokenomics feed").

- **Control builds it** (job `tokenomics-feed`, every 30 s, first run at start) from the
  newest usable day record in control's lock records (today's, else the latest one, then
  with `day_is_current` false; its own `day`, block and time go in the feed), a fresh read
  of `SubnetTAO`, `SubnetTaoInEmission`, `SubnetExcessTao` and `RecycleOrBurn` for the
  subnet at the finalized head, and the epoch artifacts the finalizer published (each
  counted once epoch E + 2 has started, with the validator's weight rule). It writes
  `<FUGAL_GATEWAY_MINERS_DIR>/tokenomics_live.json` whole or not at all (temporary file,
  fsync, rename).
- **The largest locks** (2026-12-21, optional `top_locks` and `lockers_count`): from the
  day record's own chain read (every lock pointed at the owner hotkey at the snapshot
  block, less Fugal Labs' wallets and the subnet owner), kept in the lock records' table
  `lock_day_public` beside the record, so a rerun reads no chain and never the wallet
  links. A day recorded before the release has no such row and the feed shows neither field
  that day. A rollback ignores the table.
- **The grant minimum** (2026-12-21, optional `allowance_min_locked_alpha`, only with the
  grant job on): the day record's `min_stake_rao` (`FUGAL_STAKE_MIN_ALPHA` as recorded at
  the snapshot), at least 1 rao, so the site's figure is the one the day's grants used.
- **Serve only reads that file**, at most once every 30 s, and keeps the answer in memory;
  callers are limited per address like the public `/health`. It never reads the chain or
  a database for this route, and answers only the documented fields.
- **404** when the switch is off, when no file has been written (no usable day record
  yet), when the file cannot be read or is not a valid feed, or when it was written more
  than 15 minutes ago (control is down). The site treats 404 as "hidden".
- An artifact that cannot be read does not stop the feed: that epoch is left out of the
  burned total and counted in `burned_epochs_unreadable` (logged once per epoch). Look at
  the finalizer's state directory if it stays above 0.
- `total_alpha_staked - public_alpha` in the feed is the combined stake of the wallets in
  `FUGAL_OWNER_COLDKEYS` plus the subnet owner at the snapshot (public chain data).

`last_error` of `jobs.tokenomics-feed` in the control `/health` says why the last run
wrote nothing (the last good file stays, and serve hides it after 15 minutes):

| `last_error` | Meaning |
|---|---|
| `NoDayRecord` | No usable day record yet: the grant job has not stored one, or every stored day was found not grantable |
| `SubnetTaoUnavailable` | The subnet's TAO could not be read and there is no earlier reading in this process (after a restart with the chain down). Once read, a later failure keeps the last reading, with its own `tao_as_of_block` |
| `BurnSourceUnreadable` | The finalizer's epoch records could not be listed, twice in a row (normally a one-off clash with the finalizer writing; the next run succeeds) |

## The demand fee (tokenomics v8, rule 2)

    buyer price = cost + floor(FUGAL_FEE_CEILING_BPS / 10000 x u x (official price - cost))

on every route, miner and Fugal's own, for PAYING buyers only (card credit and hotkey
wallets). `cost` is what the route bills with no fee (cost plus the markup, capped at the
official price; a miner route: the miner's price plus the miner markup, 0 in production),
raised for a card-funded request by `FUGAL_CARD_FEE_BPS` (0 by default: no change). Never
on the free tier; never on the stake tier (a request any allowance pays is billed the
miner's price, one price per request); never negative; never above the official price; and
never part of what a miner earns (on a miner route the fee is buyer dollars collected on
top, burned with the rest by the weekly burn; on Fugal's routes it is margin). Contract:
`docs/CONTRACTS.md` section 4.

- **`u`** is the buyers' use of the miner pool's room over the last
  `FUGAL_DEMAND_WINDOW_EPOCHS` (140) closed epochs: the buyers' part of the miners'
  settled earnings divided by `max(sum of each epoch's room, 140 x the room now)`, where
  an epoch's room is 95% of its pool less the lockers' reserve. From control's per-epoch
  lock records (`lock_records.sqlite`), clamped to 0..1. The floor keeps a short history
  from making `u` spike and measures a pool that grew against its new size.
- **Control** computes it after every finalizer tick and writes
  `<FUGAL_GATEWAY_MINERS_DIR>/demand_u.json` whole or not at all; `/health` `demand_fee`
  shows the value, the records counted and `last_error` (a failure keeps the last file and
  never touches the finalizer).
- **Serve** reads that file at most every 30 s and FREEZES the value on each request when
  it is admitted: the reservation, every attempt's bill and the journal row
  (`demand_u_ppb`) all use it, so a change of `u` while a request runs never changes its
  bill, and each bill can be re-derived from its row. No file, an unreadable one, or one
  older than 15 minutes (control down): `u = 0`, no fee; the operator `/health`
  `demand_fee.source` says which and lists a problem.
- **Prices shown** (`/v1/prices`, `fugal-gateway routes`) include the fee at the `u` serve
  holds now, as a card buyer pays. They can lag the `u` frozen on a request by up to
  about 90 s (the price feed's 60 s cache plus serve's 30 s read of the file); each bill
  always matches the `u` recorded on its own row.
- **Route order.** A paying request is ordered by the buyer's expected price, fee
  included, at the frozen `u`, each route at the usage it is scored on (the conversation's
  warm route with its cached share, every other route cold) and against the official price
  of that usage; the reliability penalty applies on top as before, and the fee-free charge
  breaks ties, so with `u = 0` the order is exactly today's. Guaranteed: the route put first
  is the one with the lowest expected buyer price given what selection knows. Not
  guaranteed: that the actual answer's usage keeps that order. The fee CAN change which
  route is cheapest when routes are scored at different usages (a warm route's cached input
  has a lower official price, so its gap to the official price, and its fee, is smaller).
  The stake tier is ordered by the fee-free bill it is charged; the free tier by what routes
  cost us. The cheapest-route guard for allowances compares fee-free rates.
- **Ordered without the fee.** `fugal/auto` (its order key has no product official price,
  so no fee can be computed for it) and a free request that admission turns into a paid
  one (ordered as the free tier, by what routes cost us) are still ordered without the fee.
  With the fee on they can be misordered only in warm-cache cases (routes scored at
  different usages); their bills still carry the fee.
- **What `u` misses.** An epoch's record is written once, when the epoch is published; a
  row of that epoch that settles afterwards is not counted, so `u` reads slightly low.
- **Chain outage.** When control cannot read the open epoch it does not rewrite
  `demand_u.json` (`/health` `demand_fee.last_error: "EpochUnknown"`): the file ages and
  serve falls back to `u = 0` after 15 minutes.
- **The public feed's** `buyers_pool_usage_u` and `demand_fee_share` show what serve is
  charging now: serve fills them from its own `u` and ceiling, and nulls both while its
  switch is off or its `u` file is missing or stale.
- **Uncollected fees are not house losses.** The "absorbed" figures (a never-bought
  account's brake, `/health`) are measured against the bill without the fee and the card
  share.

### Decide before switching the fee on

Three owner decisions are open. The code implements the first option of each as written
here; nothing below changes until they are decided.

- **Short collection.** The epoch pays a miner `earn x collected / bill`; with the fee in
  the bill, a partly collected request pays the miner less than it would have without the
  fee, while the collected dollars are still burned (example: earn $0.010, official $0.030,
  u = 1 -> bill $0.020; if only $0.010 is collected the miner gets $0.005). Changing it
  means paying `earn x min(1, collected / (bill - fee))`, which needs an owner-approved
  edit of `docs/CONTRACTS.md` sections 5 and 8 and changes what validators verify.
- **One price per request.** The stake tier applies whenever any allowance is left
  (`billing/exposure.py` `_funded_tier`), so every request admitted while even a little
  allowance remains, including several at once, is billed at the miner's base price with
  no fee. A locker can time large requests for when the allowance is nearly gone. Worth
  nothing while u = 0. Options: use the stake tier only when the allowance covers the
  request's worst case (no leak, but the tail of an allowance becomes unusable and small
  allowances may never qualify), or accept and state the bound.
- **Card share.** `FUGAL_CARD_FEE_BPS` is independent of the demand-fee switch and applies
  to every non-hotkey account (starter and admin credit included); if it is ever raised
  above 0 the burn script would deduct Stripe's fees from a gross that already includes the
  card share. Keep it at 0 until both are decided.

## Turning a feature off

Unset its switch and restart the process(es) it applies to. Nothing in the database is
deleted: balances, links, snapshots and grants stay, and switching it on again resumes.

- **Hotkey requests.** Remove the service url from chain first, so nobody spends gamma at
  a service that will refuse them. Then signed requests are treated as having no
  credential (401) and `/services.json` and `/v1/wallet/balance` answer 404.
- **Stake allowance.** The stake tier is skipped (free, then paid) and the link routes
  answer 404. Switching every stake feature off in `control` also makes it write snapshot
  version 4 again: do that BEFORE rolling `serve` back to a build older than the lockers'
  switches, which offers no miner route at all on a version 5 file.
- **Before switching a feature off in control**, check that `/health` shows
  `journal.unsettled` at 0: a hotkey or stake-tier request still waiting to settle is
  kept (never refused) and settles once the feature is on again, but it is not billed
  while it is off.
- **Demand fee.** Unset it in serve first (every request admitted after the restart is
  billed fee-free; the journal records NULL), then in control (it stops writing
  `demand_u.json`; the lock records stay). Rows already admitted keep the `u` they were
  admitted with.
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
| 402 | `insufficient_credit` | `allowance_needs_miner` | a named model on the stake tier that no miner can serve for this account, and the account has no credit; nothing called |
| 402 | `insufficient_credit` | `allowance_not_for_router` | `fugal/auto` on the stake tier with no credit: the allowance never pays a router pick |
| 503 | `service_error` | `hotkey_needs_miner` | a hotkey-signed request for a model miners serve, none usable right now; retry; the wallet is not charged |
| 400 | `invalid_request_error` | `hotkey_no_miner_for_model` | a hotkey-signed request for a model no miner serves (or whose miners the request's supplier list excludes) |
| 400 | `invalid_request_error` | `router_not_for_hotkey` | `fugal/auto` in a hotkey-signed request: refused before the router runs |
| 402 | `insufficient_credit` | `worst_case_exceeds_balance` | the request's worst case (prompt plus `max_tokens` at the model's price) does not fit in the wallet balance (hotkey) or the allowance plus credit (stake tier) left after the account's running requests; lower `max_tokens` or add credit. `error.max_tokens_fit` is the largest `max_tokens` that would fit (0: none). For an account that never bought credit, paid from its allowance alone, the message names the stake allowance as the limit (its starter credit never pays a miner) |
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
