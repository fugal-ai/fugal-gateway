# Suppliers: classes, modes, turning one on, and staying cheapest

Rewritten 2026-11-28 (lane `supply`; the first version was lane `harden`'s). How the gateway
buys from many suppliers, how a buyer chooses between "Direct only" and "Best price", how
the operator connects a supplier the day a key arrives, and exactly what keeps prices true.

**Nothing in this document has run against any real supplier.** Every gateway-side wire
added here (OpenAI direct, Anthropic native, Gemini native, DeepSeek, Mistral, Z.ai, xAI,
Moonshot, SayGM, Engy, Chutes, Straitly, Cheaper Inference) is written from the supplier's
documentation (survey: an internal note)
and tested against fakes only. Each supplier entry says so (`verified_against_real_api:
false`) until `fugal-gateway supplier-test` passes against the real API.

**Since 2026-12-13 (owner decision): the site resells two suppliers only, Venice and
SayGM.** Cheaper Inference, Engy and Chutes are switched off (their entries and test records
stay); OpenRouter keeps the router's pinned call (`fugal/auto`) and, since catalogue 14b,
the seven Gemini routes (below).
Every product carries a route for each of Venice and SayGM that offers the model at or below
its retail row, which is the maker's official price on every rate (owner, 2026-12-14: never
above the official price; the 2026-12-13 rule "retail is the higher of the maker's row and
Venice's list" is withdrawn). A route above retail on any rate is left out, and a product left
with no route is off sale. Catalogue `production-2026-12-14a`, built by
`tools/catalog_2026_12_13.py`; plan and decisions:
an internal note.
The shipped catalogue is `production-2026-12-14b` (`tools/catalog_2026_12_14.py`): SayGM
rejected every Gemini request in the 2026-12-14 route probe, so the seven Gemini models are
sold through their 10a OpenRouter routes again (cost reported, capped at retail) and their
SayGM routes are out until SayGM serves Gemini (owner, 2026-12-14).
Catalogue `production-2026-12-19a` (`tools/catalog_2026_12_19_saygm_writes.py`, from 15d)
gives the SayGM rows of the eight OpenAI models SayGM lists with a single cache-write rate
(gpt-5.6 and gpt-6.x) that rate on the base tier; the 13a step had read only SayGM's
5-minute write key, so those rows billed a write at the input rate below 272k tokens.
Catalogue `production-2026-12-21a` (`tools/catalog_2026_12_21.py`, from 19a) removes the
SayGM routes of `anthropic/claude-haiku-5.5`, `claude-sonnet-5.5`, `claude-fable-5.2` and
`claude-sonnet-4.6`: SayGM's public list (read 2026-12-19 and 2026-12-21) no longer has
their upstream ids, and a miner's SayGM provider check on `claude-haiku-5-5` got 503 in
production. Their SayGM entries leave `deploy/miner-model-ids.production.json` too, so a
miner cannot offer them through SayGM. The products stay on sale through Venice (and
OpenRouter zero-retention where listed); their public price is now Venice's, at the
official price.
Catalogue `production-2026-12-23b` (`tools/catalog_2026_12_23.py`, from 21a; owner decision
2026-12-23) adds one product, `obliteratus/deepseek-v4.1-flash-1214-obliterated`: an
"obliterated" copy of DeepSeek V4.1 Flash 1214 (refusal behaviour removed; published by the
Hugging Face organisation OBLITERATUS; MIT licence; eight-bit), which Venice hosts. It is its
own product, never sold under a DeepSeek id, with one Venice route priced at Venice's public
list (read 2026-12-23) and `zdr_endpoints` (Venice marks it `private`). The paid check of the
route ran on 2026-12-23 (owner-approved; it answered with the model asked for).
**Its retail row is Venice's list price on that day, not a maker's official price:** DeepSeek
does not sell this copy. It is the first named product for which that is so, and four things
follow:

1. *Wording.* On the price list its `list` is Venice's list price, not an official price
   (docs/WEB_CONTRACT.md). The site and the Terms' definition of "the official price" must say
   so for it.
2. *No margin.* Fugal's own route bills exactly Venice's price (the markup is capped at
   retail), so it earns nothing, and less than nothing on a card-funded request.
3. *A Venice price rise sells below cost.* The price refresh holds a price above retail and
   keeps serving at the catalogue row (section 4, rule 3), with a `/health` problem "A
   refreshed price for route venice:obliteratus/... is held". Nothing takes the route out of
   selection. When that line appears: ship a catalogue with the new retail, or with the
   product off sale. At $0.075 / $0.30 per million the exposure is small; it is not zero.
4. *A Venice price cut leaves `list` stale.* The route follows the cut; `list` stays at this
   row until the next catalogue.

Other limits: a request that sets a reasoning effort is refused (Venice's entry has no
reasoning map and Venice is the product's only route), so it runs at Venice's default effort.
Miners may offer it through Venice only (`deploy/miner-model-ids.production.json`: no
OpenRouter or SayGM id; on 2026-12-23 neither listed this model).

**Held: Venice's other obliterated model, `obliteratus-kimi-k3-1-pro`** (a four-bit copy of
Kimi K3.1 Pro). Its licence (Lysios Community Model License v1.0) grants no commercial use,
counts selling access and providing an API as commercial, and lets Venice alone host
commercially, for 90 days from 2026-12-14; whether reselling Venice's API needs permission is
for the owner to settle with Venice. And Venice moved its price between $1 / $5 and $2 / $10
three times in its first week, so a retail row at the low price would sell below cost at each
rise. If it is added: make its retail Kimi K3.1 Pro's official row, which Venice's price has
never been above.
The sections below still describe every supplier the gateway can drive.

## 1. Supplier classes and the two modes

Every route has a class (`contracts.SupplierClass`). One table in `contracts/types.py`
(`SUPPLY_TIERS`, two columns) says which buyer mode may use it; nothing else decides this.

| Class | What it is | Examples | Mode needed | Behind a miner |
|---|---|---|---|---|
| `maker` | the model's own lab, called directly | OpenAI, Anthropic, Google, DeepSeek, Mistral, Z.ai, xAI, Moonshot, MiniMax | Direct only | Direct only |
| `cloud` | a cloud running the model under its maker's name | Bedrock, Azure, Vertex AI | Direct only | Direct only |
| `host` | runs open-weight models under its own name | DeepInfra | Direct only | Direct only |
| `attested_host` | a host whose machines are attested (TEE), with the attestation checked | Tinfoil | Direct only | Direct only |
| `aggregator` | routes to other companies' endpoints | OpenRouter (pinned, gateway side), Venice (gateway side, 2026-12-09), RedPill, NEAR AI | Direct only | Best price |
| `reseller` | resells someone else's accounts | Straitly, Cheaper Inference | Best price | Best price |
| `marketplace` | independent operators or other people's keys behind one API | Engy, Chutes, MoonMath, SayGM | Best price | Best price |
| `miner` | a subnet miner's relay: the behind-a-miner mode of its `upstream_class` | | see below | |

Classes follow the relay's list (relay/clouds 0980f2f, 2026-11-28): Engy and Chutes moved
from `host` to `marketplace`, so as gateway-side suppliers they need Best price and the
owner's written permission like the other opt-in classes.

- **Direct only** (`direct`, the default for every account) admits maker, cloud, host,
  attested host and the pinned aggregator. **Best price** (`all`) admits everything. A
  buyer picks Best price per request with `X-Fugal-Supply: all` (or the account's tier).
- **Miner routes.** A relay route's mode is the mode of the class of the upstream the relay
  calls for that route's provider, read from the approved relay upstream list
  (`FUGAL_GATEWAY_RELAY_UPSTREAMS`, the relay image's `upstreams.json`, which the registry
  already uses), in the behind-a-miner column: only a maker, cloud, host or attested host
  behind a miner is Direct only; an aggregator (OpenRouter, RedPill, NEAR AI) behind a
  miner is one more party the gateway cannot see, so Best price. So a miner reselling
  Cheaper Inference serves Best-price buyers only. A
  provider the list does not name is treated as a reseller (the strictest). With no list
  configured at all, every miner route is Best price only: configure the list.
- **The label is shown.** Every answer's `fugal.meta` carries `supplier_class` (the route's
  class, `miner` for a relay), `upstream_class` (for a miner route, the class of its
  upstream; null otherwise) and `supply_tier` (`direct` or `all`: the mode that route
  needs). The journal row records `upstream_class` too, and the price board shows both.
- `X-Fugal-Providers: <class or supplier id, ...>` narrows a request further (the new
  classes `host` and `marketplace` are accepted there).

## 2. The suppliers file

`deploy/suppliers.production.json` is the production file (`FUGAL_GATEWAY_SUPPLIERS`). It
lists every supplier the owner has decided on, **all switched off except SayGM and Venice**
(owner decision 2026-12-13; before it, SayGM, Cheaper Inference and Engy from 2026-12-03 and
Chutes and Venice from 2026-12-09; each off on a box until its key file exists). It holds no key and no
price. Format: `fugal_gateway/supplier_config.py`. Per entry:

- `supplier_id`: the relay's provider id for the same supplier (`openai`, `anthropic`,
  `google`, `deepseek`, `mistral`, `zai`, `xai`, `moonshot`, `saygm`, `engy`, `chutes`,
  `straitly`, `cheaperinference`), so both paths name a supplier the same way.
