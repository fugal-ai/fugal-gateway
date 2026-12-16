# fugal-gateway

The Fugal inference gateway: the code that serves fugalai.com's API.

A buyer sends an OpenAI- or Anthropic-shaped request. The gateway picks the model
(`fugal/auto`, the default) or takes the one the buyer named, picks the cheapest eligible
supplier for it, streams the answer, and records exactly what it cost and what was charged.

- `docs/CONTRACTS.md`: the interfaces and rules every package is built against.
- `docs/WEB_CONTRACT.md`: what fugalai.com depends on.
- `docs/MINERS_OPERATIONS.md`: subnet miners as suppliers (off by default).
- `docs/CREDITS_OPERATIONS.md`: stake allowance and wallet payments (off by default).
- `docs/PARITY.md`: the signed records that let a route serve a router pick.

## Who serves a request

These rules are in the code (`fugal_gateway/handlers/answer.py`, `selection/`,
`billing/exposure.py`) and are set out in `docs/CONTRACTS.md` sections 2a to 4.

- **A model name in the catalog** is that model. Every route the catalog and the miner
  registry offer for it is a candidate, cheapest expected charge first.
- **`fugal/auto`** (or no model at all) is a **router pick**: the router chooses an
  entry and the call is sent exactly as the head scored it, with the entry's own output
  budget (a caller's smaller `max_tokens` lowers it). It is served by the pinned OpenRouter
  call unless a signed parity record says another route is equivalent (or, with
  `FUGAL_GATEWAY_ROUTER_VETTED_SUPPLY=1`, a vetted supplier's route carries the entry's
  settings unchanged). The pre-rename ids `openfugu/auto` and `fugu2` are retired: a 404
  `model_not_found` naming `fugal/auto`. The parity tool refuses miner routes, so no router pick reaches a miner
  today.
- **A model name the catalog does not list** is a 404 `model_not_found`, with
  `error.suggestion` when one listed id is obviously meant (owner decision 2026-12-05).
  `FUGAL_GATEWAY_UNKNOWN_MODEL=auto` brings back the old behaviour: a router pick, with
  `X-Fugal-Model-Fallback: router` on the answer.
- **The free tier is the router only.** A named model is open to it only if the catalog
  marks it `free_tier: true`. A free-tier request never reaches a miner.
- **A miner route needs a reservation.** The request must hold a worst-case reservation
  priced at retail before any miner is called, or the miner routes are dropped.
- **A router pick is reserved at a measured bound**, not a worst case:
  `min(entry budget, max(4096, 4 x the entry's measured mean output))`, or the budget the
  caller set. A named model is reserved at the budget sent.
- **A miner earns only on what was collected** from the buyer, on the usage its relay
  reports capped at what the request could have used.
- **Relays are called in the provider's own format.** OpenAI, Anthropic and Gemini
  formats are built (`fugal_gateway/wire/outbound_*.py`, `suppliers/miner_relay.py`). The
  Anthropic and Gemini formats were written to the providers' documented formats and have
  not been checked against the real providers.

## Develop

```sh
export UV_PROJECT_ENVIRONMENT=$HOME/.venvs/fugal-gateway   # keep the venv off /mnt
uv sync
uv run pytest -q
uv run ruff check .
```

Tests never call a real supplier or spend money, and use a fake router.

## Run it

```sh
uv run fugal-gateway env             # every environment variable that is read, and what for
uv run fugal-gateway serve --check   # build everything from the environment, then exit
uv run fugal-gateway serve           # the public gateway, port 8090
uv run fugal-gateway control         # the reconciler loop and the periodic jobs; /health on 127.0.0.1:8091
```

`serve` needs the journal file (`FUGAL_GATEWAY_JOURNAL`, on a local disk), the catalog
(`FUGAL_GATEWAY_CATALOG`), the Supabase ledger variables and the real router (below);
`control` needs only the journal and the ledger, and listens on its own port (8091,
`FUGAL_GATEWAY_REGISTRY_PORT`) for its `GET /health`. `--check` works on both and is the first
step on a new box: it reports a missing file, an unusable catalog or a missing router in
one sentence and never listens. Neither command makes a paid call at start-up; a supplier
is called only when a buyer's request arrives. Tests never spend money: they run the same
application over fake suppliers, a fake router and a fake ledger.

The real router is fugal-core (package `fugal`). It is not a dependency of this package and is
not part of this repository: it is imported from a fugal-core tree named by `FUGAL_CORE_DIR`,
and the gateway's tests use a stub, so the test suite runs without it. The sealed image builds
fugal-core at the commit pinned in `deploy/tdx/pins.json`. fugal-core is not published yet; until
it is, the router layer of that image cannot be rebuilt from public sources alone.

## Licence

Apache License 2.0 (`LICENSE`). Code adapted from other projects is listed in `NOTICE`.

## Security

Please report a vulnerability privately through GitHub's "Report a vulnerability" (Security
tab) rather than in a public issue.
