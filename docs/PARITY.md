# Parity records and the parity tool

A Fugal router head predicts, for each model on its menu, the chance that one **exact
call** answers a question correctly: OpenRouter, a pinned provider order, no fallback, the
house system prompt, the pinned reasoning setting. Those odds say nothing about any other
way of reaching "the same model". So `fugal/auto` stays on that pinned call unless a
**signed parity record** says another supplier route gave equivalent answers for that
exact request (`docs/CONTRACTS.md` sections 3 and 6).

This document covers what a record is, how `tools/parity_run.py` makes one, how to read
the result, how a record is published, and when it goes stale.

## What a record is

One JSON file per (pinned request, candidate route) pair, at

```
parity/<entry_request_sha256>/<route_id>.json
```

following `fugal_gateway/schemas/parity_record.schema.json`. It holds:

| Field | Meaning |
|---|---|
| `entry_id`, `entry_request_sha256` | the router entry and the hash of its OWN pinned request fields (`RouterPick.request_sha256`: the same for every pick of the entry, whatever `max_tokens` the buyer set) |
| `route` | the candidate: route id, supplier class, upstream host and upstream model |
| `sample` | the question set's id, the sha256 of its exact bytes, the number of questions, the grader(s) |
| `pinned`, `candidate` | per arm: correct answers, questions, input and output tokens, cost in integer picodollars |
| `test` | `tost`, the margin and alpha in basis points, the statistic as text, and whether it passed |
| `run` | start time, tool version, `mock` or `live`, the sha256 of the per-question results file, what the run paid, and the owner's approval reference (live only) |
| `verdict` | `pass` or `fail` for a live run; **always `mock`** for a mock run |
| `signature` | an ed25519 signature over the canonical JSON of everything else, and the key id |

The gateway's loader (`fugal_gateway/selection/parity.py`) makes the route eligible only
if the schema matches, the file sits at the path its own content names, the signature
verifies against a **pinned** public key, `verdict` is `pass`, `test.passed` is true,
`run.mode` is `live` and `run.approval_ref` is set. The selector then also checks that
the route still has the upstream model and class the record was signed for. Anything else
grants nothing. `mock` and `fail` records never make a route eligible.

The schema has no field for failed calls, so the number of failed calls per arm is
written at the end of `test.statistic` as `failed_pinned=<n> failed_candidate=<n>`.

## Running the tool

The tool is mock by default. A mock run calls nothing real, spends nothing, and always
writes `verdict: mock`.

```sh
# Mock, with the built-in 8-question smoke set. Proves the plumbing; measures nothing.
uv run python -m tools.parity_run --entry entry.json --candidate route.json --smoke

# Mock, with a real question set (still no calls).
uv run python -m tools.parity_run --entry entry.json --candidate route.json \
    --questions set.jsonl
```

A **live run calls real models and costs money.** It refuses to start unless it has all
of:

- `--live`;
- `--approval-ref <text>`: the owner's approval for **this** run (a message link, a
  ticket id). It is written into the record; a `pass` without one is never accepted;
- `--max-usd <amount>`: a hard spend cap;
- `--key-file <path>`: the signing key, checked before any call so a paid run cannot
  end unsigned;
- price rows for both arms (the entry's menu price and the candidate route's price), so
  the spend can be estimated and capped.

It then prints a `[PAID ~$X]` estimate and **stops** unless `--yes-spend` is also given:

```sh
uv run python -m tools.parity_run --entry entry.json --candidate route.json \
    --questions set.jsonl --live --approval-ref "owner-ok 2026-12-01 #ops" \
    --max-usd 120 --key-file ~/.config/fugal/parity-signing.key
# prints: [PAID ~$X] upper estimate for N calls ... ; stops: pass --yes-spend
# re-run the same command with --yes-spend to make the calls
```

The estimate is an **upper bound**: every answer is assumed to use all of `max_tokens`,
and every input byte is assumed to be a token. Real spend is usually far lower. Reasoning
models whose provider bills reasoning beyond `max_tokens` could exceed it; the cap still
holds (below).

