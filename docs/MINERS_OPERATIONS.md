# Miner supply: operations

For the owner. How to turn subnet miners on as suppliers, run them day to day, and what to
do when something is reported. The rules behind it are in `docs/CONTRACTS.md` sections 3,
4, 7 and 8; this page is only about operating it.

Miner supply is **off by default**. With `FUGAL_GATEWAY_MINERS` unset, `serve` and
`control` behave exactly as they did before miners existed, and no miner file is read.

## 1. What runs where

| Process | With miner supply on, it also |
|---|---|
| `fugal-gateway serve` (buyer API, port 8090) | reads the registry snapshot and offers miners' routes to the selector like any other supplier. It never opens the registry database, and miner supply never makes it talk to the chain. (Hotkey requests do: `docs/CREDITS_OPERATIONS.md`.) |
| `fugal-gateway control` | serves the miner registry's HTTP API on the control port (8091), checks relays (attestation, health, capability), writes the snapshot, counts served requests into each worker's reliability tally, and closes epochs and publishes the signed ledger. |

The control port is not new with miner supply: `control` always serves its `GET /health`
there (section 8). Miner supply mounts the registry API on the same listener.

They share two things on one local disk: the request journal (`FUGAL_GATEWAY_JOURNAL`) and
the miner state directory (`FUGAL_GATEWAY_MINERS_DIR`):

```
<miners dir>/registry.sqlite          miners, workers, offers, node secrets  (control writes)
<miners dir>/registry_snapshot.json   what serving reads; holds node secrets (control writes)
<miners dir>/terms.json, terms/       the current miner terms and every text ever set
<miners dir>/served_feedback.json     which finished requests are already counted
<miners dir>/finalizer/               which epochs are closed, built, published, late
<miners dir>/lock_records.sqlite      lock allowance: each day's record and each published
                                      epoch's pool, L, reserve and payer split (control
                                      writes; only with a stake feature on, see
                                      docs/CREDITS_OPERATIONS.md)
```

Treat the directory like a key file: whoever can read `registry.sqlite` or the snapshot
can call a miner's relay as the gateway. Back it up together with the journal. If
`finalizer/` is lost, late epochs that were waiting are forgotten and their earnings are
not paid.

The control process needs two packages the serving process does not: the subnet package
(`fugal_subnet`, for the epoch clock and for real attestation) and `bittensor==10.5.0`
(the chain reader), and with real attestation `dcap-qvl==0.6.3`
(`deploy/requirements-attest.txt`, the subnet's `tee` pin; the subnet imports it only when a
quote is checked, so the gateway checks it at start). It says so in one sentence and exits
if any is missing (`control --check` included).

There is one chain reader in the gateway, and it is this one. The credit features
(`docs/CREDITS_OPERATIONS.md`) read through it too: with miner supply on, control's gamma
reader and stake-grant job use the very reader the registry and the finalizer use; without
miner supply, and in a serving process with hotkey requests on, they build the same reader
from the same two variables (`FUGAL_GATEWAY_CHAIN`, `FUGAL_GATEWAY_CHAIN_NETWORK`), which
is why such a serving process needs `bittensor` as well.

## 2. Environment variables

`fugal-gateway env` prints this list, each variable once. Every variable is new with miner
supply. Five of them are read with miner supply off as well: the two chain variables (by
the credit features) and, by `control`, `FUGAL_GATEWAY_REGISTRY_HOST`,
`FUGAL_GATEWAY_REGISTRY_PORT` and the buyer API's `FUGAL_GATEWAY_ALLOW_HOSTS` (for its
`/health` listener).

### Both processes

| Variable | Default | Meaning |
|---|---|---|
| `FUGAL_GATEWAY_MINERS` | `0` | `1` turns miner supply on. |
| `FUGAL_GATEWAY_MINERS_DIR` | none | The miner state directory. Required when on. Local disk (not NFS, 9p or FUSE), same disk as the journal. Also read by the `miners` subcommands. |
| `FUGAL_GATEWAY_RELAY_UPSTREAMS` | none | Path of the relay image's `upstreams.json`: which wire and paths each provider uses, its supplier class, and the body fields the relay forces for it (`force_body`). Give both processes the same file. Unset: every provider is treated as OpenAI-shaped AND as a reseller, so every miner route needs "Best price" (`X-Fugal-Supply: all`): set it. |
| `FUGAL_GATEWAY_ATTESTATION` | `real` | `real` or `mock`. `mock` checks no TDX quote. It is refused on mainnet (section 9). |
| `FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE` | `0` | `1` lets relays live on private addresses (`127.0.0.1`, `10.x`). Rehearsals only: refused unless attestation is `mock`. |
| `FUGAL_GATEWAY_CHAIN` | `substrate` | `substrate` is the real chain reader, the only one. `fake` exists for tests, which pass their own reader in; the command line refuses it. Miner supply reads the chain in `control` only; `serve` reads this for hotkey requests. |
| `FUGAL_GATEWAY_CHAIN_NETWORK` | `finney` | bittensor network name or `ws://` URL. Use an archive node: the finalizer reads state at an epoch's first block. The default applies to miner supply; a credit feature that has to build the reader itself (hotkey requests in `serve`, the credit jobs in a `control` without miner supply) refuses to start until this is set. |
| `FUGAL_GATEWAY_CHAIN_FALLBACK` | OnFinality's public node (`wss://bittensor-finney.api.onfinality.io/public-ws`) when the network names mainnet; none otherwise | Comma-separated `ws://`/`wss://` nodes (no credentials) asked when the primary fails a read, and whose finalized head is used when the primary's trails it by more than `FUGAL_GATEWAY_CHAIN_MAX_LAG_BLOCKS` (compared at most once a minute). OpenTensor's archive ran hours behind on 2026-12-10/11 while OnFinality was at the tip. Pinned reads give the same answer on every node; a fallback that reports another genesis hash is never used. `none` turns it off. `/health` `chain.fallback` counts the heads and reads it answered. |
| `FUGAL_GATEWAY_CHAIN_MAX_LAG_BLOCKS` | `10` | How far the primary's finalized head may trail the fallback's before the fallback's is used. |

### Serving process

| Variable | Default | Meaning |
|---|---|---|
| `FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S` | `120` | A snapshot older than this serves no miner: it means the control process has stopped checking relays. Must be at least twice `FUGAL_GATEWAY_MINERS_SNAPSHOT_S`. |

### Control process

