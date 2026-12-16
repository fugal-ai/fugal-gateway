# State carry-over between sealed gateway releases

Written 2026-12-15.

## Decision

**The old TD hands its whole state to the new TD over an attested, sealed channel (option
b).** Both TDs check each other's quote against a signed list of gateway images. The operator
carries only ciphertext between them. One journal, one registry and one finalizer state move
together, so exactly one TD owns every epoch. The new TD continues exactly where the old one
stopped, as a restarted process would.

- **(a) An in-place upgrade on the same VM does not work.** The disk key is sealed to the
  compose hash, so a new compose cannot open the old disk (next section).
- **(c) Moving the state to Supabase is rejected.** Miners' node secrets and the journal
  would sit where the operator can read them. Encrypting them with a key held in the TD
  needs this same hand-off for the key. It would also move the ledger's source of truth out
  of the attested code.

## What dstack's `tpm` key provider binds the disk key to

These are the sources dstack-cloud 0.6.1 runs: meta-dstack-cloud `v0.6.1` (`5a1bfeae`) pins
`Phala-Network/dstack-cloud@603c6ee5`. B below is
`https://github.com/Phala-Network/dstack-cloud/blob/603c6ee5db99ea4cb0e63f4768fcd215ceb64ede/`.

- **The seed.** At first boot the vTPM makes a random 32-byte seed. It is sealed under
  primary key `0x81000100` and stored at NV index `0x01801101`. Every later boot unseals it.
  Source: B`dstack-util/src/system_setup.rs#L942-L975`.
- **The disk key** is `derive(seed, "app-disk-key")`. Source: B`dstack-util/src/main.rs#L827-L853`.
- **The seal policy is PCR 0, 2 and 14.** In dstack's own words: 0 is "firmware version and
  NonHostInfo", 2 is the UKI, and 14 is "the app compose hash". Source:
  B`tpm-attest/src/lib.rs#L25-L35`, `dstack_pcr_policy()`.
- **What reaches PCR 14.** On GCP every runtime event goes into both RTMR3 and PCR 14. Before
  the unseal these arrive: system-preparing, app-id (the compose hash cut to 20 bytes, since
  KMS is off), compose-hash, instance-id, boot-mr-done. Sources:
  B`dstack-attest/src/lib.rs#L18-L36`, B`system_setup.rs#L1318-L1406`.
- **When the PCRs differ, boot stops.** The log reads "failed to unseal from TPM". The disk is
  not formatted. Source: B`tpm2/src/commands.rs#L519-L585`.
- **A data disk moved to another VM stays locked.** That VM's vTPM lacks the NV index, so it
  makes a new seed, and `luksOpen` then fails. Source: B`system_setup.rs#L1074-L1160, L1293-L1298`.
- **There is no "update the compose" command.** `dstack-cloud deploy` refuses an existing VM.
  The compose sits on a separate `<name>-shared` disk; swapping that disk changes PCR 14.
  Source: the `dstack-cloud` script in meta-dstack-cloud, lines
  1119-1390.

So the encrypted disk opens only on the same VM, with the same firmware, image, compose and
instance seed. That is what makes the sealed guarantee hold. It also means a new release
starts with an empty disk.

**A new risk follows from PCR 0 covering firmware.** A GCP firmware roll between two boots of
the same TD would leave it unable to unseal its own disk. The base measurement has already
moved twice (11-03 and 12-13). See the risks section.

## The protocol

Code lives in `fugal_gateway/carryover/`. It runs in the `attest` container, the one process
that is up in every state. The endpoints are `/carryover/*`, served on port 8444 and through
the TLS front. Every endpoint needs the pushed operator token.

Each TD keeps a state file, `/var/lib/fugal/carryover/state.json`. Its states are `awaiting`,
`live`, `fenced` and `handed_off`. `serve` and `control` (`FUGAL_GATEWAY_STATE_GATE`) start
only once the state is `live`, and wait in "parked" until then. A watcher stops them, with the
normal SIGTERM drain, when the state leaves `live`.

1. **Before anything moves.** The new TD boots `awaiting`. It gets the secrets push and its
   certificate as today. The signed **peers list** goes to both TDs (`PUT /carryover/peers`).
   The list:
   - is signed by an offline ed25519 key; its public half is measured as
     `FUGAL_ATTEST_PEERS_PUBKEY`;
   - names `<base>:<compose>` for the old and the new gateway, so the same list allows the
     rollback;
   - expires within 30 days.
2. **New TD: `attest`.** It returns a quote over
   `SHA-512("fugal-gateway-carryover/1" ‖ sha256(X25519 key) ‖ nonce)`.
3. **Old TD: `fence`.** Serve and control drain and park. The API is down from here until
   the IP moves.
4. **Old TD: `export`.** The old TD checks:
   - that both writers have parked;
   - the new TD's quote, with the relay verifier: DCAP, not debug, the TPM half, the event
     log replayed to RTMR3, base and compose on the peers list, and the binding.

   It then copies the journal and the registry with SQLite's backup API and an integrity
   check, and adds `miners/` (finalizer records and built artifacts, terms, served-feedback
   ids, kill switch, signed approved list), `ledger/`, the status days, `HOLD` and prices.
   The tar starts with a manifest of hashes and secret-free counts. It is sealed to the new
   key: X25519 + HKDF + chunked ChaCha20-Poly1305. The header carries **the old TD's own
   quote over the ephemeral key**. The old TD becomes `handed_off` and never runs serve or
   control again.
5. **New TD: `import`.** Before decrypting anything, the new TD checks:
   - that the nonce is one it attested (each nonce is spent once);
   - the source quote, against the same list.

   Only the two TDs can derive the key. A forged archive (a made-up journal paying a fake
   miner) therefore does not open. The new TD unpacks to staging and checks every hash, then
   puts the files in place. Anything already there is set aside on its disk; nothing is
   deleted. It becomes `live`, and serve and control start.
6. **`release.py check`, then `move-ip`.**

**Epochs.** There is no boundary to align with. The finalizer state travels with the journal
it describes. The new TD's finalizer reads the same records:
- an epoch the old TD published stays published, and is never rebuilt;
- an epoch it closed or built is published by the new TD with the same bytes, under the same
  ledger key (D5);
- rows that finished after the last close land in the next epoch on the new TD.

Exactly one TD closes each epoch, because exactly one TD is ever `live` with a given state.
The 4320-block epochs make it likely the whole hand-off happens inside one epoch. If not, the
new TD closes the due epochs on its first tick.

**Unsettled rows** move as rows. The new reconciler settles them, as after a crash; billing is
idempotent on the request id. The old TD never settles again.

**An invited miner** keeps its invite, workers, node secrets (which stay inside the two TDs), offers,
suspensions and probe history.

**Rollback.**
- After the move: `handoff --from new --to old`, which is the same protocol. A `handed_off`
  TD accepts an import, and its stale state is set aside. Rows served by the new TD go back
  with it.
- Fenced but the export failed or was refused (nothing left the old TD): `POST
  /carryover/unfence` on the old TD; it is live again in about 20 s.
- Before the move, if the new TD is dead after the export: `POST /carryover/reclaim
  {"confirm": "the successor never served"}` on the old TD (it is `handed_off`), then delete
  the new one. This is safe only before the IP moved.
- `export` to a second key is refused unless `supersede` is given. Two TDs must never import
  one state.