- `class`, `base_url`, `wire` (`openai`, `anthropic` or `gemini`).
- `key_file`: one file per supplier under `secrets_dir` (default
  `/etc/fugal-gateway/secrets`; `FUGAL_GATEWAY_SECRETS_DIR` overrides), owner the gateway's
  user, **mode 600**. A key file readable by anyone else stops the start. Read at call time,
  never stored, logged or printed. (`key_env`, a variable name, still works for old entries.)
- `cost`: `priced` (the catalog row times the tokens) or `reported` (the supplier's own
  figure from the usage frame, with `key`).
- `markup: "class"`: the markup is set per class (section 5), not per supplier.
- `request_rules`: fields forced or dropped on every request, and forced headers
  (`suppliers/rules.py`). Engy gets `provider: {"zdr": true}` and Cheaper Inference gets
  `zdr: true` plus the header `x-ci-stream-receipt: 1`: the same zero-retention values the
  relay forces for those two providers, so both paths behave alike. SayGM gets the header
  `x-gm-routing: cheapest`: its default routing is a lottery over workers between its floor
  and about list price, and the catalog's SayGM rows are the floor (they order selection);
  the public feed shows each route's `shown_price`, SayGM's highest current offer (section 4). Anthropic drops
  `temperature`, `top_p` and `top_k` (its newest models refuse them). A rule can never set
  the model, the messages, the output budget, the stream switch, or a credential header.
