# The gateway's attestation: endpoint, verifier, provisioning

Build step 5 of `docs/SEALED_GATEWAY_DESIGN.md` (launch gates 4 and 7). Written 2026-12-14.
Nothing here is deployed yet: no TD exists, so every hardware path is tested on a recorded
attestation from our GCP TDX test TD (2026-11), and the endpoint end to end in mock mode.

| Piece | Where |
|---|---|
| `GET /attestation` and `/healthz` (the `attest` container) | `fugal_gateway/attest/service.py` |
| The contract (report_data, nonces) and the quote sources | `fugal_gateway/attest/sealed.py` |
| The provisioning port (8444) and the secret store | `fugal_gateway/attest/provision.py` |
| The document's JSON Schema | `fugal_gateway/attest/gateway_attestation.schema.json` |
| The public verifier | `verify/verify_gateway.py` (`fugal-verify`) |
| The operator's push tool | `verify/gateway_push.py` (`fugal-gateway-push`) |
| Tests | `tests/attest/test_sealed_attest.py`, `tests/attest/test_sealed_provision.py` |

`docs/CONTRACTS.md` is frozen, so this file describes the new public endpoint until the lead
adds it there.

## 1. The endpoint

`GET https://api.fugalai.com/attestation?nonce=<16 to 64 bytes, lower-case hex>`

- No key. 30 requests a minute per caller address (`FUGAL_ATTEST_RATE_PER_MIN`); at most 2
  quotes at once (`FUGAL_ATTEST_MAX_CONCURRENT`); a request that waits more than 10 s for a
  slot gets 503 with `Retry-After`. A bad nonce is 400; too many requests 429.
- `Cache-Control: no-store`. Not under `/v1`.

### What the `attest` process does for each request

1. Reads the TLS key. It opens a TLS connection to the TD's own TLS front
   (`FUGAL_ATTEST_TLS_CONNECT`, default `tls:443`) with SNI `api.fugalai.com`, checks the
   certificate chain and name like any client, and hashes the key it is served. It does not
   read a key file, so it can only vouch for the key a customer actually sees.
2. Asks the dstack guest agent (`/var/run/dstack.sock`) for a quote with
   `report_data = SHA-512("fugal-gateway-attest/1" || sha256(SPKI) || nonce)`
   (raw bytes: the 22-byte domain, the 32-byte key hash, the nonce).
3. Refuses to answer (503) if the quote does not carry exactly that report_data.
4. Returns the document below.

### The document (`schema: fugal-gateway-attestation/1`)

| Field | What it is | Who stands behind it |
|---|---|---|
| `nonce` | your nonce, echoed | the quote (through `report_data`) |
| `tls.host`, `tls.spki_sha256`, `tls.cert_sha256` | the name, the sha256 of the served certificate's public key (DER SubjectPublicKeyInfo), the sha256 of the certificate | the quote, for `spki_sha256` |
| `report_data` | 128 hex, the value above | the quote |
| `tdx_quote` | the raw Intel TDX quote (format v4 or v5, as the host returns it), hex (for standard tools) | Intel |
| `dstack` | the guest agent's whole answer, hex: quote, event log, Google TPM quote and its attestation-key certificate | Intel and Google |
| `event_log` | the RTMR3 events (app-id, compose-hash, instance-id, ...), as decoded from `dstack` | the quote, once replayed |
| `measurements` | `mrtd`, `rtmr0` to `rtmr3`, from the quote | the quote |
| `build` | `release`, `commit`, `image`, `compose_hash`, `app_compose_url` | **a statement** by the measured code; `compose_hash` is copied from the event log |
| `router` | `head_sha256`, `protocol`, `epoch`, `backbone`, as the follower wrote them; `null` if unknown | **a statement**: check `head_sha256` against the subnet's reveal |
| `suppliers` | one entry per baked supplier: `id`, `sealed`, `checked_at` | **a statement**: rerun that supplier's own check |
| `mock` | present, `true`, only in mock mode | (nothing: not evidence) |

The Google attestation-key certificate inside `dstack` names our GCP project and the
instance's zone. That is public by design.

## 2. What /verify prints

### The one-line request (Privacy row)

```sh
curl -s "https://api.fugalai.com/attestation?nonce=$(openssl rand -hex 16)"
```

