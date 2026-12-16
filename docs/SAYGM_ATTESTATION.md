# SayGM attestation: what the gateway checks before a SayGM route counts as Verified

Code: `fugal_gateway/attest/saygm.py`. Allow-list: `deploy/saygm-attestation.production.json`.
Tests: `tests/attest/test_saygm.py` and `test_saygm_presets.py`, on a recorded fixture (`tests/fixtures/saygm_attest/2026-12-03`; the certificate is stored as `served_cert.crt` because `*.pem` is gitignored).
Written 2026-12-03 (lane T). Status: built, tested and wired (suppliers file `attestation:
"saygm-tdx"`, `FUGAL_GATEWAY_SUPPLIER_ATTESTATION`, timer `fugal-gateway-saygm-attest`,
the operator runbook (not published); not deployed. Contract change approved by the lead (section 6).

**Owner decision (2026-12-03).** SayGM counts as Verified, with this public definition: "the
supplier's gateway runs a measured program inside a TEE, and we check its attestation before
sending; the code is the supplier's own; model makers aren't attested".

## 1. Is the endpoint we send prompts to the attested component?

Yes. This was checked on 2026-12-03 between 12:40 and 12:50 UTC, using only public,
unauthenticated GETs.

- The buyer endpoint is `https://api.saygm.com/v1`.
- Its certificate is a normal **Let's Encrypt** one (CN `api.saygm.com`, issuer `YE2`, valid
  2026-11-19 to 2027-02-17, ECDSA P-256). Its SPKI SHA-256 is `0d78caf5…9848`. **This is not
  RA-TLS**: the certificate carries no quote.
- `GET /attestation/info?nonce=<base64, 16-64 bytes>` is documented as "Public,
  unauthenticated" (docs.saygm.com/api-reference/operations/getattestationinfo). It returns a
  fresh TDX quote from `gw-mainnet-2`: Phala dstack-0.5.15, app id `8ece07d5…0433`, compose
  hash `9fd0e3f1…fc52`, instance `7183b761…693a`.
  - Its `report_data` is `sha512(gateway_pubkey || nonce)`. We worked this out ourselves: it
    holds on the recorded data.
  - The docs say only that "The gateway public key is bound into the quote's report data" and
    "A caller-provided nonce is bound into the response". The **TLS key is not in this quote.**
- `GET /evidences/` lists `quote.json`, `sha256sum.txt`, `acme-account.json` and
  `cert-api.saygm.com.pem`. This is the dstack-ingress pattern: TLS ends inside the CVM, and
  the CVM publishes evidence for its own certificate.
  - `quote.json` is a TDX quote whose `report_data` is `sha256(sha256sum.txt)` followed by 32
    zero bytes.
  - `sha256sum.txt` lists the hash of `cert-api.saygm.com.pem`.
  - The key in that certificate is the key the live connection presents (`0d78caf5…`).
  - The evidence quote comes from the same TD as the fresh quote: MRTD and RTMR0 to RTMR3 are
    identical, and so are the instance id, app id and compose hash.
- Both quotes pass Intel DCAP through `pccs.phala.network` (TCB `UpToDate`), and neither is a
  debug TD. This was checked live with `python -m fugal_gateway.attest.saygm check`, using the
  subnet's real verifier.

So the key that `api.saygm.com` serves was made and published by the measured gateway CVM, and
that CVM instance is live (fresh nonce). The check binds to the connection our prompts travel
on, because the supplier's transport pins that key (section 3).

SayGM's own page says: "The lower-level attestation verification interface is still being
prepared for general buyer use" (docs.saygm.com/security/attestation, last updated
2026-11-26). It documents neither `/evidences/` nor the `report_data` construction. Both may
change without notice (section 7).

## 2. What `verify_evidence` requires (all of it)

1. All four responses (info, evidence quote, checksums, certificate) came over connections that
   presented one TLS key.
