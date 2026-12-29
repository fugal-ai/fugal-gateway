# CLAUDE.md: fugal-gateway

Instructions for coding agents working in this repository.

## Hard rules

1. **No paid API calls without fresh, explicit approval from the maintainers, per run.** Tests use fake
   upstreams only. Anything that could spend money must refuse to start without an
   approval reference and must print a `[PAID ~$X]` estimate first.
2. **Never print, log or commit any part of a key**: supplier keys, Supabase service key,
   miner node secrets, signing keys.
3. **No float on a money path.** Use `contracts/money.py`. Round in the platform's favour.
4. **`fugal/auto` never leaves the pinned call** unless either a passing, signed parity record
   exists for that route and request hash, or the route belongs to a gateway-side supplier that
   passed the whitelist due diligence (permission, `supplier-test --all`,
   `verified_against_real_api`, per-answer model and receipt checks) and
   `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY` is on. Owner decision, 2026-12-03. A miner route
   needs a parity record, or (owner decision 2026-12-29) `FUGAL_GATEWAY_ROUTER_MINER_SUPPLY`
   on too and `DefaultSelector.vetted_miner_ok`: priced at or under the pick's bill cap and
   its relay carrying every setting of the pinned request but its OpenRouter routing.
5. **`docs/CONTRACTS.md` and `contracts/` are frozen.** Propose a change to the maintainers; do
   not edit them inside a feature branch.
6. **Never log request or response bodies.** Request records hold ids, sizes, token counts
   and money only.
7. Honesty rules from the workspace apply: report failures plainly, and never present a
   mock result as a real one.

## Layout

`fugal_gateway/contracts` (interfaces), `schemas`, `wire`, `auth`, `billing`, `catalog`,
`suppliers`, `selection`, `stream`, `handlers`, `ledger`, `registry`, `finalizer`, `chain`,
`credits`, `parity_tool`, `app.py`, `control.py`, `config.py`, `cli.py`.

## Commands

`uv run pytest -q` · `uv run ruff check .` · `uv run ruff format --check .`

Code ported from fugal-core or SayGM (both Apache-2.0) is listed in `NOTICE`.