Other options: `--margin-bp` (default 200 = 2 percentage points), `--alpha-bp` (default
500 = 5%), `--concurrency` (default 4), `--out` (record root, default `parity`),
`--results` (results file, default `var/parity-runs/<hash>/<route_id>.<mode>.jsonl`),
`--key-id` (default: derived from the public key), `--set-id`.

Exit codes: `0` record written; `2` refused (a flag, an input, a safety rule); `3` the
spend cap was reached (no record, results kept); `1` anything else.

### Inputs

**Router entry** (`--entry`, JSON). `request_fields` is the entry's OWN pinned request,
`Fugal.worker_request(entry, None)` verbatim: the entry's own `max_tokens`, never a value a
buyer lowered. (A `RouterPick` carries the call actually sent in `request_fields`, and the
hash of this entry request in `request_sha256`.)

```json
{"entry_id": "openai/gpt-6.1-sol@high",
 "request_fields": {"model": "openai/gpt-6.1-sol", "max_tokens": 4096,
                    "reasoning": {"effort": "high"},
                    "provider": {"order": ["openai"], "allow_fallbacks": false}},
 "system_prompt": "<the house system prompt the router sends>",
 "temperature": null, "timeout_s": 180,
 "price": {"in_pico": 1250000, "out_pico": 10000000},
 "request_sha256": "<optional: checked against the fields>",
 "menu_hash": "<optional>", "protocol": 4}
```

The request hash is computed with the gateway's own function (`request_sha256` in
`contracts/types.py`, which the router pick uses to key a pick and `selection/select.py`
uses to check one), never re-derived. If the file carries `request_sha256` and it does not
match, the tool refuses: the file is stale. Do not build the entry file from a pick a buyer
capped: its `request_fields` would hash to a value no pick ever carries, and the record
would never be found.

**Candidate route** (`--candidate`, JSON): the catalog's route shape, the upstream host,
and for live runs the adapter configuration (`OpenAICompatSupplier.from_config`). The
pinned arm always goes through the OpenRouter adapter with the key read from
`OPENROUTER_API_KEY` at call time.

```json
{"route": {"route_id": "host-example:example/open-70b", "supplier_id": "host-example",
           "class": "attested_host", "product_id": "example/open-70b",
           "upstream_model": "org/open-70b-instruct", "cost_source": "priced",
           "price": {"in_pico": 300000, "out_pico": 1000000}},
 "upstream_host": "llm.host-example.test",
 "supplier": {"supplier_id": "host-example", "class": "attested_host",
              "base_url": "https://llm.host-example.test/v1",
              "key_env": "HOST_EXAMPLE_API_KEY", "routes": []}}
```

The candidate must serve the entry's model (`product_id` equal to `request_fields.model`):
the selector never lets another model serve a pick, so a record for one would be useless.

**Question set** (`--questions`, JSONL): one question per line, with a grading rule.

```json
{"id": "q-0001", "prompt": "What is 6 x 7? Reply with the number only.", "grade": {"kind": "exact", "answer": "42"}}
{"id": "q-0002", "prompt": "...\nA) ...\nB) ...\nReply with the letter only.", "grade": {"kind": "choice", "answer": "B"}}
```

Two graders, both deterministic and free: `exact` (equal after Unicode NFKC, case
folding, whitespace collapsing and stripping edge quotes, brackets and punctuation;
`answer` may be a list of accepted strings) and `choice` (a letter read from an explicit
"answer: X" / "the answer is (X)" phrase, or from a reply that is only the letter; it never
guesses). The record names the graders used (e.g. `choice/1+exact/1`) and the sha256 of
the set's exact bytes.

The built-in set (`--smoke`) is eight trivial questions, each labelled "SMOKE TEST, NOT AN
EVALUATION". It exists to check the plumbing. The tool refuses to run it live.

### What a run does

