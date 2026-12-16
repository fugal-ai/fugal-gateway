# Design: the Fugal gateway in sealed hardware

How the gateway runs inside one Intel TDX confidential VM ("TD"), what its attestation proves,
and how a reader rebuilds the image and compares. Facts marked "measured" were seen on our own
TDs. "TO CONFIRM" means nobody has checked it yet.


## The answer

- **Put the whole gateway in one GCP Intel TDX confidential VM ("TD"), run by dstack the same
  way our miners and relays run.** One TD holds the serving process, the router, the control
  process (reconciler, miner registry, ledger), the head follower and the live-data writer.
  They share one journal file, so they cannot be split.
- **TLS ends inside the TD.** `api.fugalai.com` points straight at the TD's own fixed IP
  address. The existing web server's Caddy is no longer in the path for the API. Only then can the attestation
  name the key your connection uses.
- **New public endpoint: `GET https://api.fugalai.com/attestation?nonce=<hex>`.** It returns
  an Intel-signed TDX quote whose `report_data` is
  `SHA-512("fugal-gateway-attest/1" ‖ sha256(TLS public key) ‖ nonce)`. A reader checks
  Intel's signature, checks the TLS key against the one their own connection sees, and replays
  the event log to the compose hash. The compose names the image by digest. They then rebuild
  that image from the published code and compare.
- **Secrets go in over the sealed channel the relay already uses.** the operator's tool checks the
  quote first, then encrypts the keys to a key that exists only inside the TD. dstack's own
  key service (KMS) does not boot on GCP (measured), so it is not an option.

---

## 1. What runs where after the change

### Inside the TD (one dstack app, one compose file, all measured)

| Container | What it does |
|---|---|
| `tls` (Caddy, pinned by digest) | Ends TLS for `api.fugalai.com` on 443, and answers port 80 only for redirects. Gets its certificate from inside the TD. Passes requests to `gateway`. |
| `gateway` (`fugal-gateway serve`) | The public API, the router (fugal-core, torch, Qwen3-0.6B), billing, holds. The rule stays: one serving process. |
| `control` (`fugal-gateway control`) | Reconciler, miner registry (`/registry/v1`), the per-epoch ledger and its signing key, supplier attestation checks (SayGM). |
| `follow` (fugal-core `follow_champion.py` in a loop) | Reads the subnet's public reveals. Checks a new champion head with the parity checks. Writes the head pointer. |
| `live` (`fugal_gateway.live` in a loop) | Builds the latency, stats and status files the site shows. |
| `attest` (new, small) | Serves `/attestation`. Asks the dstack guest agent for quotes. Also runs the sealed provisioning port. |

All of them share one encrypted data volume. It holds the journal (SQLite), the registry
store, the cached certificate and the follower's head store. The volume is dstack's LUKS
disk, and its key is sealed to the TD's virtual TPM.

### Outside the TD (unchanged, or nearly)

- **The static site** (`fugalai.com`, fugal-web) stays on its own server behind its Caddy, with
  the other site services. None of them carries API requests.
- **Supabase** stays as it is. It holds accounts, keys, balances and billing rows. It holds
  no prompts. The gateway reaches it with the service key from inside the TD.
- **The suppliers** (Venice, SayGM, the miners' relays, and OpenRouter's pinned router call
  for `fugal/auto`) are outside. Whether they are sealed is gate 5, not this design.
- **The external check and Telegram alerts** (`fugal-gateway check`, fugal-web's status
  probe) stay on that server. They test the TD from outside, as a customer would.
- **Old paths on `fugalai.com`:**
  - `/live/*` and `/ledger/*`: a small timer on the web server copies the TD's public files into
    the site's shared directory. The site and validators keep their URLs. These files hold no
    secrets.
  - `/registry/v1/*` moves to `api.fugalai.com/registry/v1`. A miner registration carries
    the miner's node secret, so it must end inside the TD too.
  - `fugalai.com/v1/*` stays as a compatibility path. the web server's Caddy passes it to the TD over
    TLS. **It is not sealed end to end, because Caddy sees it in the clear.** The docs already
    give only `api.fugalai.com` as the base URL. The site's own pages move to it (next point).
- **The site's browser pages** (Playground, Usage, the signed-out route preview) call
  same-origin `/v1` today. That goes through the web server in the clear. They must call
  `https://api.fugalai.com/v1` with CORS (`FUGAL_CORS_ORIGINS=https://fugalai.com`).
  "Same-origin" was a convenience (`API` base `""`), not a security rule
  (fugal-web `docs/ARCHITECTURE.md`). The gateway takes the Supabase session as a bearer
  token, not a cookie, so CORS works.