- `max_tokens_field`: `max_completion_tokens` for OpenAI direct (its reasoning models refuse
  `max_tokens`).
- `reasoning` (OpenAI wire only): how a reasoning setting (a buyer's or a router pick's) is
  sent, in the relay list's form, e.g. `{"reasoning_effort": ["low", "medium", "high"]}`
  (field name -> the values it takes). With no map the setting is carried only by
  pass-through, when the entry's `extra_allowlist` names `reasoning`; otherwise the route is
  refused for that request. Or per model: `{"models": {<catalog product id>: <map>}}`:
  the setting is carried only on the listed models, each through its own map; any other
  model, and every model when `models` is empty, is refused for a request that sets
  reasoning (the next route serves it). SayGM uses the per-model form (below).
- `price_source`: where the price refresh reads prices (section 4).
- `permission_granted`: every `reseller` and `marketplace` needs it set to `true` (after the
  owner records written permission) to be switched on, whatever else the entry says; a
  `requires_permission_note` says why. SayGM, a marketplace, needs it too.
- `verified_against_real_api`, `notes`.
- `attestation`: how the gateway checks the supplier's own attestation before its routes
  count as `attested` (the Verified preset; docs/CONTRACTS.md 3b). `none` (the default) or
  `saygm-tdx` (SayGM only: the gateway verifies SayGM's TDX gateway itself,
  docs/SAYGM_ATTESTATION.md); any other value is refused, since a kind exists only with its
  verifier. Only Verified requests depend on the check; other presets never do.

### What each supplier still needs before it can be switched on

| Supplier | Class | Wire | Needs |
|---|---|---|---|
| openai | maker | OpenAI | account and key; a real test |
| anthropic | maker | Anthropic native | account and key; a real test |
| google | maker | Gemini native | paid-tier account and key; owner on Google APIs Terms 4a; a real test |
| deepseek | maker | OpenAI | account and key; rows at the peak price; a real test |
| mistral | maker | OpenAI | account and key; the test proves the auth header |
| zai | maker | OpenAI | account and key; a real test |
| xai | maker | OpenAI | account and key; read its terms (unreadable to the survey); a real test |
| moonshot | maker | OpenAI | account and key; written opt-out of training on API content; a real test |
| saygm | marketplace | OpenAI | **switched on 2026-12-03** (resale permission on file); live-tested, `verified_against_real_api: true` |
| engy | marketplace | OpenAI | **switched on 2026-12-03** (resale permission on file); live-tested (ZDR flag forced), `verified_against_real_api: true` |
| chutes | marketplace | OpenAI | **switched on 2026-12-09** (owner decision; Best price only). Owner decision 2026-12-10: only sealed (`-TEE`, `confidential_compute: true`) routes that are not four-bit copies (reduced four-bit copies are not sold under the full model's name; 8-bit accepted; the id does not show quantisation, Chutes' list `quantization` does): one route today, Qwen3.8 27B (fp8); resale permission on file |
| venice | aggregator | OpenAI | **added 2026-12-09** (owner decision): Direct only and Best price; its "private" models also Zero retention on Venice's policy; `venice_parameters.include_venice_system_prompt: false` forced on every call |
| straitly | reseller | OpenAI | written resale agreement, then `permission_granted: true`; key; a real test |
| cheaperinference | reseller | OpenAI | **switched on 2026-12-03** (resale permission on file); live-tested, `verified_against_real_api: true` |

OpenRouter is built in, unchanged, and is the router's pinned route. TokenRouter is out.

**SayGM** (2026-12-03): resale permission on file (`permission_granted: true`). It is a
`marketplace`, so Best-price buyers reach it. It has no zero-retention option (its routes
are not `zdr`). Its routes are `attested` (Verified buyers reach it too) while the gateway's
own check of its TDX gateway is fresh (`attestation: "saygm-tdx"`, docs/CONTRACTS.md 3b,
docs/SAYGM_ATTESTATION.md). Settlement uses its reported cost.

**Cheaper Inference** (2026-12-03): resale permission on file (`permission_granted: true`).
Zero retention is forced (`zdr: true`, plus `x-ci-stream-receipt: 1` so streams carry the
billed cost), so its routes are `zdr`; a reseller is not on the Zero retention whitelist
(docs/CONTRACTS.md 3b), so they serve Best price only.

**Engy** (2026-12-03): resale permission on file (`permission_granted: true`).
`provider: {"zdr": true}` is forced, so its routes are `zdr` (a marketplace is not on the
Zero retention whitelist: Best price only; with no certified worker free it answers 503 and
the next route is tried).

The other suppliers stay off.

### Native wires: why, and what is lost

- **Anthropic native** (`/v1/messages`). Anthropic calls its OpenAI layer "not considered a
  long-term or production-ready solution": no prompt caching, empty usage details. The
  native adapter (`suppliers/native.py`) reuses the relay path's `wire/outbound_anthropic.py`
  and reads cache reads and writes. **Automatic prompt caching is not switched on**: Anthropic
  bills a cache write above the plain input rate and the gateway's `Usage` has no field for
  cache writes, so a priced route would under-count its own cost on every write. Switching
  it on needs a cache-write price rule first (an owner decision, then a small code change).
