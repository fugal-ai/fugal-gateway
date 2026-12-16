"""The end-to-end miner rehearsal on a local subtensor v493 chain. One entry point.

    ~/.venvs/fugal-gateway-final-reh/bin/python rehearsal/run.py \
        --subnet a private working copy \
        --subnet-python ~/.venvs/fugal-subnet-inf-final/bin/python

See ``rehearsal/README.md`` for the environment. Everything runs on this machine: a Docker
local chain, a stand-in provider, the subnet's real relay in mock-attestation mode, the
gateway's real ``control`` and ``serve`` processes, a Supabase stand-in, a local ledger
directory served over HTTP, and two of the subnet's real validators. Nothing is paid and no
key is real. Every check is printed as PASS or FAIL with its evidence and written to
``<out>/report.json``; a step that cannot run is NOT RUN, never a pass.

Phases (``--phases``, default all): ``happy`` (steps 1-9), ``measure``, ``earnings`` (the
collection and usage-bound rules on a live request), ``activation`` (the block-based switch
of the ledger scorer, on then off), ``negative``.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GW_ROOT = Path(__file__).resolve().parents[1]
CHAIN_NAME = "fugal_gateway_rehearsal_chain"
ENDPOINT = "ws://127.0.0.1:9944"
MODEL = "openai/gpt-6.1-sol"  # the named model the miner offers and the buyer asks for
PROVIDER = "openai"
PROVIDER_HOST = "api.openai.com"
DISCOUNT_BP = 2000
TERMS_VERSION = "rehearsal-1"
BUYER_TOKEN = "tok-rehearsal-buyer-not-a-secret"
BUYER_USER = "00000000-0000-4000-8000-0000000be4e1"
# A whole TAO/USD price in the chain's unit (10**-9 dollars per TAO): $450.
TAO_USD = 450_000_000_000
FEED_EVERY_BLOCKS = 25
MECH1_SPLIT = 6553  # about 10% of the miner budget to mechanism 1
EPOCH_INTERVAL = 3600  # 300 blocks: the subnet's default interval
COLDKEYS = ("dr_val1", "dr_val2", "dr_m1")
VALIDATORS = ("dr_val1", "dr_val2")
STRIDE = 4096


# ---------------------------------------------------------------------------- report


@dataclass
class Report:
    rows: list[dict[str, Any]] = field(default_factory=list)
    measurements: dict[str, Any] = field(default_factory=dict)

    def check(self, step: str, name: str, ok: bool, detail: Any = "") -> bool:
        self.rows.append(
            {"step": step, "name": name, "result": "PASS" if ok else "FAIL", "detail": detail}
        )
        print(
            f"  [{'PASS' if ok else 'FAIL'}] {step}: {name}" + (f" -- {detail}" if detail else ""),
            flush=True,
        )
        return bool(ok)

    def not_run(self, step: str, name: str, why: str) -> None:
        self.rows.append({"step": step, "name": name, "result": "NOT RUN", "detail": why})
        print(f"  [NOT RUN] {step}: {name} -- {why}", flush=True)

    def measure(self, key: str, value: Any) -> None:
        self.measurements[key] = value
        print(f"  [MEASURE] {key}: {json.dumps(value, default=str)}", flush=True)

    def summary(self) -> int:
        print("\n" + "=" * 78)
        for r in self.rows:
            print(f"{r['result']:<8} {r['step']:<14} {r['name']}")
        failed = [r for r in self.rows if r["result"] != "PASS"]
        print("-" * 78)
        print(
            f"{len(self.rows) - len(failed)} passed, "
            f"{sum(r['result'] == 'FAIL' for r in self.rows)} failed, "
            f"{sum(r['result'] == 'NOT RUN' for r in self.rows)} not run"
        )
        return 1 if failed else 0


class StepFailed(RuntimeError):
    """A step the rest depends on failed; the run stops there and says so."""


# ---------------------------------------------------------------------------- processes


class Procs:
    """Every process this run starts, each with its own log file. All are stopped at the
    end, whatever happened."""

    def __init__(self, logs: Path) -> None:
        self.logs = logs
        self.running: dict[str, tuple[subprocess.Popen, Path]] = {}

    def start(self, name: str, argv: list[str], *, env: dict[str, str], cwd: Path) -> Path:
        log = self.logs / f"{name}.log"
        f = open(log, "a", encoding="utf-8")
        proc = subprocess.Popen(
            argv,
            stdout=f,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.running[name] = (proc, log)
        return log

    def alive(self, name: str) -> bool:
        return name in self.running and self.running[name][0].poll() is None

    def stop(self, name: str, timeout: float = 20) -> None:
        proc, _ = self.running.pop(name, (None, None))
        if proc is None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)

    def stop_all(self) -> None:
        for name in list(self.running)[::-1]:
            self.stop(name)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(what: str, fn, timeout: float, every: float = 1.0):
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception as e:  # noqa: BLE001 - polled again until the deadline
            last_err = e
        time.sleep(every)
    raise StepFailed(
        f"timed out after {timeout:.0f}s waiting for {what}"
        + (f" (last error {type(last_err).__name__}: {last_err})" if last_err else "")
    )


def mem_available_mb() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable"):
                return int(line.split()[1]) // 1024
    return 0


# ---------------------------------------------------------------------------- the run


class Rehearsal:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.subnet = Path(args.subnet).expanduser().resolve()
        self.subnet_py = str(Path(args.subnet_python).expanduser())
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
        self.out = Path(args.out).expanduser() / stamp
        self.logs = self.out / "logs"
        self.secret = self.out / "secret"  # throwaway keys and wallets; removed at the end
        for d in (
            self.logs,
            self.secret,
            self.out / "gw" / "miners",
            self.out / "ledger",
            self.out / "validators",
        ):
            d.mkdir(parents=True, exist_ok=True)
        self.secret.chmod(0o700)
        (self.out / "gw" / "miners").chmod(0o700)
        self.report = Report()
        self.procs = Procs(self.logs)
        self.ports = {
            k: free_port()
            for k in ("provider", "relay", "provision", "supabase", "ledger", "serve", "registry")
        }
        self.bpe = EPOCH_INTERVAL // 12
        self.feeder_stop = threading.Event()
        self.feeds: list[int] = []
        self.tao_usd = TAO_USD
        self.seen_order: dict[str, list[str]] = {}
        self.st = None
        self.netuid = -1
        self.uids: dict[str, int] = {}
        self.hotkeys: dict[str, str] = {}
        self.burn_uid = 0
        self.ledger_key: dict[str, str] = {}
        self.terms_record = self.secret / "inference-terms.json"

    # ------------------------------------------------------------------ plumbing

    def say(self, text: str) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        print(f"\n[{stamp}] {text}", flush=True)

    def block(self) -> int:
        return int(self.st.get_current_block())

    def epoch_of(self, block: int) -> int:
        return block // self.bpe

    def wait_block(self, target: int, timeout: float = 900) -> int:
        return wait_until(
            f"block {target}", lambda: self.block() >= target and self.block(), timeout, every=0.5
        )

    def base_env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "FUGAL_API_KEY",
                "OPENROUTER_API_KEY",
                "FUGU_API_KEY",
                "TAOSTATS_API_KEY",
                "VIRTUAL_ENV",
            )
        }
        env["PYTHONUNBUFFERED"] = "1"
        env["FUGAL_EPOCH_INTERVAL"] = str(EPOCH_INTERVAL)
        env["FUGAL_WALLET_PATH"] = str(self.secret / "wallets")
        return env

    def gw_env(self) -> dict[str, str]:
        gw = self.out / "gw"
        env = self.base_env()
        env["PYTHONPATH"] = os.pathsep.join([str(self.subnet), str(GW_ROOT)])
        env.update(
            {
                "FUGAL_GATEWAY_HOST": "127.0.0.1",
                "FUGAL_GATEWAY_PORT": str(self.ports["serve"]),
                "FUGAL_GATEWAY_JOURNAL": str(gw / "journal.sqlite"),
                "FUGAL_GATEWAY_CATALOG": str(gw / "catalog.json"),
                "FUGAL_GATEWAY_RATE_LIMIT": "0",
                "FUGAL_GATEWAY_RECONCILE_S": "1",
                "FUGAL_GATEWAY_RECONCILE_IN_SERVE": "0",
                "FUGAL_SUPABASE_URL": f"http://127.0.0.1:{self.ports['supabase']}",
                "FUGAL_SUPABASE_ANON_KEY": self._sb_keys()[0],
                "FUGAL_SUPABASE_SERVICE_KEY": self._sb_keys()[1],
                "FUGAL_FREE_DAILY_REQS": "1",
                "FUGAL_GATEWAY_MINERS": "1",
                "FUGAL_GATEWAY_MINERS_DIR": str(gw / "miners"),
                "FUGAL_GATEWAY_ATTESTATION": "mock",
                "FUGAL_GATEWAY_MINERS_ALLOW_PRIVATE": "1",
                "FUGAL_GATEWAY_CHAIN_NETWORK": ENDPOINT,
                "FUGAL_GATEWAY_NETUID": str(self.netuid),
                "FUGAL_GATEWAY_FINALIZER_CUTOFF_BLOCKS": "60",
                "FUGAL_GATEWAY_FINALIZER_S": "3",
                "FUGAL_GATEWAY_LEDGER_KEY_FILE": str(self.secret / "ledger.pem"),
                "FUGAL_GATEWAY_LEDGER_DIR": str(self.out / "ledger"),
                "FUGAL_GATEWAY_RELAY_UPSTREAMS": str(
                    self.subnet / "fugal_subnet" / "inference" / "relay" / "upstreams.json"
                ),
                "FUGAL_GATEWAY_PROBE_HEALTH_S": "5",
                "FUGAL_GATEWAY_PROBE_PROVING_S": "5",
                "FUGAL_GATEWAY_PROBE_CAPABILITY_S": "60",
                "FUGAL_GATEWAY_MINERS_SNAPSHOT_S": "3",
                "FUGAL_GATEWAY_MINERS_SNAPSHOT_MAX_AGE_S": "30",
                "FUGAL_GATEWAY_MINERS_FEEDBACK_S": "3",
                "FUGAL_GATEWAY_REGISTRY_TICK_S": "1",
                "FUGAL_GATEWAY_REGISTRY_PORT": str(self.ports["registry"]),
            }
        )
        return env

    @staticmethod
    def _sb_keys() -> tuple[str, str]:
        sys.path.insert(0, str(GW_ROOT))
        from tests.fakes.supabase import ANON_KEY, SERVICE_KEY

        return ANON_KEY, SERVICE_KEY

    def gw(self, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
        out = subprocess.run(
            [sys.executable, "-m", "fugal_gateway.cli", *argv],
            env=self.gw_env(),
            cwd=str(GW_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        with open(self.logs / "gateway-cli.log", "a") as f:
            f.write(f"$ fugal-gateway {' '.join(argv)}\n{out.stdout}{out.stderr}\n")
        if check and out.returncode != 0:
            raise StepFailed(
                f"fugal-gateway {argv[0]} exited {out.returncode}: "
                f"{(out.stderr or out.stdout).strip()[-400:]}"
            )
        return out

    def subnet_script(self, name: str, *argv: str, log: str) -> subprocess.CompletedProcess:
        env = self.base_env()
        env["PYTHONPATH"] = str(self.subnet)
        out = subprocess.run(
            [self.subnet_py, f"scripts/{name}.py", *argv],
            env=env,
            cwd=str(self.subnet),
            capture_output=True,
            text=True,
            timeout=120,
        )
        with open(self.logs / f"{log}.log", "a") as f:
            f.write(f"$ {name} {' '.join(argv[:1])} ...\n{out.stdout}{out.stderr}\n")
        return out

    def http(self):
        import httpx

        return httpx.Client(timeout=30)

    # ------------------------------------------------------------------ step 1: the chain

    def start_chain(self) -> None:
        sys.path.insert(0, str(self.subnet))
        from scripts import dress_rehearsal as dr
        from scripts import dress_rehearsal_inference as dri
        from scripts.setup_local_testnet import relax_chain_limits

        self.dr, self.dri = dr, dri
        os.environ["FUGAL_WALLET_PATH"] = str(self.secret / "wallets")
        os.environ["FUGAL_EPOCH_INTERVAL"] = str(EPOCH_INTERVAL)
        busy = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}} {{.Ports}}"], capture_output=True, text=True
        ).stdout
        if ":9944->" in busy:
            raise StepFailed(f"another container already holds port 9944: {busy.strip()}")
        dr.CHAIN_NAME = CHAIN_NAME
        self.say(f"step 1: local chain {dr.CHAIN_IMAGE_MECH1.split('@')[0]}")
        dr.start_chain(image=dr.CHAIN_IMAGE_MECH1)
        self.st = dr.wait_for_chain()
        rep, st = self.report, self.st
        spec = int(st.substrate.rpc_request("state_getRuntimeVersion", [])["result"]["specVersion"])
        rep.check("1 chain", "the node runs subtensor spec 493", spec == 493, f"spec {spec}")
        b0, t0 = self.block(), time.time()
        time.sleep(6)
        rate = (self.block() - b0) / (time.time() - t0)
        rep.measure("chain.blocks_per_second", round(rate, 3))

        self.netuid, wallets = dr.setup_subnet(st, list(COLDKEYS))
        self.wallets = wallets
        dri._sudo(st, "sudo_set_admin_freeze_window", {"window": 0})
        relax_chain_limits(st, self.netuid)
        dri._sudo(
            st, "sudo_set_commit_reveal_weights_enabled", {"netuid": self.netuid, "enabled": False}
        )
        n = self.netuid
        ok, err = dri._owner_call(st, "sudo_trim_to_max_allowed_uids", {"netuid": n, "max_n": 128})
        rep.check("1 chain", "owner trims to 128 UIDs", ok, err)
        ok, err = dri._owner_call(
            st, "sudo_set_mechanism_count", {"netuid": n, "mechanism_count": 2}
        )
        count = int(dri._q(st, "MechanismCountCurrent", [n]))
        rep.check(
            "1 chain", "owner sets mechanism count 2", ok and count == 2, err or f"count={count}"
        )
        if count != 2:
            raise StepFailed("the subnet does not run two mechanisms")
        self.set_split([65535 - MECH1_SPLIT, MECH1_SPLIT])
        for name in COLDKEYS:
            self.hotkeys[name] = wallets[name].hotkey.ss58_address
            self.uids[name] = dr.uid_of(st, n, wallets[name])
        owner_hotkey = str(dri._q(st, "SubnetOwnerHotkey", [n]))
        self.burn_uid = int(dri._q(st, "Uids", [n, owner_hotkey]))
        tempo = int(dri._q(st, "Tempo", [n]))
        activity_cutoff = int(dri._q(st, "ActivityCutoff", [n]))
        rep.measure(
            "chain.subnet",
            {
                "netuid": n,
                "uids": self.uids,
                "burn_uid": self.burn_uid,
                "tempo": tempo,
                "activity_cutoff": activity_cutoff,
                "blocks_per_epoch": self.bpe,
            },
        )
        rep.check(
            "1 chain",
            "every rehearsal hotkey holds a UID",
            all(u >= 0 for u in self.uids.values()),
            str(self.uids),
        )
        self.start_feeder()

    def set_split(self, split: list[int] | None) -> None:
        ok, err = self.dri._owner_call(
            self.st,
            "sudo_set_mechanism_emission_split",
            {"netuid": self.netuid, "maybe_split": split},
        )
        got = self.dri._q(self.st, "MechanismEmissionSplit", [self.netuid])
        got = None if got is None else [int(x) for x in got]
        self.report.check(
            "1 chain",
            f"owner sets the emission split to {split}",
            ok and got == split,
            err or f"MechanismEmissionSplit={got}",
        )

    def start_feeder(self) -> None:
        """Make a throwaway oracle account, have root (Alice, sudo) name it the TAO/USD
        oracle, and feed the price every FEED_EVERY_BLOCKS blocks from its own connection."""
        import bittensor as bt
        from bittensor_wallet import Keypair
        from scripts.setup_local_testnet import get_alice_keypair, submit_extrinsic

        st = self.st
        oracle = Keypair.create_from_mnemonic(Keypair.generate_mnemonic())
        call = st.substrate.compose_call(
            "Balances", "transfer_keep_alive", {"dest": oracle.ss58_address, "value": int(1000e9)}
        )
        submit_extrinsic(st, call, get_alice_keypair())
        inner = st.substrate.compose_call(
            "AdminUtils", "sudo_set_tao_usd_price_oracle", {"oracle": oracle.ss58_address}
        )
        ok = submit_extrinsic(
            st, st.substrate.compose_call("Sudo", "sudo", {"call": inner}), get_alice_keypair()
        )
        self.report.check(
            "1 chain",
            "root sets a TAO/USD oracle account (sudo)",
            ok and self.dri._q(st, "TaoUsdPriceOracle") == oracle.ss58_address,
        )

        def feed_loop() -> None:
            sub = bt.Subtensor(network=ENDPOINT)
            last = -(10**9)
            price = None
            while not self.feeder_stop.is_set():
                try:
                    now = int(sub.get_current_block())
                    if now - last >= FEED_EVERY_BLOCKS or price != self.tao_usd:
                        want = self.tao_usd
                        c = sub.substrate.compose_call(
                            "SubtensorModule", "feed_tao_usd_price", {"price": want}
                        )
                        if submit_extrinsic(sub, c, oracle):
                            last, price = now, want
                            self.feeds.append(now)
                except Exception:  # noqa: BLE001 - the next pass tries again
                    pass
                self.feeder_stop.wait(1.0)
            with contextlib.suppress(Exception):
                sub.close()

        self.feeder = threading.Thread(target=feed_loop, daemon=True)
        self.feeder.start()
        state = wait_until("a first TAO/USD feed", lambda: self.dri._q(st, "TaoUsdPrice"), 60)
        self.report.check(
            "1 chain",
            "the oracle's feed is on chain (TaoUsdPrice)",
            int(state["feed"]) == TAO_USD,
            str(state),
        )

    # ------------------------------------------------------------------ step 2: provider

    def start_provider(self) -> None:
        self.say("step 2: the stand-in provider (TLS, a certificate for the listed host)")
        ca_pem, cert, key = make_certificates(PROVIDER_HOST)
        (self.secret / "ca.pem").write_text(ca_pem)
        (self.secret / "provider-cert.pem").write_text(cert)
        key_path = self.secret / "provider-key.pem"
        key_path.write_text(key)
        key_path.chmod(0o600)
        self.ca_pem = ca_pem
        env = self.base_env()
        env["PYTHONPATH"] = str(GW_ROOT)
        self.procs.start(
            "provider",
            [
                sys.executable,
                "rehearsal/fake_provider.py",
                "--port",
                str(self.ports["provider"]),
                "--cert",
                str(self.secret / "provider-cert.pem"),
                "--key",
                str(key_path),
            ],
            env=env,
            cwd=GW_ROOT,
        )
        import httpx

        def up():
            with httpx.Client(verify=False, timeout=3) as c:  # noqa: S501 - our own stand-in
                return c.get(f"https://127.0.0.1:{self.ports['provider']}/_rehearsal/calls")

        wait_until("the stand-in provider", lambda: up().status_code == 200, 30)
        self.report.check(
            "2 provider",
            "the stand-in provider answers over TLS",
            True,
            f"port {self.ports['provider']}",
        )

    def provider_calls(self) -> dict:
        import httpx

        with httpx.Client(verify=False, timeout=5) as c:  # noqa: S501 - our own stand-in
            return c.get(f"https://127.0.0.1:{self.ports['provider']}/_rehearsal/calls").json()

    # ------------------------------------------------------------------ step 3: relay

    def start_relay(self, *, name: str = "relay", node_secret: str = "node.secret") -> dict:
        self.say(f"step 3: the subnet's relay ({name}), mock attestation, rehearsal resolution")
        resolve = self.secret / "rehearsal-resolve.json"
        resolve.write_text(
            json.dumps(
                {
                    "schema": "fugal.inference.relay-rehearsal/1",
                    "ca_pem": self.ca_pem,
                    "ports": {PROVIDER_HOST: self.ports["provider"]},
                }
            )
        )
        env = self.base_env()
        env["PYTHONPATH"] = str(self.subnet)
        self.procs.start(
            name,
            [
                self.subnet_py,
                "-m",
                "fugal_subnet.inference.relay",
                "--mock-attestation",
                "--rehearsal-resolve",
                str(resolve),
                "--bind",
                "127.0.0.1",
                "--port",
                str(self.ports["relay"]),
                "--provision-port",
                str(self.ports["provision"]),
            ],
            env=env,
            cwd=self.subnet,
        )
        import httpx

        def health():
            with httpx.Client(verify=False, timeout=3) as c:  # noqa: S501 - pinned later
                return c.get(f"https://127.0.0.1:{self.ports['relay']}/healthz").status_code

        wait_until("the relay", lambda: health() in (200, 503), 60)
        self.report.check(
            "3 relay", "the relay is up (not yet provisioned)", True, f"port {self.ports['relay']}"
        )
        return {}

    def relay_health(self) -> int:
        import httpx

        with httpx.Client(verify=False, timeout=3) as c:  # noqa: S501 - pinned later
            return c.get(f"https://127.0.0.1:{self.ports['relay']}/healthz").status_code

    def provision_relay(self, *, name: str = "relay", node_secret: str = "node.secret") -> dict:
        """The miner provisions the relay: the registry's terms are accepted first
        (``--registry ... --accept-terms``, recorded in ``--terms-record``), then the key is
        pushed. ``register`` reads that record; it no longer takes the terms itself."""
        self.say("step 5a: provisioning: accept the registry's terms, push the provider key")
        health = self.relay_health
        keys = self.secret / "openai.keys"
        keys.write_text("sk-rehearsal-not-a-real-key-0001\n")
        keys.chmod(0o600)
        worker = self.out / f"{name}-worker.json"
        out = self.subnet_script(
            "inference_provision",
            "--mock",
            "--registry",
            f"http://127.0.0.1:{self.ports['registry']}",
            "--accept-terms",
            TERMS_VERSION,
            "--terms-record",
            str(self.terms_record),
            "--provision-address",
            f"http://127.0.0.1:{self.ports['provision']}",
            "--relay",
            f"https://127.0.0.1:{self.ports['relay']}",
            "--hotkey-ss58",
            self.hotkeys["dr_m1"],
            "--node-secret-file",
            str(self.secret / node_secret),
            "--key-file",
            f"{PROVIDER}={keys}",
            "--out",
            str(worker),
            log="provision",
        )
        ok = out.returncode == 0 and worker.exists()
        recorded = {}
        with contextlib.suppress(Exception):
            recorded = json.loads(self.terms_record.read_text())
        self.report.check(
            "5 miner",
            "inference_provision.py records the accepted terms version before the push",
            out.returncode == 0 and TERMS_VERSION in json.dumps(recorded),
            {"terms_record_has_version": TERMS_VERSION in json.dumps(recorded)},
        )
        self.report.check(
            "5 miner",
            "inference_provision.py --mock --registry --accept-terms pushes the provider key",
            ok,
            (out.stdout.strip().splitlines() or [""])[-1][:160]
            if ok
            else (out.stderr or out.stdout)[-300:],
        )
        if not ok:
            raise StepFailed("the relay could not be provisioned")
        record = json.loads(worker.read_text())
        self.report.check(
            "5 miner",
            "the relay reports healthy after the push",
            health() == 200,
            f"attested {record.get('attested')}",
        )
        return record

    # ------------------------------------------------------------------ step 4: gateway

    def start_ledger_server(self) -> None:
        env = self.base_env()
        self.procs.start(
            "ledger-http",
            [
                sys.executable,
                "-m",
                "http.server",
                "--bind",
                "127.0.0.1",
                "--directory",
                str(self.out / "ledger"),
                str(self.ports["ledger"]),
            ],
            env=env,
            cwd=self.out,
        )

    def start_gateway(self) -> None:
        self.say("step 4: Supabase stand-in, ledger server, gateway control and serve")
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from fugal_gateway.finalizer.sign import ArtifactSigner

        key = self.secret / "ledger.pem"
        key.write_bytes(
            Ed25519PrivateKey.generate().private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        key.chmod(0o600)
        signer = ArtifactSigner.from_file(key)
        self.ledger_key = {"key_id": signer.key_id, "public_hex": signer.public_key.hex()}
        out = self.gw("miners", "ledger-key")
        self.report.check(
            "4 gateway",
            "miners ledger-key prints the key id and public key",
            signer.key_id in out.stdout and signer.public_key.hex() in out.stdout,
            f"key id {signer.key_id}",
        )
        write_catalog(self.out / "gw" / "catalog.json")
        (self.out / "terms.txt").write_text("Rehearsal miner terms. Test text only.\n")

        env = self.base_env()
        env["PYTHONPATH"] = str(GW_ROOT)
        self.procs.start(
            "supabase",
            [sys.executable, "rehearsal/supabase_server.py", "--port", str(self.ports["supabase"])],
            env=env,
            cwd=GW_ROOT,
        )
        self.start_ledger_server()
        wait_until(
            "the Supabase stand-in",
            lambda: (
                self.http()
                .get(f"http://127.0.0.1:{self.ports['supabase']}/_rehearsal/state")
                .status_code
                == 200
            ),
            30,
        )

        self.gw(
            "miners", "terms", "--version", TERMS_VERSION, "--file", str(self.out / "terms.txt")
        )
        out = self.gw("control", "--check")
        self.report.check(
            "4 gateway",
            "control --check passes (real chain reader, mock attestation)",
            "attestation: MOCK" in out.stdout,
            " | ".join(
                line.strip()
                for line in out.stdout.splitlines()
                if "chain" in line.lower() or "MOCK" in line
            )[:300],
        )
        self.start_control()
        out = subprocess.run(
            [sys.executable, "rehearsal/serve.py", "--check"],
            env=self.gw_env(),
            cwd=str(GW_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        with open(self.logs / "gateway-cli.log", "a") as f:
            f.write(f"$ serve --check\n{out.stdout}{out.stderr}\n")
        self.report.check(
            "4 gateway",
            "serve --check passes (fake router)",
            out.returncode == 0,
            (out.stderr or out.stdout).strip()[-300:],
        )
        self.start_serve()

    def start_control(self) -> None:
        self.procs.start(
            "control",
            [sys.executable, "-m", "fugal_gateway.cli", "control"],
            env=self.gw_env(),
            cwd=GW_ROOT,
        )
        wait_until(
            "the control process's registry API",
            lambda: (
                self.http().get(f"http://127.0.0.1:{self.ports['registry']}/health").status_code
                == 200
            ),
            60,
        )

    def start_serve(self) -> None:
        self.procs.start(
            "serve", [sys.executable, "rehearsal/serve.py"], env=self.gw_env(), cwd=GW_ROOT
        )
        wait_until(
            "the serving process",
            lambda: (
                self.http().get(f"http://127.0.0.1:{self.ports['serve']}/health").status_code == 200
            ),
            60,
        )

    def control_health(self) -> dict:
        return self.http().get(f"http://127.0.0.1:{self.ports['registry']}/health").json()

    def serve_health(self) -> dict:
        return self.http().get(f"http://127.0.0.1:{self.ports['serve']}/health").json()

    # ------------------------------------------------------------------ step 5: miner

    def miner_joins(self) -> str:
        self.say("step 5: the miner: invite, provision, register the worker, declare the offer")
        hotkey = self.hotkeys["dr_m1"]
        out = self.gw("miners", "invite", hotkey)
        self.report.check("5 miner", "miners invite", "invited" in out.stdout, out.stdout.strip())
        self.provision_relay()
        registry = f"http://127.0.0.1:{self.ports['registry']}"
        wallet = [
            "--wallet",
            "dr_m1",
            "--hotkey",
            "default",
            "--wallet-path",
            str(self.secret / "wallets"),
        ]
        out = self.subnet_script(
            "inference_miner",
            "register",
            "--registry",
            registry,
            "--insecure-registry",
            "--worker-file",
            str(self.out / "relay-worker.json"),
            "--terms-record",
            str(self.terms_record),
            "--node-secret-file",
            str(self.secret / "node.secret"),
            *wallet,
            log="miner",
        )
        self.report.check(
            "5 miner",
            "inference_miner.py register -> HTTP 200",
            out.returncode == 0 and "register: HTTP 200" in out.stdout,
            (out.stdout + out.stderr).strip().splitlines()[-1:] if out.returncode else "registered",
        )
        if out.returncode != 0:
            raise StepFailed("the worker registration was refused")
        out = self.subnet_script(
            "inference_miner",
            "offer",
            "--registry",
            registry,
            "--provider",
            PROVIDER,
            "--model",
            MODEL,
            "--discount-bp",
            str(DISCOUNT_BP),
            *wallet,
            log="miner",
        )
        self.report.check(
            "5 miner",
            "inference_miner.py offer -> HTTP 200",
            out.returncode == 0 and "offer: HTTP 200" in out.stdout,
            (out.stdout + out.stderr).strip()[-200:]
            if out.returncode
            else f"{PROVIDER} {MODEL} at {DISCOUNT_BP} bp off",
        )
        if out.returncode != 0:
            raise StepFailed("the offer was refused")

        def active():
            status = self.miner_status(signed=True)
            workers = status.get("workers") or []
            offers = status.get("offers") or []
            if (
                workers
                and workers[0].get("state") == "active"
                and offers
                and offers[0].get("eligible")
            ):
                return status
            return None

        started = time.time()
        status = wait_until("the worker to pass attestation and its checks", active, 240, 2)
        worker_id = status["workers"][0]["worker_id"]
        public = self.miner_status(signed=False)
        self.report.check(
            "5 miner",
            "the status route: unsigned is the public view (counts only), signed is detailed",
            public.get("view") == "public"
            and not isinstance(public.get("workers"), list)
            and status.get("view") == "detailed"
            and (status.get("terms") or {}).get("accepted_version") == TERMS_VERSION,
            {
                "public": public,
                "signed_view": status.get("view"),
                "terms": status.get("terms"),
            },
        )
        self.report.check(
            "5 miner",
            "the worker is attested and active, the offer eligible",
            True,
            f"worker {worker_id} active after {time.time() - started:.0f}s; "
            f"attestation {status['workers'][0].get('attestation', {})}",
        )
        health = wait_until(
            "serve to offer the miner's route",
            lambda: (h := self.serve_health()).get("miners", {}).get("routes") and h,
            60,
        )
        self.report.check(
            "5 miner",
            "serve reads the snapshot and offers the route",
            health["miners"].get("snapshot") == "ok" and health["miners"].get("routes") == 1,
            str(health["miners"]),
        )
        return worker_id

    def miner_status(self, *, signed: bool) -> dict:
        """GET /registry/v1/miners/{hotkey}: unsigned (the public view) or signed by the
        miner's hotkey (the detailed view), as ``scripts/inference_miner.py status`` signs."""
        from scripts.inference_miner import status_headers

        hotkey = self.hotkeys["dr_m1"]
        headers = status_headers(hotkey, self.wallets["dr_m1"].hotkey) if signed else {}
        url = f"http://127.0.0.1:{self.ports['registry']}/registry/v1/miners/{hotkey}"
        return self.http().get(url, headers=headers).json()

    # ------------------------------------------------------------------ step 6: buyer

    def set_buyer(self, credit_micro: int = 5_000_000) -> None:
        r = self.http().post(
            f"http://127.0.0.1:{self.ports['supabase']}/_rehearsal/user",
            json={
                "token": BUYER_TOKEN,
                "user_id": BUYER_USER,
                "credit_micro": credit_micro,
                "requests_today": 1000,
            },
        )
        r.raise_for_status()

    def supabase_state(self) -> dict:
        return self.http().get(f"http://127.0.0.1:{self.ports['supabase']}/_rehearsal/state").json()

    def buy(self, *, stream: bool = True) -> tuple[int, dict, str]:
        """One paid-tier named-model request. (status, the response's fugal meta, text)."""
        body = {
            "model": MODEL,
            "stream": stream,
            "messages": [{"role": "user", "content": "Say hello for the rehearsal."}],
        }
        headers = {"authorization": f"Bearer {BUYER_TOKEN}"}
        import httpx

        with httpx.Client(timeout=120) as c:
            r = c.post(
                f"http://127.0.0.1:{self.ports['serve']}/v1/chat/completions",
                json=body,
                headers=headers,
            )
        meta: dict = {}
        text = ""
        if r.status_code == 200 and stream:
            for line in r.text.splitlines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                obj = json.loads(line[6:])
                if obj.get("error"):
                    meta["stream_error"] = obj["error"]
                if isinstance(obj.get("fugal"), dict):
                    meta.update(obj["fugal"])
                if str(obj.get("id", "")).startswith("chatcmpl-"):
                    meta.setdefault("request_id", obj["id"].removeprefix("chatcmpl-"))
                for ch in obj.get("choices") or []:
                    text += (ch.get("delta") or {}).get("content") or ""
        elif r.status_code == 200:
            obj = r.json()
            meta = obj.get("fugal") or {}
            text = obj["choices"][0]["message"]["content"]
        else:
            meta = {"error": r.text[:300]}
        if r.headers.get("x-request-id"):
            meta.setdefault("request_id", r.headers["x-request-id"])
        rid = meta.get("request_id")
        row = self.journal_row(rid) if rid else None
        if row is not None and "supplier" not in meta:
            # The journal is the record of who served it.
            meta["supplier"] = row.get("supplier_class")
        return r.status_code, meta, text

    def journal_row(self, request_id: str) -> dict | None:
        path = self.out / "gw" / "journal.sqlite"
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            row = None
            for rid in (request_id, "req_" + request_id, request_id.removeprefix("req_")):
                row = con.execute("SELECT * FROM requests WHERE request_id = ?", (rid,)).fetchone()
                if row:
                    break
            return dict(row) if row else None
        finally:
            con.close()

    def buyer_request(self) -> dict:
        self.say("step 6: a paid-tier buyer asks for the named model")
        self.set_buyer()
        before = self.provider_calls()["calls"]
        status, meta, text = self.buy(stream=True)
        rid = meta.get("request_id", "")
        self.report.check(
            "6 buyer",
            "the streamed answer is served by the miner (HTTP 200)",
            status == 200 and meta.get("supplier") == "miner",
            {
                "status": status,
                "supplier": meta.get("supplier"),
                "request_id": rid,
                "text": text[:60],
                "error": meta.get("error"),
            },
        )
        if status != 200 or not rid:
            raise StepFailed("the buyer's request was not served")
        calls = self.provider_calls()
        hdrs = calls["last_headers"]
        self.report.check(
            "6 buyer",
            "the relay reached the stand-in with the miner's key and no x-fugal-* header",
            calls["calls"] == before + 1
            and hdrs.get("authorization", "").startswith("Bearer sk-rehearsal")
            and not any(k.startswith("x-fugal-") for k in hdrs)
            and hdrs.get("host") == PROVIDER_HOST,
            {
                "calls": calls["calls"] - before,
                "host": hdrs.get("host"),
                "model": calls["last_model"],
            },
        )
        row = wait_until(
            "the journal row to settle",
            lambda: (r := self.journal_row(rid)) and r["state"] == "settled" and r,
            60,
        )
        self.report.check(
            "6 buyer",
            "the journal row is SETTLED with the miner's earning",
            row["state"] == "settled"
            and row["miner_hotkey"] == self.hotkeys["dr_m1"]
            and int(row["miner_earn_pico"] or 0) > 0
            and row["supplier_class"] == "miner"
            and row["pay_tier"] == "paid"
            and row["collected_micro"] == row["bill_micro"],
            {
                k: row[k]
                for k in (
                    "state",
                    "miner_hotkey",
                    "worker_id",
                    "miner_earn_pico",
                    "cost_pico",
                    "bill_pico",
                    "bill_micro",
                    "collected_micro",
                    "pay_tier",
                    "route_id",
                )
            },
        )
        state = self.supabase_state()
        refs = list(state["settlements"])
        ref = f"gw:{row['request_id']}"
        self.report.check(
            "6 buyer",
            "the Supabase stand-in holds exactly one spend, ref gw:<id>",
            refs == [ref],
            {"refs": refs, "settlement": state["settlements"].get(ref)},
        )
        return row

    # ------------------------------------------------------------------ step 7: ledger

    def ledger_files(self, epoch_id: str) -> dict[str, bytes]:
        from fugal_gateway.finalizer.artifact import UPLOAD_ORDER

        root = self.out / "ledger" / "inference" / "v1" / epoch_id
        return {n: (root / n).read_bytes() for n in UPLOAD_ORDER if (root / n).exists()}

    def wait_ledger(self, epoch_index: int, timeout: float = 400) -> dict[str, bytes]:
        from fugal_gateway.finalizer.artifact import FINALIZED, UPLOAD_ORDER

        epoch_id = self.epoch_id(epoch_index)
        root = self.out / "ledger" / "inference" / "v1" / epoch_id
        # Watch the directory every millisecond and keep the order in which each final
        # file name first appears: the evidence that _FINALIZED comes last (file times
        # are too coarse; the five files land within a few milliseconds).
        order: list[str] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                present = set(os.listdir(root))
            except FileNotFoundError:
                present = set()
            for name in UPLOAD_ORDER:
                if name in present and name not in order:
                    order.append(name)
            if FINALIZED in present:
                break
            time.sleep(0.001)
        else:
            raise StepFailed(f"timed out after {timeout:.0f}s waiting for the ledger of {epoch_id}")
        self.seen_order[epoch_id] = order
        return self.ledger_files(epoch_id)

    def epoch_id(self, epoch_index: int) -> str:
        from fugal_subnet.benchmarks import slicer

        return slicer.epoch_id_for_block(epoch_index)

    def check_ledger(self, epoch_index: int, row: dict | None) -> dict:
        from fugal_gateway.contracts.money import pico_to_nano_earning
        from fugal_gateway.finalizer import check_artifact, verify_b64
        from fugal_gateway.finalizer.artifact import (
            AGGREGATED,
            FINALIZED,
            MANIFEST,
            SIGNATURE,
            UPLOAD_ORDER,
        )

        self.say(
            f"step 7: the finalizer publishes the signed ledger of {self.epoch_id(epoch_index)}"
        )
        files = self.wait_ledger(epoch_index)
        epoch_id = self.epoch_id(epoch_index)
        rep = self.report
        rep.check(
            "7 ledger",
            "all five files are published",
            set(files) == set(UPLOAD_ORDER),
            sorted(files),
        )
        root = self.out / "ledger" / "inference" / "v1" / epoch_id
        mtimes = {n: (root / n).stat().st_mtime_ns for n in files}
        order = self.seen_order.get(epoch_id, [])
        rep.check(
            "7 ledger",
            "_FINALIZED appears last (directory watched every 1 ms)",
            len(order) == len(UPLOAD_ORDER)
            and order[-1] == FINALIZED
            and all(mtimes[FINALIZED] >= v for v in mtimes.values()),
            {
                "first-seen order": order,
                "mtime offsets ns": {n: mtimes[n] - min(mtimes.values()) for n in order},
            },
        )
        public = bytes.fromhex(self.ledger_key["public_hex"])
        summary = check_artifact(
            files, public_key=public, netuid=self.netuid, epoch_index=epoch_index
        )
        rep.check(
            "7 ledger",
            "the manifest signature verifies with the gateway's public key",
            verify_b64(public, files[MANIFEST], files[SIGNATURE])
            and not verify_b64(public, files[MANIFEST] + b" ", files[SIGNATURE]),
            f"key_id {json.loads(files[MANIFEST]).get('key_id')}",
        )
        rows = [json.loads(line) for line in files[AGGREGATED].splitlines() if line.strip()]
        if row is not None:
            want = pico_to_nano_earning(int(row["miner_earn_pico"]))
            mine = [r for r in rows if r["miner_hotkey"] == self.hotkeys["dr_m1"]]
            rep.check(
                "7 ledger",
                "the miner's row holds the journal earning in nanodollars",
                len(mine) == 1
                and mine[0]["earnings_ndollars"] == want
                and mine[0]["product"] == MODEL
                and mine[0]["provider"] == PROVIDER,
                {"row": mine[0] if mine else None, "journal_ndollars": want},
            )
        rep.measure(f"ledger.{epoch_id}.summary", summary)
        return {"files": files, "summary": summary, "rows": rows}

    # ------------------------------------------------------------------ step 8: validators

    def pinned_key_text(self) -> str:
        return f"{self.ledger_key['key_id']}={self.ledger_key['public_hex']}"

    def validator_env(self, name: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        dr = self.dr
        dr.RESULTS = str(self.out / "validators")
        dr.EPOCH_INTERVAL_S = str(EPOCH_INTERVAL)
        if not (self.out / "validators" / "pool.json").exists():
            dr.write_pool(str(self.out / "validators" / "pool.json"))
        state = self.out / "validators" / name / "state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        env = dr.validator_env(
            str(state),
            {
                "FUGAL_INFERENCE_SCORER": "ledger",
                "FUGAL_INFERENCE_LEDGER_URL": f"http://127.0.0.1:{self.ports['ledger']}",
                "FUGAL_INFERENCE_LEDGER_KEYS": self.pinned_key_text(),
                **(extra or {}),
            },
        )
        for k in ("FUGAL_API_KEY", "OPENROUTER_API_KEY", "VIRTUAL_ENV"):
            env.pop(k, None)
        env["PYTHONPATH"] = str(self.subnet)
        return env

    def run_validators(
        self, tag: str, coldkeys=VALIDATORS, extra=None, timeout: float = 400
    ) -> dict[str, dict]:
        """Both validators, `--once`, at the same time; each one's last mechanism-1 line."""
        results: dict[str, dict] = {}

        def one(coldkey: str) -> None:
            name = f"{coldkey}-{tag}"
            env = self.validator_env(coldkey, extra)
            log_dir = Path(env["FUGAL_EPOCH_LOG_DIR"])
            before = len(read_jsonl(log_dir / "inference.jsonl"))
            with open(self.logs / f"validator-{name}.log", "a") as log:
                try:
                    subprocess.run(
                        [
                            self.subnet_py,
                            "neurons/validator.py",
                            "--network",
                            ENDPOINT,
                            "--netuid",
                            str(self.netuid),
                            "--coldkey",
                            coldkey,
                            "--hotkey",
                            "default",
                            "--once",
                            "--mock",
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        env=env,
                        cwd=str(self.subnet),
                        timeout=timeout,
                        stdin=subprocess.DEVNULL,
                    )
                except subprocess.TimeoutExpired:
                    results[coldkey] = {"status": "timeout"}
                    return
            lines = read_jsonl(log_dir / "inference.jsonl")
            results[coldkey] = lines[-1] if len(lines) > before else {"status": "no line"}

        threads = [threading.Thread(target=one, args=(c,)) for c in coldkeys]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    def weights_row(self, coldkey: str) -> list[tuple[int, int]]:
        return self.dri._weights_row(self.st, self.netuid, 1, self.uids[coldkey])

    def last_update(self, coldkey: str) -> int:
        return self.dri._last_update(self.st, self.netuid, 1, self.uids[coldkey])

    def offline_score(self, files: dict[str, bytes], ledger_epoch: int) -> dict:
        """What the subnet's ledger scorer computes from the same artifact and this process's
        own chain reads (fugal_subnet.inference.ledger_scorer.score_files)."""
        from fugal_subnet.benchmarks import slicer
        from fugal_subnet.inference import artifact, ledger_scorer

        f = artifact.Files(
            manifest=files["manifest.json"],
            signature=files["manifest.sig"],
            summary=files["epoch_summary.json"],
            aggregated=files["aggregated.jsonl"],
            finalized=files["_FINALIZED"],
        )
        keys = artifact.parse_keys(f"{self.ledger_key['key_id']}={self.ledger_key['public_hex']}")
        ledger = artifact.verify(
            f,
            keys=keys,
            netuid=self.netuid,
            epoch_index=ledger_epoch,
            epoch_id_of=slicer.epoch_id_for_block,
        )
        reads = ledger_scorer.read_chain(
            self.st,
            ledger,
            netuid=self.netuid,
            current_block=self.block(),
            blocks_per_epoch=self.bpe,
        )
        uids, weights, report = ledger_scorer.score(ledger, reads, self.burn_uid)
        return {"uids": uids, "weights": weights, "report": report, "pool": reads.pool}

    def validators_score(self, ledger_epoch: int, files: dict[str, bytes]) -> dict:
        self.say(f"step 8: two validators score the ledger of {self.epoch_id(ledger_epoch)}")
        rep = self.report
        boundary = (ledger_epoch + 1) * self.bpe
        now = self.block()
        if now >= boundary + self.bpe // 2 - 10:
            rep.not_run(
                "8 validators",
                "validators score the ledger",
                f"block {now} is too late in epoch {ledger_epoch + 1} (boundary "
                f"{boundary}) for a --once validator to reach mechanism 1 before the "
                "cutoff",
            )
            raise StepFailed("the validator window was missed")
        offline = self.offline_score(files, ledger_epoch)
        rep.measure(
            "scorer.offline",
            {"uids": offline["uids"], "weights": offline["weights"], "report": offline["report"]},
        )
        results = self.run_validators("happy")
        rep.measure("validators.inference_lines", results)
        ok = all(r.get("status") == "set" for r in results.values())
        rep.check(
            "8 validators",
            "both validators submitted mechanism-1 weights (status set)",
            ok,
            {c: (r.get("status"), r.get("detail")) for c, r in results.items()},
        )
        rows = {c: self.weights_row(c) for c in VALIDATORS}
        rep.measure("chain.weights_mech1", {c: rows[c] for c in VALIDATORS})
        submitted = {
            c: (list(r.get("uids") or []), list(r.get("weights") or [])) for c, r in results.items()
        }
        rep.check(
            "8 validators",
            "both submitted the scorer's integer vector, as computed "
            "offline from the same artifact",
            all(s == (list(offline["uids"]), list(offline["weights"])) for s in submitted.values()),
            {"submitted": submitted, "offline": (offline["uids"], offline["weights"])},
        )
        props = {c: proportions(rows[c]) for c in VALIDATORS}
        offline_props = proportions(list(zip(offline["uids"], offline["weights"], strict=True)))
        rep.check(
            "8 validators",
            "the two on-chain rows (index netuid+4096) are equal and match the offline proportions",
            rows[VALIDATORS[0]] == rows[VALIDATORS[1]]
            and bool(rows[VALIDATORS[0]])
            and all(close(props[c], offline_props) for c in VALIDATORS),
            {"rows": rows, "offline_proportions": offline_props},
        )
        miner = self.uids["dr_m1"]
        rep.check(
            "8 validators",
            "the vector pays the miner's UID and burns the rest",
            miner in offline["uids"] and self.burn_uid in offline["uids"],
            dict(zip(offline["uids"], offline["weights"], strict=True)),
        )
        return {"offline": offline, "results": results, "rows": rows}

    # ------------------------------------------------------------------ step 9: emission

    def emission(self, weights: dict[int, int]) -> dict:
        self.say("step 9: the next chain epoch pays mechanism 1 by those weights")
        st, n, rep = self.st, self.netuid, self.report
        landed = max(self.last_update(c) for c in VALIDATORS)
        e_block = self.dri._wait_chain_epoch(st, n, landed, timeout=120)
        if e_block is None:
            rep.check("9 emission", "a chain epoch runs after the weights landed", False)
            return {}
        m1 = self.dri._miner_emission(st, e_block, n + STRIDE) or []
        inc1 = self.dri._ints(self.dri._q(st, "Incentive", [n + STRIDE], block=e_block))
        miner = self.uids["dr_m1"]
        paid = {u: x for u, x in enumerate(m1) if x}
        rep.check(
            "9 emission",
            "the miner's UID is credited mechanism-1 emission and the burn UID gets the rest",
            m1
            and m1[miner] > 0
            and m1[self.burn_uid] > 0
            and m1[miner] + m1[self.burn_uid] == sum(m1),
            {
                "epoch_block": e_block,
                "paid": paid,
                "incentive": {u: x for u, x in enumerate(inc1) if x},
            },
        )
        share = m1[miner] / sum(m1) if m1 and sum(m1) else 0
        want = weights.get(miner, 0) / 65535
        rep.check(
            "9 emission",
            "the miner's share of mechanism-1 emission matches its weight",
            abs(share - want) <= max(0.01 * want, 2 / 65535),
            f"paid share {share:.6f}, weight share {want:.6f}",
        )
        return {"epoch_block": e_block, "m1": m1}

    # ------------------------------------------------------------------ the happy path

    def happy(self) -> dict:
        self.start_chain()
        self.start_provider()
        self.start_relay()
        self.start_gateway()
        self.worker_id = self.miner_joins()
        for attempt in range(3):
            row, published = self.check_ledger_for(self.buyer_request())
            ledger_epoch = int(row["epoch_index"])
            if self.block() < (ledger_epoch + 1) * self.bpe + self.bpe // 2 - 30:
                break
            self.say(
                f"the ledger of epoch {ledger_epoch} came too late in the next epoch for a "
                f"--once validator; another request (attempt {attempt + 2})"
            )
        else:
            raise StepFailed("three ledgers in a row were published too late to score")
        scored = self.validators_score(ledger_epoch, published["files"])
        weights = dict(zip(scored["offline"]["uids"], scored["offline"]["weights"], strict=True))
        paid = self.emission(weights)
        return {
            "row": row,
            "ledger_epoch": ledger_epoch,
            "published": published,
            "scored": scored,
            "paid": paid,
        }

    def check_ledger_for(self, row: dict) -> dict:
        rid = row["request_id"]
        row = wait_until(
            "the request to be assigned an epoch",
            lambda: (r := self.journal_row(rid)) and r["epoch_index"] is not None and r,
            400,
            2,
        )
        row = dict(row)
        published = self.check_ledger(int(row["epoch_index"]), row)
        return row, published

    # ------------------------------------------------------------------ measurements

    def measure(self, happy: dict) -> None:
        self.say("measurements")
        try:
            self.measure_pool_inputs(happy)
        except Exception as e:  # noqa: BLE001
            self.report.check(
                "measure",
                "pool inputs: gateway reader vs validator read",
                False,
                f"{type(e).__name__}: {e}",
            )
        try:
            pinned = int(happy["published"]["summary"]["pinned_block"])
            landed = max(self.last_update(c) for c in VALIDATORS)
            self.measure_pool_vs_paid(pinned, label="split set", after=landed)
        except Exception as e:  # noqa: BLE001
            self.report.check(
                "measure", "pool check (split set)", False, f"{type(e).__name__}: {e}"
            )
        try:
            self.measure_storage(happy)
        except Exception as e:  # noqa: BLE001
            self.report.check("measure", "storage decodes", False, f"{type(e).__name__}: {e}")
        try:
            self.measure_epoch_identity(happy)
        except Exception as e:  # noqa: BLE001
            self.report.check("measure", "epoch identity", False, f"{type(e).__name__}: {e}")

    def measure_pool_inputs(self, happy: dict) -> None:
        from fugal_subnet.inference import pool

        from fugal_gateway.chain.substrate import SubstrateChainReader

        reader = SubstrateChainReader(self.st.substrate, blocks_per_epoch=self.bpe)
        blocks = [int(happy["published"]["summary"]["pinned_block"]), self.block() - 2]
        for b in blocks:
            gw = reader.pool_inputs(self.netuid, 1, b)
            val = pool.read_inputs(self.st, self.netuid, b, mechid=1, blocks_per_epoch=self.bpe)
            fields = {name: (getattr(gw, name), getattr(val, name)) for name in pool.INPUT_FIELDS}
            fields["sources"] = (dict(gw.sources), val.price.sources())
            same = all(a == b2 for a, b2 in fields.values())
            self.report.check(
                "measure",
                f"pool inputs at block {b}: the gateway's "
                "SubstrateChainReader equals the validator's read, every field",
                same,
                {
                    k: v[0] if v[0] == v[1] else {"gateway": v[0], "validator": v[1]}
                    for k, v in fields.items()
                },
            )

    def measure_pool_vs_paid(self, pinned: int, *, label: str, after: int) -> dict:
        """The scorer's pool at `pinned` (what a ledger pinned there states) against what
        the chain paid mechanism 1's incentive holders over its next chain epochs (tempos)
        from `after` on, per block. `after` must be a block where mechanism-1 weights are
        on chain: with none, the chain pays mechanism 1's share to nobody."""
        from fugal_subnet.inference import pool

        st, n = self.st, self.netuid
        inputs = pool.read_inputs(st, n, pinned, mechid=1, blocks_per_epoch=self.bpe)
        pool_rao = pool.pool_alpha_rao(inputs)
        epochs = chain_epochs(self, after=after, count=3)
        from rehearsal.phases import activity_cutoff

        cut = activity_cutoff(self)
        last = {c: self.last_update(c) for c in VALIDATORS}
        rows = []
        for prev, block in epochs:
            m1 = self.dri._miner_emission(st, block, n + STRIDE) or []
            span = block - prev
            # What the pool formula gives for exactly these blocks, from each block's own
            # alpha emission (the pool uses the pinned block's rate for a whole epoch).
            exact = 0
            for b in range(prev + 1, block + 1):
                per_block = int(self.dri._q(st, "SubnetAlphaOutEmission", [n], block=b))
                exact += (
                    per_block
                    * inputs.miner_share_ppb
                    // pool.PPB
                    * inputs.mech_split_u16
                    // pool.U16_MAX
                )
            rate_pool = pool_rao / self.bpe * span
            rows.append(
                {
                    "chain_epoch_block": block,
                    "blocks": span,
                    "paid_mech1_rao": sum(m1),
                    "pool_rate_x_blocks_rao": int(rate_pool),
                    "formula_over_those_blocks_rao": exact,
                    "paid_over_pool_rate": round(sum(m1) / rate_pool, 6) if rate_pool else None,
                    "paid_over_formula": round(sum(m1) / exact, 6) if exact else None,
                    "a_validator_within_activity_cutoff": any(
                        last[c] + cut["cutoff_blocks"] >= block for c in VALIDATORS
                    ),
                }
            )
        result = {
            "label": label,
            "pinned_block": pinned,
            "pool_alpha_rao": pool_rao,
            "window_from_block": after,
            "inputs": {k: getattr(inputs, k) for k in pool.INPUT_FIELDS},
            "activity_cutoff": cut,
            "last_update_mech1": last,
            "chain_epochs": rows,
        }
        self.report.measure(f"pool_check.{label}", result)
        ratios = [r["paid_over_pool_rate"] for r in rows if r["paid_over_pool_rate"]]
        self.report.check(
            "measure",
            f"pool check ({label}): chain-paid mechanism-1 alpha per "
            "block within 1% of the scorer's pool_alpha_rao per block",
            bool(ratios) and all(abs(x - 1) <= 0.01 for x in ratios),
            f"paid/pool per block: {ratios}",
        )
        return result

    def measure_storage(self, happy: dict) -> None:
        from fugal_gateway.chain.substrate import SubstrateChainReader

        st, n = self.st, self.netuid
        reader = SubstrateChainReader(st.substrate, blocks_per_epoch=self.bpe)
        b = self.block() - 2
        out: dict[str, Any] = {}

        def probe(name, fn):
            try:
                v = fn()
                out[name] = {"ok": True, "value": v}
            except Exception as e:  # noqa: BLE001
                out[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

        q = self.dri._q
        probe("TaoUsdPrice", lambda: q(st, "TaoUsdPrice", block=b))
        probe("SubnetEmissionWeights", lambda: q(st, "SubnetEmissionWeights", [n], block=b))
        probe("MechanismCountCurrent", lambda: q(st, "MechanismCountCurrent", [n], block=b))
        probe("MechanismEmissionSplit", lambda: q(st, "MechanismEmissionSplit", [n], block=b))
        probe("SubnetAlphaOutEmission", lambda: q(st, "SubnetAlphaOutEmission", [n], block=b))
        probe("SubnetMovingPrice", lambda: q(st, "SubnetMovingPrice", [n], block=b))
        probe(
            "SwapRuntimeApi.current_alpha_price",
            lambda: st.substrate.runtime_call(
                "SwapRuntimeApi",
                "current_alpha_price",
                [n],
                block_hash=st.substrate.get_block_hash(b),
            ),
        )
        probe("gateway.uid_of", lambda: reader.uid_of(n, self.hotkeys["dr_m1"], b))
        coldkey = self.wallets["dr_val1"].coldkeypub.ss58_address
        probe("gateway.stake_alpha_rao", lambda: reader.stake_alpha_rao(n, coldkey, b))
        probe("gateway.locked_alpha_rao", lambda: reader.locked_alpha_rao(n, coldkey, b))
        probe(
            "gateway.gamma_spent",
            lambda: reader.gamma_spent(n, self.hotkeys["dr_m1"], self.hotkeys["dr_val1"], b),
        )
        probe("gateway.finalized_head", lambda: list(vars(reader.finalized_head()).values()))
        probe("LastUpdate[netuid+4096]", lambda: q(st, "LastUpdate", [n + STRIDE], block=b))
        probe("Weights[netuid+4096]", lambda: self.weights_row("dr_val1"))
        probe("Incentive[netuid+4096]", lambda: q(st, "Incentive", [n + STRIDE], block=b))
        self.report.measure("storage.decodes", out)
        bad = sorted(k for k, v in out.items() if not v["ok"])
        self.report.check(
            "measure",
            "every storage item and runtime call decodes on v493",
            not bad,
            f"failed: {bad}" if bad else f"{len(out)} items",
        )
        stake = out.get("gateway.stake_alpha_rao", {}).get("value")
        self.report.check(
            "measure",
            "the gateway's stake read sees the validator's stake",
            isinstance(stake, int) and stake > 0,
            f"stake_alpha_rao={stake}",
        )

    def measure_epoch_identity(self, happy: dict) -> None:
        from fugal_gateway.finalizer.clock import SubnetEpochClock

        clock = SubnetEpochClock()
        ledger_epoch = happy["ledger_epoch"]
        summary = happy["published"]["summary"]
        lines = []
        for c in VALIDATORS:
            text = (self.logs / f"validator-{c}-happy.log").read_text(errors="replace")
            lines += [ln for ln in text.splitlines() if "=== Epoch" in ln]
        val_epoch = ledger_epoch + 1
        want_id, want_boundary = clock.epoch_id(val_epoch), clock.boundary_block(val_epoch)
        agree = bool(lines) and all(
            f"Epoch {want_id} (boundary block {want_boundary}," in ln for ln in lines
        )
        self.report.check(
            "measure",
            "epoch identity: the gateway's clock and both validators "
            "agree on the epoch id and boundary block, and the ledger is pinned at exactly "
            "the first block of the next epoch",
            agree
            and clock.epoch_index_for_block(want_boundary) == val_epoch
            and clock.epoch_id(ledger_epoch) == summary["epoch_id"]
            and int(summary["pinned_block"]) == clock.boundary_block(val_epoch),
            {
                "gateway": {
                    "validator_epoch": want_id,
                    "boundary": want_boundary,
                    "ledger_epoch_id": clock.epoch_id(ledger_epoch),
                    "ledger_pinned_block": int(summary["pinned_block"]),
                },
                "validator_log": [ln.split("===")[1].strip() for ln in lines],
            },
        )

    # ------------------------------------------------------------------ cleanup

    def cleanup(self) -> None:
        self.feeder_stop.set()
        self.procs.stop_all()
        with contextlib.suppress(Exception):
            if self.st is not None:
                self.st.close()
        if not self.args.keep_chain:
            subprocess.run(["docker", "rm", "-f", CHAIN_NAME], capture_output=True, text=True)
        # Throwaway keys, wallets and the miner state (node secrets) go; logs, the
        # published ledger, the public worker record and the report stay.
        shutil.rmtree(self.secret, ignore_errors=True)
        shutil.rmtree(self.out / "gw" / "miners", ignore_errors=True)


# ---------------------------------------------------------------------------- helpers


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def proportions(row) -> dict[int, float]:
    total = sum(w for _, w in row)
    return {int(u): w / total for u, w in row} if total else {}


def close(a: dict[int, float], b: dict[int, float], tol: float = 2 / 65535) -> bool:
    return set(a) == set(b) and all(abs(a[k] - b[k]) <= tol for k in a)


def chain_epochs(r: Rehearsal, *, after: int, count: int) -> list[tuple[int, int]]:
    """(previous chain epoch block, chain epoch block) of the subnet's next `count` chain
    epochs whose previous one is at or after `after`."""
    n = r.netuid
    out: list[tuple[int, int]] = []
    prev = None
    b = after
    head = r.block()
    while len(out) < count:
        while b > head - 1:
            time.sleep(1)
            head = r.block()
        last = int(r.dri._q(r.st, "LastEpochBlock", [n], block=b))
        if last == b:
            if prev is not None:
                out.append((prev, b))
            prev = b
        b += 1
    return out


def make_certificates(host: str) -> tuple[str, str, str]:
    """A throwaway authority and a certificate for `host` signed by it: (CA PEM, leaf PEM,
    leaf key PEM)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fugal rehearsal authority")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    return (
        ca.public_bytes(pem).decode(),
        leaf.public_bytes(pem).decode(),
        key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode(),
    )


def write_catalog(path: Path) -> None:
    """The fake catalog: the auto product and one named model whose only supply is miners.
    No route reaches OpenRouter or any other supplier."""
    sys.path.insert(0, str(GW_ROOT))
    from fugal_gateway.catalog import price_row_to_json
    from tests.app import world as W

    path.write_text(
        json.dumps(
            {
                "schema": "fugal.gateway.catalog/1",
                "version": "rehearsal-1",
                "products": [
                    {"id": "fugal/auto", "kind": "auto", "caps": ["stream", "tools"]},
                    {
                        "id": MODEL,
                        "kind": "model",
                        "retail": price_row_to_json(W.RETAIL),
                        "caps": ["stream", "tools"],
                        "max_output_tokens": 32000,
                        "tools_allowance_tokens": 0,
                    },
                ],
                "routes": [],
            },
            indent=2,
        )
    )


# ---------------------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "--subnet",
        default="a private working copy",
        help="the subnet repo checkout (fugal-subnet-inference)",
    )
    ap.add_argument(
        "--subnet-python",
        default="~/.venvs/fugal-subnet-inf-final/bin/python",
        help="a Python with the subnet's dependencies (relay, validators, scripts)",
    )
    ap.add_argument(
        "--out",
        default="/var/tmp/fugal-gateway-rehearsal",
        help="where each run's directory (logs, ledger, report) is made",
    )
    ap.add_argument("--phases", default="happy,measure,earnings,activation,negative")
    ap.add_argument("--keep-chain", action="store_true", help="leave the chain container up")
    ap.add_argument("--min-mem-mb", type=int, default=4500)
    args = ap.parse_args(argv)
    phases = set(args.phases.split(","))

    if mem_available_mb() < args.min_mem_mb:
        print(
            f"refusing to start: {mem_available_mb()} MB available, under {args.min_mem_mb} MB",
            file=sys.stderr,
        )
        return 3
    r = Rehearsal(args)
    print(f"rehearsal run directory: {r.out}", flush=True)
    peak = {"mb_used_max": 0}
    stop_mem = threading.Event()

    def watch_memory() -> None:
        total = 0
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    total = int(line.split()[1]) // 1024
        while not stop_mem.wait(2):
            peak["mb_used_max"] = max(peak["mb_used_max"], total - mem_available_mb())

    threading.Thread(target=watch_memory, daemon=True).start()
    started = time.time()
    code = 1
    try:
        happy = r.happy() if "happy" in phases else None
        if happy and "measure" in phases:
            r.measure(happy)
        if happy and phases & {"earnings", "activation"}:
            from rehearsal import phases as later

            later.run_all(r, happy, phases)
        if happy and "negative" in phases:
            from rehearsal import negative

            negative.run_all(r, happy)
        code = r.report.summary()
    except StepFailed as e:
        r.report.check("stopped", "the run stopped here", False, str(e))
        r.report.summary()
    except Exception as e:  # noqa: BLE001 - reported, then everything is stopped
        r.report.check(
            "stopped",
            "unexpected error",
            False,
            f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}",
        )
        r.report.summary()
    finally:
        stop_mem.set()
        r.report.measure("run.seconds", round(time.time() - started))
        r.report.measure("run.memory_used_peak_mb (machine-wide)", peak["mb_used_max"])
        r.cleanup()
        (r.out / "report.json").write_text(
            json.dumps(
                {"rows": r.report.rows, "measurements": r.report.measurements},
                indent=2,
                default=str,
            )
        )
        print(f"report: {r.out / 'report.json'}", flush=True)
    return code


if __name__ == "__main__":
    sys.path.insert(0, str(GW_ROOT))
    raise SystemExit(main())