### What "even from us" means here

Once this ships, it holds as follows.

- **What we cannot do:**
  - Read request or response content in the TD's memory or on its disk. The TD has no SSH
    and no debug mode, and its logs are private.
  - Swap in other code without the attestation showing a different compose hash.
- **What we still can do:**
  - Stop the TD. That affects availability, not secrecy.
  - Change DNS. CAA records and the per-connection TLS-key check make this visible (section 2).
  - Ship a new image. It shows up as a new compose hash, and its code is public.
  - Read billing metadata in Supabase. It holds ids, models, tokens and money, never content.

The suppliers still see the requests they serve. That is the subject of gates 5 and 6.

---

## 2. The attestation endpoint

### Request

`GET https://api.fugalai.com/attestation?nonce=<16 to 64 bytes as hex>`

- No key needed. Rate limited per address. At most 2 quotes run at once (the relay's limit).
  A quote takes about a second.
- It is not under `/v1`, so no SDK mistakes it for a model endpoint.
- `site.json` gets `verify.attestationUrl = "https://api.fugalai.com/attestation"`.

### Response (`schema: fugal-gateway-attestation/1`)

```json
{
  "schema": "fugal-gateway-attestation/1",
  "nonce": "<your hex, echoed>",
  "tls": {
    "host": "api.fugalai.com",
    "spki_sha256": "<sha256 of the served certificate's public key, DER SubjectPublicKeyInfo>",
    "cert_sha256": "<sha256 of the served certificate>"
  },
  "report_data": "<128 hex = SHA-512('fugal-gateway-attest/1' || spki_sha256 || nonce)>",
  "tdx_quote": "<hex: the raw Intel TDX v4 quote, for standard tools>",
  "dstack": "<hex: the guest agent's whole answer (quote, event log, Google TPM quote): the bytes fugal_subnet.tee.verify.unwrap_attestation takes>",
  "event_log": [ "... RTMR3 events: app-id, compose-hash, instance-id, ..." ],
  "measurements": { "mrtd": "...", "rtmr0": "...", "rtmr1": "...", "rtmr2": "...", "rtmr3": "..." },
  "build": {
    "release": "gateway-tdx-v2026.12.xx",
    "commit": "<git commit>",
    "image": "ghcr.io/fugal-ai/fugal-gateway@sha256:...",
    "compose_hash": "<sha256 of app-compose.json>",
    "app_compose_url": "https://github.com/fugal-ai/fugal-gateway/blob/<tag>/deploy/tdx/app-compose.frozen-<tag>.json"
  },
  "router": {
    "head_sha256": "...", "protocol": 5, "epoch": "e...",
    "backbone": "Qwen/Qwen3-0.6B@c1899de289a04d12100db370d81485cdf75e47ca"
  },
  "suppliers": [ { "id": "venice", "sealed": true, "checked_at": "..." } ]
}
```

- `build` and `router` are statements by the measured code. The hardware does not sign them.
  The reader proves the code through the compose hash. The served head is data the code
  follows from the subnet's public reveals, so the reader checks `head_sha256` against the
  reveal. The doc says this plainly.
- `suppliers` is the hook for gate 7's "whole path". It shows each supplier's latest
  attestation result, which the gateway already checks for SayGM. A reader can rerun each
  supplier's own check with the commands on /verify.
- Later, for gate 6, a second key joins `report_data` (section 2, last part). The schema
  name changes when it does.

### How the TLS key is bound

- The `tls` container makes the certificate's private key inside the TD. The key never
  leaves.
- The `attest` container does not trust a file for the key. It opens a TLS connection to its
  own `api.fugalai.com:443` and hashes the key it is actually served, exactly what a
  customer sees, then puts that hash into `report_data` with the nonce.
- The quote is fresh because of the nonce. It names the key because of the hash. It names
  the code because of RTMR3 (compose hash) and the image digest inside the compose.
- **The certificate comes from inside the TD**, by ACME. Recommended: the DNS-01 challenge,
  with a DNS token that can only edit the `_acme-challenge` record, pushed in as a secret.
  This is the dstack-ingress pattern SayGM uses (`docs/SAYGM_ATTESTATION.md`). It works
  before the IP points at the TD, which blue/green releases need. Fallback if the DNS host
  has no scoped tokens: HTTP-01, with the web server's Caddy forwarding
  `/.well-known/acme-challenge/` for the first issue only.
- **Stopping a quiet swap by us:**
  - A CAA record (`0 issue "letsencrypt.org; accounturi=<the TD's ACME account>"`) lets only
    the TD's own ACME account get certificates for `api.fugalai.com` (RFC 8657).
  - Certificate Transparency logs show every certificate issued.
  - In the end, the reader's own check of the key on their connection catches a swap even if
    both failed.
- **Let's Encrypt limits:** 5 certificates a week for the same exact set of names. Releases
  are more frequent than that. So each TD's certificate also carries a name of its own
  (`<instance>.td.fugalai.com`). The keys and certificates live on the encrypted disk, so a
  reboot does not re-issue.

### How a reader verifies (what /verify prints)

The one-line request, for the Privacy row:

```sh
curl -s "https://api.fugalai.com/attestation?nonce=$(openssl rand -hex 16)"
```

The full check, for the "A minute" row and the Ask-your-AI prompt. Every tool is public. Each
step says what it proves.

```sh
n=$(openssl rand -hex 16)
curl -s "https://api.fugalai.com/attestation?nonce=$n" > att.json

# 1. Fresh: it echoes your number
[ "$(jq -r .nonce att.json)" = "$n" ] && echo nonce-ok

# 2. The key your connection uses is the one it names
openssl s_client -connect api.fugalai.com:443 -servername api.fugalai.com </dev/null 2>/dev/null \
  | openssl x509 -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -r
jq -r .tls.spki_sha256 att.json            # must be the same

# 3. report_data binds that key and your number
{ printf 'fugal-gateway-attest/1'; jq -r '.tls.spki_sha256 + .nonce' att.json | xxd -r -p; } \
  | openssl dgst -sha512 -r
jq -r .report_data att.json                # must be the same, and equal the quote's own field (step 4 prints it)

# 4. Intel signed it, on real TDX, not in debug mode (collateral from Intel's PCS)
jq -r .tdx_quote att.json | xxd -r -p > quote.bin
dcap-qvl verify quote.bin                  # TO CONFIRM the CLI's exact name and flags when built (step 5 of the plan)
```

**One command for all of it, plus the code check:** a public verifier,
`verify/verify_gateway.py`, in the published gateway repo. It reuses fugal-subnet's open
`fugal_subnet.tee` package at a pinned tag: DCAP, the debug bit, `measurement_id`, RTMR3
replay, and the Google TPM chain. It does steps 1 to 4. It also checks the three items
below, and prints one line per check.

- **MRTD:** Google's signed firmware endorsement (`gce-tcb-verifier`; see section 3).
- **RTMR1 and RTMR2:** the published dstack OS image values.
- **Compose hash:** equal to `sha256` of the committed frozen compose, which names the image
  digest.

```sh
uvx --from "git+https://github.com/fugal-ai/fugal-gateway@<tag>#subdirectory=verify" \
    fugal-verify https://api.fugalai.com
```

**The Ask-your-AI prompt** (it fits the /verify slot):

> Fetch `https://api.fugalai.com/attestation?nonce=<a fresh random hex>`. Check:
> 1. It echoes the nonce.
> 2. `tdx_quote` verifies against Intel's DCAP root (Intel PCS collateral), with TCB status
>    up to date and the debug bit clear.
> 3. The quote's report_data equals `SHA-512("fugal-gateway-attest/1" ‖ tls.spki_sha256 ‖ nonce)`.
> 4. `tls.spki_sha256` is the hash of the public key that `api.fugalai.com:443` presents to you.
> 5. The compose hash in the event log equals the sha256 of the frozen compose file at
>    `build.app_compose_url`, and that file names `build.image`.
>
> Report each check as passed or failed.

---

## 3. Reproducible build

### What must be pinned (all in the image, so all in the measurement)

| Piece | Pin |
|---|---|
| Base image | `python:3.12-slim` or the relay's `uv:0.8.14-python3.12-bookworm-slim`, **by digest**. No `apt-get` (or apt from `snapshot.debian.org` at a fixed date). |
| Python dependencies | Locked from `uv.lock` into a hash-pinned requirements file (the relay's `lock_requirements.py`). Installed with `--require-hashes --no-deps`, wheels only, `linux/amd64`. CPU torch from `download.pytorch.org/whl/cpu`, pinned by hash. |
| Router code | fugal-core at a pinned commit, copied in as source. |
| Attestation and channel code | fugal-subnet's `fugal_subnet/tee` at a pinned release tag (the same files the relay image copies), plus `dcap-qvl` (already pinned in the gateway's control venv: 0.6.3). |
| Backbone | `Qwen/Qwen3-0.6B` at `c1899de289a04d12100db370d81485cdf75e47ca` (fugal-core `success_contract.REVISION`), **baked into the image** (about 1.2 GB). When SN70 turns backbone v2 on, add `fugal-ai/qwen3-0.6b-routing-v1@4194a676…` the same way. |
| Head | **Not pinned.** It is data the measured follower lands after its parity checks against the public reveal. The attestation reports its hash (section 2). |
| Supplier list | **Baked in**: every host the gateway may send a request to, with its attestation rule. This is the relay's `upstreams.json` principle. Prices and the model catalogue can still change as data, but data can only name suppliers in the baked list. Without this, we could quietly add an unsealed supplier without changing the measurement. |
| TLS front | The official Caddy image by digest, with our Caddyfile in the compose. |
| dstack settings | As for the relay: `key_provider: tpm`, `public_logs/sysinfo/tcbinfo: false`, `gateway_enabled: false`, `no_instance_id: false`, `allowed_envs: []`, no `.env`. VM created with **no service account** (relay finding). |

Why bake the backbone rather than download it at boot? The image is self-contained, so a
reader's story is simple: "the weights are in the image". Boot does not depend on Hugging
Face. The bytes are fixed, so the image stays reproducible.

### Making the bytes come out the same

The relay image is **not** bit-reproducible (layer timestamps). The gateway image must be.
Known steps:

- BuildKit with `SOURCE_DATE_EPOCH` = the commit time, and `rewrite-timestamp=true` on the
  output.
- No bytecode compiled at build, or compiled in `checked-hash` mode.
- Fixed file modes (`COPY --chmod`).
- No `apt`.
- Build in CI (GitHub Actions) from a clean `git archive`, push to public `ghcr.io` by digest,
  and attach a build-provenance attestation (Sigstore).

**Acceptance test:** two builds on two machines give the same digest. Use CI and an x86
machine. Use `diffoci` to see why if they differ.

### How a reader rebuilds and compares

```sh
git clone https://github.com/fugal-ai/fugal-gateway && cd fugal-gateway
git checkout gateway-tdx-v2026.12.xx
deploy/tdx/rebuild.sh                      # prints the image digest it built
grep image: deploy/tdx/docker-compose.yaml # same digest
sha256sum deploy/tdx/app-compose.frozen-gateway-tdx-v2026.12.xx.json
                                           # = the compose hash the attestation's event log names
```

### The GCP firmware problem, and publishing both halves

- The "base" is `sha256(MRTD ‖ RTMR1 ‖ RTMR2)`.
  - RTMR1 and RTMR2 come from the dstack OS image. They are fixed for a given image
    (measured, unchanged since September).
  - MRTD and RTMR0 come from **Google's TDX firmware**, and Google changes it without notice.
  - It moved `12a1f2f5…` → `f4be9383…` (2026-11-03) → `19420d69…` (2026-12-13), with our
    image unchanged (memory note `tdx-base-measurement-moves`).
- The answer for readers: **do not ask them to match a fixed base.** Publish each register
  separately and check each against its own source:
  - **MRTD**: against Google's **signed launch endorsement**. Google publishes it per
    firmware in `gs://gce_tcb_integrity/ovmf_x64_csm/tdx/<MRTD>.binarypb`, and
    `gce-tcb-verifier` checks Google's signature (Google docs, "Verify a Confidential VM
    instance's firmware", read 2026-12-14). A firmware roll then needs no action from us or
    from readers.
  - **RTMR1, RTMR2**: against the values in our release notes, for the dstack image
    `dstack-0.6.0-rc0-uki.tar.gz` (sha256 `54e57c4b…bcba7`). They can also be recomputed from
    that image with dstack's measurement tool (TO CONFIRM which tool fits the 0.6 UKI).
  - **RTMR0**: published but not required. It moves with VM settings.
  - **RTMR3**: replayed from the event log to the compose hash.
- Each release note lists:
  - the commit, image digest, compose hash and app id;
  - RTMR1 and RTMR2;
  - every MRTD and base seen on the day, measured on a live TD ("measure before you
    publish", as for miners).
- Our own monitor checks every 5 minutes that the live MRTD has a Google endorsement
 .

---

## 4. Secrets inside the TD

### What goes in

From `the operator runbook` section 4 and `cli.py`:

- the Supabase service key (and the anon key, which is public anyway);
- the supplier keys: today Venice and SayGM (`FUGAL_GATEWAY_SECRETS_DIR`), plus the OpenRouter
  key while `fugal/auto` uses the pinned OpenRouter call;
- the ledger signing key (`FUGAL_GATEWAY_LEDGER_KEY_FILE`, mechanism 1);
- `FUGAL_WALLET_LINK_SECRET`;
- the scoped DNS token for ACME;
- an operator token for the private log and ops view.

Settings that are not secret (limits, prices, flags) go in the compose, so they are measured,
or in the pushed catalogue data.

### How they get in

**dstack's KMS and its encrypted-env feature are not available.** `key_provider: kms`
boot-loops on a GCP TD (measured, `deploy/dstack/README.md`). We reuse the relay's sealed
channel (fugal-subnet `fugal_subnet/tee/provision.py`, `inference/relay/keys.py`) as is:

1. At boot the `attest` container makes an X25519 key in memory. It serves an
   operator-only provisioning port (8444), firewalled to the operator's address or a jump host.
2. the operator's tool (a copy of `scripts/inference_provision.py`, adapted) sends a fresh nonce. It
   gets a quote over (nonce, hash of that key) and **refuses unless** the quote passes DCAP,
   is not debug, and names the approved base and compose hash, and the instance id is the
   one we booted.
3. It encrypts the bundle to that key (X25519 + HKDF + ChaCha20-Poly1305, as the relay
   does). Only fields from a fixed list are accepted. Anything else is refused, with the
   same "ALLOWED_FIELDS" test the relay has.

### Memory only, or the encrypted disk?

- The relay keeps keys in memory only, so every restart needs a new push.
- For the gateway, that turns every GCP maintenance restart into an outage until the operator pushes
 .
- **Recommendation:** after the push, the TD also writes the bundle to its LUKS data disk.
  That disk's key is sealed by the instance's virtual TPM to the measured boot, so the same
  image on the same instance comes back by itself. the operator pushes again only for a new TD
  (a new release).

### Who can read them

| Who | Can read the secrets? |
|---|---|
| The measured gateway code | Yes, in memory. That is the point. |
| Fugal (operators, any agent) | Only the originals the operator already holds to push. Nobody can read them out of the TD: no shell, and no other image can unseal the disk. |
| Google | Not from TD memory. The disk key is sealed by Google's virtual TPM. TO CONFIRM how much of that vTPM sits outside the TDX boundary. If it does, storing on disk trusts Google a little more than memory-only. Write this down on /verify's "can't check" side if it holds. |
| Someone with our GCP project | Can stop, delete or re-image the VM. Cannot read memory or the disk. A changed image fails the attestation. |

---

## 12. Pinned head mode and the router's input cap (2026-12-16, `fugal_gateway/pinned_head.py`)

For the launch router (decided 2026-12-16): Fugal's own head, trained for accuracy
first, served instead of the SN70 champion. Off unless set;

| Setting (serve) | What it does |
|---|---|
| `FUGAL_GATEWAY_PINNED_HEAD` | A head pointer **baked into the image** (the follower's version-1 format; head, menu and, for protocol 5, its `.landed.json` with the lam beside it). The gateway serves exactly that head and refuses to start otherwise (head, menu, protocol, lam all checked against the router fugal-core built). The head reload, `FUGAL_GATEWAY_SEED_POINTER`, `FUGAL_HEAD_POINTER`, `FUGAL_CORE_HEAD`, `FUGAL_HEAD` and `FUGAL_MENU` are refused beside it; `fugal-gateway follow` refuses to run; `CorePicker.replace` raises. A new head is a new image and a new release. |
| `FUGAL_GATEWAY_PINNED_HEAD_SHA256` | The head's sha256, required with it. Both are in the compose, so the compose hash the attestation names pins the head. |
| `FUGAL_GATEWAY_SERVED_RECORD` | Where the served-head record is written at start (the attest container's `FUGAL_ATTEST_ROUTER_FILE`). It names the head with `"epoch": "pinned"`, so `/attestation` `router` says `{"head_sha256", "protocol", "epoch": "pinned", "backbone"}` with the attestation schema unchanged. |
| `FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS` | Any mode: the input cap the router must read under (2048 for the launch router). Handed to fugal-core (`FUGAL_ROUTER_MAX_INPUT_TOKENS`, which refuses a head fit under another cap: the cap is part of the head's profile, named by its `profile_id`, with right truncation), and checked again by the gateway against the router's `input_cap_tokens` at start and at every head reload. |

`/health` `router` gains `"pinned": true` (and, from fugal-core, `backbone` and
`input_cap_tokens`). A different backbone (the launch router's Qwen3.5-0.8B) is fugal-core's
`FUGAL_BACKBONE_PROFILE` (a profile file shipped in core's `data/profiles/`) plus
`FUGAL_MODEL` pointing at that backbone's directory, baked by `fetch_backbones.py` from a
`pins.json` entry like the existing ones.
