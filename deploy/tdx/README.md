# The sealed gateway: image, TLS front, dstack compose, release

Describes the sealed gateway's image, TLS front, dstack compose and release. Read
`docs/SEALED_GATEWAY_DESIGN.md` first; this directory is what it describes in section 1 (what runs
inside) and section 3 (reproducible build).

## Files

| File | What it is |
|---|---|
| `Dockerfile` | The gateway image: gateway + fugal-core + the subnet files it imports + CPU torch + both pinned backbones. linux/amd64, reproducible. |
| `Dockerfile.tls` | The TLS front image: official Caddy + official lego, by digest, plus `tls/`. |
| `tls/entry.sh`, `tls/Caddyfile`, `tls/Caddyfile.bootstrap` | The TLS front's behaviour (below). |
| `pins.json` | fugal-core commit, fugal-subnet tag and commit, both backbones (revision and every file's sha256), the BuildKit image, image names. |
| `requirements.txt` | Every Python package in the image, one wheel each by URL and sha256. Written by `lock_requirements.py` from `uv.lock` (the `image` group in `pyproject.toml`). Never edit by hand. |
| `subnet-files.txt` | The fugal-subnet files in the image. Written by `subnet_closure.py`. Never edit by hand. |
| `fetch_backbones.py` | Downloads the backbones inside the build and checks every byte against `pins.json`. |
| `stage.sh` | Makes the build context from `git archive` of the three pinned commits. |
| `rebuild.sh` | Stages and builds both images with the pinned BuildKit; prints the digests. **What a reader runs.** |
| `docker-compose.yaml`, `prelaunch.sh` | The dstack application. Frozen at a release. |
| `app_compose.py` | Renders `app-compose.json` exactly as `dstack-cloud prepare` does, freezes it, checks it. |
| `release.py` | The blue/green release, as printed commands (dry run by default). |
| `release-notes/TEMPLATE.md` | The release note format. |

## What is in the image (all measured)

| Piece | Pin |
|---|---|
| Base | `ghcr.io/astral-sh/uv:0.8.14-python3.12-bookworm-slim@sha256:b748a09e…` (the subnet relay's and miner's base). No apt. |
| Python packages | `requirements.txt`: the gateway's dependencies plus `torch==2.12.1+cpu` (download.pytorch.org), `transformers==5.13.0`, `tokenizers==0.22.2`, `numpy==2.5.1` (the versions the previous server used, so embeddings do not move) and `dcap-qvl==0.6.3` (the subnet's `tee` pin). One wheel each, by URL and hash, installed `--require-hashes --no-deps`. |
| Router | fugal-core at `pins.json` → `fugal_core.commit`: `fugal/`, `scripts/` (the follower), `data/`, licence. Imported via `PYTHONPATH`/`FUGAL_CORE_DIR=/app/core`. |
| Subnet code | fugal-subnet `validator-v0.16.0` (`9743fd3`): only `subnet-files.txt` (20 files: `tee/` attestation and sealed-channel code, `config`, `benchmarks/slicer`, their module-level imports). Lazy imports left out are listed at the end of that file. |
| Backbones | `/opt/backbones/Qwen3-0.6B@c1899de2…` (the image's `FUGAL_MODEL`; the 0.6B fallback head) and, from 2026.12.17a, `/opt/backbones/Qwen3.5-0.8B@2fc06364…` (the launch router's; the compose sets `FUGAL_MODEL` to it with `FUGAL_BACKBONE_PROFILE`). The v2 LoRA backbone left with the follower. |
| Gateway | `fugal_gateway/` at the commit built, run as `python -m fugal_gateway.cli`. |
| Data baked in | `deploy/catalog.production.json`, `deploy/suppliers.production.json`, `deploy/saygm-attestation.production.json` at the release commit, under `/app/src/deploy/` (a catalogue change is a new image until signed data push exists). The baked supplier list is in the package (`fugal_gateway/baked_suppliers.json`). |
| The head (2026.12.17a) | Pinned: `/app/data/pinned-head/` (pins.json `seed_head`, dir `pinned-head`: pointer, head `5bcf1d72…`, its landing record with lam 12.0, its menu), staged by `stage.sh --seed-head <dir>` after every sha256 is checked. Earlier releases baked the production head as a seed the follower replaced. |
| Not in the image | The refreshed prices (control writes them), every secret. |

The image runs as uid 10001 with no passwd entry, `HOME=/tmp`, Hugging Face offline, and no
bytecode written.

## Reproducible build

### Rebuild and compare (what a reader runs)

The attestation names the release (`FUGAL_ATTEST_RELEASE`), the commit its images were built
from (`FUGAL_ATTEST_COMMIT`) and the compose hash; the compose names both images by digest.

