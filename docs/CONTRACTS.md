# Contracts

Everything two packages, two processes or two repos must agree on. Code: `fugal_gateway/contracts/`.
Schemas: `fugal_gateway/schemas/`. These are frozen: several packages are built in parallel
against them, so a change goes through the lead, not into a lane's branch.

Change log: 2026-11-28 (lane `supply`, briefed by the lead): supplier classes `host` and
`marketplace`, the supply tier table, `SupplierRoute.upstream_class` (section 3a); per-class
markups (section 4); the journal's additive `upstream_class` and its compatibility rule
(section 5, no version bump); the relay upstream list's widened class
enum and `force_body` (section 7). Stored rows and snapshots written before still load.

Change log: 2026-12-02 (lane B1 of the site redesign, briefed by the lead): `Preset`, the
route properties `SupplierRoute.zdr` / `.attested`, `SelectionInput.need_attested` /
`.need_zdr`, and the API key's settings on `Principal` (`preset`, `spend_limit_micro`,
`spent_micro`) (section 3b); the API-key cache shortened to 10 s (section 2); the settle
detail (section 3b). All additive: defaults keep every older caller, stored journal row and
snapshot loading as before. These contract edits were approved by the lead on 2026-12-02,
together with the rule that a key whose preset is `verified` or `zdr` is a ceiling
(section 3b).

Change log: 2026-12-03 (lane T, approved by the lead on 2026-12-03 after the owner's
decision): a gateway-side supplier may be `attested` (section 3b): `SUPPLIER_ATTESTATIONS`,
`SupplierRoute.attested_by`, `UpstreamRequest.need_attested`. All additive: defaults keep
every older caller, row and snapshot as before; the miner and `attested_host` rules are
unchanged.