- **Gemini native** (`generateContent`). The OpenAI layer is beta; the native API reports
  usage on every answer (prompt, cached and thinking tokens), and the relay path already
  reads Google this way (`wire/outbound_gemini.py`). The gateway-side adapter is the same
  small class as Anthropic's. Native wires are priced (they report no cost).

## 3. Turning a supplier on

1. **Key file.** As root: `install -d -m 700 -o fugu /etc/fugal-gateway/secrets`, then write
   the key with `sudoedit /etc/fugal-gateway/secrets/<id>.key` (one line, nothing else),
   `chown fugu: ...`, `chmod 600 ...`. Never paste a key in a chat or a shell history.
2. **Routes.** Add the supplier's catalog routes (one per product it sells, with a price row;
   the operator runbook (not published) for the row hash). A route of a supplier that is off is left out at
   start (logged), so routes can be staged before the key exists.
3. **Resellers and marketplaces only:** after written resale permission,
   `permission_granted: true`.
4. **Test.** `fugal-gateway supplier-test <id> [--model <product>]` with the serving
   configuration (`sudo -u fugu env $(cat /etc/fugal-gateway.env) ...`). It prints
   `[PAID ~$0.01]` and sends nothing; with `--yes` (owner approval for that run) it makes two
   tiny calls and checks: key accepted, one non-streamed and one streamed answer, the model
   echoed matches the one asked (and shows what came back if not), usage present and within
   the gateway's own bounds, reported cost present (or the price row applied), time to first
   byte and total, forced fields sent. Exit 0 only when all pass. It never prints the key.
5. **Switch on.** `enabled: true` (and `verified_against_real_api: true` once the test
   passed), restart `fugal-gateway`, look at `fugal-gateway routes` (the board lists every
   supplier with on or off and why) and at `/health` `suppliers.<id>`.

### Safeguards on resold supply (review of 2026-12-03)

- **A refusal may be the route's.** A 400, 404, 413 or 422 from a gateway-side
  marketplace, reseller or host (`suppliers/base.py` `ROUTE_REJECT_CLASSES`) may be about
  the route (its model id, a parameter it alone does not take), not the request. ONE other
  route is tried with the same request. If it refuses too, the buyer gets the 400 (their
  request) and nothing is marked; if it serves, the refusing route is counted as failed on
  its circuit (three in a row: out of selection for the 30 s cool-down, out again at the
  first failure after it). Makers, clouds and the pinned aggregator keep the old rule: their
  refusal is the buyer's at once. (A miner relay's provider refusal already worked this
  way.)
- **The model echo is enforced** on marketplace and reseller routes, and checked before the
  first byte reaches the buyer: a different model is stopped there, not billed as the
  product (policy `model_mismatch`, what it cost us recorded), counted against the route,
  and the next route serves. If the echo arrives only later, the answer is still not
  billed. Other classes keep `FUGAL_GATEWAY_ENFORCE_MODEL_ECHO` (default: logged, billed).
- **Reported costs are bounded** by the route's own price row (`billing/cost_bounds.py`):
  zero or under a tenth of it (cache reads priced at zero for this bound), or over 100
  times it, and the call is costed on the row instead, marked estimated, logged and counted
  in `/health` `anomalies`; the high case is also a `/health` problem (the external check
  alerts). Miner routes and the aggregator are not judged.
- **Cheaper Inference's receipt.** Its stream ends with a receipt event
  (`suppliers/receipts.py`, entry key `receipt: "cheaper_inference"`): the cost is its
  `billing.billed_cost_usd` (a decimal string) on a final, complete, settled USD receipt
  only, else the call has no reported cost (estimated on the row, bounded). Promises
  checked on every final receipt: `requested_model` is the route's model, `techniques`
  empty (`x-ci-techniques: off` forced), `zero_data_retention` true on a zero-retention
  route (`requested_model` compared by `model_matches`; `techniques` null or absent is
  fine). A broken promise rejects the answer (policy `receipt_rejected`: not billed, route
  counted failed, anomaly `receipt_rejected`, `/health`
  `suppliers.cheaperinference.receipt_problem` while one is within the last 20 final
  receipts; `last_receipt` shows the latest verdict and its `model_lock`). A refuted zero
  retention also takes its routes out of the Zero retention preset, kept across restarts in
  `FUGAL_GATEWAY_ZDR_STATE` (default `zdr_refuted.json` beside the journal) until an
  operator runs `fugal-gateway zdr-refuted clear cheaperinference` and restarts; the buyer's
  answer carries `meta.zero_retention_refuted: true`. `supplier-test` adds a `receipt` row
  (and a receipt check per route in `--all`): a missing or broken final receipt fails. `x-ci-model-lock:
  1` is forced; the receipt's `model_lock` is recorded, not judged (its `enforced` meaning
  is not documented to us). The receipt is never forwarded to the buyer.