```sh
git clone https://github.com/fugal-ai/fugal-gateway && cd fugal-gateway
git checkout gateway-tdx-v2026.12.xx                 # the release tag
python3 deploy/tdx/app_compose.py verify deploy/tdx/app-compose.frozen-gateway-tdx-v2026.12.xx.json
                                                     # compose_hash= the one the attestation's event log names
c=$(sed -n 's/^ *FUGAL_ATTEST_COMMIT: //p' deploy/tdx/docker-compose.yaml)
```

Then rebuild the images from that commit and compare them with the compose's digests:

```sh
deploy/tdx/rebuild.sh --commit "$c" --check-compose   # prints mode=release, gateway=sha256:…, tls=sha256:…
                                                      # and "compose names the same ... image: ok" twice
```

Every input is public: this repository at that commit (the pinned router head included, in
`deploy/pinned-head/`, each file checked against its sha256 in `pins.json` `seed_head`),
fugal-core and fugal-subnet at the commits `pins.json` names (fetched by the script), the
backbones from Hugging Face at pinned revisions (sha256-checked), and the base image, wheels
and BuildKit by digest. The images themselves are public too: `docker pull` the compose's
image references to compare by hand.

Needs git, python3 and Docker with buildx, on x86-64 Linux (WSL works; keep `--out` on the
Linux filesystem, not `/mnt/*`). A build takes 10 to 30 minutes and about 15 GB of disk.

### What makes two builds equal

- Base image, Dockerfile frontend and BuildKit (`pins.json` → `buildkit`, run in a builder of
  its own, `fugal-repro`) are pinned by digest.
- The context is `git archive` of exact commits with line-ending conversion off, so a
  Windows checkout, an untracked file or a local edit cannot reach the image.
- Every wheel is named by URL and sha256; no index is asked, nothing resolves or compiles;
  uv runs with no cache and no bytecode.