Change log: 2026-12-03, approved by the lead 2026-12-03 (the supplier lane's safeguards on
resold supply, with lane T's composition rule): section 3, a buyer-error status from a
gateway-side marketplace, reseller or host falls back once; model echo enforced (and
gated before the first byte) on marketplace and reseller routes; a reported-cost supplier
serves only once verified; every fallback stays within the request's preset; a Verified
attempt refused for want of its attested connection is skipped, not failed. Section 4,
reported costs bounded by the route's price row. Section 7's echo bullet follows section 3.

Change log: 2026-12-03, approved by the lead 2026-12-03: supplier end-of-stream receipts
(section 3 "Supplier receipts", section 4 "Cost from a receipt"): the cost from a final
receipt, the zero-retention proof, an answer whose receipt broke a promise is not billed
(policy `receipt_rejected`), a refuted zero retention takes the supplier out of `zdr` (kept
across restarts), and the buyer is told (`meta.zero_retention_refuted`). Section 3's
"Attested connection": a Verified request with no attested line left is a 503, not a 400.
Additive: a supplier entry without `receipt` behaves as before.

Change log: 2026-12-03, owner decision 2026-12-03; approved by the lead: section 3 "Auto
product" gains vetted suppliers (a router pick may be bought from a vetted gateway-side
supplier's route for the picked model, besides the pinned call and parity-approved routes),
behind `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY` (default off); section 4, such an answer is
billed like a named model on the route that served it. Off, nothing changes. NOTE: the
repository's CLAUDE.md hard rule 4 ("fugal/auto never leaves the pinned call unless a
passing, signed parity record exists") must be amended by the owner before the variable is
set in production.

Change log: 2026-12-03, approved by the lead 2026-12-03 (review of the vetted router
supply): (1) a router pick refused on a route that is not its pinned call (any class, any
refusal status) falls through while the pinned call remains: the pinned call is always the
last resort; named models keep section 3's rule. (2) One reasoning rule for a gateway-side
OpenAI-wire supplier, buyers and router picks alike: a `reasoning` setting is translated
through the supplier's `reasoning` map (its suppliers entry, the relay list's form) when it
has one, else passed through only when the entry allowlists `reasoning`, else the route is
refused for that request (declined before the call, the next route serves): never sent
without it. This changes named models too: a buyer's reasoning is now carried to Cheaper
Inference and Engy (it was dropped before), and a supplier that cannot carry it no longer
serves that request. (3) A vetted route serves a router pick only when the entry's
reasoning setting is EXPLICIT and carried; an entry with none stays on its pinned call (a
host's default may differ from what the router scored).

Change log: 2026-12-05 (lane `launch-watch`, briefed by the lead; the behaviour changes are
the owner's decisions of 2026-12-05).
(1) Section 2a: an account whose purchase is not known to be true (`purchased_ever` false,
null, or absent because the web database has no such column) is held to the never-bought
rules: each paid answer reserved at its worst case with the full output budget sent, at
most `FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED` (now 4, was 2) running; until now unknown was
treated as a buyer, so the web schema must return the column before such a gateway build is
deployed. The answer rate limits per account and their variables, checked under the
account's last applied limit before its ledger row is read, a running-cap refusal not
counted. `fugal.max_tokens_applied`. The router's time shared per account (estimated router
seconds a minute and picks waiting, `fugal/auto` only).
(2) Section 2b: a router request carrying images, audio, files or documents is refused 400
`router_needs_named_model`, replacing "nothing that was a 200 on the router product becomes
a 400" and "image and document blocks ... are still dropped".
(3) Section 3, "Auto product": an unknown model id is refused 404 `model_not_found` by
default, with `error.suggestion` when one listed id is obvious
(`FUGAL_GATEWAY_UNKNOWN_MODEL=auto` keeps the router fallback); `scores_are_odds` is the
gateway's rule (false for protocol 5), and `meta.p_solve` and the `route` event's `p_solve`
are null when the scores are not odds, as `POST /v1/route` already was.
(4) Section 3b: Zero retention is a whitelist of supplier classes
(`contracts.PRESET_CLASSES`, read only by `Selector.refusal`): no reseller or marketplace,
whatever their retention.
(5) Section 5: the journal's additive `requests.purchased_ever` column and its
compatibility rule, and the additive index `requests_settled_at`. Section 8: the ledger
index file `inference/v1/index.json` (not signed, not part of any artifact). `/health` may
carry a public `served` block (off by default).
(6) `contracts/types.py`: new `PRESET_CLASSES` and `preset_admits_class` (additive);
comments on the retired router aliases, `RouterPick.scores_are_odds` and `Picker.ranking`'s
`p_solve`. No existing type, field or default changed.
Items (1) partly, (3) `scores_are_odds`, (5) and the comments were written on this branch
earlier and left "for the contract owner"; they describe behaviour already built.
**Stored rows and snapshots written before still load**: no journal schema version, stored
field or artifact schema changes in this entry (proved by
`tests/ledger/test_compat_with_main.py`, the previous builds opening and operating this
build's journal, and `tests/ledger/test_purchased_ever.py` and
`tests/ledger/test_upstream_class.py`, a previous file gaining its columns in place).

Change log: 2026-12-05 (second entry; lane `launch-watch`, briefed by the lead with the
owner's approval for exactly these items, and the review of b7b439c).
(1) Prompt caching. Section 1 / `contracts/money.py`: `PriceRow.cache_write_pico`,
`.cache_write_1h_pico`; `Usage.cache_write_tokens`, `.cache_write_1h_tokens` (parts of
`input_tokens`); `price` charges each class at its rate (a row without cache rates prices as
before; a row's hash covers write rates only when it states them). `Product.prompt_caching`;
`UpstreamRequest.cache_control`, `.need_zdr`; `SelectionInput.cache_markers`;
`Charge.official_pico`, `.capped`, `.markup_bp`; `JournalOpen.preset`, `.route_ms`. Section
3 (order), section 4 (the cap on the official price of what was used; the reservation
covers a full write), section 5 (the additive journal columns).
(2) Zero retention through the aggregator: `SupplierRoute.zdr_request` (section 3b), the
catalog's `zdr_endpoints`, `MSG_NO_ZDR_ENDPOINT` (a 404 declines the route; none left is 400
`no_route_for_preset`). `PRESET_CLASSES` unchanged.
(3) The Usage detail (section 3b): `record_settlement_detail` behind
`FUGAL_GATEWAY_USAGE_DETAIL`; `settle_request` unchanged.
(4) Review of b7b439c: section 2a (a provisional running slot before the ledger read, A;
router time re-sized to the measured pass, a fixed cost and a byte-based estimate, B; a
per-address charge held one window at most and IPv6 per /64, C), section 3b
(`PRESET_CLASSES_BEHIND_MINER`, D; refusals that do not depend on the pick come before it,
F), section 2b (the router's content check is a whitelist, E). The public `/health` holds
only `status`, `router`, `limits`, `served` (G; docs/WEB_CONTRACT.md).
**Stored rows and snapshots written before still load**: every type change is a field with
a default; the journal stays at schema 3 with nullable additive columns created on open
(the previous builds, b7b439c included, open and operate this build's file:
`tests/ledger/test_compat_with_main.py`; an older file gains them in place:
`tests/ledger/test_cache_columns.py`); every stored price row keeps its hash.

Change log: 2026-12-05 (third entry; lane `launch-watch`, briefed by the lead after the
review of 89ca858, owner's rule: the price promise true by construction).
(1) Every answer, named or router, is capped per token class at the official price: router
picks by `billing.pricing.router_cap` (section 4); a market charge with no official price
raises. (2) `PriceRow.windows` (`RateWindow`, time-windowed official rates) and
`PriceRow.long_context` (`LongContext`), hash-covered when present; `in_force(when)` and
`for_input(n)`; the cap, the reservation and `/v1/prices` `list` use the rates in force (and
the long-context rates above a maker's threshold; the reservation whenever the prompt could
cross it). DeepSeek's list is its off-peak rate (its windows cannot be encoded exactly).
(3) `serve` refuses an uncapped pricing unless `FUGAL_GATEWAY_ALLOW_UNCAPPED=1`; the public
`/health` gains `price_cap` (boolean). (4) `money.pico_to_micro_charge(pico, cap_pico)`:
rounding never crosses the cap. (5) A supplier whose reported cache writes exceed its prompt
less reads is read as excluding them (input = prompt + writes). (6) Usage-detail calls are
bounded (4 at once, more dropped and counted). (7) `SupplierRoute.zdr_providers` (catalog
`zdr_providers`, sent as `provider.only`) and the zero-retention watch
(`FUGAL_GATEWAY_ZDR_WATCH_S`, off by default). (8) Marker handling: tool-definition markers
ask for caching; stripping touches only marker positions; unsplit writes under mixed
lifetimes count at the 5-minute rate; the usage detail's per-class prices include the
1-hour class and always add up to the bill. `/v1/prices` `list` gains `cached_in` and
`cache_write` (additive). **Stored rows and snapshots written before still load**: every
type change is an additive field with a default; no journal column is added; every stored
price row keeps its hash (a row's hash covers windows and long-context rates only when
present).

Change log: 2026-12-05 (fourth entry; review of 571799e). (1) Section 2a: a never-bought
account's reservation, and any prompt that could cross a long-context threshold, counts the
input at its upper bound (one token per byte, at most the prompt limit [corrected in the
fifth entry: not capped]); `max_tokens_fit` follows. (2) Usage-detail calls go through a bounded queue (1,000) served by 4 workers; only
a full queue drops (counted); shutdown drains it for at most 2 s. (3) Zero retention FAILS
CLOSED: the aggregator's zero-retention routes serve only while the zero-retention watch
holds a good reading newer than `FUGAL_GATEWAY_ZDR_MAX_AGE_S` (default three
`FUGAL_GATEWAY_ZDR_WATCH_S` intervals); the reader judges only a whole, well-formed listing.
(4) Each call's `provider.only` is the allow-listed providers all of whose endpoints keep
nothing and charge at or below the official price in force; a route with none is out of
service. (5) Cache reads a supplier excludes from its prompt count are added to it, as
writes were. No stored row, snapshot or price-row hash changes.

Change log: 2026-12-05 (fifth entry; review of 92660d3). (1) CORRECTION to the fourth
entry's (1): the upper bound is NOT capped at the model's prompt limit (addressed in this entry); a never-bought account whose upper bound
is above the limit is refused 400 before any supplier call [corrected in the sixth entry:
reserved, not refused]. Section 2a. (2) Zero retention
at call time: a zero-retention route is checked against the CURRENT reading before the call
and before each retry, and declined (`MSG_NO_ZDR_ENDPOINT`) when the reading no longer keeps
it; `provider.only` is always that reading's list, never the catalog's and never empty.
Section 3b. (3) The zero-retention reader judges only the entries for our zero-retention
upstream models; a malformed entry among those still fails the reading. (4) A usage-detail
worker that ends is restarted with the next detail. (5) `FUGAL_GATEWAY_PROMPT_TOKENS` pins a
supplier's prompt-count convention (cache reads and writes counted in it or not); unset, it
is detected as before. All additive; no stored row, snapshot or hash changes.

Change log: 2026-12-05 (sixth entry; review of ce72337). (1) Section 2b: a NAMED model's
request may carry only text parts, image parts (each counted at the model's maximum), tool
calls and tool results (text or images inside them, counted the same way) and thinking
history; any other part or block (file, document, audio, video, an unknown type, a part
without a type), anywhere, is refused 400 `invalid_request_error`, code
`unsupported_content`, naming the types, before any reservation or call, on both endpoints
and every route (a file part reached the aggregator unbounded). The Anthropic endpoint's
document blocks follow the same rule and code (their old message is gone). Images in a tool
result's own content are now counted (`carry.media_counts` reads every depth). (2) Catalog
products gain `tools_allowance_tokens` (additive): the maker's hidden tool-use prompt, added
to the input allowance whenever tools are present. (3) Where a pinned prompt count reads an
answer differently from detection, the usage frame carries both readings
(`Delta.usage_detected`, `StreamResult.usage_detected`, additive) and the official-price cap
is the smaller of the two readings' (`compute_charge(cap_usage=...)`): a pin can never raise
a bill. (4) A zero-retention reading that goes stale between the check before the call and
building the body declines the call (`DeclinedNow`), never a 503. (5) CORRECTION to the
fifth entry's (1): a never-bought account is no longer refused 400 when its upper bound is
above the prompt limit; it is reserved at that bound (not capped), at the rates it would
incur, and served or refused 402 as any reservation. Stored rows and snapshots load as
before.

Change log: 2026-12-05 (seventh entry; review of a5e4f28). (1) Section 2a, by
construction: an account that has never bought credit is billed at most its request's
reservation, on every route class and both products; the excess is the house's, recorded
(`over_reservation_pico` on the request log line; `/health` `budget.anomalies`
`bill_over_reservation` and its `_pico` total). The two residuals documented before for such
accounts (a supplier reporting more input than the bytes sent, or more output than
`max_tokens`) no longer reach the customer. Purchasers unchanged. (2) The prompt estimate
counts the JSON bytes of every field the supplier is sent (`answer.SENT_COUNTED`: messages,
tools, `tool_choice` and every key of `extra`: `response_format`, `stop`, any allow-listed
field); each `UpstreamRequest` field must be classified (a test fails otherwise). (3)
Section 2b: tools must be client functions (`type: "function"` with a function object and at
most `cache_control`; on `/v1/messages`, Anthropic's client tool shape); anything else is 400
`unsupported_tool`. (4) Section 2b: a chat message keeps role, content, name, tool_calls,
tool_call_id, function_call, refusal, reasoning, reasoning_content, reasoning_details and
cache_control; `audio`, `file_ids`, `files` or `attachments` when set, and an unknown role,
are 400 `unsupported_message_field`; any other key is dropped and listed in
`fugal.ignored_params` as `messages[].<key>` (named answers now carry `ignored_params` too).
(5) Catalog loader: every named model states `tools_allowance_tokens` (0 allowed); a product
with `max_input_tokens` must carry `retail.long_context` starting at or below it. (6) On
`/v1/messages` an image block inside a `tool_result` is refused 400 `unsupported_content`
("image in tool_result"): the suppliers' OpenAI-shaped wire carries text only in a tool
message, and it was dropped silently. All additive; stored rows and snapshots load as
before.

Change log: 2026-12-05 (eighth entry; review of ba2fb42). (1) Claude Code sessions keep
working: on `/v1/messages` images inside a `tool_result` are carried (moved to a user message
right after the tool messages, counted); inside any tool result, and in any turn but the
final user turn, a part a named model is not sent becomes a text placeholder listed in
`fugal.ignored_params` (CORRECTION of the seventh entry's (6): no longer a 400); in the final
user turn it is still 400 `unsupported_content`. (2) Tools: a function tool's unknown
top-level field is stripped and listed; a server tool beside client tools is dropped and
listed (Claude Code sends its advisor tool among its normal tools); a request whose only
tools are server tools is still 400 `unsupported_tool`. (3) Section 2a: reservations are
whole microdollars. (4) Section 2a: the per-account brake on what the house absorbs for a
never-bought account (journal table `absorbed`, additive), the operator `/health` window
line, and the reasoning output floor in the reservation. (5) Section 2a: every account is
admitted on the full worst case (the statistical bound no longer admits). (6) DEPLOY: one
serving process per account. Stored rows and snapshots load as before.

Change log: 2026-12-05 (ninth entry; review of 2dae554). (1) Section 2a: a router request
without `max_tokens` is fitted to the balance (sent and held at the largest budget that fits,
at least the entry's floor; `max_tokens_applied` in the answer) instead of refused; the
remaining 402's message names the floor. (2) Section 2b: on the router, a non-text part in
a tool result or an earlier turn becomes a placeholder in what the router reads and sends
(listed in `fugal.ignored_params`); only the final user turn's own non-text parts are still
400 `router_needs_named_model`. The routing query and the golden router bytes are
unchanged. (3) A mid-conversation `role: "system"` message is carried in place to a named
model (`/v1/messages` dropped it; chat hoisted it into the leading prompt). Additive
behaviour only; stored rows and snapshots load as before.

Change log: 2026-12-05 (tenth entry; review of 394b210). Section 2a: the budget a router
request without `max_tokens` gets is `min(entry budget, max(floor, share))`, an even share of
what the free room leaves after its input across the answers the account may still start
(`answer.router_share_budget`), not the largest budget that fits (one such request could
hold the whole balance and refuse the account's parallel calls).

Change log: 2026-12-05 (eleventh entry; review of b6625cb). (1) Section 2a: every paid
request's input is reserved at one token per byte (it was the never-bought rule and the
long-context one); the prompt-limit check keeps the estimate. Now true: "An account that has never bought credit is never billed more than was held for its request, so its balance never goes below zero." and
"An account that has bought credit pays for what it used: if a supplier honestly bills more output than `max_tokens` (reasoning in a model family that publishes no floor) or more input than one token per byte of the text sent plus the maker's maximum per image, its balance can go below zero by at most what that excess costs." (2) A lone router request without `max_tokens` whose full entry budget fits
gets it; the share applies only when it does not fit or other paid requests are running.
(3) The never-bought brake: once the house has absorbed anything for such an account, it
runs one paid request at a time (429 above); an unreadable absorbed total is 503
`absorbed_unreadable` (retryable), never zero.

Change log: 2026-12-05 (twelfth entry; final review of 8834e32). (1) The never-bought brake
also applies to a free request that admission turns into a paid one: the absorbed total is
read before admission and checked straight after it (402 `starter_allowance_used`, 429 for
one-at-a-time, 503 `absorbed_unreadable`), nothing sent to a supplier. (2) The purchaser
sentence, as the site prints it: "An account that has bought credit pays for what it used: if a supplier honestly bills more output than `max_tokens` (reasoning in a model family that publishes no floor) or more input than one token per byte of the text sent plus the maker's maximum per image, its balance can go below zero by at most what that excess costs." (What that excess costs is at most its official price: `serve` refuses to start on a pricing that is not capped at the official price, `FUGAL_GATEWAY_ALLOW_UNCAPPED`, so no cost-plus margin can add to it.) (3) What a free route preview
keeps (WEB_CONTRACT "What the gateway keeps of a free route preview").

Change log: 2026-12-06 (lane `launch-watch`, briefed by the lead after the launch
rehearsal; owner's decisions of 2026-12-06). (1) Section 2a: a running slot is given back
when the answer or error is delivered (or the buyer has gone and the supplier is no longer
read), not when the accounts are written; the reservation is still held until then
(`Hold.finish`, additive). (2) Section 2, authenticate: one lookup per credential at a time,
shared by every request waiting for it; only a real lookup takes the per-address check slot
(`auth.Authenticator.resolve_principal(..., lookup_slot=)`, additive). The verdict cache's
lifetimes are unchanged (a revoked key stops within 10 s, plus one lookup's duration). (3)
Section 2a, the never-bought brake counts everything the house absorbs on a request (the
larger of the supplier's cost and the computed bill, less what the account is billed), not
only a bill above the reservation; its bound reads the same with that amount as "one
request's excess" (the operator runbook, not published). (4) Section 2a "Billed usage" and section 5: on every
route class, a paid request's BILLED output is at most the `max_tokens` sent plus the
model's documented allowance (the reasoning floor, `answer.REASONING_OUTPUT_FLOOR`:
Anthropic 2048 with reasoning on; none otherwise), and its billed input at most what its
reservation held (`Plan.reserved_input_tokens`); usage a supplier reports beyond that is the
house's (its cost is kept and owed), counted (`supplier_usage_over_bound`, a `/health`
problem from the third; marketplace and reseller routes keep `resold_usage_over_bound` and
their tighter bounds), and for a never-bought account counted by its brake (3). This
REPLACES the purchaser residual of the eleventh and twelfth 2026-12-05 entries ("if a
supplier honestly bills more output than `max_tokens` ... or more input than one token per
byte ..."): the new purchaser sentence is in section 2a. The answer's token counts are the
billed ones. (5) The answer's header `X-Fugal-Held-USD` (docs/WEB_CONTRACT.md): the
request's reservation on every paid answer, and on a worst-case 402 what it would have held
(additive). (6) Catalog `official_rows` (additive; catalog `production-2026-12-06b` after
review 2): the official row of a router-menu model that is not a named product, read only by
`Gateway.router_cap` (section 4: the cap and the reservation of a router answer), never
listed or sold by name; a row's `retail` must state a cached-input rate; a row may instead
(or also) carry the model's measured `input_allowance_tokens`, added to a router pick's input
bound, upper bound and hold exactly as a named product's (gpt-6.2-sol-pro: 2048, the menu
sweep of 2026-11-29). Five menu models have a retail row; eleven are listed with the reason
in `official_exceptions` (capped at menu rates, cache reads at 0; Gemini 3.8 Flash and Qwen4
Max because only OpenRouter promotion prices are recorded); the operator `/health` lists a
model on the LIVE menu with neither (`info.menu_coverage_problems`), and
`tests/catalog/test_menu_official_rows.py` checks the recorded epoch-26640 menu. No stored row, snapshot or hash changes.

Change log: 2026-12-06 (second entry; review 2 of 8d3004d..77880b1, the lead's decisions).
(1) Section 2a "Billed usage": the output bound is the larger of `max_tokens` and the
reasoning floor, exactly what the reservation held (it was `max_tokens` plus the floor); a
request admission turned from free into paid is bounded at the full hold; a router-menu
model's measured preamble (`official_rows[].input_allowance_tokens`, additive) is held and
billed like a named product's. The purchaser sentence is now exactly true (a property test:
a fixed-price supplier never bills a purchaser above its reservation). (2) Section 2a, the
never-bought brake: per attempt it counts `absorbed - max(1 micro-dollar, r x billed)`, r =
1, and nothing on a supplier fault the buyer cannot cause (`Run.brake_counts`); /health
keeps the full amounts; the new worst case per account is stated there. (3) Section 5, a
broken answer is billed for what was delivered, estimated in the buyer's favour (text at 4
bytes a token, delivered characters at 4 a token, images 0). (4) Catalog `production-2026-12-
06b`: `official_exceptions` (additive), the two promotion-price rows moved there, and the
operator `/health` names a LIVE menu model with neither a row nor an exception. (5) At most
64 requests per address wait for one credential's lookup (`ExposureLimits.
unauth_max_waiting_per_ip`), the rest 429 `auth_busy`; `X-Fugal-Held-USD` is on every answer
once a reservation was made. No stored row, snapshot or hash changes.

Change log: 2026-12-06 (third entry; review 3 of 32e6f1b). (1) Section 5 and `stream.
relay`: a disconnect after the upstream finished no longer drops the relay's end marker (a
run hung for ever, holding its slot and reservation); the grace from a buyer gone before the
read is an absolute deadline; `Run._call` has a watchdog (attempt cap + grace + 15 s:
abandoned, slot and reservation given back, `run_watchdog` an operator problem). (2)
Section 5: every answer billed without the supplier's usage is billed on the delivered
estimate, `billing.estimate.tokens_low` (characters with runs collapsed over 4, or words,
digit groups and CJK at two a token, the smaller), never the relay's estimate; the house's
COST keeps the relay's estimate (bounded); a stream the supplier broke never counts toward
the brake. (3) A single supplier cost over 10 times what its request held is an operator
`/health` problem at once (`supplier_cost_absurd`). (4) Section 4: a router answer's
official price stated (the lower of the catalog's row and the router's listed price; for an
exception model, the listed price). (5) WEB_CONTRACT: the waiter cap is per address across
all credentials; `X-Fugal-Held-USD` on every refusal after a reservation; the purchaser
sentence names the template and tool allowance. No stored row, snapshot or hash changes.

Change log: 2026-12-06 (fourth entry; review 4 of 6e3daa5, the owner's rules). Section 5:
a buyer who leaves is read to the END of the answer (the attempt's cap, not the 10 s grace)
and billed the supplier's real usage, or, if none comes, the bounded cost estimate (never the
low delivered estimate); a stream that completes without usage is billed on that estimate
and is an operator problem (`completed_without_usage`); the low estimate stays only for a
supplier that failed while the buyer was there, and counts a completed stream's tool calls.
Section 4: above a catalog row's long-context threshold the router cap is the maker's
long-context rate. No stored row, snapshot or hash changes.

Change log: 2026-12-06 (fifth entry; review 5 of c7a385c, the owner's rules). Section 5:
no token estimate counts image or file data (the relay's estimate counts the messages'
text); cancel on disconnect for a supplier whose adapter declares it can be cancelled with
its usage read after the fact (`CancelCapability`, `usage_after_cancel`) and that the
operator switched on (`FUGAL_GATEWAY_CANCEL_ON_DISCONNECT`, `_CANCEL_USAGE_WINDOW_S`):
closed at once, slot freed at once, settled on the supplier's usage or the bounded estimate
of what was received; no production adapter declares it yet. The `too_many_running` message
says a cancelled answer may still be finishing. No stored row, snapshot or hash changes.

Change log: 2026-12-06 (sixth entry; review 6 of da68d08). Section 5, cancel on disconnect
(still switched on for no supplier): a looked-up record the adapter cannot price is no usage
(the bounded estimate of what was received, at once; before, the run waited for its
watchdog with the reservation held and billed nobody); `FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S`
is refused outside 1 to 10 s; an id in `FUGAL_GATEWAY_CANCEL_ON_DISCONNECT` that cancels
nothing is an operator problem. WEB_CONTRACT's sentence for the site on a stopped answer is
the timeless form ("If you stop an answer, it finishes at the supplier and you pay for it as
reported, except at suppliers Fugal has checked stop billing when stopped, where it is
stopped and you pay for what had been produced"), and no longer says a stopped answer costs
no more than going direct (untrue while a supplier that stops billing on close is not
switched on). No stored row, snapshot or hash changes.

Change log: 2026-12-06 (seventh entry; owner-approved public feed field, additive).
`GET /v1/prices` gains, per named model and only where the catalog records it,
`context_tokens` (the catalog's `max_input_tokens`) and `long_context_above_tokens` (the list
row's `long_context.above_input_tokens`); WEB_CONTRACT "GET /v1/prices" defines them. No
catalog, stored row, snapshot or hash changes.

Change log: 2026-12-06 (eighth entry; owner-approved public feed field, additive).
`GET /v1/prices` gains, per model, `uptime` (`fugal_gateway/uptime.py`, defined in
WEB_CONTRACT "GET /v1/prices"): answered over requests that reached a supplier in the last 7
days, only at 100 counted requests or more, off unless `FUGAL_GATEWAY_UPTIME_S` is set. The
journal gains the additive table `request_outcomes` (request id, time, model, answered;
kept 8 days; written once when a request that reached a supplier ends, never for a refusal
or a buyer's disconnect; older code ignores it). No stored row, snapshot or hash changes.

Change log: 2026-12-15, seventh entry (owner-approved fix, the owner 2026-12-15, including this
contract change: the public price list undersold SayGM; additive fields, no stored row,
snapshot, hash, selection or billing change). (1) `GET /v1/prices` (docs/WEB_CONTRACT.md):
per model and per `suppliers` entry, `price` is now the TYPICAL charge (before: for SayGM, its
highest current offer, near the official price, while bills were about half of it); beside
it, always present, `price_max` (the most at current offers: SayGM's highest offer under the
billing code; the official price for any other route whose cost is reported after the call;
the posted price for a route billed from its own row), `price_basis` (`measured` | `estimate`
| `list` | `exact`) and `price_measured` (`{requests, window_s, as_of}` with `measured`, else
null). Invariant: `price` <= `price_max` <= `list` on every rate, checked over the
production catalogue (tests/test_typical.py, tests/deploy/test_price_list_cap.py). The bill
cap (section 4) is unchanged and remains the only guarantee. (2) `fugal_gateway/typical.py`
(`TypicalPrices`, serve; off unless `FUGAL_GATEWAY_TYPICAL_S`, with `_WINDOW_S` 7 days,
`_MIN_REQUESTS` 20, `_MIN_ACCOUNTS` 3): per (model, supplier) the account-weighted median of
`bill_pico / official_pico` (older rows without `official_pico`: the recorded list row times
the usage, when no cache writes) over settled, paid, fully collected, market-priced rows of
accounts that bought credit, read-only from the journal like `measured.py`; a share above 1
is not counted and is a `/health` problem. `board.build_board` gains `typical_for`;
`RouteLine` gains `typical_*_pico`, `price_basis`, `price_measured`, and `shown_*_pico` now
holds the max (the official price for a reported-cost route without a shown row). (3) The
sealed compose sets `FUGAL_GATEWAY_TYPICAL_S: "600"` (next release).

Change log: 2026-12-17 (release 17b, owner-approved security fixes). (1) Supersedes the
2026-12-15 sixth entry's lead decision on reasoning floors: on direct and aggregator routes a
paid request with reasoning on is billed for output up to `max(max_tokens, floor)` (the
family's documented reasoning floor, Anthropic 2048), exactly what its reservation already
held (section 2a, "Billed usage", which says so); output past the floor is billed at the floor
and flagged as before. Resold (marketplace and reseller) routes keep the `max_tokens` bound.
(2) Free tier: `FUGAL_GATEWAY_FREE_MAX_TOKENS` now caps a free router pick's budget too (the
pinned call with a smaller `max_tokens`, `same_call_apart_from_cap`), and a free request is
counted at the budget it is sent, never at the statistical bound. (3) Public `GET /health`:
one journal reading shared for 1.5 s and 300 a minute per address (429 `address_per_min`);
keys unchanged; the operator view is unchanged. No stored row, snapshot or hash changes.

Change log: 2026-12-29 (owner decision and owner-approved contract edit, the owner 2026-12-29:
router picks to vetted miner routes). Section 3: with `FUGAL_GATEWAY_ROUTER_MINER_SUPPLY`
and the vetted switch on, a miner route may serve a router pick without a parity record when
priced at or under the pick's bill cap and its relay carries the pick's settings but its
OpenRouter routing, which is not sent ("Vetted miners"). Under relay image 3 no production
pick qualifies: every menu entry sets a reasoning effort and image 3's SayGM and Venice
entries document no reasoning field. No stored row, snapshot or schema changes.

Change log: 2026-12-29 (owner decision and owner-approved contract edit, the owner 2026-12-29:
the router-pick loss fix). Sections 3 and 4: (1) a router pick's bill cap
(`billing.pricing.router_cap`) is the catalog's official row for the picked model when it has
one, else the entry's menu price (since 2026-12-05 it was the lower of the two per class,
which billed GLM 5.3 Flash and DeepSeek V4 Flash picks below what their pinned OpenRouter
hosts charged). (2) The pinned call keeps its own provider order and fallback rule and also
sends that cap, at its base tier, as `provider.max_price` (same switch as plain routes,
`FUGAL_GATEWAY_OPENROUTER_MAX_PRICE`); OpenRouter then skips a pinned host dearer than the
cap, and its 404 (none at or under it) declines the pinned call: nothing billed, 503 to the
buyer when no route is left. The market bill is still cost plus the markup under the cap,
so a buyer of an entry whose menu price is below the official row may pay more than the
menu price (never more than the official row, never more than cost plus 5%). The router
still scores on its menu prices. No stored row, snapshot or schema changes.

Change log: 2026-12-29 (owner decision and owner-approved contract edit, the owner 2026-12-29:
a standing bonus on miner pay). Sections 4 and 8: a second setting,
`FUGAL_GATEWAY_MINER_STANDING_BONUS` (`<bp>:<first epoch>`, no end, at most 2000 bp; off by
default), pays the same qualifying requests the promo bonus does, from its first epoch on, in
every epoch the promo run does not cover; in a promo epoch the promo's bp is paid instead
(never both). Same rounding, same pool bound, same receipts rule; no schema, stored row or
file layout changes, and with the setting empty every artifact byte is what it was.
Validators need no change. Production: `1100:27475` after the promo run `1000:27195:27474`.

Change log: 2026-12-23 (owner decision and owner-approved contract edit, the owner 2026-12-23:
a promo bonus on miner pay). Sections 4 and 8: for a stated run of epochs
(`FUGAL_GATEWAY_MINER_PROMO_BONUS`, `<bp>:<first epoch>:<last epoch>`; off by default) the
epoch artifact pays a qualifying request its effective earning plus `bonus_bp` of it. The
bonus is alpha from the epoch's miner pool; no buyer pays it, so on those requests the
artifact pays the miner more than was collected. No schema, stored row, journal rule,
snapshot or file layout changes: the bonus is inside `earnings_ndollars`, and with the
setting empty every artifact byte is what it was. Validators need no change (they read the
earnings the artifact states).

Change log: 2026-12-20 (owner-approved 2026-12-20, tokenomics v8 follow-up). (1) A miner
relay strips every prompt-cache marker on every request, a router pick's included (before,
only a named model's), so a miner's provider is never asked for a cache write. (2) Section
4, the miner row: for a product whose `prompt_caching` is not `automatic`, "retail less
discount" carries no cache-write rate, so a cache write is priced at the miner's discounted
input rate (`registry.offers.miner_price`); the catalog refuses, on such a product, a write
rate below the input rate. No offer schema, stored row, snapshot version or ledger change.

Change log: 2026-12-15, sixth entry (lead, 15e blocker: Venice's E2EE models ignore
`max_tokens`). On an `e2ee-*` route the gateway enforces the buyer's `max_tokens` itself
(`suppliers/output_cap.py`): decrypted output (answer and reasoning) is counted with the
low token estimate (`billing.estimate.tokens_low`), the answer is cut where it reaches
`max_tokens` and ends with finish reason `length` (messages: `max_tokens`), and the stream
is read to its end so the supplier's usage is our recorded cost. Every paid request on every
route is billed at most the `max_tokens` sent (`Run._bound_billed_usage`,
`Run._bound_miner_usage`). The supplier's reported cost is still our cost, and any difference from the bill is recorded on the request line (`usage_capped`); only output past the
floor plus its tolerance is the supplier's anomaly. No stored row, snapshot or hash changes.

Change log: 2026-12-15, fourth entry (owner decisions 2026-12-15, lead-approved contract
changes for release 15e: zero retention for closed models at or below the official price,
OPT-IN, not forced; additive, no stored row, snapshot or hash changes). (1)
`contracts.types.OPT_IN_ZDR_SUPPLIER_ID = "openrouter-zdr"`: a second built-in connection to
OpenRouter (same account and key as the pinned one; `cli.build_suppliers` builds it when the
catalog lists routes for it). The catalog loader requires every route of it to carry
`zdr_endpoints` and a non-empty `zdr_providers`, so every call sends `provider.zdr` and
`provider.only`; the zero-retention watch (`FUGAL_GATEWAY_ZDR_WATCH_S`) judges both
OpenRouter connections on one reading per interval, and a stale reading takes only these
routes out. (2) Selection (section 3): its routes serve ordinary selections (the pinned
aggregator's own zero-retention copies still serve only an internal `need_zdr` selection), so
a key whose supplier list (`Principal.allowed_suppliers`) allows only `openrouter-zdr` is
served only on it, and on nothing (503) when it is out. `tie_key` gains a middle element: at
an equal order amount and class the opt-in supplier goes behind every other route, so a key
that allows every supplier keeps the order it had (cheapest first). (3) `GET /v1/prices`
(docs/WEB_CONTRACT.md): each `suppliers` and `key_suppliers` entry gains `zero_retention` (keeps
nothing and of a whitelisted class); each model row gains `zero_retention` (zero retention
available: some listed supplier has it; `false` for `fugal/auto`); top level gains
`zero_retention.closed_models_available` (Anthropic, OpenAI, Google and xAI closed models).
(4) `labels`: `openrouter-zdr` is "OpenRouter (zero retention)". (5)
`tools/probe_new_routes.py` builds both OpenRouter connections. (6) Sealed gateway:
`contracts.types.CONNECTION_ACCOUNT` / `supplier_account` map `openrouter-zdr` to the
`openrouter` account; the baked supplier list (`baked_suppliers.json`, unchanged) and the
egress rule name accounts, so its routes pass `baked.check_catalog` on OpenRouter's entry and
its client is held to OpenRouter's hosts. Catalogue
`production-2026-12-15c` (`tools/catalog_2026_12_15_zdr.py`, from 15b) adds the routes
(docs/SUPPLIERS.md "Zero retention for closed models").

Change log: 2026-12-15, third entry (owner decisions 2026-12-15, lead-approved contract
changes for release 15e: E2EE products and subsidized routes; additive except the redefined
`e2ee.open_models`). (1) `contracts.types`: `Product.e2ee` (served only end-to-end encrypted;
catalog `e2ee`) and `SupplierRoute.subsidized` (its price row may be above retail; only a
priced, non-miner route; catalog `subsidized` with `subsidy_note`). (2) Catalog loader: a
route above its product's retail row is still refused, EXCEPT one flagged `subsidized` with a
`subsidy_note`, priced, and actually above retail on some rate; an `e2ee` product has at least
one route, only Venice `e2ee-*` routes, no `tools` capability and no `free_tier`. (3) Billing:
on a subsidized route the bill is still capped at the official price (market policy); the
house pays cost minus charge (the subsidy), bounded per UTC day by
`FUGAL_GATEWAY_SUBSIDY_DAILY_USD` (serve; default 0 = never offered; `billing.subsidy`): each
request first reserves its worst case against what is left, selection stops offering
subsidized routes once spend plus reservations reach the allowance, and the subsidy never
counts toward a never-bought account's brake or as a `below_cost` anomaly (it is the request
line's `subsidy_pico`). The journal gains the additive table `subsidies` (attempt id, route id,
time, picodollars; older code ignores it). (4) Errors: `400 tools_not_supported` (tools, or on
an E2EE product earlier tool calls, sent to a model without the `tools` capability; was `503
no_route`), `400 unsupported_content` for non-text content to an E2EE product, `503
product_paused` with `Retry-After` (the day's subsidy allowance is used up). (5) `GET
/v1/prices` (docs/WEB_CONTRACT.md): per model `e2ee`, `sealed`, `paused`; `e2ee.open_models`
now means "E2EE products on sale and attested" (`on`, `models`, `paused`, `off`, `makers`;
`not_e2ee` removed). (6) Registry: an `e2ee` product is `product_not_offerable` to miners.
(7) Price refresh: a subsidized route is not held for being above list. Catalogue
production-2026-12-15b (tools/catalog_2026_12_15_e2ee.py) adds the four E2EE products.

Change log: 2026-12-15, fifth entry (owner-approved 2026-12-15, including this contract
change; additive, no stored row, snapshot or hash changes). (1) Catalogue: a product may
carry `context` (`catalog.schema.json`; loader `catalog.products._context`, typed
`ProductContext`, `Catalog.contexts`): the maker's published `window_tokens` and
`max_output_tokens` (each an integer or null), optional `input_limit_tokens` (a maximum input
the maker states apart from the window), `source` (https; required with any figure), `read`
(date), `missing` (required when a figure is null, refused when both are set), `note`, and
`served_window_tokens` with `served_note` (the most context every route serves, only when
below the maker's window: Venice's E2EE Qwen models). The loader refuses an output or input
limit above the window, a served window not below it, and any figure on `fugal/auto`.
Information only: selection, billing and the prompt check still read `max_input_tokens` and
`max_output_tokens`, never `context`. Catalogue step `production-2026-12-15d`
(`tools/catalog_2026_12_15_context.py`) fills it for every product. (2) `GET /v1/prices`
(docs/WEB_CONTRACT.md): every model row gains `context` = {`window_tokens`,
`max_output_tokens`, `served_window_tokens`, `max_prompt_tokens` (the lower of the maker's
input limit and the served window; the catalogue's `max_input_tokens` does not lower it, as
no prompt has been refused at it since 2026-12-13), `prompt_limit` (`maker` | `supplier`),
`max_answer_tokens` (the lower of the maker's output limit and the product's
`max_output_tokens` ceiling), `source`, `read`, `missing`}. `context_tokens` and
`long_context_above_tokens` are unchanged (WEB_CONTRACT logs a correction: `context_tokens`
was still described as a refusal). (3) Money (owner approval 2026-12-15, lifting the prompt
caps): `contracts.money.price_for_size(row, usage)` = `price(row.for_input(usage
.input_tokens), usage)`. A priced route's cost (`suppliers.base.compute_cost`), a miner's
earning (`MinerRelaySupplier.cost`, `billing.pricing.compute_charge`, `capped_miner_charge`),
the reported-cost bounds and the supplier's cost check now take the long-context rates of
the route's row above its threshold; before, they took the base rates at any size, so a
prompt above the threshold (served since 2026-12-13) was costed, marked up and billed from
the base rates on a priced route while the supplier charged the dearer ones, and a miner
was paid the base rate. A miner row is checked against retail at every size, the
long-context tier included. A row without a tier is costed exactly as before. (4) Catalogue
15d raises `max_input_tokens` to the maker's input limit for 14 products (gpt-6*, gpt-5.6*,
gpt-5.5, gpt-5.4, Claude Haiku 5.5, Gemini 3.1 Pro, both Grok), where every route bills the
tier at or below the official row (SayGM rows given SayGM's published tier; OpenRouter's
public listing checked, and for an `openrouter-zdr` route each allow-listed zero-retention
endpoint); MiniMax M3 keeps 512,000. No stored row, snapshot or hash format
changes.

Change log: 2026-12-15, second entry (owner approval 2026-12-15: end-to-end encrypted open
models; additive, no stored row, snapshot or hash changes). (1) `contracts.types`:
`SUPPLIER_ATTESTATIONS` gains `venice-e2ee`, and the new `E2EE_ATTESTATIONS =
{"venice-e2ee"}`. A Venice route whose upstream model is `e2ee-*` is served end-to-end
encrypted (`suppliers/venice_e2ee.py`, docs/VENICE_E2EE.md): it is offered only while the
control process's attestation of that model is under 15 minutes old, and then carries
`attested: true, attested_by: "venice-e2ee"`; it is never sent plaintext (no fresh key: no
route; a key withdrawn between selection and the call: declined, `MSG_NOT_ATTESTED`). It
declines what E2EE would leak or drop (tools, earlier tool calls, non-text content, roles
other than system/user/assistant/tool) as `MSG_CANNOT_CARRY`. An `e2ee-*` model on any other
supplier is a configuration error. (2) `GET /v1/prices` (docs/WEB_CONTRACT.md): each
`suppliers` entry and each `key_suppliers` entry gains `e2ee` (every route of it end-to-end
encrypted right now); top level gains `e2ee.open_models`, the site's switch for the open
models card. (3) Settings: `FUGAL_GATEWAY_VENICE_E2EE_STATUS` (serve, control) and
`FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S` (control); the sealed gateway refuses to start with an
`e2ee-*` route and no status file, whatever `FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY`
says.

Change log: 2026-12-15 (lead-approved 2026-12-15; found live on mechanism 1's first day).
Section 4 gains "The upstream ended in its own error with an explicit zero report": finish reason
`error` plus an explicit zero usage frame is an ordinary failed request settled at zero
(`supplier_reported_nothing_used`), not the supplier's anomaly, and never a miner fault; the
buyer receives finish reason `error` (messages: `refusal`). Previously such a reply was
`supplier_zero_with_content` and three in a row suspended a miner. No stored row, snapshot or
hash changes.

Change log: 2026-12-14, fourth entry (launch gate 11: the per-key supplier allow list
replaces presets end to end; owner-approved 2026-12-14, including that these frozen contracts
change for it and that the site build handoff wins over the 2026-12-13 plan's "privacy
levels"). NOT additive for buyers. (1) `contracts.Preset`, `PRESET_CLASSES`,
`PRESET_CLASSES_BEHIND_MINER` and `preset_admits_class` are removed; the zero-retention class
whitelist they held survives, internal, as `ZDR_CLASSES`, `ZDR_CLASSES_BEHIND_MINER` and
`zdr_admits_class`. `TrustTier` stays internal (every buyer request is selected under
`all`). (2) `Principal.preset` is replaced by `Principal.allowed_suppliers`
(`frozenset[str] | None`: None every supplier; empty none), read from Supabase
`api_keys.allowed_suppliers` with `FUGAL_GATEWAY_KEY_SUPPLIERS=1`
(docs/migrations/2026-12-14-key-suppliers.sql). (3) `SelectionInput.allow_suppliers`
(additive): the selector drops every route, the pinned one included, whose `supplier_id` is
not listed; `need_attested` / `need_zdr` stay as internal filters no buyer input sets.
(4) Errors: `400 no_allowed_supplier` (none of the key's suppliers can serve the model;
nothing called, reserved or billed) replaces `400 no_route_for_preset` and `403
preset_not_allowed`; `400 preset_removed` for an `X-Fugal-Preset` / `X-Fugal-Supply` value
other than the one that meant "every supplier" (`best` / `all`, accepted without effect).
(5) The answer's `fugal` object drops `preset`, `supplier_class`, `supply_tier` and
`zero_retention_refuted`; `supplier` (the id a key's list names) and `served_by` stay. The
parity tool now recognises a miner's answer by `served_by`. (6) `GET /v1/prices`: per model
`price` and `suppliers` (per supplier id, its own price, `sealed`, `keeps_nothing`), top-level
`key_suppliers` (with `cheapest_on`); `presets`, `default_preset`, `direct`, `verified`,
`zdr` and `providers` removed; `best` kept, deprecated (docs/WEB_CONTRACT.md). (7)
`JournalOpen.preset` stays for older rows and is None from now on; the journal schema, stored
rows, snapshots and hashes do not change. `FUGAL_GATEWAY_DEFAULT_PRESET` is retired.

Change log: 2026-12-14, fifth entry (launch gate 10c: `POST /v1/responses`, the OpenAI
Responses API, for Codex; owner-approved 2026-12-14 with the gateway launch work). Additive
endpoint (also `/responses`): `fugal_gateway/wire/responses.py` turns a Responses body into
the chat body and the answer handler runs the chat path, so admission, exposure holds,
pricing, the journal, settlement, failover, `SelectionInput.allow_suppliers` and the
`fugal/auto` pick are unchanged and shared; only the frames differ (`ResponsesFrames`).
Stateless: `previous_response_id` is refused 400 `previous_response_not_supported`;
`store: true`, `background: true`, `conversation`, a stored `prompt` and `item_reference`
input items 400 `store_not_supported`, before anything is reserved or called (the gateway
keeps no response; `store` left out counts as false). Built-in tools follow the existing
`unsupported_tool` rule. The request log's `shape` gains the value `responses`. Shapes in
docs/WEB_CONTRACT.md "POST /v1/responses" and fixtures `responses_nonstream.json`,
`responses_stream.json`. No contract type, stored row, snapshot or hash changes.

Change log: 2026-12-14, third entry (owner decision 2026-12-14: keep Gemini on OpenRouter
and release). Catalog `production-2026-12-14b` (`tools/catalog_2026_12_14.py`, from 14a and
10a): SayGM rejected every Gemini request in the 2026-12-14 route probe, so the seven Gemini
products carry their 10a route `openrouter:<id>` again, unchanged (cost reported, capped at
retail), and lose their SayGM routes until SayGM serves Gemini. No contract, stored row,
snapshot or hash changes.

Change log: 2026-12-14, second entry (launch gate 11b; additive endpoint). `GET /v1/key`
(WEB_CONTRACT "GET /v1/key", fixture `key.json`): API key only, free. `balance_usd` (credit
less `Exposure.held_pico`: reservations, unconfirmed settlements and spend settled after the
reading; floored to the microdollar) and, for the sending key only, `key.name`,
`key.spent_this_month_usd`, `key.monthly_limit_usd` and `key.remaining_usd` (both null when
no limit), read fresh from `api_keys` (`auth.principal.read_key_usage`, the same monthly
rule as section 3b). Needs `FUGAL_GATEWAY_KEY_SETTINGS=1` (else 503 `not_configured`). New
read-only `Exposure.held_pico`; `_paid_room` uses it, unchanged in value. No stored row,
snapshot or hash changes.

Change log: 2026-12-14 (owner decision 2026-12-14: the site build handoff wins, "Never
above the official price"; withdraws the 2026-12-13 `official` entry below). Catalog
products lose the optional `official` row again (catalog schema, `contracts.Product`,
`Gateway.router_cap`): retail is the maker's official row on every rate, so a router answer
and a named request are both capped at `retail`, as before 2026-12-13. A catalog that
carries `official` no longer loads. Catalog `production-2026-12-14a`
(`tools/catalog_2026_12_13.py`, the same 2026-12-13 price reads) keeps every product's 10a
retail row and leaves out every route above it on any rate at any request size: the 19
Venice routes whose list is above the maker's, and SayGM's `shown_price` where its route
ceiling is above retail (DeepSeek v4.1 Flash; the route stays, ordered by SayGM's floor and
billed at most retail). The nine products whose only route was one of those Venice routes go
off sale; the router menu still names Qwen4 Max (now an `official_exceptions` entry: its
maker row states no cached rate) and Muse Wonder (its row moves to `official_rows`). No
stored row, snapshot or hash changes.

Change log: 2026-12-13, third entry (owner plan phase 4: miner pricing and market).
(1) `PriceRow.discounted` discounts EVERY rate, the long-context and time-windowed ones
included (owner decision: one discount on every rate). (2) Registry snapshot version 4: a
route's price carries every rate of the discounted row (5-minute and 1-hour cache writes,
`long_context`, `windows`; `catalog.prices.full_rates_json`), under the retail row's
identity; an optional top-level `pool` (`open`, `fill_bp`): the control process closes it
when the miners' collected earnings since the last epoch closed reach 95% of the epoch's
pool (`control.MinerControl.pool_state`), and the serving side then offers no miner route.
Versions 1 to 3 still load (base prices; pool open). (3) An account whose `purchased_ever`
is not true never reaches a miner route (selection; a product served only by miners answers
it 402 `miners_need_purchase`; billing checks it again). (4) A miner's input bound is never
below the prompt's one-token-per-byte upper bound, so dense text cannot push an honest report
over it. (5) `SupplierRoute.reliability_fail_bp` (additive): a miner worker's measured failure
share once 20 answers are tallied; the selector charges it on the order amount and puts a
route failing more than 20%, or one whose average time to first text
(`Health.note_speed`/`speed`) is over three times the candidates' median and at least 5 s,
behind every other. (6) A request tries at most four routes (`run.MAX_ATTEMPTS`).

Change log: 2026-12-13, second entry (owner plan phase 3: conversations; additive).
`SelectionInput.expected_usage` (this request's expected usage: routes are ordered by what
it is expected to cost, its input at the rates for its size, long context included; None
keeps the reference request); `UpstreamRequest.affinity_key` (the conversation's key, a
hash: an adapter with several upstream accounts, a miner relay's key slots, sends a
conversation to the same account every turn); `Health.mark_success(..., affinity_key,
cached_bp)` and `Health.warmth(key)` (the conversation's route and how warm its prompt cache
was). The gateway now sets the key on every request (`handlers.answer.conversation_key`: the
buyer's `prompt_cache_key`, else the system prompt, tools and first user message, per account
and model) and binds it when an answer completes. Section 3's order: the conversation's route
is priced with its warm cache when that is known and wins only when it is then cheaper; when
not known it goes first, as before; miners tied on price share by a random rank per hotkey,
then per worker. A miner relay route drops the caching-only fields `prompt_cache_key` and a
top-level `cache_control` instead of refusing the request, and a 429 parks only the key slot
it came from (the worker's routes are saturated when all its slots are). No stored row,
snapshot or hash changes.

Change log: 2026-12-13 (owner decisions 2026-12-13: the site resells Venice and SayGM
only; additive). Catalog products gain an optional `official` price row: the maker's own
row, present only when `retail` is set above it (a model sold at Venice's dearer list), never
above `retail` (the loader refuses that). Read only by `Gateway.router_cap` (section 4): a
router answer is served at the maker's price, so its cap and hold take `official` when
present, else `retail` as before; a named request is still capped at `retail`. Catalog
`production-2026-12-13a` (`tools/catalog_2026_12_13.py`) uses it for the 19 products whose
retail rose to Venice's list. Older catalogs load unchanged. No stored row, snapshot or hash
changes.

Change log: 2026-12-10 (owner-approved public feed field, additive; production sync).
`GET /v1/prices` `providers[]` gains `presets`: the preset ids (`best`, `direct`,
`verified`, `zdr`, in that order) under which that entry can serve the model right now,
computed by the selector's own admission rule (`DefaultSelector.refusal` on each preset's
input: `PRESET_CLASSES`, the tier, `route.zdr`, `route.attested`, health), never a second
copy of it; for an entry that folds several routes, the union. `providers` now also lists
routes that serve Zero retention only (OpenRouter's zero-retention routes while in service),
which were left out before; every existing field is unchanged. Catalog `zdr_endpoints` on
an aggregator other than OpenRouter now means zero retention by the supplier's policy (3b
"Zero retention by supplier policy"): the route is `zdr` and serves every preset its class
admits. No stored row, snapshot or hash changes.

## 1. Money (`contracts/money.py`)

- Native unit: integer **picodollars**. Price rows are picodollars per token, the unit
  fugal-core menus use, so a menu price is a catalog price.
- Boundaries: Supabase takes **microdollars**; the epoch artifact takes **nanodollars**.
- No float ever holds an amount. A supplier's reported cost is parsed from the response
  **bytes** (`json_number_to_pico`), not from a parsed JSON float.
- Rounding always favours the platform: a buyer charge rounds up, a miner earning rounds
  down, a cost we owe rounds up.
- Dollars in API responses (`meta.cost`, `X-Fugal-Cost-USD`) are display values derived
  from picodollars. Nothing is computed from them.

## 2. Request path

```
authenticate -> allowance -> exposure slot -> pick (auto) or catalog lookup (named) -> select
  -> exposure admit -> Journal.open -> supplier.stream -> Journal.usage_known
  -> Billing.settle -> Journal.settled -> exposure release
```

| Step | Type | Rule |
|---|---|---|
| authenticate | `Principal` | API key or Supabase token; cached 10 s for an API key (its revoke, preset and limit edits apply within that), 60 s for a token or a refusal; per-address limits ahead of it (failed checks per minute, checks running at once). Since 2026-12-06 concurrent checks of one credential are ONE lookup whose verdict (or error) every waiter shares, and only that real lookup takes the address's check slot (a cache hit or a waiter takes none); no verdict is served past its time to live. An API key at its spend limit is refused here (402 `key_limit_reached`, section 3b) |
| allowance | `Allowance` | free first, then stake, then paid; fails closed if the ledger is unreachable (`code` tells the app 503 from 402). A billing returns `billing.allowance.LedgerAllowance`, which carries the readings it decided from; without them a request is refused (503 `not_configured`) |
| exposure | `billing.exposure.Hold` | see section 2a |
| pick | `RouterPick` | `request_fields` is `Fugal.worker_request(...)` verbatim; `mean_output_tokens` is the entry's measured mean output per call (None without a menu), used only to size the reservation |
| select | `Sequence[SupplierRoute]` | see section 3 |
| stream | `Delta` | adapters never raise; failure is an `ERROR` delta |
| charge | `Charge` | see section 4 |

## 2a. Exposure (`billing/exposure.py`, one `Exposure` per serving process)

Every answer passes through it, before any supplier is called:

- **Requests in flight across the gateway** (2026-12-07, load test; `handlers/admission.py`,
  ahead of everything else, the exposure included). At most `FUGAL_GATEWAY_MAX_IN_FLIGHT`
  (128) requests at once, all accounts together, `GET /health` aside; an answer counts from
  arrival until its ASGI call returns AND its running slot is given back (below), so a
  stream counts while open and an answer read to its end after its buyer left counts until
  it ends. Past it: 503 `service_error`, `error.code` / `X-Fugal-Error-Code` `at_capacity`,
  `Retry-After: 2`, at once. A refused request is not authenticated and takes no slot, no
  reservation, no rate-limit count and no charge. Published as `/health`
  `limits.max_in_flight`. A request body may pause at most
  `FUGAL_GATEWAY_BODY_READ_S` (15 s) without a byte arriving, and take at most 8x that
  (120 s) in all, once the handler starts reading it (review 7 and review 8): past either
  408 `invalid_request_error`, `error.code` / `X-Fugal-Error-Code` `body_timeout`, and the
  request gives back its place, its running slot and anything else it held; nothing was
  sent or charged. Held at the cap for more than 30 s without a break, the public `/health`
  says `degraded` and the operator view has a `problems` sentence, until one request ends. The HTTP pools are sized from it (`httpclient.py`): each supplier
  client twice the cap, so a supplier call never waits for a connection.
- **Running requests.** Per account at most `FUGAL_GATEWAY_MAX_RUNNING_FREE` (2) or
  `_MAX_RUNNING_PAID` (32 since 2026-12-13; was 8) at once, 429 above; per address at most `_MAX_RUNNING_UNAUTH` (4)
  credential checks at once. Released however the request ends. Since 2026-12-06 (launch
  rehearsal B9a) the running slot is given back as soon as the request is over for its buyer
  and its supplier (`Hold.finish`): the answer or the error written to the buyer, or the
  buyer gone and no supplier call read any more (the grace read; a verdict route's to its
  deadline); its reservation stays held until its accounts are written, as before. So a
  client that never has more than the cap in flight, one request after another, is never
  refused for it, however long the settlement takes; the reservations (below) bound the
  money, not this count. Since 2026-12-05 (review
  finding A) an account's slot is taken BEFORE its ledger row is read, against the cap last
  applied to the account in the last minute (the largest cap for an account not seen), and
  judged against its true cap once read (slots still being read do not count against it):
  so while its slots are full a flood, sequential or concurrent, is refused without a
  ledger read; a cap that rose (the account bought credit) holds it back one minute at most.
- **Answers per minute** (2026-12-04, per account, all its keys and sessions together):
  `FUGAL_GATEWAY_RATE_LIMIT_PAID` (600) for an account that has bought credit and a hotkey
  account; `_RATE_LIMIT_NEW` (60) for one that has not, or whose purchase is unknown
  (2026-12-05); `FUGAL_GATEWAY_RATE_LIMIT` (6, the old free chat's) for one only the free
  tier serves (no credit, no stake allowance left; it also sets `/v1/route` to `max(2 x,
  12)` per address); 0 turns one off. The account's own limit is known only once its row
  is read: the limiter remembers the last limit applied to each account and refuses under
  it BEFORE the read (an account it has not seen: the largest of the three), so a refused
  flood costs no ledger read, and an account whose limit rose waits at most one window.
  The limit is checked again after the read, and a request is counted only once it holds a
  running slot (a 429 `too_many_running` uses up nothing). Every 429 carries `Retry-After`,
  `error.code` and `error.limit` (docs/WEB_CONTRACT.md).
- **Router time** (2026-12-05, `fugal/auto` only; named models never touch it). The router
  runs one pass at a time; a pick is charged its estimated pass (`handlers/picks.
  estimate_pass_s`: `FUGAL_GATEWAY_ROUTER_PASS_FIXED_S`, default 0.8 s, plus
  `FUGAL_GATEWAY_ROUTER_S_PER_TOKEN`, default 0.010 s, per token, tokens counted as UTF-8
  bytes / `FUGAL_GATEWAY_ROUTER_BYTES_PER_TOKEN`, default 2, at most 2,048; measured
  2026-12-05) before it queues, and once the pass has run the charge is RE-SIZED to the
  measured pass (`RouterShare.settle`; 2026-12-05 review finding B), against the account's
  share of `FUGAL_GATEWAY_ROUTER_CAPACITY_S` (default 60 router seconds a minute per
  worker): `_PICK_SHARE_PCT` (40) for an account that has bought credit,
  `_PICK_SHARE_NEW_PCT` (20) for a free-tier or never-bought one and for each address such
  accounts come from (an IPv6 address by its /64, every per-address key alike). Over it: 429
  `router_seconds_per_min`. A cost above the whole budget runs on an empty window and then
  counts for proportionally longer against the account (`CostLimiter`), for one window at
  most against the address (`cap_hold`). A pick given back takes back its own charge (by
  id), never another of the same size. An account has at most
  `_PICK_QUEUED` (2) or `_PICK_QUEUED_NEW` (1) picks waiting: 429 `too_many_queued_picks`.
  A pick that never started is given back. A full queue or a wait over 60 s is 503
  `router_busy` with `Retry-After` (the estimated router time ahead).
- **Accounts that have never bought credit** (2026-12-04; widened 2026-12-05). Unless the
  account's reading says `purchased_ever` is true (a purchaser; a hotkey account always),
  its paid and stake answers are reserved at their worst case with the FULL output budget
  sent (a router pick's included: the pick is known before admission), and at most
  `FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED` (4 since 2026-12-05; it was 2) of them run at
  once; the reservations, not this cap, bound the spend: their sum never exceeds the
  balance, so a larger cap adds only each request's estimate error (checked at entry and
  again when admission turns a free request into a paid one). False (only the starter
  credit), null and absent (a web database without the column) alike: unknown takes the
  side that is safe for money (until 2026-12-05 it was treated as a buyer). The worst case
  counts the input at one token per byte, not capped at the model's prompt limit, at the
  rates that bound incurs (402 when the balance does not cover it; reviews of 92660d3 and
  ce72337). And by construction (2026-12-05, review of a5e4f28; `Run._held_to_reservation`):
  such an account's request is billed at most its reservation (`hold.reserved_pico`), its
  attempts' bills in all, on every route class and both products; the house absorbs any
  excess, recorded on the request's log line (`over_reservation_pico`) and counted in the
  operator `/health` (`budget.anomalies.bill_over_reservation` and
  `bill_over_reservation_pico`, its running total). So its balance never goes below zero,
  whatever a supplier reports. What the house absorbs for such an account is bounded per
  account (review of ba2fb42). Since 2026-12-06 (launch rehearsal B10a; until then only a bill
  above the reservation counted) what the house absorbs on a paid attempt is the larger of the supplier's cost and the bill the pricing computed, less what the account is
  billed (all of it recorded: `absorbed_pico` on the request's log line and the operator
  `/health` window). A BRAKE counts what the house absorbs on attempts the buyer can cause
  (`Run.brake_counts`).
  Once the brake's total (the journal's `absorbed` table, so a restart does not reset it) is
  above zero the account runs one paid request at a time; once it
  reaches `FUGAL_GATEWAY_UNPURCHASED_ABSORB_LIMIT_USD` (default $0.05), its paid requests are
  refused 402 `insufficient_credit`, `error.code: "starter_allowance_used"`, until it buys
  credit; and the operator `/health` lists a problem when more than
  `FUGAL_GATEWAY_ABSORBED_PROBLEM_USD` (default $1.00) was absorbed within
  `FUGAL_GATEWAY_ABSORBED_WINDOW_S` (default 3600 s; the window counts every absorbed amount,
  not only the brake's share). Its free-tier answers keep the free rules.
  **What the house can absorb per never-bought account** is limited by the brake and alarmed
  in the operator `/health`.
  Where a third party or a public figure depends on it (measured prices, the miner
  rejection holds) only true counts as a paying customer. Deploy order: the web schema that
  returns the column first (the operator runbook, not published); while it is missing, the operator's
  `/health` `problems` says so.
- **Charges billing has not confirmed** (2026-12-07, load test). A delivered answer whose
  settlement did not land (Supabase slow, down, or its answer lost) stays USAGE_KNOWN in the
  journal and the reconciler settles it later, once, by request id (section 5). Until then
  the ledger does not show it, so its reservation is let go but its bill (a free answer's
  cost and request) keeps counting against the account, whatever the reading's age
  (`Exposure.note_unsettled`), until the journal says the row is no longer USAGE_KNOWN
  (`Gateway.sync_unsettled`, every `FUGAL_GATEWAY_RECONCILE_S`; then it is recent spend
  like any other). A starting gateway takes over the journal's USAGE_KNOWN rows the same
  way. Until then such a charge counted for `RECENT_WINDOW_S` (10 minutes) only, and not
  at all after a restart.
- **Free tier.** `fugal/auto` only, unless the catalog marks a product `free_tier: true`; a
  free-tier request for another product is paid from the stake allowance (pilot on) or
  credit, or refused 402 without either. A named product's `max_tokens` is capped at
  `FUGAL_GATEWAY_FREE_MAX_TOKENS` (4096); since 2026-12-17 (release 17b) a free router
  request's budget too (the pinned call with a smaller `max_tokens`).
- **Output budget sent.** A router pick (`fugal/auto`) without a caller `max_tokens` is sent
  with the entry's own pinned budget (`Fugal.worker_request(entry, None)`, up to 128000 for a
  high-effort entry), exactly as the head was scored on it, when the account has no other
  paid request running and that budget's worst case fits its free room; otherwise with the
  budget the gateway fits (2026-12-05, reviews of 2dae554, 394b210 and b6625cb;
  `answer.router_share_budget`, section 2a), and the answer carries `max_tokens_applied`. A
  caller's smaller value lowers it, a larger one does not raise it. Free, stake, paid and
  hotkey accounts alike. A named model without `max_tokens` is sent 4096; asking for more gets it,
  capped at the model's `max_output_tokens`. Whenever the gateway chose or lowered a named
  model's budget (the default, the model's ceiling, the free tier's cap), the answer's
  `fugal` object carries `max_tokens_applied` (2026-12-04, additive), the value sent.
- **Prompt size.** A named model whose list price holds only up to a prompt size carries
  catalog `max_input_tokens` (Claude Haiku 5.5: 100,000; the gpt-6* models: 272,000). A
  request whose estimated prompt (`exposure.prompt_tokens`, a separate estimate from the
  reservation's, which counts one token per byte since 2026-12-05: one token per two bytes
  sent plus 256, plus image tokens and the model's
  `input_allowance_tokens`, plus its `tools_allowance_tokens` when the request carries tools)
  is larger is refused 400 before any supplier call
  and before any reservation. A router pick is not limited.
- **Output budget reserved.** Every paid request is admitted on its FULL worst case, for
  every account (2026-12-05, review of ba2fb42, the lead's decision: "nobody goes below
  zero from the estimate"): the output at the full budget that can be billed, a named
  model's budget sent and a router pick's entry budget alike, whether or not the caller set
  `max_tokens`; with reasoning on, at least the model family's reasoning output floor
  (`answer.REASONING_OUTPUT_FLOOR`: Anthropic 2048, from OpenRouter's documented 1024-token
  minimum thinking budget; no other family publishes one). A purchaser is still billed what
  it used, within the billed-usage bound below (2026-12-06); the running cap stays 8. Until then a router pick without a caller value was
  reserved at `min(entry budget, max(4096, 4 x the entry's measured mean output))`
  (`router_reserve_output`), a statistical bound; that figure fed the free tier's in-flight
  estimate until release 17b (since then a free request is counted at the budget it is sent). The exposure the old bound left, for the record: On the real menu of epoch 26640 (`menu-dbc51dcd79fd3d1f`, 60 full
  entries) the median entry by full-budget charge, `moonshotai/kimi-k3.1-pro@high` (budget
  131072, measured mean 1510 output tokens, $1.80 / $9.00 per million in / out), is reserved
  at 6040 output tokens: about $0.079 with a typical 2000-byte request (1256 estimated prompt
  tokens) at the 1.4 margin, against a full-budget charge of about $1.65. So one paid account
  (8 running) can go at most about 8 x $1.65 = $13.24 below its reservations on that entry;
  on the costliest entry (`openai/gpt-6.2-astra@max`, $7.18 at full budget) about $57. The
  same held for a stake-tier request and a hotkey account. A router request WITHOUT
  `max_tokens` gets an output budget the gateway chooses (2026-12-05, reviews of 2dae554
  and 394b210; `answer.router_share_budget`): `min(entry budget, max(floor, share))`.
  `floor` is `min(budget, max(4096, 4 x the entry's measured mean output))`, at least the
  family's reasoning floor (`answer.router_fit_floor`). A request alone (no other paid
  request of the account running) whose full entry budget fits the free room gets that full
  budget (review of b6625cb). Otherwise `share` is the largest output budget
  whose worst case fits in `inp + (room - inp) // k`: `room` the account's free room (its
  balance less the holds of its running requests), `inp` this request's own worst case at no
  output (its input, reserved as for any request), `k` the answers it may still start at once
  (its paid running cap less its paid requests running: 8 alone, 5 with 3 running; at most 4
  for an account that has never bought credit). The input is taken first, in full; only what
  is left is divided. That budget is sent and held (whole microdollars, which `room` is too,
  so `admit` takes it), and the answer carries `max_tokens_applied` when it is below the entry
  budget. When even the floor does not fit in the whole room, 402 `worst_case_exceeds_balance`
  with `max_tokens_fit`. The sum of the holds never exceeds the balance (`admit` checks each
  against what the others hold) and every admitted request gets at least the floor. A
  request that sends `max_tokens` (every `/v1/messages` request: that API requires it) is
  reserved at exactly that, as before. What this means (full budget 131072 output tokens,
  official prices, input left out; floors 6040 for a $10/M entry with mean 1510, 12000 for a
  $40/M entry with mean 3000): a $5 purchaser gets an eighth, $0.625: about 62,500 tokens on
  a $10/M pick and 15,600 on a $40/M pick, alone or with 3 running, so 8 of 8 parallel calls
  run at either price. A $1 starter gets a quarter, $0.25: about 25,000 tokens on a $10/M
  pick, 4 at once (its cap); on a $40/M pick the quarter (6,250) is under the floor, so it
  gets the floor ($0.48) and 2 run at once, the rest 402. $20 gets $2.50 each: the full
  budget on $10/M picks and about 62,500 tokens on $40/M picks, 8 of 8 at either price.
- **Billed usage** (2026-12-06, launch rehearsal E3b, the owner's rule; `Run.
  _bound_billed_usage`). No account pays for more than its request could legitimately
  produce. On every route class and both products, a paid request is billed for at most
  what its reservation held: output, the larger of the `max_tokens` sent and the model
  family's reasoning output floor when reasoning is on (Anthropic 2048; no other family
  documents one), exactly the output the reservation holds (review 2, F1: not `max_tokens`
  plus the floor); input, what the reservation held (`Plan.reserved_input_tokens`: one
  token per byte sent plus 256, the image tokens at the maker's maximum, the model's tool
  allowance and its measured provider preamble, `input_allowance_tokens`, a named
  product's or, for a router-menu model, its `official_rows` entry's; for a request
  admission turned from free into paid, the full hold, review 2 F2), cache reads and
  writes within it. A provider whose real preamble is larger than the catalog records is
  billed at the bound and flagged until the catalog records it. Marketplace and reseller
  routes keep their tighter bounds (input at the prompt bound, output at `max_tokens`
  without an allowance) and miners theirs (section 7). Usage a supplier reports beyond the
  bound is not billed: its reported cost stays our cost (we owe it), the bill is priced on
  the bounded usage and then capped at the official price of that usage (the smaller
  wins); output beyond the bound by more than `output_tolerance` (10% or 32 tokens), or any
  input beyond it, on a reported usage, is logged, counted (`/health`
  `budget.anomalies.supplier_usage_over_bound`) and a `/health` problem from the third
  (`resold_usage_over_bound` on resold routes); for a never-bought account what the house
  pays above the bill feeds its brake. The answer's `usage` and `fugal` token counts and
  the journal row are the billed counts. In one sentence each, for the site: "An account
  that has never bought credit is never billed more than was held for its request, so its
  balance never goes below zero." "An account that has bought credit pays for what it used, but never for more than was held for the request: output up to its `max_tokens` (with reasoning on, at least the minimum its model's maker documents: 2,048 tokens on Claude), input up to one token per byte of the text sent plus the maker's maximum per image, a small allowance for the chat template and tools, and any hidden prompt the model was measured to add; a supplier that reports more is not passed on. Its balance can go below zero only when a supplier whose price varies bills above the price the request was held at, by at most the official price of what was held less what was held." (A price that varies: SayGM's offers between its floor, which the
  reservation uses, and its highest current offer; a posted price that changed. The
  official price caps every bill, `serve` refusing an uncapped pricing; under
  `FUGAL_GATEWAY_ALLOW_UNCAPPED` the legacy cost-plus margin bills the supplier's reported
  cost whatever the tokens, and this bound does not hold.)
- **Paid: reservation.** Prompt tokens at the UPPER bound for EVERY paid request (2026-12-05,
  reviews of 571799e, 92660d3, ce72337 and b6625cb; until b6625cb a purchaser's prompt that
  could not cross a long-context threshold was reserved at one token per two bytes): one per
  byte of what is sent, plus 256 and image and allowance tokens, NOT capped at the model's
  prompt limit, at the rates that bound incurs; the prompt-limit check keeps the two-bytes
  estimate, so nobody is refused for length who was served before. Plus the reserved output above, priced on every selected route at its row (else
  retail; for the router product the picked entry's menu price) under the pricing policy. It
  must fit in the balance less this process's reservations for the account, else 402. Each
  reservation is rounded UP to a whole microdollar (2026-12-05, review of ba2fb42): a bill
  is rounded up to whole microdollars when it is settled, so the sum of what running
  requests can be billed never exceeds the balance. The
  balance is the paid credit; for a stake-tier request, today's remaining stake allowance
  plus the paid credit (`LedgerReadings.stake_remaining_micro`); for a hotkey account, its
  wallet balance (`WalletBilling` reports it through `LedgerAllowance`). Held until the
  request's rows are written. `Plan.holds_reservation` (and
  `Hold.holds_reservation`) is true while held: a miner route may be used only by a request
  that holds one. A miner route is reserved at retail for the usage (the most its bill can
  be). When the account cannot cover the plan with its miner routes in it (or the request is
  free-tier), the miner routes are dropped before the reservation and the other routes are
  reserved and tried; with no other route the request is refused 402. The run skips any miner
  route of a plan without a reservation. `Exposure.reserved_pico(account)` reads an account's total.
- **Free: in-flight spend.** The worst-case supplier cost of running free requests counts
  against the per-user daily and the platform monthly ceilings, as does spend that settled
  after a (cached) ledger reading was taken.
- **One process.** All of this is in memory; `serve` refuses `FUGAL_GATEWAY_PROCESSES` or
  `WEB_CONCURRENCY` above 1.

## 2b. Buyer parameters and model capabilities (lab run 2026-11-29)

**Rule.** A parameter that changes what is generated either reaches the provider or makes
the request fail clearly; it is never dropped silently. On a named model the buyer's
generation parameters ride in the call's extra; every route carries what its wire can
(`suppliers/carry.WIRE_PARAMS`, the one builder for serving and parity) or declines the
request before calling (`MSG_CANNOT_CARRY`) and the next route is tried; when none is
left the buyer gets a 400 naming them. A router pick is the entry's own pinned call: the
buyer's parameters are not validated and not sent, exactly as before (no PARAMETER that was
a 200 on the router product becomes a 400; `tool_choice` on `/v1/messages` is not read
there). A router request carrying content the pick cannot be shown (anything but the
whitelist `handlers/ask.ROUTER_TEXT_TYPES` since 2026-12-05, review finding E: text parts,
tool calls, tool results carrying text, an assistant's thinking history; so image, audio,
file, document and video parts or blocks and any unknown type; with or without tools,
inside tool results too) is refused 400 `invalid_request_error` with
`error.code: "router_needs_named_model"` and the message "fugal/auto answers text only: name
a model from GET /v1/models that accepts images", before the pick and before anything is
reserved or called (2026-12-05, the owner's decision: until then such content was dropped
silently, or on chat with tools forwarded verbatim to the pick). A NAMED model's request has its
own allow-list (2026-12-05, review of ce72337; `handlers/ask.NAMED_CONTENT_TYPES`): the
router's whitelist plus image parts (`image_url`, `image`, `input_image`), each reserved at
the model's maximum image cost (catalog `image_tokens`, else the maker's documented maximum,
else the largest; URL and inline alike; no count cap is needed, since every image is
reserved and the body is at most 1 MB). Anything else (file, input_file, document, audio,
video, an unknown type, a part without a type), at any depth, is refused 400
`invalid_request_error`, `error.code: "unsupported_content"`, naming the model and the
types, before anything is reserved or called (`tests/fixtures/web/error_unsupported_content.json`).
Since the review of a5e4f28 also: tools must be client functions (else 400
`unsupported_tool`, `ask.tool_problems`); chat message objects carry only
`ask.MESSAGE_KEYS` (billable fields and unknown roles 400 `unsupported_message_field`,
other keys dropped and listed in `fugal.ignored_params`); on `/v1/messages` an image inside
a `tool_result` is 400 `unsupported_content`. Settings the pick does not
take (`temperature`, `stop`, `reasoning`, ...) are still ignored, and the answer's
`fugal.ignored_params` lists every one of them in the buyer's own spelling (2026-11-29: it listed only the parameters `read_params` knows): each top-level
field the pick does not take (it takes the messages, `max_tokens`, `tools`, the stream
settings and, on `/v1/chat/completions` with tools, `tool_choice`), so `temperature`,
`stop`/`stop_sequences`, `reasoning`, `thinking`, `tool_choice` on `/v1/messages`,
`max_completion_tokens`, `user`, `metadata` and the rest. Additive metadata only. The
router's outbound bytes are held to `main` at dd1e52d by `tests/app/test_router_golden.py`
(29 request shapes on both endpoints; the five media shapes moved to the refusal tests,
`tests/app/test_router_media.py`), against a golden file that a second test re-derives
from that commit. On a named model validation is no stricter than the OpenAI and Anthropic APIs: an
empty `stop`, `logprobs: false`, `top_logprobs: 0` and `top_k: 0` mean unset; a stop-sequence
count is the serving wire's documented limit (OpenAI 4, Gemini 5, Anthropic none), not a
global one. A supplier whose request rules drop a parameter (`drop_body`) does not carry it:
the call is declined, never sent without it. Images count in the estimate, the miner bound
and the reservation at the most one image can cost on the answering model: its catalog
`image_tokens`, else its maker's documented maximum (`carry.IMAGE_TOKENS`, read 2026-11-29:
OpenAI 48169 for gpt-4o-mini's tile cost, its patch models up to 30,000 patches x 1.2 =
36000 at the default detail `auto`; Anthropic 4784 on the high-resolution tier; Gemini 2240
at `ultra_high`; sources in `carry.py`), else the largest of those; never by the size of a
URL or its base64 bytes. The production catalog sets 36000 on each gpt-6 model (not listed
by name in OpenAI's page; the largest it documents for its newest patch models) and 48169
on gpt-4o-mini; a file or document part, whose cost cannot be bounded before the call,
makes a miner or native route decline.

| Parameter | openai wire (maker, host, relay) | anthropic wire | gemini wire | OpenRouter (pinned) |
|---|---|---|---|---|
| `temperature` | carried | carried 0 to 1; above: route declines (never clamped) | carried | carried |
| `top_p` | carried | carried | carried (`topP`) | carried |
| `top_k` | declines (not an OpenAI parameter) unless allowlisted | carried | carried (`topK`) | carried |
| `stop` (string or list) | carried, up to 4 | carried (`stop_sequences`, no documented limit) | carried (`stopSequences`), up to 5 | carried |
| `presence_penalty`, `frequency_penalty` | carried | declines | carried | carried |
| `seed` | carried | declines | carried | carried |
| `response_format` json_object / json_schema | carried | declines | json_object carried (`responseMimeType`); json_schema declines | carried |
| `n` | 1 only; anything else 400 at the gateway | same | same | same |
| `logprobs`, `top_logprobs` | 400 at the gateway (not offered) | same | same | same |
| `user` | deliberately not forwarded (does not change the answer; no buyer identity passed on) | same | same | same |
| `tools`, `tool_choice` (auto, none, required, a named function) | carried | carried (`auto`/`none`/`any`/`tool`) | carried (`toolConfig`) | carried |
| `parallel_tool_calls` false | carried | carried (`disable_parallel_tool_use`) | declines | carried |
| system and developer messages | carried | joined into `system` | joined into `systemInstruction` | carried |
| image parts | carried | carried (data URL as base64, else by URL) | data URLs carried; an image by URL declines | carried |
| `reasoning` | per provider, by the model's capabilities (below) | same | same | OpenRouter's own object |

Silently lost before this change, now fixed: `stop` and every other generation
parameter on the named path (the named path read none of them); on the Anthropic-shaped
endpoint `stop_sequences`, `top_p`, `top_k`, `tool_choice` and `thinking`/`output_config`
(now carried), and image blocks (now carried as `image_url` parts: a base64 source as a
`data:` URL, a url source by URL; a document block, or an image with a `file_id` source, is
a 400 naming it; on a named model an image inside a `tool_result` is still dropped, as a tool message takes
text only); an
Anthropic temperature above 1 (was clamped); a Gemini image by URL (was dropped). The
finish reason maps back unchanged (Anthropic `stop_sequence` is `stop` on the chat
endpoint). On `/v1/messages` a stop-sequence end answers `stop_reason: stop_sequence` with
the matched `stop_sequence` (2026-11-29; it came back as `end_turn`): from the Anthropic wire
(its own `stop_sequence`), from an OpenAI-shaped wire where the provider says so
(OpenRouter's `native_finish_reason: stop_sequence`, the text then filled only when the
buyer sent exactly one sequence; vLLM's `stop_reason`), and never guessed where it does not
(OpenAI itself and Gemini end both ways with `stop`/`STOP`: `end_turn`). `length` is
`max_tokens`, tool calls `tool_use`, a content filter or Anthropic `refusal` is `refusal`,
from every wire that reports them.

**Model capabilities** (catalog `capabilities`, `catalog/capabilities.py`), each row with
its source and date: `efforts` the model accepts at its maker, `effort_map` documented
equivalences, `tools_need_effort`, `thinking` mode, and `probe` (token cap, effort,
timeout for a model that thinks before its first token). For a router pick a setting the
model does not accept and that has no documented equivalence is not carried on that
direct route (the pinned call serves it): OpenRouter documents mapping an effort "to the
nearest supported level" in general but not what "max" becomes on an OpenAI model
(https://openrouter.ai/docs/use-cases/reasoning-tokens, read 2026-11-29), so no
`effort_map` is set until an equivalence test settles it. For a named model the request is
refused with a 400 naming the constraint before any call; where tools need one setting
and the buyer set none (gpt-6-luna: effort none) the gateway applies it and reports it in
`fugal.reasoning_applied`. A buyer's Anthropic `thinking` with `budget_tokens` is carried as
the model's own adaptive thinking (reported the same way).

| Model | Row | Source |
|---|---|---|
| openai/gpt-6-luna | efforts none, minimal, low, medium, high, xhigh; tools need effort none; refuses `stop`; probe effort none, max_tokens 16 | observed 2026-11-29 (none, low, high accepted; tools refused unless none); `stop` refused 400 `unsupported_parameter` (lab re-test 2026-11-29 03:53 UTC); the rest from documentation. Probe: observed 2026-12-03 (testnet rehearsal R3): 16 tokens with no setting got 400 (it reasoned through the cap); effort none answered in 6 tokens |
| openai/gpt-6.1-terra | efforts none, low, medium, high, xhigh; probe effort none, max_tokens 16 (by analogy with gpt-6-luna, not observed) | observed 2026-11-29 (low, medium, high accepted; max refused); corrected 2026-11-29 from OpenAI's own list of accepted values in its 400 `unsupported_value` message (03:50 UTC): no minimal |
| openai/gpt-6.1-sol, gpt-6.2-sol, gpt-6.2-astra | efforts low, medium, high, xhigh; probe effort low, max_tokens 256, timeout 60 s (by analogy with gpt-6-luna's 16-token failure, not observed: none is refused) | observed 2026-11-29 (low, medium, high accepted; max refused); corrected 2026-11-29 from OpenAI's own list in its 400 `unsupported_value` message (03:50 UTC): no none, no minimal (the first row claimed both from documentation) |
| anthropic/claude-haiku-5.5 (example catalog) | thinking adaptive (no budget); refuses temperature, top_p, top_k | reported by the lab run 2026-11-29 (enabled with a budget refused); temperature 0 and top_p 0.5 refused 400 "deprecated for this model" (2026-11-29 03:45 UTC); top_k by analogy with Opus and Sonnet, not observed |
| anthropic/claude-opus-5.5, claude-sonnet-5.5 | refuses_params temperature, top_p, top_k | from documentation (supplier survey 2026-11-28); replaces the blanket `drop_body` the production suppliers file had for Anthropic |
| google/gemini-3.8-flash (example catalog) | efforts low, high; probe effort low, max_tokens 512, timeout 120 s | observed 2026-11-29 (a one-token call hung over 120 s; 64 tokens took 90 s, all thinking; minimal refused 400; low answered with 200 thinking tokens in 1.3 s) |
| google/gemini-4-hydrogen | probe max_tokens 512, timeout 60 s (no effort) | observed 2026-11-29: Google direct, no reasoning setting, 300-token cap: 123 thinking tokens, then a 5-token answer, 5.9 s; through OpenRouter at effort high 99 and 103 of 104 and 108 output tokens were reasoning. A 16-token probe was never tried on it |
| deepseek/deepseek-v4.1-flash-1017 (image 2) | efforts none, low, high, max; probe max_tokens 512, timeout 60 s (no effort) | from documentation, not observed: DeepSeek's reasoning_effort values (relay/clouds fbf3d1c); thinks by default (DeepSeek pricing page, read 2026-11-30). The image-2 relay test confirms it |
| z-ai/glm-5.3 (image 2) | probe max_tokens 512, timeout 60 s (no effort); no efforts row | from documentation, not observed: reasoning always on (Straitly's model list, 2026-11-30); Z.ai documents thinking on or off, not effort levels |
| moonshotai/kimi-k3.1-pro (image 2) | efforts low, high, max; probe max_tokens 1024, timeout 120 s (no effort) | from documentation, not observed: Moonshot's K3.1 Pro quickstart (read 2026-11-30): always thinks, reasoning_effort low, high, max, default max |
| x-ai/grok-4.7 (image 2) | efforts low, medium, high, xhigh; probe max_tokens 512, timeout 60 s (no effort) | from documentation, not observed: xAI's values none..xhigh with none refused by some models (relay/clouds fbf3d1c); none left out until observed |

The production catalog carries every row above but Gemini 3.8 Flash's (the Anthropic and
Google products were added 2026-11-29 for the launch: Haiku, Sonnet, Opus and Gemini 4
Hydrogen with these rows; Claude Fable 5.2 and Gemini 3.5 Flash Lite with none, as none was
observed; Gemini 3.8 Flash is in the next batch, the operator runbook (not published);
`data/catalog.example.json` keeps the Haiku and Gemini 3.8 Flash rows for tests. Forced
`tool_choice` (required or a named tool) on Opus and Sonnet 5.5 is refused 400 by Anthropic
(documentation, supplier survey 2026-11-28; seen through OpenRouter in the 2026-11-29 relay
sweep): no capability field expresses it, so such a request fails clearly at the provider.

**These rows are observations, each with its date, not guarantees.** A maker changes what
it accepts without notice; the gateway applies a row exactly as written. The loader refuses
a row that contradicts itself (`capabilities.contradictions`: a tools effort, probe effort
or `effort_map` target outside `efforts`, an `effort_map` for an effort already accepted,
an empty `efforts`), so start-up fails rather than serve on it. A capability probe sends 16
tokens unless the row's `probe` says otherwise (OpenAI refuses a 1-token cap on its
reasoning models: 400, lab 2026-11-29).

**Re-verifying a row.** Against the maker's own API (a direct supplier entry for the model):
`fugal-gateway supplier-test <supplier> --model <product> --with KEY=JSON`, for example
`--with stop='["x"]'`, `--with temperature=0` or `--with reasoning='{"effort": "none"}'`. It
prints a `[PAID ~$X]` estimate and sends nothing without `--yes`. A refusal fails the two
call rows (with the gateway's own message for it: the provider's words are never printed;
a route that cannot carry the setting says so before calling). Change the row, its `source` (what was seen, where,
the date and time) and this table together; a correction is added to the source, not
written over it.

## 3a. Supplier classes and supply tiers (`contracts/types.py`)

| Class | Meaning | Gateway side | Behind a miner |
|---|---|---|---|
| `maker` | the model's own lab, called directly | `direct` | `direct` |
| `cloud` | a cloud running the model under its maker's name (Bedrock, Vertex AI) | `direct` | `direct` |
| `host` | runs open-weight models under its own name (DeepInfra) | `direct` | `direct` |
| `attested_host` | a host whose attestation is verified (Tinfoil) | `direct` | `direct` |
| `aggregator` | routes to other companies' endpoints (OpenRouter gateway-side, the pinned one; Venice gateway-side since 2026-12-09; RedPill, NEAR AI) | `direct` | `all` |
| `reseller` | resells someone else's accounts (Straitly, CheaperInference) | `all` | `all` |
| `marketplace` | independent operators or other people's keys behind one API (Engy, Chutes, MoonMath, SayGM, OpenRouter behind a miner) | `all` | `all` |
| `miner` | a relay; the behind-a-miner tier of its `upstream_class` | | |

- `SUPPLY_TIERS` (one table of `Tiers(gateway, behind_miner)`) is the only place this
  mapping lives; `TIER_NEEDED` (gateway side) is derived from it, and `tier_needed(route)`
  and `TrustTier.admits(route)` read it, using the behind-a-miner column for a miner route.
  `direct` is "Direct only" (every account's default), `all` is "Best price". Behind a
  miner only makers, clouds, hosts and attested hosts are "Direct only" (relay/clouds
  0980f2f): an aggregator behind a miner is one more party the gateway cannot see. The
  gateway's own pinned aggregator stays "Direct only". The board and the price feed show
  each route's tier from this table (`tier_needed`).
- `SupplierRoute.upstream_class` is set on miner routes only: the class of the upstream the
  relay calls for the route's provider, from the approved relay upstream list
  (`ProbePlan.class_for`). A provider the list does not name, or a miner route with no
  upstream class, is judged as `reseller` (`UNKNOWN_UPSTREAM_CLASS`). A bare `miner` class
  passed to `admits` is judged the same way.
- Mapping of old values: none needed. The old names (`maker`, `cloud`, `attested_host`,
  `aggregator`, `reseller`, `miner`) are unchanged; stored journal rows, snapshots and parity
  records keep loading. Two behaviours changed on purpose: a miner route is no longer
  admitted to `direct` because its class is `miner` (it needs a known non-reselling
  upstream). Engy and Chutes are `marketplace` (relay/clouds 0980f2f; they were `host`
  before), so as gateway-side suppliers they now need "Best price" and the owner's written
  permission. (Both on since 2026-12-09: Chutes as a `marketplace`, Best price only; Venice
  as an `aggregator`, see 3b "Zero retention by supplier policy".)
- The answer's `fugal.meta` gains `upstream_class` and `supply_tier` (WEB_CONTRACT.md).

## 3b. Per-key settings, the supplier list and the settle detail (site redesign, 2026-12)

**Since 2026-12-14 (launch gate 11) presets are removed.** A buyer chooses who serves per
API key: `Principal.allowed_suppliers`, the key's supplier allow list (below, "Supplier list
per key"). The preset text that follows, down to "Per-key settings", is kept as the record
of 2026-12-02 to 2026-12-14; where it says a preset selects or refuses something, read the
supplier list instead. What survives of it: the route properties (`attested`, `zdr`,
`zdr_request`, the attested connection), computed as described, and the zero-retention class
whitelist (`ZDR_CLASSES`, `zdr_admits_class`), both used only by internal selections
(`SelectionInput.need_attested` / `need_zdr`, which no buyer input sets).

**Supplier list per key** (2026-12-14). `api_keys.allowed_suppliers` (`text[]`, read with
`FUGAL_GATEWAY_KEY_SUPPLIERS=1`, which needs `FUGAL_GATEWAY_KEY_SETTINGS=1`;
docs/migrations/2026-12-14-key-suppliers.sql): NULL is every supplier (the default; a
supplier added later is included); a list is exactly those supplier ids (the catalogue's
`supplier_id`; a supplier added later is not included); an empty list means none, never
"every supplier"; a malformed value fails the lookup closed (503). A site session or a hotkey
may use every supplier. Every buyer request is selected under the `all` tier with
`SelectionInput.allow_suppliers` set to the key's list: the selector drops every route whose
supplier is not listed, the pinned route included (its supplier is `openrouter`), and the
answer handler drops them again. Order and fallback are section 3's: the first allowed route
serves; a later route of the SAME selection (same model, allowed supplier) may serve only if
it failed before any byte. When no route is left and the list is the reason (with every
circuit closed, every supplier allowed would give a route and the list still none), the
request is refused **400 `invalid_request_error`, code `no_allowed_supplier`** before any
supplier is called and before anything is reserved, journalled or billed. Allowed routes
that exist but are failing are an outage: the usual 503. For `fugal/auto` the refusal comes
before the router's pass when no pick could be served (`DefaultSelector.router_could_serve`
with `allow_suppliers`: the pinned supplier not listed, and no parity record in the index and
vetted supply off, or no candidate of an allowed supplier), and after it otherwise.
`X-Fugal-Preset: best` and `X-Fugal-Supply: all` are accepted without effect; any other
value of either is **400 `preset_removed`** (a buyer who asked for a narrower supply is never
served wider). `X-Fugal-Providers` still narrows a single request and never widens the key's
list.

A **preset** was what a buyer asked of supply (2026-12-02 to 2026-12-14). `contracts.Preset`
(removed):

| Preset | Tier (section 3a) | Every serving route must also be |
|---|---|---|
| `best` ("Best price") | `all` | (nothing more) |
| `direct` ("Direct only") | `direct` | (nothing more) |
| `verified` | `all` | `attested` |
| `zdr` ("Zero retention") | `all` | `zdr`, and of a whitelisted class (below) |

`verified` and `zdr` stand on `all` because they promise a property. **Since 2026-12-05 a
preset is also a whitelist of supplier classes** (owner decision; `contracts.PRESET_CLASSES`,
read in one place, `Selector.refusal`): Best price and Verified take every class; Direct only
takes the classes its tier admits; **Zero retention takes only maker, cloud, host,
attested_host and the pinned aggregator** (the classes that call a model's own endpoint or
the operator's own aggregator account), never a reseller or a marketplace, even one called
with retention off or that confirms it per request: a middleman that keeps nothing still
sees the request. A miner route is judged by its upstream's class in the BEHIND-A-MINER column of
`SUPPLY_TIERS` (`PRESET_CLASSES_BEHIND_MINER`, 2026-12-05 review finding D: an aggregator
behind a miner is the miner's own account and is not admitted; unknown counts as a
reseller), and still needs its own `zdr` (an attested relay whose upstream reports logging
off): nothing is widened. Cheaper Inference (a reseller) and Engy (a marketplace) serve Best
price only; since 2026-12-05 the gateway's own aggregator account serves Zero retention on
its zero-data-retention endpoints (`SupplierRoute.zdr_request`, below), for seven products
in the production catalog.

**Route properties**, computed once where routes are built (never per request):

- `SupplierRoute.attested`: always true for `attested_host` (set by the type itself); for a
  miner route true when the serving process runs with real attestation
  (`FUGAL_GATEWAY_ATTESTATION=real`; every worker in a snapshot is ACTIVE, and active needs
  a fresh attestation). Never true under mock attestation. For any other class, true only
  for a **gateway-side supplier the gateway verifies itself**: its suppliers-file entry
  declares `attestation` as one of `SUPPLIER_ATTESTATIONS` (today `saygm-tdx`), and the
  gateway's own check of that supplier succeeded less than 15 minutes ago
  (`fugal_gateway/attest/`, docs/SAYGM_ATTESTATION.md); or (2026-12-15) a Venice route to
  an `e2ee-*` model, `attested_by: "venice-e2ee"`, while the check of that model's TEE key
  is under 15 minutes old (docs/VENICE_E2EE.md; the route is not offered otherwise, and its
  prompts are encrypted to that key, so no pinned connection is needed). Such a route carries
  `attested_by` (the check's name); the type refuses `attested` on these classes without
  it. The property follows the check's status file, not a request.
  - **The connection.** A request whose preset needs an attested route
    (`UpstreamRequest.need_attested`, set for `verified`) is sent to such a supplier only
    over the connection pinned to the TLS key the check verified; it fails closed (the
    route attempt fails and the next route is tried) if that key is not presented. Every
    other preset uses the supplier's normal connection and is never affected by the
    attestation state (a stale or failed check, a renewed certificate, a new image).
  - **Owner decision (2026-12-03), and the public definition.** SayGM counts as Verified
    under: "the supplier's gateway runs a measured program inside a TEE, and we check its
    attestation before sending; the code is the supplier's own; model makers aren't
    attested".
- `SupplierRoute.zdr_request` (2026-12-05, additive): an AGGREGATOR route (catalog
  `zdr_endpoints: true`) that restricts every call itself to the aggregator's
  zero-data-retention endpoints: the OpenRouter adapter adds `provider: {"zdr": true,
  "data_collection": "deny"}` in its request construction, over anything the request's
  extra holds, so no retry, stream, tools request or the Anthropic-format path can drop it.
  Since the review of 571799e it also serves ONLY on a fresh good reading of the
  zero-retention watch (`suppliers/zdr_watch.py`), which sets its `provider.only` (fails
  closed). Since the review of 92660d3 that is checked again at call time, before the call
  and before each retry (`_declined_now`): a route the current reading no longer keeps is
  declined with `MSG_NO_ZDR_ENDPOINT` (with none left, 400 `no_route_for_preset`), and
  `provider.only` is always the current reading's list, never the catalog's
  `zdr_providers` (which is only the watch's allow-list) and never empty. Such a route is `zdr` and serves the Zero retention preset only (`Selector.refusal`); an
  aggregator 404 on it (no zero-retention endpoint for the model now) declines the route
  (`MSG_NO_ZDR_ENDPOINT`: the next route is tried, nothing marked) and, with none left, is
  400 `no_route_for_preset`. The aggregator's answer carries nothing that proves the
  restriction was honoured, so `zero_retention_refuted` cannot fire for it.
- **A plain aggregator route** (2026-12-07, review 8; a catalog OpenRouter route that is
  neither `zdr_request` nor a router pick's pinned call): every call it makes sends
  `provider.ignore` with the providers on `suppliers/openrouter.py` `NEVER_PROVIDERS`
  (`chutes`, `venice`: bought from directly since 2026-12-09, so OpenRouter must not also
  route to them; until then owner decision 3 of 2026-12-07 kept them out as "not
  suppliers"), added in the adapter's request
  construction over anything the request's extra holds, as the zero-retention restriction
  is. The zero-retention watch never keeps one of them in a route's `provider.only`. Every
  such call also sends `provider.max_price` (`prompt`, `completion`: USD per million tokens)
  at the product's official row in force at the call, its base tier (the row the
  zero-retention watch compares against; `FUGAL_GATEWAY_OPENROUTER_MAX_PRICE=0` turns only
  this off). A route without an official row is declined, never sent unlimited. An
  aggregator 404 on such a call (no endpoint at or under the limit) declines the route
  (`MSG_NO_ENDPOINT_AT_PRICE`, `ErrorKind.SKIP`: nothing billed, the next route tried,
  nothing marked); with none left the buyer gets 503 `MSG_UNAVAILABLE`. A router pick's
  pinned call (2026-12-29) gets no ignore list (its provider order is the scored call) but
  does send `provider.max_price`: the pick's bill cap (section 4, `router_cap`) at its base
  tier, so the call never costs more than it can bill; its 404 is handled the same way.
- **Zero retention by supplier policy** (2026-12-10, additive): catalog `zdr_endpoints: true`
  on an aggregator route of a supplier OTHER than OpenRouter (today: Venice's two models its
  public list marks `model_spec.privacy: "private"`, which Venice runs itself and states it
  keeps nothing of) makes the route `zdr` but NOT `zdr_request`: nothing is added to the
  request, no watch reads anything, and the route serves every preset its class admits
  (Best price, Direct only, Zero retention). The claim rests on the supplier's published
  policy alone, which the gateway cannot inspect, the same kind of limit as OpenRouter's
  zero-retention endpoints (where the allow-list and the served-host check narrow it).
  Venice's "anonymized" models (passed on to the maker) carry no flag and are never `zdr`.
  Proposed, not built: a per-route `zdr_basis` ("request flag", "allow-list + watch",
  "supplier policy") so the feed can say which.
- `SupplierRoute.zdr`: a gateway-side supplier whose request rules force a zero-retention
  flag on every call (`suppliers.rules.forces_zdr`: `zdr: true`, or `zdr: true` inside
  `provider`; `store: false` and `provider.data_collection: "deny"` do NOT count); a miner
  route when its relay is attested (as above) AND either the relay reports the provider's
  logging `verified_off` for that model, or the approved upstream list forces such a flag
  for that provider.

**Which preset a request gets.** Precedence: the `X-Fugal-Preset` header
(`best|direct|verified|zdr`; any other value is a 400), then `X-Fugal-Supply` (`direct` ->
`direct`, `all` -> `best`; still accepted), then the API key's own preset (with
`FUGAL_GATEWAY_KEY_SETTINGS=1`), then `FUGAL_GATEWAY_DEFAULT_PRESET` (default `best`;
`direct` is the rollback). The answer's `meta.preset` says which applied; the journal's
`principal_tier` records its tier.

**A `verified` or `zdr` key is a ceiling** (lead's decision, 2026-12-02). A request with such
a key may name, by `X-Fugal-Preset` or `X-Fugal-Supply`, only the key's own preset or `zdr`;
anything wider is refused **403 `permission_error`, code `preset_not_allowed`**, before any
supplier is called. A key whose preset is `best`, `direct` or null stays overridable by
header.

**Selection.** The preset's tier is `SelectionInput.tier`; `need_attested` / `need_zdr` drop
every route without the property (`DefaultSelector.refusal`). Router picks keep section 3's
rule exactly (the pinned call, or a parity-approved route); a preset only narrows it, and the
pinned OpenRouter call is neither attested nor zdr. When a CHOSEN preset (a header, or
the key's own) leaves no route, and with every circuit closed `best` would have a route
while that preset still has none, the request is refused **400 `invalid_request_error`,
code `no_route_for_preset`**, naming the preset and the model, before any supplier is
called. For `fugal/auto` both this refusal and the key ceiling's 403 are decided BEFORE the
router's pass whenever the pick cannot matter (2026-12-05, review finding F;
`DefaultSelector.router_could_serve`: Verified or Zero retention with no parity record in
the index and vetted supply off, or no route of any model meeting the preset), and after
it otherwise. A preset whose routes exist but are only failing (open circuit, saturated) is an
outage: the usual 503, which clients retry. The gateway's default preset is never blamed:
with no header and no key preset the answers are exactly as before presets (503). Never a
silent fallback.

**Per-key settings** (`FUGAL_GATEWAY_KEY_SETTINGS=1`; off until Supabase `api_keys` has the
columns): the key lookup also reads (since 2026-12-14 no longer `preset`; with
`FUGAL_GATEWAY_KEY_SUPPLIERS=1` also `allowed_suppliers`, above) `spend_limit_micro`
(null: no limit), `spent_micro` and `spent_month` into `Principal`. Limits are **monthly**
(owner's decision, 2026-12-02; reset 00:00 UTC on the 1st): `spent_month` is the first day
of the UTC month the counter belongs to, and the spend counts only when that is the current
month (`settle_request` resets the counter at the first settlement of a new month); a
counter from an earlier month is taken as 0, and a null `spent_month` as the current month
(conservative). A value it does not know fails closed (503, the lookup is unusable), never
"default". A key whose spend this month `>= spend_limit_micro`
is refused **402 `insufficient_credit`, code `key_limit_reached`** right after
authentication. The limit is soft by up to the 10 s cache and the requests already running:
`spent_micro` is what Supabase had settled when the key was read.
`GET /v1/key` (2026-12-14) reports the sending key's name, this month's spend, its limit and
what is left, read fresh, with the account's balance less what its running requests hold
(WEB_CONTRACT "GET /v1/key").

**Settle detail** (`FUGAL_GATEWAY_SETTLE_DETAIL=1`; off until `settle_request` takes the
parameters): the settler builds `billing.supabase.SettleInfo` from the journal row alone (so
a replay sends the same) and `settle_request` gets `p_key_id` (null for a session),
`p_model` (the router's entry id, else the product id), `p_supplier` (`labels.served_by`: a
company name, a class description when the supplier has none in `labels.COMPANY_NAMES`, or
"Independent operator (TEE)" plus " via <company>" for a miner; never a supplier id, route
id or hotkey; null when the class is unknown), `p_supplier_class`, `p_input_tokens`,
`p_output_tokens`. A stake-tier settlement (`credits.rpc.settle_stake`) calls the same
`settle_request` and carries the same detail. A detail that cannot be built leaves the row
USAGE_KNOWN for the reconciler (the key's spend is never dropped). When the function answers
DETAIL `bad_key` (the key is no longer the user's: deleted since the request was served),
the settlement is retried once without the key: the request was served and is billed; only
that key's spend counter misses it. `FUGAL_GATEWAY_KEY_SETTINGS=1` without
`FUGAL_GATEWAY_SETTLE_DETAIL=1` refuses to start: limits would be checked against a spend
that never grows.

**Usage detail** (`FUGAL_GATEWAY_USAGE_DETAIL=1`, default off; 2026-12-05): after billing has
confirmed a settlement, the settler sends `record_settlement_detail(p_ref, p_user,
p_detail jsonb)` in the background (`ledger.settle.settlement_detail`, from the journal row
alone; keys and SQL in docs/WEB_CONTRACT.md "Usage detail"). Non-money and best effort: a
404 from an older web database is logged once and paused 10 minutes, any failure is
dropped, and nothing about the settlement, the answer or a retry depends on it.
`settle_request`'s parameters are unchanged.

## 3. Selection (`Selector.select`)

- **Auto product.** Only the pinned route (OpenRouter with the entry's `provider.order`),
  plus any route holding a passing, signature-verified parity record for
  `pick.request_sha256`. Never a different model. A model id the catalog does not list is
  refused 404 `model_not_found` before any pick, reservation or supplier call (since
  2026-12-05), with `error.suggestion` when exactly one listed id is obviously meant (a lab
  prefix added, a difference in case, an `@effort` suffix on a listed base id), unless
  `FUGAL_GATEWAY_UNKNOWN_MODEL=auto`, which serves it as this product with the response
  header `X-Fugal-Model-Fallback: router`. A missing or empty `model` is this product; the
  retired ids `openfugu/auto` and `fugu2` are always the 404, naming `fugal/auto`. A record may name a miner route (the record
  signs the route's upstream host, its provider's host in the approved upstream list); the
  pick is then served by that miner and charged by section 4 (tested end to end with a
  fixture record in `tests/integration/test_router_pick_on_a_miner.py`). A miner route also
  needs its price at or below the entry's menu price on every rate and a relay path that
  carries every setting of the entry's pinned request (`suppliers/carry.py`; no `reasoning`
  today). The parity tool tests a miner route through a gateway (`docs/PARITY.md`, "Testing
  a miner route").
  **Vetted suppliers** (owner decision 2026-12-03; `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY=1`,
  default off): a route of a gateway-side supplier (not a miner, not the pinned aggregator)
  for the picked model may also serve the pick without a parity record when (a) the
  supplier is vetted: on, and its suppliers entry says `verified_against_real_api: true`
  (supplier-test and `--all` passed; a supplier serving only by
  `FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS` is not vetted); (b) its price row is at or below
  the entry's menu price on every rate; (c) it carries every setting of the entry's pinned
  request unchanged (`pick_carry_problems`: the entry's reasoning setting must be explicit
  and carried by the supplier's one reasoning rule, change log above; the entry's OpenRouter
  `provider` routing is not a model setting and is not sent). The vetting (written permission, the live tests, per-answer model echo and
  receipt checks, attestation where declared) stands in for the per-model parity test for
  these suppliers. The request's preset applies as to every route (Direct only never reaches
  a reseller or marketplace; Zero retention only `zdr` routes of a whitelisted class (section
  3b); Verified only attested
  ones). The selection is re-checked where the call is made, ordered by expected charge, and
  the pinned call stays as the last fallback: a refusal on any non-pinned route falls
  through to it while it remains. The router still scores on list prices:
  `p_solve`, `ranked` and `scores_are_odds` are the router's own, for the model, not for
  the supplier; `served_by` names who served. **Vetted miners** (owner decision 2026-12-29;
  `FUGAL_GATEWAY_ROUTER_MINER_SUPPLY=1` with the vetted switch, default off;
  `DefaultSelector.vetted_miner_ok`): a miner route of the picked model (an attested relay
  on the approved list, through an accepted provider) may serve the pick without a parity
  record when (a) its price row, the miner's offer, is at or below the pick's bill cap
  (section 4, `router_cap`) on every rate, and (b) its relay path carries every setting of
  the entry's pinned request but its OpenRouter `provider` routing, which is not sent
  (`pick_carry_problems` on the fields less `provider`; the entry's reasoning setting must
  be one the relay's upstream entry documents). Health, the ramp, the flaky/slow rule, the
  request's preset and the order by expected charge apply as to every miner route; the
  pinned call stays the last fallback, and the pick is billed as any miner answer (section
  4: the miner's price, under the cap). A miner route holding a parity record keeps the
  parity rule above, its provider order included. Known limit: a miner's relay need not call
  the host the router scored (the same model, maybe another provider or quantisation); the
  vetting is the relay attestation, the approved upstream list and the per-answer receipt,
  not a per-entry equivalence test.
  **`scores_are_odds`** (2026-12-04) is the gateway's rule, not the router's word alone
  (`selection/scores.py`): true only when the router says so AND the head is a research
  head or a subnet head of protocol 3 or 4; false for protocol 5 (a head judged on its real
  picks, whose numbers only order the models) and for anything else. It applies to
  `RouterPick.scores_are_odds`, the `route` event, `meta`, `POST /v1/route` and `/health`.
  When false, `POST /v1/route` publishes no `p_solve` (null, rows without it); `utility`
  stays; and (2026-12-05) an answer's `meta.p_solve` and its `route` event's `p_solve` are
  null too. Nothing about picks, billing or selection reads `p_solve`.
- **Named model.** Every route for the product, miner routes included when miner supply is
  on and the request holds the reservation of section 2a.
- **Always dropped:** routes the trust tier does not admit (section 3a: `direct` excludes
  `reseller`, `marketplace`, and miner routes whose upstream is either or unknown), routes
  without the preset's property (section 3b: not `attested` for `verified`, not `zdr` for
  `zdr`),
  routes outside the buyer's `X-Fugal-Providers` list, routes missing a needed capability,
  unhealthy routes, and miner routes for a free-tier request.
- **Health.** A supplier failure (5xx, transport, or an upstream 401/402/403: our account
  there) counts against the route's circuit (3 in a row open it for a 30 s cool-down); an
  upstream 429 marks it saturated (sorted last). An upstream 400, 404, 413 or 422 is the
  buyer's request being refused: a 400 to the buyer with a fixed message, no fallback, no
  penalty, **except** from a gateway-side `marketplace`, `reseller` or `host`
  (`ROUTE_REJECT_CLASSES`), and from a miner relay's provider, where it may be the route's
  fault (its model id, a parameter it alone does not take): ONE other route is tried with
  the same request. If that one refuses too, the buyer gets the 400 and nothing is marked;
  if it serves, the refusing route is counted as failed on its circuit (a miner: a journal
  anomaly). Makers, clouds, attested hosts and the pinned aggregator keep the plain rule.
- **Model echo.** On `marketplace` and `reseller` routes (and miner routes) the model the
  upstream reports must match the one asked for (section 7's tolerance), whatever
  `FUGAL_GATEWAY_ENFORCE_MODEL_ECHO` says; on marketplace and reseller routes it is checked
  before the first byte reaches the buyer. A mismatch is not billed as the product (policy
  `model_mismatch`, our cost recorded), counts against the route, and the next route serves
  if no byte was sent. Other classes: logged and counted, billed, unless the variable is `1`.
- **Unverified suppliers.** A gateway-side supplier that reports its own cost (`cost.mode:
  reported`) is off while its suppliers-file entry says `verified_against_real_api: false`,
  unless its id is in `FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS`; it offers no route.
- **Attested connection.** A Verified attempt on a route the gateway attests itself
  (`attested_by`, section 3b) whose pinned connection is not available is skipped
  (`MSG_NOT_ATTESTED`): the next route is tried and neither the route's nor the supplier's
  circuit is marked, since the other presets share them. With no route left it is an outage:
  503 `MSG_UNAVAILABLE` (retryable), never the 400 of a request no route can carry.
- **Supplier receipts.** A supplier whose entry names a `receipt` kind (Cheaper Inference:
  `cheaper_inference`, `suppliers/receipts.py`) ends each stream with a receipt event, never
  forwarded to the buyer. A FINAL receipt carries promises: `requested_model` names the
  route's model (`model_matches`), `techniques` empty, null or absent, and on a `zdr` route
  `billing.zero_data_retention` true. A broken promise: the answer is not billed (policy
  `receipt_rejected`, our cost recorded, anomaly `receipt_rejected`) and counts against the
  route's circuit. A broken zero-retention promise also takes every route of that supplier out
  of `zdr` at once and across restarts (`FUGAL_GATEWAY_ZDR_STATE`, default
  `zdr_refuted.json` beside the journal; cleared only by `fugal-gateway zdr-refuted clear
  <id>` and a restart), and the buyer's answer carries `meta.zero_retention_refuted: true`.
- **Supplier circuit.** A gateway-side supplier (not a miner, not the pinned aggregator)
  that fails five times in a row on any of its routes, or has no key, is skipped for every
  product it offers until its 30 s cooldown ends.
- **Miners.** Keep each worker's cheapest route; one lottery entry per worker.
- **Order.** Cheapest expected charge first, computed with the same policy and per-class
  markup as the bill. For a named request carrying prompt-cache markers on a model whose
  maker caches by marker (`SelectionInput.cache_markers`, 2026-12-05), routes whose wire
  carries the markers come first and routes that would drop them after, each group
  cheapest first (docs/WEB_CONTRACT.md "Prompt caching" has the arithmetic). Ties: class order (maker, cloud, attested_host, host, aggregator,
  miner, reseller, marketplace), then route id; miner workers tied with each other are
  shuffled uniformly (the lottery). Position 0 is called.
- **Fallback.** A later route may be tried only if the first failed before any byte
  reached the buyer, and not because the buyer's request was refused (the one route-rejected
  fallback above excepted). For the auto product the fallbacks are the other parity-approved
  routes, then the pinned route last; never a different model. **Every fallback, of any
  kind, is a later route of the same selection**, made under the API key's supplier list
  (since 2026-12-14; under the request's preset before): a request falls back only to
  another route of the same model from a supplier its key allows (tested in
  `tests/app/test_key_supplier_fallback.py`).

Buyer headers: `X-Fugal-Providers: <class or supplier id, comma separated>` (narrows one
request; never widens the key's list). `X-Fugal-Preset` and `X-Fugal-Supply` were removed on
2026-12-14 (section 3b: `best` / `all` accepted without effect, anything else 400
`preset_removed`).

## 4. Pricing (`Charge`)

| Policy | Applies to | Supplier cost | Buyer charge | Miner earning |
|---|---|---|---|---|
| `free` | free-tier requests | as below | 0 | 0 (never routed to miners) |
| `legacy_margin` | aggregator routes | reported cost | `buyer(ceil(cost x margin))`, margin 1.4 by default | 0 |
| `market` | maker, cloud, host, attested_host, reseller, marketplace routes | reported or priced | `buyer(min(retail(usage), ceil(cost x (1 + markup))))` | 0 |
| `market` | miner routes | `price(retail less discount, usage)`; for a product whose prompt caching is not `automatic`, with no cache-write rate (a write at the discounted input rate; every relay request has its cache markers stripped) | `buyer(min(retail(usage), ceil(earn x (1 + markup))))` | equals the supplier cost |

**Rule 2, the demand fee** (tokenomics v8, owner-approved 2026-12-19; `billing/demand_fee.py`).
`buyer(b)` is `b` on every tier but `paid` (the stake tier pays `b`: one price per request,
whatever part an allowance paid). On the `paid` tier (card credit and hotkey wallets):
`b' + max(0, floor(FUGAL_FEE_CEILING_BPS / 10000 x u x (retail(usage) - b')))`, where `b'` is
`b`, or for a card-funded request (a user, not a hotkey wallet) `min(retail(usage),
ceil(b / (1 - FUGAL_CARD_FEE_BPS / 10000)))` but never below `b`; with no official price the
fee is 0. `u` (0 to 1, parts per billion) is the value the request was admitted with,
recorded in the journal's `demand_u_ppb` (section 5); 0, or the switch
`FUGAL_GATEWAY_DEMAND_FEE` off, gives `buyer(b) = b`. The fee is never negative, never lifts
a bill above `max(b, retail(usage))`, and is never part of a miner earning. Defaults:
`FUGAL_FEE_CEILING_BPS` 5000, `FUGAL_CARD_FEE_BPS` 0. The policy names are unchanged.

`markup` is per class: `FUGAL_BILL_MARKUP_BP` (default 500 basis points) unless
`FUGAL_BILL_MARKUP_BP_BY_CLASS` names the class (`aggregator`, `miner`, `maker`, `cloud`,
`host`, `attested_host`, `reseller`, `marketplace`; zero allowed). A negative markup is
refused at start-up. Aggregator routes (OpenRouter: the router's pinned call and named-model
fallbacks) are `legacy_margin` by default; `FUGAL_PRICING_POLICY=aggregator=market` puts them
on the market rule, capped at the official price (since 2026-12-05 a router pick's cap is
`billing.pricing.router_cap`: the catalog's official retail row for the picked model, in
force at the time, when there is one (2026-12-29; from 2026-12-05 until then combined per
token class with the entry's menu price, the lower winning); a model the catalog does not
price is capped at its menu rates with cache reads at 0. So the OFFICIAL PRICE of a router
answer, what it is capped and held at, is the catalog's row for the picked model (a named
product's retail or its `official_rows` entry); for a model listed in `official_exceptions`
(no row) exactly the router's listed price for the model it picked, cache reads at 0
(2026-12-06). Above a catalog row's long-context threshold the cap is the maker's
long-context rates (`retail.long_context`). The pinned call sends the same cap's base tier
as `provider.max_price` (section 3). A pick with neither cannot be reserved and
is never served, and a market charge with no
official price raises rather than bill uncapped). The two production settings are
`deploy/env/pricing.cutover-day.env` (cost x 1.4, uncapped) and
`deploy/env/pricing.market-2026-11-28.env` (the owner's pricing). **Since 2026-12-05 `serve`
refuses to start when any route with an official price would bill under `legacy_margin`**
(`billing.pricing.uncapped_routes`), unless `FUGAL_GATEWAY_ALLOW_UNCAPPED=1`; then the
public `/health` says `price_cap: false` and the operator view lists a problem. **A capped
bill never rounds above its cap**: `money.pico_to_micro_charge(bill, cap)` rounds up but not
past the official price (`journal.billed_micro`, the settlement, the answer's `charge` and
`X-Fugal-Charge-USD` alike); the platform gives up less than a microdollar. The answer's
`meta.charge` and `X-Fugal-Charge-USD` show the bill; `meta.cost` and `X-Fugal-Cost-USD`
stay the supplier cost. **Invariant, at
every markup including zero:** on a miner route `bill >= miner earning`, so the collected
amount always covers the effective earning. For a miner route the "cost" is the miner's
earning: no dollars leave the gateway; the earning is paid in alpha through the epoch
artifact.

**A miner earns only on dollars actually collected.** `miner_earn_pico` above is what the
miner earns if the buyer pays the whole bill; it is never more than the bill (the journal
refuses a row where it is). What the epoch artifact pays is the *effective* earning,
`floor(miner_earn_pico * collected_micro / bill_micro)`, where `collected_micro` is the
part of the bill billing actually collected (section 5). A request billing refused for
good (REJECTED) or that produced no usage (ABANDONED) earns nothing. A miner route is
selected only for a request that holds a reservation covering its worst-case charge
(the per-account exposure check), so an honest miner is not handed work that then goes
unpaid. (Since the review of ba2fb42 that reservation is the full worst case for every
request; before, for a router request without `max_tokens`, it was a statistical bound, and
an answer past it could be partly collected and the earning scaled.)

**The promo bonus** (owner decision 2026-12-23; `finalizer/promo.py`; off by default). For
the epochs named by `FUGAL_GATEWAY_MINER_PROMO_BONUS` (`<bp>:<first epoch>:<last epoch>`,
both included, at most 2000 bp, never without a last epoch) the epoch artifact pays a
qualifying request `effective + floor(effective * bonus_bp / 10000)` picodollars. A run is
at most 600 epochs. **The standing bonus** (owner decision 2026-12-29;
`FUGAL_GATEWAY_MINER_STANDING_BONUS`, `<bp>:<first epoch>`, at most 2000 bp, no last epoch)
sets `bonus_bp` for every epoch from its first epoch on that the promo run does not cover;
in a promo epoch the promo's bp is used instead (the two never add). Everything below holds
for it as written for the promo bonus. A request qualifies when an account that has bought credit paid its
whole bill from its credit balance: the row is SETTLED on the paid tier with
`purchased_ever` 1, no part came from a lock allowance (`stake_micro` absent or 0), and
`collected_micro == bill_micro >= 500` ($0.0005). A request paid from a lock allowance, one
from an account that has never bought credit, and one the buyer's credit did not cover earn
the effective earning and no more. `purchased_ever` is about the account, not the dollars:
once an account has bought credit, starter credit it still holds cannot be told from what
it bought, so a request paid from it qualifies. **This is the one exception to "the
collected amount covers the earning":** the bonus is not collected from anyone. It is paid
in alpha from the epoch's miner pool (section 8), which is why the weights' denominator
bounds it: with every earning carrying it, at most `bonus_bp / (10000 + bonus_bp)` of the
pool is bonus. While the pool is not full, the bonus is alpha that would have burned; once
it is full, it comes out of the share of earnings that carry no bonus. `miner_earn_pico`,
the bill, the journal's `miner_earn_pico <= bill_pico` rule, the buyer's price and the tier
caps are unchanged; the bonus exists only where an epoch's ledger is built, and in the pool
gate's count of the rows not yet in a ledger. The lockers'/buyers' split of an epoch's
earnings (`payer_split`, the lock records, the demand measure `u`) leaves the bonus out, so
those two parts sum to the ledger's total less the bonus.

**A reply that says it cost nothing bills nothing** (rule of 2026-11-29, settled by a real
lookup; narrowed the same day after review). The shape: the supplier's ONLY usage frame
reads prompt 0, completion 0, cost 0. OpenRouter's own generation record for such replies
shows native prompt 0, native completion 0, `total_cost` 0 and `upstream_inference_cost` 0
(the control reply on the same run: 23/20 and a real cost); the account was not charged.
The rule, narrow and explicit:

- **What an explicit zero report is** (`suppliers/base.py` `explicit_zero_report`; read on
  the OpenAI-shaped wire, numbers read from the raw bytes as decimals). A usage frame in
  which:
  - input and output are given as 0: at least one field of each pair
    (`prompt_tokens`/`input_tokens`, `completion_tokens`/`output_tokens`) is present as the
    integer 0, and every alias present is 0 (`{prompt_tokens: 0, input_tokens: 7}` is not a
    zero: every alias is read, not the first one present);
  - every numeric field of the usage object, at any depth, is zero: `total_tokens`,
    reasoning counts, cached, cache-read and cache-creation tokens, image and audio tokens,
    and every cost field (`cost_details.upstream_inference_cost` and the rest); a token or
    cost field given as text must be decimal text equal to zero;
  - every cost field anywhere else in the frame is zero too;
  - an explicit `cost` of exactly zero is given (an upstream that reports its cost per
    call).

  So `total_tokens: 500`, `reasoning_tokens: 107`, `cached_tokens: 5`, `image_tokens: 4`,
  or a BYOK frame with `cost` 0 but `upstream_inference_cost` 0.0021, beside zero counts,
  is NOT an explicit zero: it falls under the last bullet. No other frame may report
  anything either (no credible frame, no output count, no total).
- **Content** is text, a tool call, or reasoning the upstream streamed (`delta.reasoning`
  and the like on the OpenAI wire, `thinking_delta` on the Anthropic wire). Reasoning is
  never relayed to the buyer, but it is work done, so it counts as content for this rule
  (both endpoints, streaming and not: the gateway always streams from the upstream). One
  exception, below: on a miner route reasoning alone does not make the anomaly.
- **Failures are decided first.** A model echo mismatch (when enforced), an answer not
  delivered (the buyer is sent an error instead of the answer) and a miner verdict route's
  stream that did not complete keep their own policies (`model_mismatch`, `not_delivered`,
  `stream_cut`) even with an explicit zero report, so they still count against a miner
  (`served_outcome` False). Nobody pays in any of them; a non-miner's cost is kept.
- **An error after the zero frame.** With no content the rule does not apply: the call is
  estimated (`usage_not_credible`) and, the buyer getting the error, booked `not_delivered`
  with the estimate kept as our cost. With content it is the anomaly below: streamed text
  that reached the buyer, then the zero frame, then an error, on a non-miner route, bills
  the buyer 0 and keeps the estimated cost (`supplier_zero_with_content`; before the rule,
  at 124f1aa, the buyer paid the estimate); not streamed, the buyer gets the error and the
  row is `not_delivered`, again 0 to the buyer and the estimate kept.
- **Explicit zero report, no content, no error: settled at zero.** No charge, no earning,
  no anomaly, no fault. The journal row is 0 in / 0 out, cost 0 (reported), not estimated,
  policy `supplier_reported_nothing_used` (request log `settled_zero`); for a miner
  `served_outcome` is None (neither served nor failed, no strike). The buyer sees the
  provider's finish reason and an empty answer, as before.
- **Miner route, reasoning only, then an explicit zero report, no error: settled at zero
  the same way** (`supplier_reported_nothing_used`, `served_outcome` None, no fault, no
  strike toward suspension; the miner earns 0, the buyer pays 0). It is the upstream's
  glitch (OpenRouter sends this shape, 2026-11-29), not the worker's. No health or circuit
  mark of either kind, as for every nothing-used reply: not a failure, and not a success
  that would clear the route's failure streak and keep it in selection.
- **Explicit zero report WITH content: the supplier's anomaly** (policy
  `supplier_zero_with_content`, request log `zero_with_content`, `/health` anomaly). Such a
  report cannot be true, and the rule must not let a supplier serve for free claims. The
  buyer is billed 0 on every route.
  - *Non-miner route* (text, a tool call or reasoning): our cost to the supplier is the
    relay's estimate (input from the prompt, output from what was counted, reasoning
    included, at most the cap), kept on the row with `estimated` = 1 and cost source
    `estimated`, and the request log also carries `usage_not_credible`: the loss we may
    owe, as `not_delivered` records it.
  - *Miner route* (text or a tool call): the row is 0 in / 0 out, cost 0, no earning (a
    miner's cost is its earning). It is the worker's fault: `served_outcome` False, its
    circuit is marked, and the row counts toward suspension (`STREAM_CUT_SUSPEND` such rows
    or relay cuts in a row, no served request between, suspend it with that reason).
- **The upstream ended in its own error with an explicit zero report** (2026-12-15). Finish
  reason `error` and an explicit zero frame, with no error of the stream's own (OpenRouter after
  Google's RECITATION filter stops an answer part way: the text it had, the error chunk, the zero
  frame, `[DONE]`; it bills nothing): an ordinary failed request whatever content came first.
  Settled at zero as `supplier_reported_nothing_used` (request log `settled_zero` and
  `upstream_error_finish`), 0 in / 0 out, cost 0 reported, nothing billed or earned, no anomaly,
  no fault, no health mark, `served_outcome` None, never a strike toward suspension. The buyer
  receives the partial text and finish reason `error` (messages: `refusal`).
- **A zero or partial frame that is not an explicit zero report** (an upstream that reports
  no cost, a count missing, a non-zero total or reasoning count): unchanged, estimated and
  marked `usage_not_credible` (section 5), billed under the route's policy. This includes
  the 2026-11-29 incident's own reply (`incident-20261129T013048Z`: reasoning streamed,
  reasoning 107), although OpenRouter's records for such replies show it charged nothing.
  `FUGAL_GATEWAY_LOOKUP_ZERO_COST_GENERATIONS` still only marks such a reported-cost row
  (`generation_lookup`); the lookup is not built.

**A miner's billed usage is bounded.** A miner route is billed, and earns, on the usage its
relay reports, within an input bound (`exposure.input_bound`, from the gateway's own estimate
of the prompt and the model's catalog `input_allowance_tokens`) and an output bound (the
`max_tokens` sent, with a small tolerance). Usage reported beyond the bounds is billed and
paid at the bound and recorded (journal anomaly `miner_usage_over_bound`, request log
`miner_accounting` and `miner_usage_capped`, `/health`
`budget.anomalies.miner_usage_over_bound`); repeated anomalies suspend the worker with a
plain-words reason. The earning follows the bounded usage, so it never exceeds the bill and
`collected >= earning`.

- **The aggregate control** (`billing.input_ratio`): per worker and model, the ratio of
  reported to estimated input, in the operator view (`/health` `input_ratios`) and on the
  board (`[input xR]`), kept in the journal's `input_samples` table.
- **Inconsistent details** (a reasoning count above the output count, which on the OpenAI
  wire includes reasoning by convention): billed at the output count, what the provider
  bills; recorded (`usage_details_inconsistent`), never a fault or an anomaly count.
- **The reservation.** A plan with a miner route reserves the input at the bound (so the
  bill never exceeds the reservation): 1.25 x the estimate for a model without an
  allowance, which barely changes it; without a miner route it reserves at the estimate.
  A balance that cannot cover the miner reservation is served by the other routes.

**A provider's own 400 through a relay** (`ErrorKind.ROUTE_REJECTED`). Before the first
byte, it makes the gateway try the next eligible route once (the request may be fine on
another provider account); only if that route refuses it too is it the buyer's error
(400, a fixed message, no charge). A single 400 is never a fault and never a circuit mark.
When another route serves what a worker's provider refused, the served row records it
(journal anomaly `p400:<worker>:<provider>:<model hash>:<request shape>`, request log
`provider_rejected_elsewhere_served`; the shape is a stable digest of what a provider could
refuse on: tool names with a hash of each schema, the tool-choice kind, the response format,
the reasoning setting, extra field names and content modalities, never content, so varying a
free value does not make one kind of request look like many). The control process judges the
recent window from the journal and may hold out that worker's one (provider, model) offer for
a while (`offer_holds`; the worker's other models and providers are untouched; the miner sees
a plain-words reason under `held_offers`). A buyer cannot trigger it alone, and a worker
that serves the model fine for others is not held.
No double charge or double call: a
fallback happens only before any byte reached the buyer.

Non-miner routes are billed as reported (the pinned aggregator's billing is unchanged),
within bounds: on a gateway-side route that reports its cost and has a price row
(`billing/cost_bounds.py`), a reported cost that is zero or under a tenth of the row's price
for the same usage (cache reads at zero for this bound), or over 100 times it (the row taken
as at least one micro-dollar), is not believed. The call is costed on the row instead,
marked estimated, logged and counted in `/health` `anomalies` (`reported_cost_low` /
`reported_cost_high`); the high case is also a `/health` problem, so the external check
alerts. A call that used no tokens is not judged; miner routes and the aggregator are not
judged. `supplier-test` fails the same bounds.

**Prompt caching** (2026-12-05). `retail(usage)` in the table above is the OFFICIAL price
of what was used (`billing.pricing.official_price`): uncached input at the retail row's
input rate, cache reads at its cached rate, cache writes at its write rates
(`PriceRow.cache_write_pico`, `.cache_write_1h_pico`), output at its output rate, each
falling back to the input rate where the row states none. A write is priced at a write
rate only when caching was asked for (`Plan.cache_requested`: the product's
`prompt_caching` is `automatic`, or it is `explicit` and the request carried markers);
otherwise it is priced as plain input. A miner route's cap keeps the earning's basis. The
charge records `official_pico`, `capped` and `markup_bp` (additive). The reservation
covers a full write (`exposure.worst_case(cache_writes=...)`). The router product is
unchanged: its retail is the menu row, which has no cache rates.

**A router pick on a vetted supplier** (section 3, "Auto product") is billed like a
named-model answer on the route that served it: the route's class policy (market: cost plus
the class markup), capped at the pick's bill cap (`router_cap`, above: the official row,
else the menu price).

**Cost from a receipt** (section 3, "Supplier receipts"). For a supplier with a `receipt`
kind, the call's reported cost is the receipt's `billing.billed_cost_usd` (a decimal string,
never a float) only on a receipt that is final (`phase: final`), complete, settled and in
USD; it is attached to the stream's last usage frame. Any other receipt, or none, is "no
cost reported" (estimated on the row, within the bounds above). A receipt that broke a
promise bills nothing (policy `receipt_rejected`), whatever its cost.

Selling below cost: the catalog refuses a priced route whose price row is above its
product's retail row on any rate it states. A billed answer whose cost still exceeds its
bill (a reported cost above retail under `market`) carries `shortfall_pico` on its request
log line and is counted in `/health` (`budget.anomalies.below_cost`).

## 5. Ledger (`Journal`)

States: `OPEN -> USAGE_KNOWN -> SETTLED`, or `OPEN -> ABANDONED`, or `USAGE_KNOWN -> REJECTED`
(billing refused permanently; terminal, kept for audit, never retried).

- `usage_known` is committed (SQLite, WAL, `synchronous=FULL`) **before** `Billing.settle`.
- `settle` is idempotent on the request ULID (`settle_request` in Supabase).
- The ref sent to Supabase is `gw:<ULID>`, so gateway refs never collide with ones the old
  server wrote. A replay whose user or amounts differ from the settled request is refused.
- `Billing.settle` raises `SettleRejected` when a retry cannot help (mismatched replay,
  deleted account). The journal records the refusal and stops retrying. Any other failure
  is transient and is retried by the reconciler.
- **Collection.** At SETTLED the journal records `collected_micro`: how much of
  `bill_micro` was collected. Billing applies a charge even when the credit does not
  cover it and returns the balance after it, which can be negative, so
  `collected = stake + clamp(balance_after + paid_charged, 0, paid_charged)`, where `stake`
  is the part paid from a stake allowance (always collected) and `paid_charged` the part
  actually charged to paid credit: `bill - stake` for every settlement except an
  allowance-only stake settlement (an account that never bought credit, paid from its
  lock alone; tokenomics v8, 2026-12-19), where it is 0, so an allowance that covered only
  `s < bill` records `collected = s` and the miner is paid `earn x s / bill`. The billing
  reports both through `settle_detail` (`SettleOutcome`); the settler passes them to the
  journal, which never infers them. A
  wallet settle never goes below zero: it collects in full or is refused. A REJECTED row
  records 0. The value is written once, with the
  settlement. A journal created before this rule records rows that were already SETTLED
  as fully collected (`collected = bill`); rows settled afterwards are measured.
  `balance_after` is believed only when it is this row's: billing answers a replay of an
  applied ref with the CURRENT balance, so each billing call is counted in the row first
  (`billing_in_doubt`, schema 3) and uncounted when it certainly changed nothing (an HTTP 4xx
  other than 408, a connection never made, an argument refused before sending). A settlement
  made while another call for the row is in doubt (on the stake tier the split of a replay
  is not known either) records `collected_micro = 0` and a
  `collection_unknown` anomaly (never more than was collected; the miner earns nothing on
  that row). Rows waiting for billing when a file is upgraded to schema 3 start in doubt.
  The rule `miner_earn_pico <= bill_pico` is checked in code and by a trigger, on every tier.
- `upstream_class` (2026-11-28; TEXT, NULL except on miner rows: the class of the upstream
  the relay called), recorded at open and never changed (a trigger). It is ADDITIVE: the
  schema version stays 3, the column is added on open when missing, and the previous build
  opens and operates the file (tested against `08143a0`). The signed epoch ledger is
  unchanged (its rows already carry `provider`).
- `purchased_ever` (2026-12-04; INTEGER 1, 0 or NULL, `JournalOpen.purchased_ever`):
  whether the account had bought credit when the request was admitted, recorded at open
  and never changed (a trigger); NULL when unknown (rows of earlier builds; a database
  without the column). Never read for money: only the measured prices and the miner
  rejection holds count `purchased_ever = 1`. ADDITIVE under the rule below: the schema
  version stays 3, the column is added on open when missing, and the previous builds open
  and operate the file.
- `stake_micro` (2026-12-19, tokenomics v8; INTEGER >= 0 or NULL): the part of `bill_micro`
  the stake (lock) allowance paid, written with the settlement (0 for a settlement wholly
  on paid credit) and then fixed (a trigger); NULL when unknown (rows settled by earlier
  builds, and rows not settled). Never changes a bill, a collection or an earning: it is
  read only to split settled miner earnings by payer (lockers' part = min(effective
  earning, `miner_earn_pico` x `stake_micro` / `bill_micro`), rounded down: the stake part
  is always collected, so what was not collected comes out of the buyers' part; buyers get
  the rest; a NULL row counts as the lockers' on the stake tier and as the buyers' on any
  other). ADDITIVE under the rule below: the schema
  version stays 3, the column is added on open when missing, and the previous builds open
  and operate the file.
- `demand_u_ppb` (2026-12-19, tokenomics v8 rule 2; INTEGER 0 to 1,000,000,000 or NULL): the
  demand fee's `u` the request was admitted with (section 4), recorded at open and never
  changed (a trigger); NULL when the fee switch was off and on rows of earlier builds. It
  records that value only; the bill it produced is `bill_pico`. ADDITIVE under the rule
  below: the schema version stays 3, the column is added on open when missing, and the
  previous builds open and operate the file.
- Prompt caching and the Usage detail (2026-12-05; additive under the rule below, schema
  stays 3, proven against b7b439c by `tests/ledger/test_compat_with_main.py`): at open,
  frozen, `preset`, `route_ms`, `retail_cache_write_pico`, `retail_cache_write_1h_pico`;
  with the usage, fixed once known, `cache_write_tokens`, `cache_write_1h_tokens` (parts of
  `input_tokens` like `cached_tokens`), `official_pico`, `capped`, `markup_bp`. NULL on
  rows written before or by older code. Never read for money.
- `requests_settled_at` (2026-12-04): an additive partial index on `settled_at_ms` for the
  measured prices, created on open when missing (about 0.4 s per million settled rows,
  once); older builds ignore it.
- **Compatibility rule.** An additive change (a nullable column, a new table, trigger or
  index older code never needs) keeps `user_version` and is created on open when missing.
  A change older code cannot operate safely bumps `user_version` and raises
  `journal_compat.min_reader_version` to it; one it can still operate may bump the version
  and leave the minimum. A reader opens a newer file only when the file's
  `min_reader_version` is at most the reader's version, and otherwise refuses with the
  reason; a newer file without the table is refused.
- Every transition is a no-op when repeated.
- The reconciler replays `USAGE_KNOWN` rows older than 30 s and abandons `OPEN` rows past
  their deadline.
- **What is billed is what the provider reports as used**, within the bounds of section 2a
  for miners and, since 2026-12-06, for every paid request ("Billed usage"), whether or not any visible text came back: an answer whose output went to
  reasoning, a refusal, a content filter, or tool calls only is a served, charged request.
  The usage is the **last credible frame, whole** (its counts and its reported cost
  together, never fields mixed from different frames); a credible frame has input above
  zero (every call sends a prompt). A frame with zero input is not credible (except an
  explicit zero report with a zero cost, settled at zero by the rule of section 4); a frame with
  only a total is never split by guess. When no credible frame arrives the call is
  estimated (marked `estimated`, request log `usage_not_credible`, `/health` anomaly) from
  what was counted, with any output a frame did report (reasoning included; reasoning
  tokens count as output whenever a frame reports them) and any total as floors, and the
  output never above the cap sent (what the request reserved); a `length` finish is not
  taken to mean the cap was reached (a context limit also ends an answer that way). The
  provider's finish reason reaches the buyer unchanged (WEB_CONTRACT.md).
- **A relay cut is never shown as a completed answer.** On a verdict route (section 7) a
  stream the relay cut ends, for the buyer, with an error event (streamed) or an error
  answer (not streamed), never a final chunk with a normal finish reason; its journal row
  is 0 in / 0 out with policy `relay_cut` (the cut reason on the request's log line), no
  charge and no earning. One that did not complete for another reason has policy
  `stream_cut` and the reason (the transport error, or `deadline`) on the log line as
  `not_completed`.
- **An answer and the supplier's usage** (2026-12-06; reviews 2 to 4, the owner's rules).
  When the supplier sends usage for the call (its final frame, and no error after it), that
  usage is billed, within the normal bounds (the hold, the official-price cap), whether or
  not all of it reached the buyer. When it sends none (or a frame with no input, which is
  not credible), the gateway records as its COST the relay's own estimate of what the
  supplier produced (text, tool calls and reasoning at four characters a token, the
  messages' TEXT likewise: never image or file data, an image counts 0, review 5 D1), bounded by what the request could have used (`Run._cost_bounded`),
  and BILLS, by who ended the answer:
  - **the supplier failed while the buyer was still there** (an error after text reached
    the buyer, within the time cap): what was delivered, estimated LOW
    (`Run.delivered_estimate`, `billing.estimate.tokens_low`): the messages' text (no JSON
    framing, no image or file data; an image counts 0) and the text, and the tool calls of
    a completed stream, that reached the buyer (never reasoning, never undelivered text),
    each counted as the smaller of (a) its characters, each run of whitespace or of one
    repeated character counted once, divided by 4, and (b) its words, groups of up to three
    digits and CJK characters at two a token, rounded down; priced on the route's row and
    capped at the official price of that same estimate and at the hold. That count is at or
    under what common tokenizers count (`tests/billing/test_estimate.py`). Such an answer
    never counts toward a never-bought account's brake.
  - **the buyer left** (a disconnect at any point), on a supplier that can be CANCELLED
    (2026-12-06, review 5: its adapter declares `suppliers.base.CancelCapability`, closing
    the stream stops the call and its billing and the call's usage can be read after the
    fact, AND the operator lists it in `FUGAL_GATEWAY_CANCEL_ON_DISCONNECT` after its
    launch-day paid cancel check): the call is closed at once, the running slot goes back as
    soon as the connection is closed (the reservation stays until the accounts), and the
    supplier's own usage of the cancelled call is looked for, off the request path, for at
    most `FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S` (default 10 s; 1 to 10, inside the run
    watchdog's margin) and billed as above; none in the window, or a record the adapter
    cannot price (logged, `usage_after_cancel: "unpriced"`): the bounded cost estimate of what had been received up to the cancel (text, tool
    calls and reasoning, images 0, four characters a token, within the hold and the official
    price of that estimate), counted normally toward a never-bought account's brake. No
    production adapter declares it yet (`tests/app/test_cancel_on_disconnect.py`), so today:
  - **the buyer left**, on every other supplier: the gateway keeps reading the supplier
    to the END of the answer, bounded by the attempt's cap (not the 10 s grace), with the
    running slot still taken, so the real usage arrives and is billed as above. If none
    arrives even then, or the answer has not ended by the cap, the bill is the bounded cost
    estimate, capped at the official price of that estimate; it counts normally toward a
    never-bought account's brake. A buyer who leaves gets no discount, and a buyer who
    leaves and then sees the supplier error is a buyer who left.
  - **the stream completed without usage** (the supplier's normal answer, no usage frame):
    the bounded cost estimate, as for a buyer who left, and an operator `/health` problem
    at once (`completed_without_usage`): a supplier that never reports usage must not be
    served on silently.
  Miner routes keep section 7 (their bounded estimate is both the miner's earning and the
  bill, and a bill may not fall below an earning; no miner route is live). The legacy
  cost-plus margin (`FUGAL_GATEWAY_ALLOW_UNCAPPED`) bills the recorded cost times its
  margin.
- A buyer that stops READING is a buyer who left (2026-12-07, review 7 follow-up): a write
  to the buyer that makes no progress for `FUGAL_GATEWAY_SEND_STALL_S` (60 s; each completed
  write restarts the clock) ends the request as a disconnect does, streaming or not, and the
  rules above apply unchanged: a stream is read to its end and billed as reported (the
  leaver pays); a non-streaming answer already finished is billed in full. Its admission
  place, running slot and reservation are given back as for any buyer who left.
- On client disconnect the gateway keeps reading the upstream to the end of the answer
  (bounded by the attempt's cap; until 2026-12-06 only for up to 10 s) to catch the usage
  frame; a miner verdict route (section 7) reads on to the relay's verdict or the attempt's
  deadline and never uses an estimate.
- An attempt the upstream accepted (answered 200) and that then failed before the buyer saw
  a byte keeps its row: what it cost us (reported, or estimated from the prompt and any
  reasoning or text produced) with policy `not_delivered` and no bill, before the next route
  is tried. Reasoning deltas count as output produced; they are never relayed.

## 6. Parity record (`schemas/parity_record.schema.json`)

Stored at `parity/<entry_request_sha256>/<route_id>.json`. A route is eligible for a router
pick only if a record exists for that pair, its ed25519 signature verifies against a pinned
key, `verdict` is `pass`, `entry_request_sha256` equals the hash of the current pinned
request, the signed `route.upstream_model`, `route.supplier_class` and `route.upstream_host`
equal the route's (the host is the supplier's `upstream_host(route)`, else its `base_url`
host), and the record is not older than `FUGAL_GATEWAY_PARITY_MAX_AGE_S` (90 days by
default). `mock` and `fail` never make a route eligible. A live run costs money and needs
the owner's approval each time (`run.approval_ref`).

## 7. Miner relay (`contracts/relay.py`, schemas `attestation_info`, `upstreams`, `worker_registration`, `offer`)

- The gateway calls `https://<endpoint><upstream path>` with the headers in `relay.py`. The
  relay checks the node key, picks the measured upstream by provider, injects the miner's
  key for the slot, strips every `x-fugal-*` and credential header, and forwards.
- The relay may dial only hosts in its baked-in `upstreams.json`. The gateway's copy of its
  schema (`schemas/upstreams.schema.json`) is a byte copy of the relay's
  (fugal-subnet-inference `relay/clouds` 0980f2f; the three schemas' sha256 are pinned in
  `tests/registry/test_relay_clouds_list.py`, and the 22-provider list is the fixture
  `tests/fixtures/relay/upstreams_clouds_0980f2f.json`): `class` is any class of section 3a
  except `miner`, and an entry may carry `force_body`, fields the relay forces on every
  request to that provider and refuses (400 `forced_field`) when set to another value (a
  plain key is the whole value, a dotted key one nested key, with `force_body_siblings` the
  only other keys allowed beside it). The gateway merges the same values into every request
  it sends through a relay, buyer calls and capability probes alike, and gives a miner route
  the class of its provider's entry (section 3a).
- **Templated hosts** (`host_template`, Vertex AI): the worker's registration and
  attestation carry a `target` row per such provider (`host`, `region`, `project`,
  `models`). The registry refuses a registration without one (`target_missing`) or with a
  fixed-host provider naming another host (`target_host`), stores it (registry column
  `providers.target`, additive), requires the attested target to equal the registered one
  (attestation reason `provider_target_differs_from_registration`), and puts it in the
  snapshot (version 3: `targets` and `logging` per worker; a version 2 snapshot is refused
  as before, the control process writes 3). The request path is the entry's path with
  `{project}`/`{region}` from the target, then `<model>:<method>`; `vertex_anthropic`
  sends no `model` in the body. A route of a templated provider is offered only for a model
  the target names. The gateway also checks the target against the provider's host rule
  (`host_template` `vertex_region`: `global` makes `aiplatform.<suffix>`, `us`/`eu` make
  `aiplatform.<r>.rep.<suffix>`, one region makes `<r>-aiplatform.<suffix>`; the region must
  be on the entry's list), at registration (`target_host`) and on every snapshot build (a
  stored target that no longer fits leaves that provider's routes out), besides the
  attested relay's own check.
- **What is checked on a served request.** A served request is checked against the relay's
  attestation, the pinned TLS key and node key, the model echo, and the gateway's usage
  bounds.
- **Bound host (receipt check).** A receipt's `upstream_host` must equal the worker's bound
  host (the target's for a templated provider, the list's for a fixed one); another host
  makes the receipt INVALID, a worker fault.
- **Receipt** (`X-Fugal-Receipt*`, relay/clouds): `{request_id, provider, upstream_host,
  model_echo, input_tokens, output_tokens, cache_creation_input_tokens,
  cache_read_input_tokens, ts}`. `input_tokens` is the whole input: for the Anthropic wire
  it INCLUDES cache writes and cache reads (Anthropic's own `input_tokens` excludes both);
  for Gemini it adds `toolUsePromptTokenCount`. The gateway reads usage the same way, so a
  cached token is counted once and priced at the cached rate where the price row has one.
  A receipt of the old shape (no cache fields) is OUTDATED: not valid, not a worker fault.
- **Logging state** (attestation `providers[].logging`: `verified_off`, `enabled`,
  `unknown`, `not_verifiable`, optionally per model) is stored (registry column
  `providers.logging`, additive), shown in `miners list`/`/health` and the board, and written
  to the request log as `upstream_logging`. `enabled` (for the provider or the route's
  model) removes the route. Nothing else acts on it yet (no private mode).
- **Model identity.** A relay request carries only the route's catalog model id
  (`upstream_model_for`: an operator override from `FUGAL_GATEWAY_MINER_MODEL_IDS`, a
  catalog route of that supplier, or, for the product's own maker, the product id without
  its prefix; otherwise the offer is `no_catalog_model_id_for_provider`). The buyer's
  `model` and a miner's offer never reach the body; model shapes the provider's entry
  refuses (`refuse_model_prefixes`/`_substrings`: `ft:`, ARNs, `USERNAME/...`) are never
  offered or sent.
- **Output cap and reasoning.** Every relay request carries the wire's output cap
  (`max_tokens`, `max_completion_tokens`, `generationConfig.maxOutputTokens`); a body
  without one is refused before the call. A `reasoning` setting (a router entry's, or a
  buyer's on a named model) is translated to the provider's own field by
  `suppliers/carry.translate_reasoning` and sent only when the provider's `reasoning`
  allowlist documents that value; otherwise that route is not used for the request.
- **Relay error codes.** `own_key_reply_refused`, `own_key_unverified` (OpenRouter behind
  a miner): worker fault `own_key_reply`, no charge, no earning, never retried on that
  worker for the request. `model_not_public`, `model_not_offered`, `reasoning_not_allowed`,
  `forced_field`, `provider_logging_*`, `checking_provider_logging`, `token_*`,
  `provider_credential_refused`: the route is marked down and the next route is tried.
- **A stream without its end marker.** Only on a miner route whose upstream the relay list
  marks as holding `[DONE]` back until the relay's own-key verdict (an entry with
  `refuse_own_key_replies`: OpenRouter in relay/clouds; a "verdict route") is `[DONE]`
  required. On such a route:
  - **The relay's cut marker.** Before it cuts, the relay writes one SSE event,
    `event: fugal_relay_cut` with data exactly `{"reason": "own_key_reply_refused" |
    "own_key_unverified"}`, then closes. The gateway reads the stream up to it and no
    further (a `[DONE]` after it does not make the answer complete): buyer 0, miner 0
    (journal policy `relay_cut`, whatever reached the buyer), worker fault `relay_cut`
    with the reason in the request log. The control process counts each `relay_cut` row
    toward the worker's suspension: `STREAM_CUT_SUSPEND` (3) in a row with no served
    request between suspend the worker like failed health checks (registry column
    `workers.cut_streak`, additive); it serves again after passing its checks.
  - **Neither `[DONE]` nor the marker** (a network break, the gateway's read timeout, an
    upstream error, or the deadline below passing): not complete, so nobody is paid
    (`stream_cut`, or `not_delivered` when nothing reached the buyer) and no estimate from
    counted tokens is used, but an ordinary transport failure: it feeds the route's
    in-process circuit as any failed call does.
  - **The buyer leaving** is charged exactly once, as everywhere: the gateway keeps reading
    the relay's stream, not for the short grace (`FUGAL_GATEWAY_GRACE_S`) but until the
    verdict or the attempt's own deadline (`attempt_cap_s` from the start of the call: the
    journal's open deadline less the grace and a 30 s margin, about 59 minutes by default;
    each read is still bounded by the request's timeout and the output by its token cap).
    `[DONE]` then bills the buyer and pays the miner as for any disconnect; the cut marker
    pays nobody (`relay_cut`); a break or the deadline pays nobody. The buyer's running slot
    and reservation are held until that decision and released after, so streams a buyer
    walks away from keep counting against that buyer's own limits.
  - The marker is never forwarded to the buyer (the gateway re-encodes answers), is
    ignored on any other route, and a malformed one is not a cut.
  Every other miner route keeps the general rule: the relay passes those streams on byte
  for byte and never adds `[DONE]`, so a finish reason or usage completes the stream
  (Anthropic: a `message_delta` with a stop reason; Gemini: a finish reason), and a
  truncated answer is billed as relayed. (Verdict routes are on the OpenAI wire today; the
  marker is read on that wire.)
- **The parity tool's operator path.** `POST /v1/parity/chat/completions` (unless
  `FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256`, 64 lower-case hex, is set, the same 404 as any
  unknown path; a value of another form refuses to start; 403 without the matching
  `X-Fugal-Parity-Token`, wrong tokens counted against the address's failed-credential
  limit, then 429; the buyer's own credentials and billing as usual) answers a named
  model whose call carries the body's `fugal_pinned` object as its extra, exactly the extra
  a router pick carries (`carry.pick_extra`). It is the only way a buyer-shaped request
  carries pinned fields such as OpenRouter's `provider` object; on the buyer paths
  `fugal_pinned` is ignored.
- `GET /attestation/info?nonce=` returns a quote whose `report_data` is
  `SHA-512("fugal-inference/1" || hotkey_pubkey || td_pubkey || tls_spki_sha256 || nonce)`.
  The gateway pins `tls_spki_sha256` on every later connection.
- Shared test vector: `tests/fixtures/relay_vector.json`.
- The gateway checks that the model the upstream reports matches the one asked for
  (case, a vendor prefix on one side and a date or version stamp on one side are tolerated).
  On a miner route a mismatch is not billed and counts as a worker fault. On marketplace
  and reseller routes it is enforced as section 3 says. On every other class it is logged
  and counted in `/health` and billed normally, unless `FUGAL_GATEWAY_ENFORCE_MODEL_ECHO=1`.
- Registration (`worker_registration`) carries `node_secret` inside the signed body: the
  per-worker secret the gateway sends in the node-key header. It is stored, never logged.
- The `attestation` object is `{"kind": "tdx", "quote": "<hex>", "tpm_intermediates": [...]}`
  for a real relay, or `{"kind": "mock"}` in tests and rehearsals. The real verifier accepts
  only `tdx`; the mock verifier refuses to exist on mainnet.
- Withdrawing an offer is a signed `offer_withdrawal` document sent with `DELETE`.
- Relay status codes the gateway relies on: 401 with the relay's body
  `{"error": "bad_node_key"}` wrong node key (any other 401 is the provider's own, passed
  through: it refused the miner's key), 421 unknown slot, 501 missing or unknown provider,
  429 saturated.

## 8. Epoch artifact (schemas `aggregated_row`, `epoch_summary`, `manifest`)

Published per epoch under `inference/v1/<epoch_id>/`:

| File | Content |
|---|---|
| `aggregated.jsonl` | one row per (miner hotkey, product, provider); rows sorted by those three keys; canonical JSON, one per line. `earnings_ndollars` sums, per request, the effective earning (section 4: scaled by what was collected; 0 for REJECTED and ABANDONED), plus the promo bonus on it in an epoch that carries one (section 4, "The promo bonus"; added before rounding), rounded down to a nanodollar; `successful_requests` counts SETTLED and REJECTED rows, `failed_requests` ABANDONED ones |
| `epoch_summary.json` | pool inputs read at one pinned block, and totals |
| `manifest.json` | sha256 and size of the two files above, `published_at_block`, `key_id` |
| `manifest.sig` | base64 ed25519 signature over the exact bytes of `manifest.json` |
| `_FINALIZED` | written last; contains the sha256 of `manifest.json` |

Pool, all integers:

```
pool_alpha_rao = emission_alpha_rao * miner_share_ppb // 10**9 * mech_split_u16 // 65535
pool_ndollars  = pool_alpha_rao * alpha_price_tao_ppb * tao_usd_micro // 10**15
```

Weights, computed by the validator from the artifact:

```
denominator = max(pool_ndollars, total_earnings_ndollars)
w_i         = 65535 * earnings_i // denominator      (at least 1 when earnings_i > 0)
burn        = 65535 - sum(w_i)
```

`earnings_i` includes any promo or standing bonus (section 4): the artifact has no separate
field for it. An artifact of an epoch `E` carries the promo bonus exactly when `first epoch
<= E <= last epoch` of the setting in force when it is built, and otherwise the standing
bonus when `E >= ` its first epoch; with the receipt bundle each leaf's
`earnings_ndollars` is the same per-request figure, so leaves still sum to their rows.
The ledger that pays a request decides: a late epoch carried into the artifact of `E`
(no receipt bundle) is paid with `E`'s bonus or lack of one, whatever its own epoch.

Epoch identity comes from the subnet's `slicer.epoch_id_for_block`; the gateway imports it
and never re-derives it.

**Ledger index** (2026-12-04): `inference/v1/index.json`, canonical JSON
`{"epochs": [{"epoch_id", "epoch_index"}, ...], "mechid": 1, "netuid", "schema":
"fugal.inference.index/1"}`: published (finalized) epochs only, newest first, each once, at
most the 200 most recent; absent until the first is published; rewritten by the finalizer
at the end of a tick in which the list changed (a failed write is logged and retried, and
never affects a publication). It is NOT signed and NOT part of any epoch's artifact: it
only tells the site's `/ledger` page where to look. Validators never read it; each epoch's
five files above remain the record.

The summary's `pinned_block` is exactly the first block of epoch E+1 (the boundary block;
the finalizer reads the pool inputs there), and `published_at_block` is at or after it and
not after the chain's current block. A validator refuses a ledger with any other pinned
block (that epoch is all-burn). The finalizer publishes epoch E from the first block of E+1
until 60 blocks before E+2 starts. A validator that does not find the ledger yet asks again
about every minute and burns the epoch once, 35 blocks before E+2 starts, if it is still
not usable.