For each question, both arms get the **same request**: the entry's system prompt, the
question as the user message, the entry's `max_tokens`, temperature and timeout, and every
other pinned field (`reasoning`, `provider`, ...) as extra fields. The pinned arm sends all
of them to OpenRouter; the candidate's adapter drops the ones its upstream does not take,
exactly as it would when serving a buyer.

- **Failures count as wrong.** An error, an exception, or a stream that ends without
  finishing is a wrong answer for that arm, and is counted.
- **Money is integers.** Tokens and cost per arm are integer counts and picodollars. A
  reported cost is parsed from the response bytes by the adapter; a route without one is
  priced from its row.
- **Resumable.** Every finished call is appended to the results file and fsynced. Re-run
  the same command and only the missing calls are made; an interrupted paid run is not
  paid for twice (only calls in flight at the moment of the interruption, at most
  `--concurrency` of them, are repeated). A results file from a different entry, route,
  set or mode is refused. Stored answers are re-graded on resume, so the record follows
  the answer text, not a stored verdict.
- **Spend cap.** Before each call, its worst case is reserved against the cap; a call that
  would not fit is not started. A failed call with no usage report counts at its worst
  case. If actual spend passes the cap anyway, no further call starts. Either way the run
  stops with exit 3 and **no record**; raise the cap (with fresh approval) and re-run to
  resume. A resumed run counts what the results file already spent.
- **Miner routes** are tested through a gateway: see "Testing a miner route" below. A miner
  route id names one worker (`miner:<worker>:<provider>:<product>`), so a record covers
  that worker's route only; another worker needs its own run.

The results file holds ids, token counts, costs, the adapters' masked error text, and the
answer text for the tool's **own** question set (kept so the record can be re-graded). It
never holds a key, a buyer's request, or an upstream response body beyond that answer text.

## Testing a miner route

