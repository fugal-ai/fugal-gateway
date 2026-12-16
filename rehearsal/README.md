# Miner rehearsal: the whole loop on a local chain

One command runs the gateway and the subnet together against a real subtensor node on this
machine, offline: chain, relay, gateway, miner, buyer, ledger, validators, emission. It is
the end-to-end check `docs/MINERS_OPERATIONS.md` section 10 describes, automated.

```
~/.venvs/fugal-gateway-final-reh/bin/python rehearsal/run.py \
    --subnet a private working copy \
    --subnet-python ~/.venvs/fugal-subnet-inf-final/bin/python
```

Every check prints `PASS` or `FAIL` with its evidence, a step that could not run prints
`NOT RUN`, and the whole account is written to `<out>/<UTC stamp>/report.json`. The exit
code is 0 only if every check passed. A run takes about 25 minutes (measured 1466 s on
2026-11-27: 70 checks, all PASS) and the machine peaked at 7.4 GB used while it ran (other
work included); it refuses to start below 4,500 MB free (`--min-mem-mb`).

`--phases happy,measure,earnings,activation,negative` (the default) selects what runs;
`happy` alone is steps 1 to 9. `--out` (default `/var/tmp/fugal-gateway-rehearsal`) is
outside git.

What the code under test now requires, and the harness follows (since `inference/m8`):
the miner accepts the registry's terms when it provisions the relay
(`inference_provision.py --registry ... --accept-terms <v> --terms-record <file>`) and
`register` reads that record; the detailed miner status is a request signed by the miner's
hotkey (the unsigned one is the public view, checked too); a miner route is used only when
the buyer holds a reservation (the buyer has $5; the free tier is router-only); the ledger
is pinned at exactly the first block of the next epoch (checked with `==`).

The later phases:

- `earnings`: a request whose buyer is spent down to 10 micro while it is in flight (the
  stand-in provider holds its usage frame back, `POST /_rehearsal/set`): the journal's
  `collected_micro` is 10 and the miner's effective earning is scaled by collected / bill;
  a request whose provider, and so the real relay, reports 5,000,000 prompt and 999,999
  completion tokens: billed and earned at the gateway's bounds, the worker faulted. The
  signed ledgers of those epochs must equal the journal's effective earnings.
- `activation`: validators with `FUGAL_INFERENCE_SCORER` unset and
  `FUGAL_INFERENCE_LEDGER_ON_BLOCK` one epoch ahead burn (`before_activation`), score the
  ledger from that block, and burn again (`deactivated`) from
  `FUGAL_INFERENCE_LEDGER_OFF_BLOCK`.
- `negative` "artifact missing" runs twice. The long-running validator re-asks for a
  pending ledger on a wall-clock cadence (30 s sleep, 60 s retry) and must land inside a
  22-block window (cutoff to the last block a step may start): 264 s on finney, about 7 s on
  this 0.3 s-block chain. So it runs once on the real clock and once with the validator's
  own clock x20 (`rehearsal/timewarp.py`, which replaces only the validator module's
  `time`; no validator line changes), the cadence-to-block ratio of about 6 s blocks.
- `stale weights`: with this chain's tempo 10 the v493 epoch's activity cutoff is
  `ActivityCutoffFactorMilli x tempo / 1000` = 138 blocks (the `ActivityCutoff` item, 5000,
  is not read). Once both validators' mechanism-1 `LastUpdate` is older than that, every
  chain epoch credits mechanism 1's miner budget to nobody. The pool checks read only chain
  epochs inside the cutoff, and this phase measures the flip.

## What it starts, and stops

| Piece | What | Code |
|---|---|---|
| chain | `subtensor-localnet:v493` in Docker (`fugal_gateway_rehearsal_chain`, ports 9944/9945), pinned by digest | the subnet's `scripts/dress_rehearsal.py` (`start_chain`, `setup_subnet`) and `scripts/dress_rehearsal_inference.py` (owner calls), imported |
| TAO/USD | root (Alice, sudo) names a throwaway oracle account; a thread feeds `SubtensorModule.feed_tao_usd_price` every 25 blocks | `run.py`, `start_feeder` |
| provider | `tests/fakes/upstream.py` `FakeUpstream.asgi_app()` over TLS, certificate for `api.openai.com` from a throwaway authority | `rehearsal/fake_provider.py` |
| relay | the subnet's real relay, `--mock-attestation --rehearsal-resolve <file>`, provisioned with `scripts/inference_provision.py --mock` | subnet repo |
| Supabase | `tests/fakes/supabase.py` `FakeSupabase` behind uvicorn | `rehearsal/supabase_server.py` |
| ledger store | `python -m http.server` over the ledger directory | `run.py` |
| control | `python -m fugal_gateway.cli control`: real `SubstrateChainReader`, mock attestation, local-directory publisher | shipped |
| serve | `fugal-gateway serve` with `cli.load_router` replaced by the tests' priced fake picker (fugal-core is not installed) | `rehearsal/serve.py` |
| miner | `fugal-gateway miners terms` and `invite`; `scripts/inference_miner.py register` and `offer` | both repos |
| validators | the subnet's `neurons/validator.py --once --mock`, two of them, `FUGAL_INFERENCE_SCORER=ledger`, the gateway's ledger key pinned through `FUGAL_INFERENCE_LEDGER_KEYS` | subnet repo |

Everything is stopped at the end, on success or failure: processes (by process group), the
container, and the run's `secret/` directory (throwaway wallets, the ledger key, the relay's
TLS material, the fake provider key) and `gw/miners/` (node secrets). Logs, the published
ledger, the public worker record and `report.json` stay.

## How the relay reaches the stand-in provider

The relay dials only hosts in its shipped `upstreams.json`, by name, on 443, verifying the
certificate for that name. The rehearsal does not change that list. The relay's
`--rehearsal-resolve FILE` (subnet repo, `fugal_subnet/inference/relay/rehearsal.py`) maps
listed names to `127.0.0.1` at a port and trusts only the file's authority. It is refused
unless `--mock-attestation` is also given, a listed name it does not map does not resolve at
all, and a name the list does not have is refused when the file is read.

## Environment

Two virtual environments, because the gateway needs Python 3.12 and the subnet's own venv
is 3.11:

- `~/.venvs/fugal-subnet-inf-final`: `uv sync --frozen --extra dev --extra relay` in the subnet
  checkout (relay, provisioning, miner script, validators).
- `~/.venvs/fugal-gateway-final-reh`: `uv sync --frozen` in this repo, then
  `uv pip install -c <constraints> bittensor==10.5.0`, where the constraints are the subnet's
  `uv.lock` exported (`uv export --frozen --no-hashes --no-dev --extra relay
  --no-emit-project`) minus every package this repo's lock already pins. The subnet package
  itself is put on `PYTHONPATH` (the subnet checkout), as the subnet's own scripts do; the
  control process imports only `fugal_subnet.config` and `fugal_subnet.benchmarks.slicer`
  from it in mock mode, and no torch. `uv pip check` reports the result consistent.

## What it does not prove

See the report in the lane's hand-off; in short: real TDX attestation, receipts, a real
provider, the S3 publisher, commit-reveal reveals at 12 s blocks, finney's state, and
anything about more than one miner.
