# Web contract: what the gateway must keep so it can replace the old server

Frozen 2026-11-26 from two sources:

- the previous production server
  (the handlers at `do_GET`, `_route_only`, `_stream`, `_stream_anthropic`, `anthropic_response`);
- the site's parser, `fugal-web/public/assets/chat.js` (the SSE loop reads `j.fugal.stage`,
  `j.fugal.meta` and `choices[0].delta.content`).

The golden fixtures are in `tests/fixtures/web/`. Contract tests compare the gateway's
output to them **by shape**: same keys, same types, same order of frames. Values differ.
A key starting with `_` in a fixture is a note, not part of the shape.

## Endpoints

| Method and path | Credential | Fixture |
|---|---|---|
| `GET /health` | none | `health.json` |
| `GET /v1/models` | none | `models.json` |
| `GET /v1/prices` | none | `prices.json` (shape below; added 2026-11-28; per supplier since 2026-12-14, presets removed) |
| `GET /v1/me` | required | `me.json`; `me_billed.json` with settle detail on (2026-12-02) |
| `GET /v1/key` | API key | `key.json` (2026-12-14, launch gate 11b) |
| `GET /v1/auth/me` | none | `auth_me.json` |
| `POST /v1/route` (also `/route`) | none | `route.json` (scores are odds); `route_ranking.json` (they are not; 2026-12-04) |
| `POST /v1/chat/completions` (also `/chat/completions`) | required | `chat_nonstream.json`, `chat_stream.json` |
| `POST /v1/messages` (also `/messages`) | required | `messages_nonstream.json`, `messages_stream.json` |
| `POST /v1/responses` (also `/responses`) | required | `responses_nonstream.json`, `responses_stream.json` (2026-12-14, launch gate 10c: the OpenAI Responses format, used by Codex) |
| `POST /v1/auth/google`, `POST /v1/auth/logout` | none | return 503 `not_configured` (Google sign-in is retired) |
| `GET /v1/tokenomics/live` | none | no fixture; shape in "Public tokenomics feed" below (2026-12-19, tokenomics v8; 404 unless switched on) |

Listen on port 8090. Caddy proxies `/v1/*` and `/health` to it.

`GET /v1/me` with `FUGAL_GATEWAY_SETTLE_DETAIL=1` (2026-12-02; the flag means the
redesign's schema is applied): `usage_today.bill_usd` is what the user was charged today
(Supabase `account_bill_today`), and `usage_today.cost_usd` carries the same figure, so no
client, old or new, sees the supplier's cost. With the flag off it is as before
(`cost_usd` is the metered supplier cost, no `bill_usd`). A bill that cannot be read is a
503, like the rest of the ledger.

`GET /v1/key` (2026-12-14, launch gate 11b; the market norm, OpenRouter's
`GET /api/v1/key`): needs an API key (`Authorization: Bearer sk-fugal-...` or `x-api-key`)
and costs nothing (no supplier is called, nothing is billed or journalled). Body:

```json
{"balance_usd": 4.25,
 "key": {"name": "CI runner", "spent_this_month_usd": 0.75,
         "monthly_limit_usd": 10.0, "remaining_usd": 9.25}}
```

- `balance_usd`: the account's credit (as `/v1/me` `credit_usd`) less what its paid
  requests hold right now: reservations of requests still running, answers whose
  settlement is not confirmed yet, spend settled after the reading. Rounded DOWN to the
  microdollar; can be negative.
- `key`: the key that sent the request only, read fresh (not from the 10 s key cache).
  `name` (the dashboard's name), `spent_this_month_usd` (since 00:00 UTC on the 1st),
  `monthly_limit_usd` (null when none) and `remaining_usd` (the limit less this month's
  spend, never below 0; null when no limit). Dollars as 6-place JSON numbers, like `/v1/me`.
- No key, an unknown or revoked key, a site session or a hotkey signature: 401
  `authentication_error` (the same status and envelope as the answer endpoints). The
  ledger or the key read failing: 503 `service_error`. A gateway without
  `FUGAL_GATEWAY_KEY_SETTINGS=1`: 503 `not_configured`.

`GET /v1/prices` (added 2026-11-28): the public price feed. Unauthenticated, rate limited
per address like `/v1/route` (429 above it), cached for 60 s (`Cache-Control: public,
max-age=60`), and a 503 with the plain message "prices are not available right now; try
again in a minute" when it cannot be built. It passes Caddy's existing `fugalai.com/v1/*`
rule, so no proxy change is needed. With the demand fee on (tokenomics v8 rule 2,
`FUGAL_GATEWAY_DEMAND_FEE`), every buyer price in it includes the fee at the `u` the gateway
holds now (what a request admitted now is charged; the card share too, as a card buyer
pays): still never above `list`. Off, or `u` 0: the same prices as before.

```json
{"updated_at": 1797300000, "currency": "USD", "unit": "per_million_tokens",
 "models": [
  {"id": "fugal/auto", "maker": "fugal", "list": null, "price": null, "best": null,
   "suppliers": [], "capabilities": ["stream", "tools"],
   "note": "priced per answer by the model the router picks"},
  {"id": "openai/gpt-6-luna", "maker": "openai",
   "list":  {"in": 0.10, "out": 0.50, "cached_in": 0.01, "cache_write": 0.125},
   "price": {"in": 0.05, "out": 0.25, "cached_in": 0.005, "estimated": true,
             "price_checked_at": 1797299400},
   "price_max": {"in": 0.09, "out": 0.45, "cached_in": 0.009},
   "price_basis": "measured",
   "price_measured": {"requests": 50, "window_s": 604800, "as_of": 1797299700},
   "best":  {"in": 0.05, "out": 0.25, "supplier_class": "marketplace", "estimated": true,
             "price_checked_at": 1797299400},
   "suppliers": [
     {"id": "saygm", "label": "SayGM",
      "price": {"in": 0.05, "out": 0.25, "cached_in": 0.005},
      "price_max": {"in": 0.09, "out": 0.45, "cached_in": 0.009},
      "price_basis": "measured",
      "price_measured": {"requests": 50, "window_s": 604800, "as_of": 1797299700},
      "estimated": true, "price_checked_at": 1797299400,
      "sealed": true, "keeps_nothing": false},
     {"id": "venice", "label": "Venice",
      "price": {"in": 0.09, "out": 0.45, "cached_in": 0.009},
      "price_max": {"in": 0.09, "out": 0.45, "cached_in": 0.009},
      "price_basis": "exact", "price_measured": null,
      "estimated": false, "price_checked_at": 1797299400,
      "sealed": false, "keeps_nothing": false}],
   "capabilities": ["stream", "tools"], "context_tokens": 922000,
   "long_context_above_tokens": 272000,
   "context": {"window_tokens": 1050000, "max_output_tokens": 128000,
               "served_window_tokens": null, "max_prompt_tokens": 922000,
               "prompt_limit": "maker", "max_answer_tokens": 128000,
               "source": "https://developers.openai.com/api/docs/models/gpt-6-luna",
               "read": "2026-12-15", "missing": null}}
 ],
 "key_suppliers": [
   {"id": "openrouter", "label": "OpenRouter", "sealed": false, "keeps_nothing": false,
    "models": 0, "cheapest_on": 0, "router": true},
   {"id": "saygm", "label": "SayGM", "sealed": true, "keeps_nothing": false,
    "models": 34, "cheapest_on": 21, "router": false},
   {"id": "venice", "label": "Venice", "sealed": false, "keeps_nothing": false,
    "models": 25, "cheapest_on": 4, "router": false}]}
```

(Figures and flags in the example are illustrative, not a reading of production.)

**Since 2026-12-14 (launch gate 11, owner-approved: presets are removed; each API key carries
its own supplier list instead).** "Each model's price right now, per supplier, per million
tokens." This is a breaking change for a site that reads the preset fields; what fugal-web
reads today and what it must read instead:

- `price` (new; replaces `direct`, `best`, `verified`, `zdr` as the model's one price): what a
  paying request whose API key allows every supplier is charged right now, for one million
  input / output / cached-read input tokens, through the supplier selection calls first, by
  the billing code (under the market policy never above the official price, `list`).
  `cached_in` is present only where that supplier's cached rate is known before the call
  (absent for a supplier that reports its cost after the call). `estimated` and
  `price_checked_at` as below. `null` when no priced supplier can serve the model now, and
  for `fugal/auto`. A key that allows fewer suppliers can pay more (the first ITS list
  allows, in `suppliers` order), never above the official price.
- `suppliers` (new; replaces `providers`, and is a different shape): who can serve the model
  right now, one entry per supplier, **in the order requests go**: the first serves each
  request; if it fails before any byte, the next one does, and so on (never another model).
  That order is selection's own for a key that allows every supplier (cheapest first on one
  million input plus one million output tokens, with the gateway's usual tie and health
  rules); a key's list removes the suppliers it does not allow and keeps the order. Each
  entry: `id`, the supplier id an API key's list names (stable; the catalogue's
  `supplier_id`: `saygm`, `venice`, `openrouter`, `miner` for every subnet operator
  together); `label`, its public name (as `served_by`); `price` (`in`, `out`, and `cached_in`
  where known: what that supplier would charge, under the same cap); `estimated`,
  `price_checked_at` (as below); `sealed`: every route of this supplier for this model runs on
  attested hardware right now (`SupplierRoute.attested`: TEE, checked by the gateway);
  `keeps_nothing`: every such route keeps nothing (`SupplierRoute.zdr`). Both are read live
  and are `false` until true; a site must not print "Sealed (TEE) · keeps nothing" for an
  entry where either is false. Empty for `fugal/auto`.
- `key_suppliers` (new, top level): every supplier an API key's list can name, for the API
  keys page (Keys table "All [N]" / "[k] of [N]", Edit key and Create key rows), sorted by
  label. `id`, `label`, `sealed`, `keeps_nothing` (true only when true for every model it is
  listed under), `models` (how many named models it can serve right now), **`cheapest_on`**
  (on how many of them it is first in `suppliers`, so it serves them for a key that allows
  every supplier: the dashboard's "cheapest on [n] models"), `router` (true for the supplier
  of the router's pinned call, OpenRouter: it serves `fugal/auto` picks and is listed even
  when it serves no named model; a key that leaves it out gets a `fugal/auto` pick only from
  a parity-approved or vetted route of a supplier it allows, else `400
  no_allowed_supplier`). Computed by the gateway from the rows as shown (after the 10-minute
  smoothing), so the counts always agree with the models' `suppliers`; a site may also
  count them itself from `suppliers[0].id`. `N` on the API keys page is the length of this
  list.
- `e2ee` (2026-12-15, additive), on each `suppliers` entry and each `key_suppliers` entry:
  every route of that supplier for the model is end-to-end encrypted right now: the gateway
  encrypts the request, inside its own sealed TD, to a key that a TEE proved it holds within
  the last 15 minutes (Intel TDX quote checked by DCAP, key and a fresh nonce bound into the
  quote's report data, NVIDIA GPU evidence bound to the same nonce), and only that TEE can
  read it (docs/VENICE_E2EE.md). `false` until true. Today only Venice `e2ee-*` routes can
  be. An E2EE entry is also `sealed`.
- `e2ee.open_models` (2026-12-15, additive, top level; **redefined the same day**, third
  entry, below): the site's ONE switch for the "Open models: end-to-end encrypted" card.
  First it meant "every open model on sale is E2EE only"; since catalogue 15b E2EE is sold as
  its own products, so it means **E2EE products on sale and attested**.
- **E2EE products and the subsidy pause (2026-12-15, third entry; owner-approved).** Exact
  fields for the site:
  - per model row, `e2ee` (bool): the catalogue's promise that this product is served ONLY
    end-to-end encrypted to an attested TEE (catalog `e2ee`; today the four `<model>:e2ee`
    products, Venice `e2ee-*` models hosted by NEAR AI Cloud). `false` on every other
    product.
  - per model row, `sealed` (bool): the same promise for sealed hardware (an E2EE product is
    only ever served inside a TEE), so equal to `e2ee` today. Whether it is on sale RIGHT NOW
    is `suppliers` (non-empty) and `price` (non-null), as for any model; each `suppliers`
    entry keeps its live `sealed` and `e2ee` (above).
  - per model row, `paused`: `null`, or `{"reason": "daily_subsidy_allowance_used", "until":
    <Unix seconds>}` while a product served only by subsidized routes is paused (its
    `suppliers` is then `[]` and `price` `null`); `until` is the next 00:00 UTC. Proposed site
    wording: "Paused until 00:00 UTC".
  - top level `e2ee.open_models`: `on` (bool): at least one E2EE product is on sale with
    every supplier it lists `e2ee` (attested within the last 15 minutes); `models`: those
    product ids, sorted; `paused`: the E2EE product ids paused by the subsidy allowance;
    `off`: the other E2EE product ids (no fresh attestation or no supplier right now);
    `makers`: per maker of `deepseek`, `qwen`, `moonshotai`, `z-ai`, `on` (one of its E2EE
    products is on sale), `models` (its E2EE products listed) and `e2ee_models` (those on
    sale); `max_attestation_age_s` (900). `not_e2ee` is gone (it named plaintext models that
    kept the old meaning off). Proposed site change: print "End-to-end encrypted. Decrypted
    only inside sealed hardware (TEEs), from our gateway to the GPU." for the products in
    `models` while `on` is true (and the site's own `market.home.e2ee` allows it).
  - The E2EE products' `capabilities` lack `tools`: the site must not offer tools with them.

```json
{"id": "deepseek/deepseek-v4.1-flash-1017:e2ee", "maker": "deepseek", "e2ee": true,
 "sealed": true, "paused": null, "capabilities": ["stream"],
 "list": {"in": 0.15, "out": 0.6, "cached_in": 0.003, "cache_write": 0.15},
 "price": {"in": 0.15, "out": 0.6, "cached_in": 0.003, "estimated": false, "...": "..."},
 "suppliers": [{"id": "venice", "label": "Venice", "sealed": true, "keeps_nothing": true,
   "e2ee": true, "...": "..."}]}
"e2ee": {"open_models": {"on": true, "models": ["deepseek/deepseek-v4.1-flash-1017:e2ee"],
  "paused": [], "off": ["qwen/qwen3.8-27b:e2ee"],
  "makers": {"deepseek": {"on": true, "models": 1, "e2ee_models": 1}, "...": {}},
  "max_attestation_age_s": 900}}
```

  The buyer is never charged above the official price of the base model (`list`): where
  Venice's E2EE price is higher, Fugal pays the difference, up to a daily amount
  (`FUGAL_GATEWAY_SUBSIDY_DAILY_USD`, $5 in the sealed compose); past it the product is
  `paused` and a request for it is refused `503 product_paused` (below).

- `zero_retention` (2026-12-15, additive; owner decisions 2026-12-15: zero retention for
  closed models at or below the official price, OPT-IN), on each `suppliers` entry and each
  `key_suppliers` entry: every route of that supplier for the model keeps nothing
  (`keeps_nothing`) AND is of a class zero retention admits (never a reseller, a marketplace,
  or an aggregator behind a miner: a middleman that keeps nothing still sees the request).
  `false` until true. The supplier made for it is `openrouter-zdr`, label "OpenRouter (zero
  retention)": OpenRouter's zero-data-retention endpoints, restricted per call to providers
  OpenRouter lists with no safety retention and at or below the official price, served only
  while the gateway's reading of that list is fresh (if it goes stale, only these routes
  stop). `false` for the router's pinned call in `key_suppliers`.
- `zero_retention` (2026-12-15, additive), on each model row: zero retention is AVAILABLE for
  the model right now, i.e. at least one supplier listed for it has `zero_retention` true. It
  is not the default: a key that allows every supplier is served cheapest first, exactly as
  before (`price`, `suppliers[0]`). A buyer opts in with an API key whose supplier list allows
  only zero-retention suppliers (for closed models, `openrouter-zdr`); such a key is served
  only on them, and with none in service the request is refused (`503`), never sent to a
  retaining supplier. `false` for `fugal/auto` (a router pick is served on its pinned call;
  a key allowing only `openrouter-zdr` gets `400 no_allowed_supplier` for it).
- `zero_retention.closed_models_available` (2026-12-15, additive, top level): the site's ONE
  switch for "zero retention is available for every closed model on sale". Closed models: the
  named models of Anthropic, OpenAI, Google and xAI (`maker` `anthropic`, `openai`, `google`,
  `x-ai`), their open-weight families (Gemma, gpt-oss) excluded. `on` is true only when at
  least one of them is on sale (`suppliers` not empty) and every one on sale has
  `zero_retention` true. Computed from the rows as shown; a model off sale neither counts nor
  blocks. `makers` (per maker `on`, `models`, `zero_retention_models`), `not_available` (the
  ids on sale without it) and `suppliers` (the ids that provide it: what a key must allow, and
  only those) explain it. It never describes what a default key gets. Proposed site use: say
  "zero data retention available (opt in per API key)" on the closed-models card only while
  `on` is true; otherwise per model from each row's `zero_retention`; never "all requests are
  zero-retention".

```json
"zero_retention": {"closed_models_available": {"on": false,
  "not_available": ["anthropic/claude-fable-5.2", "google/gemini-4-neon"],
  "suppliers": ["openrouter-zdr"],
  "makers": {"anthropic": {"on": false, "models": 9, "zero_retention_models": 8},
    "...": {}}}}
```

**Since 2026-12-15, seventh entry (owner-approved 2026-12-15: the price list undersold
SayGM; additive fields, and a change of what `price` means).** `price` is now the TYPICAL
charge: what a request through that supplier is USUALLY charged, per million tokens. Before,
for SayGM it was its highest current offer, which for many models equals the official price,
while customers were charged about half of it (SayGM's reported cost plus the fee, capped at
the official price). Per model (beside `price`) and per `suppliers` entry (beside its
`price`), three fields, always present (null where `price` is null):

- `price` (`in`, `out`, `cached_in` where known): the typical charge. Never above
  `price_max`, which is never above `list`. The deprecated `best` follows it.
- `price_max` (`in`, `out`, `cached_in` where known): the most a request through that supplier
  is charged at its CURRENT offers: SayGM's highest current offer plus the fee (refreshed
  every 10 minutes from SayGM's public list), capped at the official price; for another
  supplier that reports its cost after the call (OpenRouter, Cheaper Inference, Engy, and
  SayGM where its highest offer is above the official price), the official price itself,
  because nothing else bounds its bill; for a supplier billed from its own posted price
  (miners, Venice), that price (`price_max` = `price`). The ONLY guarantee is the official
  price, `list`: every bill is capped at the official price of the tokens it used (section 4
  of CONTRACTS). A site may say "typically X, at most Y at current offers" from `price` and
  `price_max`, and "never above the official price" from `list`; it must not say "never
  above Y" of a `price_max` below `list` (an offer can rise between two readings).
- `price_basis`: where `price` comes from.
  `"measured"`: the median share of the official price that paying customers were actually
  charged through that supplier for that model in the last 7 days (every account weighing
  the same; the higher of two middle values), times the official rates; shown only with at
  least 20 requests from at least 3 accounts that bought credit (`FUGAL_GATEWAY_TYPICAL_*`;
  off unless `FUGAL_GATEWAY_TYPICAL_S` is set; `fugal_gateway/typical.py`), and held at or
  below `price_max`. `"estimate"`: the supplier's own usual price under the fee (SayGM: its
  floor, the cheapest eligible offer, which its cheapest routing takes and selection orders
  by; Cheaper Inference, Engy: their posted price); the bill follows the cost the supplier
  reports. `"list"`: the supplier publishes no price before the call (OpenRouter): estimated
  at the official price. `"exact"`: the supplier's posted price is the bill (miners, Venice).
  `estimated` stays as it was (true unless `"exact"`).