The owner's rule ("test first", 2026-11-28): a router pick may move to a miner route only
after an equivalence test for that menu entry passes. The tool compares the pinned call
(OpenRouter, the entry's own request) with the same entry served through ONE named miner
route, reached through a running gateway at any base URL (production, or a testnet
gateway with the owner's own miner). The record it signs is the ordinary record, keyed on
the entry's request hash and the miner route id; the gateway's loader and selector accept
it unchanged.

**Candidate file for a miner route:**

```json
{"route": {"route_id": "miner:wk_01hx:deepinfra:example/open-70b", "supplier_id": "miner",
           "class": "miner", "product_id": "example/open-70b",
           "upstream_model": "org/open-70b-instruct", "cost_source": "priced",
           "price": {"in_pico": 400000, "out_pico": 1600000},
           "miner_hotkey": "<the miner's hotkey>", "worker_id": "wk_01hx"},
 "upstream_host": "api.deepinfra.com",
 "relay": {"provider": "deepinfra", "wire": "openai", "extra_allowlist": [],
           "reasoning": {}, "force_body": {}, "force_body_siblings": {}},
 "gateway": {"base_url": "https://testnet-gateway.example", "key_env": "FUGAL_PARITY_GATEWAY_KEY",
             "parity_token_env": "FUGAL_PARITY_CALL_TOKEN",
             "product_max_output_tokens": 32000}}
```

Take `route` from `fugal-gateway routes --json` on that gateway (the miner's line), and
`upstream_host` and `relay` from the provider's entry in the gateway's approved upstream
list (`FUGAL_GATEWAY_RELAY_UPSTREAMS`). `upstream_host` is what the record signs and what
the gateway checks (`MinerRelaySupplier.upstream_host`). `product_max_output_tokens` is the
catalog's cap for the product. `key_env` names the variable holding an API key of the
owner's account on that gateway; `parity_token_env` names the variable holding the
operator's parity call token (the gateway is configured with its sha256,
`FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256`). Both are read per call and never printed.
`relay.reasoning`, `relay.force_body` and `relay.force_body_siblings` are copied from the
provider's entry (an OpenRouter upstream needs the last two).

**How the entry's request is carried, and when the run refuses.** The miner arm calls the
gateway's operator-only parity path (`POST /v1/parity/chat/completions`, with
`X-Fugal-Parity-Token`; 404 on a gateway without a token, never open to buyers) for the
entry's model, non-streamed, with `X-Fugal-Providers: miner` and `X-Fugal-Supply: all`,
sending the entry's system prompt, token budget, temperature and, as `fugal_pinned`, every
other pinned field (`reasoning`, `provider`, ...). The gateway gives the call exactly the
extra a router pick on that route gets (`carry.pick_extra`), so the relay receives the same
body (`test_serving_and_the_parity_arm_send_the_same_relay_body`, per upstream kind, and
the end-to-end `test_the_parity_path_sends_the_relay_exactly_what_a_router_pick_sends`). One table (`fugal_gateway/suppliers/carry.py`) says what the relay path carries, and
both this tool and the gateway's selector use it:

| Setting | openai wire | anthropic wire | gemini wire |
|---|---|---|---|
| model | yes | yes | yes (in the path) |
| system prompt | yes | yes (`system`) | yes (`systemInstruction`) |
| token budget | yes, same value | yes | yes (`maxOutputTokens`) |
| temperature | yes | only 0 to 1 | yes |
| `reasoning` | as the provider's own field (`reasoning_effort`, or OpenRouter's `reasoning.effort`), when its list entry documents the value | `output_config.effort`, or `thinking` for `enabled` | `generationConfig.thinkingConfig.thinkingLevel` (`thinkingBudget: -1` for `enabled`) |
| OpenRouter `provider` object | sent whole to an `openrouter` upstream when the relay would send it unchanged (no `only`, `ignore` or other key outside the list's siblings; `data_collection` absent or `deny`); to any other upstream not sent, and its order must name the miner's provider | same | same |
| other pinned fields | only if allowlisted (none in production) | `stop`, `top_p`, `top_k` if allowlisted | `stop`, `top_p`, `top_k`, `seed` if allowlisted |

A `reasoning` setting is carried only when the provider's entry in the relay's
`upstreams.json` (its `reasoning` object, given to the tool as the candidate file's
`relay.reasoning`) documents the translated value; Chutes, Straitly, SayGM, MoonMath and
NEAR AI document none, so an effort-pinned entry never runs on them. Both the parity path
and a router pick go through one builder (`suppliers/carry.relay_request_fields`); it has no
branch that drops a field, so anything it cannot carry unchanged refuses the run, the
selector's miner route for the pick, and the serving call alike. An entry whose pinned
routing needs a field the relay refuses for OpenRouter (`provider.only`, `provider.ignore`,
another `data_collection`) can never go to an OpenRouter-upstream miner.

**Which menu entries a miner route could carry** (menu `menu-dbc51dcd79fd3d1f`, 60
entries, against the relay/clouds 0980f2f list; reasoning setting only: the upstream must
also offer the model and a parity record must pass). Maker upstreams serve only their own
maker; `vertex` only Google, `vertex_anthropic` only Anthropic.

| Entries (maker, setting, count) | Upstreams whose documented values carry it |
|---|---|
| openai high (6), low (5), medium (3); anthropic high (3), low (3); google high (5), low (3); deepseek high (3), low (3) | the maker itself, bedrock, deepinfra, tinfoil, engy, redpill, openrouter, cheaperinference; google also vertex |
| deepseek medium (1) | as above but not deepseek itself (it documents low, high, max) |
| openai max (4); anthropic max (2), xhigh (2); deepseek max (1) | the maker itself, bedrock, engy, redpill, openrouter |
| meta high (3), low (2); qwen high (1), low (1); ibm-granite high (1), low (1); moonshotai high (1), low (1) | bedrock, deepinfra, tinfoil, engy, redpill, openrouter, cheaperinference |
| meta max (1); moonshotai max (1) | bedrock, engy, redpill, openrouter |
| google enabled (1) | google, vertex, bedrock, deepinfra, openrouter |
| xiaomi enabled (2) | bedrock, deepinfra, openrouter |

None of the 60 carries on chutes, straitly, saygm, moonmath, nearai or vertex_anthropic
(no effort field documented), or on moonshot for `medium` (it documents low, high, max).
Every entry has a setting, so no entry carries on an upstream with no `reasoning` object.
Menu makers without a provider of their own (meta, qwen, ibm-granite, xiaomi, and
`moonshotai`, whose provider id is `moonshot`) need an exact model id per upstream in
`FUGAL_GATEWAY_MINER_MODEL_IDS` before any miner can offer them.

If the entry's pinned request has a setting the path cannot carry, or the gateway would
clamp the token budget, the run refuses before any call with the list of what cannot be
carried. It never passes on a different call. The gateway's selector applies the same rule,
so such a pick is never served by a miner even with a record.

**The relay allowlist is the operator's, not read from the gateway.** The candidate file's
`relay.extra_allowlist` must be the one the gateway runs with (the miner supplier's
`extra_allowlist`; empty in production). The gateway does not publish it (it is not in a
public route, and its operator view answers only on the box), so the tool cannot check it
against the gateway it calls. The record shows the allowlist the run assumed at the end of
`test.statistic` (`relay_allowlist=<fields or ->`): compare it with the gateway's
configuration before publishing a record. With the allowlist empty, as in production,
there is nothing to differ.

**Each answer must come from the named route.** The answer's `fugal.meta.route_ref` (the
first 16 hex of sha256 of the route id) must match, and `supplier_class` must be `miner`;
an answer from any other route (another worker, a lottery tie) counts as a failed call for
the miner arm. The cost of each miner-arm call is the gateway's `X-Fugal-Charge-USD`
header: what the owner's account was billed.