| Variable | Default | Meaning |
|---|---|---|
| `FUGAL_GATEWAY_MINERS_SNAPSHOT_S` | `30` | Seconds between snapshot writes. |
| `FUGAL_GATEWAY_MINERS_FEEDBACK_S` | `15` | Seconds between passes that count served requests into the reliability tallies. |
| `FUGAL_GATEWAY_REGISTRY_HOST` | `127.0.0.1` | Bind address of the control port: `/health` always, the registry API with miner supply on. Leave it on loopback and put the reverse proxy in front of the registry paths (section 4). |
| `FUGAL_GATEWAY_REGISTRY_PORT` | `8091` | The control port. Must differ from the buyer API's port. |
| `FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER` | none | The header your proxy sets with the client address (`x-forwarded-for`). The registry's rate limits use its last entry. Unset: the socket address, which behind a proxy is the proxy for everyone. |
| `FUGAL_GATEWAY_REGISTRY_TICK_S` | `5` | How often the chain, attestation and probe jobs look for work that is due. |
| `FUGAL_GATEWAY_RELAY_APPROVED` | none | File of approved relay images, one `<measurement>:<compose hash>` per line (`#` comments allowed). Required for real attestation. Re-read while running (section 5, "Revoking a relay image"); no restart needed. |
| `FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY` | none | The ed25519 public key (64 hex) that signs the approved relay list (owner decision D7). Set: `FUGAL_GATEWAY_RELAY_APPROVED` names a **signed** document (`fugal-relay-approved/1`) instead of a plain file, pushed with `POST /ops/v1/miners/approved` and re-read live; a list older than the one in force is refused, and a runtime document that does not verify never falls back to the seed. With no document yet, `control` still starts and admits no relay. Read by `serve` too (the operator view checks a push). Section 4a. |
| `FUGAL_GATEWAY_RELAY_APPROVED_SEED` | none | A signed approved list shipped in the image, used until a newer one is pushed. Needs the public key. |
| `FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT` | `0` | A signed approved list issued before this Unix time is refused (review S6). Measured in the compose: a fresh TD has no older list to compare with, so each release sets it to the newest signed list's `issued_at`. The payload must also name this gateway's network (`finney` on mainnet, `test` elsewhere). |
| `FUGAL_GATEWAY_MINERS_TERMS_VERSION` | none | The miner terms version made current when `control` starts (the sealed TD cannot run `miners terms`). The same version with the same text changes nothing; the same version with another text is refused. |
| `FUGAL_GATEWAY_MINERS_TERMS_FILE` | none | The exact terms text for that version (required with it). |
| `FUGAL_GATEWAY_MINERS_TERMS_URL` | none | Where miners can read the terms. |
| `FUGAL_GATEWAY_PCCS_URL` | the subnet's | PCCS for DCAP collateral. |
| `FUGAL_GATEWAY_ATTEST_S` | `1800` | Re-attest each worker this often, with a fresh nonce. |
| `FUGAL_GATEWAY_ATTEST_MAX_AGE_S` | `7200` | A worker not re-attested for this long is not served. |
| `FUGAL_GATEWAY_PROBE_HEALTH_S` | `60` | Seconds between health checks of a worker. |
| `FUGAL_GATEWAY_PROBE_CAPABILITY_S` | `3600` | Seconds between one-token capability checks of a healthy provider. Each one spends a little of the **miner's** provider credit, never ours. |
| `FUGAL_GATEWAY_PROBE_PROVING_S` | `600` | The same, while a provider is proving itself. A new worker needs three passes in a row, so it starts serving about twenty minutes after it registers. |
| `FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS` | none | Comma-separated relay provider ids whose miner offers the registry refuses, without changing the relay image or its upstream list. A new offer through one is refused with 403 `provider_not_accepted` (nothing is stored); an offer stored before the setting stays in the database, makes no route and shows `provider_not_accepted`; withdrawing it still works. A relay whose image lists the provider is admitted as before and serves its other providers. Launch setting: every provider other than Venice, SayGM and OpenRouter (`deploy/env/control.miners.env`). A registered slot for a refused provider is still health- and capability-checked (at the miner's cost) but serves nothing. `control --check` prints the list. |
| `FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS` | none | The same refusal as an allow list: when set, an offer through any provider it does not name is refused exactly as if that provider were in `FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS` (403 `provider_not_accepted`, stored offers serve nothing). A provider a new relay image adds is then refused until named. Launch setting: `openrouter,saygm,venice`. `control --check` prints it. |
| `FUGAL_GATEWAY_MINER_RECEIPTS` | `off` | Relay receipts version 2 (relay 2.0.0; the receipt specification). **Both processes.** `check`: each call carries `x-fugal-epoch` (the snapshot's billing epoch); the receipt (headers for a whole reply, the `fugal_relay_receipt` event at a stream's end, which is stripped before the buyer sees it) is verified against what was sent and received (TD key, hotkey, request id, epoch, provider, model, body hash) and recorded; billing as before. `required` (launch): the billed usage is the **signed** usage, so the usage bound and the anomaly checks judge the signed counts; a missing or bad receipt is not billed (policy `receipt_rejected`) and is a worker fault (`receipt_invalid`); a snapshot without a billing epoch serves no miner. A verified receipt is kept in the journal (`miner_receipts`) before the row settles; the finalizer assigns a row to the epoch its call was stamped with and waits up to 120 blocks after an epoch's end for calls that may carry it. |
| *(with `FUGAL_GATEWAY_MINER_RECEIPTS=required`, control)* | | **The receipt bundle and the outage window** (spec sections 2 and 3.2): each epoch's ledger directory also gets `receipts.jsonl` (one leaf per receipt-backed request), `relays.jsonl` (the attestation document each signing relay key passed with, kept by the registry), `receipts_manifest.json` (per-miner RFC 6962 Merkle roots, the sha256 of the v1 `manifest.json`) and `receipts_manifest.sig` (the ledger key), written before the v1 files. Only receipt-backed earnings go into the v1 rows (a request without a receipt for that epoch keeps its counts, earns nothing, and is logged). A ledger that misses epoch E+1's cutoff is still published in its own directory until E+2's cutoff; nothing is carried; past that the epoch is dropped (job error). |
| `FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION` | none | Control: a worker whose attestation reports a lower relay version is suspended (`relay_version_below:<v>`). Launch: `2.0.0`. |
| `FUGAL_GATEWAY_MINERS_OPEN` | `0` | Control: `1` opens miner entry inside the gateway (section 5b): every hotkey registered on the subnet at a finalized block counts as invited. Off: only the operator (or an invite job) invites. |
| `FUGAL_GATEWAY_MINERS_DENY_FILE` | none | Control: hotkeys never served and never invited, open entry or not, invited or not (section 5b). `deploy/miners/deny.txt`'s format: one SS58 hotkey per line, `#` comments; a line that is not a hotkey stops `control` from starting. Read at start: in the sealed gateway the file is baked into the image, so a change is a release; the operator's `suspend` is the ban that needs none. |
| `FUGAL_GATEWAY_MINER_RAMP` | `0` | Control: `1` turns the new-miner ramp on (section 6a): a hotkey that has served little gets a capped share of miner traffic, which grows with its successful answers. Off: no cap, as before. |
| `FUGAL_GATEWAY_MINER_RAMP_TIERS` | `0:2:5,20:4:20,80:8:80,250:-:-` | Control: the ramp's tiers, comma-separated `successes:concurrent:dollars` (dollars collected per epoch), `-` for no cap. The first tier starts at 0; successes increase; no cap may shrink. A bad list stops `control` from starting. |
| `FUGAL_GATEWAY_MINER_PROMO_BONUS` | none | Control: a promo bonus on miner pay (section 6b), `<bp>:<first epoch>:<last epoch>`, both epochs included, at most `2000` bp. Example: `1000:27400:27679` pays 10% more in the ledgers of epochs 27400 to 27679. Empty: no bonus. A value that does not parse stops `control`. |
| `FUGAL_GATEWAY_MINER_STANDING_BONUS` | none | Control: a standing bonus on miner pay (section 6b), `<bp>:<first epoch>`, no end, at most `2000` bp. Paid in every epoch from the first that the promo run does not cover; in a promo epoch the promo's rate is paid instead (no stacking). Example: `1100:27475`. Empty: none. A value that does not parse stops `control`. |
| `FUGAL_GATEWAY_OFFER_INCREASE_DELAY_S` | `86400` | How long a miner's price increase waits before it applies. |
| `FUGAL_GATEWAY_MINER_MODEL_IDS` | none | JSON file `{provider: {product id: model id}}`: the exact model id a provider uses for a product, when the catalog has no route of that supplier for it. A relay request carries only such an id (from this file, a catalog route of that supplier, or, for the product's own maker, the product id without its prefix). An offer for a provider with none is shown to the miner as `no_catalog_model_id_for_provider` and serves nothing. |
| `FUGAL_GATEWAY_NETUID` | `70` | The subnet. |
| `FUGAL_EPOCH_INTERVAL` | none | Read by the subnet package, not by the gateway. **Must be set exactly as the validators set it** (mainnet `4320`, which is 360 blocks). Unset, or different from what the subnet package read, and the control process refuses to start: otherwise it would disagree with validators on every epoch boundary. |
| `FUGAL_GATEWAY_LEDGER_KEY_FILE` | none | File holding the ed25519 key that signs the epoch ledger. Required. Mode 0600. Section 7. |
| `FUGAL_GATEWAY_LEDGER_DIR` | none | Publish the ledger into this directory (serve it over HTTPS yourself). Set this **or** the S3 variables. |
| `FUGAL_GATEWAY_LEDGER_S3_ENDPOINT` | none | Or publish to an S3-compatible bucket: its endpoint URL. |
| `FUGAL_GATEWAY_LEDGER_S3_BUCKET` | none | The bucket. |
| `FUGAL_GATEWAY_LEDGER_S3_REGION` | none | Its region. |
| `FUGAL_GATEWAY_LEDGER_S3_PREFIX` | none | A key prefix inside the bucket. Ends with `/`. |
| `FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID` | none | The bucket credential's id. A secret: never printed, never in `/health`. |
| `FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY` | none | The bucket credential's secret. A secret, likewise. |
| `FUGAL_GATEWAY_FINALIZER_S` | `60` | Seconds between finalizer ticks. |
| `FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS` | `60` | An epoch's ledger must be out this many blocks before the next epoch ends, or the epoch is late. Must be smaller than an epoch. |
| `FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH` | none | Epoch index to start from. Unset, the first start begins with the newest epoch that has already ended. Only needed to skip past a lost state directory. |

With miner supply on, `control` also needs `FUGAL_GATEWAY_CATALOG` (it prices offers from
the catalog). Give both processes the same catalog file: a miner's price is the catalog's
retail price less the miner's discount, computed by `control`, and the buyer's charge is
capped at retail by `serve`. For a model whose prompt caching is not automatic (Claude, and
models with no caching recorded) that price has no cache-write rate: the relay sends no cache
markers, so any cache write is paid at the miner's discounted input rate. Both `/health`
answers show the catalog's hash so you can check.

## 3. Subcommands

There is no HTTP admin API. Everything the owner does to the registry is a command on the
box, run as the gateway's user with `FUGAL_GATEWAY_MINERS_DIR` set. They work whether or
not `control` is running; a running `control` picks the change up within seconds.

| Command | Does |
|---|---|
| `fugal-gateway miners invite <hotkey>` | Puts a hotkey on the invite list. |
| `fugal-gateway miners uninvite <hotkey>` | Takes it off. Its workers leave the next snapshot. Open entry puts a registered hotkey back: remove a miner with `suspend` and the deny list. |
| `fugal-gateway miners terms` | Shows the current terms version and text hash. |
| `fugal-gateway miners terms --version <label> --file <text> [--url <url>]` | Sets the current terms. |
| `fugal-gateway miners list` | Every miner and worker, with attestation and health state. A miner line says `operator_suspended=yes (<note>)` or `no`; a worker line says `suspended=operator(hotkey)` (your suspension, below), `suspended=health` (it failed its checks; automatic, per worker, lifts itself after three passes in a row) or `suspended=no`. |
| `fugal-gateway miners suspend <hotkey or worker_id> [--note <why>]` | Stops serving a **miner**: every worker of the hotkey, and every worker it registers later under any endpoint, until you lift it. Given a worker id, it suspends that worker's hotkey (and says so). |
| `fugal-gateway miners unsuspend <hotkey or worker_id>` | Lifts it. All the hotkey's workers go back on probation and must pass their checks again. |
| `fugal-gateway miners ledger-key` | Prints the ledger signing key's id and **public** key. |
| `fugal-gateway control` | Now also the registry API, the registry jobs, the feedback pass and the finalizer. `--check` builds everything, prints what it found, and exits. |
| `fugal-gateway serve` | Now also the miner supplier. `--check` as before. |
| `fugal-gateway env` | Lists every variable, the miner ones included. |

## 4. Turning it on

1. Create the state directory on the journal's disk, owned by the gateway's user, mode 0700.
2. Generate the ledger key (section 7) and pin its public key in the subnet release.
3. Set the terms: `fugal-gateway miners terms --version 2026-11 --file miner-terms.md --url https://fugalai.com/miner-terms`.
4. Put the relay image's `upstreams.json` and the approved image list on the box.
5. Set the variables in both processes' environment files, with `FUGAL_GATEWAY_MINERS=1`.
6. `fugal-gateway control --check`, then `fugal-gateway serve --check`. Read what they print:
   the chain's genesis, the epoch length, `attestation: real`, the public key.
7. Start `control`, then `serve`. Until `control` has written a snapshot, `serve` simply has
   no miner routes.
8. Proxy the registry API. It is meant to sit behind the reverse proxy on its own path, not
   on a public port. In Caddy:

   ```
   handle /registry/v1/* {
       reverse_proxy 127.0.0.1:8091
   }
   ```

   and set `FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER=x-forwarded-for`. Do **not** proxy the
   control process's `/health`; read it on the box (`curl 127.0.0.1:8091/health`).

   The control port has the buyer API's Host rule: bound to loopback, it answers only a
   request whose `Host` header names loopback or a host in `FUGAL_GATEWAY_ALLOW_HOSTS`,
   and refuses the rest with a 403. Caddy passes the public `Host` through, so put the
   site's host in `FUGAL_GATEWAY_ALLOW_HOSTS` in the **control** process's environment
   (`FUGAL_GATEWAY_ALLOW_HOSTS=fugalai.com`), or miners' calls through the proxy are
   refused. Check from outside: `GET https://<site>/registry/v1/terms` answers 200.

To turn it off again: unset `FUGAL_GATEWAY_MINERS` and restart both. Rows already in the
journal keep their miner fields; epochs not yet published stay unpublished until `control`
runs with miner supply on again.

## 4a. In the sealed gateway (no shell)

The sealed TD (docs/SEALED_GATEWAY_DESIGN.md) has no shell, its settings are the measured
compose, and its files are on an encrypted disk nobody can edit. Miner supply there:

- **Settings** are in `deploy/tdx/docker-compose.yaml` (`x-common-env` and `control`):
  `FUGAL_GATEWAY_MINERS=1`, `FUGAL_GATEWAY_ATTESTATION=real`, the relay upstream list, the
  miner model ids and provider lists (D2: Venice, SayGM, OpenRouter), the chain and its
  fallback, `FUGAL_EPOCH_INTERVAL=4320`, and the terms (`FUGAL_GATEWAY_MINERS_TERMS_*`).
  The relay upstream list, the model ids and the terms text are baked into the image
  (`deploy/relay-upstreams.image2.json` (image 3: `relay-upstreams.image3.json`; image 4:
  `relay-upstreams.image4.json`, the one the compose names from the image 4 release), `deploy/miner-model-ids.production.json`,
  `deploy/miner-terms.production.md`). Changing any of them is a new release.
- **The ledger signing key** comes from the sealed bundle (`ledger_signing_key`), never a
  file (section 7).
- **The registry** is `https://api.fugalai.com/registry/v1/*`, routed by the TD's own TLS
  front to `control`; `control`'s `/health` is never routed out. **The ledger** is
  `https://api.fugalai.com/ledger/inference/v1/...` (owner decision D6), served by the
  gateway's checked file reader from the folder the finalizer publishes into.
- **Operator actions** go through the operator view, `Authorization: Bearer <operator
  token>` (the bundle's `operator_token`):

  | Request | Does |
  |---|---|
  | `GET /ops/v1/miners` | `miners list`, as JSON, plus the kill switch's state |
  | `POST /ops/v1/miners/invite` `{"hotkey": "5..."}`, `/uninvite` | `miners invite` / `uninvite` |
  | `POST /ops/v1/miners/suspend` `{"target": "<hotkey or worker id>", "note": "..."}`, `/unsuspend` | `miners suspend` / `unsuspend` (next snapshot, ~30 s) |
  | `GET` / `POST /ops/v1/miners/supply` `{"on": false, "reason": "..."}` | **The kill switch (X0).** Off: no miner route is served from the next request (the serving process checks `<state dir>/supply-off.json` before the snapshot) and `control` writes snapshots with no worker. Registrations, probes, the finalizer and the ledger keep running; requests already served are still paid. `{"on": true}` lifts it. Outside the TD: `fugal-gateway miners supply off|on`. |
  | `GET` / `POST /ops/v1/miners/approved` (body: the signed document) | The approved relay images (D7). |

**The approved relay images (D7).** Make an approval key once, offline (`openssl genpkey
-algorithm ed25519`; it never goes into the TD or the bundle) and put its public key in the
compose as `FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY` (`fugal-gateway miners sign-approved`
prints it). For each list: take each `<base>:<compose hash>` from a signed
`inference-image-*` tag of fugal-subnet, with the base measured on a live TD that day; write
them one per line; run `fugal-gateway miners sign-approved --key <key> --entries <file>
--note "<why>" > list.json`; (the first list is `deploy/relay-approved.first.entries`: relay image 2 on both finney bases, `f4be9383…` and `19420d69…`, the 2026-12-13 firmware roll); push it with `curl -H "Authorization: Bearer $TOKEN"
--data-binary @list.json https://api.fugalai.com/ops/v1/miners/approved`. `control` applies
it at its next `registry-approved` pass and suspends workers on an image no longer listed.
A GCP firmware roll is then one signed push, not a gateway release.

## 5. Inviting a miner

Since 2026-12-16 this is automatic for every hotkey registered on SN70 (section 5a); the
command below is for a hotkey the job does not cover.

```
fugal-gateway miners invite 5Grw...          # the miner's HOTKEY, as SS58
```

Then the miner, with their own tooling:

1. reads `GET /registry/v1/terms` and the text behind it;
2. `POST /registry/v1/workers`: a signed registration naming their relay's endpoint, its TD
   key and TLS key, their provider slots, and the terms version they accept;
3. `POST /registry/v1/offers`: which catalog model they sell through which provider, at
   what discount off retail.

A worker serves once all of these hold: the hotkey is invited, it signed the current terms,
it is registered on the subnet, its relay's attestation verified and is fresh, and it has
passed three health checks and three capability checks in a row. `fugal-gateway miners
list` shows where each worker stands.

The miner sees the same, with hints, at `GET /registry/v1/miners/<hotkey>`, **signed by
that hotkey**. Without a signature the route answers only what an outsider needs (is the
hotkey registered and active, how many workers and offers, how many active or eligible):
no endpoint, no eligibility reason, no probe or attestation failure reason. The signed
request carries three headers, `X-Fugal-Timestamp` (Unix seconds, within 5 minutes),
`X-Fugal-Nonce` (16 to 64 random bytes as lower-case hex, new every time) and
`X-Fugal-Signature`: the hotkey's sr25519 signature (hex) over canonical JSON (sorted
keys, no spaces) of `{"schema": "fugal.inference.miner_status_request/1", "hotkey":
<hotkey>, "nonce": <nonce>, "timestamp": <timestamp>}`. A signed request is accepted once
(a replay is 409); wrong credentials are refused, never answered with the public view.

To stop a miner: `miners suspend <hotkey>` (or name one of its workers; in the sealed
gateway `POST /ops/v1/miners/suspend`). The suspension is on the hotkey, so registering
again under a new host name or port does not get round it, and it persists. It takes
effect at the next snapshot, 30 seconds by default. It deletes nothing: earnings already in
the journal are still paid. **Since 2026-12-16 do not use `uninvite` to remove a miner**:
open entry invites it again. Suspend it and add it to the
deny list.

## 5a. Open to every SN70 miner

Mechanism 1 is open to every miner registered on SN70. Nobody asks for an invite; a miner
registers on the subnet and is let in (section 5b does this inside the gateway). An invite on
its own serves nothing: a worker still needs the current terms signed, the subnet
registration, a verified relay on an approved image, and its health and capability checks
(section 5), so inviting a hotkey that runs no relay is harmless.

**To remove a miner:** `POST /ops/v1/miners/suspend {"target": "<hotkey>", "note": "..."}`
(persists, takes effect at the next snapshot), then add the hotkey to `deploy/miners/deny.txt`
with a comment. A suspended hotkey is never invited again. `uninvite` alone is undone by
open entry.

## 5b. Open entry inside the gateway (`FUGAL_GATEWAY_MINERS_OPEN`)

The same decision as 5a, made by the measured code instead of a job on another host
(2026-12-16; off by default, so a release without the setting behaves as before). With
`FUGAL_GATEWAY_MINERS_OPEN=1`:

- A signed write (a worker registration, an offer, a withdrawal) from a hotkey that is not
  invited yet is checked against the chain first: registered on the subnet at the finalized
  head, it is put on the invite list there and then (logged `invited by open entry`), and
  the write goes on exactly as for an invited miner; not registered, it is refused with 403
  `not_registered_on_subnet` and nothing is stored; the chain unreadable, 503
  `chain_unavailable` and nothing is stored. So every rule that reads the invite list (the
  snapshot, the checks, the miner's status) applies unchanged.
- The invite list stays as it is: `miners invite` still works, and an invited hotkey needs
  no chain read to write.
- **Removing a miner:** `suspend` (persists in the registry, carried across releases) and
  the deny list (`FUGAL_GATEWAY_MINERS_DENY_FILE`). A denied hotkey's writes are refused
  with 403 `denied` and its workers are suspended with reason `denied`, even if invited.
  `uninvite` is undone by the miner's next write, as by the job in 5a.
- A hotkey that leaves the subnet stays on the list and is simply not served
  (`not_registered_on_subnet` at the next chain refresh).

The control `/health` `registry` block says `"entry": "open"` or `"invite"` and how many
hotkeys are `denied`; `control` prints the same at start. With the setting on, the
an invite job is not needed.

**Revoking a relay image.** Edit the `FUGAL_GATEWAY_RELAY_APPROVED` file and remove the
entry. `control` re-reads the file every `FUGAL_GATEWAY_REGISTRY_TICK_S` seconds (job
`registry-approved`) and before every snapshot. When the list changes, every worker that
attested with an image no longer listed is suspended at once (attestation reason
`image_not_approved`) and a new snapshot without them is written straight away; the
serving process drops them when it reads it. They serve again only after attesting on an
approved image and passing their checks. A file that cannot be read, is empty, or holds a
bare base measurement is refused: the old list stays in force and the job reports the
error.

**Changing the terms.** `miners terms --version <new label> --file <new text>`. Every
worker of a miner who has not signed the new version stops being served until the miner
registers again. A version label names one text for good: the command copies the text into
the state directory and refuses the same label with different bytes.

**Publishing terms version 3** (version 2's party "Fugal Labs" and
true-class rule, plus section 3's content-handling obligations). Nothing is hard-coded: the
hash is the SHA-256 of the file's exact bytes. Copy `docs/INFERENCE_MINER_TERMS.md` from
the subnet release the relay image is built from to the box, publish it at its URL, then
run `fugal-gateway miners terms --version 3 --file INFERENCE_MINER_TERMS.md
--url <its public URL>` with the control unit's environment, and check `miners terms`
prints the same hash as `sha256sum` of that file. Tell miners first: each must accept again
(`scripts/inference_provision.py --terms-only`) and register again, accepting version 3,
before its workers serve again.

What version 3 asks of a miner, in short:

- **The true class.** A provider is listed under what it really is. A miner may not put a
  reseller, marketplace or aggregator account behind a provider id that the list files as a
  maker, cloud, host or attested host.
- **No provider-side logging of buyers' content.** No logging, storage or human review of
  request or response content at the provider; turn on the provider's no-retention setting
  where one exists. Where the relay can check (Vertex AI request-response logging, for
  example), it reports the state, and the gateway acts on it as below.

**Why a miner's provider is not served, in plain words.** `miners list` shows, under each
worker, one line per provider with its logging state and, for Vertex AI, the bound host.
The registry refuses or stops a provider for these reasons (what the miner sees at
`GET /registry/v1/miners/<hotkey>`):

| Reason | What it means | What the miner does |
|---|---|---|
| `target_missing` (registration refused) | A Vertex AI provider was registered without its project, region and models. | Register with the relay's target row for that provider. |
| `target_host` (registration refused) | A fixed-host provider was registered with another host, or a Vertex AI target's host is not the one its region makes (`<region>-aiplatform.googleapis.com`, `aiplatform.googleapis.com` for `global`, `aiplatform.us.rep.googleapis.com` / `aiplatform.eu.rep.googleapis.com`), or its region is not on the relay's list. A stored target that stops fitting (a list change) leaves that provider's routes out of the snapshot. | Register with the relay's target row; fixed hosts come from the relay's list. |
| `provider_target_differs_from_registration` (attestation) | The relay reports another project, region, host or model list than the one registered. | Register again with what the relay is really bound to. |
| route left out: `logging enabled`; fault `provider_logging_enabled` | The relay found request logging switched on at the provider (for the provider or that model), at attestation or in a reply. Its routes are off until a later attestation reports it off. | Switch the provider's logging off; the next attestation brings the routes back. |
| `provider_logging_unknown`, `checking_provider_logging` (probe) | The relay could not yet tell. | Wait for the relay's check, or fix the permission it needs to read the setting. |
| `provider_key_rejected`, `provider_token_service_failed` (probe) | The provider refused the key, or Google's token service failed. | Fix the key or service account. |
| `provider_not_accepted` (offer: 403 when posted, or the reason of an offer stored earlier) | The operator does not take offers through this provider at present (`FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS` or not named in `FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS`; at launch only Venice, SayGM and OpenRouter are accepted). | Offer the product through its maker's provider. |
| `no_catalog_model_id_for_provider` (offer) | The gateway has no exact model id for that product at that provider. | Offer it under the product's maker, or ask the operator to add the id. |
| fault `own_key_reply` | An OpenRouter reply served with the account's own provider keys (BYOK, `own_key_reply_refused`) or not proven otherwise (`own_key_unverified`). Not charged, not paid; the worker's routes take a failure mark. | Use an OpenRouter account without its own provider keys configured. |
| fault `relay_cut` | On an OpenRouter route only (the relay holds the stream's `[DONE]` back until it has seen the reply was not BYOK), the relay cut the stream and said why (`own_key_reply_refused` or `own_key_unverified`). Not charged, not paid. Three in a row with no served request between suspend the worker until it passes its checks again. A break or a timeout on such a route is not paid either, but is an ordinary failure and never counts toward suspension. Other providers' streams are not judged this way. | Use an OpenRouter account whose replies are not BYOK. |
| fault `zero_with_content` | The relay delivered text or a tool call while its usage frame reported, explicitly and with a zero cost, that nothing was used (policy `supplier_zero_with_content`). Not charged, not paid; the worker's routes take a failure mark. Three in a row with no served request between suspend the worker (reason `supplier_zero_with_content`), as for `relay_cut`. **Not a fault:** a reply that ended in the upstream's own error (finish reason `error`) with that zero report, such as OpenRouter's reply after Google's RECITATION filter stops a Gemini answer part way (2026-12-15). That is an ordinary failed request: settled at zero (`supplier_reported_nothing_used`), not charged, not paid, no failure mark, never a strike toward suspension; the buyer is told `error`. | Report usage as the provider gave it; never rewrite a usage frame. |
| fault `receipt_invalid` | A signed receipt names another host than the one the worker is bound to, another model, or other counts. | Run an approved image; nothing else produces a valid receipt. |

**What is checked on a served request.** A served request is checked against the relay's
attestation, the pinned TLS key and node key, the model echo, and the gateway's usage
bounds.

**Deploy order for a new relay image.** Deploy the gateway that supports it BEFORE adding
the image to `FUGAL_GATEWAY_RELAY_APPROVED`. Take the old image off the list once its
workers have moved.

**Supply tier of a miner route.** A miner route needs the mode its upstream's class needs
(docs/SUPPLIERS.md section 1): from the provider's row in `upstreams.json`, makers, clouds,
hosts and attested hosts are "Direct only"; `aggregator`, `reseller` and `marketplace`
providers (in the relay/clouds list: redpill, nearai, straitly, cheaperinference, engy,
chutes, moonmath, saygm, openrouter) serve "Best price" buyers only. The answer's `fugal.meta.upstream_class` and the journal's `upstream_class`
record which it was. A widened list is a new relay image: give the gateway the same file.

## 6. Served requests and reliability

Each attempt to serve a request through a miner is one journal row with the miner's hotkey
and worker id on it. `control` reads finished rows from the journal and counts them into
the worker's reliability tally (shown in `miners list` as `ok/fail`, and to the miner):

- settled or rejected (billing refused the buyer afterwards): served (a rejected request
  is served but earns nothing, see "What a miner is paid" below);
- the upstream answered with another model, or nothing reached the buyer: failed;
- abandoned because the relay or its provider failed: failed;
- abandoned because the buyer left before any byte, the gateway restarted mid-request, or
  the gateway itself errored: not counted either way.

Health and capability checks count into the same tally. The tallies are reliability
marks, not money. If `control` dies at exactly the wrong instant, up to 50 requests can be
counted twice; none is ever lost, and the ledger never waits for the tallies.

**What a miner is paid.** A miner earns only on dollars actually collected from the
buyer. Billing charges a request even when the buyer's credit does not cover it (the
balance goes negative) and reports the balance after the charge; the journal records how
much of the bill that balance covered (`collected_micro`), and the ledger pays the
miner's earning scaled by that fraction, rounded down. A request whose charge billing
refused for good (`rejected`, for example the buyer deleted the account mid-request) pays
nothing, and neither does an abandoned one. Money a buyer later tops up to cover a debt is
not paid out to miners. Miner routes are used only for a request that holds a reservation
of its worst-case charge at retail (the per-account exposure check in `serve`): a buyer whose
credit cannot cover it is served by another route or refused, and no miner is called. If
billing's first answer for a request is lost and a replay is needed, the gateway cannot know
the balance right after that charge (a replay reports the current one), so that request is
recorded as collecting nothing and pays the miner nothing; `/health` counts it under the
journal's `anomalies`. This happens only on a billing timeout or a crash mid-settlement.
During a promo bonus run (section 6b) a qualifying request is in the ledger at more than
its earning.

**Each offered model is checked on its own** (2026-11-29). An offer is eligible only
once its model passed its own check through the relay (the provider's check, which asks
the cheapest offered model, counts for that model). Since 2026-12-21 one dead model no
longer holds a whole provider back: the provider check skips a model the price refresh
last found missing from the supplier's own model list (`FUGAL_GATEWAY_PRICES`, the routes
`/health` reports as "does not list"), unless every offered model is in that state; and
after a check fails for a reason about the model (`probes.MODEL_FAULTS`: a plain upstream
404/400/410/422/5xx, `model_not_listed`, `model_not_available_to_account`,
`model_mismatch`, `model_not_in_target`, `model_not_public`), the next provider check asks
the next-cheapest offered model whose own last check did not fail that way; when all did
(after a provider-wide outage they all do), the one checked longest ago, so the checks go
round the offered models. When the provider becomes healthy again, every model whose row
shows a failure is checked once at once, and a model that just failed for a reason about
itself is checked again every 10 minutes until it has failed 3 times (then every 6 hours):
a dead model's offer goes out in about 70 minutes. When the last 3 different models all
failed with the same plain status (400, 422, 5xx) and none passes, the offer hint says the
provider or the relay looks down, or every model offered through it is gone (only rows of
products still offered count); a model's hint says "withdraw this offer" only while
another model through the same provider passes. Key, credit, logging, slot, saturation, transport and TLS failures do
not rotate. Still one request per check, and the provider still needs its passes in a row
on real requests; the dead model's offer stays out (`model_check_failing`, its hint names
the upstream model). The miner's status shows, per provider, `check_model`: the upstream
model its last provider check asked for. A model the account cannot use (a 404
`model_not_found`, a "does not have access" refusal) takes only that offer out, shown to
the miner as "Your provider account does not have access to this model" and on the
`fugal-gateway board` as "miner offer not served". A provider with no balance (402, OpenAI
`insufficient_quota`, Anthropic's "credit balance is too low", Google billing disabled) is
shown as "Your provider account has no balance". A check must also see usage reported.
Schedule: a healthy (or settled-failing) model is checked every 6 hours, a proving one
every 10 minutes; each check sends at most the model's probe cap (one token by default; a
model that thinks first carries its own cap, effort and timeout in the catalog). Worst
case for a worker offering 30 models: 120 checks a day, under $0.25 a day at catalog prices
even if every model used a 512-token thinking probe at $3.75 per million output tokens
(about $0.08 a day with the default probe, at most 16 output tokens, at $40 per million).

**Usage a miner can be paid for is bounded.** A request is billed, and its miner paid, on
the token counts the relay reports, within an input bound and an output bound
(docs/CONTRACTS.md section 4). Usage reported beyond the bounds is billed and paid at the
bound and recorded; repeated anomalies suspend the worker, and the miner sees a plain-words
reason (the model's input allowance may be too small: tell the operator). A provider's own
400 makes the gateway try one more route; repeated refusals that other workers on the same
provider serve can hold that one (provider, model) offer out for a while (shown with its
reason under `held_offers`).
The operator view's `input_ratios` and the board show each worker's reported input against
the estimate.

When the journal file is opened by this version for the first time it is upgraded in
place (to schema 3): requests already settled are recorded as fully collected, so nothing
already earned changes; requests still waiting for billing are marked in doubt (their
collection is recorded as nothing unless billing's first answer arrives); everything
settled afterwards is measured.
## 6a. The new-miner ramp (`FUGAL_GATEWAY_MINER_RAMP`)

Owner decisions 2026-12-16 and 2026-12-17; off by default, so a release without the setting
behaves as before. With it on, a new miner earns its share of traffic: each hotkey has a tier
from its **credited answers**, and the tier caps how much of the traffic it may take.

- **Credited answers** (`registry/ramp.py`, `credited_answers` and `CREDITED_ANSWER_SQL`)
  are the hotkey's settled journal rows that served the buyer (the "served" rule of section
  6, settled only: a row billing rejected is not counted, nor one where nothing was used)
  and that a paying customer paid for:
  - the paid tier (not the free tier or a stake allowance), from an account that had bought
    credit when the request was admitted (`purchased_ever`; not one funded only by the
    starter credit);
  - the whole bill collected, and at least **$0.0005**;
  - at any price (2026-12-23: until then an answer billed more than 50% below the
    catalogue's retail rates earned no credit; that limit is removed, and since the count
    is taken over the whole history, earlier answers of that kind count from then on);
  - each **buying account** credits one hotkey at most **20** answers, ever, and each
    **ledger epoch** at most **40**.

  Summed over all the hotkey's workers, over the journal's whole history (so miners that
  served before this rule start at the part of their history that meets it). Health and
  capability checks never count. So a tier at N credited answers needs at least N/20
  distinct paying accounts and N/40 epochs of service.
- **Reliability credit.** A row counts as served or failed by the "served" rule of
  section 6 alone, at any price (2026-12-23; rows counted before that date are not
  counted again).
- **A tier** (`FUGAL_GATEWAY_MINER_RAMP_TIERS`) caps two things for the hotkey: its
  requests **in flight** at once in the serving process, and the **buyer dollars
  collected** on its answers since the last ledger epoch closed (the pool gate's window,
  section 6). The code's defaults (production differs, below):

  | Credited answers | In flight | Collected per epoch | Needs at least |
  |---|---|---|---|
  | 0 to 19 | 2 | $5 | |
  | 20 to 79 | 4 | $20 | 1 paying account |
  | 80 to 249 | 8 | $80 | 4 paying accounts, 2 epochs |
  | 250 and up | no cap | no cap | 13 paying accounts, 7 epochs |

  A mainnet epoch is 360 blocks (about 72 minutes, 20 a day), so a new hotkey can take about
  $100 of buyer spend a day from its first answer, and one serving real customers reaches no
  cap within a day or two of steady paid traffic.

  **Production** (the sealed compose; owner 2026-12-29): `0:32:-,20:48:-,80:64:-,250:-:-`,
  that is 32, 48 and 64 requests in flight below 20, 80 and 250 credited answers, no cap
  from 250, and **no per-epoch dollar cap at any tier**. The only dollar limit is the pool
  gate (section 6), which closes all miners together at 95% of the epoch's pool; one
  unproven miner may therefore take all miner traffic up to it, bounded by its in-flight
  cap, failover on error and the flaky/slow rule.
- **How it applies.** `control` writes each worker's `ramp` (`tier`, `successes`,
  `max_concurrent`, `open`) into every snapshot (every 30 s). The serving process leaves out
  the routes of a hotkey whose `open` is false (until the next epoch) or whose calls in
  flight reach `max_concurrent`. Everything else is unchanged: among the routes offered,
  the selector orders by price, the reliability charge and the flaky/slow rule as before.
  The cap is applied when routes are offered.
- **A failed journal read** keeps the last good reading; with none yet, every hotkey is
  taken as new (tier 0), never as proven.
- **What the miner sees:** its signed status view has `ramp` (`tier`, `successes`,
  `max_concurrent`, `open`), null while the ramp is off.
- **What the operator sees:** the control `/health` `ramp` block (`enabled`, `tiers`,
  `hotkeys_by_tier`, `closed_for_epoch`), and the serving `/health` `miners.ramp` block
  (`hotkeys`, `capped_now`, `closed_for_epoch`). Counts only, never a hotkey.

## 6b. The promo bonus on miner pay (`FUGAL_GATEWAY_MINER_PROMO_BONUS`)

Owner decision 2026-12-23; off by default, so a release without the setting pays exactly as
before. Rule and wording of record: docs/CONTRACTS.md section 4, "The promo bonus".

- **What it does.** In the ledgers of the epochs the setting names, a qualifying request
  earns its miner the stated share more than its effective earning. At `1000` a request
  that earned $1.00 is in the ledger at $1.10.
- **Who pays.** Nobody's dollars. A miner is paid in alpha from the epoch's miner pool. While
  the pool is not full, the bonus is alpha that would have burned. Once the pool is full it
  comes out of the share of the earnings that carry no bonus. On a bonus request the ledger
  pays the miner more than the buyer paid Fugal.
- **Which requests qualify.** An account that has bought credit paid the whole bill from its
  credit balance, and the bill was at least $0.0005. Not: a request paid from a lock
  allowance, one from an account that has never bought credit, or one the buyer's credit did
  not cover. Once an account has bought credit, starter credit it still holds counts: the
  two cannot be told apart. These are the same row conditions the ramp uses (6a); the
  ramp's per-buyer and per-epoch caps do not apply here.
- **The cap.** None of its own is needed: a miner's pay is already bounded by the pool, so
  at most `bp / (10000 + bp)` of the pool can be bonus (about 9% at `1000`). The pool gate
  counts the bonus, so miner supply still closes at 95% of the pool.
- **It ends itself.** The setting has no form without a last epoch, and a run is at most
  600 epochs (30 days). To end it sooner, ship the setting empty or with an earlier last
  epoch; a ledger already published is never rebuilt.
- **The standing bonus** (`FUGAL_GATEWAY_MINER_STANDING_BONUS`, owner 2026-12-29). The one
  bonus with no end: `<bp>:<first epoch>`. From its first epoch on, every epoch the promo
  run does not cover pays it, on the same qualifying requests and with the same cap; a
  promo epoch pays the promo's rate instead, never both. Production: `1100:27475`, the epoch
  after the 10% promo's last. It is still a line of the measured compose: a release that
  drops it ends the bonus, which is why `tests/tdx/test_compose_release.py` pins it. To
  change it, ship a new value with a first epoch that has not started; announce it first.
- **Late epochs.** The ledger that pays a request decides. With the receipt bundle off, a
  late epoch is carried into a later ledger and takes that ledger's bonus: the last epoch
  of a run, if late, is paid without it; an epoch from just before the run, if carried into
  the run's first ledger, is paid with it.
- **The lockers'/buyers' split leaves it out.** `payer_split`, the lock records and the
  demand measure count what buyers and lockers paid for, so during a run they sum to the
  ledger total less the bonus. The demand fee, if on, reads slightly low.
- **Choosing the epochs.** Use the ledger's `epoch_index` (`finalizer.last_published` in
  the control `/health`, and `epoch_index` in each `epoch_summary.json`). Set the first epoch to one
  that has not started when the release goes live, so every ledger of the run is built by
  the release that carries the setting.
- **What does not change.** The buyer's price, the bill, the journal row, the tier caps
  (6a, which count collected dollars), the lock-allowance split and the buy-and-burn
  (`tools/burn_miner_revenue.py`, which works from dollars collected).
- **Validators and the site.** Validators read the earnings the ledger states and need no
  release. The public ledger has no separate field for the bonus: the setting is a line of
  the measured compose file, which is where anyone can read it.
- **Before the setting is switched on,** two public texts state the earning rule with no
  bonus and must be brought in line, or they are false for the length of the run: the
  site's ledger page ("Dollars served ... counted only on what buyers paid", `fugal-web`
  `src/pages/ledger.astro`) and the public miner guide ("You earn only on what the gateway
  collected", `fugal-subnet` `docs/INFERENCE_MINING.md`).
- **The miner terms are not changed for a bonus** (owner, 2026-12-23: "whatever is
  standard"). Section 5 of the terms states what a served request earns; a bonus is paid on
  top of that, for a stated run, and is announced with its epochs. It takes nothing from a
  miner that the terms give. A new terms version stops every worker until its miner
  registers again (section 5, "Changing the terms"), which is too high a price for a
  promotion. When the terms next change for another reason, add one sentence: the operator
  may add a time-limited bonus to the earning, announced with its epochs, and a bonus
  promises nothing beyond its stated run.

## 7. The ledger signing key

Validators accept an epoch's ledger only if `manifest.sig` verifies against the public key
**pinned in the subnet release**. The gateway holds the private half in one file.

**Create it** (once, on the box, as the gateway's user):

```
openssl genpkey -algorithm ed25519 -out /etc/fugal/ledger-2026-11.key
chmod 600 /etc/fugal/ledger-2026-11.key
FUGAL_GATEWAY_LEDGER_KEY_FILE=/etc/fugal/ledger-2026-11.key fugal-gateway miners ledger-key
```

The last command prints the key id and the public key in hex. The public key is what goes
into the subnet release. It is also printed when `control` starts and is in the control
`/health` (`finalizer.public_key`). The private key is never printed, logged or put in an
environment variable.

**Rotate it:**

1. Create a new key file next to the old one. Do not overwrite the old file.
2. Print its public key (`miners ledger-key` with the new path).
3. Pin the new public key in a subnet release and wait until validators run that release.
   **Do not switch the gateway first**: a ledger signed with a key validators do not pin is
   rejected, and that epoch's miners are not paid for it. Whether validators can pin the
   old and the new key together for an overlap is a property of the subnet release; if they
   pin only one, the switch has to land between two epochs on both sides.
4. Stop `control`, point `FUGAL_GATEWAY_LEDGER_KEY_FILE` at the new file, start `control`.
   Check the public key it prints.
5. Published epochs are untouched (they are immutable and name their key in
   `manifest.key_id`). An epoch that was built but not yet uploaded is built again and
   signed with the new key at the next tick.
6. Keep the old key file until validators have scored the last epoch it signed (two epochs
   later), then destroy it.

If the key may have leaked, do the same without delay, and rotate the storage credential
too: the key signs, but only the credential can write where validators read.

## 8. Reading `/health`

### Serving process: the `miners` block

`GET /health` on the buyer API gains one key while miner supply is on. Everything else in
that answer is unchanged, and `status` does not depend on it: buyers are still served by
the other suppliers when miners are not.

| Field | Meaning |
|---|---|
| `snapshot` | `ok`: miner routes are being offered. `missing`: `control` has not written one. `stale`: the last one is older than the age limit, so `control` has stopped or is stuck; no miner is served. `malformed` or `unreadable`: the file is damaged or not ours to read. |
| `detail` | One sentence for any state but `ok`. |
| `written_at`, `age_s` | When `control` wrote the snapshot in use. |
| `workers`, `routes` | Active workers and routes on offer right now. |
| `logging` | Counts of worker providers by the provider-side logging state their relay attested: `verified_off`, `enabled` (those routes are off), `unknown`, `not_verifiable`. |
| `ramp` | Only while the snapshot carries the new-miner ramp (section 6a): `hotkeys` it names, `capped_now` (kept out right now: closed, or at their in-flight cap) and `closed_for_epoch`. |
| `catalog_sha256` | The catalog this process prices with. Must equal the control process's. |

### Control process: `GET http://127.0.0.1:8091/health`

Served on the control port whether or not miner supply is on. `status`, `jobs` and
`journal` are always there; `registry`, `feedback`, `finalizer` and `chain` exist only
with miner supply on; `lock_records` only with miner supply and a stake feature on; `credits` exists only while a credit job is on and is described in
`docs/CREDITS_OPERATIONS.md` ("Reading the control `/health`"). The Host rule of section 4
applies to it.

| Field | Meaning |
|---|---|
| `status` | `ok`, or `degraded` when any job's last run failed, the journal cannot be read, an epoch is late and waiting, or a recent epoch is in conflict or was dropped. |
| `jobs.<name>` | One entry per job: `interval_s`, `runs`, `failures`, `last_error` (an exception class name, or null when the last run was clean), `last_run_at` (Unix seconds), `last_run_age_s`, `last_duration_ms`. A job that fails is run again at its next interval and never stops the others. |
| `journal` | What the journal still owes (open, unsettled, rejected, stuck), as on the buyer API. |
| `registry.netuid` | The subnet miners must be registered on. |
| `registry.attestation` | `real`. If this says `mock` on the real site, stop and fix the configuration. |
| `registry.terms_version` | The version miners must have signed. |
| `registry.catalog_version`, `catalog_sha256` | The catalog offers are priced from. |
| `registry.miners`, `invited` | Hotkeys known, and how many are invited. |
| `registry.entry`, `denied` | `open` when `FUGAL_GATEWAY_MINERS_OPEN=1` (section 5b), else `invite`; how many hotkeys the deny list names. |
| `registry.workers` | Counts by state: `active` (served), `pending` (attesting or on probation), `suspended`. |
| `registry.snapshot` | `written_at`, `age_s`, `workers`, `routes` of the last snapshot written; null before the first. |
| `ramp` | The new-miner ramp (section 6a): `enabled`; with it on, `tiers`, `hotkeys_by_tier` and `closed_for_epoch`. |
| `feedback` | `served`, `failed`, `neither`: requests counted since this process started. `window`: counted requests still waiting for their epoch to close. `last_pass_age_s`. |
| `finalizer.key_id`, `public_key` | The ledger signing key in use (public half). |
| `finalizer.blocks_per_epoch` | The epoch length from the subnet package. Mainnet: 360. |
| `finalizer.last_tick` | The last tick: `ok`, the finalized `head_block` it saw, `error`, and `actions`, a list of `[epoch, action]` with action `closed`, `published`, `already_published`, `late`, `retry`, `conflict` or `dropped`. |
| `finalizer.epochs_recorded` | How many epochs the state directory has a record of. |
| `finalizer.last_closed`, `last_published` | Epoch indexes. In steady state both move forward once per epoch (72 minutes on mainnet). |
| `finalizer.promo_bonus` | The promo bonus in force (section 6b): `bp`, `first_epoch`, `last_epoch`; `null` when none is set. |
| `finalizer.standing_bonus` | The standing bonus in force (section 6b): `bp`, `first_epoch`; `null` when none is set. |
| `finalizer.open` | Epochs closed but not yet published or declared late. Normally empty or one. |
| `finalizer.late_waiting` | Late epochs whose earnings are waiting to be carried. Section 9. |
| `finalizer.conflict`, `dropped` | Epochs in conflict, or given up, among the newest 24. Section 9. |
| `lock_records.last_error` | The lock allowance's per-epoch records (`lock_records.sqlite`): null, or the error class of the last attempt to write them after a finalizer tick (retried every tick; the finalizer's own result is never affected). |
| `chain` | `reader` (`substrate` on a real deployment), `network` (the setting), `genesis` (the hash read from the chain at start; finney's begins `0x2f0555cc`), and `reconnects` (how many times the connection was remade). This is the one reader of the process: the credit jobs read through it too. |

The jobs: `reconcile` (as before), `registry-terms` (picks up a terms change),
`registry-approved` (picks up a change to the approved relay image list), `registry-chain`
(is each miner still registered on the subnet), `registry-attest`, `registry-probe`,
`registry-snapshot`, `miner-feedback`, `finalizer`; and, when switched on, the credit jobs
`gamma-credit` and `stake-grants`, reported the same way.

What a `last_error` usually means:

| Job | `last_error` | Look at |
|---|---|---|
| `finalizer` | `FinalizerRetrying` | A step failed and will be tried again: the chain could not be read, there is no fresh TAO/USD price at the epoch's first block, or the storage is down. `finalizer.last_tick` and the log say which. It becomes a late epoch only if it lasts past the cutoff. |
| `finalizer` | `FinalizerConflict`, `FinalizerDroppedEarnings` | Section 9. |
| `registry-terms` | `ConfigError` | `terms.json` or the kept text is damaged. The previous terms stay in force. Set the terms again. |
| `registry-approved` | `ConfigError`, `AttestationConfigError` | The approved image file cannot be read, is empty, or has an entry without a compose hash. The previous list stays in force. Fix the file. |
| `registry-chain`, `registry-attest`, `registry-probe` | anything | The chain or the verifier's own setup. Workers keep their last verdict until it is too old (`FUGAL_GATEWAY_ATTEST_MAX_AGE_S`, one hour for the chain check), then stop being served. |
| `registry-snapshot` | anything | The state directory: disk full, permissions. Miners stop being served once the last snapshot is too old. |

## 9. When the finalizer reports something

Background: epoch E can be published from the first block of E+1 until 60 blocks before
E+2 starts. The ledger's pinned block (where the pool inputs are read) is exactly the first
block of E+1. Validators score E while E+1 completes: a validator that finds the ledger not
published yet asks again about every minute, and burns that epoch's mechanism-1 weight once
if it is still not usable 35 blocks before E+2 starts (30 blocks before the validator's own
weights deadline, which is 5 blocks before the epoch ends). A ledger that is not there by
then is of no use to them.

### A late epoch (`finalizer.late_waiting`, log line "is LATE")

The publishing window passed before the ledger was out. Nothing is published for that
epoch, ever. **Its earnings are not lost**: they go out in the next ledger that is
published on time, whose `epoch_summary.json` names the late epoch in `carried_from`.

What to do:

1. Find out why. It is almost always one of: `control` was down for more than an hour; the
   chain could not be read; the chain had no fresh TAO/USD price at the epoch's first
   block; the storage refused writes. `jobs.finalizer`, `finalizer.last_tick` and the log
   (`finalizer:` lines) say which.
2. Fix that. Do not publish anything by hand.
3. Watch the next epoch: `late_waiting` empties and `status` returns to `ok` when the next
   ledger is published.

At most three late epochs can be carried at once. If a fourth is waiting, the oldest is
**dropped**: the log has an error line, "DROPPED epoch", with the nanodollars per miner
that will not be paid by the ledger, and the epoch appears in `finalizer.dropped`. Paying
those miners some other way is then your decision; the gateway will not.

### A conflicting epoch (`finalizer.conflict`, job error `FinalizerConflict`)

The storage already holds a finalized ledger for that epoch, and it is not the one this
process built. The gateway overwrote nothing, and it does **not** carry that epoch's
earnings forward, because the ledger that is there may already have paid them.

It means two writers. In order of likelihood: a second `control` process is running against
the same storage (another box, or an old one that was not stopped); the journal or the
state directory was restored from a backup and this process rebuilt an epoch that was
already out; someone wrote to the bucket. The late epochs that the conflicting epoch would
have carried are not carried again either (the other ledger may have paid them), also
after the state directory is restored from a backup; check them in step 2 as well.

What to do:

1. Stop every `control` process but one. Find the other writer before anything else.
2. Compare the published ledger with what this process built. The built files are in
   `<miners dir>/finalizer/artifacts/<epoch id>/`; the published ones are under
   `inference/v1/<epoch id>/` in the storage. `diff` the two `aggregated.jsonl`.
3. If the published ledger has the same rows, nothing is owed and nothing needs doing.
4. If it lacks earnings that the local one has, those miners were not paid for that epoch.
   Published epochs are immutable and validators may already have scored it, so there is no
   command that re-issues it. Settle it with those miners directly.
5. Never delete `_FINALIZED` from the storage to make the conflict go away.

The epoch stays listed in `finalizer.conflict`, and `status` stays `degraded`, until 24
newer epochs have passed.

### Mock attestation on mainnet

It cannot be configured. `FUGAL_GATEWAY_ATTESTATION=mock` is refused when the network
setting names mainnet, refused again when the connected chain's genesis hash is finney's,
and refused a third time by the registry itself. If the chain cannot be read there is no
mock either. A chain connection that drops and comes back on a different network is
refused. `FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE=1` is refused unless attestation is `mock`.

## 10. Offline rehearsal

A rehearsal runs the two real processes against a local chain, a relay in mock mode and a
stand-in provider. On top of the usual variables:

```
FUGAL_GATEWAY_MINERS=1
FUGAL_GATEWAY_MINERS_DIR=/var/tmp/fugal-rehearsal/miners
FUGAL_GATEWAY_ATTESTATION=mock
FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE=1
FUGAL_GATEWAY_CHAIN_NETWORK=ws://127.0.0.1:9944
FUGAL_GATEWAY_NETUID=<the local subnet>
FUGAL_EPOCH_INTERVAL=<as the local validator sets it>
FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS=<less than one epoch, in blocks>
FUGAL_GATEWAY_FINALIZER_S=5
FUGAL_GATEWAY_LEDGER_KEY_FILE=/var/tmp/fugal-rehearsal/ledger.key
FUGAL_GATEWAY_LEDGER_DIR=/var/tmp/fugal-rehearsal/ledger
FUGAL_GATEWAY_RELAY_UPSTREAMS=/var/tmp/fugal-rehearsal/upstreams.json
FUGAL_GATEWAY_PROBE_HEALTH_S=5
FUGAL_GATEWAY_PROBE_PROVING_S=5
FUGAL_GATEWAY_MINERS_SNAPSHOT_S=5
FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S=30
```

```
fugal-gateway miners terms --version rehearsal-1 --file terms.txt
fugal-gateway miners invite <the rehearsal miner's hotkey>
fugal-gateway control --check && fugal-gateway control
fugal-gateway serve --check && fugal-gateway serve
```

`control` prints `attestation: MOCK` in capitals. Only a paying buyer reaches a miner, and
only for a named model whose request holds a reservation at the miner's retail bill:
free-tier requests never do, and neither does a router pick (`fugal/auto`, or a model name
the catalog does not list, which becomes a router pick) unless the router-miner switch is
on. A router pick can use a miner route if a signed parity record names it (the parity tool
refuses miner routes, `docs/PARITY.md`), or, since 2026-12-29 with
`FUGAL_GATEWAY_ROUTER_MINER_SUPPLY=1` and the vetted switch, when the miner's price is at or
under the pick's bill cap and its relay carries the pick's settings (docs/CONTRACTS.md 3,
"Vetted miners"). Under relay image 3 no production pick qualifies: every menu entry
sets a reasoning effort, and image 3's SayGM and Venice entries document none. Relay image
4 (relay 2.1.0) documents `reasoning_effort` on both, so from the release that reads its
list the menu's SayGM and Venice entries can be served by miners; that release suspends
relays older than 2.1.0 (`FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION`), because they refuse the
reasoning field. Image 4 also adds `saygm_gemini` (SayGM's generateContent API, accepted
from that release). "Paying" is paid credit, the stake allowance, or a
hotkey's gamma-funded account (`docs/CREDITS_OPERATIONS.md`): all three earn the miner the
same, on what was collected.

## 11. Limits to know about

- **An account that has never bought credit is not served by miner routes** (402
  `miners_need_purchase`; owner decision 2026-12-13). The account's first purchase opens
  miner routes to it. Billing checks it a second time (`handlers.charge.decide`). The stake
  allowance of a hotkey account (which always counts as a purchaser) is unchanged. **Exception
  (tokenomics v8, owner decision 2026-12-19): the lock is enough.** Such an account may
  spend its lock ALLOWANCE at miners: the request is allowance-only (never its starter
  credit; never split onto credit at settlement), priced by the cheapest-route guard; see
  `docs/CREDITS_OPERATIONS.md` ("Serving the allowance").

- **Tokenomics v8 (2026-12-19): stake-allowance and hotkey requests are served by miners
  only.** The reverse of the rule above: those two payers never reach a supplier Fugal
  pays dollars for, and failover after a miner fails stays on miners. With no miner left, a
  hotkey request is refused (503 `hotkey_needs_miner` while miners serve the model, else 400)
  and an allowance request falls back to the account's paid credit or is refused; the table
  is in `docs/CREDITS_OPERATIONS.md` ("Miners only"). An allowance pays only a miner priced
  strictly below the cheapest non-miner route the catalog lists for the model (the
  cheapest-route guard, rate by rate: every token class and context tier at or below Fugal's
  lowest rate, strictly below on input and output).

- **Tokenomics v8 (2026-12-19): the pool gate is two switches when a stake feature is on.**
  The snapshot (version 5) carries `lockers_open` and `buyers_open` beside `open`; a relay
  offers its routes while either is open and the answer path applies the payer's own. With
  no stake feature on the snapshot stays version 4. An older (or rolled-back) `serve` reads
  version 5 as malformed and offers NO miner route to anyone: upgrade `serve` before
  switching a stake feature on, and switch the stake features off in `control` before
  rolling `serve` back (`docs/CREDITS_OPERATIONS.md`, "Serving the allowance").

- Relay receipts are verified with the TD key the relay's attestation bound, which the
  snapshot (version 2) carries per worker. A valid receipt is "valid"; a bad one is
  "invalid" and counts as a worker fault. A version 1 snapshot, written by a `control`
  older than this change, is still served, but it holds no keys: its receipts are
  "unverifiable" (not a fault) and `serve` logs a warning each time it loads one. Upgrade
  `control` and the next snapshot carries the keys. An older `serve` refuses a version 2
  snapshot as malformed and serves no miner, so upgrade `serve` first.
- Three wire formats are served through relays: OpenAI, Anthropic (Messages) and Gemini
  (`generateContent`). Which one a provider uses comes from the relay image's
  `upstreams.json` (`FUGAL_GATEWAY_RELAY_UPSTREAMS`); a provider not listed there is treated
  as OpenAI, and a provider on any other wire is left out of serving with a warning. The
  Anthropic and Gemini formats (`fugal_gateway/wire/outbound_anthropic.py`,
  `outbound_gemini.py`, `suppliers/miner_relay.py`) were written to the providers'
  documented formats and tested against hand-written fixtures. They have **not** been
  checked against the real providers: do not rely on them until one real answer through
  each has been seen. A Gemini offer whose upstream model is not a plain id (letters,
  digits, `.`, `_`, `-`, optionally `models/<id>`) is left out of serving.
- `upstreams.json` and the catalog are read at start. Changing one means restarting both
  processes. (The approved image list is re-read while running.)
- The chain reader and the S3 publisher were written from the runtime source and the S3
  reference and are tested against stand-ins. Rehearse against a real node and a real
  bucket before mainnet.