2. **The fresh quote:**
   - it echoes our nonce;
   - it passes DCAP and is not a debug TD;
   - its base measurement (`sha256(MRTD||RTMR1||RTMR2)`, the subnet's `measurement_id`), and
     the compose hash and app id replayed from its RTMR3 event log, all match one allow-list
     entry;
   - its `report_data` is `sha512(gateway_pubkey || nonce)`.
3. **The evidence quote:** it passes DCAP, is not a debug TD, and comes from the same TD (same
   base, compose hash, app id and instance id, each replayed from its own log).
4. **The certificate binding:**
   - the evidence quote's `report_data` is `sha256(sha256sum.txt) || 0^32`;
   - that file lists `cert-<host>.pem` with the hash of the certificate we fetched;
   - the certificate names the host;
   - its key is the key the live connection presented.

dstack 0.5 logs RTMR3 events with an empty digest. The verifier fills each digest from the
event's own name and payload, then requires the replay to reproduce the RTMR3 the CPU signed. A
relabelled event therefore fails (tested).

The quote checks reuse the subnet's building blocks (`fugal_subnet.tee`), the same ones used
for relay attestation: parse, debug bit, DCAP, `measurement_id`, event-log replay. They run
only where that package and `dcap-qvl` are installed, which is the control environment.

## 3. Runtime: Verified fails closed; nothing else depends on it

- **Control side.** `fugal-gateway-saygm-attest.timer` runs this every 5 minutes (the operator runbook, not published)
  8.3):

  ```
  python -m fugal_gateway.attest.saygm refresh \
      --approved /etc/fugal-gateway/saygm-attestation.json \
      --status /var/lib/fugal-gateway/saygm_attestation.json
  ```

  It writes the status file atomically.
  - **Success:** it sets the pin (the verified key) and `verified_at`.
  - **Definite failure:** it withdraws both.
  - **Our own failure** (network, 429, collateral): it keeps both. The route still stops
    counting as attested once `verified_at` is older than `max_age_s`.
- **Serving side** (`cli.build_suppliers`, for an entry declaring `saygm-tdx`, when
  `FUGAL_GATEWAY_SUPPLIER_ATTESTATION` names the status file):
  - `StatusReader(path)` reads the status file.
  - `SaygmAttestationGate.install(supplier)` marks SayGM routes `attested` (with
    `attested_by: "saygm-tdx"`) only while the last verification succeeded and is at most 900 s
    old. Otherwise (missing, unreadable, stale or failed status, another host) they are not
    attested, so Verified skips SayGM: the next verified route, or the `no_route_for_preset`
    refusal.
  - `AttestedPinTransport` is the supplier's SECOND transport (`attested_transport`). Only a
    Verified request (`UpstreamRequest.need_attested`) on a route with `attested_by` uses it.
    It opens a connection only when the certificate passes the CA check AND its key equals the
    pin; any other key, or no pin, is refused before a request byte is written (and before
    dialling, with no pin), not retried, and the next route is tried.
  - **Every other preset** (Best price, Direct only, Zero retention) uses the supplier's
    normal transport and never depends on the attestation state: a stale or failed check, a
    renewed certificate or a new SayGM image changes nothing for them.

  ```python
  gate = SaygmAttestationGate(StatusReader(path))
  sup = build_adapter(cfg, routes, ..., attested_transport=gate.transport())
  gate.install(sup)
  ```

What it costs: when SayGM rotates its TLS key (certificate renewal, redeploy), Verified
requests to SayGM fail over to other verified routes until the next refresh, up to 300 s. If
the new image is not on the allow-list, SayGM stays out of Verified until the owner approves
it.

## 4. The allow-list and how to update it

`deploy/saygm-attestation.production.json` has one entry today:

| field | value |
|---|---|
| base | `970bb1d909d45bf6432d7e2241272445e714a6964bf995068f4b637412709fbc` |
| compose_hash | `9fd0e3f14c92d4fea71254063c63956eb3c39c9617346a21ab27b0fcb4f6fc52` |
| app_id | `8ece07d53706518089d9d4dace718acea0460433` |