- **Reported usage is bounded for the bill.** On marketplace and reseller routes the buyer
  is billed for at most what the request could have used (input at the gateway's prompt
  bound, output at `max_tokens`, as a miner's usage is); the supplier's reported cost stays
  our cost (we owe it). Usage over the bound is counted (`resold_usage_over_bound`) and is a
  `/health` problem from the third time.
  Since 2026-12-06 every other route class is bounded too for paid requests (input at what
  the reservation held, output at `max_tokens` plus the model's documented reasoning
  floor; counted as `supplier_usage_over_bound`): docs/CONTRACTS.md 2a "Billed usage".
- **A reported-cost supplier serves only once verified.** With
  `verified_against_real_api: false` it is off (it can still be supplier-tested), unless
  its id is in `FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS`. `fugal-gateway supplier-test
  <id> --all` checks every catalog route of a supplier with one tiny call each.

### Vetted suppliers and router picks (owner decision 2026-12-03)

The whitelisting due diligence above is what "vetted" means: written permission where the
terms need it (`permission_granted`), `supplier-test` and `supplier-test --all` passed and
`verified_against_real_api: true` in the entry, the per-answer model-echo and receipt
checks, and the attestation check where the entry declares one. It covers ROUTER use too:
with `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY=1` a `fugal/auto` pick may be bought from a vetted
supplier's route for the picked model, instead of the per-model parity test of 2026-11-29
for these suppliers (docs/CONTRACTS.md 3, "Auto product"). The route must be at or below the
entry's menu price on every rate and carry the entry's settings unchanged (its reasoning
setting through the entry's `reasoning` map: Cheaper Inference and Engy have one from the
relay's list; SayGM has a per-model one, below; an entry with no explicit reasoning setting
stays on its pinned call). The
router keeps scoring on list prices; the bill is the serving route's, capped at the entry's
menu price; the pinned OpenRouter call stays as the fallback. Miners keep the parity rule.
Off by default: the repository's CLAUDE.md rule 4 must be amended by the owner first.

**SayGM's reasoning map (recorded 2026-12-04 UTC).** From two owner-approved live tests:
round 1, 2026-12-04 01:45 to 01:50 UTC (12 calls, $0.00137), and round 2, 2026-12-04 14:37
to 14:38 UTC (6 calls, $0.00093); workspace
an internal note. SayGM carries
a reasoning setting, for router picks and buyers alike, only on these models, only as the
`reasoning_effort` body field (the `reasoning` object reached OpenAI unchanged and was
refused with a 400), and only at efforts that were actually sent and served:

| Model | Efforts carried | Evidence |
|---|---|---|
| `openai/gpt-6-luna` | none, low, high | none gave 0 reasoning tokens (20 by default, 12 at high; round 1); low gave 29 (round 2). medium was never sent, so it is not carried |
| `openai/gpt-6.1-terra` | low | low served, 25 reasoning tokens (round 2) |
| `openai/gpt-6.1-sol` | low | low served, 5 reasoning tokens (round 2) |
| `openai/gpt-6.2-sol` | low | low served, 0 reasoning tokens: accepted, but on that prompt not distinguishable from none (round 2) |
| `openai/gpt-6.2-astra` | high | high served, 25 reasoning tokens (round 2) |
| `deepseek/deepseek-v4.1-flash-1017` | none, high | none gave 0 reasoning tokens and no reasoning text; high gave 57 and `reasoning_content` (round 1). Only the two observed values |

**`max` is refused.** `gpt-6.1-terra` at `max` got a 400 from OpenAI through SayGM
(`upstream_400`: "Supported values are: 'none', 'low', 'medium', 'high', and 'xhigh'"), so
no model carries `max`. The menu pins `max` on terra, both sols, astra and DeepSeek; those
picks, like every pick at an effort outside its model's list (medium and high on terra and
the sols, medium on Luna, low on DeepSeek), stay with the next route or the pinned call.
Each OpenAI model was sent one effort only: add another effort to a model only after a call
at it is served.

Still off: `kimi-k3.1-pro` (forwarded, but low and high gave the same answer); every Claude
model (SayGM converts the call to the Messages API with an undocumented mapping, no
reasoning output is observable, and SayGM's own error for Sonnet lists the accepted
efforts without `max`: round 1 call 11; `max` itself was not sent to a Claude model). A
pick for any of them
stays with the next route or its pinned call, as before.

## 4. Prices that stay true without hand edits

**The price refresh** (`fugal_gateway/pricefeed.py`) runs in the control process, **off by
default**: `FUGAL_GATEWAY_PRICE_REFRESH_S` (seconds; 0 is off), `FUGAL_GATEWAY_PRICES` (the
state file the control process writes and `serve` reads), `FUGAL_GATEWAY_PRICE_MAX_STEP`
(default 2). For every catalog route of a supplier with a `price_source` it reads the
supplier's own price or model list (never an inference call) and:

- applies a new price only after it has been the same on **two refreshes in a row** (no
  flapping); until then it is `pending`;
- **holds** a price that moved by more than the factor in one step, or that is above the
  product's list price on any rate, and reports it as a problem in the serving gateway's
  `/health` (so `fugal-gateway check` alerts) instead of applying it; a hold clears when the
  source comes back within bounds, or when the operator puts a new row in the catalog;
- holds a price that, in total, moved more than `FUGAL_GATEWAY_PRICE_MAX_DRIFT` (default 2)
  times from the last **operator-confirmed** price (the catalog row until confirmed), so a
  slow walk of small steps cannot carry a price anywhere; and never applies a rate below
  `FUGAL_GATEWAY_PRICE_MIN_LIST_BP` (default 1000 = 10%) of the list price;
