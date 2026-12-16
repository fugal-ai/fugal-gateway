# Release {tag}

<!-- The release note format for the sealed gateway (docs/SEALED_GATEWAY_DESIGN.md §3).
     `deploy/tdx/release.py notes --tag <tag>` fills the first table from git; everything in
     <angle brackets> is filled from the LIVE test TD before the note is published ("measure
     before you publish"). One note per release tag, never edited after publishing:
     corrections go in a dated line under "Corrections". -->

## What a reader checks

| Item | Value | How to check it |
|---|---|---|
| Git tag / commit | `{tag}` / `{commit}` | `git rev-parse {tag}` |
| Gateway image | `{gateway_image}` | `deploy/tdx/rebuild.sh --commit {tag} --check-compose` prints the same digest |
| TLS image | `{tls_image}` | same command |
| Frozen compose | `deploy/tdx/{compose_file}` | `sha256sum` of the file = the compose hash |
| Compose hash | `{compose_hash}` | the `compose-hash` event in the attestation's event log (RTMR3 replay) |
| App id | `<app id from the TD's event log>` | the `app-id` event |
| Backbones in the image | Qwen/Qwen3-0.6B@c1899de2…, fugal-ai/qwen3-0.6b-routing-v1@4194a676… | `deploy/tdx/pins.json`; file hashes are checked at build |
| fugal-core / fugal-subnet | `<core commit>` / `<subnet tag and commit>` | `deploy/tdx/pins.json` at the tag |

## Measurements (from the live TD, on <date, UTC>)

The base is sha256(MRTD ‖ RTMR1 ‖ RTMR2). Check each register against its own source; do not
expect one fixed base (Google changes its TDX firmware without notice).

| Register | Value | Source to check it against |
|---|---|---|
| RTMR1 | `<hex>` | the dstack OS image `dstack-0.6.0-rc0-uki.tar.gz` (sha256 `54e57c4b…bcba7`), unchanged since September 2026 |
| RTMR2 | `<hex>` | the same image |
| MRTD | `<hex>` | Google's signed launch endorsement, `gs://gce_tcb_integrity/ovmf_x64_csm/tdx/<MRTD>.binarypb`, checked with `gce-tcb-verifier` |
| RTMR0 | `<hex>` | published, not required (moves with VM settings) |
| Base | `<hex>` | sha256(MRTD ‖ RTMR1 ‖ RTMR2) |

Every MRTD and base seen on the day, one line each (a firmware roll during the release shows
up here):

- `<UTC time>` `<instance name>` MRTD `<hex>` base `<hex>`

## TLS

| Item | Value |
|---|---|
| Names on the certificate | `api.fugalai.com`, `<td name>` |
| SPKI sha256 (what `/attestation` reports) | `<hex>` |
| ACME account (in the CAA record) | `<account URL>` |
| CT log entry | `<crt.sh link>` |

## Suppliers baked into the image

`<the baked supplier list and each one's attestation rule (build step 4)>`

## What changed since the previous release

- `<one line per change, with the pull request>`

## Not checked / known limits

- `<anything not yet confirmed on hardware, said plainly>`

## Corrections

- none