**Second entry (2026-12-15, PROVISIONAL).** SayGM now serves from `gw-mainnet-1`: base
`970bb1d9…` (unchanged), compose `0acf6c165323747f3d6b3a2f5c41fb41fc44bf68656b549bddf7c1d097abc78a`,
app id `3c97764f8f3e6e450f31240ffcd0a28c17dc00db` (a NEW app id), instance `bc672ebb…`, both
quotes DCAP UpToDate, seen in 7 consecutive `observe` runs. Approved for the sealed gateway's
launch at the lead's request WITHOUT SayGM's confirmation (step 2 below not done): the owner
confirms with SayGM or removes it. In the sealed gateway a failing SayGM check now switches
SayGM OFF (fail closed, only SayGM, one ERROR line naming the reason), not just "not Verified".

**Source.** These values were observed live on 2026-12-03 at 12:40 UTC (`gw-mainnet-2`) and
verified genuine. **SayGM publishes no gateway measurements, and its gateway is closed
source**, so this entry pins what SayGM was running when we looked. Phala's public lookups for the app return 401 or "under construction", so the
compose file itself could not be read.

**Procedure for a new SayGM image.** SayGM redeploys, Verified drops, and the log says
`compose_hash_not_approved` or `measurement_not_approved`. Then:

1. In the control environment, run `python -m fugal_gateway.attest.saygm observe`. It runs
   every check except the allow-list and prints base, compose hash, app id and instance.
2. Ask SayGM to confirm the release: ideally the `app-compose.json` (so `sha256` can be
   recomputed) and a changelog. Record their answer. A new **app id** means a new
   application, so do not approve it without SayGM's explanation.
3. Add the entry, with `observed_at` and `source`, in a pull request. Keep the old entry until
   the old image is gone, then remove it.
4. Approval takes effect on the next refresh. The serving process needs no restart.

## 5. What this does NOT prove

- **What the measured code does.** The compose hash is closed source. The pin proves "the same
  software as on 2026-12-03", not "good software".
- **Anything about the upstream.**
  - Frontier and open models leave SayGM's TEE for the maker or host. SayGM's privacy page
    says: "the request leaves the gateway TEE and reaches a third party".
  - SayGM says its gateway reaches its miners' workers over RA-TLS. We cannot check that the
    closed gateway enforces it.
  - This matches what `attested` means for a Fugal miner relay: the hop we hand the prompt to
    is a verified TEE.
- **Who can upgrade it.** The key and the disk are released by Phala's KMS to whatever compose
  SayGM authorises for app `8ece07d5…`. A later SayGM-approved compose could reuse the same
  TLS key. The fresh-quote check then sees the new compose hash, which is not on our list, and
  refuses it: a SayGM compose that is not on our allow-list is refused. A fresh quote that
  binds the TLS key itself would make the check stronger (section 7).

## 6. The contract change (approved by the lead, 2026-12-03)

docs/CONTRACTS.md 3b now admits `attested` on a gateway-side supplier the gateway verifies
itself: the entry declares `attestation: "saygm-tdx"` (`SUPPLIER_ATTESTATIONS`), the check is
fresh (under 15 minutes), and the route carries `attested_by`. The type refuses `attested` on
these classes without `attested_by`. `UpstreamRequest.need_attested` (set for `verified`)
sends such a request only over the pinned connection. The miner and `attested_host` rules are
unchanged.

## 7. What the owner or SayGM must provide, and risks

- **SayGM, for a stronger check:**
  - published gateway measurements and compose files (or a reproducible build);
  - a stable, documented verification interface;
  - ideally the TLS SPKI hash inside the fresh quote's `report_data`, or real RA-TLS on
    `api.saygm.com`. Either would make the check stronger.
- **Owner:** keep the allow-list current (section 4).
- **Risks:**
  - SayGM changes the undocumented `/evidences/` layout or `report_data`. SayGM drops out of
    Verified (fail closed); the other presets are unaffected.
  - Rate limits on `/attestation/info` (it can return 429). A 300 s refresh is light.
  - SayGM's own key rotation.
  - Phala's PCCS being down: this is unverifiable, so the pin is kept and Verified drops after
    900 s.