- `fugal-gateway prices confirm <route_id>` is the operator's confirmation: a held price
  (not one outside the list bounds) becomes the applied row, and the applied row becomes
  the new baseline; `fugal-gateway prices show` prints the state;
- logs every applied change with old and new rates and keeps it in the state file
  (`history`, the last 20 per route); a held price is logged once per new held value;
- reads and stores input, output and (where the source has one) cached rates only. `serve`
  bills a refreshed route from `pricefeed.served_row`: those rates plus the cache-write
  rates, long-context tier and time windows of the route's CURRENT catalog row (so a catalog
  correction of those reaches routes with an applied row at the next restart; the state
  file format is unchanged, so a rollback reads it), each raised only where needed so that no write is
  below its tier's input rate and no long-context rate below the short-context rate of its
  class (2026-12-19; before, the refreshed row dropped them, so a priced route billed
  cache writes at its input rate and long requests at its short-context rates). Known
  limits: after a supplier's price cut, cache writes and long requests on that route stay
  at the catalog's rate for those classes (at most list), since no one publishes a cut
  rate for them; and when a supplier whose rows sit below list (SayGM) raises its rates,
  the raised write or long-context rate is a floor (the new input rate), not the
  supplier's true rate, which matters only for an answer costed on the row (no usable
  reported cost) and the `/health` reported-above-row check, never for the lock guard
  (which takes the lower of the catalog row and this one). The cached-read rate is the
  exception to "current catalog": when the source gives none (Venice's and SayGM's never
  do), the refresh stores the cached rate in force when it applied the row (as before
  2026-12-19), so a later catalog correction of a cached rate does not reach a route with
  an applied row until the state entry is replaced. Kept so the previous build still bills
  cache reads from the file at that rate (not at the input rate) and the step and drift
  bounds keep comparing a cached rate. `fugal-gateway prices show` prints the stored
  three-rate row, not the row `serve` bills from;
- keeps, per route, when the source last showed the price in force (`confirmed_at`). A failed
  or malformed read leaves the price in force and that time as they were, so its age shows
  (`/v1/prices` carries it as `price_checked_at`, docs/WEB_CONTRACT.md).

The serving process reads the state file when it changes; selection then orders by the
refreshed row. A call keeps the route object it was selected with, so the price a call is
charged at is always the one it was priced at, and that cost is journaled with the usage.

For a supplier that reports its true cost per call, selection uses the price row and
settlement uses the reported cost. When the reports run persistently above the row (three
in four of the last 20 such calls more than 1% above it, at least 10 seen), `/health` shows
a problem for that supplier (`suppliers.<id>.price_problem`).

**Sources in the production file** (written 2026-12-04 from one real answer each; the
answers are fixtures in `tests/fixtures/prices/`, parsed by
`tests/suppliers/test_price_sources_real.py`):

| Supplier | Source | Fields | Unit | Key |
|---|---|---|---|---|
| SayGM | `https://api.saygm.com/v1/models` | ordering: `pricing.dimensions.input_per_mtok_ndollars`, `output_per_mtok_ndollars`; shown: `price_range.route_ceiling.dimensions.*` (`shown_input`, `shown_output`) | integer nano-dollars per million tokens (`nano_usd_per_million`) | none |
| Engy | `https://api.engy.ai/v1/models` | `pricing.prompt`, `pricing.completion` | decimal string, USD per token | none |
| Cheaper Inference | `https://api.cheaperinference.com/v1/models?zdr=true` | `pricing.input_per_million`, `pricing.output_per_million` | decimal string, USD per million tokens | the supplier's key |

- **SayGM: two figures.** `pricing` (basis `cheapest_eligible_offer`, equal to
  `price_range.floor`) is the cheapest offer, what the forced `x-gm-routing: cheapest`
  usually bills: it is the route's ORDERING row (selection, reservation), so routing keeps
  minimising what a buyer actually pays. Cheapest routing also "favours providers with a
  strong recent success rate", so a call can be billed above the floor, up to
  `price_range.route_ceiling` (`highest_eligible_offer`): the highest current offer at the
  last read. Owner decision 2026-12-04 on what the site shows: the public feed shows that
  highest current offer (the catalog's `shown_price`, refreshed through `shown_input` /
  `shown_output` by the same rules), marked "est.". It is not a promise: offers can change
  between reads (every 10 minutes); the only guaranteed cap is the list price
  (`price_range.ceiling`, `published_retail`), and the bill is capped at list. Ceiling over
  floor in the 2026-12-04 answer (input and output alike): 1.00x Haiku 5.5, 1.68x Luna, 1.70x Terra, Sol 6.1, Sonnet 5.5 and Opus 5.5, 1.80x Kimi K3.1 Pro, 1.87x GPT-6.2 Sol, 2.05x GPT-6.2 Astra, 3.33x DeepSeek V4.1 Flash 1017. The bill follows
  the reported cost.
- **Engy.** One public price per model; whether a zero-retention worker (forced) is billed
  differently is not documented. The bill follows the reported cost.
- **Cheaper Inference.** The `?zdr=true` view lists the zero-retention schedule at top level
  (`pricing.zero_data_retention: true`): the rows the catalog holds, its posted price, shown
  as "est.". Its dearer long-context tier (`pricing.above_threshold`: Haiku 5.5 above
  100,000 prompt tokens, Luna, Terra and Sol 6.1 above 272,000, read 2026-12-04) starts at
  the product's `max_input_tokens`, above which the gateway refuses a named-model prompt;
  a router pick bought from it (vetted supply on) is not refused and could be billed at
  that tier, capped at the entry's menu price. Not a promise either: posted prices change.
  The bill follows the receipt's `billed_cost_usd`.
