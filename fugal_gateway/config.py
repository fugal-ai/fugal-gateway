"""Gateway configuration, read from the environment.

Where the old production server (``openfugu/fugu2.py``) had a variable for something, the
same name is read here, so a box's existing environment file keeps working:

- ``FUGAL_SUPABASE_URL``, ``FUGAL_SUPABASE_ANON_KEY``, ``FUGAL_SUPABASE_SERVICE_KEY``,
  ``FUGAL_FREE_DAILY_REQS``, ``FUGAL_FREE_DAILY_USD``, ``FUGAL_FREE_MONTHLY_USD``,
  ``FUGAL_PLATFORM_CACHE_S``: read by ``billing.supabase.SupabaseConfig.from_env``.
- ``FUGAL_BILL_MARGIN`` (plus the gateway's ``FUGAL_BILL_MARKUP_BP``,
  ``FUGAL_BILL_MARKUP_BP_BY_CLASS`` and
  ``FUGAL_PRICING_POLICY``): read by ``billing.pricing.PricingConfig.from_env``.
- ``FUGAL_API_KEY`` or ``OPENROUTER_API_KEY``: the OpenRouter key. Only the NAME of the
  variable that is set is kept here; the supplier adapter reads the value at call time.
- ``FUGAL_CORE_HEAD``, ``FUGAL_CORE_DIR`` and the router's own ``FUGAL_HEAD``,
  ``FUGAL_MODEL``, ``FUGAL_MENU``, ...: see ``cli.load_router``.
- ``FUGAL_CORS_ORIGINS``: as fugal-core's server reads it.
- every ``FUGU_*`` variable is mirrored onto ``FUGAL_*`` when the new name is unset
  (``mirror_legacy_env``), as the old server did for boxes not yet migrated.

Everything new is ``FUGAL_GATEWAY_*`` and is listed in ``GATEWAY_ENV``. Nothing here holds
a secret: keys stay in the environment and are read by the package that uses them.

Miner supply has its own block, ``MinerConfig`` and ``MINER_ENV``, read separately
(``MinerConfig.from_env``) so that a gateway with miner supply off, the default, reads
exactly the variables it read before. See ``docs/MINERS_OPERATIONS.md``.

Stake credits and gamma payments have theirs, ``CreditsConfig`` and ``CREDITS_ENV``
(``docs/CREDITS_OPERATIONS.md``). The two blocks share the chain settings: there is one
chain reader, configured by ``FUGAL_GATEWAY_CHAIN`` and ``FUGAL_GATEWAY_CHAIN_NETWORK``
(declared in ``MINER_ENV``, read by both blocks). No variable is declared in two mappings.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any

DEFAULT_PORT = 8090
DEFAULT_HOST = "127.0.0.1"

# name -> what it is. Printed by `fugal-gateway env` and used by the tests to check that
# nothing reads an undeclared variable.
GATEWAY_ENV: Mapping[str, str] = {
    "FUGAL_GATEWAY_HOST": "bind address (default 127.0.0.1)",
    "FUGAL_GATEWAY_PORT": "listen port (default 8090)",
    "FUGAL_GATEWAY_JOURNAL": "path of the request journal (SQLite, local disk). Required",
    "FUGAL_GATEWAY_CATALOG": "path of the product catalog JSON. Required for serve",
    "FUGAL_GATEWAY_SUPPLIERS": "path of the supplier connections JSON (optional)",
    "FUGAL_GATEWAY_SECRETS_DIR": "directory of supplier key files, one per supplier, mode "
    "600 (default: the suppliers file's secrets_dir, else /etc/fugal-gateway/secrets)",
    "FUGAL_GATEWAY_SUPPLIER_ATTESTATION": "path of the SayGM attestation status file the "
    "control timer writes (`fugal_gateway.attest.saygm refresh`) and serve reads; unset: a "
    "supplier declaring attestation saygm-tdx is never attested (docs/SAYGM_ATTESTATION.md)",
    "FUGAL_GATEWAY_VENICE_E2EE_STATUS": "serve, control: path of the Venice E2EE attestation "
    "status file control writes (FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S) and serve reads; a "
    "Venice e2ee-* route is offered only while its model's key there is under 15 minutes "
    "old, and never sent plaintext. Unset: those routes are never offered; in the sealed "
    "gateway a catalogue with them is a start error (docs/VENICE_E2EE.md)",
    "FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY": "1: in the sealed gateway, a supplier "
    "whose attestation check fails keeps serving, unattested (the feed and the operator view "
    "say so), instead of serving nothing; 0 (default): fail closed. Set while SayGM has not "
    "confirmed its new gateway (lead decision 2026-12-15, docs/SAYGM_ATTESTATION.md)",
    "FUGAL_GATEWAY_CANCEL_ON_DISCONNECT": "comma-separated supplier ids whose answer is "
    "CANCELLED at the supplier when the buyer disconnects (2026-12-06; default none: every "
    "answer is read to its end and billed as reported). Takes effect only for an adapter that "
    "declares it can (suppliers.base.CancelCapability: closing the stream stops the call and "
    "the supplier's usage can be read after the fact); set it for a supplier only after its "
    "launch-day paid cancel check passed",
    "FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S": "after a cancel, how long to look for the "
    "supplier's own usage of the cancelled call before billing the estimate of what was "
    "received (default 10; at least 1 and at most 10, so the lookup and the accounts end "
    "inside the run watchdog's 15 s margin; set it above the supplier's measured record lag, "
    "and do not switch on a supplier whose lag is above 10)",
    "FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS": "comma-separated supplier ids that may serve "
    "while their entry says verified_against_real_api: false (default none: a supplier "
    "that reports its own cost serves only after supplier-test passed and the flag is set)",
    "FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY": "1 lets a router pick (fugal/auto) be bought from "
    "a vetted gateway-side supplier (verified, carrying the pick's settings) for the picked "
    "model, besides the pinned call and parity-approved routes (default 0: the pinned-call "
    "rule as before; docs/CONTRACTS.md 3)",
    "FUGAL_GATEWAY_ROUTER_MINER_SUPPLY": "1 (with FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY) lets a "
    "router pick be served by a healthy miner route of the picked model priced at or under "
    "the pick's bill cap whose relay carries the pick's settings, without a parity record "
    "(owner decision 2026-12-29; default 0: miners need a parity record; docs/CONTRACTS.md 3)",
    "FUGAL_GATEWAY_ZDR_STATE": "path of the file keeping suppliers whose receipt refuted "
    "zero retention across restarts (default: zdr_refuted.json beside the journal; "
    "fugal-gateway zdr-refuted show|clear)",
    "FUGAL_GATEWAY_PRICES": "path of the refreshed price state the control process writes "
    "and serve reads (optional; docs/SUPPLIERS.md)",
    "FUGAL_GATEWAY_PRICE_REFRESH_S": "control: seconds between price refreshes; 0 (the "
    "default) is off",
    "FUGAL_GATEWAY_PRICE_MAX_STEP": "control: a refreshed price moving by more than this "
    "factor in one step is held and reported, not applied (default 2)",
    "FUGAL_GATEWAY_PRICE_MAX_DRIFT": "control: in total, a refreshed price may not move more "
    "than this factor from the last operator-confirmed price (default 2)",
    "FUGAL_GATEWAY_PRICE_STALE_INTERVALS": "control: a route whose price its source has not "
    "confirmed for this many refresh intervals, or a price file not written for as long, is "
    "a /health problem (default 6)",
    "FUGAL_GATEWAY_PRICE_MIN_LIST_BP": "control: never apply a refreshed rate below this "
    "share of list, in basis points (default 1000 = 10%)",
    "FUGAL_GATEWAY_PARITY_DIR": "directory of signed parity records (optional)",
    "FUGAL_GATEWAY_PARITY_KEYS": "pinned parity public keys: key_id=hex[,key_id=hex]",
    "FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256": "sha256 (hex) of the operator token that opens "
    "POST /v1/parity/chat/completions, the parity tool's miner arm; unset, that path is 404 "
    "(optional)",
    "FUGAL_GATEWAY_PARITY_MAX_AGE_S": "expire parity records older than this, in seconds "
    "(default 7776000, 90 days)",
    "FUGAL_GATEWAY_UNKNOWN_MODEL": "a model id that is not in the catalog: 'reject' (the "
    "default since 2026-12-05: 404 model_not_found, with a suggestion when one id obviously "
    "matches) or 'auto' (the old behaviour: the router picks, billed as fugal/auto, with "
    "X-Fugal-Model-Fallback: router)",
    "FUGAL_GATEWAY_KEY_SETTINGS": "1 reads each API key's monthly spend_limit_micro, "
    "spent_micro and spent_month from Supabase api_keys and refuses a key over its limit (402 "
    "key_limit_reached). Default 0: turn on only once those columns exist, or every API-key "
    "lookup fails. Needs FUGAL_GATEWAY_SETTLE_DETAIL=1 (serve refuses to start without it)",
    "FUGAL_GATEWAY_KEY_SUPPLIERS": "1 also reads each API key's supplier allow list "
    "(api_keys.allowed_suppliers, a text[] of supplier ids; NULL: every supplier) and serves "
    "its requests only from the suppliers it lists (400 no_allowed_supplier when none can "
    "serve the model). Default 0: every key may use every supplier. Turn on only once the "
    "column exists (docs/migrations/2026-12-14-key-suppliers.sql), or every API-key lookup "
    "fails (503). Needs FUGAL_GATEWAY_KEY_SETTINGS=1 (serve refuses to start without it)",
    "FUGAL_GATEWAY_SETTLE_DETAIL": "1 sends settle_request the request's key id, model, "
    "public supplier label and class, and token counts (p_key_id, p_model, p_supplier, "
    "p_supplier_class, p_input_tokens, p_output_tokens). Default 0: turn on only once the "
    "function takes them, or every settlement is refused and retried",
    "FUGAL_GATEWAY_ZDR_WATCH_S": "seconds between readings of OpenRouter's public "
    "zero-retention endpoint list (one free keyless GET); a zero-retention route that could "
    "reach an endpoint with safety retention, or whose allow-listed providers vanished, goes "
    "out of service at once. REQUIRED for Zero retention to serve: the zero-retention routes "
    "serve only on a good reading newer than FUGAL_GATEWAY_ZDR_MAX_AGE_S. 0 (the default) is "
    "off, and then the zero-retention routes serve nothing (since 2026-12-14 no buyer input "
    "selects them: presets were removed); 900 is the suggested "
    "production value",
    "FUGAL_GATEWAY_ZDR_MAX_AGE_S": "how old the last good zero-retention reading may be "
    "before the zero-retention routes stop serving (default: three FUGAL_GATEWAY_ZDR_WATCH_S "
    "intervals)",
    "FUGAL_GATEWAY_UNPURCHASED_ABSORB_LIMIT_USD": "once this much has counted toward the "
    "brake of an account that has never bought credit (per answer, the supplier's cost above "
    "what the account was billed, beyond max(1 micro-dollar, the bill); never a supplier "
    "fault the buyer cannot cause), that account's paid requests are refused 402 until it "
    "buys credit (default 0.05; read from the journal, so it survives restarts)",
    "FUGAL_GATEWAY_SUBSIDY_DAILY_USD": "serve: the most the house pays per UTC day on "
    "subsidized routes (catalog subsidized: true; cost minus the buyer's charge, summed over "
    "every answer, read from the journal so it survives restarts). Each request on such a "
    "route first reserves its worst case against what is left; once it cannot, the routes are "
    "not offered until 00:00 UTC and a product served only by them is refused 503 "
    "product_paused. Default 0: subsidized routes are never offered (owner decision "
    "2026-12-15: $5, set in the sealed compose so it is measured)",
    "FUGAL_GATEWAY_ABSORBED_PROBLEM_USD": "the operator /health lists a problem when the house "
    "absorbed more than this for never-bought accounts within "
    "FUGAL_GATEWAY_ABSORBED_WINDOW_S (default 1.00)",
    "FUGAL_GATEWAY_ABSORBED_WINDOW_S": "the window for FUGAL_GATEWAY_ABSORBED_PROBLEM_USD, in "
    "seconds (default 3600)",
    "FUGAL_GATEWAY_PROMPT_TOKENS": "per supplier, whether its prompt_tokens counts its cache "
    "reads and cache writes, as supplier=READS/WRITES pairs, comma-separated, each in (counted), "
    "out (not counted) or detect (the default for every supplier: read from each answer's "
    "counts), e.g. openrouter=in/out. Pin a supplier only from its paid release check "
    "(the operator runbook); an OpenAI-wire supplier only",
    "FUGAL_GATEWAY_USAGE_DETAIL": "1 sends each settled request's detail for the Usage page "
    "(preset, cached tokens, unit prices, cost basis, cap, router time) to "
    "record_settlement_detail after the settlement is confirmed; best effort, never money. "
    "Default 0. A web database without the function is logged once and asked again every 10 "
    "minutes",
    "FUGAL_GATEWAY_RATE_LIMIT": "answers per minute for an account the free tier alone serves "
    "(no credit, no stake allowance); /v1/route gets max(2x, 12) per IP (default 6; 0 turns "
    "this limit off)",
    "FUGAL_GATEWAY_RATE_LIMIT_PAID": "answers per minute for an account that has bought credit "
    "(account_state.purchased_ever true) or a hotkey account (default 600; 0 off)",
    "FUGAL_GATEWAY_RATE_LIMIT_NEW": "answers per minute for an account that has never bought "
    "credit, or whose purchase is unknown, and pays from its starter credit or stake "
    "allowance (default 60; 0 off)",
    "FUGAL_GATEWAY_PICK_TIMEOUT_S": "seconds a started router pass may take before a 503 "
    "(default 90: a 2,048-token prompt took about 21 s on the production box, 35 s under a "
    "2-core quota)",
    "FUGAL_GATEWAY_PICK_WAIT_S": "seconds a request may wait for the router to be free "
    "before a 503 (default 60)",
    "FUGAL_GATEWAY_PICK_QUEUE": "requests that may wait for the router at once; one more "
    "is refused at once with a 503 (default 16)",
    "FUGAL_GATEWAY_ROUTE_QUEUE": "anonymous /v1/route requests that may wait for the router "
    "at once, behind every waiting answer and never in its places (default 4)",
    "FUGAL_GATEWAY_ROUTE_ROUTER_S": "estimated router seconds per minute one address may use "
    "on /v1/route (default 22: one query at the router's 2,048-token estimate; 0 off)",
    "FUGAL_GATEWAY_PICK_WORKERS": "router passes running at once (default 1: the router "
    "runs one pass at a time behind its own lock)",
    "FUGAL_GATEWAY_ROUTER_CAPACITY_S": "estimated router seconds the box can run per minute, "
    "the base of the per-account router budgets (default 60 x FUGAL_GATEWAY_PICK_WORKERS: "
    "one worker runs one pass at a time, 60 real seconds a minute)",
    "FUGAL_GATEWAY_ROUTER_S_PER_TOKEN": "estimated router seconds per prompt token, for the "
    "queue order, Retry-After and admission to every router-time budget (default 0.010, "
    "measured on the production box 2026-12-05 with the pass on 4 threads; re-measure after "
    "a hardware or router change). A pick's charge is re-sized to its measured pass after it "
    "runs",
    "FUGAL_GATEWAY_ROUTER_PASS_FIXED_S": "the fixed part of the router pass estimate, seconds "
    "per pass whatever the prompt (default 0.8: a 7-word pass took 0.9 s on the production box "
    "2026-12-05)",
    "FUGAL_GATEWAY_ROUTER_BYTES_PER_TOKEN": "UTF-8 bytes per token in the router pass estimate "
    "(default 2: conservative; English is about 4, CJK, emoji and code 1.5 to 3)",
    "FUGAL_GATEWAY_PICK_SHARE_PCT": "percent of the router capacity one account that has "
    "bought credit may use per minute for fugal/auto picks (default 40: 24 s a minute on "
    "one worker; 0 off)",
    "FUGAL_GATEWAY_PICK_SHARE_NEW_PCT": "percent of the router capacity one free-tier or "
    "never-bought account, and one address of such accounts, may use per minute for "
    "fugal/auto picks (default 20: 12 s a minute on one worker; 0 off)",
    "FUGAL_GATEWAY_PICK_QUEUED": "fugal/auto picks one account that has bought credit may have "
    "waiting for the router at once; one more is a 429 (default 2; 0 off)",
    "FUGAL_GATEWAY_PICK_QUEUED_NEW": "the same for a free-tier or never-bought account "
    "(default 1; 0 off)",
    "FUGAL_GATEWAY_STICKY_PICK_S": "fugal/auto picks once per conversation: seconds a "
    "conversation's first pick is reused after its last turn (handlers/sticky.py; default 0: "
    "off, every turn runs the router)",
    "FUGAL_GATEWAY_STICKY_PICK_MAX": "conversations whose pick is held at once, least recently "
    "used dropped first (default 20000)",
    "FUGAL_GATEWAY_SUPPLIER_CHECK_S": "seconds between checks of the OpenRouter key against "
    "its free key endpoint (no inference), shown in /health; first check at start "
    "(default 300; 0 off)",
    "FUGAL_GATEWAY_SUPPLIER_WATCH_S": "seconds between reads of each gateway-side supplier's "
    "prepaid balance (free reads, where its entry has a balance_source); a supplier out for "
    "its balance leaves selection and the price feed (default 0: off; 30 or more when on; "
    "fugal_gateway/suppliers/watch.py)",
    "FUGAL_GATEWAY_SUPPLIER_OUT_USD": "supplier watch: a prepaid balance below this is out "
    "(default 0.50)",
    "FUGAL_GATEWAY_SUPPLIER_LOW_USD": "supplier watch: a prepaid balance below this is "
    "degraded and alerted; a supplier comes back to ok only at this plus 10% (default 5.00)",
    "FUGAL_GATEWAY_SERVED_S": "seconds between computations of the public served totals "
    "(answers billed and their tokens, from the journal; /health served). Default 0: off; "
    "60 or more when on (fugal_gateway/served.py)",
    "FUGAL_GATEWAY_MEASURED_S": "seconds between computations of the measured prices (what "
    "customers paid against list, per model, from the journal) shown in /v1/prices "
    "(default 0: off; 60 or more when on; fugal_gateway/measured.py)",
    "FUGAL_GATEWAY_UPTIME_S": "seconds between computations of the public uptime per model "
    "(requests answered over requests that reached a supplier, last 7 days, from the journal) "
    "shown in /v1/prices (default 0: off; 60 or more when on, 300 suggested; "
    "fugal_gateway/uptime.py). The outcomes are recorded whatever this is",
    "FUGAL_GATEWAY_UPTIME_MIN_REQUESTS": "uptime per model: counted requests a model needs "
    "in the 7-day window before its figure is published (default 100; at least 20)",
    "FUGAL_GATEWAY_MEASURED_WINDOW_S": "measured prices: the window, seconds (default 604800, "
    "7 days)",
    "FUGAL_GATEWAY_MEASURED_MIN_REQUESTS": "measured prices: requests a model needs in the "
    "window before its figure is published (default 50)",
    "FUGAL_GATEWAY_MEASURED_MIN_ACCOUNTS": "measured prices: distinct paying accounts a model "
    "needs in the window (default 5; at least 2)",
    "FUGAL_GATEWAY_MEASURED_MIN_USD": "measured prices: list value a model needs in the "
    "window, dollars (default 5.00)",
    "FUGAL_GATEWAY_TYPICAL_S": "seconds between computations of the typical prices (the "
    "median share of the official price customers were charged, per model and supplier, "
    "from the journal) that /v1/prices shows as price_basis measured (default 0: off, every "
    "typical price is then the supplier's own estimate; 60 or more when on; "
    "fugal_gateway/typical.py)",
    "FUGAL_GATEWAY_TYPICAL_WINDOW_S": "typical prices: the window, seconds (default 604800, "
    "7 days)",
    "FUGAL_GATEWAY_TYPICAL_MIN_REQUESTS": "typical prices: requests a model and supplier need "
    "in the window before a measured figure is shown (default 20)",
    "FUGAL_GATEWAY_TYPICAL_MIN_ACCOUNTS": "typical prices: distinct paying accounts those "
    "requests must come from (default 3; at least 2)",
    "FUGAL_GATEWAY_GRACE_S": "seconds to keep reading upstream after a client leaves (10)",
    "FUGAL_GATEWAY_NAMED_TIMEOUT_S": "upstream timeout for a named-model call (default 180)",
    "FUGAL_GATEWAY_MINER_OUTPUT_TOLERANCE_BP": "a miner's reported output this far over the "
    "max_tokens sent, in basis points of it, is billed at the cap and is not an accounting "
    "anomaly (default 1000 = 10%)",
    "FUGAL_GATEWAY_MINER_OUTPUT_TOLERANCE_TOKENS": "the same tolerance's floor in tokens "
    "(default 32)",
    "FUGAL_GATEWAY_LOOKUP_ZERO_COST_GENERATIONS": "designed, not built: when on, a "
    "reported-cost answer whose only usage frame is the non-credible zero one is marked "
    "generation_lookup on its request log line (the lookup itself waits for the owner's "
    "decision; default off)",
    "FUGAL_GATEWAY_INPUT_BOUND_MARGIN_BP": "a miner's reported input is billed up to the "
    "gateway's own prompt estimate times this, in basis points, plus the model's catalog "
    "input_allowance_tokens (default 12500 = 1.25x)",
    "FUGAL_GATEWAY_OPEN_DEADLINE_S": "how long a journal row may stay OPEN (default 3600)",
    "FUGAL_GATEWAY_RECONCILE_S": "seconds between reconciler passes (default 5)",
    "FUGAL_GATEWAY_RECONCILE_IN_SERVE": "also run the reconciler inside serve (default 1)",
    "FUGAL_GATEWAY_ALLOW_HOSTS": "extra Host header values accepted on a loopback bind",
    "FUGAL_GATEWAY_TRUSTED_PROXIES": "peer addresses or CIDR ranges whose X-Forwarded-For is "
    "believed, comma separated (default loopback only: 127.0.0.0/8,::1/128)",
    "FUGAL_GATEWAY_FREE_MAX_TOKENS": "max_tokens cap on a free-tier answer (default 4096)",
    "FUGAL_GATEWAY_MAX_RUNNING_FREE": "answers running at once per free-tier account (default 2)",
    "FUGAL_GATEWAY_MAX_RUNNING_PAID": "answers running at once per paid account (default 32 "
    "since 2026-12-13: agent clients run several at once; each still holds its own "
    "reservation; was 8)",
    "FUGAL_GATEWAY_MAX_IN_FLIGHT": "requests in flight across the whole gateway (an answer "
    "until it and its supplier read end); above it a request is refused at once with 503 "
    "at_capacity and Retry-After (default 128; load test 2026-12-07)",
    "FUGAL_GATEWAY_MAX_BODY_BYTES": "largest answer request body (/v1/chat/completions, "
    "/v1/messages) in bytes; above it 400 (default 16777216, 16 MiB, since 2026-12-13: long "
    "agent sessions and base64 images; was 1 MiB)",
    "FUGAL_GATEWAY_BODY_READ_S": "idle seconds a request body may pause without a byte "
    "arriving (whole-body cap: 8x this, 120 s by default); past either 408 body_timeout and "
    "the request's slot is given back (default 15; review 7 and review 8)",
    "FUGAL_GATEWAY_SEND_STALL_S": "seconds a write to the buyer may make no progress (the buyer "
    "stopped reading) before the buyer is treated as gone, as on a disconnect (default 60)",
    "FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED": "paid answers running at once per account that "
    "has never bought credit, only the starter credit, or whose purchase is unknown (default 4)",
    "FUGAL_GATEWAY_MAX_RUNNING_UNAUTH": "credential checks running at once per address (default 4)",
    "FUGAL_GATEWAY_AUTH_FAILS_PER_MIN": "failed credential checks per address per minute "
    "before the address is refused without asking Supabase (default 20; 0 off)",
    "FUGAL_GATEWAY_ENFORCE_MODEL_ECHO": "withhold the bill on a model echo mismatch for every "
    "supplier class (default 0: miners only; others are logged and counted)",
    "FUGAL_GATEWAY_OPENROUTER_MAX_PRICE": "send the product's official price as "
    "provider.max_price on every plain OpenRouter route, so no dearer host is chosen (default "
    "1; 0 sends no price limit; review 8)",
    "FUGAL_GATEWAY_PROCESSES": "serving processes behind one journal: must be 1 (reservations "
    "and limits are in memory); serve refuses anything else",
    "FUGAL_GATEWAY_LOG_LEVEL": "log level (default INFO)",
}

# Variables the old server read that the gateway deliberately does not. `serve` names the
# ones that are set, so a cutover does not silently lose a brake somebody relied on.
RETIRED_ENV: Mapping[str, str] = {
    "FUGAL_SERVE_TOKEN": "the full-access bearer token is gone; every answer needs an account",
    "FUGAL_GOOGLE_CLIENT_ID": "Google sign-in is retired (the endpoints answer 503)",
    "FUGAL_SESSION_SECRET": "cookie sessions are retired",
    "FUGAL_SESSION_TTL_DAYS": "cookie sessions are retired",
    "FUGAL_COOKIE_SECURE": "cookie sessions are retired",
    "FUGAL_USER_DAILY_REQS": "the in-memory quota is gone; the ledger's free tier applies",
    "FUGAL_USER_DAILY_USD": "the in-memory quota is gone; the ledger's free tier applies",
    "FUGAL_VECTOR": "the July built-in router is gone; the router is fugal-core",
    "FUGAL_GATEWAY_DEFAULT_PRESET": "presets were removed (2026-12-14, launch gate 11); every "
    "request may use every supplier its API key allows (FUGAL_GATEWAY_KEY_SUPPLIERS)",
}


DEFAULT_TRUSTED_PROXIES = ("127.0.0.0/8", "::1/128")
DEFAULT_PARITY_MAX_AGE_S = 90 * 86400.0

UNKNOWN_MODEL_AUTO = "auto"
UNKNOWN_MODEL_REJECT = "reject"


class ConfigError(ValueError):
    """Configuration that must stop the process before it serves anything."""


def mirror_legacy_env(env: MutableMapping[str, str]) -> list[str]:
    """Copy each ``FUGU_<X>`` onto ``FUGAL_<X>`` unless the new name is already set.
    Returns the new names that were filled in (names only, never values)."""
    filled = []
    for key in [k for k in env if k.startswith("FUGU_")]:
        new = "FUGAL_" + key[5:]
        if new not in env:
            env[new] = env[key]
            filled.append(new)
    return sorted(filled)


def _text(env: Mapping[str, str], name: str, default: str = "") -> str:
    v = (env.get(name) or "").strip()
    return v if v else default


_PROMPT_COUNT = re.compile(r"^([a-z0-9][a-z0-9_.-]{0,63})=(in|out|detect)/(in|out|detect)$")


def _prompt_counts(env: Mapping[str, str], name: str) -> tuple[tuple[str, tuple[str, str]], ...]:
    """``supplier=READS/WRITES`` pairs, comma-separated (``openrouter=in/out``)."""
    out: dict[str, tuple[str, str]] = {}
    for part in _text(env, name).split(","):
        item = part.strip()
        if not item:
            continue
        m = _PROMPT_COUNT.fullmatch(item)
        if m is None:
            raise ConfigError(
                f"{name}: each item is supplier=READS/WRITES, each in, out or detect "
                "(openrouter=in/out)"
            )
        if m.group(1) in out:
            raise ConfigError(f"{name}: supplier {m.group(1)!r} is named twice")
        out[m.group(1)] = (m.group(2), m.group(3))
    return tuple(sorted(out.items()))


_PROVIDER_ID = re.compile(r"^[a-z0-9_-]{1,64}$")  # the relay upstream list's provider pattern


def _provider_list(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    """A comma-separated list of relay provider ids, sorted and without repeats."""
    out: set[str] = set()
    for part in _text(env, name).split(","):
        item = part.strip()
        if not item:
            continue
        if not _PROVIDER_ID.fullmatch(item):
            raise ConfigError(f"{name}: provider ids are [a-z0-9_-], comma-separated")
        out.add(item)
    return tuple(sorted(out))


def _number(env: Mapping[str, str], name: str, default: float, *, low: float = 0.0) -> float:
    raw = _text(env, name)
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if v != v or v < low:  # NaN, or below the floor
        raise ConfigError(f"{name} must be at least {low:g}")
    return v


# The longest usage lookup after a cancel (review 6). The lookup runs inside the run's
# watchdog (``handlers.run.WATCHDOG_MARGIN_S``, 15 s past the attempt cap and the grace): a
# buyer who leaves just before the cap must still be billed before it fires, so the window
# leaves 5 s of that margin for the accounts' own writes.
CANCEL_USAGE_WINDOW_MIN_S = 1.0
CANCEL_USAGE_WINDOW_MAX_S = 10.0


def _cancel_window(env: Mapping[str, str]) -> float:
    name = "FUGAL_GATEWAY_CANCEL_USAGE_WINDOW_S"
    v = _number(env, name, CANCEL_USAGE_WINDOW_MAX_S, low=CANCEL_USAGE_WINDOW_MIN_S)
    if v > CANCEL_USAGE_WINDOW_MAX_S:
        raise ConfigError(
            f"{name} must be at most {CANCEL_USAGE_WINDOW_MAX_S:g} seconds (inside the run "
            "watchdog's margin)"
        )
    return v


def _off_or_at_least(env: Mapping[str, str], name: str, minimum: float) -> float:
    """A switch-and-interval variable: 0 (off, the default) or a finite number of seconds
    at least ``minimum``. Anything else is a ConfigError."""
    import math

    v = _number(env, name, 0.0)
    if v != 0 and (not math.isfinite(v) or v < minimum):
        raise ConfigError(f"{name} must be 0 (off) or {minimum:g} seconds or more")
    return v


def _usd(env: Mapping[str, str], name: str, default: str) -> int:
    """A dollar amount (plain decimal text) as picodollars, exactly."""
    from fugal_gateway.contracts.money import MoneyError, usd_text_to_pico

    try:
        return usd_text_to_pico(_text(env, name, default))
    except MoneyError:
        raise ConfigError(f"{name} must be a dollar amount such as 0.50") from None


def _integer(env: Mapping[str, str], name: str, default: int, *, low: int = 0) -> int:
    raw = _text(env, name)
    if not raw:
        return default
    if not raw.isdigit():
        raise ConfigError(f"{name} must be a whole number")
    v = int(raw)
    if v < low:
        raise ConfigError(f"{name} must be at least {low}")
    return v


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _text(env, name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be 0 or 1")


def _list(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in _text(env, name).split(",") if p.strip())


def _sha256_hex(e: Mapping[str, str], name: str) -> str:
    """The documented form: exactly 64 lower-case hex characters (``sha256sum``'s output),
    else the process refuses to start. Never the token itself."""
    text = _text(e, name)
    if text and (len(text) != 64 or any(c not in "0123456789abcdef" for c in text)):
        raise ConfigError(
            f"{name} wants the token's sha256 as 64 lower-case hex characters, not the token"
        )
    return text


def parse_parity_keys(text: str) -> dict[str, str]:
    """``"key-1=<64 hex>,key-2=<base64>"`` -> ``{key_id: public key text}``. These are
    PUBLIC keys; the value is validated when the parity index loads it."""
    out: dict[str, str] = {}
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        key_id, sep, value = part.partition("=")
        key_id, value = key_id.strip(), value.strip()
        if not sep or not key_id or not value:
            raise ConfigError("FUGAL_GATEWAY_PARITY_KEYS wants key_id=public_key[,...]")
        if key_id in out:
            raise ConfigError(f"FUGAL_GATEWAY_PARITY_KEYS names {key_id!r} twice")
        out[key_id] = value
    return out


def parse_networks(text: str, name: str) -> tuple[str, ...]:
    """``"127.0.0.1, 172.18.0.0/16"`` -> normalised network texts. A bare address is a
    one-address network. Anything that is not an address or a CIDR range is refused."""
    out = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        try:
            out.append(str(ipaddress.ip_network(part, strict=False)))
        except ValueError:
            raise ConfigError(f"{name}: {part!r} is not an address or CIDR range") from None
    return tuple(dict.fromkeys(out))


def openrouter_key_env(env: Mapping[str, str]) -> str:
    """The NAME of the variable holding the OpenRouter key: ``FUGAL_API_KEY`` if it is
    set (the old server's first choice), else ``OPENROUTER_API_KEY``."""
    return "FUGAL_API_KEY" if _text(env, "FUGAL_API_KEY") else "OPENROUTER_API_KEY"


@dataclass(frozen=True)
class GatewayConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    cors_origins: tuple[str, ...] = ()
    allow_hosts: tuple[str, ...] = ()

    # docs/WEB_CONTRACT.md "Model field in": what an id the catalog does not list means
    # (refused by default since 2026-12-05, the owner's decision).
    unknown_model: str = UNKNOWN_MODEL_REJECT

    # Per-key settings (docs/CONTRACTS.md section 3b): spend limits, and since 2026-12-14
    # (launch gate 11, presets removed) the key's supplier allow list.
    key_settings: bool = False
    key_suppliers: bool = False
    settle_detail: bool = False
    usage_detail: bool = False  # FUGAL_GATEWAY_USAGE_DETAIL (2026-12-05)
    zdr_watch_s: float = 0.0  # FUGAL_GATEWAY_ZDR_WATCH_S (2026-12-05): 0 is off
    zdr_max_age_s: float = 0.0  # FUGAL_GATEWAY_ZDR_MAX_AGE_S: 0 means three intervals
    # FUGAL_GATEWAY_PROMPT_TOKENS (2026-12-05): supplier id -> (reads, writes), each "in",
    # "out" or "detect"; a supplier not named detects.
    prompt_counts: tuple[tuple[str, tuple[str, str]], ...] = ()
    # What the house may absorb above a never-bought account's reservations before that
    # account's paid requests are refused, and the operator alarm over a window (2026-12-05).
    unpurchased_absorb_limit_pico: int = 50_000_000_000  # $0.05
    absorbed_problem_pico: int = 1_000_000_000_000  # $1.00
    # The most the house pays per UTC day on subsidized routes (2026-12-15,
    # FUGAL_GATEWAY_SUBSIDY_DAILY_USD; ``billing.subsidy``). 0: they are never offered.
    subsidy_daily_pico: int = 0
    absorbed_window_s: float = 3600.0

    # Limits (docs/WEB_CONTRACT.md "Limits"). Answers per minute per account, by account
    # (``handlers.answer.answers_per_min``): the free-tier figure is the old server's.
    rate_limit_per_min: int = 6
    rate_limit_paid_per_min: int = 600
    rate_limit_new_per_min: int = 60
    route_query_max_chars: int = 8000

    # The pick is one blocking forward pass behind the router's lock (handlers/picks.py).
    pick_timeout_s: float = 90.0
    pick_wait_s: float = 60.0
    pick_workers: int = 1
    pick_queue: int = 16
    route_queue: int = 4
    route_router_s_per_min: float = 22.0
    # Router time for answer picks, per account (handlers/limits.RouterShare): a share of
    # the capacity (0: 60 x pick_workers), and picks waiting in the queue per account.
    router_capacity_s: float = 0.0
    router_s_per_token: float = 0.010
    # The pass estimate's fixed cost and its bytes per token (handlers/picks.py, 2026-12-05).
    router_pass_fixed_s: float = 0.8
    router_bytes_per_token: float = 2.0
    pick_share_pct: float = 40.0
    pick_share_new_pct: float = 20.0
    pick_queued: int = 2
    pick_queued_new: int = 1
    # Pick once per conversation (handlers/sticky.py, 2026-12-17): a fugal/auto
    # conversation's later turns reuse its first pick for this long after their last use
    # (0: off, every turn runs the router), at most this many conversations held.
    sticky_pick_s: float = 0.0
    sticky_pick_max: int = 20_000

    supplier_check_s: float = 300.0  # the pinned supplier's key check (0: off)
    # The supplier watch (suppliers/watch.py): off at 0. Balances in picodollars.
    supplier_watch_s: float = 0.0
    supplier_out_pico: int = 500_000_000_000
    supplier_low_pico: int = 5_000_000_000_000
    # Measured prices (measured.py): off at 0.
    measured_s: float = 0.0
    served_s: float = 0.0  # the public served totals (served.py): off at 0
    # The public uptime per model (uptime.py): off at 0; its sample threshold.
    uptime_s: float = 0.0
    uptime_min_requests: int = 100
    measured_window_s: int = 604_800
    measured_min_requests: int = 50
    measured_min_accounts: int = 5
    measured_min_pico: int = 5_000_000_000_000
    # Typical prices (typical.py): off at 0.
    typical_s: float = 0.0
    typical_window_s: int = 604_800
    typical_min_requests: int = 20
    typical_min_accounts: int = 3

    # Requests in flight across the gateway (handlers/admission.py); above it, 503.
    max_in_flight: int = 128
    # The largest answer request body (2026-12-13, owner plan B2: was 1 MiB, which refused
    # long agent sessions and a couple of base64 images that OpenRouter serves).
    max_body_bytes: int = 16 * 1024 * 1024
    body_read_s: float = 15.0  # idle seconds per body chunk (8x whole-body cap), else 408
    send_stall_s: float = 60.0  # a write to the buyer without progress: buyer gone
    grace_s: float = 10.0  # CONTRACTS section 5: keep reading upstream after a disconnect
    named_timeout_s: float = 180.0
    # Miner usage bounds (handlers.run): a provider may overshoot the output cap a little
    # (max of the two below), and may add input tokens on its side (the allowance).
    miner_output_tolerance_bp: int = 1000
    miner_output_tolerance_tokens: int = 32
    input_bound_margin_bp: int = 12_500
    # Designed, not built (docs/CONTRACTS.md section 4): look a reported-cost answer whose
    # only usage frame is the non-credible zero one up at the supplier's generation record
    # before settling it. Today the flag only marks such rows on the request log.
    lookup_zero_cost_generations: bool = False
    drain_timeout_s: float = 30.0

    journal_path: str = ""
    open_deadline_s: float = 3600.0
    catalog_path: str = ""
    suppliers_path: str = ""
    secrets_dir: str = ""
    saygm_attestation_path: str = ""
    venice_e2ee_status_path: str = ""
    supplier_attestation_advisory: bool = False
    allow_unverified_suppliers: frozenset[str] = frozenset()
    # Suppliers whose answer is cancelled on a buyer disconnect (review 5; default none).
    cancel_on_disconnect: frozenset[str] = frozenset()
    cancel_usage_window_s: float = 10.0
    zdr_state_path: str = ""
    router_vetted_supply: bool = False
    router_miner_supply: bool = False
    prices_path: str = ""
    price_refresh_s: float = 0.0
    price_max_step: int = 2
    price_max_drift: int = 2
    price_stale_intervals: int = 6
    price_min_list_bp: int = 1000
    parity_dir: str = ""
    parity_keys: Mapping[str, str] = field(default_factory=dict)
    parity_max_age_s: float | None = DEFAULT_PARITY_MAX_AGE_S
    parity_call_token_sha256: str = ""

    # Exposure (billing.exposure) and the limits ahead of authentication.
    trusted_proxies: tuple[str, ...] = DEFAULT_TRUSTED_PROXIES
    free_max_tokens: int = 4096
    max_running_free: int = 2
    max_running_paid: int = 32
    max_running_unpurchased: int = 4
    max_running_unauth: int = 4
    auth_fails_per_min: int = 20
    enforce_model_echo: bool = False
    # Plain OpenRouter routes send the official row as provider.max_price (review 8).
    openrouter_max_price: bool = True
    processes: int = 1

    reconcile_interval_s: float = 5.0
    reconcile_in_serve: bool = True

    openrouter_key_env: str = "OPENROUTER_API_KEY"
    log_level: str = "INFO"

    @property
    def route_rate_limit_per_min(self) -> int:
        """``/v1/route`` per IP: the old server's ``max(rate_limit * 2, 12)``, from the
        free-tier answer limit (the preview is free, and a router pass costs the box)."""
        return max(self.rate_limit_per_min * 2, 12)

    @property
    def router_capacity(self) -> float:
        """Estimated router seconds the box runs per minute: the setting, or 60 per worker."""
        return self.router_capacity_s if self.router_capacity_s > 0 else 60.0 * self.pick_workers

    @property
    def router_s_per_min(self) -> float:
        """Router seconds per minute for fugal/auto picks, one account that bought credit."""
        return round(self.router_capacity * self.pick_share_pct / 100.0, 3)

    @property
    def router_s_per_min_new(self) -> float:
        """The same for a free-tier or never-bought account (and per address of them)."""
        return round(self.router_capacity * self.pick_share_new_pct / 100.0, 3)

    @property
    def answers_per_min_ceiling(self) -> int:
        """The largest per-account answer limit (0 when any of them is off): checked before
        the account is read, so a flood is refused without a ledger read."""
        limits = (
            self.rate_limit_per_min,
            self.rate_limit_paid_per_min,
            self.rate_limit_new_per_min,
        )
        return 0 if min(limits) <= 0 else max(limits)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GatewayConfig:
        e = os.environ if env is None else env
        level = _text(e, "FUGAL_GATEWAY_LOG_LEVEL", "INFO").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ConfigError("FUGAL_GATEWAY_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        unknown = _text(e, "FUGAL_GATEWAY_UNKNOWN_MODEL", UNKNOWN_MODEL_REJECT).lower()
        if unknown not in (UNKNOWN_MODEL_AUTO, UNKNOWN_MODEL_REJECT):
            raise ConfigError("FUGAL_GATEWAY_UNKNOWN_MODEL must be 'auto' or 'reject'")
        key_settings = _flag(e, "FUGAL_GATEWAY_KEY_SETTINGS", False)
        key_suppliers = _flag(e, "FUGAL_GATEWAY_KEY_SUPPLIERS", False)
        if key_suppliers and not key_settings:
            raise ConfigError(
                "FUGAL_GATEWAY_KEY_SUPPLIERS=1 needs FUGAL_GATEWAY_KEY_SETTINGS=1: a key's "
                "supplier list is read with its other settings"
            )
        settle_detail = _flag(e, "FUGAL_GATEWAY_SETTLE_DETAIL", False)
        if key_settings and not settle_detail:
            raise ConfigError(
                "FUGAL_GATEWAY_KEY_SETTINGS=1 needs FUGAL_GATEWAY_SETTLE_DETAIL=1: a key's "
                "spend (spent_micro) is only counted by settlements that name the key, so "
                "without it every spend limit would be checked against a spend that never "
                "grows"
            )
        return cls(
            key_settings=key_settings,
            key_suppliers=key_suppliers,
            settle_detail=settle_detail,
            usage_detail=_flag(e, "FUGAL_GATEWAY_USAGE_DETAIL", False),
            zdr_watch_s=_number(e, "FUGAL_GATEWAY_ZDR_WATCH_S", 0.0, low=0.0),
            zdr_max_age_s=_number(e, "FUGAL_GATEWAY_ZDR_MAX_AGE_S", 0.0, low=0.0),
            prompt_counts=_prompt_counts(e, "FUGAL_GATEWAY_PROMPT_TOKENS"),
            unpurchased_absorb_limit_pico=_usd(
                e, "FUGAL_GATEWAY_UNPURCHASED_ABSORB_LIMIT_USD", "0.05"
            ),
            absorbed_problem_pico=_usd(e, "FUGAL_GATEWAY_ABSORBED_PROBLEM_USD", "1.00"),
            subsidy_daily_pico=_usd(e, "FUGAL_GATEWAY_SUBSIDY_DAILY_USD", "0"),
            absorbed_window_s=_number(e, "FUGAL_GATEWAY_ABSORBED_WINDOW_S", 3600.0, low=1.0),
            unknown_model=unknown,
            host=_text(e, "FUGAL_GATEWAY_HOST", DEFAULT_HOST),
            port=_integer(e, "FUGAL_GATEWAY_PORT", DEFAULT_PORT, low=1),
            cors_origins=_list(e, "FUGAL_CORS_ORIGINS"),
            allow_hosts=_list(e, "FUGAL_GATEWAY_ALLOW_HOSTS"),
            rate_limit_per_min=_integer(e, "FUGAL_GATEWAY_RATE_LIMIT", 6),
            rate_limit_paid_per_min=_integer(e, "FUGAL_GATEWAY_RATE_LIMIT_PAID", 600),
            rate_limit_new_per_min=_integer(e, "FUGAL_GATEWAY_RATE_LIMIT_NEW", 60),
            pick_timeout_s=_number(e, "FUGAL_GATEWAY_PICK_TIMEOUT_S", 90.0, low=0.001),
            pick_wait_s=_number(e, "FUGAL_GATEWAY_PICK_WAIT_S", 60.0, low=0.001),
            pick_queue=_integer(e, "FUGAL_GATEWAY_PICK_QUEUE", 16),
            route_queue=_integer(e, "FUGAL_GATEWAY_ROUTE_QUEUE", 4),
            route_router_s_per_min=_number(e, "FUGAL_GATEWAY_ROUTE_ROUTER_S", 22.0),
            router_capacity_s=_number(e, "FUGAL_GATEWAY_ROUTER_CAPACITY_S", 0.0),
            router_s_per_token=_number(e, "FUGAL_GATEWAY_ROUTER_S_PER_TOKEN", 0.010, low=0.0001),
            router_pass_fixed_s=_number(e, "FUGAL_GATEWAY_ROUTER_PASS_FIXED_S", 0.8),
            router_bytes_per_token=_number(e, "FUGAL_GATEWAY_ROUTER_BYTES_PER_TOKEN", 2.0, low=0.5),
            pick_share_pct=_number(e, "FUGAL_GATEWAY_PICK_SHARE_PCT", 40.0),
            pick_share_new_pct=_number(e, "FUGAL_GATEWAY_PICK_SHARE_NEW_PCT", 20.0),
            pick_queued=_integer(e, "FUGAL_GATEWAY_PICK_QUEUED", 2),
            pick_queued_new=_integer(e, "FUGAL_GATEWAY_PICK_QUEUED_NEW", 1),
            sticky_pick_s=_number(e, "FUGAL_GATEWAY_STICKY_PICK_S", 0.0),
            sticky_pick_max=_integer(e, "FUGAL_GATEWAY_STICKY_PICK_MAX", 20_000, low=1),
            pick_workers=_integer(e, "FUGAL_GATEWAY_PICK_WORKERS", 1, low=1),
            supplier_check_s=_number(e, "FUGAL_GATEWAY_SUPPLIER_CHECK_S", 300.0),
            supplier_watch_s=_off_or_at_least(e, "FUGAL_GATEWAY_SUPPLIER_WATCH_S", 30),
            supplier_out_pico=_usd(e, "FUGAL_GATEWAY_SUPPLIER_OUT_USD", "0.50"),
            supplier_low_pico=_usd(e, "FUGAL_GATEWAY_SUPPLIER_LOW_USD", "5.00"),
            measured_s=_off_or_at_least(e, "FUGAL_GATEWAY_MEASURED_S", 60),
            served_s=_off_or_at_least(e, "FUGAL_GATEWAY_SERVED_S", 60),
            uptime_s=_off_or_at_least(e, "FUGAL_GATEWAY_UPTIME_S", 60),
            uptime_min_requests=_integer(e, "FUGAL_GATEWAY_UPTIME_MIN_REQUESTS", 100, low=20),
            measured_window_s=_integer(e, "FUGAL_GATEWAY_MEASURED_WINDOW_S", 604_800, low=3600),
            measured_min_requests=_integer(e, "FUGAL_GATEWAY_MEASURED_MIN_REQUESTS", 50, low=1),
            measured_min_accounts=_integer(e, "FUGAL_GATEWAY_MEASURED_MIN_ACCOUNTS", 5, low=2),
            measured_min_pico=_usd(e, "FUGAL_GATEWAY_MEASURED_MIN_USD", "5.00"),
            typical_s=_off_or_at_least(e, "FUGAL_GATEWAY_TYPICAL_S", 60),
            typical_window_s=_integer(e, "FUGAL_GATEWAY_TYPICAL_WINDOW_S", 604_800, low=3600),
            typical_min_requests=_integer(e, "FUGAL_GATEWAY_TYPICAL_MIN_REQUESTS", 20, low=1),
            typical_min_accounts=_integer(e, "FUGAL_GATEWAY_TYPICAL_MIN_ACCOUNTS", 3, low=2),
            max_in_flight=_integer(e, "FUGAL_GATEWAY_MAX_IN_FLIGHT", 128, low=1),
            max_body_bytes=_integer(
                e, "FUGAL_GATEWAY_MAX_BODY_BYTES", 16 * 1024 * 1024, low=1024 * 1024
            ),
            body_read_s=_number(e, "FUGAL_GATEWAY_BODY_READ_S", 15.0, low=1.0),
            send_stall_s=_number(e, "FUGAL_GATEWAY_SEND_STALL_S", 60.0, low=1.0),
            grace_s=_number(e, "FUGAL_GATEWAY_GRACE_S", 10.0),
            named_timeout_s=_number(e, "FUGAL_GATEWAY_NAMED_TIMEOUT_S", 180.0, low=1.0),
            miner_output_tolerance_bp=_integer(e, "FUGAL_GATEWAY_MINER_OUTPUT_TOLERANCE_BP", 1000),
            miner_output_tolerance_tokens=_integer(
                e, "FUGAL_GATEWAY_MINER_OUTPUT_TOLERANCE_TOKENS", 32
            ),
            input_bound_margin_bp=_integer(
                e, "FUGAL_GATEWAY_INPUT_BOUND_MARGIN_BP", 12_500, low=10_000
            ),
            journal_path=_text(e, "FUGAL_GATEWAY_JOURNAL"),
            open_deadline_s=_number(e, "FUGAL_GATEWAY_OPEN_DEADLINE_S", 3600.0, low=1.0),
            catalog_path=_text(e, "FUGAL_GATEWAY_CATALOG"),
            suppliers_path=_text(e, "FUGAL_GATEWAY_SUPPLIERS"),
            secrets_dir=_text(e, "FUGAL_GATEWAY_SECRETS_DIR"),
            saygm_attestation_path=_text(e, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION"),
            venice_e2ee_status_path=_text(e, "FUGAL_GATEWAY_VENICE_E2EE_STATUS"),
            supplier_attestation_advisory=_flag(
                e, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY", False
            ),
            zdr_state_path=_text(e, "FUGAL_GATEWAY_ZDR_STATE"),
            router_vetted_supply=_flag(e, "FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY", False),
            router_miner_supply=_flag(e, "FUGAL_GATEWAY_ROUTER_MINER_SUPPLY", False),
            cancel_on_disconnect=frozenset(
                s.strip()
                for s in _text(e, "FUGAL_GATEWAY_CANCEL_ON_DISCONNECT").split(",")
                if s.strip()
            ),
            cancel_usage_window_s=_cancel_window(e),
            allow_unverified_suppliers=frozenset(
                s.strip()
                for s in _text(e, "FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS").split(",")
                if s.strip()
            ),
            prices_path=_text(e, "FUGAL_GATEWAY_PRICES"),
            price_refresh_s=_number(e, "FUGAL_GATEWAY_PRICE_REFRESH_S", 0.0, low=0.0),
            price_max_step=int(_number(e, "FUGAL_GATEWAY_PRICE_MAX_STEP", 2.0, low=1.0)),
            price_max_drift=int(_number(e, "FUGAL_GATEWAY_PRICE_MAX_DRIFT", 2.0, low=1.0)),
            price_stale_intervals=_integer(e, "FUGAL_GATEWAY_PRICE_STALE_INTERVALS", 6, low=2),
            price_min_list_bp=int(_number(e, "FUGAL_GATEWAY_PRICE_MIN_LIST_BP", 1000.0)),
            parity_dir=_text(e, "FUGAL_GATEWAY_PARITY_DIR"),
            parity_keys=parse_parity_keys(_text(e, "FUGAL_GATEWAY_PARITY_KEYS")),
            parity_call_token_sha256=_sha256_hex(e, "FUGAL_GATEWAY_PARITY_CALL_TOKEN_SHA256"),
            parity_max_age_s=_number(
                e, "FUGAL_GATEWAY_PARITY_MAX_AGE_S", DEFAULT_PARITY_MAX_AGE_S, low=1.0
            ),
            trusted_proxies=parse_networks(
                _text(e, "FUGAL_GATEWAY_TRUSTED_PROXIES", ",".join(DEFAULT_TRUSTED_PROXIES)),
                "FUGAL_GATEWAY_TRUSTED_PROXIES",
            ),
            free_max_tokens=_integer(e, "FUGAL_GATEWAY_FREE_MAX_TOKENS", 4096, low=1),
            max_running_free=_integer(e, "FUGAL_GATEWAY_MAX_RUNNING_FREE", 2, low=1),
            max_running_paid=_integer(e, "FUGAL_GATEWAY_MAX_RUNNING_PAID", 32, low=1),
            max_running_unpurchased=_integer(e, "FUGAL_GATEWAY_MAX_RUNNING_UNPURCHASED", 4, low=1),
            max_running_unauth=_integer(e, "FUGAL_GATEWAY_MAX_RUNNING_UNAUTH", 4, low=1),
            auth_fails_per_min=_integer(e, "FUGAL_GATEWAY_AUTH_FAILS_PER_MIN", 20),
            enforce_model_echo=_flag(e, "FUGAL_GATEWAY_ENFORCE_MODEL_ECHO", False),
            openrouter_max_price=_flag(e, "FUGAL_GATEWAY_OPENROUTER_MAX_PRICE", True),
            lookup_zero_cost_generations=_flag(
                e, "FUGAL_GATEWAY_LOOKUP_ZERO_COST_GENERATIONS", False
            ),
            processes=_integer(e, "FUGAL_GATEWAY_PROCESSES", 1, low=1),
            reconcile_interval_s=_number(e, "FUGAL_GATEWAY_RECONCILE_S", 5.0, low=0.1),
            reconcile_in_serve=_flag(e, "FUGAL_GATEWAY_RECONCILE_IN_SERVE", True),
            openrouter_key_env=openrouter_key_env(e),
            log_level=level,
        )


# --------------------------------------------------------------------------- miner supply

ATTESTATION_REAL = "real"
ATTESTATION_MOCK = "mock"
CHAIN_SUBSTRATE = "substrate"
CHAIN_FAKE = "fake"
DEFAULT_REGISTRY_PORT = 8091
EPOCH_INTERVAL_ENV = "FUGAL_EPOCH_INTERVAL"  # read by the subnet package itself

# name -> what it is, for the miner side. "serve" and "control" say which process reads it.
MINER_ENV: Mapping[str, str] = {
    "FUGAL_GATEWAY_MINERS": "serve, control: 1 turns miner supply on (default 0: off)",
    "FUGAL_GATEWAY_MINERS_DIR": "serve, control, miners: the miner state directory (registry "
    "database, snapshot, terms, finalizer state). Local disk, same disk as the journal",
    "FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "control: seconds between registry snapshots (30)",
    "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "serve: a snapshot older than this serves no "
    "miner (default 120; at least twice FUGAL_GATEWAY_MINERS_SNAPSHOT_S)",
    "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": "serve, control: 1 allows relays on private "
    "addresses. Rehearsals only: refused unless FUGAL_GATEWAY_ATTESTATION=mock",
    "FUGAL_GATEWAY_MINERS_FEEDBACK_S": "control: seconds between passes that count served "
    "miner requests into the reliability tallies (default 15)",
    "FUGAL_GATEWAY_RELAY_UPSTREAMS": "serve, control: path of the relay image's "
    "upstreams.json (provider wires and paths). Unset: every provider is OpenAI-shaped",
    "FUGAL_GATEWAY_REGISTRY_HOST": "control: bind address of the control listener: /health "
    "always, the registry API with miner supply on (127.0.0.1)",
    "FUGAL_GATEWAY_REGISTRY_PORT": "control: port of the control listener (default 8091)",
    "FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER": "control: header the reverse proxy sets with the "
    "client address (e.g. x-forwarded-for), for rate limits. Unset: the socket address",
    "FUGAL_GATEWAY_REGISTRY_TICK_S": "control: how often the chain, attestation and probe "
    "jobs look for work that is due (default 5)",
    "FUGAL_GATEWAY_ATTESTATION": "serve, control: real (default) or mock. mock checks no "
    "TDX quote and is refused on mainnet",
    "FUGAL_GATEWAY_RELAY_APPROVED": "control: file of approved relay images, one "
    "<measurement>:<compose hash> per line. Required for real attestation",
    "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY": "control, serve: the ed25519 public key (64 hex) "
    "that signs the approved relay list (owner decision D7). Set: FUGAL_GATEWAY_RELAY_APPROVED "
    "is a signed document (fugal-relay-approved/1) that the operator pushes with POST "
    "/ops/v1/miners/approved, re-read live; an older list never replaces a newer one",
    "FUGAL_GATEWAY_MINERS_TERMS_VERSION": "control: the miner terms version to make current "
    "at start (with _FILE, the exact text; _URL, where miners read it). For the sealed TD, "
    "where `miners terms` cannot be run. A version already set with another text is refused",
    "FUGAL_GATEWAY_MINERS_TERMS_FILE": "control: the terms text file for "
    "FUGAL_GATEWAY_MINERS_TERMS_VERSION",
    "FUGAL_GATEWAY_MINERS_TERMS_URL": "control: where miners can read the terms (optional)",
    "FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT": "control, serve: a signed approved relay "
    "list issued before this Unix time is refused (measured; each release raises it to the "
    "newest list's issued_at, so an older list cannot be pushed to a fresh TD). Default 0",
    "FUGAL_GATEWAY_RELAY_APPROVED_SEED": "control, serve: a signed approved relay list shipped "
    "in the image, used until a newer one is pushed (optional; needs the public key)",
    "FUGAL_GATEWAY_PCCS_URL": "control: PCCS for DCAP collateral (default: the subnet's)",
    "FUGAL_GATEWAY_ATTEST_S": "control: re-attest each worker this often (default 1800)",
    "FUGAL_GATEWAY_ATTEST_MAX_AGE_S": "control: a worker not re-attested for this long is "
    "not served (default 7200)",
    "FUGAL_GATEWAY_PROBE_HEALTH_S": "control: seconds between health checks (default 60)",
    "FUGAL_GATEWAY_PROBE_CAPABILITY_S": "control: seconds between one-token capability "
    "checks of a healthy provider (default 3600; they spend the miner's credit)",
    "FUGAL_GATEWAY_PROBE_PROVING_S": "control: the same for a provider that is proving "
    "itself (default 600)",
    "FUGAL_GATEWAY_MINER_MODEL_IDS": "control: JSON file {provider: {product id: the exact "
    "model id that provider uses}}; a relay route is sent only an id from it, a catalog "
    "route of that supplier, or (for the product's own maker) the product id without its "
    "prefix (optional)",
    "FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS": "control: comma-separated relay provider ids "
    "whose miner offers the registry refuses (new offers 403 provider_not_accepted; offers "
    "already stored serve nothing). Default none. Launch (owner decision D2, 2026-12-14): "
    "every provider but venice, saygm and openrouter",
    "FUGAL_GATEWAY_MINER_RECEIPTS": "serve: relay receipts version 2 (relay 2.0.0): off "
    "(default), check (judge and record; bill as before) or required (a missing or bad receipt "
    "is unbilled and a worker fault; the billed usage is the signed usage). Launch: required",
    "FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION": "control: the lowest relay version (x.y.z) a "
    "worker's attestation may report to be served; default none. Launch: 2.0.0",
    "FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS": "control: comma-separated relay provider ids "
    "the registry accepts miner offers through; when set, every other provider is refused "
    "as if it were in FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS. Default none (no allow list). "
    "Launch: venice,saygm,openrouter",
    "FUGAL_GATEWAY_MINERS_OPEN": "control: 1 opens miner entry (owner decision 2026-12-16): "
    "every hotkey registered on the subnet at a finalized block counts as invited; its first "
    "signed write puts it on the invite list. Default 0 (only the operator invites). Remove a "
    "miner with suspend or the deny list, not uninvite",
    "FUGAL_GATEWAY_MINERS_DENY_FILE": "control: file of hotkeys never served or invited, one "
    "SS58 per line, # comments (deploy/miners/deny.txt's format); a line that is not a "
    "hotkey stops the start. Default none",
    "FUGAL_GATEWAY_MINER_RAMP": "control: 1 caps a new miner's share of traffic until it "
    "has served (registry/ramp.py, owner decision 2026-12-16): each snapshot names every "
    "hotkey's tier, and the serving process offers a capped hotkey's routes only below its "
    "requests in flight and its collected dollars this epoch. Default 0 (no ramp)",
    "FUGAL_GATEWAY_MINER_RAMP_TIERS": "control: the ramp's tiers, comma-separated "
    "successes:concurrent:dollars per epoch, - for no cap (default 0:2:5,20:4:20,80:8:80,"
    "250:-:-)",
    "FUGAL_GATEWAY_MINER_PROMO_BONUS": "control: a promo bonus on miner pay, "
    "<bp>:<first epoch>:<last epoch> (both epochs included; finalizer/promo.py, owner "
    "decision 2026-12-23): in those epochs a request a customer paid in full with bought "
    "credit earns its miner that many basis points more in the epoch's ledger, paid in "
    "alpha from the pool, not by the buyer. At most 2000 bp. Default empty (no bonus)",
    "FUGAL_GATEWAY_MINER_STANDING_BONUS": "control: a standing bonus on miner pay, "
    "<bp>:<first epoch> with no end (finalizer/promo.py, owner decision 2026-12-29): from "
    "that epoch on, the same qualifying requests as the promo earn their miner that many "
    "basis points more, except in epochs the promo run covers, which pay the promo's bp "
    "instead (no stacking). At most 2000 bp. Default empty (no standing bonus)",
    "FUGAL_GATEWAY_OFFER_INCREASE_DELAY_S": "control: how long a price increase waits "
    "before it applies (default 86400)",
    "FUGAL_GATEWAY_CHAIN": "serve, control: substrate (default; the real reader) or fake "
    "(tests only: the command line refuses it). The one chain reader, for miner supply and "
    "for the credit features",
    "FUGAL_GATEWAY_CHAIN_FALLBACK": "serve, control: comma-separated ws(s):// nodes asked "
    "when the primary's finalized head lags or a read fails; pinned reads give the same "
    "answer on every node. Default: OnFinality's public node when the network is mainnet, "
    "none otherwise; none turns it off",
    "FUGAL_GATEWAY_CHAIN_MAX_LAG_BLOCKS": "serve, control: how many blocks the primary's "
    "finalized head may trail a fallback's before the fallback's is used (default 10)",
    "FUGAL_GATEWAY_CHAIN_NETWORK": "serve, control: bittensor network name or ws:// URL "
    "(miner supply: default finney). The credit features that read the chain (hotkey "
    "requests in serve; the gamma reader and stake grants in a control process without "
    "miner supply) need it set",
    "FUGAL_GATEWAY_NETUID": "control: the subnet's netuid (default 70)",
    "FUGAL_GATEWAY_LEDGER_KEY_FILE": "control, miners ledger-key: file holding the ed25519 "
    "key that signs the epoch ledger (mode 0600). Required",
    "FUGAL_GATEWAY_LEDGER_DIR": "control: publish the epoch ledger into this directory",
    "FUGAL_GATEWAY_LEDGER_S3_ENDPOINT": "control: or publish to this S3-compatible endpoint",
    "FUGAL_GATEWAY_LEDGER_S3_BUCKET": "control: the bucket",
    "FUGAL_GATEWAY_LEDGER_S3_REGION": "control: its region",
    "FUGAL_GATEWAY_LEDGER_S3_PREFIX": "control: key prefix inside the bucket (ends with /)",
    "FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID": "control: S3 access key id (a secret)",
    "FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY": "control: S3 secret key (a secret)",
    "FUGAL_GATEWAY_FINALIZER_S": "control: seconds between epoch finalizer ticks (60)",
    "FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS": "control: an epoch not published this many "
    "blocks before the next boundary is late (default 60)",
    "FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH": "control: epoch index to start from (default: "
    "the newest epoch that has ended at first start)",
    EPOCH_INTERVAL_ENV: "control: the subnet's epoch interval, read by the subnet package. "
    "Must be set exactly as the validators set it (mainnet 4320)",
}
# Variables in MINER_ENV whose VALUE is a secret. Their values are never kept in a
# MinerConfig and never printed; the control process reads them where it uses them.
MINER_SECRET_ENV = (
    "FUGAL_GATEWAY_LEDGER_S3_ACCESS_KEY_ID",
    "FUGAL_GATEWAY_LEDGER_S3_SECRET_ACCESS_KEY",
)


def _whole(env: Mapping[str, str], name: str, default: int, *, low: int = 1) -> int:
    return _integer(env, name, default, low=low)


def names_mainnet(network: str) -> bool:
    """Whether a network setting plainly means mainnet. A first line only: the chain's
    genesis hash, read from the connection, is what decides (``registry.attest``)."""
    n = network.strip().lower()
    # The test network's public endpoint is test.finney.opentensor.ai: "finney" in its
    # host name does not make it mainnet.
    if "test.finney." in n:
        return False
    return n in ("", "finney", "mainnet", "archive") or "finney" in n or "archive.chain" in n


def _chain_fallback(env: Mapping[str, str]) -> tuple[str, ...] | None:
    """``FUGAL_GATEWAY_CHAIN_FALLBACK``: unset = the default; ``none`` = no fallback;
    otherwise comma-separated ws:// or wss:// URLs without credentials."""
    raw = _text(env, "FUGAL_GATEWAY_CHAIN_FALLBACK")
    if not raw:
        return None
    if raw.lower() == "none":
        return ()
    out: list[str] = []
    for part in raw.split(","):
        url = part.strip()
        if not url:
            continue
        if not url.startswith(("ws://", "wss://")) or "@" in url or " " in url:
            raise ConfigError(
                "FUGAL_GATEWAY_CHAIN_FALLBACK: comma-separated ws:// or wss:// URLs without "
                "credentials, or none"
            )
        if url not in out:
            out.append(url)
    return tuple(out)


@dataclass(frozen=True)
class MinerConfig:
    """Miner supply. Off unless ``FUGAL_GATEWAY_MINERS=1``. Holds paths, switches and
    intervals; never a key."""

    enabled: bool = False
    state_dir: str = ""
    snapshot_interval_s: int = 30
    snapshot_max_age_s: int = 120
    allow_private: bool = False
    feedback_interval_s: float = 15.0
    upstreams_path: str = ""

    registry_host: str = DEFAULT_HOST
    registry_port: int = DEFAULT_REGISTRY_PORT
    client_address_header: str = ""
    registry_tick_s: float = 5.0

    attestation: str = ATTESTATION_REAL
    approved_path: str = ""
    # D7 (2026-12-14): the approved list as signed runtime data (registry/approved_doc.py).
    # With a public key set, FUGAL_GATEWAY_RELAY_APPROVED names the signed document the
    # operator pushed, and FUGAL_GATEWAY_RELAY_APPROVED_SEED an optional signed seed.
    approved_pubkey: str = ""
    approved_seed_path: str = ""
    # S6 (review 2026-12-15): the network a signed list must name, and the earliest
    # issued_at this release accepts (a fresh TD has no older list to compare with).
    approved_min_issued_at: int = 0
    # The miner terms from measured settings (the sealed TD has no shell to run
    # `miners terms`): control sets them at start when a version is given.
    terms_version: str = ""
    terms_file: str = ""
    terms_url: str = ""
    pccs_url: str = ""
    attest_interval_s: int = 1800
    attest_max_age_s: int = 7200
    probe_health_s: int = 60
    probe_capability_s: int = 3600
    probe_proving_s: int = 600
    offer_increase_delay_s: int = 24 * 3600
    model_ids_path: str = ""
    refused_providers: tuple[str, ...] = ()
    accepted_providers: tuple[str, ...] = ()
    # Receipts version 2 (go-live item 8): off | check | required (serve), and the lowest
    # relay version a worker may run to be served (control; "" = no floor).
    receipts: str = "off"
    min_relay_version: str = ""
    # Open entry and the deny list (2026-12-16): see MINER_ENV.
    open_entry: bool = False
    deny_path: str = ""
    # The new-miner ramp (2026-12-16): see MINER_ENV and registry/ramp.py.
    ramp: bool = False
    ramp_tiers: str = ""
    # The promo bonus on miner pay (2026-12-23): see MINER_ENV and finalizer/promo.py.
    promo_bonus: str = ""
    # The standing bonus (2026-12-29): see MINER_ENV and finalizer/promo.py.
    standing_bonus: str = ""

    chain: str = CHAIN_SUBSTRATE
    chain_network: str = "finney"
    # FUGAL_GATEWAY_CHAIN_FALLBACK: nodes asked when the primary lags or fails
    # (chain/fallback.py). None = the default (OnFinality's public node on mainnet, none
    # elsewhere); () = none.
    chain_fallback: tuple[str, ...] | None = None
    chain_max_lag_blocks: int = 10
    netuid: int = 70
    epoch_interval: str = ""  # FUGAL_EPOCH_INTERVAL as written; the subnet package reads it

    ledger_key_file: str = ""
    ledger_dir: str = ""
    ledger_s3_endpoint: str = ""
    ledger_s3_bucket: str = ""
    ledger_s3_region: str = ""
    ledger_s3_prefix: str = ""
    finalizer_interval_s: float = 60.0
    finalizer_cutoff_blocks: int = 60
    finalizer_first_epoch: int | None = None

    def __post_init__(self) -> None:
        if self.attestation not in (ATTESTATION_REAL, ATTESTATION_MOCK):
            raise ConfigError("FUGAL_GATEWAY_ATTESTATION must be real or mock")
        if self.chain not in (CHAIN_SUBSTRATE, CHAIN_FAKE):
            raise ConfigError("FUGAL_GATEWAY_CHAIN must be substrate or fake")
        if self.allow_private and self.attestation != ATTESTATION_MOCK:
            raise ConfigError(
                "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE=1 is for rehearsals: it is refused unless "
                "FUGAL_GATEWAY_ATTESTATION=mock (which is itself refused on mainnet)"
            )
        if self.attestation == ATTESTATION_MOCK and self.chain == CHAIN_SUBSTRATE:
            if names_mainnet(self.chain_network):
                raise ConfigError(
                    "FUGAL_GATEWAY_ATTESTATION=mock is refused on mainnet: it checks no TDX "
                    f"quote, and FUGAL_GATEWAY_CHAIN_NETWORK is {self.chain_network!r}"
                )
        if self.receipts not in ("off", "check", "required"):
            raise ConfigError("FUGAL_GATEWAY_MINER_RECEIPTS must be off, check or required")
        if self.min_relay_version and not re.fullmatch(r"\d+\.\d+\.\d+", self.min_relay_version):
            raise ConfigError("FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION is a version like 2.0.0")
        if self.snapshot_max_age_s < 2 * self.snapshot_interval_s:
            raise ConfigError(
                "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S must be at least twice "
                "FUGAL_GATEWAY_MINERS_SNAPSHOT_S, or miner routes drop out between two writes"
            )
        if self.attest_max_age_s <= self.attest_interval_s:
            raise ConfigError(
                "FUGAL_GATEWAY_ATTEST_MAX_AGE_S must be longer than FUGAL_GATEWAY_ATTEST_S"
            )
        if self.approved_pubkey and not re.fullmatch(r"[0-9a-f]{64}", self.approved_pubkey):
            raise ConfigError("FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY: 64 hex characters")
        if bool(self.terms_version) != bool(self.terms_file):
            raise ConfigError(
                "FUGAL_GATEWAY_MINERS_TERMS_VERSION and FUGAL_GATEWAY_MINERS_TERMS_FILE go together"
            )
        if self.approved_seed_path and not self.approved_pubkey:
            raise ConfigError(
                "FUGAL_GATEWAY_RELAY_APPROVED_SEED is a signed document: set "
                "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY too"
            )
        if self.ledger_s3_prefix and not self.ledger_s3_prefix.endswith("/"):
            raise ConfigError("FUGAL_GATEWAY_LEDGER_S3_PREFIX must end with '/'")
        if self.ramp_tiers:
            from fugal_gateway.registry.ramp import RampConfigError, parse_tiers

            try:
                parse_tiers(self.ramp_tiers)
            except RampConfigError as e:
                raise ConfigError(f"FUGAL_GATEWAY_MINER_RAMP_TIERS: {e}") from None
        if self.promo_bonus:
            from fugal_gateway.finalizer.promo import PromoBonusError, parse_bonus

            try:
                parse_bonus(self.promo_bonus)
            except PromoBonusError as e:
                raise ConfigError(f"FUGAL_GATEWAY_MINER_PROMO_BONUS: {e}") from None
        if self.standing_bonus:
            from fugal_gateway.finalizer.promo import PromoBonusError, parse_bonus

            try:
                parse_bonus(None, self.standing_bonus)
            except PromoBonusError as e:
                raise ConfigError(f"FUGAL_GATEWAY_MINER_STANDING_BONUS: {e}") from None

    # ---- where things live under the state directory

    @property
    def approved_network(self) -> str:
        """The network a signed approved relay list must name: finney on mainnet, else
        test."""
        return "finney" if names_mainnet(self.chain_network) else "test"

    def chain_fallbacks(self) -> tuple[str, ...]:
        """The fallback nodes in use: the setting, or OnFinality's public node when the
        primary plainly names mainnet (and is not that node already)."""
        from fugal_gateway.chain.fallback import ONFINALITY_FINNEY

        if self.chain_fallback is not None:
            chosen = self.chain_fallback
        elif names_mainnet(self.chain_network):
            chosen = (ONFINALITY_FINNEY,)
        else:
            chosen = ()
        return tuple(u for u in chosen if u != self.chain_network)

    def _under(self, *parts: str) -> str:
        return os.path.join(self.state_dir, *parts)

    @property
    def registry_db(self) -> str:
        return self._under("registry.sqlite")

    @property
    def snapshot_path(self) -> str:
        return self._under("registry_snapshot.json")

    @property
    def supply_off_path(self) -> str:
        """The miner-supply kill switch (registry/supply_switch.py)."""
        return self._under("supply-off.json")

    @property
    def terms_pointer(self) -> str:
        return self._under("terms.json")

    @property
    def terms_dir(self) -> str:
        return self._under("terms")

    @property
    def finalizer_state_dir(self) -> str:
        return self._under("finalizer")

    @property
    def feedback_path(self) -> str:
        return self._under("served_feedback.json")

    @property
    def lock_records_path(self) -> str:
        """Control's local record of the lock allowance (credits/lockstore.py)."""
        return self._under("lock_records.sqlite")

    @property
    def mock_attestation(self) -> bool:
        return self.attestation == ATTESTATION_MOCK

    @property
    def ledger_s3(self) -> bool:
        return bool(self.ledger_s3_endpoint or self.ledger_s3_bucket)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MinerConfig:
        e = os.environ if env is None else env
        first = _text(e, "FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH")
        return cls(
            enabled=_flag(e, "FUGAL_GATEWAY_MINERS", False),
            state_dir=_text(e, "FUGAL_GATEWAY_MINERS_DIR"),
            snapshot_interval_s=_whole(e, "FUGAL_GATEWAY_MINERS_SNAPSHOT_S", 30),
            snapshot_max_age_s=_whole(e, "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S", 120),
            allow_private=_flag(e, "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE", False),
            feedback_interval_s=_number(e, "FUGAL_GATEWAY_MINERS_FEEDBACK_S", 15.0, low=0.05),
            upstreams_path=_text(e, "FUGAL_GATEWAY_RELAY_UPSTREAMS"),
            registry_host=_text(e, "FUGAL_GATEWAY_REGISTRY_HOST", DEFAULT_HOST),
            registry_port=_whole(e, "FUGAL_GATEWAY_REGISTRY_PORT", DEFAULT_REGISTRY_PORT),
            client_address_header=_text(e, "FUGAL_GATEWAY_REGISTRY_CLIENT_HEADER").lower(),
            registry_tick_s=_number(e, "FUGAL_GATEWAY_REGISTRY_TICK_S", 5.0, low=0.05),
            attestation=_text(e, "FUGAL_GATEWAY_ATTESTATION", ATTESTATION_REAL).lower(),
            approved_path=_text(e, "FUGAL_GATEWAY_RELAY_APPROVED"),
            approved_pubkey=_text(e, "FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY").lower(),
            approved_seed_path=_text(e, "FUGAL_GATEWAY_RELAY_APPROVED_SEED"),
            approved_min_issued_at=_whole(
                e, "FUGAL_GATEWAY_RELAY_APPROVED_MIN_ISSUED_AT", 0, low=0
            ),
            terms_version=_text(e, "FUGAL_GATEWAY_MINERS_TERMS_VERSION"),
            terms_file=_text(e, "FUGAL_GATEWAY_MINERS_TERMS_FILE"),
            terms_url=_text(e, "FUGAL_GATEWAY_MINERS_TERMS_URL"),
            pccs_url=_text(e, "FUGAL_GATEWAY_PCCS_URL"),
            attest_interval_s=_whole(e, "FUGAL_GATEWAY_ATTEST_S", 1800),
            attest_max_age_s=_whole(e, "FUGAL_GATEWAY_ATTEST_MAX_AGE_S", 7200),
            probe_health_s=_whole(e, "FUGAL_GATEWAY_PROBE_HEALTH_S", 60),
            probe_capability_s=_whole(e, "FUGAL_GATEWAY_PROBE_CAPABILITY_S", 3600),
            probe_proving_s=_whole(e, "FUGAL_GATEWAY_PROBE_PROVING_S", 600),
            offer_increase_delay_s=_whole(
                e, "FUGAL_GATEWAY_OFFER_INCREASE_DELAY_S", 24 * 3600, low=0
            ),
            model_ids_path=_text(e, "FUGAL_GATEWAY_MINER_MODEL_IDS"),
            refused_providers=_provider_list(e, "FUGAL_GATEWAY_MINER_REFUSED_PROVIDERS"),
            accepted_providers=_provider_list(e, "FUGAL_GATEWAY_MINER_ACCEPTED_PROVIDERS"),
            receipts=_text(e, "FUGAL_GATEWAY_MINER_RECEIPTS", "off").lower(),
            min_relay_version=_text(e, "FUGAL_GATEWAY_MINER_MIN_RELAY_VERSION"),
            open_entry=_flag(e, "FUGAL_GATEWAY_MINERS_OPEN", False),
            deny_path=_text(e, "FUGAL_GATEWAY_MINERS_DENY_FILE"),
            ramp=_flag(e, "FUGAL_GATEWAY_MINER_RAMP", False),
            ramp_tiers=_text(e, "FUGAL_GATEWAY_MINER_RAMP_TIERS"),
            promo_bonus=_text(e, "FUGAL_GATEWAY_MINER_PROMO_BONUS"),
            standing_bonus=_text(e, "FUGAL_GATEWAY_MINER_STANDING_BONUS"),
            chain=_text(e, "FUGAL_GATEWAY_CHAIN", CHAIN_SUBSTRATE).lower(),
            chain_network=_text(e, "FUGAL_GATEWAY_CHAIN_NETWORK", "finney"),
            chain_fallback=_chain_fallback(e),
            chain_max_lag_blocks=_whole(e, "FUGAL_GATEWAY_CHAIN_MAX_LAG_BLOCKS", 10, low=1),
            netuid=_whole(e, "FUGAL_GATEWAY_NETUID", 70, low=0),
            epoch_interval=_text(e, EPOCH_INTERVAL_ENV),
            ledger_key_file=_text(e, "FUGAL_GATEWAY_LEDGER_KEY_FILE"),
            ledger_dir=_text(e, "FUGAL_GATEWAY_LEDGER_DIR"),
            ledger_s3_endpoint=_text(e, "FUGAL_GATEWAY_LEDGER_S3_ENDPOINT"),
            ledger_s3_bucket=_text(e, "FUGAL_GATEWAY_LEDGER_S3_BUCKET"),
            ledger_s3_region=_text(e, "FUGAL_GATEWAY_LEDGER_S3_REGION"),
            ledger_s3_prefix=_text(e, "FUGAL_GATEWAY_LEDGER_S3_PREFIX"),
            finalizer_interval_s=_number(e, "FUGAL_GATEWAY_FINALIZER_S", 60.0, low=0.05),
            finalizer_cutoff_blocks=_whole(e, "FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS", 60, low=0),
            finalizer_first_epoch=None
            if not first
            else _whole(e, "FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH", 0, low=0),
        )


# =========================================================================== credits
# Stake credits and gamma payments (stage 3). Every feature is off unless its switch is
# set; with every switch off nothing below is parsed further and the gateway behaves
# exactly as without this block. The variables are listed in ``CREDITS_ENV`` (printed by
# `fugal-gateway env`), apart from ``GATEWAY_ENV``, which ``GatewayConfig`` reads in full.
# Each section reads the credit packages' own ``from_env`` helpers (``GammaConfig``,
# ``StakeConfig``) only when its feature is switched on, so a stray value in a variable
# of a feature that is off cannot stop a start. The chain these features read is set by
# the two chain variables in ``MINER_ENV`` (see ``ChainReaderConfig``).

CREDITS_ENV: Mapping[str, str] = {
    "FUGAL_GATEWAY_HOTKEY_REQUESTS": "1 accepts requests signed by a Bittensor hotkey "
    "(btauth/1), billed to that hotkey's gamma account; also serves /services.json and "
    "/v1/wallet/balance (default 0)",
    "FUGAL_SERVICE_HOTKEY": "this gateway's service hotkey (ss58): the receiver every "
    "signed request must name, and where customers spend gamma. Required with hotkey "
    "requests or the gamma reader",
    "FUGAL_GAMMA_PREVIOUS_HOTKEYS": "service hotkeys used before a swap, comma separated: "
    "still read and credited, listed in /services.json, never accepted as a receiver",
    "FUGAL_NETUID": "the subnet whose gamma is read (default 70)",
    "FUGAL_BTAUTH_MAX_AGE_S": "oldest signed request accepted, seconds (default 10)",
    "FUGAL_BTAUTH_SKEW_S": "how far ahead of our clock a signed nonce may be (default 2)",
    "FUGAL_GAMMA_REFRESH_COOLDOWN_S": "serve: per hotkey, at most one on-demand gamma read "
    "this often (default 10)",
    "FUGAL_GATEWAY_GAMMA_REFRESH_PER_MIN": "serve: on-demand gamma reads per minute for "
    "all hotkeys together (default 60; 0 means no global limit)",
    "FUGAL_GATEWAY_PUBLIC_URL": "the gateway's public base url, e.g. https://fugalai.com, "
    "used for the urls in /services.json. Required with hotkey requests",
    "FUGAL_GATEWAY_GAMMA_READER": "control: 1 runs the gamma reader on a timer, crediting "
    "gamma spent at the service hotkey (default 0)",
    "FUGAL_GATEWAY_GAMMA_INTERVAL_S": "control: seconds between gamma reader runs (60)",
    "FUGAL_GATEWAY_STAKE_ALLOWANCE": "1 turns on the stake tier (free, then stake, then "
    "paid), the wallet-link routes and the stake fields of /v1/me (default 0). Set it for "
    "serve AND control: the reconciler settles stake-tier rows",
    "FUGAL_GATEWAY_STAKE_GRANTS": "control: 1 runs the daily lock snapshot and grant job "
    "(tokenomics v8 rule 1: a share of the day's miner pool for alpha locked to the owner "
    "hotkey). Needs miner supply on (FUGAL_GATEWAY_MINERS=1: the pool is read through its "
    "chain reader) and FUGAL_OWNER_COLDKEYS (default 0)",
    "FUGAL_GATEWAY_STAKE_GRANT_CHECK_S": "control: how often the grant job checks whether "
    "today's run is done, seconds (default 60, so the snapshot lands within about a minute "
    "of 00:00 UTC)",
    "FUGAL_OWNER_COLDKEYS": "lock allowance: Fugal Labs' own coldkeys, comma-separated SS58. "
    "Excluded from public alpha and from every user's lock; the chain's subnet owner is "
    "always added. Required with the grant job",
    "FUGAL_STAKE_MIN_ALPHA": "lock allowance: least alpha locked to the owner hotkey that "
    "earns a grant (default 1)",
    "FUGAL_STAKE_NETUID": "lock allowance: the subnet whose locks count (default 70)",
    "FUGAL_WALLET_LINK_SECRET": "serve: secret that signs wallet-link challenges (unset: "
    "a random one per process, so a restart voids open challenges)",
    "FUGAL_WALLET_LINK_TTL_S": "serve: seconds a wallet-link challenge stays valid (600)",
    "FUGAL_SITE_HOST": "serve: the site named in wallet-link messages (fugalai.com)",
    "FUGAL_GATEWAY_TOKENOMICS_FEED": "serve and control: 1 publishes the public counts feed "
    "GET /v1/tokenomics/live (alpha and TAO counts only: no price, no dollar figure). "
    "Control writes it from the lock allowance's day record, so it needs miner supply "
    "(FUGAL_GATEWAY_MINERS=1) and the grant job (FUGAL_GATEWAY_STAKE_GRANTS=1); serve "
    "reads that file from FUGAL_GATEWAY_MINERS_DIR. Off: the route answers 404 (default 0)",
    "FUGAL_GATEWAY_DEMAND_FEE": "serve and control: 1 turns on rule 2, the demand fee: a "
    "paying buyer's price becomes cost + ceiling x u x (official - cost), u being the buyers' "
    "use of the miner pool's room over the last week. Control computes u from its per-epoch "
    "lock records (this switch opens that store even with the lock allowance off) and writes "
    "it to FUGAL_GATEWAY_MINERS_DIR, so control needs miner supply (FUGAL_GATEWAY_MINERS=1); "
    "serve reads it from that directory and freezes it on each request. Off: no fee, today's "
    "prices exactly (default 0)",
    "FUGAL_DEMAND_WINDOW_EPOCHS": "control, with the demand fee: closed epochs u is measured "
    "over (default 140: seven days of 72-minute epochs)",
}
# Stage 3's first way to name a chain reader (module:function). Gone: there is one chain
# reader, ``control.connect_chain``. A start with it set is refused, so that nobody
# believes a reader of their own is in use.
RETIRED_CHAIN_READER_ENV = "FUGAL_GATEWAY_CHAIN_READER"

PROCESS_SERVE = "serve"
PROCESS_CONTROL = "control"


def _bad(name: str, e: Exception) -> ConfigError:
    # The credit packages raise ValueError with a plain sentence; no value is echoed.
    return ConfigError(f"{name}: {e}")


def _public_url(text: str) -> str:
    from urllib.parse import urlsplit

    url = text.rstrip("/")
    p = urlsplit(url)
    if p.scheme not in ("https", "http") or not p.netloc or p.query or p.fragment:
        raise ConfigError(
            "FUGAL_GATEWAY_PUBLIC_URL must be an absolute http(s) base url, e.g. "
            "https://fugalai.com"
        )
    return url


def _gamma(e: Mapping[str, str]) -> Any:
    from fugal_gateway.credits.gamma import GammaConfig

    try:
        return GammaConfig.from_env(e)
    except ValueError as err:
        raise _bad("hotkey payment settings (FUGAL_SERVICE_HOTKEY, FUGAL_BTAUTH_*)", err) from None


def _stake_rules(e: Mapping[str, str]) -> Any:
    from fugal_gateway.credits.grants import StakeConfig

    try:
        return StakeConfig.from_env(e)
    except ValueError as err:
        raise _bad("stake allowance settings (FUGAL_STAKE_*, FUGAL_WALLET_LINK_*)", err) from None


@dataclass(frozen=True)
class HotkeyRequestsConfig:
    """Requests signed by a hotkey (btauth/1) and billed to its gamma account."""

    enabled: bool = False
    public_url: str = ""
    refresh_per_min: int = 60
    gamma: Any = None  # credits.gamma.GammaConfig, parsed only when enabled

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> HotkeyRequestsConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_HOTKEY_REQUESTS", False):
            return cls()
        url = _text(e, "FUGAL_GATEWAY_PUBLIC_URL")
        return cls(
            enabled=True,
            public_url=_public_url(url) if url else "",
            refresh_per_min=_integer(e, "FUGAL_GATEWAY_GAMMA_REFRESH_PER_MIN", 60),
            gamma=_gamma(e),
        )

    def problems(self, process: str) -> list[str]:
        if not self.enabled or process != PROCESS_SERVE:
            return []  # control only settles hotkey rows; it needs the ledger, nothing else
        out = []
        if not self.gamma.enabled:
            out.append(
                "FUGAL_GATEWAY_HOTKEY_REQUESTS is on but FUGAL_SERVICE_HOTKEY is not set: "
                "signed requests must name this gateway's service hotkey"
            )
        if not self.public_url:
            out.append(
                "FUGAL_GATEWAY_HOTKEY_REQUESTS is on but FUGAL_GATEWAY_PUBLIC_URL is not set: "
                "/services.json needs it for its absolute urls"
            )
        return out


@dataclass(frozen=True)
class GammaReaderConfig:
    """The control job that credits gamma spent at the service hotkey."""

    enabled: bool = False
    interval_s: float = 60.0
    gamma: Any = None  # credits.gamma.GammaConfig

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GammaReaderConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_GAMMA_READER", False):
            return cls()
        return cls(
            enabled=True,
            interval_s=_number(e, "FUGAL_GATEWAY_GAMMA_INTERVAL_S", 60.0, low=1.0),
            gamma=_gamma(e),
        )

    def problems(self, process: str) -> list[str]:
        if not self.enabled or process != PROCESS_CONTROL:
            return []
        if not self.gamma.enabled:
            return [
                "FUGAL_GATEWAY_GAMMA_READER is on but FUGAL_SERVICE_HOTKEY is not set: the "
                "reader credits what was spent at that hotkey"
            ]
        return []


@dataclass(frozen=True)
class StakeAllowanceConfig:
    """The stake tier, the wallet-link routes and the ``/v1/me`` stake fields."""

    enabled: bool = False
    rules: Any = None  # credits.grants.StakeConfig

    retired: tuple[str, ...] = ()  # the pilot's removed settings that are still set
    # The aggregator class's pricing policy (``FUGAL_PRICING_POLICY``), read only with the
    # stake tier on: anything but ``market`` refuses to start the serving process, where
    # the cheapest-route guard runs (``problems``).
    aggregator_policy: str = "market"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> StakeAllowanceConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_STAKE_ALLOWANCE", False):
            return cls()
        return cls(
            enabled=True,
            rules=_stake_rules(e),
            retired=_retired_stake(e),
            aggregator_policy=_aggregator_policy(e),
        )

    def problems(self, process: str) -> list[str]:
        out = _retired_problems(self.retired)
        if self.enabled and process == PROCESS_SERVE and self.aggregator_policy != "market":
            # The cheapest-route guard prices Fugal's routes as compute_charge bills them;
            # an uncapped aggregator margin (the default legacy_margin, cost x 1.4) puts
            # Fugal's floor above the official price, so any miner at or below list would
            # pass for a model whose cheapest route is an aggregator's.
            out.append(
                "FUGAL_GATEWAY_STAKE_ALLOWANCE is on but aggregator routes are priced by "
                f"{self.aggregator_policy!r}, not 'market': the allowance's cheapest-route "
                "guard needs every Fugal price capped at the official one. Set "
                "FUGAL_PRICING_POLICY=aggregator=market (deploy/env/pricing.market-2026-11-28.env)"
            )
        return out


def _aggregator_policy(e: Mapping[str, str]) -> str:
    """The aggregator class's policy under ``FUGAL_PRICING_POLICY``; an unreadable setting
    is reported by the pricing configuration's own check, so it reads as ``market`` here."""
    from fugal_gateway.billing.pricing import PricingConfig, PricingError
    from fugal_gateway.contracts.types import SupplierClass

    try:
        return str(PricingConfig.from_env(e).policy_for(SupplierClass.AGGREGATOR))
    except PricingError:
        return "market"


def _retired_stake(e: Mapping[str, str]) -> tuple[str, ...]:
    from fugal_gateway.credits.grants import retired_stake_settings

    return tuple(retired_stake_settings(e))


def _retired_problems(names: Sequence[str]) -> list[str]:
    return [
        f"{n} is set but no longer read: the v8 lock allowance has no budget, cap or "
        "stake kind (the grant is a share of the day's miner pool). Unset it"
        for n in names
    ]


@dataclass(frozen=True)
class StakeGrantsConfig:
    """The control job that snapshots the day's locks and grants the day's allowance
    (``credits.stake.run_grant_job``, the v8 rule in ``credits.grants``)."""

    enabled: bool = False
    check_interval_s: float = 60.0
    rules: Any = None  # credits.grants.StakeConfig
    miner_supply: bool = False  # FUGAL_GATEWAY_MINERS: the pool is read through its reader
    retired: tuple[str, ...] = ()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> StakeGrantsConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_STAKE_GRANTS", False):
            return cls()
        return cls(
            enabled=True,
            check_interval_s=_number(e, "FUGAL_GATEWAY_STAKE_GRANT_CHECK_S", 60.0, low=1.0),
            rules=_stake_rules(e),
            miner_supply=_flag(e, "FUGAL_GATEWAY_MINERS", False),
            retired=_retired_stake(e),
        )

    def problems(self, process: str) -> list[str]:
        if not self.enabled or process != PROCESS_CONTROL:
            return []
        out = _retired_problems(self.retired)
        if not self.rules.enabled:
            out.append(
                "FUGAL_GATEWAY_STAKE_GRANTS is on but FUGAL_OWNER_COLDKEYS is not set: name "
                "Fugal Labs' own coldkeys, which the rule excludes from public alpha"
            )
        if not self.miner_supply:
            out.append(
                "FUGAL_GATEWAY_STAKE_GRANTS needs miner supply on (FUGAL_GATEWAY_MINERS=1): "
                "the allowance is a share of the day's miner pool, read through the miner "
                "side's chain reader (the only one that knows the epoch length)"
            )
        return out


@dataclass(frozen=True)
class TokenomicsFeedConfig:
    """The public counts feed, ``GET /v1/tokenomics/live`` (``credits.feed``): control
    builds the document from the lock allowance's day record and writes it to the miner
    state directory; serve reads that file. Off by default: no file, and the route 404s."""

    enabled: bool = False
    miner_supply: bool = False  # FUGAL_GATEWAY_MINERS
    state_dir: str = ""  # FUGAL_GATEWAY_MINERS_DIR: where the file is
    grants: bool = False  # FUGAL_GATEWAY_STAKE_GRANTS: what writes the day record

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TokenomicsFeedConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_TOKENOMICS_FEED", False):
            return cls()
        return cls(
            enabled=True,
            miner_supply=_flag(e, "FUGAL_GATEWAY_MINERS", False),
            state_dir=_text(e, "FUGAL_GATEWAY_MINERS_DIR"),
            grants=_flag(e, "FUGAL_GATEWAY_STAKE_GRANTS", False),
        )

    def problems(self, process: str) -> list[str]:
        if not self.enabled:
            return []
        out = []
        if not self.miner_supply or not self.state_dir:
            out.append(
                "FUGAL_GATEWAY_TOKENOMICS_FEED needs miner supply on (FUGAL_GATEWAY_MINERS=1 "
                "and FUGAL_GATEWAY_MINERS_DIR): control writes the feed into the miner "
                "state directory and serve reads it from there"
            )
        if process == PROCESS_CONTROL and not self.grants:
            out.append(
                "FUGAL_GATEWAY_TOKENOMICS_FEED needs the grant job (FUGAL_GATEWAY_STAKE_GRANTS"
                "=1) in control: the feed shows the day record that job writes"
            )
        return out


@dataclass(frozen=True)
class DemandFeeConfig:
    """Rule 2, the demand fee (``billing.demand_fee``, ``credits.demand``): control
    computes ``u`` from its per-epoch lock records and writes it to the miner state
    directory; serve reads it and freezes it on each request. Off by default: no fee, and
    every price is today's. The fee's ceiling and the card share are pricing settings
    (``FUGAL_FEE_CEILING_BPS``, ``FUGAL_CARD_FEE_BPS``, ``billing.pricing.PricingConfig``)."""

    enabled: bool = False
    window_epochs: int = 140
    miner_supply: bool = False  # FUGAL_GATEWAY_MINERS
    state_dir: str = ""  # FUGAL_GATEWAY_MINERS_DIR: where the file is

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> DemandFeeConfig:
        e = os.environ if env is None else env
        if not _flag(e, "FUGAL_GATEWAY_DEMAND_FEE", False):
            return cls()
        return cls(
            enabled=True,
            window_epochs=_whole(e, "FUGAL_DEMAND_WINDOW_EPOCHS", 140, low=1),
            miner_supply=_flag(e, "FUGAL_GATEWAY_MINERS", False),
            state_dir=_text(e, "FUGAL_GATEWAY_MINERS_DIR"),
        )

    def problems(self, process: str) -> list[str]:
        if not self.enabled:
            return []
        if process == PROCESS_CONTROL and not (self.miner_supply and self.state_dir):
            return [
                "FUGAL_GATEWAY_DEMAND_FEE needs miner supply on in control "
                "(FUGAL_GATEWAY_MINERS=1 and FUGAL_GATEWAY_MINERS_DIR): u is computed from the "
                "per-epoch lock records the finalizer's side keeps (the switch opens that "
                "store, lock_records.sqlite in the miner state directory, even with the lock "
                "allowance off) and written there for serve"
            ]
        if process == PROCESS_SERVE and not self.state_dir:
            return [
                "FUGAL_GATEWAY_DEMAND_FEE needs FUGAL_GATEWAY_MINERS_DIR in serve: u is read "
                "from the file control writes there (demand_u.json)"
            ]
        return []


@dataclass(frozen=True)
class ChainReaderConfig:
    """The chain the credit features read. There is ONE chain reader in the gateway,
    ``control.connect_chain``, configured by the miner block's ``FUGAL_GATEWAY_CHAIN`` and
    ``FUGAL_GATEWAY_CHAIN_NETWORK``; this is the credit side's view of those two.

    ``network`` is the variable as written: empty when it is not set. Miner supply
    defaults to finney; a credit feature that must build the reader itself (hotkey
    requests in serve; the control jobs when miner supply is off) wants the network
    named, so that a serving process never reads a chain nobody chose."""

    kind: str = CHAIN_SUBSTRATE
    network: str = ""
    retired_hook: bool = False  # FUGAL_GATEWAY_CHAIN_READER is still set

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ChainReaderConfig:
        e = os.environ if env is None else env
        return cls(
            kind=_text(e, "FUGAL_GATEWAY_CHAIN", CHAIN_SUBSTRATE).lower(),
            network=_text(e, "FUGAL_GATEWAY_CHAIN_NETWORK"),
            retired_hook=bool(_text(e, RETIRED_CHAIN_READER_ENV)),
        )

    @property
    def configured(self) -> bool:
        return bool(self.network)

    def problems(self, process: str) -> list[str]:
        if not self.retired_hook:
            return []
        return [
            f"{RETIRED_CHAIN_READER_ENV} is set and is no longer read: the credit features "
            "use the gateway's one chain reader. Unset it and set FUGAL_GATEWAY_CHAIN_NETWORK"
        ]


@dataclass(frozen=True)
class CreditsConfig:
    """Every credit feature's section. ``check(process)`` is the start-up validation."""

    hotkey: HotkeyRequestsConfig = field(default_factory=HotkeyRequestsConfig)
    gamma_reader: GammaReaderConfig = field(default_factory=GammaReaderConfig)
    stake: StakeAllowanceConfig = field(default_factory=StakeAllowanceConfig)
    grants: StakeGrantsConfig = field(default_factory=StakeGrantsConfig)
    chain: ChainReaderConfig = field(default_factory=ChainReaderConfig)
    feed: TokenomicsFeedConfig = field(default_factory=TokenomicsFeedConfig)
    demand: DemandFeeConfig = field(default_factory=DemandFeeConfig)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CreditsConfig:
        e = os.environ if env is None else env
        return cls(
            hotkey=HotkeyRequestsConfig.from_env(e),
            gamma_reader=GammaReaderConfig.from_env(e),
            stake=StakeAllowanceConfig.from_env(e),
            grants=StakeGrantsConfig.from_env(e),
            chain=ChainReaderConfig.from_env(e),
            feed=TokenomicsFeedConfig.from_env(e),
            demand=DemandFeeConfig.from_env(e),
        )

    @property
    def any_enabled(self) -> bool:
        return (
            self.hotkey.enabled
            or self.gamma_reader.enabled
            or self.stake.enabled
            or self.grants.enabled
        )

    def needs_chain(self, process: str) -> bool:
        if process == PROCESS_CONTROL:
            return self.gamma_reader.enabled or self.grants.enabled
        # Serve: the on-demand gamma read after a no-credit answer is the only thing that
        # discovers a NEW customer (it creates their account row; the control reader then
        # covers every hotkey with a row). Without it a first-time payer is never credited.
        return self.hotkey.enabled

    def check(self, process: str, *, shared_chain: bool = False) -> CreditsConfig:
        """Raise ``ConfigError`` naming every problem for ``process`` (serve or control);
        return self when there is none.

        ``shared_chain`` says a chain reader already exists for this process: the miner
        side's, in a control process with miner supply on (the credit jobs take that very
        reader), or one a test passed in. Without it the credit features build the reader
        themselves, with ``control.connect_chain``, and the chain settings must allow it."""
        problems = [
            *self.hotkey.problems(process),
            *self.gamma_reader.problems(process),
            *self.stake.problems(process),
            *self.grants.problems(process),
            *self.chain.problems(process),
            *self.feed.problems(process),
            *self.demand.problems(process),
        ]
        if self.needs_chain(process) and not shared_chain:
            if self.chain.kind == CHAIN_FAKE:
                problems.append(
                    "FUGAL_GATEWAY_CHAIN=fake is for tests, which pass their fake reader in: "
                    "the command line cannot run it"
                )
            elif self.chain.kind != CHAIN_SUBSTRATE:
                problems.append("FUGAL_GATEWAY_CHAIN must be substrate or fake")
            elif not self.chain.configured:
                problems.append(
                    "hotkey requests (serve), the gamma reader and the stake grant job (control) "
                    "read the chain: set FUGAL_GATEWAY_CHAIN_NETWORK (a bittensor network name "
                    "or a ws:// URL)"
                )
        if problems:
            raise ConfigError("; ".join(problems))
        return self


# --------------------------------------------------------------------------- the sealed box

# The sealed gateway (docs/SEALED_GATEWAY_DESIGN.md, build step 4). Every one is off or
# unset by default, so a gateway that sets none of them reads and does exactly what it did
# before. Read by ``SealedConfig.from_env`` only.
SEALED_ENV: Mapping[str, str] = {
    "FUGAL_GATEWAY_SEALED": "serve, control: 1 runs as the sealed gateway: secrets only from "
    "the sealed bundle (FUGAL_GATEWAY_SEALED_BUNDLE, required), suppliers only from the "
    "baked list inside the image (fugal_gateway/baked_suppliers.json), each supplier's "
    "client held to its baked hosts, no mock relay attestation or private relays, no "
    "loopback operator view (default 0)",
    "FUGAL_GATEWAY_SEALED_BUNDLE": "serve, control: path of the secrets bundle in memory, "
    "<secrets dir>/bundle.json on the tmpfs the attest service writes after a verified push, "
    "or after a restart from its copy on the encrypted disk (sealed_bundle.py, "
    "attest/provision.py). Set, every secret comes from it and none may be in the "
    "environment. Unset (the default): secrets come from the environment and key files as "
    "before",
    "FUGAL_GATEWAY_SEALED_WAIT_S": "serve, control: seconds to wait at start for the bundle "
    "to appear (default 0: refuse at once when it is absent)",
    "FUGAL_GATEWAY_HEAD_RELOAD_S": "serve: seconds between reads of the head pointer "
    "(FUGAL_HEAD_POINTER, which fugal-core's follower writes); a new head is loaded beside "
    "the served one, checked, and swapped in without a restart (head_reload.py). Default 0: "
    "off, the head changes only at a restart (fugal-apply-head). At least 10 when on",
    "FUGAL_GATEWAY_SEED_POINTER": "serve, with the head reload on: a head pointer baked "
    "into the image (the head production served when the image was built). Served at a "
    "start with no follower pointer and no last good head, and as the fallback before the "
    "shipped head, until the follower lands a head after its own parity checks",
    "FUGAL_GATEWAY_PINNED_HEAD": "serve: a head pointer baked into the image (version-1 "
    "pointer, head and menu beside it). Set, that head is served and nothing replaces it: the "
    "head reload, the seed pointer and FUGAL_CORE_HEAD are refused beside it, and `follow` "
    "will not run (pinned_head.py). Default unset: the head comes from the follower or "
    "FUGAL_CORE_HEAD as before",
    "FUGAL_GATEWAY_PINNED_HEAD_SHA256": "serve: the pinned head's sha256 (64 hex); required "
    "with FUGAL_GATEWAY_PINNED_HEAD, which must name exactly this head",
    "FUGAL_GATEWAY_SERVED_RECORD": "serve: where the record of a pinned head is written for "
    "the /attestation document (the attest container's FUGAL_ATTEST_ROUTER_FILE); required "
    "with FUGAL_GATEWAY_PINNED_HEAD",
    "FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS": "serve: the most tokens the router may read of a "
    "request (e.g. 2048), handed to fugal-core; a head fit under another cap, or one that "
    "records none, is refused at start and at reload. Default unset: no check",
    "FUGAL_GATEWAY_HEAD_RELOAD_STATE": "serve: file listing heads that failed to load, so "
    "they are not tried again (default: head_reload.json beside the journal)",
    "FUGAL_GATEWAY_SERVE_LIVE_DIR": "serve: directory of the live files (python -m "
    "fugal_gateway.live --out), served at GET /live/latency.json, stats.json and status.json "
    "(default unset: those paths are 404)",
    "FUGAL_GATEWAY_SERVE_LEDGER_DIR": "serve: the control process's FUGAL_GATEWAY_LEDGER_DIR, "
    "served read-only at GET /ledger/<key> (default unset: 404)",
    "FUGAL_GATEWAY_OPS_TOKEN_SHA256": "serve: sha256 (hex) of the operator token that opens "
    "the operator view, GET /ops/v1/* (opsview.py); with the sealed bundle, its "
    "operator_token instead (setting both is refused). Unset with no bundle token: those "
    "paths are 404",
    "FUGAL_GATEWAY_OPS_LOG_DIR": "serve, control: directory (a tmpfs) where each process keeps "
    "its last log lines for the operator view, at most 2 MiB per process, secrets redacted "
    "(bodies are never logged). Default unset: no log view",
    "FUGAL_GATEWAY_OPS_CONTROL_URL": "serve: the control process's listener, e.g. "
    "http://control:8191, whose /health the operator view shows at /ops/v1/control "
    "(default unset: 404)",
    "FUGAL_GATEWAY_SAYGM_ATTEST_S": "control: seconds between SayGM attestation checks run "
    "inside control (the fugal-gateway-saygm-attest timer as a loop); writes "
    "FUGAL_GATEWAY_SUPPLIER_ATTESTATION, reads FUGAL_GATEWAY_SAYGM_APPROVED, needs the "
    "subnet's quote verifier installed (default 0: off; 300 is the timer's interval)",
    "FUGAL_GATEWAY_SAYGM_APPROVED": "control: path of SayGM's approved measurements "
    "(deploy/saygm-attestation.production.json)",
    "FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S": "control: seconds between attestation checks of "
    "every Venice e2ee-* model the catalogue routes (TDX quote by DCAP, key bound to the "
    "quote with a fresh nonce, GPU evidence bound to the nonce); writes "
    "FUGAL_GATEWAY_VENICE_E2EE_STATUS, reads Venice's key like the price refresh, needs the "
    "subnet's quote verifier installed (default 0: off; 300 recommended: a key is used for "
    "at most 15 minutes after its last check)",
    "FUGAL_GATEWAY_STATE_GATE": "serve, control: the encrypted volume's mount "
    "(/var/lib/fugal), as the attest service's FUGAL_ATTEST_STATE_ROOT. Set, the process "
    "waits at start until this TD owns the state (carryover/state.json is live), parks "
    "meanwhile, and stops (SIGTERM, the normal drain) when the state is fenced or handed "
    "off (docs/SEALED_STATE_CARRYOVER.md). Default unset: no gate",
}

MIN_HEAD_RELOAD_S = 10.0


@dataclass(frozen=True)
class SealedConfig:
    """The sealed gateway's settings: paths, switches and intervals; never a secret."""

    sealed: bool = False
    bundle_path: str = ""
    wait_s: float = 0.0
    head_reload_s: float = 0.0
    head_reload_state: str = ""
    seed_pointer: str = ""  # FUGAL_GATEWAY_SEED_POINTER (the head reload's seed head)
    # Pinned head mode and the router's input cap (2026-12-16; pinned_head.py checks them).
    pinned_head: str = ""
    pinned_head_sha256: str = ""
    served_record: str = ""
    router_max_input_tokens: str = ""
    live_dir: str = ""
    ledger_dir: str = ""
    ops_token_sha256: str = ""
    ops_log_dir: str = ""
    ops_control_url: str = ""
    saygm_attest_s: float = 0.0
    saygm_approved: str = ""
    venice_e2ee_attest_s: float = 0.0
    state_gate: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SealedConfig:
        e = os.environ if env is None else env
        cfg = cls(
            sealed=_flag(e, "FUGAL_GATEWAY_SEALED", False),
            bundle_path=_text(e, "FUGAL_GATEWAY_SEALED_BUNDLE"),
            wait_s=_off_or_at_least(e, "FUGAL_GATEWAY_SEALED_WAIT_S", 1.0),
            head_reload_s=_off_or_at_least(e, "FUGAL_GATEWAY_HEAD_RELOAD_S", MIN_HEAD_RELOAD_S),
            head_reload_state=_text(e, "FUGAL_GATEWAY_HEAD_RELOAD_STATE"),
            seed_pointer=_text(e, "FUGAL_GATEWAY_SEED_POINTER"),
            pinned_head=_text(e, "FUGAL_GATEWAY_PINNED_HEAD"),
            pinned_head_sha256=_text(e, "FUGAL_GATEWAY_PINNED_HEAD_SHA256").lower(),
            served_record=_text(e, "FUGAL_GATEWAY_SERVED_RECORD"),
            router_max_input_tokens=_text(e, "FUGAL_GATEWAY_ROUTER_MAX_INPUT_TOKENS"),
            live_dir=_text(e, "FUGAL_GATEWAY_SERVE_LIVE_DIR"),
            ledger_dir=_text(e, "FUGAL_GATEWAY_SERVE_LEDGER_DIR"),
            ops_token_sha256=_sha256_hex(e, "FUGAL_GATEWAY_OPS_TOKEN_SHA256"),
            ops_log_dir=_text(e, "FUGAL_GATEWAY_OPS_LOG_DIR"),
            ops_control_url=_text(e, "FUGAL_GATEWAY_OPS_CONTROL_URL").rstrip("/"),
            saygm_attest_s=_off_or_at_least(e, "FUGAL_GATEWAY_SAYGM_ATTEST_S", 60.0),
            saygm_approved=_text(e, "FUGAL_GATEWAY_SAYGM_APPROVED"),
            venice_e2ee_attest_s=_off_or_at_least(e, "FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S", 60.0),
            state_gate=_text(e, "FUGAL_GATEWAY_STATE_GATE"),
        )
        problems = cfg.problems()
        if problems:
            raise ConfigError("; ".join(problems))
        return cfg

    def problems(self) -> list[str]:
        out = []
        if self.sealed and not self.bundle_path:
            out.append(
                "FUGAL_GATEWAY_SEALED=1 needs FUGAL_GATEWAY_SEALED_BUNDLE: in the sealed "
                "gateway every secret comes from the sealed bundle"
            )
        for name, path in (
            ("FUGAL_GATEWAY_SEALED_BUNDLE", self.bundle_path),
            ("FUGAL_GATEWAY_SERVE_LIVE_DIR", self.live_dir),
            ("FUGAL_GATEWAY_SERVE_LEDGER_DIR", self.ledger_dir),
            ("FUGAL_GATEWAY_OPS_LOG_DIR", self.ops_log_dir),
            ("FUGAL_GATEWAY_STATE_GATE", self.state_gate),
        ):
            if path and not os.path.isabs(path):
                out.append(f"{name} must be an absolute path")
        if self.ops_control_url and not re.fullmatch(r"https?://[^\s/?#]+", self.ops_control_url):
            out.append("FUGAL_GATEWAY_OPS_CONTROL_URL must be http(s)://host[:port]")
        if self.saygm_attest_s and not self.saygm_approved:
            out.append("FUGAL_GATEWAY_SAYGM_ATTEST_S needs FUGAL_GATEWAY_SAYGM_APPROVED")
        return out

    @property
    def bundle(self) -> bool:
        return bool(self.bundle_path)