- `price_measured`: with `"measured"`, `{"requests", "window_s", "as_of"}` (`requests` AT
  LEAST this many, in steps of 1, 2, 5, 10, 20, 50, ...); null otherwise. Never a share, a
  request, an account or a route.

The selection order and every bill are unchanged: the order was always by the supplier's
usual price, and bills follow the supplier's reported cost under the official cap. Only what
the feed SHOWS changed. The 10-minute smoothing applies to the three new fields too.

- `best` (DEPRECATED, kept only until fugal-web reads `price`): the same figure as `price`, in
  the old Best-price shape (`in`, `out`, `supplier_class`, `upstream_class` for a miner,
  `estimated`, `price_checked_at`), so today's Models and Home pages keep showing a price.
  It will be removed once the site no longer reads it.
- Removed: top-level `presets` and `default_preset`; per model `direct`, `verified`, `zdr`
  and `providers` (with its `presets`, `class`, `zdr`, `attested`, `resold_from`). A site
  that still reads them finds them absent: today's prices.ts treats that as an older feed
  (no preset tabs, no provider list) and keeps working on `best`.
- **Supplier ids are now in the feed** (they are what a key's list names). Route ids, worker
  ids and miner hotkeys never are.

The notes below describe the shape before 2026-12-14; the parts about presets, `direct`,
`verified`, `zdr` and `providers` are history (kept, not rewritten, as corrections are
logged). The rules on `list`, `estimated`, `price_checked_at`, smoothing, `measured`,
`uptime`, `context_tokens` and the top-level `suppliers` (the supplier watch) still apply.

Added 2026-12-02 (additive; a site that reads only `direct` / `best` needs no change):

- `presets`: the presets a key or a request may name; `default_preset`: what a request gets
  when neither its headers nor its key name one (`FUGAL_GATEWAY_DEFAULT_PRESET`).
- `verified` / `zdr`: the same shape as `direct` / `best`, for a buyer in that preset
  (docs/CONTRACTS.md section 3b); `null` when no route qualifies right now.
- `providers`: who can serve the model right now for a Best-price buyer, cheapest first (on
  one million input plus one million output tokens), each at the charge a buyer would pay
  through it, in the same units. `label` is a company name (`labels.COMPANY_NAMES`), or a
  plain description of the class for a supplier without one ("Reseller", "Model host"), or
  "Independent operator (TEE)" for subnet miners, folded into one entry per company they
  resell (`resold_from`, null when not known) and per `zdr` / `attested`, at the cheapest
  of them. `class` is the route's supplier class. `zdr`, `attested`: the route properties
  of CONTRACTS.md section 3b. `estimated`: as below. Empty for `fugal/auto`.
  Since 2026-12-10 the list also holds every route the Zero retention preset admits (so an
  aggregator's zero-retention-only route appears, with `zdr: true`), and each entry carries
  `presets`: the preset ids, from `best`, `direct`, `verified`, `zdr` in that order, under
  which it can serve the model right now, computed by the same admission code that routes
  requests. Read this field instead of deriving presets from `class` and `zdr` (a
  reseller's `zdr: true` is its own flag; Zero retention still does not admit it).
- `capabilities`: the catalog's caps for the model (`stream`, `tools`, ...). Until
  2026-12-06 this said "There is no `context_tokens`: the catalog holds no context window
  (its `max_input_tokens` is the prompt size a list price holds for, a different thing)";
  the owner then approved publishing that limit, as below, under its exact meaning.
- `context_tokens`, `long_context_above_tokens` (added 2026-12-06, additive, owner-approved;
  integers, per named model, each present ONLY where the catalog records the figure, never
  guessed, never null): `context_tokens` is the most prompt (input) tokens a request naming
  the model may carry through Fugal (the catalog's `max_input_tokens`; a larger prompt, by
  the gateway's own estimate, is refused 400 before any supplier is called). It is Fugal's
  limit, not the maker's whole context window, which can be larger, and it does not count
  the answer's output tokens. `long_context_above_tokens` is the prompt size above which the
  maker's long-context rates apply (the list row's `long_context`); it matters to a
  `fugal/auto` answer, since a request naming the model is refused above `context_tokens`.
  Example (Claude Haiku 5.5 in the production catalog): `"context_tokens": 100000,
  "long_context_above_tokens": 100000`. A model without either key: the site shows "not
  stated". `fugal/auto` carries neither.
  **Correction (2026-12-15).** The refusal described above ended on 2026-12-13 (owner plan
  B2, `handlers/answer.py`): a prompt above `max_input_tokens` is served, reserved and billed
  at the maker's long-context rates; nothing is refused at `context_tokens`. Since catalogue
  `production-2026-12-15d` (owner approval 2026-12-15) `max_input_tokens` is the maker's
  input limit for every product whose every route bills the long-context rates at or below
  the official row (e.g. Claude Haiku 5.5: `"context_tokens": 1000000,
  "long_context_above_tokens": 100000`); only MiniMax M3 keeps 512,000 (its one Venice row
  has no long-context tier). Read `long_context_above_tokens` for where the price changes and
  `context.max_prompt_tokens` (below) for what can be sent.
- `context` (added 2026-12-15, additive, owner-approved; catalogue `production-2026-12-15d`):
  every model's context window as its MAKER publishes it, and what a customer can actually
  send. An object on every row, every key always present, a figure `null` where it is not
  known (never guessed):
  - `window_tokens`: the maker's context window, input and output together (integer).
  - `max_output_tokens`: the most output tokens one answer may have, as the maker states it
    for its standard API (not a batch-only or beta extension). Fugal may cap an answer
    lower; that is not this figure.
  - `served_window_tokens`: the most context (input and output together) the model's
    suppliers serve, only where every one of them serves less than the maker's window (the
    E2EE Qwen products: Venice's `e2ee-qwen3-6-35b-a3b` serves 32,000, `e2ee-qwen3-8-27b`
    262,144); `null` otherwise.
  - `max_prompt_tokens`: the most prompt (input) tokens a request naming the model can
    carry through Fugal: the lower of the maker's own input limit (its stated maximum input
    where it states one, e.g. OpenAI's "Maximum input tokens", else its window) and
    `served_window_tokens`. `context_tokens` does not lower it: Fugal refuses no prompt at
    that size (see the correction above). This is the number to print as "you can send up
    to".
  - `prompt_limit`: which one sets `max_prompt_tokens`: `"maker"` (the maker's own limit,
    also on a tie) or `"supplier"` (the served window; e.g. `qwen/qwen3.6-35b-a3b:e2ee`,
    32,000); `null` when `max_prompt_tokens` is null.
  - `max_answer_tokens`: the most output tokens one answer can have through Fugal: the lower
    of the maker's `max_output_tokens` and Fugal's own ceiling for the model (a request's
    `max_tokens` is capped at it; e.g. 4,096 on `qwen/qwen3.6-35b-a3b:e2ee`). `null` when
    neither is known, and for `fugal/auto`.
  - `source`, `read`: the maker's own page the figures were read from, and the date (UTC,
    `YYYY-MM-DD`). Null when nothing is recorded.
  - `missing`: why a figure is null (e.g. "xAI states no maximum output for grok-4.7"); null
    when both figures are set. For `fugal/auto` the figures are always null (each answer is
    the picked model's) and `missing` says so; a model the catalogue has no entry for says
    "not recorded in the catalogue".
  The keys `context_tokens` and `long_context_above_tokens` keep their meaning unchanged.
  Suggested site wording: "Context window: {window_tokens}. You can send up to
  {max_prompt_tokens} tokens; answers up to {max_answer_tokens} tokens", a footnote when
  `prompt_limit` is `"supplier"` ("the only supplier serves a smaller window"), and the
  price change at `long_context_above_tokens` where present; "not stated" for a null figure.

- `updated_at`: Unix seconds when the feed was built (at most 60 s old).
- `list`: the catalog's list price (the official price in force now, short context), with
  `cached_in` and `cache_write` (2026-12-05, additive): the maker's official cached-read and
  cache-write rates per million tokens (the input rate where the maker states none).
  **One exception** since catalogue `production-2026-12-23b`: a model no maker sells. For
  `maker: "obliteratus"` (an obliterated copy hosted by Venice) `list` is VENICE'S list price
  on the day the catalogue read it, not an official price, and it does not follow Venice's
  later changes. The site must not call it "official" for such a model. `direct` / `best`: what a paying user in "Direct only" /
  "Best price" mode would be charged right now, for one million input and one million
  output tokens, under the pricing settings in force: the selector's own choice for that
  mode (the same code as `fugal-gateway routes`), priced by the billing code. `null` when no
  eligible route exists. `supplier_class` is the serving route's class; `upstream_class` is
  present only for a miner route.
- Numbers are dollars per million tokens, exact to the picodollar (up to twelve decimal
  places; no rounding beyond the charge's own rounding up to whole picodollars).
- `estimated`: `false` when the figure is exactly what the user is charged per token: miner
  routes at their posted price and gateway-side routes priced from their own price row
  (the bill is that row times the tokens under the pricing rule). `true` when the supplier
  reports its cost per call (OpenRouter today, the router's pinned call and the named-model
  fallback): the figure is the list price (or the route's estimate row) under the pricing
  rule, while the bill follows the cost the supplier reports. Show it as "est.".
  For SayGM the figure is its highest current offer at the gateway's last read (the most
  its cheapest routing could bill then, est.), while the route is chosen on its usual
  price, the floor; a request is often billed less than shown. (CORRECTION 2026-12-15, seventh
  entry: that figure undersold SayGM, which bills about half of the official price on many
  models while its highest offer is near the official price. Since then `price` is the
  typical charge, the floor or the measured median, and the highest current offer is
  `price_max`; above.) For Cheaper Inference and
  Engy it is their posted price (est.); Cheaper Inference bills a dearer tier above the
  prompt size the gateway accepts for a named model. The only guaranteed cap is the list
  price.
- Short outages do not show: when a route is only cooling down after failures (or rate
  limited), the feed keeps the figure it would show with every route healthy for up to 10
  minutes; a route still out after that, or a lasting change (a supplier switched off, a new
  price, no eligible supplier), is shown as it is at the next refresh.
- The 10-minute smoothing applies to `verified`, `zdr` and `providers` too (since
  2026-12-14: to `price`, `best` and `suppliers`).
- `price_checked_at` (added 2026-12-04, additive; in every price object and every
  `providers` entry, ALWAYS present, `null` while the price refresh is off): Unix seconds when the supplier's own price list last showed the price
  that figure is built from (the gateway's price refresh), or `null` when no refresh has
  confirmed it (a hand-entered catalog row, a miner's posted price, a route without a price
  row). A failed refresh leaves the last confirmed price and this time unchanged, so an old
  time means an old estimate. Show it with "est." (for example "est., checked 12 min ago").
- No supplier id, route id or miner hotkey is ever in the feed. (Since 2026-12-14 supplier
  ids are, in `suppliers[].id` and `key_suppliers[].id`; route ids and hotkeys still never.)
- `measured` (added 2026-12-04, additive; per model, present only while the gateway's
  measured prices are on, `FUGAL_GATEWAY_MEASURED_S`, AND the model passed every threshold
  below; absent otherwise): what customers actually paid for this model against its list
  price, over a recent window:
  `"measured": {"ratio": 0.62, "requests": 200, "scope": "all_presets_except_direct",
  "window_s": 604800, "as_of": 1796400000}`.
  `ratio` = (what paying customers were charged) / (the same requests' tokens at the
  model maker's list price), to three decimals, always in (0, 1]; the saving to show is
  `1 - ratio`. Dollar-weighted, with each paying account capped at a fifth of the list
  value (the default minimum of 5 accounts), so no single customer can set the figure or
  be read from it. `scope`: counted are requests under Best price, Verified and Zero
  retention, never Direct only; **show `measured` only under the Best price tab**, never
  under Direct only, Verified or Zero retention (those keep the price object's figure,
  "est."). A `fugal/auto` answer counts under the model that answered. Counted:
  settled, paid (not free, not stake allowance), fully collected requests billed by the
  market rule (never above list), from accounts that had bought credit when the request
  was made (Supabase `account_state.purchased_ever`, below; a hotkey account's gamma credit
  always counts as bought); never answers that were not billed or billed by a special
  policy, and never requests from an account whose credit was only ever the one-time
  starter credit (2026-12-04). A request that read cached tokens counts only where the maker's cached
  list rate is known (otherwise the maker's own cache discount would read as a Fugal
  saving). `requests`: AT LEAST this many were counted, the largest of 1, 2, 5, 10, 20, 50,
  100, 200, 500, ... the count reaches. `window_s`: the window (7 days by default).
  `as_of`: Unix seconds of the computation; a figure older than three computation
  intervals is withdrawn. Published only with at least 50 requests, 5 distinct paying
  accounts (one person is one account, whether by a browser session or an API key) and
  $5 of capped list value in the window (the gateway's defaults).

  **Supabase `account_state(uuid)` must return `purchased_ever boolean`** (fugal-web,
  2026-12-04, with the starter credit: true once the account has a `topup` row) before the
  measured prices are switched on, and (2026-12-05) before the gateway build that treats
  unknown as never bought is deployed (the operator runbook, not published). The gateway reads it by name with every allowance and
  records it in the journal row when the request is admitted (`requests.purchased_ever`:
  1, 0, or NULL when unknown: rows written by a build before 2026-12-04, or read from a
  database without the column). A database without the column reads as unknown for every
  account: nothing is published until it is there (the safe side), every account is held
  to the never-bought limits (2026-12-05), an error is logged once per process and the
  operator's `/health` `problems` says so while it lasts. Besides the measured prices it decides only the limits of an account
  that has never bought credit (Rules, "Accounts that have never bought credit"); never
  the charge, the route or a miner's earning. The control process's miner rejection holds
  use the same rule (CONTRACTS.md, "A provider's own 400 through a relay").
- `suppliers` (added 2026-12-04, additive; present only while the gateway's supplier watch
  is switched on, `FUGAL_GATEWAY_SUPPLIER_WATCH_S`): one entry per gateway-side supplier
  the gateway buys from (not OpenRouter, the router's pinned call; not subnet miners), for
  the Status page, sorted by label:
  `"suppliers": [{"label": "Cheaper Inference", "state": "ok", "checked_at": 1796400000},
  {"label": "Engy", "state": "ok", "checked_at": 1796400000},
  {"label": "SayGM", "state": "out", "checked_at": 1796400000}]`.
  `label`: the same public name as `providers[].label`. `state`: `out` when the supplier
  serves nothing right now: its prepaid balance is below the gateway's floor (then its
  routes are in no figure of `models` until it is topped up, with no 10-minute smoothing),
  or none of its routes is in the feed as shown (after the smoothing); `degraded` when its
  prepaid balance is low (still used); `ok` otherwise. Only suppliers that publish a balance
  (SayGM today) can be `degraded`. `checked_at`: Unix seconds of the last balance reading,
  or for a supplier without one, when the feed was built (null before the first reading).
  Never a balance, an account or a supplier id. Same cache as the rest of the feed (60 s).
- `uptime` (added 2026-12-06, additive, owner-approved; per model, present only while the
  gateway's uptime is switched on, `FUGAL_GATEWAY_UPTIME_S`, AND the model's window holds
  at least the threshold of requests; absent otherwise, never null):
  `"uptime": {"ratio": 0.987, "requests": 1200, "window_s": 604800, "since": 1796400000,
  "as_of": 1797004800}`. Over the requests for this model that ENDED in the last 7 days
  (`window_s`) and reached a supplier: `ratio` = answered / (answered + failed), rounded
  DOWN to three decimals (show `ratio x 100` as a percentage, e.g. "98.7% answered, last 7
  days"). Answered: the answer was sent. Failed: the buyer saw an error after every
  fallback was tried (a supplier error or a stream it broke, a timeout, no route left, or
  Fugal's own error while serving); a supplier that failed and was replaced by one that
  answered is not a failure. Not counted at all: refusals (400, 402, 429 and the like,
  before or at the supplier), the buyer's own disconnects (an answer the supplier finished
  for a buyer who had gone included), a request cancelled by a restart. A `fugal/auto`
  answer counts under the model its last attempt called. `requests`: AT LEAST this many
  were counted (rounded down to two significant figures). `since`: Unix seconds of the
  window's start, or of the first recorded outcome when that is later (the gateway began
  recording then), so a window younger than 7 days says so. `as_of`: Unix seconds of the
  computation; a figure older than three computation intervals is withdrawn. Published
  only with at least 100 counted requests in the window (`FUGAL_GATEWAY_UPTIME_MIN_REQUESTS`,
  the gateway's default; at least 20): one failure then moves the figure by at most one
  point, so a thin sample is never shown. Computed every `FUGAL_GATEWAY_UPTIME_S` seconds
  (300 suggested) from the gateway's own journal (`request_outcomes`: per request, the
  model and whether it was answered), off the request path; the feed reads the cached
  result. Aggregates per model only: no account, key, supplier, route, cost or
  per-supplier failure is in it, and the public `/health` keys are unchanged.
- `allowance` (added 2026-12-21, additive; per model, every row including `fugal/auto`,
  present only while the stake allowance is on, `FUGAL_GATEWAY_STAKE_ALLOWANCE=1`; with it
  off no row has the field and the feed is byte for byte what it was):
  `"allowance": {"covered": true, "why": "covered"}`. `covered`: a request naming this
  model, paid from a lock allowance, would be admitted to a subnet miner right now by price
  and switches. The gateway decides it with the code the answer path uses
  (`handlers.answer.allowance_cover`: the cheapest-route guard over the catalog's routes
  with the price book's rows, the lockers' pool switch, the per-miner price check), so the
  site needs no rule of its own (fugal-web's `allowance-models.ts` guesses can go,
  long-context models included). `why`, one stable code: `covered`; `not_a_named_model`
  (`fugal/auto`: the allowance never pays a router pick); `no_fugal_route` (Fugal sells the
  model through no non-miner route); `no_priced_fugal_route` (Fugal's routes for it report
  their cost after the call, so there is no posted price to be below: the OpenRouter-only
  models); `no_miner` (no miner offers it); `lockers_pool_closed` (miners offer it but the
  lockers' share of this epoch is used; card buyers may still see a miner in `suppliers`);
  `miner_not_cheaper` (no miner offering it is strictly below Fugal's own price on every
  token class and prompt length). Stable on purpose: a miner only at its new-miner ramp cap
  on calls in flight still counts (it frees up when a call ends), a circuit cooling down is
  not looked at, a miner the ramp closed for the epoch does not count. Not per account: the
  allowance left, the minutes before 00:00 UTC and an API key's supplier list (a key whose
  list leaves out independent operators never uses the allowance) are checked per request.
  No miner, route, price or floor is in it. Same 60 s cache as the rest of the feed; it
  reads nothing the feed did not already read (no chain or database read).

The answer endpoints accept any `model` value, as the old server did (it ignored the
field): the site sends none, and clients such as Claude Code and the SDKs send their own
model names. See "Model field in" for what each value means.

**Public `/health`** (2026-12-05, the lead's decision on review finding G; it used to keep
every key the old server sent, money and traffic counters included). Through the proxy the
answer holds EXACTLY these keys, and nothing else:

| Key | What | The site reads it in |
|---|---|---|
| `status` | `ok`, or `degraded` when the request journal cannot be read within half a second, or (2026-12-07) while one of the gateway's HTTP connection pools is failing for want of connections or was rebuilt in the last 5 minutes, or (review 7) while the gateway has been at `limits.max_in_flight` requests in flight for over 30 s without a break (every new request then gets 503 `at_capacity`; it is `ok` again as soon as one ends). `/health` answers at once whatever the pools are doing: the public answer reads nothing over the network | `src/scripts/status.ts` (the Status page's fallback) |
| `router` | the served router's identity, verbatim (opaque; the site reads `source`, `head_sha256`, `uid`, `protocol`, `epoch`, `lambda`) | `src/scripts/served.ts`, `measured.ts`, `measured-block.ts` (via `network.ts`, `board.ts`, `home.ts`) |
| `limits` | the configured limits (below): caps, not counters (`max_in_flight`, 2026-12-07: the whole gateway's) | `src/scripts/limits.ts` (the API reference's Limits table; `answers_per_min`, `answers_per_min_new_account`, `running`, `running_new_account`, `default_max_tokens`) |
| `served` | opt-in, coarse totals (below) | `src/scripts/counter.ts` via `home.ts` (`tokens`, `since`) |
| `price_cap` | boolean (2026-12-05): true when every answer is billed at most the official price of the tokens it used; false only when the operator set `FUGAL_GATEWAY_ALLOW_UNCAPPED=1`. The site prints "never more than the official price" only while it is true | (new: for the site's price sentence) |

(Checked read-only against the site's tree at `fugal-web-est` on 2026-12-05: no file reads
any other `/health` key.) GONE from the public answer: `queries`, `spend_usd`,
`spend_cap_usd`, `day_spent_usd`, `daily_cap_usd`, `free_daily_reqs`, `free_daily_usd`,
`public_tier`, `signin_required`, `ledger`, `budget` (with its `free_spent_*`,
`metered_requests_today`, `exposure` reservations, running and refusal counts, and
`anomalies`), `journal` and `miners`. The OPERATOR view (asked from the box itself:
loopback, no proxy header) keeps all of them, as `tests/fixtures/web/health.json` shows,
plus `router_queue`, `suppliers`, `routes_out`, `input_ratios`, `router_scores`,
`admission` (2026-12-07: `max_in_flight`, `in_flight`, `peak`, `refused`), `http_clients` (2026-12-07: per HTTP client, `pool_timeouts`, `failing_in_a_row`,
`rebuilds`, `last_rebuild_age_s`, `troubled`) and `problems`. In it, `journal` is what the request journal still owes, from the reconciler
(`open`, `unsettled`, `unsettled_stuck`, `rejected`, and `oldest_unsettled_request_id`
(2026-12-07, review 7: the oldest unsettled row, null when none); null, with `status`
`degraded`, when the journal cannot be read); `budget` carries `exposure` (`running`, `reserved_usd`,
`free_in_flight_usd`, `refused`) and `anomalies`, and `budget.openrouter_balance_usd` the
supplier balance.

Added 2026-12-05 (additive, public, OFF unless the gateway sets `FUGAL_GATEWAY_SERVED_S`):
`served`, what the gateway has served so far:

```json
"served": {"tokens": 18342210, "requests": 4120, "since": "2026-11-28", "as_of": 1795890000}
```

`requests`: answers a customer was charged for (journal rows settled with a bill above
zero); `tokens`: their input plus output tokens; both ROUNDED DOWN to two significant
figures in the public answer (4,567 -> 4,500; since 2026-12-05, so the figure cannot serve
as a traffic meter; the operator view's `served` is the same rounded block); `since`: the UTC date of the earliest of
them; `as_of`: Unix seconds of the computation. NOT counted: free-tier answers (billed
zero), refused requests, failed or abandoned attempts, unbilled attempts (a fallback's lost
attempt, a model mismatch, a broken receipt), rows billing rejected or not yet settled,
route previews. Stake-tier and hotkey answers are billed, so they count. Refreshed on a
timer, at most once per `FUGAL_GATEWAY_SERVED_S` (not per request), only ever grows, survives restarts (recomputed from the journal).
The key is ABSENT (not zero) when the setting is off, before the first computation, when
nothing has been served, or when the last good computation is older than three intervals.
Aggregates only: no account, supplier or model. The site decides when it is big enough to
show.

Added 2026-12-04 (additive; for the site's docs, which read it without a key): `limits`,
the limits in force.

```json
"limits": {"answers_per_min": 600, "answers_per_min_new_account": 60,
           "answers_per_min_free": 6,
           "router_seconds_per_min": 24, "router_seconds_per_min_new_account": 12,
           "queued_picks": 2, "queued_picks_new_account": 1,
           "running": 8, "running_new_account": 4, "default_max_tokens": 4096,
           "max_in_flight": 128}
```

`answers_per_min` and `running`: answers an account that has bought credit may start a
minute and have running at once (`FUGAL_GATEWAY_RATE_LIMIT_PAID`,
`FUGAL_GATEWAY_MAX_RUNNING_PAID`); `..._new_account`: the same for an account that has
never bought credit, or whose purchase is unknown (`FUGAL_GATEWAY_RATE_LIMIT_NEW`,
`FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED`); `answers_per_min_free` (2026-12-05): answers a
minute for an account only the free tier serves (`FUGAL_GATEWAY_RATE_LIMIT`), null when the
free tier is off (`FUGAL_FREE_DAILY_REQS` or `FUGAL_FREE_DAILY_USD` 0, the launch setting);
`router_seconds_per_min` and `queued_picks` (2026-12-05): the estimated router seconds a
minute `fugal/auto` picks may use, and the picks that may wait for the router at once, for
one account that has bought credit; `..._new_account`: the same for a free-tier or
never-bought account, which also applies per address (see "Router latency and limits");
`default_max_tokens`: since 2026-12-13 the least output budget a request without
`max_tokens` is fitted down to (it is sent up to the model's whole ceiling, fitted to the
balance); before, what a named model was sent then;
`max_in_flight` (2026-12-07): requests the WHOLE gateway serves at once, all accounts
together (`FUGAL_GATEWAY_MAX_IN_FLIGHT`, 128), past which a request gets 503 `at_capacity`
(below). A per-minute limit that is switched off is null. Each value is the setting the serving
process started with; "Limits" below says what each one means.

## POST /v1/responses (2026-12-14, launch gate 10c; owner-approved)

"Send a request in OpenAI Responses format (used by Codex)." The OpenAI Responses API
beside `/v1/chat/completions` and `/v1/messages`, so Codex works with Fugal: its
`~/.codex/config.toml` sets `model_provider = "fugal"` and a `[model_providers.fugal]` with
`base_url = "https://api.fugalai.com/v1"`, `env_key = "FUGAL_API_KEY"` and
`wire_api = "responses"`. Same credentials, admission, holds (`X-Fugal-Held-USD`), billing
(`X-Fugal-Cost-USD`, `X-Fugal-Charge-USD`, the same bill as the chat wire for the same
tokens), failover, the key's supplier list (`400 no_allowed_supplier`), `fugal/auto` routing
(text only, `400 router_needs_named_model`, as on chat) and error envelope and codes as the
other two answer endpoints. The gateway turns a Responses body into the chat body and runs
the chat path (`fugal_gateway/wire/responses.py`); only the answer's shape differs.

**Stateless.** The gateway keeps no response, so the caller sends the whole conversation in
`input` on every request (Codex does, with `store: false`). Refused 400, before anything is
reserved, called or billed: `previous_response_id` (`previous_response_not_supported`), and
`store: true`, `background: true`, `conversation`, a stored `prompt` template or an
`item_reference` input item (`store_not_supported`). `store` left out counts as false (the
OpenAI SDKs leave it out by default; OpenAI would then store the response, Fugal does not,
and says so with `store: false` on every response). Why refuse an explicit `store: true`
instead of ignoring it: the caller asked for something that will never exist (a stored
response to fetch or continue from), and Fugal's promise is that it keeps nothing; a clear
400 now beats a 400 on the next turn.

**Request.** `model` (`fugal/auto` or a model id from `/v1/models`), `instructions` (the
system prompt), `input` (a string, or items: `message` with roles user, assistant, system or
developer and `input_text` / `output_text` / `input_image` parts; `function_call`;
`function_call_output`), `tools` (`function` tools: `name`, `description`, `parameters`,
`strict`), `tool_choice` (`auto`, `none`, `required` or `{"type": "function", "name"}`),
`max_output_tokens` (the output budget, as `max_tokens` on chat: the hold is sized from it),
`temperature`, `top_p`, `parallel_tool_calls`, `reasoning.effort` (a named model; validated
as `reasoning` on chat), `text.format` (`json_object` / `json_schema`, carried as
`response_format`), `prompt_cache_key`, `stream`. Built-in tools (`web_search`,
`file_search`, `computer_use_preview`, `code_interpreter`, `image_generation`, `mcp`,
`local_shell`, `custom`, ...) follow the `unsupported_tool` rule: beside function tools they
are left out of what is sent and listed in `fugal.ignored_params` as `tools[]: <type>`; a
request whose tools are all built-in is a 400 `unsupported_tool`, as is a `tool_choice` that
names one. An `input_image` must carry an `image_url` (https or `data:`); one by `file_id`
is a 400 `unsupported_content`. `reasoning` input items are dropped (the gateway relays no
reasoning, and OpenAI's encrypted reasoning means nothing to another supplier), as are other
item types it cannot send (`input[]: <type>` in `fugal.ignored_params`); `custom_tool_call`
and `local_shell_call` items and their outputs are carried as function calls so a later
output still finds its call. Not carried and listed: `include`, `truncation` (unless
`disabled`), `max_tool_calls`, `reasoning.summary`, `text.verbosity`. Accepted without
effect, as on chat: `metadata`, `user`, `safety_identifier`, `service_tier`,
`client_metadata`, `stream_options`.

**Response** (`responses_nonstream.json`). `id` `resp_<request id>`, `object: "response"`,
`created_at`, `status` (`completed`; `incomplete` with `incomplete_details.reason`
`max_output_tokens` when the answer was cut at the budget, `content_filter` when a filter
cut it), `error: null`, `model` (the model that answered, never `fugal/auto`, as on chat),
`output` (one `message` item with one `output_text` part when there is text or nothing
else, then one `function_call` item per tool call: `id` `fc_<request id>_<n>`, `call_id`,
`name`, `arguments` as the model wrote them), `previous_response_id: null`, `store: false`,
`usage` (`input_tokens`: the whole prompt, cache reads included; `input_tokens_details.
cached_tokens`; `output_tokens`; `total_tokens`; no `output_tokens_details`, because the
gateway does not know the reasoning share of the output) and `fugal` (the meta object, as on
chat, `tool_calls` included). The next turn sends each call's result as
`{"type": "function_call_output", "call_id", "output"}` after the `function_call` items.

**Stream** (`responses_stream.json`): `event: <type>` + `data: <json>` frames, each with a
`sequence_number` from 0, no `[DONE]`. `response.created`, `response.in_progress` (on a
router answer it carries the `route` stage as `fugal: {"stage": ...}`, so a client meets no
event type it does not know), then with the first text `response.output_item.added`
(message), `response.content_part.added`, one `response.output_text.delta` per supplier
delta; once served `response.output_text.done`, `response.content_part.done`,
`response.output_item.done`; each tool call as its own item (`response.output_item.added`,
one `response.function_call_arguments.delta` with the whole arguments text, `.done`,
`response.output_item.done`); last `response.completed` (or `response.incomplete`) whose
`response` carries `usage` and `fugal`. There is no `worker` stage event on this wire: the
cost is in `response.fugal`. A failure after the stream opened is `response.failed` with
`response.error` `{code, message, type}` (the gateway's code, or its type when there is
none). The response id is fixed when the stream opens (the first attempt's, as chat chunk
ids are); `fugal.request_id` is the settled attempt's.

## Rules

- **Generation parameters** (2026-11-29). On a named model `stop`, `top_p`, `top_k`,
  `presence_penalty`, `frequency_penalty`, `seed`, `response_format` and
  `parallel_tool_calls` reach the provider or, when no route can carry them, the request is
  refused with a 400 naming them (docs/CONTRACTS.md section 2b). `n` other than 1 and
  `logprobs: true` are a 400 (empty or zero values mean unset); `user` is accepted and not
  forwarded. A router answer neither validates nor sends them, as before (no router request
  that was a 200 becomes a 400 for a parameter), and lists in `fugal.ignored_params` every
  buyer field it did not send (temperature, stop, reasoning, thinking, tool_choice where
  not sent, and the rest; docs/CONTRACTS.md section 2b). On `/v1/messages` a stop-sequence
  end is `stop_reason: stop_sequence` with the matched text where the provider gives it. A
  named request the model cannot do (a reasoning effort it does not accept, tools with a
  reasoning setting it refuses) is a 400 naming the constraint; a setting applied to fit
  the model is listed in `fugal.reasoning_applied`. The Anthropic-shaped endpoint carries
  `stop_sequences`, `top_p`, `top_k`, `tool_choice` and `thinking`/`output_config` on a
  named model; image blocks (base64 or url source) are carried there on a named model,
  document blocks are a 400 (`unsupported_content`, below).

  **Tools, E2EE products and the subsidy pause (2026-12-15).** A named model the catalogue
  does not give the `tools` capability (`capabilities` in `GET /v1/prices`; today the E2EE
  products) refuses a request carrying tool definitions with `400 invalid_request_error`,
  `error.code: "tools_not_supported"` (also `X-Fugal-Error-Code`), before anything is
  reserved or called; an E2EE product refuses earlier tool calls or tool results in the
  conversation the same way (their arguments would cross Venice in clear), and any non-text
  part with `400 unsupported_content` ("end-to-end encrypted and carries text only"). A
  product served only by subsidized routes whose day's allowance is used up is refused
  `503 service_error`, `error.code: "product_paused"`, with `Retry-After` (seconds to 00:00
  UTC); nothing is reserved, called or billed. Before 2026-12-15 a request with tools to a
  model without them was a `503 no_route`.

  **What a named model's request may carry (2026-12-05, review of ce72337).** Text parts,
  image parts or blocks (each reserved at the model's maximum image cost, URL and inline
  alike), tool calls and tool results (text or images inside them, counted the same way) and
  an assistant's thinking history. Anything else, anywhere, tool results included (a file,
  `input_file`, document, audio or video part or block, a type this gateway does not know, a
  part without a type), on either endpoint, is refused 400 `invalid_request_error`,
  `error.code: "unsupported_content"` (also `X-Fugal-Error-Code`), with a message naming the
  model and the types, before anything is reserved or called; nothing is billed
  (`tests/fixtures/web/error_unsupported_content.json`). Their input cannot be bounded before
  the call (a PDF's pages, a video's length). Until then a file, audio or video part on
  `/v1/chat/completions` was forwarded to the aggregator unbounded. On `/v1/messages` an
  image block inside a `tool_result` is refused the same way ("image in tool_result"): the
  suppliers' wire carries text only in a tool result, and it used to be dropped silently;
  put the image in a user turn (on `/v1/chat/completions` an image part in a tool message
  is forwarded as sent and counted).

  **Tools (2026-12-05, review of a5e4f28).** Only client function tools: on
  `/v1/chat/completions` `{"type": "function", "function": {...}}` (a `cache_control`
  marker allowed); on `/v1/messages` a tool with `name` and `input_schema` (no `type`, or
  `custom`). Anything else (`web_search`, a provider-prefixed type, `custom` on chat,
  Anthropic's server tools such as `web_search_20250305` or `code_execution_...`, an untyped
  entry, unknown top-level fields) is refused 400 `invalid_request_error`, `error.code:
  "unsupported_tool"`, naming the type: a server-side tool would run, and bill, at the
  supplier.

  **Message fields (2026-12-05).** A chat message keeps `role`, `content`, `name`,
  `tool_calls`, `tool_call_id`, `function_call`, `refusal`, the thinking history
  (`reasoning`, `reasoning_content`, `reasoning_details`) and `cache_control`. `audio`,
  `file_ids`, `files` or `attachments` when set, or a role other than system, developer,
  user, assistant, tool or function, is refused 400 `error.code:
  "unsupported_message_field"`. Any other key (what SDKs echo back, such as `annotations`,
  or a null `audio`) is dropped before the call and listed in `fugal.ignored_params` as
  `messages[].<key>`.

  **Everything sent is counted.** The prompt estimate counts the bytes of every field a
  supplier is sent: messages, tools, `tool_choice`, `response_format`, `stop` and any other
  parameter carried, not only messages and tools.

  **Images, audio, files and documents on the router (2026-12-05, owner decision).** A
  router request (`fugal/auto`, or no model) carrying content the pick cannot be shown is
  refused. It is a WHITELIST (2026-12-05): only text parts (`text`, `input_text`,
  `output_text`, `refusal`), tool calls, tool results whose own content is text, and an
  assistant's `thinking` / `redacted_thinking` history pass; anything else (image, audio,
  file, document or video parts or blocks, a part type this gateway does not know, a part
  without a type), with or without tools, inside tool results too, is refused 400
  `invalid_request_error`, `error.code: "router_needs_named_model"` (also
  `X-Fugal-Error-Code`), message "fugal/auto answers text only: name a model from GET
  /v1/models that accepts images", before the pick, before anything is reserved or called;
  nothing is billed (`tests/fixtures/web/error_router_needs_named_model.json`). Until then
  it was dropped and the text answered (so the answer was to a different question), or on
  chat with tools forwarded verbatim to the pick; neither happens now. The site's
  Playground, if it lets a user attach an image, should require a named model for it.
  Since the review of 2dae554 that refusal is for the FINAL user turn only (the buyer is
  asking about it now): such a part inside a tool result, or in an earlier turn, becomes
  "[an image was here; fugal/auto reads text only]" in what the router reads and its pick
  is sent, and is listed in `fugal.ignored_params` (`image_url in tool_result`, `image in
  history`), so a coding-agent session on `fugal/auto` that read an image earlier goes on.
  The routing query (the latest user text) never contains a placeholder.

  **Mid-conversation system messages (2026-12-05).** A `role: "system"` message after the
  first turn (Claude Code sends its reminders that way) is carried in place to a named
  model, counted like any text; `/v1/messages` used to drop it.
- **`reasoning` on a named model** (additive, 2026-11-28). A named-model request may carry
  `reasoning`: `{"effort": "none"|"minimal"|"low"|"medium"|"high"|"xhigh"|"max"}` or
  `{"enabled": true}`, the menu's spelling. An `exclude` key is accepted and ignored (it
  only says whether reasoning text is returned, and the gateway never returns it). Any
  other shape (a reasoning token budget, `enabled: false`, an unknown level) is 400, since
  no route here can do it as asked. On the router product a buyer's `reasoning`, of any
  shape, is ignored as before (the router's entry decides). OpenRouter receives it as its
  own `reasoning` object; a miner relay route translates it to the provider's own field, or
  is not used for that request when the provider does not document the value. A direct
  gateway-side supplier has no translation yet and, like every extra field outside its
  allowlist, sends the request without it.
- **Credential.** `Authorization: Bearer <token>` or `x-api-key: <token>`. A token starting
  `sk-fugal-` or `sk-fugu-` is an API key (SHA-256 lookup in Supabase `api_keys`); anything
  else is a Supabase access token. A token's verdict is cached for 60 s; an API key's for
  10 s (2026-12-02), so revoking a key, or changing its supplier list (2026-12-14; its preset
  until then) or spend limit, takes effect within about 10 s. A refusal ("invalid") is cached for 60 s. Since 2026-12-06 parallel
  requests with a credential that is not cached share one check (an agent's burst of 50 is
  one lookup, never refused `auth_busy` for it); only a real check counts against the
  address's checks running at once.
- **Zero retention is a whitelist** (2026-12-05, owner decision; history since 2026-12-14:
  with presets removed no buyer input selects the zero-retention-only routes, so they serve
  nothing; a key's supplier list is the only buyer choice). `zdr` takes only
  zero-retention routes of a maker, cloud, host, attested host or the pinned aggregator
  (and a miner whose upstream is one of those and whose relay proves logging off); never a
  reseller or a marketplace, even one called with retention off (Cheaper Inference and Engy
  serve Best price only). **Since 2026-12-05 (owner decision) the aggregator serves it on
  its zero-data-retention endpoints only**: an `openrouter:zdr:<model>` route sends
  `provider: {"zdr": true, "data_collection": "deny"}` (OpenRouter: "When zdr is set to
  true, the request will only be routed to ZDR endpoints"; "deny: use only providers which
  do not collect user data", https://openrouter.ai/docs/features/provider-routing read
  2026-12-04) on every call it makes, retries, streams, tools and `/v1/messages` included,
  and serves nothing but Zero retention. Seven models have such a route: Claude Haiku,
  Sonnet and Opus 5.5, DeepSeek V4.1 Flash 1017, GLM 5.3, Kimi K3.1 Pro, Grok 4.7 (their
  zero-retention endpoints in OpenRouter's public list all report no "safety retention").
  The GPT and Gemini models are left out (OpenRouter's set for them includes endpoints
  under the maker's safety retention, which a per-request `zdr` does not exclude), and
  Fable 5.2 (none listed). Their `zdr` price objects in `/v1/prices` are null; the seven
  show one (OpenRouter reports its cost, so it is `estimated` at the official price). A
  model whose aggregator has no such endpoint at the moment of the call fails at the
  aggregator (404) and the buyer gets 400 `no_route_for_preset`: never an answer served
  without the restriction. **What can be verified**: nothing in OpenRouter's answer says
  which endpoint served or confirms zero retention (its response and generation records
  carry no such field, read 2026-12-04), so the sentence the site can print is: "Zero
  retention rests on the supplier's own zero-retention endpoints, which we request on every
  call and cannot see inside." The site hides what the feed does not list; its words about
  Zero retention must not name a reseller or marketplace.
- **Supplier list per key** (2026-12-14, launch gate 11; replaces presets, owner-approved).
  Each API key carries an optional list of the suppliers that may serve its requests
  (Supabase `api_keys.allowed_suppliers`, a `text[]` of the ids in `/v1/prices`
  `key_suppliers[].id`; SQL: fugal-web `supabase/schema.sql`, the source of truth, copied in
  `docs/migrations/2026-12-14-key-suppliers.sql`), read with the
  key's other settings when `FUGAL_GATEWAY_KEY_SUPPLIERS=1` (needs
  `FUGAL_GATEWAY_KEY_SETTINGS=1`). NULL (the default, and what "Allow all" stores) means every
  supplier, including ones added later; a list means only those (a supplier added later is
  not allowed until ticked); an empty list is refused by the database and, if ever read,
  means none (never "every supplier"). A site session and a hotkey-signed request may use
  every supplier. Edits apply within the 10 s key cache ("Changes take effect within
  seconds").
  - **Which supplier serves.** The first supplier in the model's `suppliers` order that the
    key allows (selection's order: cheapest first); if it fails before any byte reaches the
    buyer, the next allowed supplier of the SAME model, and so on; never another model, never
    a supplier the key does not allow. The answer's `fugal.supplier` is the serving
    supplier's id and `fugal.served_by` its public name. Fewer suppliers can cost more,
    never above the official price.
  - **None can serve: `400 invalid_request_error`, `"code": "no_allowed_supplier"`** (also in
    `X-Fugal-Error-Code`), message "No supplier this key allows can serve this model.
    Nothing was called. Allow another supplier on the key, or name another model." Nothing
    is called, reserved, journalled or billed. It is given only when the list itself is the
    reason (with every circuit closed, every supplier allowed would serve and the key's list
    still would not); when the allowed suppliers exist but are failing right now, it is the
    usual 503 (retry: "every supplier you allow" is down). For `fugal/auto` the refusal comes
    BEFORE the router's pass when no pick could be served (the list leaves out the pinned
    call's supplier and no parity-approved or vetted route of an allowed supplier exists),
    and after the pick otherwise.
  - **The old headers.** `X-Fugal-Preset` and `X-Fugal-Supply` no longer choose anything. The
    value that meant "every supplier" (`X-Fugal-Preset: best`, `X-Fugal-Supply: all`) is
    accepted and has no effect (the key's list still applies); any other value, or an empty
    one, is refused **400 `invalid_request_error`, `"code": "preset_removed"`**, before any
    supplier is called: a client that asked for a narrower supply (for example `verified`)
    is never silently served wider. Both stay in `Access-Control-Allow-Headers` so a browser
    gets that answer instead of a CORS failure. `X-Fugal-Providers` is unchanged (a
    per-request narrowing that can never widen the key's list; not advertised at launch).
  - Removed with presets: `403 preset_not_allowed` (key ceilings), `400
    no_route_for_preset`, `meta.preset`, `meta.supplier_class`, `meta.supply_tier`,
    `meta.zero_retention_refuted`, `FUGAL_GATEWAY_DEFAULT_PRESET` (retired: named at start,
    never read), the key's `preset` column (no longer read; the column stays for now).
  - History, 2026-12-02 to 2026-12-14 (kept as written then): **Presets** (2026-12-02). `X-Fugal-Preset: best|direct|verified|zdr` chooses the supply
    for one request (docs/CONTRACTS.md section 3b); any other value is a 400. A page on an
    allowed origin may send it (it is in `Access-Control-Allow-Headers`, as the other two).
    `X-Fugal-Supply: direct|all` still works (`direct` or `best`); when both are sent the
    preset header wins. Without either, the API key's own preset applies (when the gateway
    reads key settings), else the gateway's default (`best`). A key set to `verified` or
    `zdr` is a ceiling: a header may name only the key's preset or `zdr`; anything else
    (including `X-Fugal-Supply`) is a 403 `permission_error` with
    `"code": "preset_not_allowed"`. Keys set to `best`, `direct` or nothing stay
    overridable. The answer's `meta.preset`
    names the preset it was served under. A preset chosen by header or by the key that no
    route of the model can meet is a 400 `invalid_request_error` with
    `"code": "no_route_for_preset"`, naming the preset; nothing is called and nothing falls
    back. When the preset's routes exist but are failing right now, it is the usual 503
    (retry), and without a header or key preset the answers are as before presets. For `fugal/auto` a preset narrows the router's
    own rule (the pinned call or a parity-approved route), so `verified` and `zdr` are
    refused for it today. Added 2026-12-03 (owner decision; approved by the lead; on only with
    `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY=1`): a router pick may also be bought from a vetted
    supplier's route for the picked model (CONTRACTS.md section 3, "Auto product"), so
    `fugal/auto` can then be served under `best` and `verified` (an attested SayGM) where such a route carries the entry's settings. The answer
    is the same shape: `final_model` is the router's entry, `p_solve` / `ranked` the router's
    own (scored on list prices), `served_by` and `supplier` the route that served it,
    `parity_record` null; the bill is that route's (CONTRACTS.md 4), never above the entry's
    menu price.
- **Key spend limit** (2026-12-02, when the gateway reads key settings). The limit is
  MONTHLY: it resets at 00:00 UTC on the 1st (`api_keys.spent_month` says which month
  `spent_micro` counts; an earlier month's counter counts as 0, a missing month as this
  month). An API key whose spend this month has reached its `spend_limit_micro` is
  refused 402 `insufficient_credit`
  with `"code": "key_limit_reached"` before anything is reserved or called. The limit is
  checked against the key as read (at most 10 s old), so requests already running, or
  started inside that window, can take the key a little past it.
- **Errors.** Always `{"error": {"message", "type"}}` (`error.json`), for every status. An
  error with a machine-readable reason also carries `error.code` and the same value in
  `X-Fugal-Error-Code` (added 2026-12-02 for `key_limit_reached`, `no_route_for_preset`
  and `preset_not_allowed`, the last two removed 2026-12-14 for `no_allowed_supplier` and
  `preset_removed`, "Supplier list per key" above; 2026-12-04: `model_not_found`, `worst_case_exceeds_balance`
  with `error.max_tokens_fit`, and every 429's code with `error.limit`, below; 2026-12-05:
  `error.suggestion` on `model_not_found`, `router_busy` on the router's 503,
  `router_needs_named_model`).
  2026-12-07: 503 `service_error`, `error.code: "at_capacity"`, `X-Fugal-Error-Code:
  at_capacity`, `Retry-After: 2`, when the gateway already serves `limits.max_in_flight`
  requests at once (every account together; a stream counts while it is open). The request
  was refused on arrival: nothing was sent, held, counted against the account or charged.
  Retry after `Retry-After` (`tests/fixtures/web/error_at_capacity.json`):
  `{"error": {"message": "the gateway is at capacity; nothing was sent or charged. Try again
  after the number of seconds in Retry-After", "type": "service_error", "code":
  "at_capacity"}}`. `GET /health` is never refused at capacity. Since release 17b the
  public view answers at most 300 times a minute from one address (429
  `rate_limit_error`, `error.code: "address_per_min"`, with `Retry-After`; the operator
  view is not limited), and its body is built on a journal reading shared by every caller
  for 1.5 s; its keys are unchanged.
  2026-12-07 (review 7 and review 8): 408 `invalid_request_error`, `error.code: "body_timeout"`,
  `X-Fugal-Error-Code: body_timeout`, when a request body pauses longer than
  `FUGAL_GATEWAY_BODY_READ_S` (15 s) without a byte arriving or takes longer than 8x that
  (120 s) in all once the gateway starts reading it (headers sent, then
  no body or a stalled one; every POST endpoint). Nothing was sent, held or charged, and
  the request's place under `limits.max_in_flight` is given back
  (`tests/fixtures/web/error_body_timeout.json`): `{"error": {"message": "the request body
  did not arrive in time; nothing was sent or charged. Send the whole body with the
  request", "type": "invalid_request_error", "code": "body_timeout"}}`. Send the body with
  the request; a client that does is never affected.
  Two more (2026-12-05), both only for an account that has never bought credit: 503
  `service_error`, `error.code: "absorbed_unreadable"`: the gateway could not read this
  account's starter allowance just now (its own journal), so the paid request was not
  sent and nothing was billed; retry in a moment. 429 `rate_limit_error`,
  `error.code: "too_many_running"`, `error.limit: 1`: something has counted toward this
  account's brake (a supplier billed the house more than twice what the account paid for an
  answer), so it runs one paid answer at a time until it buys credit; retry when the
  running one ends.

  **What the gateway keeps of a free route preview** (`POST /v1/route`, 2026-12-05,
  `selection/scores.py` `ScoreSpread`, `handlers/info.py` `route`). It keeps only a SHA-256
  hash of the question with the top pick's score, in memory, for the last 50 distinct
  questions (older ones are dropped, all are lost on restart), to check that the router's
  scores still behave as odds; the question's text is not stored, logged or journaled, and
  no model provider is called. The caller's network address is held in memory only, for the
  preview's per-minute rate limits, until newer addresses push it out or the process
  restarts; it is never logged or written to disk.
  Besides the old server's: 400 `invalid_request_error` when the model provider refused the
  request (a prompt over the context window, a tool schema it does not accept; the message
  is fixed and never quotes the provider); 402 `insufficient_credit` when a free-tier
  account asks for a named model (one the catalog marks `free_tier: true` is the
  exception), when the free allowance is taken by requests still
  running, or when the request's reservation (prompt plus `max_tokens` at the model's price;
  a request without `max_tokens`, router or named model (named since 2026-12-13; before,
  4096): the model's full budget or an even share of the credit across the answers the
  account may run at once, whichever is smaller, at least the floor (the entry's for a
  router pick; 4096 or the model's lower ceiling for a named model); CONTRACTS.md 2a) does not
  fit in the credit left after the
  account's running requests; 429
  `rate_limit_error` when the account already has its maximum of answers running, or has
  started its maximum of answers in the last minute, or the caller's address has had too
  many credentials refused in the last minute.
- **429s say which limit and when to retry** (2026-12-04, additive). Every 429 carries
  `Retry-After` (whole seconds), `X-Fugal-Error-Code` and, in the body, `error.code` (which
  limit) and `error.limit` (its value): `answers_per_min` (answers started in the last 60 s
  by the account; `Retry-After` is when the oldest of them leaves the window, so a retry
  then is accepted), `too_many_running` (answers running at once; since 2026-12-06 its message adds "An answer you cancelled may still be finishing at its supplier and counts until it does"; `Retry-After: 5`
  since 2026-12-05, it was 1: most answers take seconds, and at 1 s an SDK's two default
  retries were spent before any had finished; a request refused for it is not counted
  against `answers_per_min`; since 2026-12-06 an answer stops counting as running once it
  has been delivered, or once the buyer has gone and the supplier is no longer read, so a
  client with never more than the limit in flight is never refused it), `auth_rate_limited` (credentials refused from
  the address in the last minute; `Retry-After` is when the oldest refusal leaves the
  window), `auth_busy` (credential checks running at once from the address; 1; since 2026-12-06 only
  checks of different credentials not yet cached count: requests waiting for the same
  credential's check, or finding it cached, do not; and at most 64 requests from one address
  wait for checks at once, whatever their credentials, the rest get the same 429: behind a
  proxy that hides client addresses the whole site shares those 64),
  `address_per_min` (`/v1/route` or `/v1/prices` requests from the address in the last
  minute), `router_seconds_per_min` (`/v1/route`'s estimated router seconds per address per
  minute; since 2026-12-05 also `fugal/auto` answers' per account, below),
  `too_many_queued_picks` (2026-12-05: the account's `fugal/auto` picks waiting for the
  router; `Retry-After` is the estimated router time ahead) and `rate_limited` (the
  wallet-link routes). The OpenAI and Anthropic SDKs retry a
  429 after `Retry-After` when it is at most 60 s (checked in `openai` 3.60.0's
  `_base_client.py`; the Anthropic SDK is built from the same generator), so they back off
  correctly without changes. Both answer endpoints use the same envelope.
  `tests/fixtures/web/error_rate_limited.json`.
- **Accounts that have never bought credit** (2026-12-04, with fugal-web's one-time
  starter credit: Supabase `account_state.purchased_ever` false, so its credit is only the
  starter credit). It CAN do what any account with credit does: named models, router
  answers, every preset, its free answers first while any are left (unchanged: the free
  tier's rules). Each paid answer is reserved at its worst case before any supplier is
  called, a router answer without `max_tokens` at the full output budget the router's pick
  is sent with (up to 128000 tokens), as every account's since 2026-12-05, and the input
  at its UPPER bound (2026-12-05): one token per UTF-8 byte sent, plus 256, the image
  tokens and the model's template allowance, NOT capped at the model's prompt limit (the
  same as a buyer's since 2026-12-05), at the rates that bound would incur
  (a maker's long-context rates when it is above the threshold): served when the balance
  covers it, else 402 `worst_case_exceeds_balance` with `max_tokens_fit`. The model's prompt
  limit is checked on the estimate, as for every account (correction 2026-12-05: the bound
  was first capped at the limit, which let a dense prompt settle above its reservation; then,
  for a few hours of review, such a prompt was refused 400 whenever its bytes exceeded the
  limit). A 150,000-byte prompt on a model priced to 100,000 tokens is
  reserved at about 150,000 tokens at the long-context rates: served on a $1 starter, 402 on a
  few cents.
  An account that has never bought credit is never billed more than was held for the
  request (2026-12-05, review of a5e4f28): on every route and for named models and the
  router alike, a request's bill is capped at its reservation, so its balance never goes
  below zero whatever a supplier reports; any excess (input the gateway did not count,
  output a supplier bills above `max_tokens`) is absorbed by the house and counted for the
  operator. Once $0.05 has counted toward such an account's brake (since 2026-12-06: per
  answer, what the house pays above the bill beyond the larger of 1 micro-dollar and the
  bill itself, so a supplier up to twice the price billed, or rounding, never counts; and
  nothing for a supplier's own fault the buyer cannot cause; docs/CONTRACTS.md 2a)
  (`FUGAL_GATEWAY_UNPURCHASED_ABSORB_LIMIT_USD`), its paid requests are refused 402
  `insufficient_credit`, `error.code: "starter_allowance_used"`, with a message saying to buy
  credit; buying credit lifts it (the site can show that message as is). With reasoning on,
  a Claude model's request is reserved at least 2048 output tokens whatever its
  `max_tokens` (the aggregator bills a 1024-token thinking minimum), and since release 17b
  it is billed up to that same floor when the supplier reports that much output (from
  2026-12-15 to 17b it was billed at most its `max_tokens`). What
  this adds to a $1 starter's first request: about 125 tokens for a short question (well
  under $0.001 on any listed model), about 10,000 for a 20,000-character English prompt
  (about $0.01 on gpt-6.1-terra, $0.04 on Opus 5.5, $0.08 on gpt-6.2-astra). For any
  account, a prompt that could cross a maker's long-context threshold is reserved the same
  way (one token per byte, not capped), at the long-context rates: its input never settles
  above the reservation. Since 2026-12-05 every paid request's input is reserved at one token
  per byte, for buyers too, so nobody goes below zero from the estimate. In one sentence
  each, for the site: An account that has never bought credit is never billed more than was held for its request, so its balance never goes below zero. An account that has bought credit pays for what it used, but never for more than was held for the request: output up to its `max_tokens` (with reasoning on, at least the minimum its model's maker documents: 2,048 tokens on Claude), input up to one token per byte of the text sent plus the maker's maximum per image, a small allowance for the chat template and tools, and any hidden prompt the model was measured to add; a supplier that reports more is not passed on. Its balance can go below zero only when a supplier whose price varies bills above the price the request was held at, by at most the official price of what was held less what was held. (Until 2026-12-06: "if a supplier honestly bills more output than `max_tokens` ... its balance can go below zero by at most what that excess costs"; the launch rehearsal billed a buyer $0.768 for `max_tokens: 10`. The answer's `usage` and `fugal` token counts are the billed counts; docs/CONTRACTS.md 2a "Billed usage".) (Every bill is also capped at the official price of what it counts: `serve` refuses to start on a pricing that is not capped at the official price, `FUGAL_GATEWAY_ALLOW_UNCAPPED`.) An answer is billed for the usage its supplier reports, within these bounds. A buyer who stops an answer gets no discount. In words for the site, true whichever suppliers are switched on (since 2026-12-06): "If you stop an answer, it finishes at the supplier and you pay for it as reported, except at suppliers Fugal has checked stop billing when stopped, where it is stopped and you pay for what had been produced." (Which suppliers are checked is the operator's `FUGAL_GATEWAY_CANCEL_ON_DISCONNECT`, each after a paid check, the operator runbook (not published); none at launch. Until then a stopped answer can cost more through Fugal than going direct to a supplier that stops billing when its connection closes, so the site must not say it never does.) If the supplier reports nothing, the bill is the gateway's own bounded estimate: of what the supplier produced, for an answer read to its end, or of what had reached the gateway, for one it stopped. The same estimate bills an answer that completes without a usage report; it counts text, tool calls and reasoning at four characters a token and never an image's bytes. Only when the supplier fails part-way while the buyer is still there and reports nothing is the answer billed for what reached the buyer, estimated low: the request's text and the answer's text, each at four characters a token with runs of spaces or of one repeated character counted once, or at its words, numbers and CJK characters (two a token) if that is fewer, images not at all (docs/CONTRACTS.md section 5, reviews 3 and 4). And it
  runs at most 4 paid answers at once (2 until 2026-12-05: coding agents send parallel calls;
  the reservations, whose sum never exceeds the balance, are what bound its spend)
  (`FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED`; 429 `rate_limit_error` above, the usual "too
  many requests running" message). A reservation that does not fit is 402
  `insufficient_credit`, before any supplier call, never a shortened answer. For a request
  without `max_tokens` (a router request; a named model too since 2026-12-13) the message is
  (2026-12-13 wording): "not enough credit for this request: without max_tokens, an answer
  gets up to the model's full budget (N tokens here) or an even share of your credit across the answers you may run at
  once, never less than F tokens so an ordinary answer is not cut, and even F tokens do not
  fit in your credit left after what your running requests hold. Set max_tokens to a smaller
  value so the request fits, or add credit at https://fugalai.com/credits" (N the budget, F
  the floor; `tests/fixtures/web/error_worst_case.json`); otherwise "not enough credit for
  this request: the most it can cost (the prompt plus max_tokens at this model's price) is
  more than your credit left after what your running requests hold; lower max_tokens or add
  credit at https://fugalai.com/credits". Show it as it comes; match on the status, never
  the text.
  Added 2026-12-04 (additive): every such worst-case 402 (any account, either endpoint,
  streamed or not) also carries `error.code: "worst_case_exceeds_balance"` (and
  `X-Fugal-Error-Code`) and `error.max_tokens_fit`, the largest `max_tokens` that would fit
  in the balance right now for the same request (the router's same pick, the same
  prompt); 0 when none would (add credit). Sending that value is admitted; one more is
  not (`tests/app/test_worst_case_hint.py`; `tests/fixtures/web/error_worst_case.json`).
  The site's Playground can resend with it or offer it as the answer length. Once
  the account buys credit, the next request gets the ordinary limits (the per-minute one
  within a minute, Limits). A buyer and a hotkey account are unchanged. **Unknown counts
  as never bought** (2026-12-05; it counted as a buyer before): an account whose
  `account_state` row has no `purchased_ever` (a database before the column) or has it
  null gets these rules too. So `account_state` must return `purchased_ever` (true once the
  account has bought credit) BEFORE this gateway build is deployed, or every paying
  customer is held to them (the operator runbook, not published).
  An account with no free answer left and no credit gets 402 `insufficient_credit` (no
  `error.code`). Its message (2026-12-04) depends on the free tier: with one configured,
  "your free answers for today are used up (they reset at midnight UTC) and this account has
  no credit; add credit at https://fugalai.com/credits to keep going"; with none
  (`FUGAL_FREE_DAILY_REQS=0` or `FUGAL_FREE_DAILY_USD=0`, the launch setting), "this account
  has no credit: add credit at https://fugalai.com/credits". Match on the status and
  `error.code`, never on the text.
- **Model field in.** Four cases:
  1. `fugal/auto` means "the router picks". The pre-rename ids `openfugu/auto` and `fugu2`
     are retired (2026-12-04: no client was found sending them, and none of the site's
     code or docs names them): a 404 with `error.code: "model_not_found"` (type
     `invalid_request_error` on `/v1/chat/completions`, as OpenAI answers an unknown model;
     `not_found_error` on `/v1/messages`, as Anthropic does) whose message names
     `fugal/auto`, before anything is picked, called or billed, whatever
     `FUGAL_GATEWAY_UNKNOWN_MODEL` says.
  2. A missing or empty `model` means the same.
  3. An id that IS in the catalog is a named model: the buyer gets that model.
  4. Any other id is refused (since 2026-12-05, the owner's decision; until then the
     router answered it): 404 with `error.code: "model_not_found"` (type
     `invalid_request_error` on `/v1/chat/completions`, `not_found_error` on
     `/v1/messages`; also `X-Fugal-Error-Code`), a message naming the id (identifier
     characters only) and pointing to `GET /v1/models` and `fugal/auto`, before anything
     is picked, reserved, called or billed, streamed or not. When exactly ONE listed id is
     obviously meant, the message says "did you mean '<id>'?" and the additive field
     `error.suggestion` holds it: the id with a lab prefix added (`gpt-4o-mini` ->
     `openai/gpt-4o-mini`), a difference in case only, or an `@effort` suffix sent as part
     of the id whose base id is listed (`openai/gpt-6.1-sol@high` -> `openai/gpt-6.1-sol`;
     send the effort as `reasoning`); never when two or more match
     (`tests/fixtures/web/error_model_not_found.json`). The old behaviour remains as
     `FUGAL_GATEWAY_UNKNOWN_MODEL=auto`: the router picks, the response carries
     `X-Fugal-Model-Fallback: router` (streams included), `meta.requested_model` holds the
     id that was sent, the log line records it, and it is billed as a router answer.
  A `model` that is not a string is a 400. The site's chat sends no model and its
  Playground `fugal/auto` or an id from `GET /v1/models`: unaffected. A tool that sends
  its own built-in model names (Claude Code's `claude-*` main and background models when
  its model variables are not set) now gets this 404; the site's Claude Code recipe sets
  them.
- **`fugal.route_ms`** (2026-12-05, additive): on a router answer, how long the router's
  pick took in whole milliseconds, its wait for the router included (the stream's first
  byte comes after it). Absent on a named model.
- **Pick once per conversation** (2026-12-17, additive; on when the operator sets
  `FUGAL_GATEWAY_STICKY_PICK_S`, 3600 in the sealed release `gateway-tdx-v2026.12.17a`). A
  `fugal/auto` conversation is routed once, on its first turn; every later turn of the same
  conversation is sent to that same pick, so its prompt cache stays with one model and no
  router pass runs. The conversation is the gateway's existing key (the account, the model,
  and the buyer's `prompt_cache_key` when sent, else the system prompt, the tools and the
  first user message: a hash, held in memory only). The pick is kept for an hour after the
  conversation's last turn, for the head that made it; a new conversation, an idle one, a
  restart or a new head picks fresh. On a reused turn **`fugal.final_model`** is the first
  turn's entry, **`fugal.pick_reused`** is `true` and `fugal.route_ms` is 0; on a fresh pick
  `pick_reused` is absent. The call sent is the entry's own pinned request with this turn's
  smaller `max_tokens` and system prompt, as for any router answer.
- **Model field out** (2026-12-04). The answer's `model` is the id of the model that
  answered, on both endpoints, streamed and not, as OpenAI- and Anthropic-compatible
  clients expect: a named model's id (`anthropic/claude-sonnet-5.5`), or for a router
  answer the model of the picked entry's pinned call (`openai/gpt-6.1-sol` for the entry
  `openai/gpt-6.1-sol@high`). It is known before the first supplier call, so every chunk of
  a chat stream and the `message_start` of a messages stream carry it. `fugal.final_model`
  keeps the entry id (with its setting) and `fugal.worker_model` the supplier's own
  spelling. Until 2026-12-04 it was: chat `openfugu2/<entry id>` non-streaming and `fugu2`
  on stream chunks; messages `fugal/<entry id>`, and `fugal/auto` in `message_start` of a
  router answer.
- **Stage events.** Chat streams carry them as `fugal: {"stage": {<event>}}` on a chunk with
  an empty delta. Messages streams carry them as `ping` events with `fugal: {<event>}`.
  Two events: `route` (before any text) and `worker` (after the text, with the cost; in a
  messages stream after the text block and any tool blocks, before `message_delta`).
  A named-model request has no `route` event.
- **Final chunk.** Chat: empty delta, `finish_reason`, and `fugal: {"meta": {...}}`, then
  `data: [DONE]`. Messages: `message_delta` carries `fugal`.
- **Finish reason** (2026-11-28). The provider's, never rewritten: chat `stop`, `length`
  (the output cap was reached), `tool_calls`, `content_filter`, `error`; messages
  `end_turn`, `max_tokens`, `tool_use`, `refusal`. A turn that ended in tool calls is
  `tool_calls` / `tool_use` as before. An answer with no text (all of the cap spent on
  reasoning, a refusal, tool calls only) is still served and charged for what the provider
  reports. `error` (2026-12-15): the upstream stopped the answer part way in its own error
  (for example Google's RECITATION filter through OpenRouter); the text it had produced is
  delivered and the turn ends `error` (messages: `refusal`, Anthropic's names having no
  error reason), never `stop` / `end_turn`. When the provider reports nothing used for
  such a reply, as OpenRouter does, it is not charged.
- **`usage`** (additive, 2026-11-28; the site needs no change). Chat non-streaming answers
  carry the standard `usage`: `prompt_tokens`, `completion_tokens`, `total_tokens`,
  `prompt_tokens_details.cached_tokens` (the same counts as `fugal.input_tokens` and
  `output_tokens`). A streamed chat answer ends with a usage chunk (empty `choices`, the
  same `usage`) after the final chunk and before `[DONE]`, only when the request set
  `stream_options: {"include_usage": true}`. Messages answers carry Anthropic's fields:
  `usage.input_tokens` (without cache reads), `output_tokens`, `cache_read_input_tokens`,
  in the non-streaming body and in the closing `message_delta` (where the input is first
  known; `message_start` still reports zeros).
- **`meta`.** Keeps every key the old server sent (`cost`, `steps`, `input_tokens`,
  `output_tokens`, `worker_model`, `p_solve`, `ranked`, `final_model`, `verified`,
  `escalated`, `tool_calls` when present) and adds `request_id`, `supplier`,
  `supplier_class`, `parity_record`. `verified` and `escalated` are always false.
  **2026-12-14 (launch gate 11, presets removed): `supplier_class`, `supply_tier`, `preset`
  and `zero_retention_refuted` are no longer sent** (the notes below on them are history).
  `supplier` is the serving supplier's id, the id an API key's supplier list names;
  `served_by` its public name; `upstream_class` stays (a miner route's upstream class).
  `supplier_class` is `miner` when a subnet miner's relay served a named model (miner
  supply is off by default, and a free-tier request or a router pick is never served by a
  miner: `docs/CONTRACTS.md` sections 2a and 3).
  Added 2026-11-28 (additive; the site needs no change): `upstream_class`, for a miner
  route the class of the upstream its relay called (`maker`, `cloud`, `host`,
  `attested_host`, `aggregator`, `reseller`, `marketplace`), null otherwise; and
  `supply_tier`, the supply mode the serving route needs: `direct` ("Direct only", the
  default) or `all` ("Best price": resellers and marketplaces of other people's accounts).
  A site that wants to label resold answers reads `supply_tier == "all"`.
  Added 2026-12-02: `preset`, the supply preset the answer was served under (`best`,
  `direct`, `verified`, `zdr`; see "Presets" above).
  Added 2026-12-03 (additive): `served_by`, the public name of who served the answer, for
  a "Served by" line: the supplier's company name (`labels.COMPANY_NAMES`: "OpenRouter",
  "SayGM", "Cheaper Inference", ...), else a plain description of its class ("Reseller",
  "Marketplace"), or for a subnet miner "Independent operator (TEE)" followed by " via
  <company>" when the provider its relay called is known ("Independent operator (TEE) via
  OpenAI"). The same label the settlement detail stores (`p_supplier`, CONTRACTS.md 3b).
  Never a supplier id, route id, worker id or hotkey; `supplier` keeps the raw supplier id
  (`openrouter`, `saygm`, `miner`) as before. Present on both `/v1/chat/completions` and
  `/v1/messages`, streamed (final chunk / closing `message_delta`) and not.
  Added 2026-12-03 (additive, present only when true): `zero_retention_refuted: true`, when
  the answer was served on a zero-retention route and that supplier's own receipt said zero
  retention did not hold for it. Such an answer is not billed (`charge` 0), and the supplier
  leaves the Zero retention preset. A site should show it plainly ("this provider did not
  confirm zero retention for this answer"). Absent otherwise.
  Also added 2026-11-28: `charge`, what the buyer is billed for the answer, in dollars
  exactly as billed (the ledger bills whole micro-dollars rounded UP, so 3,330,000
  picodollars is 0.000004; 0 on the free tier), and the header `X-Fugal-Charge-USD`
  (6 places, the same figure) on non-streaming answers, exposed to the browser like
  `X-Fugal-Cost-USD`. `cost` and `X-Fugal-Cost-USD` keep their meaning, the supplier's cost:
  under the default pricing the bill is cost x 1.4 on OpenRouter routes; under the owner's
  market pricing about cost x 1.05 (equal to the cost on a miner route).
  Added 2026-12-06 (additive, launch rehearsal E13): the header `X-Fugal-Held-USD` (6
  places, exposed to the browser like `X-Fugal-Charge-USD`) on every PAID answer, streamed
  or not, on both endpoints: what the request holds from the balance while it runs (its
  reservation, whole micro-dollars: the prompt at one token per byte plus the output budget
  at the dearest route's price, never above the official price). It is in the response
  headers, so a streamed answer carries it before the first frame. On a worst-case 402
  (`worst_case_exceeds_balance`) it is what the request would have held (more than the
  balance left). Present on every answer once a reservation was made, every refusal after
  it included (the starter brake's 402 `starter_allowance_used`, 429 one at a time and 503
  `absorbed_unreadable` after admission, a `no_route` 503, a supplier outage's 503: each says
  what had been held, and given back); absent on free answers (nothing is held) and on
  refusals before the reservation (reviews 2 and 3, 2026-12-06). The site's
  Playground can show this figure instead of computing its own; the bill
  (`X-Fugal-Charge-USD`, `fugal.charge`) is what was used, usually far less.
  Also added: `route_ref`, the first 16 hex characters of the sha256 of the serving route's
  id (lets the parity tool and an operator check which route answered without exposing
  route or worker ids).
  `cost` is the supplier cost in dollars as a JSON number rounded to 6 places, for display.
  `requested_model` is present only in case 4 of "Model field in".
  Added 2026-12-04 (additive, named models only): `max_tokens_applied`, the `max_tokens`
  the model was sent when the gateway chose it or lowered it: no `max_tokens` in the
  request (since 2026-12-13 the model's whole ceiling, fitted down to the balance and never
  below `/health` `limits.default_max_tokens`, 4096; before, 4096), a value above the
  model's ceiling, or above the free tier's cap. Absent when the buyer's own value was sent, and on router answers (a
  pick is sent with its entry's budget, docs/CONTRACTS.md section 2a). An answer that
  stopped there ends with the standard length reason: chat `finish_reason: "length"`,
  messages `stop_reason: "max_tokens"`.
- **Request id.** `meta.request_id` is the id of the journal row that is settled: the
  supplier call that produced the answer (the ledger ref is `gw:<that id>`). Non-streaming
  answers also carry it as `X-Request-Id` and in the envelope id (`req_<id>`, `msg_<id>`).
  Streams carry no `X-Request-Id`: the header is sent before the supplier is called. A
  stream's chunk ids (`chatcmpl-<id>`, and the `msg_<id>` in `message_start`) are the FIRST
  attempt's id, fixed when the stream opens; they equal `meta.request_id` unless a
  fallback to another route happened before the first byte, in which case
  `meta.request_id` is the later, settled attempt.
- **`scores_are_odds`.** As the gateway decides it (see "Router scores: odds or only an
  order" below: the router's word is a ceiling, and the head must be of a kind judged on
  its odds), and only while the call is the pinned one or holds a passing parity record.
  Otherwise false. Since 2026-12-04 it is false for a protocol 5 head. `p_solve` in `meta`
  and in the `route` event is still the head's raw score for the picked entry (a number,
  unchanged in shape); when `scores_are_odds` is false it is not a chance and must not be
  shown as one.
- **Headers.** `X-Fugal-Cost-USD: <6 decimal places>` and `X-Request-Id` on non-streaming
  answers; `X-Fugal-Model-Fallback: router` on any answer to case 4 of "Model field in";
  `X-Fugal-Error-Code: <reason>` on an error answer whose cause has a machine-readable
  reason (a refused hotkey-signed request, the wallet and wallet-link routes; the values
  are in `docs/CREDITS_OPERATIONS.md`; and since 2026-12-02 `key_limit_reached` and
  `no_route_for_preset` (since 2026-12-14 `no_allowed_supplier` and `preset_removed`
  instead), which also put the code in `error.code`; since 2026-12-04 every
  429's code, above, with `Retry-After`). Apart from those two,
  the header is never sent while every credit feature is off. A hotkey-signed request passes the same
  per-address limits as any credential (a failed signature counts as a refused one) and
  the same worst-case reservation, against its wallet balance (402 when it does not fit). All four are exposed to browser
  scripts on an allowed origin (`Access-Control-Expose-Headers`).
- **Limits.** Body at most 1 MB, with at most `FUGAL_GATEWAY_BODY_READ_S` (15 s, 2026-12-07) idle between chunks and 8x that (120 s) in all once the gateway starts reading it, else 408 `body_timeout` (Errors, above). A client whose socket blocks a write for `FUGAL_GATEWAY_SEND_STALL_S` (60 s; 2026-12-07) is treated as having disconnected: the connection is closed and the answer billed as for any buyer who leaves (CONTRACTS.md section 5: a stream read to its end and billed as reported); `/v1/route` query at most 8000 characters; per-IP rate
  limit on `/v1/route` and on sign-in attempts returns 429 `rate_limit_error`. Per account:
  2 free-tier or 8 paid answers running at once (4 paid answers, 2 until 2026-12-05, for an account that has
  never bought credit). Answers started per minute, per ACCOUNT (all its keys and sessions
  together; 2026-12-04): 600 for an account that has bought credit, a hotkey account, and an
  account whose purchase the database cannot say (`FUGAL_GATEWAY_RATE_LIMIT_PAID`); 60 for
  an account that has never bought credit and pays from its starter credit or stake
  allowance (`FUGAL_GATEWAY_RATE_LIMIT_NEW`); 6 for an account only the free tier serves
  (no credit and no stake allowance left; `FUGAL_GATEWAY_RATE_LIMIT`, the old free chat's
  figure). Since 2026-12-05 an account at its limit is refused before its ledger row is
  read, under the limit last applied to it; so an account that buys credit while at its
  old limit waits at most one minute before the higher limit applies. There is no per-key rate limit: a team sharing one account shares its limits (a
  key's own monthly spend limit is the per-key control). Per address: 20 refused
  credentials a minute, 4 credential checks at once. A free-tier named-model answer (only for a model the
  catalog marks `free_tier: true`) has its `max_tokens` capped at 4096; a free router answer
  is sent with its entry's own budget.
  The caller's address is the peer, or, when the peer is a trusted proxy
  (`FUGAL_GATEWAY_TRUSTED_PROXIES`, loopback by default), the right-most `X-Forwarded-For`
  entry that is not a trusted proxy.

## Prompt caching (2026-12-05)

A long agent session (Claude Code, Cursor, an SDK loop) sends the same long prefix on every
turn and marks it for caching. Until this build Fugal flattened Anthropic-format requests to
text, so the markers were dropped, nothing was cached, and a cached workload could cost
more through Fugal than direct. Now, for NAMED models only:

**What is forwarded, where.**

| Request | Forwarded |
|---|---|
| `/v1/messages`, a Claude model | every `cache_control` marker on `system` blocks, message text and image blocks and `tool_result` blocks (the block's own marker on its last text part), `ttl` included (`"5m"`, `"1h"`), and a top-level `cache_control` (Anthropic's automatic caching). A marker on a `tool_use` block, or on a tool definition, has no place in the OpenAI shape the gateway relays and is not forwarded; a later marker still caches everything before it, tools first. |
| `/v1/chat/completions`, a Claude model | `cache_control` on content parts, as sent, the system message's parts included (a system message with marked parts is no longer joined into one string). |
| either endpoint, any other model (OpenAI, Google, DeepSeek, xAI, Moonshot, Z.ai) | these makers cache repeated prefixes by themselves; markers are removed (their APIs have no such field). A buyer's `prompt_cache_key` is replaced by a key derived from the account and that key (never the buyer's text), and sent where the supplier takes it, to keep a buyer's requests on one cache. |
| `fugal/auto` (the router) | the router's request carries no caching markers (text, byte for byte as before); a maker's own AUTOMATIC caching may still apply to it (OpenAI, DeepSeek, Gemini and others cache repeated prefixes by themselves, and the router's call sends the conversation's history), and cached tokens are then billed at no more than the official cached price (2026-12-05: a router answer is capped per token class at the catalog's official rates for the model that answered, combined with the router entry's menu price, the lower winning). |

**Which supplier kinds carry the markers.** The aggregator (OpenRouter), whose
chat-completions wire carries `cache_control` for Claude models ("Place cache_control
directly on individual content blocks", ttl "1h" for every Claude provider:
https://openrouter.ai/docs/features/prompt-caching, read 2026-12-04), and a maker called on
its own wire (Anthropic's Messages API). A reseller or marketplace route carries them only
when its suppliers entry says so (`prompt_caching.cache_control`, set from its documentation
or a recorded call): none does today (SayGM and Cheaper Inference are unverified; see the
release checks). Where a route cannot carry them it removes them and the answer is simply
not cached (`cached_*` fields 0); it is never sent anything it cannot read.

**Which route serves a marked request.** Routes whose wire carries the markers come first,
cheapest first; routes that would drop them follow, cheapest first, as fallbacks. So a
request carrying caching markers is served by a supplier that can cache, AT THAT SUPPLIER'S
PRICE, which can be above the lowest price `/v1/prices` shows for the model (`best`), and is
never above the official price (a marker means the buyer intends reuse, and the maker's own
API would charge the write too). `/v1/prices` shows the official cached and write rates
(`list.cached_in`, `list.cache_write`); it does not yet show the price of the cheapest
caching-capable route per preset (that needs the price board to run its selection a second
time with `cache_markers` set and publish the result as `cached_route` beside `best`: a
small change, not made here). Why: a
cache read costs 0.05x (Sonnet and Opus 5.5) to 0.1x (Haiku 5.5) of the input price, ten to
twenty times below any uncached discount on offer, so on a session that reuses its prefix
the caching route is far cheaper; it loses only on an answer whose output dwarfs its
cached input (Sonnet 5.5 against the cheapest uncached offer: more than about 10,300
output tokens on a 50,000-token cached prefix, about 1,900 on a 10,000-token one).

**How cached tokens are billed and capped.** The charge is still the supplier's charge
plus the fee. The cap is the OFFICIAL price of what was used: uncached input at the
model's official input rate, cache reads at its official cached rate, cache writes at its
official write rate (Anthropic: 1.25x input for 5 minutes, 2x for 1 hour; OpenAI: 1.25x),
output at its official output rate. A cache write is billed at a write rate only when it
was asked for (a model whose maker caches automatically, or a marked request: markers on
messages, system blocks or tool definitions); one a supplier reports for an unmarked Claude
request is capped as plain input. Writes a supplier reports without their lifetime count as
5-minute writes (the lower official rate), unless every marker the request sent asked for 1
hour; with markers of both lifetimes the gateway cannot tell the split, and the lower rate
is the one never above the official price of what was written. Above a maker's long-context
threshold (Haiku 5.5 above 100,000 input tokens, the gpt-6 models above 272,000, Grok 4.7 at
200,000 or more) the long-context official rates are the cap, for the whole request, as at
the maker; the reservation takes them whenever the prompt could be above the threshold (at
one token per byte). DeepSeek's cap is its off-peak price at all times (its peak hours
exclude Chinese public holidays, which its page does not list), so it is never above the
price in force. The reservation
taken before the call assumes the worst: the whole prompt written to the cache at the
longest lifetime the request asks for.

**What the answer reports.** `usage` as the official SDKs expect it: on
`/v1/chat/completions`, `prompt_tokens` is the whole prompt and
`prompt_tokens_details.cached_tokens` the part read from cache, plus
`prompt_tokens_details.cache_write_tokens` when some was written; on `/v1/messages`,
`input_tokens` is the uncached part only, beside `cache_read_input_tokens`,
`cache_creation_input_tokens` and, when some was written, `cache_creation`
(`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`), streamed (in `message_delta`)
and not. The `fugal` object gains `cached_read_tokens` and `cached_write_tokens`.

**The arithmetic** (official prices, 2026-12-04; recorded supplier price files of
2026-12-04 and 2026-11-30). A 50-turn agent session: a 50,000-token prefix written once and
read on every later turn, 2,000 new input tokens and 500 output tokens a turn.

| Claude Sonnet 5.5 | 50 turns |
|---|---|
| Direct, with caching | $0.82 |
| Direct, without caching | $5.45 |
| Through Fugal before this build (markers dropped; served by SayGM, the cheapest per token) | $2.95 |
| Through Fugal now (OpenRouter, caching, billed at most the official cached price) | $0.82 |
| SayGM, uncached, its floor + 5% (if a marked request ever falls back there) | $2.95 |
| Cheaper Inference, uncached, its zero-retention rates + 5% | $4.77 |

Opus 5.5 the same way: $1.64 direct with caching, $10.90 without, $5.89 through Fugal
before, $1.64 now. Haiku 5.5: $0.053, $0.27, $0.147 before, $0.053 now. (If SayGM's or
Cheaper Inference's wires are confirmed to carry the markers, their cached prices would be
about $0.44 and $0.72 for the Sonnet session: they then join the caching group and the
cheapest one serves.)

**Sentences the site can print** (true as of this build):

- "Prompt caching works through Fugal for Claude models: send cache_control markers as you
  would to Anthropic, on /v1/messages or /v1/chat/completions."
- "OpenAI, Gemini, DeepSeek, Grok, Kimi and GLM cache repeated prompts automatically; Fugal
  passes your prompt through unchanged."
- "Cached tokens are billed at no more than the model maker's official cached price, cache
  writes at no more than its official write price."
- "Never more than the official price for the tokens you use, cached or not." (Print it only
  while the public `/health` says `"price_cap": true`; it is true for every answer, named or
  router, unless the operator started the gateway with `FUGAL_GATEWAY_ALLOW_UNCAPPED=1`.)
- "fugal/auto (the router) sends no caching markers; when a model caches repeated prompts by
  itself, those cached tokens are billed at no more than its official cached price."
- "Caches are kept by the model's provider per prompt content: two customers who send the
  same long prefix may each see the other's cached tokens counted, never their content."
- "A request that marks a prompt for caching is served by a provider that can cache it, at
  that provider's price; this can be above the lowest price listed for the model, and never
  above the official price."

**Session stickiness.** A cache lives with one supplier (and one upstream account). Route
choice is deterministic: consecutive requests for one model under one preset go to the same
route while it stays healthy and its price does not move. The gateway sends a per-account
`prompt_cache_key` on marked requests, which OpenRouter uses to keep a buyer on one
upstream provider ("sticky routing", 60 minutes). It does not pin a buyer to a route
itself: a supplier failing, saturating or changing price moves the next turn and loses
that cache once.

## Usage detail (2026-12-05)

Per request, for the Usage page: after billing has CONFIRMED a settlement, the gateway makes
one more, separate, best-effort and non-money call,
`record_settlement_detail(p_ref text, p_user uuid, p_detail jsonb)`, behind
`FUGAL_GATEWAY_USAGE_DETAIL=1` (default off). `settle_request` is unchanged (no new
parameter), so an older web database still settles everything.

**The detail** (`p_detail`, a JSON object, built from the gateway's journal row alone, so a
replay sends the same; every figure was fixed when the request's usage became known and is
never recomputed later). Dollars are display figures (6 decimal places per million tokens),
never amounts anything is computed from:

| Key | Meaning |
|---|---|
| `v` | 1 (the shape's version) |
| `preset` | `best`, `direct`, `verified`, `zdr` on rows served 2026-12-02 to 2026-12-14; null on older rows and on every row since (presets removed, launch gate 11) |
| `cached_read_tokens`, `cached_write_tokens` | input read from / written to a prompt cache (parts of the input tokens `settle_request` already records) |
| `price_in_per_mtok_usd`, `price_out_per_mtok_usd`, `price_cached_in_per_mtok_usd`, `price_cache_write_per_mtok_usd` | what THIS CUSTOMER paid per million tokens of each class on this request: the class's official rate times the bill over the official price of the whole request (the bill spread over the classes in proportion to their official prices; each at or below its official rate; they add up to the bill). Null when the row has no official price (older rows) |
| `price_cache_write_1h_per_mtok_usd`, `official_cache_write_1h_per_mtok_usd`, `cached_write_1h_tokens` (2026-12-05) | the 1-hour write class, so the classes always add up to the bill (the per-class prices spread the bill over the tokens at the recorded official rates) |
| `long_context` | true when the maker's long-context rates applied (the `official_*` fields show its short-context rates) |
| `official_in_per_mtok_usd`, `official_out_per_mtok_usd`, `official_cached_in_per_mtok_usd`, `official_cache_write_per_mtok_usd` | the model's official rates the cap used (a class the maker does not price separately shows the input rate; a router answer shows its entry's menu price) |
| `cost_basis` | `reported` (the supplier said what it charged), `priced` (tokens times the supplier's price row), `estimated` (no usable report: priced from a row and marked) |
| `capped_at_official` | true when the bill was held to the official price (cost plus the fee would have been more) |
| `markup_bp` | the fee applied, basis points (null where no markup rule applied) |
| `route_ms` | a router answer's pick time (null for a named model) |
| `cost_usd` | what the supplier charged Fugal for this request: public to its own customer by design (the site tells customers to check the fee as charge minus cost; `fugal.cost` already shows it); nothing about the upstream account or any other customer |

**SQL for the web lane** (idempotent; no backfill: rows settled before stay without detail,
and the page shows them as it does today):

```sql
alter table public.gateway_settlements add column if not exists detail jsonb;

create or replace function public.record_settlement_detail(
  p_ref text, p_user uuid, p_detail jsonb
) returns boolean
language plpgsql security definer set search_path = public as $$
declare n integer;
begin
  if p_detail is null or jsonb_typeof(p_detail) <> 'object'
     or pg_column_size(p_detail) > 8192 then
    raise exception 'detail must be a JSON object under 8 kB' using detail = 'bad_detail';
  end if;
  update public.gateway_settlements
     set detail = p_detail
   where ref = p_ref and user_id = p_user and detail is null;   -- written at most once
  get diagnostics n = row_count;
  return n = 1;
end $$;

revoke all on function public.record_settlement_detail(text, uuid, jsonb)
  from public, anon, authenticated;
grant execute on function public.record_settlement_detail(text, uuid, jsonb) to service_role;
```

The Usage page reads `detail` through the user-scoped function it already uses for its
rows (`gateway_settlements` stays service-role only); only the user's own refs.

**Retry and ordering rules.** Sent once per confirmed settlement, by whichever confirmed it
(the request itself, or the reconciler's later replay of a settlement that was pending), in
the background with a 5 s timeout, at most 4 at once (more are dropped and counted: a slow
web database never holds what the money path needs): so the detail may arrive AFTER the Usage page first shows
the row (show the row without it, then fill it in). It is written at most once (`where
detail is null`); a second call returns false and changes nothing. A failure (timeout,
5xx) is logged and not retried; the row simply has no detail. A 404 (the function does not
exist yet: an older web database) is logged once and not asked again for 10 minutes. None of
it can change a settlement, an answer, a balance or a retry.

**Deploy order.** The SQL above first; then `FUGAL_GATEWAY_USAGE_DETAIL=1` in
`/etc/fugal-gateway.env` and a restart (the operator runbook, not published). The other way round is harmless (the
404 rule).

## Router latency and limits (2026-12-05)

`fugal/auto` runs one step a named model does not: the router reads the question (one
forward pass of a small model on the gateway's CPU) before the answering model is called.

- **Facts.** The router does one pass at a time: about 0.8 s whatever the prompt, plus
  about 10 ms per prompt token on the production box (a 4-core ARM machine, measured
  2026-12-05: 0.9 s for 7 words, 4.3 s for 280, about 21 s at the cap), and it reads at most
  2,048 tokens of the latest user message (longer text is cut there; the head was fit on
  that cut). So a pass takes **about a second for a short question**, and **about 21
  seconds for a message at the cap, more under load**. The whole product has about 60
  router seconds a minute.
- **Latency.** A `fugal/auto` answer's first byte (a stream's too: its first chunk comes
  after the pick) arrives after any wait for the router, plus the pass, plus the answering
  model's own first token. Requests wait at most 60 s for the router, then get 503
  `service_error` with `error.code: "router_busy"`, `X-Fugal-Error-Code: router_busy` and
  `Retry-After` (whole seconds: the estimated router time ahead, at most 60); retry then.
  Suggested client timeout for `fugal/auto`: at least 120 s before the first byte (60 s of
  waiting, up to 35 s of pass, the model's own start). **Named models skip all of this.**
- **Limits per account** (published in `/health` `limits`). Each pick is charged an
  estimate of its pass before it waits (0.8 s plus 10 ms per estimated token, counting two
  UTF-8 bytes as a token: high for English, about right for dense text such as Chinese,
  emoji or code), and once the pass has run the charge becomes the time it REALLY took, so
  what counts is real router seconds: an account that has bought credit may use
  `router_seconds_per_min` (24) a minute, a free-tier or never-bought account
  `router_seconds_per_min_new_account` (12), and so may each address such accounts come
  from (they are free to create). Over it: 429 `rate_limit_error`, `error.code:
  "router_seconds_per_min"`, `error.limit` the budget, `Retry-After` when the pick fits
  again. One message longer than the whole budget still runs when the account has used
  nothing in the window, and then counts for proportionally longer against the account (a
  21 s pick on a 12 s budget: about 105 s), so the average never exceeds the budget; against
  the ADDRESS it counts for one minute at most (an address is shared by an office or a
  mobile carrier's customers; IPv6 addresses count per /64). An account may have
  `queued_picks` (2; `..._new_account`, 1) picks waiting at once; more is 429
  `too_many_queued_picks`. A pick refused before it started (queue full, waiting cap, the
  caller hung up while waiting) costs nothing.
- **Why.** Two accounts at the buyers' share use at most 48 of the 60 seconds, so they
  cannot push anyone else's short question past the 60 s wait (tested in a simulation,
  `tests/app/test_router_share.py`). One account working normally with short questions
  (about 1 to 2 s each) gets 12 to 24 picks a minute. A coding agent on `fugal/auto` whose
  messages reach the cap gets fewer than one pick a minute: name a model for that.
- Messages:

```json
{"error": {"message": "rate limit exceeded: this account may use about 24 seconds of router time a minute for fugal/auto (each pick counts the time its pass really took: a short question about 1 s, a message at the router's 2,048-token limit about 21 s, more under load); retry after the number of seconds in Retry-After, or name a model from GET /v1/models, which skips the router", "type": "rate_limit_error", "code": "router_seconds_per_min", "limit": 24}}
{"error": {"message": "too many fugal/auto requests from this account are waiting for the router (at most 2 at once); retry after the number of seconds in Retry-After, or name a model from GET /v1/models, which skips the router", "type": "rate_limit_error", "code": "too_many_queued_picks", "limit": 2}}
{"error": {"message": "the router is busy; try again after the number of seconds in Retry-After", "type": "service_error", "code": "router_busy"}}
```

`tests/fixtures/web/error_router_busy.json`. Match on the status and `error.code`, never
the text. The estimate is `FUGAL_GATEWAY_ROUTER_PASS_FIXED_S` (0.8) plus
`FUGAL_GATEWAY_ROUTER_S_PER_TOKEN` (0.010) per token at `FUGAL_GATEWAY_ROUTER_BYTES_PER_TOKEN`
(2) bytes a token; it decides only whether a pick may start. The budgets are real router
seconds (each pick re-sized to its measured pass), so they stay right whatever the box
(the operator runbook, not published).

## Deliberate differences from the old server

| Old behaviour | Gateway |
|---|---|
| Whole answer fetched, then sent 5 words at a time | Real streaming: text deltas as the supplier sends them |
| Client disconnect skipped the charge | The request still settles (see CONTRACTS.md, ledger) |
| A failed ledger write was logged and ignored | The journal keeps it and the reconciler retries |
| `/v1/models` listed only the three router ids | `fugal/auto`, then the named-model products; `openfugu/auto` and `fugu2` are no longer listed or accepted (2026-12-04) |
| Process-wide spend caps | Per-account exposure: running answers capped, a paid answer's reservation held against the credit before it starts (its full worst case for every account since 2026-12-05, in whole microdollars, CONTRACTS.md 2a), free answers in flight counted against the free ceilings |
| A free-tier caller could ask for up to 32000 output tokens | A free-tier named-model answer's `max_tokens` is capped at 4096 (named models are new and need credit); a router answer is unchanged |
| A router answer without `max_tokens` was sent with the router entry's own budget (up to 128000) | Router: without `max_tokens`, an answer may use up to the model's full budget, or an even share of what your balance covers across the answers you may run at once, whichever is smaller, and never less than a floor that keeps ordinary answers whole; the answer says what was applied (`fugal.max_tokens_applied`; an answer cut there ends with `finish_reason` `length`). When even the floor (`max(4096, 4 x` the entry's measured mean output`)`) does not fit, 402 with `max_tokens_fit` (CONTRACTS.md 2a) |
| Verify and escalate stages existed in code | Gone. Route once, call once |
| `POST /v1/route` always answered `scores_are_odds: false` when the old server used the core engine, although its own `/health` said `true` | The gateway reported what the router reported (`true` for the protocol 4 head of the 2026-11-27 dry run). Since 2026-12-04 the router's word is only a ceiling: see "Router scores: odds or only an order" |

## Router scores: odds or only an order (2026-12-04)

A head gives each model a number between 0 and 1 (`p_solve`). It is a chance of a right
answer only when the head was trained and judged as one. The rule
(`fugal_gateway/selection/scores.py`): `scores_are_odds` is true only when the router says
so AND the served head is

- a research head (identity `source: "research"`, fit on graded answers), or
- a subnet head of protocol 3 or 4 (its seat was decided on the Brier score of its odds).

Everything else is false: protocol 5 (judged on its real picks, accuracy against cost;
fugal-subnet `docs/MINER_GUIDE.md`, "Prediction odds no longer decide anything"), protocol
1 or 2, a later protocol until someone checks it, and any head whose identity does not say.
fugal-core reports `true` for every menu head, v5 included (`fugal/router.py`
`scores_are_odds`), so the gateway does not pass the router's word on alone. Why it
mattered: the protocol 5 champion served from 2026-12-04 22:33 UTC scored twenty very
different questions between 0.48 and 0.50 while the preview said `scores_are_odds: true`.

**`POST /v1/route`.** Ranking, the pick (`worker`, the first row) and `est_cost_usd` are
the router's in every case; nothing here changes how picks are made, ranked or billed.

- Scores are odds (`route.json`): every field as before, plus `protocol` (additive).
- Scores are not odds (`route_ranking.json`): `scores_are_odds: false`, top-level
  `p_solve: null`, and each row is `{model, est_cost_usd, utility}` with no `p_solve`.
  `utility` (the head's score minus lambda x the entry's cost) is the value the pick
  maximizes: an order within this one response, not a chance. It stays because the
  deployed site finds the pick by the highest `utility`.
- `protocol` (added 2026-12-04, both shapes): the served head's subnet protocol, an
  integer, or null for a research head or an identity that does not say.
- `object: "fugal.route"` (2026-12-04; it was `"fugu2.route"`). The retired cascade's
  constants `cascade`, `verify_threshold` and `would_verify` are gone; see "Legacy preview
  fields" below.

```json
{"object": "fugal.route", "worker": "openai/gpt-6.1-sol@high", "p_solve": null,
 "scores_are_odds": false, "protocol": 5,
 "ranked": [{"model": "openai/gpt-6.1-sol@high", "est_cost_usd": 0.000412, "utility": 0.8727},
            {"model": "xiaomi/mimo-v2.6-flash@none", "est_cost_usd": 2.1e-05, "utility": 0.6412},
            {"model": "anthropic/claude-haiku-4.5@none", "est_cost_usd": 0.000187, "utility": 0.4105}]}
```

(The test fake's values, `tests/app/test_route_scores.py`. A site reads `scores_are_odds`
and prints no percentage, and no "odds" or "chance" wording, unless it is `true`.)

**`GET /health`.** The public `router` block is fugal-core's identity with
`scores_are_odds` replaced by the gateway's rule (its `protocol` was already there). The
operator view adds `router_scores`: `protocol`, `scores_are_odds` (the gateway's),
`router_says_odds` (fugal-core's own word), `why` (one sentence), and `recent_previews`
(`questions`: distinct preview questions held, at most 50; `spread`: max minus min of
their top pick's score, null below two). And one `problems` sentence: when the scores
are shown as odds but the top pick of at least 20 distinct recent previews scored within
0.05 ("The router's scores are shown as odds, but the top pick scored nearly the same on
every recent preview: check the head before the site prints them as chances."). It never
fires for a head whose scores are not shown as odds.

**Answers.** The `route` event's `scores_are_odds` follows the same rule through the
router pick. Since 2026-12-05 `meta.p_solve` and the `route` event's `p_solve` follow
`POST /v1/route` too: the score when the scores are odds, **null when they are not** (a
protocol 5 head); `ranked` and the pick are unchanged. Checked before the change: the
site's Playground (`public/assets/playground.js`) and `src/scripts/*` read neither (only
`route-try.ts` reads `/v1/route`'s, which was already null), so nothing breaks.

The contract texts this section once asked the contract owner for (the rule in section 3,
`RouterPick.scores_are_odds`, `Picker.ranking`'s `p_solve`, and nulling the answers'
`p_solve`) are in docs/CONTRACTS.md since 2026-12-05. The root cause is in fugal-core: its
`scores_are_odds` should stop answering true for protocol 5; the gateway's rule stays as
the ceiling either way.

### Legacy preview fields (removed 2026-12-04)

`object: "fugu2.route"`, `cascade`, `verify_threshold` and `would_verify` were constants
from the retired cascade. Removed before launch with the lead's authorisation: `object` is
now `"fugal.route"` and the three constants are gone. Readers checked on 2026-12-04: this
repo's fixtures and tests (updated); the site's `src/scripts/route-try.ts` reads none of
them (it reads `ranked`, `scores_are_odds` and, per row, `model`, `utility` / `p_solve`,
`est_cost_usd`); the site's docs do not name them; the site's test
`scripts/tests/route-try.test.mjs` and its recorded answer
`scripts/tests/fixtures/route/real-2026-12-04.json` still carry the old values (they pass
either way, since nothing reads them; the web lane refreshes them).

## Live files (added 2026-12-02, branch `site/live-feeds`)

All additive; no endpoint above changes.

### Files at `fugalai.com/live/*` (written by `fugal-gateway-live.timer`, every minute)

Static files, `Cache-Control: no-cache`, from `/srv/fugal-web/shared/live`. A failed run
keeps the last good file, so check `updated_at` (Unix seconds).

`latency.json`:

```json
{"updated_at": 1795890000, "window_h": 24, "min_n": 20,
 "models": {"openai/gpt-6-luna": {"ttft_ms_p50": 412, "tok_s_p50": 87.5, "n": 143}}}
```

Keys are the model ids of `/v1/prices`. A model is absent until it has `min_n` completed
answers in the window: show "-". `ttft_ms_p50`: median ms from the gateway calling the
provider to the first text (the gateway's own routing time is not in it). `tok_s_p50`:
median output tokens per second after the first text; may be null.

`stats.json`:

```json
{"updated_at": 1795890000, "models_available": 31, "active_suppliers": 4, "requests_7d": 1290}
```

`models_available`: models with a Direct or Best price right now (`fugal/auto` not
counted). `active_suppliers`: distinct suppliers that served an answer in the last 24 h
(a miner once per hotkey). `requests_7d`: answers served in the last 7 days. Any of them
may be null when it could not be read; show nothing rather than 0.

`status.json`:

```json
{"updated_at": 1795890000,
 "components": [{"id": "api", "label": "API", "state": "up", "checked_at": 1795890000},
                {"id": "prices", "label": "Prices", "state": "up", "checked_at": 1795890000},
                {"id": "router", "label": "Router", "state": "degraded", "checked_at": 1795890000}],
 "days": [{"date": "2026-12-02", "components": {"api": 100.0, "prices": 100.0, "router": 99.31}}]}
```

`state` is `up`, `degraded` (answered, but not fully: `/health` status other than ok, a
price feed with no priced model, an empty ranking, or rate limited) or `down`. `days` holds
up to 90 UTC days, oldest first; `uptime_pct` counts checks that were up or degraded.
Payments are not checked (no free check exists).

## Ledger index (added 2026-12-04)

`https://fugalai.com/ledger/inference/v1/index.json` (store key `inference/v1/index.json`,
written by the control process's epoch finalizer, `fugal_gateway/finalizer/job.py`):
which epochs of the inference mechanism are published, so the site's `/ledger` page can
list them.

```json
{"epochs":[{"epoch_id":"e00023839","epoch_index":23839},{"epoch_id":"e00023838","epoch_index":23838}],"mechid":1,"netuid":70,"schema":"fugal.inference.index/1"}
```

- Canonical JSON (keys sorted, no spaces). `epochs`: published (finalized) epochs only,
  newest first, each once, at most the 200 most recent. An epoch that was late (its rows
  carried into a later artifact) is never listed.
- Absent until the first epoch is published: read a missing file as "none published yet".
- Rewritten at the end of the finalizer tick in which the list changed. A failed write is
  logged and retried at the next tick; it never affects an epoch's publication.
- **Not signed and not part of any epoch's artifact.** It only says where to look; each
  epoch's five files (`inference/v1/<epoch_id>/...`, `_FINALIZED` last) remain the record,
  checked against their own signed manifest. Validators never read the index.
  (docs/CONTRACTS.md section 8, frozen, does not mention it.)

## Public tokenomics feed (added 2026-12-19, tokenomics v8 G3)

`GET /v1/tokenomics/live`: no credential, read-only, for the site's public tokenomics page.
**Counts only: no token price, no dollar figure, no market value** (owner decision,
2026-12-19). Readable cross-origin by the origins in `FUGAL_GATEWAY_CORS_ORIGINS`, exactly
like `GET /v1/prices`. `Cache-Control: public, max-age=30`. Limited per address with the
public `/health`'s limit (429 `address_per_min` beyond it; `/health` keeps its own count).

**404** (the same body an unknown path gets) when `FUGAL_GATEWAY_TOKENOMICS_FEED` is off;
when control has not written the file yet (there is no usable day record); when the file
cannot be read or is not valid; or when control wrote it **more than 15 minutes ago**
(`written_at_utc`): control is down, and stale numbers are hidden rather than shown as
live. Read 404 as "hidden". The serving process only reads the file control writes
(`docs/CREDITS_OPERATIONS.md`, "The public tokenomics feed"), at most once per 30 s: no
chain or database read per request. The answer holds exactly the fields below; any other
key in the file is dropped.

```json
{"alpha_burned_unearned_total":"12345.678901234","as_of_block":9756167,
 "as_of_utc":"2026-12-20T00:01:15Z","burned_epochs_counted":118,"burned_epochs_uncounted":2,
 "burned_epochs_unreadable":0,"burned_since_epoch":27080,"burned_through_epoch":27199,
 "buyers_pool_usage_u":null,"daily_lockers_share_alpha":"344.400000000",
 "daily_pool_alpha":"1640.000000000","day":"2026-12-20","day_is_current":true,
 "demand_fee_share":null,"netuid":70,
 "owner_hotkey":"5E4x811vM4DLkrTwMhrMX1deUp9zPt3GJLinxZneBvAMTL5U",
 "pool_tao":"265.861768852","public_alpha":"200000.000000000",
 "public_alpha_locked":"60000.000000000","public_locked_share":"0.300000000",
 "schema":"fugal.tokenomics.live/1","tao_as_of_block":9756693,
 "tao_buying_alpha_last_block":"0.000000000","tao_in_last_block":"0.000059814",
 "tao_in_per_day_projection":"0.430660800","total_alpha_staked":"226161.924106096",
 "unearned_alpha_fate":"burn","written_at_utc":"2026-12-20T01:02:03Z"}
```

(Illustrative numbers.) Every amount is a decimal string in **whole** alpha or TAO with
exactly 9 decimals, converted from rao with integer arithmetic (never a float, never rao).
The share fields are fractions from 0 to 1 in the same form, rounded down.

| Field | Type | Source |
|---|---|---|
| `as_of_block` | integer | the block of the day record the per-day figures come from (the lock allowance's midnight UTC snapshot) |
| `as_of_utc` | ISO-8601 UTC | when that block was read |
| `day` | `YYYY-MM-DD` | that day record's UTC date |
| `day_is_current` | boolean | true only when `day` is today's UTC date at `written_at_utc`. False: today has no usable record yet (before today's snapshot, or today was found not grantable) and the per-day figures are `day`'s, never to be shown as today's |
| `owner_hotkey` | SS58 | `SubnetOwnerHotkey[70]` at `as_of_block`: the hotkey lockers lock to |
| `total_alpha_staked` | whole alpha | `TotalAlphaStaked[70]` at `as_of_block` (everyone, owner included) |
| `public_alpha` | whole alpha | H_pub: that, less the stake of Fugal Labs' wallets and the subnet owner |
| `public_alpha_locked` | whole alpha | l_pub: alpha locked to the owner hotkey, less those wallets' locks |
| `public_locked_share` | fraction 0..1 | L = l_pub / H_pub |
| `daily_pool_alpha` | whole alpha | the day's miner pool: the inference epoch pool at `as_of_block` x epochs per day |
| `daily_lockers_share_alpha` | whole alpha | the most the day's lock allowances can take: pool x L x (1 - L) |
| `alpha_burned_unearned_total` | whole alpha, or null | the inference pool's alpha that miners did not earn and the validators burn, summed over the epochs counted (below). Per epoch, from its published artifact, with the validator's weight rule: D = max(pool, total earnings) in nanodollars; each earning hotkey gets max(1, 65535 x e // D) parts; burn parts = max(0, 65535 - their sum); unearned = pool alpha x burn parts // 65535. That is the burn when every earner holds a UID; an earner without one only burns more, so this is a lower bound. Computed from the artifacts, not read from the chain. **null** when `unearned_alpha_fate` is `recycle` |
| `unearned_alpha_fate` | `burn` or `recycle` | `RecycleOrBurn[70]` at `tao_as_of_block` (`Burn` today): what the chain does with the unearned share. Read now and applied to the whole range |
| `burned_since_epoch`, `burned_through_epoch` | integer or null | the first and last published epoch in the range. Epoch E enters only once epoch E + 2 has started (validators score E's ledger during E + 1). Null when there is none |
| `burned_epochs_counted` | integer | epochs in the sum |
| `burned_epochs_unreadable` | integer | published epochs in the range whose artifact could not be read now: left out of the sum, tried again next time |
| `burned_epochs_uncounted` | integer | epochs in the range with no published artifact (late, carried, dropped, in conflict). The validator burns all of such an epoch, but its pool was never read, so it is not in the sum |
| `pool_tao` | whole TAO | `SubnetTAO[70]` at `tao_as_of_block` |
| `tao_in_last_block` | whole TAO | `SubnetTaoInEmission[70]` at `tao_as_of_block`: the TAO injected into the pool on that one block, at the pool's price |
| `tao_buying_alpha_last_block` | whole TAO | `SubnetExcessTao[70]` at `tao_as_of_block`: the TAO the chain swapped for alpha on that block (0 for this subnet today; it grows as the subnet ages) |
| `tao_in_per_day_projection` | whole TAO | (`tao_in_last_block` + `tao_buying_alpha_last_block`) x 7200: a projection from **one** block, which can be lumpy, **not** TAO received |
| `tao_as_of_block` | integer | the block of the four chain reads above: the finalized head when control last wrote, usually newer than `as_of_block` |
| `buyers_pool_usage_u` | string or null | rule 2, the demand fee (`FUGAL_GATEWAY_DEMAND_FEE`): `u`, the buyers' use of the miner pool's room over the last week, a fraction 0..1 (9 decimals, rounded down): the `u` the gateway is charging with NOW. Null while it charges no demand fee (its switch off, or no current `u`) |
| `demand_fee_share` | string or null | `FUGAL_FEE_CEILING_BPS / 10000 x u`: the share of the gap between a route's cost and the official price that paying buyers pay now, a fraction 0..1/2 by default. Null with the fee off. A fraction, never a price |
| `written_at_utc` | ISO-8601 UTC | when control wrote the file (every 30 s while it runs) |
| `schema` | text | `fugal.tokenomics.live/1` |
| `netuid` | integer | 70 |
| `top_locks` | list, OPTIONAL (2026-12-21) | the largest public locks of the day record (`as_of_block`): `[{"coldkey": "<SS58>", "locked_alpha": "<whole alpha, 9 decimals>"}, ...]`, largest first, then by address; at most 50; only amounts above 0. Every coldkey whose lock points at `owner_hotkey` at that block, from the chain read alone, less Fugal Labs' own wallets and the subnet owner (exactly the wallets `public_alpha_locked` leaves out), so the amounts sum to at most `public_alpha_locked` (to exactly it when `lockers_count` is 50 or less). A wallet linked to a Fugal account and one that is not are listed alike: the feed never says which are linked. No dollar value, no allowance, no account |
| `lockers_count` | integer, OPTIONAL (2026-12-21) | how many public wallets lock above 0 that day (may exceed 50) |

| `allowance_min_locked_alpha` | whole alpha, OPTIONAL (2026-12-21) | the smallest total a user's linked wallets must have locked to `owner_hotkey` to be granted the day's allowance: the day record's minimum (`FUGAL_STAKE_MIN_ALPHA` as the grant job recorded it at `as_of_block`, so this page and the day's grant never disagree), at least 0.000000001. Counted over the user's linked wallets that are not Fugal Labs' own, at the snapshot block. Present only while the grant job is on (`FUGAL_GATEWAY_STAKE_GRANTS`). Reaching it is necessary, not a promise of a non-zero grant: a grant is the user's share of the day's pool rounded down to a micro-dollar, so a very small lock can still round to nothing |

**A wallet linked to more than one account is granted nothing** (existing rule, grant job:
`credits/stake.py` `_links_by_user`, `credits/grants.py` `DayRecord.owners`): such a coldkey
is left out of every account's total for the day, for all of the accounts it is linked to,
until it is linked to one account only. The database is meant to refuse a second link
already (`_links_by_user`'s own note), so this is the grant job's safeguard; the site should
still say it where a user links a wallet ("a wallet counts for one account only").

`top_locks` and `lockers_count` come together or not at all: absent when the day record was
made before the gateway kept every lock (the day of the release, and any older day shown
with `day_is_current` false); absent on a day whose public locks would sum to more than
`public_alpha` (`public_alpha_locked` is capped at it; the gateway leaves the two out and
logs it rather than publish figures that disagree); and absent when they fail the
gateway's own check (left out with a log line; every other field is still served). The
site shows nothing for them then, never an error.
Optional fields like these are added under the same `schema` name (`fugal.tokenomics.live/1`):
a reader drops keys it does not know, and every field it knows keeps its meaning.

The sum in `alpha_burned_unearned_total` covers only `burned_since_epoch` to
`burned_through_epoch`, less the unreadable and uncounted epochs; it is never an all-time
figure from before `burned_since_epoch`.

What a reader can and cannot derive: no alpha price and no dollar figure can be computed
from this feed alone (it holds no price, and no amount in dollars). `total_alpha_staked -
public_alpha` is the combined stake of Fugal Labs' own wallets and the subnet owner at the
snapshot, which is public chain data anyway. No key in the document contains `usd`,
`price`, `dollar` or `micro`; the gateway refuses to write one that does.