- Backbone files are checked against their sha256 while they are fetched.
- File modes are set inside the build (`src` stage: dirs 0755, files 0644); backbones 0444.
- No `useradd` (it writes today's date into `/etc/shadow`): numeric `USER 10001:10001`.
- `SOURCE_DATE_EPOCH` = the commit's time, `rewrite-timestamp=true`, OCI media types.
- `--provenance=false --sbom=false`: BuildKit's own attestations carry build times, so they
  are not attached to the image. CI records provenance separately (below).

### The acceptance test

`.github/workflows/tdx-image.yml` builds both images on **two separate runners** and fails
unless the digests are equal; at a `gateway-tdx-v*` tag (or a manual run with `push`) a
third build pushes to ghcr.io by digest and must give the same digest again. It records a
provenance file (commit, ref, run, pins, digests) as a run artifact, and adds a Sigstore
build-provenance attestation when the repository is public (GitHub offers those for private
repositories only on Enterprise Cloud).

The second machine of the design (CI and an x86 workstation) is one command:
`deploy/tdx/rebuild.sh --core-src <a fugal-core clone at the pinned commit>` and compare with CI's digests.
If they differ, `diffoci diff --semantic oci-archive:a.tar oci-archive:b.tar` says where.

**fugal-core in CI** needs a repository secret `FUGAL_CORE_READ_TOKEN` (read-only on
fugal-ai/fugal-core). Without it the workflow builds a **rehearsal**: `--core-src none`
leaves fugal-core out (one marker file in its place), so the router layer is missing and the
digest is not a release's, but every other byte is built the same way and the two-runner
comparison still tests the method. A rehearsal is never pushed.

### Changing a pin

- Python packages: change `pyproject.toml` (the `image` group), `uv lock`, then
  `uv run python deploy/tdx/lock_requirements.py --write`. The tests fail until you do.
- fugal-subnet: change `pins.json` → `fugal_subnet`, then
  `python3 deploy/tdx/subnet_closure.py --subnet <checkout at that commit> --write`. CI checks it.
- fugal-core: change `pins.json` → `fugal_core.commit`. **Before the first release it must
  move to the merge of fugal-core PR #16** (backbone v2): the commit pinned today serves only
  backbone-v1 heads.
- Backbones: the hashes come from fugal-core's `success_contract.py`; change both together.
- Any change is a new image digest, a new compose and a new TD.

## TLS front (build step 6)

TLS for `api.fugalai.com` ends inside the TD (design §2). The `tls` container is Caddy for
TLS and proxying, with lego for ACME.

- **One certificate, two names:** `api.fugalai.com` and the TD's own name
  `td-<16 random hex>.<FUGAL_TLS_TD_ZONE>`, made once per TD and kept on its disk. Each release
  is then a new *set* of names, so Let's Encrypt's "5 certificates a week for the same names"
  limit does not bind. (Caddy's own ACME makes one certificate per name, which is why lego.)
- **Key made inside, kept on the encrypted disk.** lego makes the ACME account key and the
  certificate key in `/var/lib/fugal/tls/` on dstack's LUKS volume (key sealed to the TD's
  vTPM). A restart reuses them; a new TD (a release) makes new ones.
- **DNS-01 from inside**, so the certificate exists before the IP moves (blue/green). The DNS
  token arrives in the sealed push as the field `acme_dns_token`; the attest container writes
  it alone to `/run/fugal-secrets/acme_dns_token` (the shared tmpfs, mounted read-only here)
  and lego reads it from that file, never from the command line or the log.
- **Port 80 before the certificate** serves three public facts and 503 for the rest:
  `/.well-known/fugal/acme-account` (for the CAA record), `/.well-known/fugal/td-name`,
  `/.well-known/fugal/tls-state` (`waiting-for-secret`, `requesting-certificate`, `waiting-for-certificate`,
  `ready`, `error`). After the certificate, port 80 keeps those and redirects the rest.
- **Port 443** proxies `/attestation` to `attest:8445`, `/registry/v1/*` to `control:8091`,
  and everything else to `gateway:8090` (streams flushed as written), including `/live/*`
  and `/ledger/*` (served by the gateway's checked reader) and the operator view `/ops/v1/*`. HTTP/1.1 and HTTP/2; TLS 1.2 and 1.3; no
  access log. `tls` has the fixed address 172.30.0.2, the only proxy the gateway trusts.
- **Renewal:** checked every 12 hours; lego renews with a third of the lifetime left, then
  Caddy reloads. If Caddy exits, the container exits and restarts.

### DNS

Cloudflare tokens can be limited to a zone, not to one record. Two ways:

- **A (recommended): a separate small domain as the ACME zone**, e.g. `fugal-acme.net` on
  Cloudflare, with a token that can edit only that zone (Zone:Read + DNS:Edit, that zone
  only). Once, in fugalai.com: `_acme-challenge.api.fugalai.com CNAME
  _acme-challenge.api.fugal-acme.net`. Per-TD names live in that zone: set
  `FUGAL_TLS_TD_ZONE=td.fugal-acme.net` in the compose. lego follows the CNAME (TO CONFIRM on
  the test TD). A leaked token can then edit only the ACME zone.
- **B: a token for the fugalai.com zone** (DNS:Edit). Simpler, broader. The measured code only
  writes `_acme-challenge` TXT records, and the operator holds full DNS control anyway.

The compose as written is B (`td.fugalai.com`, provider `cloudflare`,
`CF_DNS_API_TOKEN`). Changing the provider or zone is a compose change, so it is measured.

### CAA records

Each TD registers its own ACME account, so CAA names accounts, one record each (RFC 8657):

```
api.fugalai.com.  CAA 0 issue "letsencrypt.org; accounturi=<live TD's account>; validationmethods=dns-01"
api.fugalai.com.  CAA 0 issue "letsencrypt.org; accounturi=<new TD's account>; validationmethods=dns-01"
td.fugalai.com.   CAA (the same records; per-TD names look here; with option A put them on the ACME zone)
```

- During a release both the live and the new TD's records exist. Drop the old one when
  the old TD is retired.
- Do **not** put CAA on `fugalai.com` itself: the web server's Caddy gets fugalai.com's certificates
  with another account.
- A new TD whose account is not in CAA keeps `tls-state` at `waiting-for-certificate` and
  retries every 15 minutes (under Let's Encrypt's 5 failed tries an hour), so
  `release.py cert` prints the record to add and waits.
- Certificate Transparency shows every certificate issued. The reader's own check of the key
  on their connection (design §2) catches a swap even if CAA and CT both failed.

## dstack compose (build step 7)

`docker-compose.yaml`: `init` (makes the volume's directories, exits), `tls`, `gateway`
(`serve`, the one serving process, 10 GB, sealed mode, in-process head reload with the last
good head as fallback), `control` (1 GB, with the SayGM check as a job), `follow`
(`fugal-gateway follow`: fugal-core's follower every 5 minutes, 8 GB; HOLD, resume and
rollback through the operator view), `live` (the site files every minute), `attest`
(`fugal-gateway attest`: `/attestation` and port 8444). One named volume `fugal` on dstack's
encrypted disk holds the state (layout in the file's header); two tmpfs volumes hold the
secrets (`secrets`, written only by `attest`, read-only for `gateway`, `control` and `tls`)
and the operator log view (`ops`). Python containers run as uid 10001 with a read-only root,
no capabilities and `no-new-privileges`, so the mode-600 secret and log files are theirs.

Settings (same as the relay; `app_compose.SETTINGS`): `key_provider: tpm`,
`public_logs/sysinfo/tcbinfo: false`, `gateway_enabled: false`, `no_instance_id: false`,
`allowed_envs: []`, no `.env`, the default prelaunch script (`prelaunch.sh`, byte for byte).
`app_compose.py check` refuses a compose with an unpinned or placeholder image, a `$`
(there is no `.env`, so interpolation would not be measured), `env_file`, a mock flag, a
privileged container, the Docker socket, a value still in `<angle brackets>`, or an
attestation bound to another name than the one the TLS front serves.

### Freeze

```sh
python3 deploy/tdx/app_compose.py check                      # digests real, nothing refused
python3 deploy/tdx/app_compose.py freeze --tag gateway-tdx-v2026.12.20
git add deploy/tdx/app-compose.frozen-gateway-tdx-v2026.12.20.json   # and tag that commit
```

`freeze` writes the bytes `dstack-cloud prepare` writes (`json.dumps(indent=2)` of the
settings in its order; checked against fugal-subnet's frozen relay compose, whose hash it
reproduces). A frozen file is never edited. At deploy, `release.py create` makes `prepare`
write its own copy and stops unless the bytes are equal.

## Release, blue/green (build step 7)

`release.py` prints every command and runs none unless `--execute` (and `create --execute`
prints the cost and asks for the instance name again). Order:

```sh
python3 deploy/tdx/release.py plan --tag T --new gw-T-green --old gw-S-blue   # the whole thing
python3 deploy/tdx/release.py create  --tag T --new gw-T-green                # new TD; no service account
python3 deploy/tdx/release.py push    --new gw-T-green --bundle <file>        # inspect, then the sealed push
python3 deploy/tdx/release.py cert    --new gw-T-green --old gw-S-blue        # CAA lines, wait for ready
python3 deploy/tdx/release.py check   --tag T --new gw-T-green                # curl --resolve: cert, /health, verifier, route
python3 deploy/tdx/release.py move-ip --to gw-T-green --from gw-S-blue        # seconds
python3 deploy/tdx/release.py rollback --to gw-S-blue --from gw-T-green       # if needed
python3 deploy/tdx/release.py retire  --old gw-S-blue --confirm gw-S-blue     # after its journal is settled
python3 deploy/tdx/release.py notes   --tag T                                 # release note skeleton
```

- The IP move: static IP off the old TD, the new TD's ephemeral IP off, static IP on the new
  TD, an ephemeral IP back on the old TD (so its control process can still reach Supabase and
  settle its journal). Connections open on the old TD at that moment are cut; move at a quiet
  minute.
- The old TD keeps running for rollback. Both TDs share Supabase, but only one receives
  requests at a time; never route to both (the one-serving-process rule).
- One-time setup: the GCP project, the reserved static IP
  (`gcloud compute addresses create fugal-gateway-ip --region us-central1`), and firewall
  rules on the network tag `fugal-gateway`: tcp 443 and 80 from anywhere, tcp 8444 from the
  operator's address only, nothing else.

## Release notes

`release-notes/TEMPLATE.md`, one file per tag (`release.py notes` fills the git half): commit,
both image digests, frozen compose and its hash, app id, the backbones and pinned commits;
RTMR1 and RTMR2 with their source (the dstack OS image); every MRTD and base seen on the day
on a live TD, each MRTD checked against Google's signed endorsement; the TLS names, SPKI hash
and ACME account; the baked suppliers; what changed; what was not checked. Published notes
are not edited; corrections are dated lines.

## How the parts meet (steps 4 to 7, as combined)

- **Secrets:** one list (`fugal_gateway/sealed_bundle.ALLOWED_FIELDS`), one writer (the
  attest service's `SecretStore`), one reader (`sealed_bundle.read_bundle`). The push lands
  as `/run/fugal-secrets/bundle.json` (+ `acme_dns_token` for lego) and
  `/var/lib/fugal/secrets/bundle.json` (the disk copy the attest service restores at start).
- **TLS binding:** attest dials `tls:443` with SNI `FUGAL_ATTEST_PUBLIC_HOST`, which must
  equal the tls container's `FUGAL_TLS_NAME` (`app_compose.py check` and a test hold them
  equal); it never dials the public address, which may point at the previous TD.
- **The head:** the follower writes `heads/current.json`; the gateway reloads it in-process,
  keeps `heads/last-good.json` (served at a restart when the landed head does not load) and
  writes `heads/served.json`, which attest reports as `router`.
- **Push and verify tools:** `verify/gateway_push.py` (`fugal-gateway-push`, with
  `--inspect`) and `verify/verify_gateway.py` (`fugal-verify`, with `--connect <ip>` for a
  new TD before the IP move); `release.py` calls both through `uvx --from verify`.