**Sizes.** `--size smoke` runs the first 50 questions of the set: it checks the wire, the
route and the real cost, and at a 2-point margin it cannot pass. `--size full` runs the
whole set and, for a live run, refuses a set smaller than 2,141 questions (what a 2-point
margin needs at 10% discordance, 80% power; see below). `--size N` runs the first N. The
pass rule is unchanged: within 2 accuracy points, equivalence test at 5%.

**Cost.** Upper bound printed as `[PAID ~$X]` before anything is sent:

```
questions x (worst case of one pinned call at the entry's menu price
             + worst case of one miner call at the miner's price)
<= questions x 2 calls x (worst case of one call at the entry's menu price)
```

where a call's worst case is (system prompt + question bytes + 64) input tokens and the
entry's whole `max_tokens` output at that price (a miner's price is at or below the menu
price, or the selector would refuse it anyway). Example: 2,141 questions, an entry at
$0.50 / $2.00 per million with `max_tokens` 512 and short questions (about 300 input tokens
worst case): one pinned call is at most 300 x 0.0000005 + 512 x 0.000002 = $0.00117, so the
bound is 2,141 x 2 x $0.00117 = about $5.03. Real spend is usually much lower (answers
rarely use the whole budget).

**Worked example** (testnet; owner's approval required for the live run):

```sh
# 1. Mock, to check the files (no call, no money):
uv run python -m tools.parity_run --entry entry.json --candidate miner-route.json --smoke
# 2. Live smoke: 50 questions, checks the wire and the route; cannot pass.
export FUGAL_PARITY_GATEWAY_KEY=...   # typed, not pasted into a shared shell
uv run python -m tools.parity_run --entry entry.json --candidate miner-route.json \
    --questions set.jsonl --size smoke --live --approval-ref "owner-ok 2026-12-02 smoke" \
    --max-usd 2 --key-file ~/.config/fugal/parity-signing.key
# prints [PAID ~$X] and stops; re-run with --yes-spend
# 3. Live full run, then publish the record as below.
uv run python -m tools.parity_run --entry entry.json --candidate miner-route.json \
    --questions set.jsonl --size full --live --approval-ref "owner-ok 2026-12-02 full" \
    --max-usd 20 --key-file ~/.config/fugal/parity-signing.key --yes-spend
```

## Reading the result

The tool prints, per arm, correct answers, failures, tokens and cost; then the statistic;
then the verdict, the record path and the results file.

### The test

Both arms answer the same questions, so the test is **paired**. Each question is a pair
(pinned right?, candidate right?). Only the discordant questions carry information: `b`
where only the pinned arm was right, `c` where only the candidate was. The difference in
accuracy is `(c - b) / n`, candidate minus pinned.

The method is **two one-sided tests (TOST)** using the **Agresti-Min adjusted Wald
interval for a difference of paired proportions**: add one half to each cell of the 2x2
table (so n becomes n + 2), then

```
p_b = (b + 0.5)/(n + 2)    p_c = (c + 0.5)/(n + 2)    d = p_c - p_b
se  = sqrt((p_b + p_c - d^2) / (n + 2))
p_low  = 1 - Phi((d + m)/se)       tests "candidate is worse by m or more"
p_high = 1 - Phi((m - d)/se)       tests "candidate is better by m or more"
```

The test **passes when both p-values are below alpha**, which is the same as the
(1 - 2 alpha) interval (90% at the default alpha of 5%) lying strictly inside (-m, m). The
adjustment keeps the interval from collapsing to zero width when there are no discordant
questions, which would otherwise let a handful of questions "prove" equivalence.

The statistic in the record reads, for example:

```
paired-tost/agresti-min-wald n=2000 both_right=1500 pinned_only=100 candidate_only=100
both_wrong=300 diff=+0.000000 adj_diff=+0.000000 se=0.007082 ci90=[-0.011648,+0.011648]
margin=200bp alpha=500bp p_low=0.00237 p_high=0.00237 failed_pinned=0 failed_candidate=0
```

### What "pass" establishes, and what it does not

A pass establishes: **on this question set, with this grader, at the time of the run,
the candidate route's accuracy was within the margin (2 points by default) of the pinned
call's, at 5% significance**, with both arms sent the same pinned request.

A pass does **not** establish:

- that the candidate runs the same weights, quantisation or serving stack;
- that its answers are the same text, the same style, or equally good on anything the
  grader does not measure (tool calls, long-form writing, safety behaviour);
- equivalence on questions unlike the set (a maths set says little about code);
- that the route will stay equivalent: a supplier can change its deployment the next day;
- that the router head's odds transfer exactly. It bounds the accuracy gap on average;
  per-question odds could still be off for some kinds of question.

A **fail** does not show the routes differ. Often it only means too few questions: an
inconclusive run fails. Report it as "not shown equivalent", not as "worse".

### How many questions a 2-point margin needs

It is a large number, and anyone planning a live run should budget for it.

For a paired test the variance of one question's difference is about the **discordance
rate** `q`, the share of questions where exactly one arm is right. With no true difference,
80% power and alpha 5%:

```
n = (z(1 - alpha) + z(1 - beta/2))^2 * q / m^2
  = (1.6449 + 1.2816)^2 * q / 0.02^2
  = 8.5644 * q / 0.0004
  = 21,411 * q
```

| Discordance `q` | Questions needed | Calls (both arms) |
|---|---|---|
| 5% | 1,071 | 2,142 |
| 10% | 2,141 | 4,282 |
| 20% | 4,282 | 8,564 |
| 30% | 6,423 | 12,846 |

How high is `q` in practice? Even the **same** model answering the same questions twice
disagrees with itself on some of them, because sampling is random and a hard question can
go either way. On a benchmark where per-question success is often between 0 and 1, `q` of
10% to 20% between two runs of one model is plausible; on easy or very hard questions it is
lower. So plan on **roughly 2,000 to 4,500 questions per (entry, route) pair**, measure the
discordance on the run itself (it is in the statistic: `pinned_only + candidate_only` over
`n`), and treat anything under about 1,000 questions as unlikely to pass at 2 points.

If the routes really differ by half a point, the requirement grows, because only 1.5 points
of the margin are left: `(1.6449 + 0.8416)^2 * q / 0.015^2 = 27,478 * q`, so 2,748
questions at 10% discordance and 5,496 at 20%.

For comparison, an **unpaired** test of two 70%-accurate arms would need
`8.5644 * 2 * 0.7 * 0.3 / 0.0004 = 8,993` questions; pairing is what keeps the number in the
low thousands.

Cost follows from the call count. As an illustration only (not a quote): 2,141 questions
is 4,282 calls; at about one cent a call that is about $43, and with a reasoning model
writing thousands of tokens at tens of dollars per million output tokens it can be
several hundred dollars, per (entry, route) pair. The `[PAID ~$X]` line gives the bound for
the actual inputs.

`fugal_gateway.parity_tool.questions_needed` computes these numbers.

## Publishing a record

1. **Who signs.** The owner, or an operator the owner delegates to, with the parity
   signing key (Ed25519). The key lives in a file outside the repository (32 raw bytes,
   hex, base64 or unencrypted PKCS#8 PEM; `chmod 600`). The tool reads it from
   `--key-file` and never prints, logs or embeds it; only the key id appears. A mock run
   without `--key-file` signs with a throwaway key whose id starts `mock-ephemeral:`.
2. **Where the public key is pinned.** In the gateway's environment, as
   `FUGAL_GATEWAY_PARITY_KEYS=<key_id>=<public key>[,<key_id>=<public key>...]` (these are
   PUBLIC keys; the key id is the one the tool printed as `signed by key id: ...`, the key is
   the 32-byte public key, hex or base64). `FUGAL_GATEWAY_PARITY_DIR` names the parity root.
   Only records signed by a key in that list are read. A malformed entry, or the same key
   id twice, stops `fugal-gateway serve` at start. With no parity directory configured,
   nothing is eligible and `fugal/auto` stays on the pinned call. `FUGAL_GATEWAY_PARITY_MAX_AGE_S`
   optionally expires records by age.
3. **Where the record goes.** Copy the file, unchanged, to the gateway's parity root at the
   same relative path (`parity/<hash>/<route_id>.json`). The index re-reads the directory
   when files change; a record moved to another hash directory or renamed is rejected.
   Keep the results file named by `run.artifacts_sha256` with it, so the record can be
   re-graded: workspace honesty rules require every claim to trace to an archived,
   re-gradeable artifact.
4. **Never** publish a `mock` record as if it were evidence, and never sign a record by
   hand outside the tool.

## When a record goes stale

A record is tied to its exact inputs. It stops applying, and must be re-run, when:

- **the entry's pinned request changes.** Any change to `request_fields` (the model slug,
  `max_tokens`, `reasoning`, the provider order, `allow_fallbacks`) gives a new
  `entry_request_sha256`; the selector looks records up by that hash, so the old record is
  simply never found. The `max_tokens` in the hash is the ENTRY's own budget, not the
  buyer's: a buyer who asks for fewer tokens is still served by the same entry, the pick
  carries the same hash, and the same record applies. The selector admits such a capped
  call only after checking that it differs from the entry's request in `max_tokens` and
  nothing else. (Records signed before 2026-11-26 for a capped request were keyed on the
  capped call; they no longer match any pick and must be re-run against the entry's own
  request);
- **the system prompt, temperature or timeout change.** These are not in the hash today,
  so the gateway will not notice; whoever changes the house prompt must retire the records
  (delete them from the parity root) and re-run;
- **the candidate's upstream model or class changes.** The selector compares the record's
  signed `upstream_model` and `supplier_class` with the live route and ignores the record
  on a mismatch. A change the gateway cannot see (the host swaps weights behind the same
  model name, changes quantisation) also makes the record stale; re-run when a supplier
  announces one, and periodically in any case;
- **the question set or grader changes.** Old records stay valid for what they measured,
  but a new set is a new measurement;
- **age.** `FileParityIndex(max_age_s=...)` expires records by `run.started_at` for
  operators who want every pass to lapse; it is off by default.

Prices do not make a record stale: parity is about answers, not cost.