### The full check by hand ("A minute" row)

Every tool is public. Each step says what it proves.

```sh
n=$(openssl rand -hex 16)
curl -s "https://api.fugalai.com/attestation?nonce=$n" > att.json

# 1. Fresh: it echoes your number
[ "$(jq -r .nonce att.json)" = "$n" ] && echo nonce-ok

# 2. The key your connection uses is the one it names
openssl s_client -connect api.fugalai.com:443 -servername api.fugalai.com </dev/null 2>/dev/null \
  | openssl x509 -pubkey -noout | openssl pkey -pubin -outform der | openssl dgst -sha256 -r
jq -r .tls.spki_sha256 att.json            # must be the same

# 3. report_data binds that key and your number, and it is the quote's own
{ printf 'fugal-gateway-attest/1'; jq -r '.tls.spki_sha256 + .nonce' att.json | xxd -r -p; } \
  | openssl dgst -sha512 -r
jq -r .report_data att.json                # must be the same
jq -r .tdx_quote att.json | xxd -r -p > quote.bin
xxd -s 568 -l 64 -p quote.bin | tr -d '\n'; echo   # the quote's report_data: the same again

# 4. Intel signed it, on real TDX (collateral from Intel's PCS)
#    cargo install dcap-qvl-cli            # Phala's open-source verifier; binary: dcap-qvl
PCCS_URL=https://api.trustedservices.intel.com dcap-qvl verify quote.bin
xxd -s 168 -l 1 -p quote.bin               # TD attributes: must be even (00), i.e. not debug

# 5. Google signed the firmware that measured this TD (MRTD)
mrtd=$(xxd -s 184 -l 48 -p quote.bin | tr -d '\n')
curl -sO "https://storage.googleapis.com/gce_tcb_integrity/ovmf_x64_csm/tdx/$mrtd.binarypb"
#    git clone https://github.com/google/gce-tcb-verifier && cd gce-tcb-verifier/gcetcbendorsement \
#      && go build -o gcetcbendorsement ./cli
gcetcbendorsement verify "$mrtd.binarypb"  # Google's signature, chained to GCE-cc-tcb-root
```

