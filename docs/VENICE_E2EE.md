# Venice E2EE: open models end-to-end encrypted to a TEE

Owner approval: 2026-12-15. Code: `fugal_gateway/attest/venice_e2ee.py` (crypto,
attestation check, status file), `fugal_gateway/suppliers/venice_e2ee.py` (the adapter),
`tools/catalog_2026_12_15_e2ee.py` (the catalogue step). Contract: docs/CONTRACTS.md change
log 2026-12-15 (second entry); the feed fields: docs/WEB_CONTRACT.md (`e2ee`).

## What it is

Venice serves some open models inside TEEs (model ids `e2ee-*`; Intel TDX machines with
NVIDIA GPUs in confidential-computing mode, run by NEAR AI Cloud or Phala). Called like any
other model ("TEE mode"), the prompt still reaches Venice's servers as plaintext. Called
with Venice's E2EE protocol, the client encrypts each message to a key the TEE holds, and
Venice relays ciphertext only. Our gateway is that client, inside our own sealed TD:

```
buyer --TLS--> our sealed TD (TLS ends inside) --ciphertext via Venice--> provider TEE (TDX + GPU)
               encrypts to the TEE's attested key                         decrypts, runs, encrypts
               decrypts the answer          <--ciphertext via Venice--    the answer to our key
```

## The protocol (Venice's guide, read 2026-12-15; what we observed)

- Key exchange: ECDH on secp256k1; AES-256-GCM; key from HKDF-SHA256 (no salt, info
  `ecdsa_encryption`) over the shared x coordinate. Each message: a fresh ephemeral key;
  wire form hex(`ephemeral point (65) || nonce (12) || ciphertext+tag`).
- Headers: `X-Venice-TEE-Client-Pub-Key` (our per-attempt key), `X-Venice-TEE-Model-Pub-Key`
  (the attested key), `X-Venice-TEE-Signing-Algo: ecdsa`.
- The answer: every `content` and `reasoning_content` fragment (streamed or whole) is
  encrypted to our client key the same way. Roles, finish reasons and usage are clear.

Not in Venice's guide, observed 2026-12-15 (fixtures: `tests/fixtures/venice_e2ee/`):

1. **Assistant turns must be encrypted too.** The guide says user and system; a plaintext
   assistant turn is refused ("Encrypted field is not valid hex"). We encrypt every role.
2. **Tool definitions are dropped.** With `tools` set, both operators answered as if no
   tools existed. So an E2EE route declines any request with tools or earlier tool calls
   (whose arguments would travel in clear); the catalogue step removes `tools` from a
   product that becomes E2EE-only.
3. **The TDX quote is hex**, not base64 as the guide says (both accepted).
4. **Report data layout**: `signing_address (20 bytes) || 12 zero bytes || nonce (32)`, for
   both operators. Not documented; it is what Venice's own `server_verification` reports.
5. **Response signatures** sign `<hash>:<hash>` (Phala) or `<model>:<hash>:<hash>` (NEAR)
   with EIP-191 `personal_sign`; the hashes are of the operator's own view of the bodies and
   cannot be recomputed from ours (Venice says so). `signature_ok` verifies them; the
   gateway does not fetch them per request.
6. A wrong or stale model key gets `500 Inference processing failed` (retried, then the
   next route).
7. **`max_tokens` is ignored** (paid probe, 2026-12-15 evening: 8 asked; 13, 37, 30 and 147
   output tokens produced by the four NEAR models). The gateway enforces it itself
   (`suppliers/output_cap.py`): it counts the decrypted output (answer and reasoning) with
   its low token estimate, cuts the answer there with finish reason `length`, and still
   reads the stream to its end for Venice's usage. The buyer is billed at most `max_tokens`
   (as on every route); what Venice generated beyond it is our cost, recorded as subsidy on
   a subsidized route and as a sale below cost otherwise.

## The attestation check (control, every 5 minutes)

`FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S=300` runs `attest.venice_e2ee.refresh` for every
`e2ee-*` model the catalogue routes to Venice: `GET /api/v1/tee/attestation?model=&nonce=`
with Venice's key (free) and a fresh 32-byte nonce. Pass needs ALL of:

- our nonce echoed; the model asked for; Venice's `verified: true`; `tee_hardware`
  `intel-tdx`;
- the key a valid secp256k1 point; `signing_key` and `signing_public_key` equal when both
  are sent; keccak-256 of it ends in `signing_address`; `signing_algo` `ecdsa`;