- **Cached input is not refreshed** for any of them: no catalog row has a cached rate, and a
  new rate would be held for the operator. The sources above publish one.
- Chutes (public `/v1/models`, USD per million, as the survey read it) and xAI (keyed
  `/v1/language-models`, cents per 100M tokens) are still the survey's reading: read one real
  answer before switching them on.

Switching the refresh on in production: the operator runbook (not published)

**Still manual:** every maker's price (OpenAI, Anthropic, Google, DeepSeek, Mistral, Z.ai,
Moonshot publish web pages, not price endpoints), Straitly, every product's list price
(retail), time-of-day prices (DeepSeek: rows at the peak price), long-context tiers, and the
dated price changes (Gemini 4 on 2026-12-01, Gemini 3.8 Flash on 2027-01-01): swap rows on
those dates.

## 5. What a buyer pays: markup per class

- `aggregator` routes (OpenRouter: the router's pinned call and the named-model fallback)
  are `legacy_margin` by default: cost x `FUGAL_BILL_MARGIN` (1.4), what the old server
  charged. `FUGAL_PRICING_POLICY=aggregator=market` prices them like everything else (the
  owner's decision of 2026-11-28: the router product is charged as the route that served
  it). Two ready settings blocks: `deploy/env/pricing.cutover-day.env` (identical to the
  old server) and `deploy/env/pricing.market-2026-11-28.env` (cost + 5% on every route Fugal
  pays for, 0% over the miner's price on miner routes); the operator runbook (not published) switches.
- Every other class is `market`: `min(retail, ceil(cost x (1 + markup)))`. The markup is
  `FUGAL_BILL_MARKUP_BP` (500, i.e. 5%) unless `FUGAL_BILL_MARKUP_BP_BY_CLASS` sets the
  class (`aggregator`, `miner`, `maker`, `cloud`, `host`, `attested_host`, `reseller`,
  `marketplace`; zero allowed). The owner's pricing is `miner=0` with 500 for the rest.
  Zero is a tested value; rounding still favours the platform.
- **Miner invariant:** on a miner route the bill is never below the miner's earning, at any
  markup including zero (`earn <= retail` is checked on every miner row), so what is
  collected always covers what the miner is paid. Tested in
  `tests/billing/test_markup_per_class.py`.
- A **negative** markup is refused at start-up with a plain sentence: on a miner route the
  user would pay less than the miner earns.
- **Selection agrees with the bill.** The order key is the buyer charge computed with the
  same policy and per-class markup the bill uses (`FUGAL_PRICING_POLICY` and
  `FUGAL_BILL_MARKUP_BP_BY_CLASS` included); the board shows the markup in force per route.

**What zero markup means for the operator.** On a gateway-side route at 0% the buyer pays
exactly what the supplier charges; nothing covers the card processor's fee on the buyer's
top-up (Stripe and similar, a few percent) or a supplier's own top-up fee (OpenRouter
charges 5.5% on card top-ups, 5% on crypto), so each such call loses those fees. A small
non-zero markup on gateway-side classes (for example `maker=300`) covers them; miners can
stay at zero (no dollars leave the gateway for a miner route).

## 6. Choosing the route

- Among eligible routes for the buyer's mode, the cheapest **expected buyer charge** for one
  million input plus one million output tokens goes first (a route cheap on input but dear
  on output can lose). A route without a price row (OpenRouter named models) is estimated at
  list price.
- **Ties** are broken by a fixed rule: class (maker, cloud, attested host, host, aggregator,
  then miners, resellers, marketplaces), then route id. Miner workers tied on price share
  the traffic by a uniform random shuffle (the miner "lottery"); that is the only random
  choice.
- **Health.** A route that fails three times in a row leaves selection for 30 s (a relay that
  refuses connections, at once). A **supplier** that fails five times in a row on any of its
  routes leaves selection for every model it offers for 30 s, and one with no key at once,
  so one failing supplier cannot make every request for each of its models wait through its
  retries. Not applied to miners (one relay's fault is that worker's) or to the pinned
  aggregator (the router's call never moves). Rate-limited routes go last.
- **The supplier watch** (`fugal_gateway/suppliers/watch.py`, off unless
  `FUGAL_GATEWAY_SUPPLIER_WATCH_S` is set; the operator runbook (not published) does one thing: prepaid
  BALANCES. A periodic job in the serving process reads the balance of each supplier whose
  entry has a `balance_source` (SayGM's `/v1/credits`, `balance.nano_usd`; Engy's balance
  needs an account token the gateway does not hold, Cheaper Inference's a key scope ours
  lacks). `out`: below `FUGAL_GATEWAY_SUPPLIER_OUT_USD` (0.50); `degraded`: below
  `FUGAL_GATEWAY_SUPPLIER_LOW_USD` (5.00); back to `ok` only at the low mark plus 10%; a state
  is adopted when two readings agree; an unreadable balance changes nothing (an `out`
  supplier stays `out`). States are kept across restarts in `supplier_watch.json` beside the
  journal. An `out` supplier is skipped through the selector's per-supplier check (the
  supplier circuit's place, as a separate reason) and dropped from the public feed at once.
  **Call failures are not the watch's:** the route and supplier circuits above,
  `SupplierStatus` and its `/health` problems handle them as before, and the feed's 10-minute
  smoothing keeps a short failure (or one refused call) from hiding a supplier. The public
  `suppliers` list in `/v1/prices` shows, for a supplier without a balance source, `out` only
  when the feed (after that smoothing) offers none of its routes.
- **Fallback.** If the first route fails before any byte reached the buyer, the next
  cheapest is tried; never after the first byte, and not when the buyer's request was
  refused.
- A conversation's previous route goes first while eligible (prompt-cache affinity).
- **`fugal/auto`** stays on its pinned OpenRouter call unless a passing, signed parity record
  exists for that exact request. Nothing in this document changes that call, its body or its
  price.

### Zero retention for closed models (owner decisions 2026-12-15: opt-in)

Claude, GPT, Gemini and Grok products can be bought through zero-data-retention routes priced
at or below the maker's official price, where one exists. Zero retention is OPT-IN, not
forced: catalogue `production-2026-12-15c` (`tools/catalog_2026_12_15_zdr.py`) ADDS the
supplier `openrouter-zdr` ("OpenRouter (zero retention)") for those products and removes
nothing. A key that allows every supplier is served cheapest first, as before (at an equal
price the opt-in supplier goes behind: `selection.select.tie_key`). A key whose supplier list
allows only `openrouter-zdr` is served only on it, and refused (503) when it is out of
service, never sent to a retaining supplier. The feed shows `zero_retention` per supplier and
per model (docs/WEB_CONTRACT.md).

`openrouter-zdr` is built in, like the pinned OpenRouter connection, from the same key
(no suppliers-file entry). Every route sends `provider.zdr: true` and `provider.only` with
its allow-list, and serves only while the zero-retention watch (`FUGAL_GATEWAY_ZDR_WATCH_S`,
900 s in the sealed compose) keeps a fresh reading of
`GET https://openrouter.ai/api/v1/endpoints/zdr` (public, keyless) on which an allow-listed
provider reports `safety_retention: false` and every endpoint at or below the official price
in force. If the reading goes stale only these routes stop.

Which suppliers can be zero-retention for closed models (sources read 2026-12-15):

- **OpenRouter, yes, per provider** (above).
- **Venice, no.** Its model list marks every Claude, GPT and Gemini model
  `model_spec.privacy: "anonymized"` (`api.venice.ai/api/v1/models`). Venice on that mode:
  "you should assume the provider is storing your content" and "The model provider processes
  your prompt under its own retention and privacy policies. Venice does not control this
  layer." (venice.ai/privacy); "the provider may still see the prompt"
  (docs.venice.ai/overview/privacy). Only its `private` models are zero-retention by its
  policy ("Privacy is enforced by contractual commitments — no prompt or response is
  stored", venice.ai/privacy).
- **SayGM, no.** "Frontier models are closed models reached through an upstream provider";
  "Do not claim ... that SayGM changes the provider's retention or training policy"
  (docs.saygm.com/security/privacy/); "The TEE description above does not extend to a
  provider's handling after content reaches it" (saygm.com/privacy-policy). It is also a
  marketplace, outside the zero-retention class whitelist (owner decision 2026-12-05).

On OpenRouter's list of 2026-12-15T19:39Z
(`tests/fixtures/zdr/openrouter_endpoints_zdr_2026-12-15_closed.json`):

| Products | `openrouter-zdr` route | Price vs official |
|---|---|---|
| Claude Haiku 4.5, Haiku 5.5, Sonnet 4.6, Sonnet 5, Sonnet 5.5, Opus 4.8, Opus 5, Opus 5.5 | Amazon Bedrock and Google Vertex | equal on input, output and cached input |
| GPT-4o mini, GPT-5.4, GPT-5.4 mini, GPT-5.5, GPT-5.6 Luna / Terra / Sol, GPT-6 Luna, GPT-6.1 Terra / Sol | Azure | equal |
| Grok 4.7 | Amazon Bedrock and Google Vertex (xAI's own ZDR endpoint does not qualify: its priority tier is 2 times the official price) | equal |
| Claude Fable 5.2 | none: no zero-retention endpoint listed | - |
| GPT-6.2 Sol, GPT-6.2 Astra | none: Azure and OpenAI both report safety retention | - |
| Grok 4.3 | none: xAI is its only provider, and its priority tier is 2 times the official price | - |
| the seven Gemini models | none: the only listed provider, Google Vertex, reports safety retention on every endpoint (its priority tier is also 1.8 times the official price) | - |

Re-run the step on a fresh list to add a route when a provider qualifies.

## 7. The price board

`fugal-gateway routes` (`--json` for a machine; on the box `sudo ... routes --from-unit
fugal-gateway.service`) prints every supplier with on or off and why, then for every
product each route: kind (pinned aggregator, gateway-side class, or `miner <hotkey> ->
<upstream class>`), the mode it needs (`direct` or `all`), supplier price, where the price
comes from (`catalog`, `refreshed`, `registry`), the markup in force, buyer price, the order
key, eligibility for a Direct-only and a Best-price buyer (with the reason when not), and
the route selection would call for each. It calls no supplier.