Sources for steps 4 and 5, read 2026-12-14: dcap-qvl's CLI (`cli/src/main.rs`: subcommand
`verify <quote_file>`, `--hex`, `--strict`; the collateral source comes from the `PCCS_URL`
environment variable, default Phala's PCCS, so the command sets Intel's), Google's "Verify a
Confidential VM instance's firmware" page and the gce-tcb-verifier repository
(`gcetcbendorsement verify FILE [--show|--root_cert=FILE]`; endorsements at
`gs://gce_tcb_integrity/ovmf_x64_csm/tdx/<MRTD>.binarypb`, served publicly at the
storage.googleapis.com address above, fetched successfully for our test TD's MRTD). **The two
CLIs were read from source, not run here** (no Rust or Go toolchain was used); the Python
verifier below does the same checks and is what the tests run.

`gcetcbendorsement verify` checks Google's signature. That the endorsement lists *this* MRTD
is implied by the file name only; the one-command verifier checks the list inside it.

### One command for all of it, plus the code check

```sh
uvx --from "git+https://github.com/fugal-ai/fugal-gateway@<tag>#subdirectory=verify" \
    fugal-verify https://api.fugalai.com
```

or, with only the one file:

```sh
uv run verify_gateway.py https://api.fugalai.com
pip install cryptography 'dcap-qvl==0.6.3' && python verify_gateway.py https://api.fugalai.com
```

Both forms need the repository (or `verify/`) to be public; until then, readers cannot run
it, and that must be said on /verify (design risk 3).

It fetches the document over one TLS connection and keeps that connection's certificate,
then prints one line per check:

```
PASS  nonce          the document echoes your nonce
PASS  tls-key        your connection's key is <sha256>
PASS  report-data    SHA-512(domain || TLS key || nonce) matches
PASS  google-tpm     Google-signed, bound to this quote (...)
PASS  quote          consistent
PASS  quote-binding  the quote's report_data is the expected value
PASS  debug-off      TDATTRIBUTES.DEBUG is clear
PASS  intel-dcap     signature chain verified to Intel's root
PASS  tcb-status     UpToDate
PASS  event-log      replays to RTMR3; compose hash <sha256>
PASS  compose        sha256 of the frozen compose; it runs ghcr.io/fugal-ai/fugal-gateway@sha256:...
SKIP  rtmr1          <value> (compare with the release notes: --expect-rtmr1)
SKIP  rtmr2          <value> (compare with the release notes: --expect-rtmr2)
PASS  mrtd-endorsed  Google-signed TDX firmware, svn 2
```

Options a reader may want: `--expect-rtmr1/--expect-rtmr2` (from the release notes),
`--compose-file` (the frozen compose from their own clone of the tag, instead of fetching it),
`--strict` (a skipped check fails too), `--file att.json --nonce $n [--spki <hash>]` (check a
saved document), `--json`. Exit status 0 means no check failed.

What each check rests on: `google-tpm` on Google's EK/AK root (pinned in the file, the same
bytes and hash fugal-subnet's validators pin); `intel-dcap` on Intel's root through dcap-qvl,
with collateral from Intel's PCS; `mrtd-endorsed` on Google's GCE-cc-tcb-root (pinned); the
rest is arithmetic on bytes those three cover.

### The Ask-your-AI prompt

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

## 3. Secrets: the provisioning port and the push

The port (8444, plain HTTP, firewalled to the operator's address) has three paths:
`POST /provision/attest {"nonce": <32 bytes hex>}` (a quote over
`SHA-512("fugal-gateway-provision/1" || sha256(X25519 pub) || nonce)` and the public key),
`POST /provision` (the sealed bundle, once), `GET /provision/status`. Confidentiality comes
from the sealing, not the transport: the bundle is encrypted to a key that only the attested
TD holds.

What may be pushed is ONE closed list, `fugal_gateway/sealed_bundle.ALLOWED_FIELDS`, the
same list the gateway checks when it reads the bundle: `supabase_service_key` and
`operator_token` (required), `supplier_keys` (`{id: key}`, only ids of the baked supplier
list inside the image: `venice`, `saygm`, and `openrouter` for the router's pinned call),
`ledger_signing_key`, `wallet_link_secret`, `acme_dns_token`. The Supabase anon key is public
and sits in the measured compose.

The attest service is the only writer. It writes the checked bundle, whole and atomically,
to `<FUGAL_ATTEST_SECRETS_DIR>/bundle.json` on the tmpfs it shares with `gateway` and
`control` (`FUGAL_GATEWAY_SEALED_BUNDLE` names that file), the DNS token alone to
`<FUGAL_ATTEST_SECRETS_DIR>/acme_dns_token` for the TLS front's lego, and, with
`FUGAL_ATTEST_SECRETS_PERSIST`, the same bundle bytes to the encrypted data disk. At start it
restores the tmpfs files from that disk copy, so a maintenance restart needs no push.

The operator's run (from the machine the port is firewalled to):

```sh
chmod 600 ~/gateway-secrets.json
uvx --from "git+https://github.com/fugal-ai/fugal-gateway@<tag>#subdirectory=verify" \
    fugal-gateway-push --address http://<TD address>:8444 --secrets ~/gateway-secrets.json \
    --approved <base>:<compose hash> --instance-id <instance id> --dry-run
# then the same without --dry-run
```

`--inspect` (no secrets file needed) runs the hardware checks and prints the TD's base,
compose hash and instance id, pushing nothing: measure the base on the live TD with it, and
compare its instance id with the one the VM's serial console printed at boot.

(from a checkout: `uv run verify/gateway_push.py ...`). It prints the check lines and field
names, never a value, and refuses unless every hardware check passes, the base and compose
hash are on `--approved`, and the instance id is the one we booted.

## 4. Running it in the TD (for steps 6 and 7)

The compose gives the `attest` container:

- the guest agent socket: `- /var/run/dstack.sock:/var/run/dstack.sock`;
- a tmpfs volume shared with `gateway`, `control` (read-only) and `tls` (read-only) at
  `/run/fugal-secrets`;
- `FUGAL_ATTEST_RELEASE`, `_COMMIT`, `_IMAGE` (by digest), `_APP_COMPOSE_URL`,
  `_ROUTER_FILE`, `_SAYGM_STATUS`, `_TRUSTED_PROXIES` (the compose network),
  `_SECRETS_DIR`, `_SECRETS_PERSIST`, all in the compose so they are measured. The supplier
  ids come from the baked list, not a setting;
- the command `fugal-gateway attest` (`python -m fugal_gateway.attest.service`; `--check`
  validates the settings; `env` lists them).

The TLS front routes `/attestation` to `attest:8445`; port 8444 is published only through
the firewall rule to the operator's address. `/healthz` on 8445 is for the compose's own
health check.

The gateway writes `heads/served.json` (`{"head_sha256", "menu_hash", "protocol", "epoch",
"backbone"}`) each time a head is served (at start and after each in-process reload); the
compose points `FUGAL_ATTEST_ROUTER_FILE` at it. Before the first head is served, `router`
is `null`.

## 5. Choices made where the design left one

1. **The TLS key is read from the local front, never the public name.** During a blue/green
   release the public address points at the other TD; this one must never vouch for that
   key. The chain and host name are checked, and the key is read on every request.
2. **The provisioning quote is domain-separated and hashed**, the same shape as the public
   one: `SHA-512("fugal-gateway-provision/1" || sha256(key) || nonce)`. The relay's channel
   puts `nonce || sha256(key)` raw; ours cannot be confused with a public quote.
3. **Secrets live on tmpfs, plus the design's disk copy.** The process refuses to write a
   secret to a directory that is not tmpfs (outside mock). The compose turns on the copy on
   the LUKS disk (`FUGAL_ATTEST_SECRETS_PERSIST`; the design's recommendation, so a
   maintenance restart needs no push). It trusts Google's vTPM, whose boundary is still open
   (design risk 8): removing that one line gives memory only, and then every restart waits
   for a push. the owner decides before production.
4. **One push per process.** After it, both provisioning paths answer 409, so the port is
   not left open as a quote oracle. A rotation is a restart (a new TD, per the design).
5. **The Supabase anon key is not a secret field.** It is public; it goes in the compose.
6. **TCB status must be UpToDate** for the verifier and the push tool to pass
   (`--allow-tcb-status` widens it). fugal-subnet's validators only log the status; a public
   claim of "up to date" must check it.
7. **DCAP collateral comes from Intel's PCS by default**, not Phala's PCCS, so a reader
   trusts only Intel for that check.
8. **A check that could not run fails** (collateral or endorsement unreachable). The one
   exception is the compose fetch, which is a SKIP while the repository is private
   (`--strict` makes it fail).
9. **The Google TPM half is required.** The gateway runs on GCP, so an attestation without
   it fails.
10. **The MRTD endorsement is verified natively** (protobuf, RSA-PSS, pinned GCE-cc-tcb-root),
    the same checks `gcetcbendorsement verify --show` prints as openssl commands, plus the
    check that the endorsement lists this MRTD.
11. **Mock mode is loud.** The document says `"mock": true`; mock is refused for
    `api.fugalai.com`; the verifier fails a mock document unless `--allow-mock`.
12. **Rate-limit addresses** come from `X-Forwarded-For` only when the peer is a trusted
    proxy (the TLS front), right-most untrusted hop first.

## 6. Open questions

- The licence of `verify/`. Readers must be able to fetch and run it before the gateway code
  is public. Ported subnet parts are MIT (`verify/LICENSE-fugal-subnet.txt`); the rest is
  under the repository's "All rights reserved" until the owner decides (MIT, and publishing
  `verify/` on its own, would fit).
- `docs/CONTRACTS.md` needs the endpoint added by the lead.
- How the operator learns the instance id before the push (dstack's deploy output, or a
  first `--dry-run` against a TD he just created): step 7's release script should record it.
- Release notes must publish RTMR1, RTMR2 and the approved `<base>:<compose hash>` for the
  verifier's and the push tool's flags (step 7).
- The secrets' consumers: the gateway and control processes must read the non-supplier
  values from `/run/fugal-secrets` (step 4). The operator view that `operator_token`
  protects is step 4 as well.
- The two shell CLIs (dcap-qvl, gcetcbendorsement) should be run once against the first test
  TD's quote (step 8) before /verify prints them.