- the Intel TDX quote genuine by DCAP (the subnet's verifier, `dcap-qvl`, Phala's PCCS, as
  for relays and SayGM); not a debug TD; its report data exactly the layout above with our
  nonce;
- the NVIDIA payload: not omitted, names our nonce, lists GPU evidence, each with our
  nonce where it names one.

It writes `FUGAL_GATEWAY_VENICE_E2EE_STATUS` (public keys and measurements only, mode 0644).
Our side failing (network, collateral, Venice 5xx) keeps the last good key until it ages
out; a definite failure withdraws it at once.

## Serving

A Venice `e2ee-*` route exists for selection only while its model's key is under 15 minutes
old; it is then `attested` (`attested_by: venice-e2ee`) and the feed shows `sealed: true,
e2ee: true`. Otherwise the route is not offered, and a call already selected is declined
before any byte is sent. It is never sent plaintext, whatever
`FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY` says; the sealed gateway refuses to start with
such a route and no status file. An answer fragment that does not open with the request's
key (or plaintext where ciphertext belongs) ends the answer as unreadable; nothing of it is
shown.

## What it proves, and what it does not

Proves: the key that decrypts our prompts was generated inside a genuine, non-debug Intel
TDX machine that is running now (fresh nonce), whose attestation also names NVIDIA GPUs
bound to that nonce. Venice relays ciphertext only.

Does not prove:

- **What code the TEE runs.** No measurement is pinned (neither operator publishes a
  reviewed build list). The status file records each TD's base measurement and, when its
  event log replays, its compose hash, so a change is visible. NEAR's machines run a compose
  manager that can start containers after boot (its attestation logs each action).
- **The GPU evidence's signatures.** We check the nonce binding only; NVIDIA's attestation
  service is not a host the sealed gateway may call. Venice's own `server_verification`
  reports it verified the NVIDIA chain.
- **Phala's second hop.** Phala's attested machine is its private AI gateway (its
  attestation says `serving: aggregator`; a 16-vCPU VM), which decrypts and forwards to an
  upstream GPU TEE it verifies itself (its signed receipt logs `route.selected` and
  `upstream.verified`); that check is Phala's, not ours.
- **Metadata.** Venice sees the model, sizes, timing, token counts and tool schemas (the
  last are refused on these routes anyway).

## Prices (2026-12-15)

First reading: Venice's E2EE prices are above the official price on at least one rate for
every product in our catalogue it has, so under the "never above the official price" rule no
existing product could be converted.

Owner decision (owner, 2026-12-15; catalogue production-2026-12-15b,
`tools/catalog_2026_12_15_e2ee.py`): E2EE is sold as four NEW products, `<base>:e2ee`, served
ONLY by Venice `e2ee-*` models hosted by NEAR AI Cloud (each model's attestation names
`tee_provider: near-ai`, checked 2026-12-15 by this gateway's own check, DCAP included; never
Phala, whose copies are Venice's `-p` ids). Retail is the base model's official row; where
Venice is dearer, the route is `subsidized` and Fugal pays the difference within
`FUGAL_GATEWAY_SUBSIDY_DAILY_USD` ($5 a day in the sealed compose; `billing.subsidy`), after
which the product pauses until 00:00 UTC (`503 product_paused`). No tools (`400
tools_not_supported`). Per million tokens, in / out (cached in):

| Product | Venice model | Retail (official) | Venice E2EE | Subsidized |
|---|---|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017:e2ee` | `e2ee-deepseek-v4-1-flash-1017` | $0.15 / $0.60 ($0.003) | $0.30 / $1.20 ($0.006) | yes |
| `z-ai/glm-5.3-flash:e2ee` | `e2ee-glm-5-3-flash` | $0.15 / $0.50 ($0.03) | $0.16 / $0.54 ($0.038) | yes |
| `qwen/qwen3.8-27b:e2ee` | `e2ee-qwen3-8-27b` | $0.50 / $3.00 (none: input rate) | $0.47 / $3.53 ($0.047) | yes (output) |
| `qwen/qwen3.6-35b-a3b:e2ee` | `e2ee-qwen3-6-35b-a3b` | $0.375 / $2.25 (none) | $0.182 / $1.18 ($0.06) | no |

Qwen 3.6 35B A3B is not a catalogue product: its row is Alibaba Model Studio's International
price, read 2026-12-15 (`tests/fixtures/prices/alibaba_qwen3.6-35b-a3b_2026-12-15.json`).
Venice's output caps (its `maxCompletionTokens`) are the products' `max_output_tokens`:
8,192, 32,768, 8,192 and 4,096; Qwen 3.6's E2EE context is 32,000 tokens at Venice.
