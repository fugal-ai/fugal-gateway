"""The ``fugal-gateway`` command.

``fugal-gateway serve``
    The public gateway on port 8090: builds every part from the environment (see
    ``config.py`` for the variable names; ``fugal-gateway env`` prints them), loads the
    real router, and serves ``app.build_app``. ``--check`` builds everything and exits
    without listening.

``fugal-gateway control``
    The control process: runs the reconciler loop against the same journal file, plus
    every periodic job a later package registered with
    ``handlers.jobs.register_job_factory`` (the gamma reader, the stake grants). It needs
    no router and no supplier key. It serves ``GET /health`` on its own listener (the
    control port, loopback by default). With miner supply on that listener also carries
    the miner registry's HTTP API, and the process runs the registry's jobs and the epoch
    finalizer (``fugal_gateway.control``).

``fugal-gateway miners <action>``
    The operator's hand on the miner registry, on the box (there is no HTTP admin API):
    ``invite`` and ``uninvite`` a hotkey, ``terms`` (show, or set the current version and
    text), ``list``, ``suspend`` and ``unsuspend`` a miner's hotkey (named directly or by
    one of its worker ids; the suspension covers the hotkey's present and future workers),
    ``ledger-key`` (the public half of the ledger signing key). They write the registry
    database directly; a running control process sees the change at its next pass.

Neither ``serve`` nor ``control`` makes a paid call at start-up: nothing is sent to a
supplier until a buyer's request arrives, and the only calls a start can make are to the
ledger (the reconciler replaying rows that are already owed) and, with miner supply or a
credit job on, free reads of the chain.

Miner supply is off unless ``FUGAL_GATEWAY_MINERS=1``; with it off both commands behave
exactly as before it existed. ``docs/MINERS_OPERATIONS.md`` is the operator's guide.
Stake credits and gamma payments are four more switches, all off by default
(``docs/CREDITS_OPERATIONS.md``). There is one chain reader for all of it
(``control.connect_chain``): in the control process the credit jobs use the miner side's
reader when miner supply is on, and build theirs the same way when it is off.

The real router is fugal-core (package ``fugal``). It is not a declared dependency (private,
with torch behind it) and is imported only inside ``load_router``, so this module, the
tests and ``control`` all work without it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sqlite3
import sys
import time
from collections.abc import Callable, Collection, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from fugal_gateway import (  # pricefeed also registers its job
    httpclient,
    pinned_head,
    pricefeed,
    router_floor,
    sealed_bundle,
)
from fugal_gateway.app import BillingByKind, Gateway, build_app, one_billing
from fugal_gateway.auth import Authenticator
from fugal_gateway.billing.pricing import (
    ALLOW_UNCAPPED_ENV,
    PricingConfig,
    PricingError,
    uncapped_problem,
    uncapped_routes,
)
from fugal_gateway.billing.subsidy import SubsidyBudget
from fugal_gateway.billing.supabase import SupabaseBilling, SupabaseConfig, openrouter_balance
from fugal_gateway.catalog import Catalog, CatalogError, load_catalog
from fugal_gateway.config import (
    CREDITS_ENV,
    DEFAULT_HOST,
    DEFAULT_REGISTRY_PORT,
    GATEWAY_ENV,
    MINER_ENV,
    PROCESS_CONTROL,
    PROCESS_SERVE,
    RETIRED_ENV,
    SEALED_ENV,
    ConfigError,
    CreditsConfig,
    GatewayConfig,
    MinerConfig,
    SealedConfig,
    mirror_legacy_env,
)
from fugal_gateway.contracts.money import MoneyError
from fugal_gateway.contracts.types import (
    OPT_IN_ZDR_SUPPLIER_ID,
    CostSource,
    ParityRecord,
    Picker,
    Supplier,
    SupplierClass,
    SupplierRoute,
    tier_needed,
)
from fugal_gateway.credits.demand import demand_file_from_env
from fugal_gateway.handlers import credits as credit_wiring  # registers the credit jobs
from fugal_gateway.handlers import tokenomics as tokenomics_handlers
from fugal_gateway.handlers.jobs import JobRunner, PeriodicJob, job_factories
from fugal_gateway.measured import MeasuredPrices, Thresholds
from fugal_gateway.pricefeed import PriceBook
from fugal_gateway.selection import (
    PINNED_SUPPLIER_ID,
    DefaultSelector,
    FileParityIndex,
    HealthRegistry,
    ParityError,
)
from fugal_gateway.supplier_config import (
    DEFAULT_SECRETS_DIR,
    SupplierConfigError,
    SupplierState,
    build_adapter,
    read_doc,
)
from fugal_gateway.supplier_config import state as supplier_state
from fugal_gateway.suppliers import OpenRouterSupplier, RouteSpec
from fugal_gateway.suppliers.openrouter import official_in_force
from fugal_gateway.suppliers.watch import build_watch
from fugal_gateway.typical import TypicalPrices, TypicalThresholds
from fugal_gateway.wire.middleware import LOOPBACK

log = logging.getLogger("fugal_gateway.cli")

MIN_SQLITE = (3, 37, 0)  # the journal's STRICT tables
# Filesystems the journal must not live on: WAL needs shared memory on one host.
REMOTE_FILESYSTEMS = (
    "nfs",
    "cifs",
    "smb",
    "9p",
    "drvfs",
    "fuse",
    "afs",
    "ceph",
    "gluster",
    "lustre",
)

# Variables a start-up reads through other packages' from_env helpers, for `env`.
INHERITED_ENV: Mapping[str, str] = {
    "FUGAL_SUPABASE_URL": "Supabase project URL (ledger and sign-in). Required",
    "FUGAL_SUPABASE_SERVICE_KEY": "Supabase service-role key (ledger, API keys). Required",
    "FUGAL_SUPABASE_ANON_KEY": "Supabase anon key (browser sessions)",
    "FUGAL_FREE_DAILY_REQS": "free answers per user per UTC day (default 20)",
    "FUGAL_FREE_DAILY_USD": "free spend per user per UTC day (default 0.05)",
    "FUGAL_FREE_MONTHLY_USD": "platform-wide free-tier ceiling per month (default 50; 0 off)",
    "FUGAL_PLATFORM_CACHE_S": "seconds a platform-spend reading is reused (default 60)",
    "FUGAL_BILL_MARGIN": "serve: legacy_margin multiplier on aggregator cost (default 1.4)",
    "FUGAL_BILL_MARKUP_BP": "serve: market markup in basis points (default 500)",
    "FUGAL_BILL_MARKUP_BP_BY_CLASS": "serve: market markup per class, <class>=<bp>,... "
    "(miner, maker, cloud, host, attested_host, reseller, marketplace; 0 allowed; "
    "a negative value is refused)",
    "FUGAL_PRICING_POLICY": "serve: <class>=<policy>,... overrides",
    "FUGAL_FEE_CEILING_BPS": "serve: the demand fee's ceiling, basis points of the gap "
    "between a route's cost and the official price that buyers pay at full demand (default "
    "5000: rule 2's one half; 0 to 9999). Charged only with FUGAL_GATEWAY_DEMAND_FEE=1",
    "FUGAL_CARD_FEE_BPS": "serve: the card share added to a card-funded request's cost, "
    "basis points: cost becomes ceil(cost / (1 - c)), never above the official price "
    "(default 0: no change; 0 to 9999). Hotkey wallets and the stake tier never pay it",
    "FUGAL_API_KEY": "serve: OpenRouter key (first choice); read by the adapter per call",
    "OPENROUTER_API_KEY": "serve: OpenRouter key (when FUGAL_API_KEY is unset)",
    "FUGAL_CORS_ORIGINS": "serve: browser origins allowed, comma separated (default none)",
    "FUGAL_CORE_HEAD": "serve: the router head to serve (sets FUGAL_HEAD for fugal-core)",
    "FUGAL_CORE_DIR": "serve: a fugal-core checkout to import the router from",
    "FUGU_*": "every FUGU_<X> is copied to FUGAL_<X> when the new name is unset",
    "WEB_CONCURRENCY": "serve: refused unless unset or 1 (the gateway serves from one process)",
}
ROUTER_ENV = (
    "FUGAL_HEAD, FUGAL_MODEL, FUGAL_MENU, FUGAL_HEAD_POINTER, FUGAL_PROTOCOL, "
    "FUGAL_SCORES_ARE_ODDS (and FUGAL_PRICES, FUGAL_LAMBDA, FUGAL_MODELS, which are "
    "refused together with FUGAL_CORE_HEAD)"
)
CONTROL_ENV = (
    "FUGAL_GATEWAY_JOURNAL",
    "FUGAL_GATEWAY_OPEN_DEADLINE_S",
    "FUGAL_GATEWAY_RECONCILE_S",
    "FUGAL_GATEWAY_LOG_LEVEL",
    "FUGAL_SUPABASE_URL",
    "FUGAL_SUPABASE_SERVICE_KEY",
    "FUGAL_SUPABASE_ANON_KEY",
    "FUGAL_FREE_DAILY_REQS",
    "FUGAL_FREE_DAILY_USD",
    "FUGAL_FREE_MONTHLY_USD",
    "FUGAL_PLATFORM_CACHE_S",
)
# What `control` reads besides, for its own listener (/health; see the miner block).
CONTROL_LISTENER_ENV = (
    "FUGAL_GATEWAY_REGISTRY_HOST",
    "FUGAL_GATEWAY_REGISTRY_PORT",
    "FUGAL_GATEWAY_ALLOW_HOSTS",
)


# --------------------------------------------------------------------------- checks


def journal_problem(path: str) -> str | None:
    """Why the journal cannot live at ``path``, or None. Checked before anything is
    built, so a bad location stops the process with a sentence instead of a traceback."""
    if not path:
        return (
            "FUGAL_GATEWAY_JOURNAL is not set: name the request journal file "
            "(SQLite, on a local disk, kept across restarts)"
        )
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        return f"this Python's SQLite is {sqlite3.sqlite_version}; the journal needs 3.37 or later"
    parent = Path(path).expanduser().resolve().parent
    if not parent.is_dir():
        return f"the journal's directory does not exist: {parent}"
    if not os.access(parent, os.W_OK | os.X_OK):
        return f"the journal's directory is not writable: {parent}"
    fstype = filesystem_type(parent)
    if fstype is not None and fstype.lower().startswith(REMOTE_FILESYSTEMS):
        return (
            f"the journal's directory {parent} is on a {fstype} filesystem; the journal "
            "(SQLite WAL) needs a local disk, not a network, 9p or FUSE mount"
        )
    return None


def single_process_problem(config: GatewayConfig, env: Mapping[str, str]) -> str | None:
    """Why the configuration suggests more than one serving process, or None. Reservations,
    running-request caps and rate limits live in one process's memory
    (``billing.exposure``): a second serving process would not see them, and each would
    admit up to the whole balance and the whole free budget."""
    if config.processes != 1:
        return (
            f"FUGAL_GATEWAY_PROCESSES is {config.processes}; the gateway serves from ONE "
            "process (reservations and limits are in memory, so a second process would "
            "let each account spend its balance twice)"
        )
    raw = (env.get("WEB_CONCURRENCY") or "").strip()
    if raw and raw != "1":
        return (
            f"WEB_CONCURRENCY is {raw!r}; the gateway serves from ONE process (reservations "
            "and limits are in memory). Unset it, or set it to 1"
        )
    return None


def filesystem_type(path: Path, mountinfo: str = "/proc/self/mountinfo") -> str | None:
    """The filesystem type holding ``path`` (Linux), or None when it cannot be told."""
    try:
        lines = Path(mountinfo).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    target = str(path)
    best: tuple[int, str] | None = None
    for line in lines:
        left, sep, right = line.partition(" - ")
        parts, kind = left.split(), right.split()
        if not sep or len(parts) < 5 or not kind:
            continue
        mount = parts[4].replace("\\040", " ")
        inside = mount == "/" or target == mount or target.startswith(mount.rstrip("/") + "/")
        if inside and (best is None or len(mount) >= best[0]):
            best = (len(mount), kind[0])
    return best[1] if best else None


def miner_dir_problem(path: str) -> str | None:
    """Why the miner state directory cannot be ``path``, or None. It holds the registry
    database (SQLite, WAL) and the snapshot with the relays' node secrets, so the same
    rules as the journal apply: it exists, it is ours to write, and it is a local disk."""
    if not path:
        return (
            "FUGAL_GATEWAY_MINERS_DIR is not set: name the miner state directory (local "
            "disk, kept across restarts, on the same disk as the journal)"
        )
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        return f"this Python's SQLite is {sqlite3.sqlite_version}; the registry needs 3.37 or later"
    directory = Path(path).expanduser().resolve()
    if not directory.is_dir():
        return f"the miner state directory does not exist: {directory}"
    if not os.access(directory, os.W_OK | os.X_OK):
        return f"the miner state directory is not writable: {directory}"
    fstype = filesystem_type(directory)
    if fstype is not None and fstype.lower().startswith(REMOTE_FILESYSTEMS):
        return (
            f"the miner state directory {directory} is on a {fstype} filesystem; the "
            "registry database (SQLite WAL) needs a local disk"
        )
    return None


def _require(problem: str | None) -> None:
    if problem:
        raise ConfigError(problem)


# --------------------------------------------------------------------------- the sealed box


def sealed_start(env: MutableMapping[str, str], process: str, out: Any) -> tuple[SealedConfig, Any]:
    """The sealed gateway's start-up for ``serve`` and ``control`` (config.SEALED_ENV),
    before anything reads a secret: with ``FUGAL_GATEWAY_SEALED=1`` the baked supplier list
    and its egress rule; with ``FUGAL_GATEWAY_SEALED_BUNDLE`` the secrets, waited for and
    installed (sealed_bundle.py); with ``FUGAL_GATEWAY_OPS_LOG_DIR`` the operator log view.
    Returns (settings, the baked list or None). With none of them set it does nothing."""
    from fugal_gateway import baked, opsview

    scfg = SealedConfig.from_env(env)
    baked_list = None
    if scfg.sealed:
        try:
            baked_list = baked.load()
        except baked.BakedListError as e:
            raise ConfigError(str(e)) from None
        httpclient.restrict_supplier_egress(baked_list.egress())
        print(
            "  sealed gateway: suppliers only from the baked list ("
            + ", ".join(sorted(baked_list.ids))
            + ("; miners with relay attestation" if baked_list.miners_allowed else "")
            + "), each held to its baked hosts",
            file=out,
        )
    secrets: tuple[str, ...] = ()
    if scfg.bundle:
        if scfg.sealed:
            _require(sealed_bundle.memory_problem(scfg.bundle_path))
        try:
            bundle = sealed_bundle.wait_for_bundle(
                scfg.bundle_path,
                wait_s=scfg.wait_s,
                baked_suppliers=None if baked_list is None else baked_list.ids,
            )
            sealed_bundle.install(bundle, env)
        except sealed_bundle.BundleError as e:
            raise ConfigError(f"sealed bundle: {e}") from None
        secrets = bundle.values()
        print(f"  sealed bundle: {bundle.describe()}", file=out)
    if scfg.state_gate:
        state_gate_start(scfg.state_gate, process, env, out)
    if scfg.ops_log_dir:
        try:
            opsview.install_log_view(scfg.ops_log_dir, process, secrets)
        except (OSError, ValueError) as e:
            raise ConfigError(f"FUGAL_GATEWAY_OPS_LOG_DIR: {type(e).__name__}") from None
    return scfg, baked_list


def check_baked(
    baked_list: Any,
    *,
    connections: Sequence[Mapping[str, Any]] = (),
    catalog: Any = None,
    miners: MinerConfig | None = None,
    builtin: Collection[str] = (),
) -> None:
    """``baked.check_*`` as ``ConfigError``s. Nothing to do without a baked list."""
    if baked_list is None:
        return
    from fugal_gateway import baked
    from fugal_gateway.registry.snapshot import DEFAULT_SUPPLIER_ID

    try:
        baked.check_connections(baked_list, connections, builtin=builtin)
        if catalog is not None:
            baked.check_catalog(
                baked_list, {r.supplier_id for r in catalog.routes}, miner_id=DEFAULT_SUPPLIER_ID
            )
        baked.check_miners(baked_list, miners)
    except baked.BakedListError as e:
        raise ConfigError(f"baked supplier list: {e}") from None


# Router variables an in-process head reload cannot work with: each makes fugal-core serve
# something other than what the follower's pointer names.
HEAD_RELOAD_REFUSED = ("FUGAL_CORE_HEAD", "FUGAL_HEAD", "FUGAL_MENU")


def head_reload_problem(scfg: SealedConfig, env: Mapping[str, str]) -> str | None:
    """Why ``FUGAL_GATEWAY_HEAD_RELOAD_S`` cannot be on with this environment, or None."""
    if scfg.head_reload_s <= 0:
        return None
    if not (env.get("FUGAL_HEAD_POINTER") or "").strip():
        return (
            "FUGAL_GATEWAY_HEAD_RELOAD_S is on: set FUGAL_HEAD_POINTER to the follower's "
            "pointer (fugal-core reads the head from it)"
        )
    clash = [n for n in HEAD_RELOAD_REFUSED if (env.get(n) or "").strip()]
    if clash:
        return (
            f"FUGAL_GATEWAY_HEAD_RELOAD_S is on, and {', '.join(clash)} would make the router "
            "serve another head than the pointer names: unset them"
        )
    return None


def build_sealed_serving(
    gw: Gateway,
    scfg: SealedConfig,
    baked_list: Any,
    env: Mapping[str, str],
    *,
    started: Any = None,
) -> Any:
    """``Gateway.sealed`` from the settings (sealed_serving.py), or None when none of its
    parts is configured; registers the head reload job. ``started``: the
    ``head_reload.StartedRouter`` the router came from (its fallback, if any, is carried
    into the reload's state and the operator ``/health``)."""
    from fugal_gateway.head_reload import HeadReloader, remember_served
    from fugal_gateway.opsview import OpsView
    from fugal_gateway.public_files import PublicFiles
    from fugal_gateway.sealed_serving import SealedServing

    bundle_token = sealed_bundle.operator_token_sha256()
    if bundle_token and scfg.ops_token_sha256:
        raise ConfigError(
            "the operator token is in the sealed bundle and FUGAL_GATEWAY_OPS_TOKEN_SHA256 is "
            "set too: give it in one place"
        )
    token = bundle_token or scfg.ops_token_sha256
    files = (
        PublicFiles(scfg.live_dir, scfg.ledger_dir) if scfg.live_dir or scfg.ledger_dir else None
    )
    pointer = (env.get("FUGAL_HEAD_POINTER") or "").strip()
    # The operator's registry actions and the miner-supply kill switch (opsview.py) act
    # on the miner state directory, when miner supply is on.
    miner_cfg = MinerConfig.from_env(env)
    miners_dir = miner_cfg.state_dir if miner_cfg.enabled else ""
    ops = (
        OpsView(
            token,
            log_dir=scfg.ops_log_dir,
            control_url=scfg.ops_control_url,
            heads_dir=os.path.dirname(os.path.abspath(pointer)) if pointer else "",
            miners_dir=miners_dir,
            approved=(
                miner_cfg.approved_path,
                miner_cfg.approved_seed_path,
                miner_cfg.approved_pubkey,
            ),
            approved_rules={
                "network": miner_cfg.approved_network,
                "min_issued_at": miner_cfg.approved_min_issued_at,
            },
        )
        if token
        else None
    )
    reloader = None
    if scfg.head_reload_s > 0:
        try:
            reloader = HeadReloader(
                gw.picker,
                (env.get("FUGAL_HEAD_POINTER") or "").strip(),
                input_cap=pinned_head.configured_cap(env),
                floor=router_floor.from_env(env),
            )
        except ValueError as e:
            raise ConfigError(f"FUGAL_GATEWAY_HEAD_RELOAD_S: {e}") from None
        if started is not None:
            reloader.failed.update(started.failed)
            reloader.start_problem = started.problem
        remember_served(reloader.pointer_path, gw.picker.identity)
        job = PeriodicJob("head-reload", scfg.head_reload_s, reloader.run_once)
        if gw.jobs is None:
            gw.jobs = JobRunner([job])
        else:
            gw.jobs.register(job)
    if not (scfg.sealed or files or ops or reloader):
        return None
    serving = SealedServing(
        sealed_mode=scfg.sealed, files=files, ops=ops, reloader=reloader, baked=baked_list
    )
    if ops is not None:
        ops.sealed_state = serving.state
    return serving


# --------------------------------------------------------------------------- the router


def load_router(env: MutableMapping[str, str]) -> Picker:
    """The real router, imported here and nowhere else.

    ``FUGAL_CORE_HEAD`` names the head to serve, as on the old server: it is handed to
    fugal-core as ``FUGAL_HEAD``, and ``FUGAL_PRICES`` / ``FUGAL_LAMBDA`` / ``FUGAL_MODELS``
    are refused beside it, because each changes the picks the head earned its scores with.
    ``FUGAL_CORE_DIR`` is a fugal-core checkout to import from when the package is not
    installed. Loading reads local files only: no network call, nothing paid."""
    head = (env.get("FUGAL_CORE_HEAD") or "").strip()
    if head:
        if not os.path.isfile(head):
            raise ConfigError(f"FUGAL_CORE_HEAD is set but is not a file: {head}")
        for name in ("FUGAL_PRICES", "FUGAL_LAMBDA", "FUGAL_MODELS"):
            if (env.get(name) or "").strip():
                raise ConfigError(
                    f"{name} must not be set together with FUGAL_CORE_HEAD: it would change "
                    "the picks this head was scored with"
                )
        env["FUGAL_HEAD"] = head  # fugal-core reads this at import
    core_dir = (env.get("FUGAL_CORE_DIR") or "").strip()
    if core_dir:
        if not os.path.isfile(os.path.join(core_dir, "fugal", "router.py")):
            raise ConfigError(f"FUGAL_CORE_DIR has no fugal/router.py: {core_dir}")
        if core_dir not in sys.path:
            sys.path.insert(0, core_dir)
    try:
        import fugal.router  # noqa: F401  (lazy: private, and torch is behind it)
    except ImportError as e:
        raise ConfigError(
            "the router is not installed: `fugal-gateway serve` needs fugal-core (package "
            "`fugal`) in this environment. Install it at the pinned commit (README.md), or "
            f"set FUGAL_CORE_DIR to a fugal-core checkout. (ImportError: {e.name})"
        ) from None
    from fugal.router import Fugal

    from fugal_gateway.selection import CorePicker

    fugal = Fugal()
    _attach_remote(fugal, env)
    return CorePicker(fugal)


def _attach_remote(fugal: Any, env: Mapping[str, str]) -> None:
    """The router's forward pass on a remote GPU host, when configured
    (``selection/remote_router.py``; off by default). The head stays in process."""
    from fugal_gateway.selection import remote_router

    try:
        emb = remote_router.attach(fugal, env)
    except remote_router.RemoteConfigError as e:
        raise ConfigError(str(e)) from None
    if emb is not None:
        log.info("router: forward pass on the remote GPU host, in-process fallback")


def load_pinned_router(env: MutableMapping[str, str]) -> Picker:
    """The router for a pinned head (pinned_head.py), checked to be exactly that head."""
    core_dir = (env.get("FUGAL_CORE_DIR") or "").strip()
    if core_dir and core_dir not in sys.path:
        if not os.path.isfile(os.path.join(core_dir, "fugal", "router.py")):
            raise ConfigError(f"FUGAL_CORE_DIR has no fugal/router.py: {core_dir}")
        sys.path.insert(0, core_dir)
    try:
        import fugal.router  # noqa: F401  (lazy: private, and torch is behind it)
    except ImportError as e:
        raise ConfigError(
            "the router is not installed: `fugal-gateway serve` needs fugal-core (package "
            f"`fugal`) in this environment. (ImportError: {e.name})"
        ) from None
    from fugal_gateway.selection import CorePicker

    fugal = pinned_head.load_pinned(env)
    _attach_remote(fugal, env)
    return CorePicker(fugal, pinned=True)


def load_router_with_fallback(env: MutableMapping[str, str], pointer: str) -> tuple[Picker, Any]:
    """The real router for a gateway with the in-process head reload on: the follower's
    pointer, else the last good pointer, else the head the image ships
    (``head_reload.start_router``): a head that cannot load at a restart never stops the
    serving process while an earlier head still loads. Returns (picker, StartedRouter)."""
    if (env.get("FUGAL_CORE_HEAD") or "").strip():
        raise ConfigError("FUGAL_CORE_HEAD cannot be set with the head reload on")
    from fugal_gateway.selection import remote_router

    if (env.get(remote_router.URL_ENV) or "").strip():
        raise ConfigError(
            f"{remote_router.URL_ENV} is not supported with the head reload on (a reloaded "
            "head would run in process only): use a pinned head"
        )
    core_dir = (env.get("FUGAL_CORE_DIR") or "").strip()
    if core_dir and core_dir not in sys.path:
        if not os.path.isfile(os.path.join(core_dir, "fugal", "router.py")):
            raise ConfigError(f"FUGAL_CORE_DIR has no fugal/router.py: {core_dir}")
        sys.path.insert(0, core_dir)
    try:
        import fugal.router  # noqa: F401  (lazy: private, and torch is behind it)
    except ImportError as e:
        raise ConfigError(
            "the router is not installed: `fugal-gateway serve` needs fugal-core (package "
            f"`fugal`) in this environment. (ImportError: {e.name})"
        ) from None
    from fugal_gateway import head_reload
    from fugal_gateway.selection import CorePicker

    seed = (env.get("FUGAL_GATEWAY_SEED_POINTER") or "").strip() or None
    if seed is not None and not os.path.isfile(seed):
        raise ConfigError(f"FUGAL_GATEWAY_SEED_POINTER names no file: {seed}")
    try:
        started = head_reload.start_router(pointer, seed_pointer=seed)
    except RuntimeError as e:
        raise ConfigError(f"the router: {e}") from None
    return CorePicker(started.fugal), started


# --------------------------------------------------------------------------- suppliers


class NoParity:
    """The parity index when no record directory is configured: nothing is eligible, so
    ``fugal/auto`` never leaves the pinned route."""

    def eligible(self, entry_request_sha256: str, route_id: str) -> ParityRecord | None:
        return None


def _specs(routes: Sequence[SupplierRoute]) -> list[RouteSpec]:
    """Catalog routes as the adapter's route specs. A supplier's own ``pinned`` flag is
    never trusted by the selector, so it is not carried."""
    return [
        RouteSpec(
            product_id=r.product_id,
            upstream_model=r.upstream_model,
            price=r.price,
            caps=r.caps,
            route_id=r.route_id,
            zdr_request=r.zdr_request,
            zdr_providers=r.zdr_providers,
            zdr_policy=r.zdr and not r.zdr_request,
            subsidized=getattr(r, "subsidized", False),
        )
        for r in routes
    ]


def read_suppliers_file(path: str) -> list[Mapping[str, Any]]:
    """The supplier entries of the suppliers file (``supplier_config`` documents the
    format). It says how to reach each supplier, whether it is on, and where its key file
    is; never a key, and never a price: products, routes and prices come from the catalog."""
    try:
        return list(read_doc(path).entries)
    except SupplierConfigError as e:
        raise ConfigError(str(e)) from None


def price_book(config: GatewayConfig, catalog: Catalog) -> PriceBook | None:
    """The refreshed prices the control process writes (``FUGAL_GATEWAY_PRICES``), or None
    when no file is named (every price is the catalog's)."""
    return PriceBook(config.prices_path, catalog) if config.prices_path else None


def _suppliers_doc(config: GatewayConfig) -> tuple[list[Mapping[str, Any]], str]:
    """(entries, secrets directory) from the suppliers file; the environment's
    ``FUGAL_GATEWAY_SECRETS_DIR`` wins over the file's ``secrets_dir``."""
    try:
        doc = read_doc(config.suppliers_path, secrets_dir=config.secrets_dir or None)
    except SupplierConfigError as e:
        raise ConfigError(str(e)) from None
    return list(doc.entries), doc.secrets_dir


def watch_state_file(config: GatewayConfig) -> str:
    """The supplier watch's saved states: ``supplier_watch.json`` beside the journal (with
    ``zdr_refuted.json``), else none (no journal: tests and offline tools)."""
    if not config.journal_path:
        return ""
    return os.path.join(
        os.path.dirname(os.path.abspath(config.journal_path)), "supplier_watch.json"
    )


def zdr_state_file(config: GatewayConfig) -> str:
    """``FUGAL_GATEWAY_ZDR_STATE``, else ``zdr_refuted.json`` beside the journal, else
    none (no journal configured: tests and offline tools)."""
    if config.zdr_state_path:
        return config.zdr_state_path
    if config.journal_path:
        journal_dir = os.path.dirname(os.path.abspath(config.journal_path))
        return os.path.join(journal_dir, "zdr_refuted.json")
    return ""


def cmd_zdr_refuted(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """``fugal-gateway zdr-refuted show|clear <supplier>``: the suppliers whose receipt
    refuted zero retention (kept across restarts); ``clear`` lets one back into Zero
    retention at the next restart of ``fugal-gateway``."""
    from fugal_gateway.suppliers.zdr_state import clear, read_state

    path = zdr_state_file(GatewayConfig.from_env(env))
    if not path:
        raise ConfigError("no zero-retention state file: set FUGAL_GATEWAY_ZDR_STATE")
    if args.action == "show":
        doc = read_state(path)
        print(f"{path}:", file=out)
        for sid, info in sorted(doc["refuted"].items()):
            print(f"  {sid}: refuted at {info.get('at')} ({info.get('reason')})", file=out)
        if not doc["refuted"]:
            print("  none", file=out)
        return 0
    if not clear(path, args.supplier):
        print(f"{args.supplier} is not listed in {path}", file=out)
        return 1
    print(f"cleared {args.supplier}; restart fugal-gateway for it to take effect", file=out)
    return 0


def _check_routes(routes: Sequence[SupplierRoute], cls: SupplierClass, source: CostSource) -> None:
    for r in routes:
        if r.cls is not cls:
            raise ConfigError(
                f"catalog route {r.route_id} is class {r.cls.value} but supplier "
                f"{r.supplier_id} is configured as {cls.value}"
            )
        if r.cost_source is not source:
            raise ConfigError(
                f"catalog route {r.route_id} has cost_source {r.cost_source.value} but "
                f"supplier {r.supplier_id} is configured as {source.value}"
            )


def _attestation_gate(
    cfg: Mapping[str, Any], saygm_status_path: str, *, fail_closed: bool = False
) -> Any:
    """The gateway-side attestation gate an entry declares, or None. ``fail_closed`` (the
    sealed gateway): the supplier serves nothing while its check is not fresh."""
    if cfg.get("attestation", "none") != "saygm-tdx":
        return None
    if not saygm_status_path:
        if fail_closed:
            raise ConfigError(
                f"supplier {cfg.get('supplier_id')} must pass attestation saygm-tdx in the "
                "sealed gateway, and FUGAL_GATEWAY_SUPPLIER_ATTESTATION is not set"
            )
        log.warning(
            "supplier %s declares attestation saygm-tdx but FUGAL_GATEWAY_SUPPLIER_ATTESTATION "
            "is not set: its routes are never attested (Verified skips it)",
            cfg.get("supplier_id"),
        )
        return None
    from fugal_gateway.attest.saygm import SaygmAttestationGate, StatusReader

    return SaygmAttestationGate(StatusReader(saygm_status_path), fail_closed=fail_closed)


def _venice_e2ee_status(
    sid: str, routes: Sequence[SupplierRoute], path: str, *, fail_closed: bool = False
) -> Any:
    """The attestation status Venice's ``e2ee-*`` routes are served by, or None (they are
    then never offered)."""
    from fugal_gateway.attest import venice_e2ee

    if sid != venice_e2ee.SUPPLIER_ID:
        return None
    models = sorted(
        {r.upstream_model for r in routes if r.upstream_model.startswith(venice_e2ee.MODEL_PREFIX)}
    )
    if not models:
        return None
    if not path:
        if fail_closed:
            raise ConfigError(
                f"the catalogue routes {len(models)} {venice_e2ee.MODEL_PREFIX}* models to "
                f"{sid}, served end-to-end encrypted, and FUGAL_GATEWAY_VENICE_E2EE_STATUS is "
                "not set (the attestation status control writes)"
            )
        log.warning(
            "supplier %s: %d %s* routes are never offered: FUGAL_GATEWAY_VENICE_E2EE_STATUS "
            "is not set",
            sid,
            len(models),
            venice_e2ee.MODEL_PREFIX,
        )
        return None
    return venice_e2ee.StatusReader(path)


def build_suppliers(
    catalog: Catalog,
    connections: Sequence[Mapping[str, Any]],
    secrets_dir: str = DEFAULT_SECRETS_DIR,
    *,
    openrouter_key_env: str,
    transport: httpx.AsyncBaseTransport | None = None,
    states: list[SupplierState] | None = None,
    prices: Any = None,
    saygm_attestation_path: str = "",
    allow_unverified: Collection[str] = (),
    zdr_state_path: str = "",
    prompt_counts: Sequence[tuple[str, tuple[str, str]]] = (),
    openrouter_max_price: bool = True,
    attestation_fail_closed: bool = False,
    venice_e2ee_status_path: str = "",
    e2ee_status_required: bool = False,
) -> dict[str, Supplier]:
    """One adapter per supplier that is on, each offering the routes the catalog lists for
    it.

    OpenRouter is always present: it serves the pinned call. Every other supplier needs an
    entry in the suppliers file. A supplier that is off (``supplier_config.state``: switched
    off, awaiting resale permission, or no key file yet) is not built and its catalog
    routes are left out, with one log line. A catalog route for a supplier with no entry at
    all, or one whose class or cost mode disagrees with the adapter that would serve it,
    stops the start: a route priced one way and served another is how money goes wrong
    quietly. ``states``, when given, receives every entry's state (for ``check`` and the
    board).

    A supplier whose entry declares ``attestation: "saygm-tdx"`` gets a second, pinned
    transport for Verified requests and its routes are marked ``attested`` while the status
    file at ``saygm_attestation_path`` is fresh (``fugal_gateway.attest.saygm``). Without a
    path it is built as usual and never attested; every other preset is unaffected.

    Venice's ``e2ee-*`` routes are served end-to-end encrypted, each only while the control
    process's attestation of its model (the status file at ``venice_e2ee_status_path``,
    ``attest/venice_e2ee.py``) is fresh, whatever ``attestation_fail_closed`` says (an
    ``e2ee-*`` model is never sent plaintext). Without a path they are never offered; with
    ``e2ee_status_required`` (the sealed gateway) a catalogue with such routes and no path
    stops the start."""
    by_supplier: dict[str, list[SupplierRoute]] = {}
    for r in catalog.routes:
        by_supplier.setdefault(r.supplier_id, []).append(r)

    out: dict[str, Supplier] = {}
    own = by_supplier.pop(PINNED_SUPPLIER_ID, [])
    _check_routes(own, SupplierClass.AGGREGATOR, CostSource.REPORTED)
    # Every plain OpenRouter route sends its product's official row in force as
    # provider.max_price (review 8; FUGAL_GATEWAY_OPENROUTER_MAX_PRICE): the same row the
    # zero-retention watch compares against (``official_in_force``).
    out[PINNED_SUPPLIER_ID] = OpenRouterSupplier(
        routes=_specs(own),
        key_env=openrouter_key_env,
        transport=transport,
        official_for=official_in_force(catalog),
        send_max_price=openrouter_max_price,
    )
    # The opt-in zero-retention supplier (2026-12-15): a second connection to the same
    # aggregator account, built in like the pinned one, only when the catalog lists routes
    # for it. Every route of it is a zero-retention route (the loader requires it), served
    # only while the zero-retention watch keeps it in service.
    zdr_own = by_supplier.pop(OPT_IN_ZDR_SUPPLIER_ID, [])
    if zdr_own:
        _check_routes(zdr_own, SupplierClass.AGGREGATOR, CostSource.REPORTED)
        out[OPT_IN_ZDR_SUPPLIER_ID] = OpenRouterSupplier(
            routes=_specs(zdr_own),
            key_env=openrouter_key_env,
            supplier_id=OPT_IN_ZDR_SUPPLIER_ID,
            transport=transport,
            official_for=official_in_force(catalog),
            send_max_price=openrouter_max_price,
        )
    if zdr_state_path:
        from fugal_gateway.suppliers.zdr_state import refuted

        try:
            gone = refuted(zdr_state_path)
        except (OSError, ValueError) as e:
            raise ConfigError(
                f"the zero-retention state file is not readable ({type(e).__name__}): "
                "fix or remove it knowingly (fugal-gateway zdr-refuted show)"
            ) from None
        for sid in (PINNED_SUPPLIER_ID, OPT_IN_ZDR_SUPPLIER_ID):
            adapter = out.get(sid)
            if adapter is None:
                continue
            adapter.zdr_state_path = zdr_state_path
            if sid in gone:
                adapter.zdr_refuted = True
                adapter.supplier_status.zdr_refuted = True
                log.warning(
                    "supplier %s: zero retention refuted (state file); its zero-retention "
                    "routes stay out of service until `fugal-gateway zdr-refuted clear %s`",
                    sid,
                    sid,
                )
    if not openrouter_max_price:
        log.warning(
            "FUGAL_GATEWAY_OPENROUTER_MAX_PRICE=0: plain OpenRouter routes send no price "
            "limit; OpenRouter may choose a host dearer than the official price"
        )
    seen: set[str] = set()
    for cfg in connections:
        sid = cfg.get("supplier_id")
        if not isinstance(sid, str) or not sid:
            raise ConfigError("a supplier connection needs a supplier_id")
        if sid in out or sid in seen:
            raise ConfigError(
                f"supplier {sid!r} is configured twice (openrouter and openrouter-zdr are built in)"
            )
        seen.add(sid)
        routes = by_supplier.pop(sid, [])
        try:
            st = supplier_state(cfg, secrets_dir, allow_unverified=allow_unverified)
        except SupplierConfigError as e:
            raise ConfigError(str(e)) from None
        if states is not None:
            states.append(st)
        # Class and cost mode agree with the catalog's routes whether or not the supplier
        # is on: a route staged one way and configured another fails now, not on the day
        # the key arrives or the supplier is verified.
        cfg_source = (
            CostSource.REPORTED
            if (cfg.get("cost") or {}).get("mode", "priced") == "reported"
            else CostSource.PRICED
        )
        _check_routes(routes, SupplierClass(cfg["class"]), cfg_source)
        if not st.enabled:
            log.info(
                "supplier %s is off (%s); its %d catalog routes are left out",
                sid,
                st.reason,
                len(routes),
            )
            continue
        gate = _attestation_gate(cfg, saygm_attestation_path, fail_closed=attestation_fail_closed)
        e2ee_status = _venice_e2ee_status(
            sid, routes, venice_e2ee_status_path, fail_closed=e2ee_status_required
        )
        try:
            adapter = build_adapter(
                cfg,
                _specs(routes),
                secrets_dir=secrets_dir,
                transport=transport,
                prices=prices,
                # Sized like every supplier client (httpclient.supplier_limits).
                attested_transport=gate.transport(limits=httpclient.current_supplier_limits())
                if gate is not None
                else None,
                e2ee_status=e2ee_status,
            )
            if gate is not None:
                gate.install(adapter)
        except (SupplierConfigError, ValueError) as e:
            raise ConfigError(str(e)) from None
        _check_routes(routes, adapter.cls, adapter.cost_source)
        # Vetted (docs/SUPPLIERS.md "Vetted suppliers"): on, and its entry says it passed
        # supplier-test against the real API. A supplier serving only by
        # FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS is not vetted.
        adapter.vetted = bool(st.verified)
        if getattr(adapter, "receipt", None) is not None and zdr_state_path:
            # A refutation of zero retention survives restarts (suppliers/zdr_state.py).
            from fugal_gateway.suppliers.zdr_state import refuted

            adapter.zdr_state_path = zdr_state_path
            try:
                gone = refuted(zdr_state_path)
            except (OSError, ValueError) as e:
                raise ConfigError(
                    f"the zero-retention state file is not readable ({type(e).__name__}): "
                    "fix or remove it knowingly (fugal-gateway zdr-refuted show)"
                ) from None
            if sid in gone:
                adapter.zdr_refuted = True
                adapter.supplier_status.zdr_refuted = True
                log.warning(
                    "supplier %s: zero retention refuted by a receipt (state file); its "
                    "routes stay out of Zero retention until `fugal-gateway zdr-refuted "
                    "clear %s`",
                    sid,
                    sid,
                )
        if not st.verified:
            log.warning(
                "supplier %s is on but its wire has not been run against the real API "
                "(verified_against_real_api is false%s): run `fugal-gateway supplier-test %s`",
                sid,
                "; serving by FUGAL_GATEWAY_ALLOW_UNVERIFIED_SUPPLIERS"
                if sid in allow_unverified
                else "",
                sid,
            )
        out[sid] = adapter
    if by_supplier:
        raise ConfigError(
            "the catalog has routes for suppliers with no connection: "
            + ", ".join(sorted(by_supplier))
            + " (add them to FUGAL_GATEWAY_SUPPLIERS or remove the routes)"
        )
    _pin_prompt_counts(out, seen, prompt_counts)
    return out


def _pin_prompt_counts(
    out: Mapping[str, Supplier],
    configured: Collection[str],
    prompt_counts: Sequence[tuple[str, tuple[str, str]]],
) -> None:
    """FUGAL_GATEWAY_PROMPT_TOKENS: each named supplier's prompt-count convention, pinned
    (``suppliers.base.usage_tokens``). A supplier that is configured but off is skipped; an
    unknown one, or one whose wire does not read OpenAI usage, stops the start."""
    from fugal_gateway.suppliers.native import NativeWireSupplier

    for sid, counts in prompt_counts:
        adapter = out.get(sid)
        if adapter is None:
            if sid in configured:
                continue  # configured but off: nothing to pin
            raise ConfigError(f"FUGAL_GATEWAY_PROMPT_TOKENS names {sid!r}, not a supplier")
        if isinstance(adapter, NativeWireSupplier) or not hasattr(adapter, "prompt_counts"):
            raise ConfigError(
                f"FUGAL_GATEWAY_PROMPT_TOKENS: {sid!r} does not read OpenAI-style usage "
                "(its wire reads its own counts)"
            )
        adapter.prompt_counts = counts
        log.info("supplier %s: prompt count pinned (cache reads %s, cache writes %s)", sid, *counts)


@dataclass
class RelaySeams:
    """Doubles for the serving side's miner supplier (tests). The command line passes
    none: relays are reached over pinned TLS, at addresses checked at every connection."""

    transport_factory: Any = None
    resolver: Any = None
    clock: Callable[[], float] = time.time


def build_miner_supplier(
    miners: MinerConfig,
    health: HealthRegistry,
    seams: RelaySeams | None = None,
    catalog: Any = None,
) -> Supplier:
    """Subnet miners as one more supplier, reading the registry snapshot the control
    process writes. Built only when miner supply is on. ``health`` is the registry the
    selector reads, so a relay fault takes that worker's routes out of selection."""
    from fugal_gateway import control
    from fugal_gateway.suppliers.miner_relay import MinerRelaySupplier

    _require(miner_dir_problem(miners.state_dir))
    seams = seams or RelaySeams()
    return MinerRelaySupplier(
        miners.snapshot_path,
        health=health,
        plan=control.load_probe_plan(miners.upstreams_path),
        # Kept above the control process's snapshot interval by MinerConfig.
        max_age_s=miners.snapshot_max_age_s,
        allow_private_addresses=miners.allow_private,
        resolver=seams.resolver,
        transport_factory=seams.transport_factory,
        clock=seams.clock,
        td_keys=None,  # receipt keys come from the snapshot itself (version 2)
        capabilities=_capabilities_of(catalog),
        # Miner routes are "attested" (the Verified preset) only when the relays' TDX
        # quotes were really checked; never under the rehearsal's mock attestation.
        attested=not miners.mock_attestation,
        off_path=miners.supply_off_path,
        receipts=miners.receipts,
    )


def _capabilities_of(catalog: Any) -> Any:
    """``product id -> catalog capabilities`` (``catalog.capabilities``), or None."""
    if catalog is None:
        return None

    def read(product_id: str) -> Any:
        try:
            return catalog.product(product_id).capabilities
        except Exception:  # not a named product: no constraint recorded
            return None

    return read


# --------------------------------------------------------------------------- assembly


def make_selector(
    suppliers: Mapping[str, Supplier],
    parity: Any,
    health: HealthRegistry,
    pricing: PricingConfig,
    picker: Any = None,
    router_vetted_supply: bool = False,
    subsidy: Any = None,
    router_miner_supply: bool = False,
    catalog: Any = None,
) -> DefaultSelector:
    """The selector, built one way for ``serve`` and for ``routes`` (the price board), so
    the board cannot disagree with what requests do. ``subsidy``: the daily subsidy
    allowance (``billing.subsidy.SubsidyBudget``); None offers no subsidized route.
    ``catalog``: gives the selector the pick's bill cap (``billing.pricing.router_cap_for``)
    for miner routes serving router picks (``router_miner_supply``)."""
    pick_cap = None
    menu_price = getattr(picker, "pinned_price", None)
    if catalog is not None and callable(menu_price):
        from fugal_gateway.billing.pricing import router_cap_for
        from fugal_gateway.catalog.prices import menu_entry_row

        def pick_cap(pick: Any) -> Any:
            row = menu_price(pick)
            menu = None if row is None else menu_entry_row(pick.entry_id, row.in_pico, row.out_pico)
            return router_cap_for(catalog, menu, pick)

    return DefaultSelector(
        list(suppliers.values()),
        parity,
        health,
        pricing=pricing,
        pinned_price=getattr(picker, "pinned_price", None),
        entry_request=getattr(picker, "entry_request", None),
        router_vetted_supply=router_vetted_supply,
        subsidy=subsidy,
        router_miner_supply=router_miner_supply,
        pick_cap=pick_cap,
    )


def _ledger(env: Mapping[str, str]) -> SupabaseConfig:
    try:
        sb = SupabaseConfig.from_env(env)
    except (ValueError, MoneyError) as e:
        raise ConfigError(f"bad billing configuration ({type(e).__name__})") from None
    if not sb.ledger_enabled:
        raise ConfigError(
            "FUGAL_SUPABASE_URL and FUGAL_SUPABASE_SERVICE_KEY must be set: the gateway "
            "does not answer, and cannot settle, without the ledger"
        )
    return sb


def server_speed() -> tuple[str, str]:
    """The event loop and HTTP parser uvicorn's "auto" will use: uvloop and httptools when
    importable (the production install has both, load test 2026-12-07: +61% throughput),
    else asyncio and h11, which work the same, slower."""
    import importlib.util

    loop = "uvloop" if importlib.util.find_spec("uvloop") is not None else "asyncio"
    parser = "httptools" if importlib.util.find_spec("httptools") is not None else "h11"
    return loop, parser


def build_gateway(
    config: GatewayConfig,
    env: Mapping[str, str],
    *,
    picker: Picker,
    http: httpx.AsyncClient | None = None,
    supplier_transport: httpx.AsyncBaseTransport | None = None,
    miners: MinerConfig | None = None,
    relay_seams: RelaySeams | None = None,
    chain: Any = None,
    baked_list: Any = None,
) -> Gateway:
    """Every part of the public gateway, from configuration. Opens the journal file and
    reads the catalog and the parity directory; sends nothing anywhere.

    ``miners`` is the miner supply configuration; None or switched off (the default)
    builds exactly the gateway that existed before miners, and touches no miner file.
    ``chain`` is a chain reader for the on-demand gamma read (tests pass a fake); without
    it, hotkey requests connect the gateway's one reader at the first read.
    ``baked_list`` (``FUGAL_GATEWAY_SEALED=1``): the supplier connections, the catalogue
    and miner supply are refused unless the baked supplier list allows them (baked.py)."""
    from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal

    _require(journal_problem(config.journal_path))
    if not config.catalog_path:
        raise ConfigError("FUGAL_GATEWAY_CATALOG is not set: name the product catalog file")
    try:
        catalog = load_catalog(config.catalog_path)
    except OSError as e:
        raise ConfigError(f"cannot read the catalog ({type(e).__name__})") from None
    except CatalogError as e:
        raise ConfigError(f"the catalog is not usable: {e}") from None
    try:
        pricing = PricingConfig.from_env(env)
    except PricingError as e:
        raise ConfigError(f"bad pricing configuration: {e}") from None
    sb = _ledger(env)

    prices = price_book(config, catalog)
    supplier_entries, secrets_dir = _suppliers_doc(config)
    check_baked(
        baked_list,
        connections=supplier_entries,
        catalog=catalog,
        miners=miners,
        builtin=(PINNED_SUPPLIER_ID,),
    )
    httpclient.configure(config.max_in_flight)  # supplier pools above the admission cap
    suppliers = build_suppliers(
        catalog,
        supplier_entries,
        secrets_dir,
        openrouter_key_env=config.openrouter_key_env,
        transport=supplier_transport,
        prices=prices,
        saygm_attestation_path=config.saygm_attestation_path,
        allow_unverified=config.allow_unverified_suppliers,
        zdr_state_path=zdr_state_file(config),
        prompt_counts=config.prompt_counts,
        openrouter_max_price=config.openrouter_max_price,
        # The sealed gateway: a supplier its baked list holds to an attestation serves
        # nothing while that attestation fails (only that supplier), unless the measured
        # compose makes the check advisory (FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY):
        # then it serves unattested, as the production server did.
        attestation_fail_closed=baked_list is not None and not config.supplier_attestation_advisory,
        # Venice's e2ee-* routes are always fail closed (never plaintext); in the sealed
        # gateway a catalogue with them and no status file is a start error.
        venice_e2ee_status_path=config.venice_e2ee_status_path,
        e2ee_status_required=baked_list is not None,
    )
    if config.parity_dir:
        try:
            parity: Any = FileParityIndex(
                config.parity_dir, config.parity_keys, max_age_s=config.parity_max_age_s
            )
        except ParityError as e:
            raise ConfigError(f"FUGAL_GATEWAY_PARITY_KEYS: {e}") from None
    else:
        parity = NoParity()
    health = HealthRegistry()
    miner_supplier = None
    if miners is not None and miners.enabled:
        miner_supplier = build_miner_supplier(miners, health, relay_seams, catalog)
        if miner_supplier.supplier_id in suppliers:
            raise ConfigError(
                f"supplier id {miner_supplier.supplier_id!r} is the miner supply's own: "
                "rename that connection in FUGAL_GATEWAY_SUPPLIERS and the catalog"
            )
        # In the map and in the selector's list: selected, called and closed like the rest.
        suppliers[miner_supplier.supplier_id] = miner_supplier
    # The daily subsidy allowance (2026-12-15): its journal is set once the journal is open
    # (below); until today's spend is read from it, nothing can be reserved.
    subsidy = SubsidyBudget(config.subsidy_daily_pico)
    selector = make_selector(
        suppliers,
        parity,
        health,
        pricing,
        picker,
        config.router_vetted_supply,
        subsidy,
        router_miner_supply=config.router_miner_supply,
        catalog=catalog,
    )

    owns_http = http is None
    # Shielded, sized for the admission cap, every wait bounded by httpx (httpclient.py).
    client = http or httpclient.shared_client("supabase", sb.timeout_s, config.max_in_flight)
    key_env = config.openrouter_key_env

    async def balance() -> int | None:
        # The key is read at call time and never kept. A free read; no inference. With the
        # sealed bundle installed the key is the bundle's (sealed_bundle.supplier_key).
        sealed = sealed_bundle.supplier_key(PINNED_SUPPLIER_ID)
        return await openrouter_balance(client, env.get(key_env) if sealed is None else sealed)

    watch = None
    if config.supplier_watch_s > 0:
        # Each gateway-side supplier's prepaid balance (free reads); one out for its
        # balance leaves selection and the price feed (suppliers/watch.py).
        try:
            watch = build_watch(
                suppliers,
                supplier_entries,
                client,
                interval_s=config.supplier_watch_s,
                out_pico=config.supplier_out_pico,
                low_pico=config.supplier_low_pico,
                state_path=watch_state_file(config),
            )
        except ValueError as e:
            raise ConfigError(f"the supplier watch cannot start: {e}") from None
        selector = selector.with_health(watch.view(health))
    supabase = SupabaseBilling(
        client,
        sb,
        balance_probe=balance,
        settle_detail=config.settle_detail,
        usage_detail=config.usage_detail,
    )
    billing = one_billing(supabase)
    # Credits (off by default): hotkey billing, the stake tier, the credit routes.
    billing, credits = credit_wiring.build_serve_credits(env, client, sb, billing, chain=chain)
    journal = SqliteJournal(config.journal_path, open_deadline_s=config.open_deadline_s)
    subsidy.attach(journal)
    settler = Settler(journal, billing)
    reconciler = Reconciler(journal, settler)
    serve_jobs = []
    if config.reconcile_in_serve:
        serve_jobs.append(
            PeriodicJob("reconcile", config.reconcile_interval_s, reconciler.run_once)
        )
    check_key = getattr(suppliers[PINNED_SUPPLIER_ID], "check_key", None)
    if config.supplier_check_s > 0 and callable(check_key):
        # A free read of the key's own information (no inference), so a refused key shows
        # in /health even when nobody is asking anything.
        serve_jobs.append(
            PeriodicJob("supplier-key-check", config.supplier_check_s, check_key, run_at_start=True)
        )
    measured = None
    if config.measured_s > 0:
        # What customers paid against list, per model, from the journal (measured.py).
        try:
            measured = MeasuredPrices(
                config.journal_path,
                catalog,
                Thresholds(
                    window_s=config.measured_window_s,
                    min_requests=config.measured_min_requests,
                    min_accounts=config.measured_min_accounts,
                    min_official_pico=config.measured_min_pico,
                ),
                interval_s=config.measured_s,
            )
        except ValueError as e:
            raise ConfigError(f"the measured prices cannot start: {e}") from None
        serve_jobs.append(
            PeriodicJob("measured-prices", config.measured_s, measured.run_once, run_at_start=True)
        )
    typical = None
    if config.typical_s > 0:
        # What customers were charged per model and supplier, from the journal (typical.py).
        try:
            typical = TypicalPrices(
                config.journal_path,
                catalog,
                TypicalThresholds(
                    window_s=config.typical_window_s,
                    min_requests=config.typical_min_requests,
                    min_accounts=config.typical_min_accounts,
                ),
                interval_s=config.typical_s,
            )
        except ValueError as e:
            raise ConfigError(f"the typical prices cannot start: {e}") from None
        serve_jobs.append(
            PeriodicJob("typical-prices", config.typical_s, typical.run_once, run_at_start=True)
        )
    served = None
    if config.served_s > 0:
        # The public served totals (served.py), from the journal on a timer.
        from fugal_gateway.served import ServedTotals

        served = ServedTotals(config.journal_path, interval_s=config.served_s)
        serve_jobs.append(
            PeriodicJob("served-totals", config.served_s, served.run_once, run_at_start=True)
        )
    uptime = None
    if config.uptime_s > 0:
        # The public uptime per model (uptime.py), from the journal on a timer.
        from fugal_gateway.uptime import ModelUptime

        uptime = ModelUptime(
            config.journal_path,
            catalog,
            interval_s=config.uptime_s,
            min_requests=config.uptime_min_requests,
        )
        serve_jobs.append(
            PeriodicJob("model-uptime", config.uptime_s, uptime.run_once, run_at_start=True)
        )
    if watch is not None:
        serve_jobs.append(
            PeriodicJob(
                "supplier-watch", config.supplier_watch_s, watch.run_once, run_at_start=True
            )
        )
    zdr_watch = None
    if config.zdr_watch_s > 0:
        # The aggregator's public zero-retention list, one free keyless GET per interval:
        # a zero-retention route that could reach a retaining endpoint goes out of service.
        from fugal_gateway.suppliers.zdr_watch import ZDR_LIST_URL, ZdrWatch

        async def fetch_zdr_list() -> bytes:
            r = await client.get(ZDR_LIST_URL, timeout=30.0)
            r.raise_for_status()
            return r.content

        zdr_watch = ZdrWatch(
            [
                suppliers[sid]
                for sid in (PINNED_SUPPLIER_ID, OPT_IN_ZDR_SUPPLIER_ID)
                if sid in suppliers
            ],
            fetch_zdr_list,
            max_age_s=config.zdr_max_age_s or 3 * config.zdr_watch_s,
            official_for=official_in_force(catalog),
        )
        serve_jobs.append(
            PeriodicJob("zdr-watch", config.zdr_watch_s, zdr_watch.run_once, run_at_start=True)
        )
    jobs = JobRunner(serve_jobs) if serve_jobs else None

    async def close_journal() -> None:
        await asyncio.to_thread(journal.close)

    async def close_suppliers() -> None:
        for s in suppliers.values():
            aclose = getattr(s, "aclose", None)
            if callable(aclose):
                await aclose()

    closers = [close_journal, close_suppliers]
    if owns_http:
        closers.append(client.aclose)
    gw = Gateway(
        config=config,
        authenticator=Authenticator(
            client, sb, key_settings=config.key_settings, key_suppliers=config.key_suppliers
        ),
        billing=billing,
        picker=picker,
        catalog=catalog,
        suppliers=suppliers,
        selector=selector,
        health=health,
        journal=journal,
        settler=settler,
        reconciler=reconciler,
        pricing=pricing,
        jobs=jobs,
        closers=closers,
        miners=miner_supplier,
        credits=credits,
        prices=prices,
        watch=watch,
        measured=measured,
        typical=typical,
        served=served,
        uptime=uptime,
        zdr_watch=zdr_watch,
        subsidy=subsidy,
        tokenomics=tokenomics_handlers.feed_file_from_env(env),
        demand=demand_file_from_env(env),
    )
    # Delivered answers whose settlement billing has not confirmed count against their
    # accounts until it does, across restarts (Gateway.sync_unsettled, 2026-12-07).
    unsettled_job = PeriodicJob(
        "exposure-unsettled", config.reconcile_interval_s, gw.sync_unsettled, run_at_start=True
    )
    if gw.jobs is None:
        gw.jobs = JobRunner([unsettled_job])
    else:
        gw.jobs.register(unsettled_job)
    if config.subsidy_daily_pico > 0:
        # Today's subsidy spend read from the journal at start and on each new UTC day
        # (billing.subsidy), so the feed's pause is right from the first minute.
        async def load_subsidy_day() -> None:
            await asyncio.to_thread(subsidy.load)

        gw.jobs.register(PeriodicJob("subsidy-day", 60.0, load_subsidy_day, run_at_start=True))
    return gw


@dataclass
class ControlContext:
    """What a periodic job may use. Later packages' job factories receive this.

    ``miners`` is the miner side (``control.MinerControl``) when miner supply is on.
    ``chain`` is the process's chain reader when it already has one: the miner side's
    (the credit jobs then read through that same instance), or one a test passed in.
    ``credits`` is set by the credit jobs' factory when one of them is on. ``app`` is the
    control process's HTTP surface (``/health`` always; the registry API with miner
    supply on), served by ``run_control`` on ``listen_host:listen_port``."""

    config: GatewayConfig
    env: Mapping[str, str]
    http: httpx.AsyncClient
    billing: BillingByKind
    journal: Any
    settler: Any
    reconciler: Any
    jobs: JobRunner
    miners: Any = None
    chain: Any = None
    credits: Any = None
    app: Any = field(default=None, repr=False)
    listen_host: str = DEFAULT_HOST
    listen_port: int = DEFAULT_REGISTRY_PORT
    listener: Any = field(default=None, repr=False)

    async def aclose(self) -> None:
        if self.miners is not None:
            await asyncio.to_thread(self.miners.close)
        await asyncio.to_thread(self.journal.close)
        await self.http.aclose()


def _miner_control(
    config: GatewayConfig, miners: MinerConfig, env: Mapping[str, str], journal: Any, seams: Any
) -> Any:
    """The miner side of the control process (``control.build_miner_control``), after the
    checks that need this module: the state directory and the catalog."""
    from fugal_gateway import control

    _require(miner_dir_problem(miners.state_dir))
    if not config.catalog_path:
        raise ConfigError(
            "FUGAL_GATEWAY_CATALOG is not set: with miner supply on, the control process "
            "prices miners' offers from the product catalog"
        )
    try:
        catalog = load_catalog(config.catalog_path)
    except OSError as e:
        raise ConfigError(f"cannot read the catalog ({type(e).__name__})") from None
    except CatalogError as e:
        raise ConfigError(f"the catalog is not usable: {e}") from None
    return control.build_miner_control(miners, env, journal=journal, catalog=catalog, seams=seams)


def build_control(
    config: GatewayConfig,
    env: Mapping[str, str],
    *,
    http: httpx.AsyncClient | None = None,
    miners: MinerConfig | None = None,
    seams: Any = None,
    baked_list: Any = None,
) -> ControlContext:
    """The control process: the journal, billing, the reconciler, every registered job,
    and ``ctx.app`` (``GET /health``) for ``run_control`` to serve. No router and no
    supplier; no catalog unless miner supply is on.

    ``miners`` defaults to the environment's miner configuration. Switched off (the
    default) the jobs are the ones from before miners. Switched on, the registry's jobs,
    the served-request feedback and the epoch finalizer are added, each its own job, and
    ``ctx.app`` carries the registry API as well.

    One chain reader: with miner supply on, the credit jobs read through the miner side's
    reader (``ctx.chain``); with it off they connect theirs with the same function at
    their first read. ``seams`` (``control.Seams``) is for tests: its ``chain`` is the
    reader for whichever of the two is on.

    ``baked_list`` (``FUGAL_GATEWAY_SEALED=1``): the supplier connections and catalogue
    the price refresh reads, and miner supply, are refused unless the baked supplier list
    allows them. ``FUGAL_GATEWAY_SAYGM_ATTEST_S`` adds the SayGM attestation check as a job
    (the timer of the same name, as a loop)."""
    from fugal_gateway import control
    from fugal_gateway.ledger import Reconciler, Settler, SqliteJournal

    _require(journal_problem(config.journal_path))
    sb = _ledger(env)
    miners = MinerConfig.from_env(env) if miners is None else miners
    scfg = SealedConfig.from_env(env)
    if baked_list is not None:
        catalog = None
        if config.catalog_path:
            try:
                catalog = load_catalog(config.catalog_path)
            except (OSError, CatalogError) as e:
                raise ConfigError(f"the catalog is not usable ({type(e).__name__})") from None
        check_baked(
            baked_list,
            connections=_suppliers_doc(config)[0],
            catalog=catalog,
            miners=miners,
        )
    saygm_job = saygm_attest_job(config, scfg)
    e2ee_job = venice_e2ee_attest_job(config, scfg)
    if miners.registry_port == config.port:
        raise ConfigError(
            "FUGAL_GATEWAY_REGISTRY_PORT is the buyer API's port: the control process "
            "(/health, and the registry API with miner supply on) needs a listener of its own"
        )
    seam_chain = getattr(seams, "chain", None)
    client = http or httpclient.shared_client("supabase", sb.timeout_s, config.max_in_flight)
    billing = one_billing(
        SupabaseBilling(
            client, sb, settle_detail=config.settle_detail, usage_detail=config.usage_detail
        )
    )
    # Credits (off by default): replayed hotkey and stake-tier rows settle as they opened.
    billing = credit_wiring.control_billing(
        env, client, sb, billing, shared_chain=miners.enabled or seam_chain is not None
    )
    journal = SqliteJournal(config.journal_path, open_deadline_s=config.open_deadline_s)
    settler = Settler(journal, billing)
    reconciler = Reconciler(journal, settler)
    jobs = JobRunner(
        [
            PeriodicJob(
                "reconcile", config.reconcile_interval_s, reconciler.run_once, run_at_start=True
            )
        ]
    )
    if saygm_job is not None:
        jobs.register(saygm_job)
    if e2ee_job is not None:
        jobs.register(e2ee_job)
    miner_control = None
    if miners.enabled:
        try:
            miner_control = _miner_control(config, miners, env, journal, seams)
        except BaseException:
            journal.close()
            raise
        for job in miner_control.jobs():
            jobs.register(job)
    ctx = ControlContext(
        config=config,
        env=env,
        http=client,
        billing=billing,
        journal=journal,
        settler=settler,
        reconciler=reconciler,
        jobs=jobs,
        miners=miner_control,
        # The miner side's reader, the very instance its jobs use; else a test's; else
        # none, and a credit job that needs one connects it (handlers/credits.py).
        chain=miner_control.chain if miner_control is not None else seam_chain,
        listen_host=miners.registry_host,
        listen_port=miners.registry_port,
    )
    try:
        for factory in job_factories():
            for job in factory(ctx):
                jobs.register(job)
    except BaseException:
        if miner_control is not None:
            miner_control.close()
        journal.close()
        raise
    ctx.app = control.control_app(
        miner_control, jobs, reconciler, extra=lambda: credit_wiring.control_health(ctx)
    )
    if miner_control is not None:
        miner_control.app = ctx.app
    return ctx


class AttestationNotVerified(RuntimeError):
    """SayGM's attestation did not verify this round (its reason is logged); the job's
    ``last_error`` in the control /health says so until a round passes."""


def saygm_attest_job(
    config: GatewayConfig,
    scfg: SealedConfig,
    *,
    blocks: Any = None,
    pccs_url: str | None = None,
    client: Any = None,
) -> PeriodicJob | None:
    """The SayGM attestation check as a control job (``fugal-gateway-saygm-attest.timer``
    as a loop), or None while ``FUGAL_GATEWAY_SAYGM_ATTEST_S`` is 0. Each round fetches
    SayGM's public attestation (free, keyless), verifies it against
    ``FUGAL_GATEWAY_SAYGM_APPROVED`` and writes ``FUGAL_GATEWAY_SUPPLIER_ATTESTATION``,
    the file serve reads, exactly as ``python -m fugal_gateway.attest.saygm refresh`` does.
    ``blocks``, ``pccs_url`` and ``client`` are for tests (default: the subnet's quote
    verifier, which must be installed, and its PCCS)."""
    if scfg.saygm_attest_s <= 0:
        return None
    from fugal_gateway.attest import saygm

    if not config.saygm_attestation_path:
        raise ConfigError(
            "FUGAL_GATEWAY_SAYGM_ATTEST_S is on: set FUGAL_GATEWAY_SUPPLIER_ATTESTATION (the "
            "status file it writes and serve reads)"
        )
    try:
        approved = saygm.load_approved(scfg.saygm_approved)
        blocks = saygm.load_blocks() if blocks is None else blocks
        pccs = pccs_url or saygm.default_pccs_url()
    except saygm.AttestationConfigError as e:
        raise ConfigError(f"the SayGM attestation check cannot start: {e}") from None

    async def run() -> None:
        v = await saygm.refresh(
            approved=approved,
            status_path=config.saygm_attestation_path,
            blocks=blocks,
            pccs_url=pccs,
            client=client,
        )
        if not v.ok:
            raise AttestationNotVerified(v.reason)

    return PeriodicJob("saygm-attest", scfg.saygm_attest_s, run, run_at_start=True)


def venice_e2ee_attest_job(
    config: GatewayConfig,
    scfg: SealedConfig,
    *,
    blocks: Any = None,
    pccs_url: str | None = None,
    client: Any = None,
) -> PeriodicJob | None:
    """The attestation check of Venice's ``e2ee-*`` models as a control job, or None while
    ``FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S`` is 0. Each round asks Venice for every such model
    the catalogue routes (``attest.venice_e2ee.refresh``: a fresh nonce each, with Venice's
    key, read like the price refresh reads it: the sealed bundle, else its key file),
    verifies it and writes ``FUGAL_GATEWAY_VENICE_E2EE_STATUS``, which serve reads. Free:
    the attestation endpoint is not billed. ``blocks``, ``pccs_url`` and ``client`` are for
    tests (default: the subnet's quote verifier, which must be installed, and its PCCS)."""
    if scfg.venice_e2ee_attest_s <= 0:
        return None
    from fugal_gateway import sealed_bundle
    from fugal_gateway.attest import saygm, venice_e2ee
    from fugal_gateway.suppliers.base import read_key_file

    if not config.venice_e2ee_status_path:
        raise ConfigError(
            "FUGAL_GATEWAY_VENICE_E2EE_ATTEST_S is on: set FUGAL_GATEWAY_VENICE_E2EE_STATUS "
            "(the status file it writes and serve reads)"
        )
    try:
        catalog = load_catalog(config.catalog_path)
    except (OSError, CatalogError) as e:
        raise ConfigError(f"the catalog is not usable ({type(e).__name__})") from None
    models = venice_e2ee.e2ee_models(catalog)
    if not models:
        log.info(
            "venice e2ee: the catalogue routes no %s* model; nothing to attest",
            venice_e2ee.MODEL_PREFIX,
        )
        return None
    entries, secrets_dir = _suppliers_doc(config)
    entry = next((e for e in entries if e.get("supplier_id") == venice_e2ee.SUPPLIER_ID), None)
    if entry is None:
        raise ConfigError("venice e2ee: the suppliers file has no venice entry")
    sid = venice_e2ee.SUPPLIER_ID
    name = entry.get("key_file")

    def read_key() -> str:
        sealed = sealed_bundle.supplier_key(sid)
        if sealed is not None:  # the bundle is the only source when it is installed
            return sealed
        if not isinstance(name, str):
            return os.environ.get(str(entry.get("key_env", "")), "").strip()
        path = name if os.path.isabs(name) else os.path.join(secrets_dir, name)
        return read_key_file(path, supplier_id=sid)

    try:
        blocks = saygm.load_blocks() if blocks is None else blocks
        pccs = pccs_url or saygm.default_pccs_url()
    except saygm.AttestationConfigError as e:
        raise ConfigError(f"the Venice E2EE attestation check cannot start: {e}") from None

    async def run() -> None:
        verdicts = await venice_e2ee.refresh(
            models,
            status_path=config.venice_e2ee_status_path,
            read_key=read_key,
            blocks=blocks,
            pccs_url=pccs,
            client=client,
        )
        bad = sorted(m for m, v in verdicts.items() if not v.ok)
        if bad:
            raise AttestationNotVerified("; ".join(f"{m}: {verdicts[m].reason}" for m in bad))

    return PeriodicJob("venice-e2ee-attest", scfg.venice_e2ee_attest_s, run, run_at_start=True)


async def run_control(
    ctx: ControlContext, stop: asyncio.Event | None = None, *, listen: bool | None = None
) -> None:
    """Run the control jobs until ``stop`` is set (SIGINT or SIGTERM when it is None).

    ``listen`` serves ``ctx.app`` on the control port for as long as the jobs run; if the
    listener ends, so does the process. ``fugal-gateway control`` always listens. Left at
    None, it listens when miner supply is on (the registry API cannot be left out) and
    not otherwise, so code that drives the jobs directly opens no socket."""
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass
    if listen is None:
        listen = ctx.miners is not None
    try:
        if listen:
            from fugal_gateway import control

            ctx.listener = control.ControlListener(
                ctx.app,
                ctx.listen_host,
                ctx.listen_port,
                allow_hosts=ctx.config.allow_hosts,
                what="the registry API" if ctx.miners is not None else "the control /health",
            )
            await ctx.listener.start(stop)
        await ctx.jobs.run_forever(stop)
        await ctx.settler.drain(ctx.config.drain_timeout_s)
    finally:
        if ctx.listener is not None:
            await ctx.listener.stop()
        await ctx.aclose()


# --------------------------------------------------------------------------- commands


def _logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # httpx logs every request URL at INFO; a Supabase URL carries a key hash in its query.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _prepare(env: MutableMapping[str, str], out: Any) -> GatewayConfig:
    mirrored = mirror_legacy_env(env)
    if mirrored:
        print(f"  legacy FUGU_* variables copied to: {', '.join(mirrored)}", file=out)
    config = GatewayConfig.from_env(env)
    _logging(config.log_level)
    return config


def state_gate_start(root: str, process: str, env: MutableMapping[str, str], out: Any) -> None:
    """The state carry-over's gate (carryover/gate.py): wait, parked, until this TD owns the
    state; then watch for a fence. For ``control``, a fresh start's first epoch becomes the
    finalizer's ``FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH`` unless the compose sets one."""
    from fugal_gateway.carryover import gate

    doc = gate.wait_until_live(root, process, out=out)
    first = doc.get("first_epoch")
    if process == "control" and first is not None:
        if not (env.get("FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH") or "").strip():
            env["FUGAL_GATEWAY_FINALIZER_FIRST_EPOCH"] = str(int(first))
            print(f"  carryover: fresh start, the finalizer begins at epoch {first}", file=out)
    print(f"  carryover gate: this TD owns the state ({doc.get('state')}); watching", file=out)
    gate.FenceWatch(root).start()


def cmd_serve(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    config = _prepare(env, out)
    # The sealed box first (off by default): the secrets must be in place before anything
    # below reads one.
    scfg, baked_list = sealed_start(env, "gateway", out)
    limit = config.rate_limit_per_min if args.rate_limit is None else args.rate_limit
    config = replace(
        config,
        host=args.host or config.host,
        port=args.port or config.port,
        rate_limit_per_min=limit,
        cors_origins=tuple(dict.fromkeys([*config.cors_origins, *(args.cors_origin or [])])),
        allow_hosts=tuple(dict.fromkeys([*config.allow_hosts, *(args.allow_host or [])])),
    )
    # Cheap checks first, so a missing file is reported before the router is loaded.
    _require(single_process_problem(config, env))
    _require(journal_problem(config.journal_path))
    if not config.catalog_path:
        raise ConfigError("FUGAL_GATEWAY_CATALOG is not set: name the product catalog file")
    _ledger(env)
    credits_cfg = CreditsConfig.from_env(env)
    credits_cfg.check(PROCESS_SERVE)  # credits: refuse before the router loads
    miners = MinerConfig.from_env(env)
    if miners.enabled:
        _require(miner_dir_problem(miners.state_dir))
    _require(pinned_head.pinned_problem(env))
    pinned = bool(scfg.pinned_head)
    if not pinned:
        _require(head_reload_problem(scfg, env))
    started = None
    cap = pinned_head.apply_cap(env)  # fugal-core refuses a head fit under another cap
    if pinned:
        picker = load_pinned_router(env)
    elif scfg.head_reload_s > 0:
        picker, started = load_router_with_fallback(env, env["FUGAL_HEAD_POINTER"].strip())
        if started is not None and started.problem:
            print(f"  WARNING: {started.problem}", file=out)
    else:
        picker = load_router(env)
    _require(pinned_head.cap_problem(dict(picker.identity or {}), cap))
    if pinned:
        try:
            pinned_head.write_served(scfg.served_record, picker.identity)
        except OSError as e:
            raise ConfigError(
                f"FUGAL_GATEWAY_SERVED_RECORD could not be written ({type(e).__name__})"
            ) from None
    gw = build_gateway(config, env, picker=picker, miners=miners, baked_list=baked_list)
    try:
        gw.sealed = build_sealed_serving(gw, scfg, baked_list, env, started=started)
    except BaseException:
        asyncio.run(gw.aclose())
        raise
    # The public promise "never more than the official price" (2026-12-05): a build that
    # would bill any route above it refuses to start unless the operator says so explicitly.
    uncapped = uncapped_routes(gw.catalog.routes, gw.catalog.products, gw.pricing)
    if uncapped and (env.get(ALLOW_UNCAPPED_ENV) or "").strip() != "1":
        asyncio.run(gw.aclose())
        raise ConfigError(uncapped_problem(uncapped))
    gw.price_cap = not uncapped

    sealed_key = sealed_bundle.supplier_key(PINNED_SUPPLIER_ID)
    key_set = bool(
        (env.get(config.openrouter_key_env) or "").strip() if sealed_key is None else sealed_key
    )
    identity = dict(picker.identity or {})
    print(f"Fugal gateway on http://{config.host}:{config.port}", file=out)
    print(
        f"  router: head {str(identity.get('head_sha256'))[:12]} source={identity.get('source')}",
        file=out,
    )
    print(
        f"  catalog {gw.catalog.version}: {len(gw.catalog.products)} products, "
        f"{len(gw.catalog.routes)} routes; suppliers: {', '.join(sorted(gw.suppliers))}",
        file=out,
    )
    where = (
        "from the sealed bundle"
        if sealed_key is not None
        else f"variable {config.openrouter_key_env}"
    )
    print(
        f"  OpenRouter key {where}: "
        f"{'set' if key_set else 'NOT SET (answers will fail; /v1/route still works)'}",
        file=out,
    )
    if gw.sealed is not None:
        parts = []
        if gw.sealed.files is not None:
            parts.append(
                "serves "
                + " and ".join(
                    p for p, on in (("/live", scfg.live_dir), ("/ledger", scfg.ledger_dir)) if on
                )
            )
        if gw.sealed.ops is not None:
            parts.append("operator view /ops/v1 (token)")
        if gw.sealed.reloader is not None:
            parts.append(
                f"head reload every {scfg.head_reload_s:g} s from {gw.sealed.reloader.pointer_path}"
            )
        if parts:
            print(f"  sealed parts: {'; '.join(parts)}", file=out)
    print(
        f"  parity records: {config.parity_dir or 'none (fugal/auto stays on the pinned call)'}",
        file=out,
    )
    print(
        f"  exposure: one serving process; running answers per account free "
        f"{config.max_running_free} / paid {config.max_running_paid} / paid, never bought "
        f"credit {config.max_running_unpurchased}; free max_tokens "
        f"{config.free_max_tokens}; trusted proxies {', '.join(config.trusted_proxies)}",
        file=out,
    )
    print(
        f"  journal {config.journal_path}; reconciler in this process: "
        f"{'yes' if config.reconcile_in_serve else 'no (run `fugal-gateway control`)'}",
        file=out,
    )
    if gw.miners is not None:
        print(
            f"  miner supply: ON. Snapshot {miners.snapshot_path} (refused when older than "
            f"{miners.snapshot_max_age_s} s); provider wires from "
            f"{miners.upstreams_path or 'the default (every provider OpenAI-shaped)'}",
            file=out,
        )
        if miners.allow_private:
            print(
                "  miner supply: PRIVATE relay addresses allowed (rehearsal setting; "
                "never on the real site)",
                file=out,
            )
    for name, why in RETIRED_ENV.items():
        if (env.get(name) or "").strip():
            print(f"  note: {name} is set and is ignored: {why}", file=out)
    loop, parser = server_speed()
    print(
        f"  server: event loop {loop}, HTTP parser {parser}; at most {config.max_in_flight} "
        "requests in flight (FUGAL_GATEWAY_MAX_IN_FLIGHT)",
        file=out,
    )
    if gw.credits is not None:  # credits
        for line in gw.credits.describe():
            print(f"  {line}", file=out)
    for line in netuid_notes(miners, credits_cfg, PROCESS_SERVE):
        print(f"  {line}", file=out)
    if args.check:
        asyncio.run(gw.aclose())
        print("  check only: configuration is usable; not listening", file=out)
        return 0

    import uvicorn

    # workers=1 always: the exposure accounts are this process's memory. loop and http
    # "auto": uvloop and httptools when installed (pyproject), else asyncio and h11.
    uvicorn.run(
        build_app(gw),
        host=config.host,
        port=config.port,
        log_level="warning",
        workers=1,
        loop="auto",
        http="auto",
    )
    return 0


def cmd_control(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    config = _prepare(env, out)
    _scfg, baked_list = sealed_start(env, "control", out)  # off by default
    ctx = build_control(config, env, baked_list=baked_list)
    names = ", ".join(j.name for j in ctx.jobs.jobs)
    print(f"Fugal gateway control: journal {config.journal_path}; jobs: {names}", file=out)
    if ctx.miners is not None:
        _print_miner_control(ctx.miners, out)
    else:
        print(
            f"  control /health on http://{ctx.listen_host}:{ctx.listen_port} (read it on "
            "the box; do not proxy it)",
            file=out,
        )
    if ctx.listen_host not in LOOPBACK:
        print(
            f"  note: the control listener is bound to {ctx.listen_host}, not loopback: its "
            "/health is reachable there and the Host check is off",
            file=out,
        )
    for line in credit_wiring.describe_control(env, shared_chain=ctx.chain is not None):
        print(f"  {line}", file=out)
    for line in netuid_notes(
        ctx.miners.miners if ctx.miners is not None else None,
        CreditsConfig.from_env(env),
        PROCESS_CONTROL,
    ):
        print(f"  {line}", file=out)
    if args.check:
        asyncio.run(ctx.aclose())
        print("  check only: configuration is usable; not running", file=out)
        return 0
    asyncio.run(run_control(ctx, listen=True))  # the control process always serves /health
    return 0


def netuid_notes(miners: MinerConfig | None, credits: CreditsConfig, process: str) -> list[str]:
    """A line when the features that are on in this process name different subnets. Each
    has its own netuid variable; one gateway serving two subnets is almost always a
    variable left at its default, so it is said out loud. Not a refusal."""
    named: dict[str, int] = {}
    if miners is not None and miners.enabled:
        named["FUGAL_GATEWAY_NETUID (miner supply)"] = miners.netuid
    gamma = credits.hotkey.gamma if process == PROCESS_SERVE else credits.gamma_reader.gamma
    if gamma is not None and gamma.enabled:
        named["FUGAL_NETUID (gamma)"] = gamma.netuid
    if process == PROCESS_CONTROL and credits.grants.enabled:
        named["FUGAL_STAKE_NETUID (stake grants)"] = credits.grants.rules.netuid
    if len(set(named.values())) < 2:
        return []
    listed = ", ".join(f"{k}={v}" for k, v in named.items())
    return [f"note: these name DIFFERENT subnets: {listed}"]


def _print_miner_control(mc: Any, out: Any) -> None:
    """What the miner side of the control process was built with. Public values only."""
    m = mc.miners
    print(
        f"  registry API on http://{m.registry_host}:{m.registry_port} (put it behind the "
        f"reverse proxy on its own path); state in {m.state_dir}",
        file=out,
    )
    print(
        f"  chain: {m.chain} reader, network {m.chain_network}, genesis {mc.genesis[:18]}..., "
        f"netuid {m.netuid}, {mc.blocks_per_epoch} blocks per epoch",
        file=out,
    )
    fallbacks = ", ".join(m.chain_fallbacks()) or "none"
    print(
        f"  chain fallback (primary lags over {m.chain_max_lag_blocks} blocks or fails): "
        f"{fallbacks}",
        file=out,
    )
    if m.mock_attestation:
        print(
            "  attestation: MOCK. Relays are NOT verified as TDX. Rehearsals only; this "
            "chain is not mainnet",
            file=out,
        )
    else:
        print(f"  attestation: real (approved relay images from {m.approved_path})", file=out)
    print(
        f"  terms: version {mc.registry.terms.version}; ledger signing key id "
        f"{mc.signer.key_id}, public key {mc.signer.public_key_hex} (validators pin this)",
        file=out,
    )
    refused = ", ".join(m.refused_providers) or "none"
    print(f"  miner offers refused for providers: {refused}", file=out)
    if m.accepted_providers:
        accepted = ", ".join(m.accepted_providers)
        print(f"  miner offers accepted only for providers: {accepted}", file=out)
    entry = (
        "OPEN (every hotkey registered on the subnet counts as invited)"
        if m.open_entry
        else "by invitation"
    )
    denied = len(mc.registry.config.denied_hotkeys)
    print(f"  miner entry: {entry}; {denied} hotkey(s) on the deny list", file=out)
    where = m.ledger_dir or f"S3 bucket {m.ledger_s3_bucket} at {m.ledger_s3_endpoint}"
    print(f"  epoch ledger published to {where}", file=out)


# --------------------------------------------------------------------------- miners


def _hotkey(text: str) -> str:
    from fugal_gateway.chain.keys import KeyError_, ss58_decode

    try:
        ss58_decode(text)
    except KeyError_:
        raise ConfigError("that is not an SS58 address (a hotkey looks like 5Grw...)") from None
    return text


def cmd_miners(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """The operator's registry commands. Each opens the registry database for one short
    write or read; a running control process shares the file and sees the change."""
    from fugal_gateway import control
    from fugal_gateway.registry import RegistryStore

    miners = MinerConfig.from_env(env)
    if args.action == "sign-approved":
        from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError
        from fugal_gateway.registry import approved_doc

        try:
            signer = ArtifactSigner.from_file(args.key)
            entries = approved_doc.entries_file(args.entries)
            # S6: never approve what the subnet's validators would refuse.
            refused = approved_doc.not_accepted_by_validators(entries, args.network)
            if refused:
                raise approved_doc.ApprovedDocError(
                    f"{len(refused)} entr{'y is' if len(refused) == 1 else 'ies are'} not on "
                    f"the validators' relay list for {args.network}: {', '.join(refused)}"
                )
            doc = approved_doc.sign(
                signer,
                entries,
                args.issued_at if args.issued_at is not None else int(time.time()),
                args.note,
                network=args.network,
            )
        except (SigningKeyError, approved_doc.ApprovedDocError, OSError) as e:
            raise ConfigError(f"sign-approved: {e}") from None
        out.write(doc.decode())
        print(
            f"signed by key {signer.key_id}; public key (FUGAL_GATEWAY_RELAY_APPROVED_PUBKEY): "
            f"{signer.public_key_hex}",
            file=sys.stderr,
        )
        return 0
    if args.action == "supply":
        from fugal_gateway.registry import supply_switch

        _require(miner_dir_problem(miners.state_dir))
        path = miners.supply_off_path
        try:
            if args.state == "off":
                st = supply_switch.switch_off(path, args.reason or None)
            elif args.state == "on":
                st = supply_switch.switch_on(path)
            else:
                st = supply_switch.state(path)
        except ValueError as e:
            raise ConfigError(str(e)) from None
        print(f"miner supply: {st['supply'].upper()}", file=out)
        if st.get("reason"):
            print(f"  reason: {st['reason']}", file=out)
        return 0
    if args.action == "ledger-key":
        signer = control.build_signer(miners)
        print(f"ledger signing key: id {signer.key_id}", file=out)
        print(
            f"  public key (hex, pin this in the subnet release): {signer.public_key_hex}", file=out
        )
        return 0
    _require(miner_dir_problem(miners.state_dir))
    if args.action == "terms":
        if args.version is None and args.file is None:
            terms = control.load_terms(miners)
            print(f"current terms: version {terms.version}, sha256 {terms.text_sha256}", file=out)
            if terms.url:
                print(f"  url: {terms.url}", file=out)
            return 0
        if not args.version or not args.file:
            raise ConfigError("setting the terms needs both --version and --file")
        terms = control.set_terms(miners, args.version, args.file, url=args.url or "")
        print(
            f"terms set: version {terms.version}, sha256 {terms.text_sha256}. Workers of "
            "miners who have not signed this version stop being served until they register "
            "again",
            file=out,
        )
        return 0

    try:
        store = RegistryStore(miners.registry_db)
    except (RuntimeError, sqlite3.Error, OSError) as e:
        raise ConfigError(
            f"the registry database {miners.registry_db} cannot be opened ({type(e).__name__})"
        ) from None
    try:
        if args.action == "invite":
            store.invite(_hotkey(args.hotkey), int(time.time()))
            print(f"invited {args.hotkey}", file=out)
        elif args.action == "uninvite":
            miner = store.miner(_hotkey(args.hotkey))
            if miner is None or not miner.invited:
                print(f"{args.hotkey} is not on the invite list; nothing changed", file=out)
                return 0
            store.revoke_invite(args.hotkey)
            print(
                f"invite revoked for {args.hotkey}: its workers leave the next snapshot",
                file=out,
            )
        elif args.action in ("suspend", "unsuspend"):
            # An operator suspension is on the HOTKEY: a worker id changes with the
            # endpoint, so a suspended miner could otherwise come back under a new name.
            target = args.target
            worker = store.worker(target)
            hotkey = worker.hotkey if worker is not None else target
            if store.miner(hotkey) is None:
                raise ConfigError(f"there is no miner or worker {target!r} (see `miners list`)")
            suspend = args.action == "suspend"
            n = store.set_hotkey_suspended(
                hotkey, suspend, getattr(args, "note", "") or "", now=int(time.time())
            )
            via = f" (owner of worker {target})" if worker is not None else ""
            print(
                f"hotkey {hotkey}{via} suspended by operator: its {n} worker(s), and any it "
                "registers later, leave the next snapshot until `miners unsuspend`"
                if suspend
                else f"hotkey {hotkey}{via} un-suspended: its {n} worker(s) are back on probation",
                file=out,
            )
        else:  # list
            rows = store.miners()
            invited = sum(1 for m in rows if m.invited)
            print(f"miners: {len(rows)} known, {invited} invited", file=out)
            for m in rows:
                op = "no"
                if m.admin_suspended:
                    op = "yes" + (f" ({m.admin_note})" if m.admin_note else "")
                print(
                    f"{m.hotkey} invited={'yes' if m.invited else 'no'} "
                    f"terms={m.accepted_terms_version or '-'} "
                    f"uid={'-' if m.uid is None else m.uid} "
                    f"operator_suspended={op}",
                    file=out,
                )
                for w in store.workers(m.hotkey):
                    # Two different suspensions: the operator's (the whole hotkey, until
                    # lifted) and the automatic health one (this worker, until it passes
                    # its checks again).
                    if w.admin_suspended:
                        suspended = "operator(hotkey)"
                    elif w.health_state == "suspended":
                        suspended = "health"
                    else:
                        suspended = "no"
                    print(
                        f"  {w.worker_id} {w.endpoint} attestation={w.attest_state} "
                        f"health={w.health_state} suspended={suspended} "
                        f"ok/fail={w.rel_ok}/{w.rel_fail}",
                        file=out,
                    )
                    for p in store.providers(w.worker_id):
                        # The provider-side logging state its relay attested
                        # (``enabled`` keeps the provider's routes off), and a bound
                        # target's host for a templated provider.
                        state = (p.logging or {}).get("state") or "unknown"
                        target = (p.target or {}).get("host")
                        print(
                            f"    {p.provider} slots={len(p.slots)} logging={state}"
                            + (f" target={target}" if target else ""),
                            file=out,
                        )
    finally:
        store.close()
    return 0


def unavailable_offers(miners: MinerConfig) -> dict[str, list[str]]:
    """``product id -> ["<worker> <provider>: <plain reason>"]`` for offered models that
    failed their own check, read from the control process's registry (for the board)."""
    from fugal_gateway.registry.probes import PLAIN_REASONS
    from fugal_gateway.registry.store import HEALTHY, RegistryStore

    out: dict[str, list[str]] = {}
    try:
        store = RegistryStore(miners.registry_db)
    except Exception:  # no registry yet: nothing to show
        return out
    try:
        for w in store.workers():
            for (provider, product), row in store.model_checks(w.worker_id).items():
                if row["state"] == HEALTHY:
                    continue
                reason = PLAIN_REASONS.get(row["reason"], row["reason"] or "checking")
                out.setdefault(product, []).append(f"{w.worker_id} {provider}: {reason}")
    finally:
        store.close()
    return out


def live_route_marks(port: int, timeout_s: float = 5.0) -> dict[str, list[str]] | None:
    """The running gateway's ``routes_out`` (circuit marks) from its operator ``/health``
    on this box, or None when it cannot be read."""
    import urllib.request

    try:
        with urllib.request.urlopen(  # noqa: S310 - a fixed loopback URL
            f"http://127.0.0.1:{port}/health", timeout=timeout_s
        ) as resp:
            doc = json.loads(resp.read(1_000_000))
        marks = doc.get("routes_out") if isinstance(doc, dict) else None
        if isinstance(marks, dict):
            keys = ("open", "saturated", "suppliers_open")
            return {k: [str(x) for x in marks.get(k) or []] for k in keys}
    except Exception:  # noqa: BLE001 - not running, or not reachable: unknown
        return None
    return None


def parse_env_file(text: str) -> dict[str, str]:
    """``KEY=value`` lines as systemd's ``EnvironmentFile`` reads them (comments, blank
    lines and surrounding quotes allowed)."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def unit_environment(unit: str, run: Callable[..., Any] | None = None) -> dict[str, str]:
    """The environment a systemd unit starts with: its ``Environment=`` lines (drop-ins
    included, as ``systemctl show`` merges them), then its ``EnvironmentFile=`` files, which
    override them as systemd does. Needs root to read the files. Values are never printed."""
    import shlex
    import subprocess

    run = run or subprocess.run

    def show(prop: str) -> str:
        r = run(
            ["systemctl", "show", unit, "-p", prop, "--value"],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode != 0:
            raise ConfigError(f"systemctl show {unit} failed (exit {r.returncode})")
        return r.stdout

    env: dict[str, str] = {}
    for item in shlex.split(show("Environment")):
        key, sep, value = item.partition("=")
        if sep:
            env[key] = value
    for line in show("EnvironmentFiles").splitlines():
        path = line.split(" (", 1)[0].strip()
        if not path:
            continue
        optional = path.startswith("-")
        path = path.lstrip("-")
        try:
            env.update(parse_env_file(Path(path).read_text(encoding="utf-8")))
        except OSError as e:
            if not optional and "ignore_errors=yes" not in line:
                raise ConfigError(
                    f"cannot read {path} ({type(e).__name__}); run with sudo"
                ) from None
    if not env:
        raise ConfigError(f"unit {unit} sets no environment (is it installed?)")
    return env


def cmd_routes(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """The price board (``fugal_gateway.board``): every route for every product, from the
    same catalog, supplier connections, miner snapshot and selector ``serve`` builds. Sends
    nothing to any supplier. ``--from-unit`` takes the configuration from the serving
    unit itself, so an operator on the box gets exactly what the gateway runs with."""
    from fugal_gateway import board as price_board

    if args.from_unit:
        env = {**env, **unit_environment(args.from_unit)}
    mirror_legacy_env(env)
    config = GatewayConfig.from_env(env)
    if not config.catalog_path:
        raise ConfigError("FUGAL_GATEWAY_CATALOG is not set: name the product catalog file")
    try:
        catalog = load_catalog(config.catalog_path)
    except OSError as e:
        raise ConfigError(f"cannot read the catalog ({type(e).__name__})") from None
    except CatalogError as e:
        raise ConfigError(f"the catalog is not usable: {e}") from None
    try:
        pricing = PricingConfig.from_env(env)
    except PricingError as e:
        raise ConfigError(f"bad pricing configuration: {e}") from None
    states: list[SupplierState] = []
    suppliers = build_suppliers(
        catalog,
        *_suppliers_doc(config),
        openrouter_key_env=config.openrouter_key_env,
        states=states,
        prices=price_book(config, catalog),
        saygm_attestation_path=config.saygm_attestation_path,
        allow_unverified=config.allow_unverified_suppliers,
        zdr_state_path=zdr_state_file(config),
        prompt_counts=config.prompt_counts,
        openrouter_max_price=config.openrouter_max_price,
        venice_e2ee_status_path=config.venice_e2ee_status_path,
    )
    health = HealthRegistry()
    miners = MinerConfig.from_env(env)
    if miners.enabled:
        miner_supplier = build_miner_supplier(miners, health, catalog=catalog)
        suppliers[miner_supplier.supplier_id] = miner_supplier
    marks = None if args.offline else live_route_marks(config.port)
    if marks is not None:
        price_board.apply_marks(health, marks)
    # The board shows subsidized routes as selection would with the allowance open (it
    # cannot read the serving process's spend; its /health ``budget.subsidy`` says it).
    selector = make_selector(
        suppliers,
        NoParity(),
        health,
        pricing,
        router_vetted_supply=config.router_vetted_supply,
        subsidy=SubsidyBudget(config.subsidy_daily_pico),
        router_miner_supply=config.router_miner_supply,
        catalog=catalog,
    )
    demand = demand_file_from_env(env)  # the u serve would use now (rule 2); off: none
    boards = price_board.build_board(
        catalog,
        selector,
        pricing,
        unavailable=unavailable_offers(miners) if miners.enabled else None,
        demand_u_ppb=0 if demand is None else demand.u_ppb(),
    )
    if args.json:
        doc = {
            "catalog_sha256": catalog.sha256,
            "live_marks": marks is not None,
            "miner_supply": miners.enabled,
            "suppliers": [dict(st.__dict__) for st in states],
            "products": price_board.board_json(boards),
        }
        print(json.dumps(doc, indent=1), file=out)
        return 0
    header = [
        f"Price board: catalog {catalog.sha256[:12]}, prices in USD per million tokens.",
        "Buyer prices are for a paid request (the free tier pays nothing and never uses miners).",
        "Selection orders by the buyer's expected charge for 1M input + 1M output tokens.",
        "live circuit marks: "
        + (
            "read from the running gateway"
            if marks is not None
            else "unknown (gateway not reachable on this box): every route shown as healthy"
        ),
        "miner supply: "
        + (
            "on (from the registry snapshot); a miner route serves only paid requests that "
            "hold a reservation"
            if miners.enabled
            else "off"
        ),
    ]
    for st in states:
        header.append(
            f"supplier {st.supplier_id} ({st.cls}, needs "
            f"{tier_needed(SupplierClass(st.cls)).value}): "
            + ("on" if st.enabled else f"off: {st.reason}")
            + ("" if st.verified else "; wire not yet run against the real API")
        )
    print(price_board.board_text(boards, header), file=out, end="")
    return 0


def cmd_prices(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """``fugal-gateway prices show|confirm <route>``: the operator's hand on the price
    refresh's state file (``FUGAL_GATEWAY_PRICES``). ``confirm`` is how a price that drifted
    past the total bound (or moved too far in one step) is accepted, and how a new baseline
    is set; a running control process sees it at its next pass."""
    mirror_legacy_env(env)
    config = GatewayConfig.from_env(env)
    if not config.prices_path:
        raise ConfigError("FUGAL_GATEWAY_PRICES is not set: name the price state file")
    try:
        if args.action == "show":
            print(json.dumps(pricefeed.read_state(config.prices_path), indent=1), file=out)
            return 0
        print(pricefeed.confirm(config.prices_path, args.route_id), file=out)
    except pricefeed.PriceSourceError as e:
        raise ConfigError(str(e)) from None
    return 0


def cmd_supplier_test(
    args: argparse.Namespace,
    env: MutableMapping[str, str],
    out: Any,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """``fugal-gateway supplier-test <name>``: the few-cent checks a supplier must pass
    before it is enabled (``supplier_test``). Spends money: refuses without ``--yes``."""
    from fugal_gateway import supplier_test

    mirror_legacy_env(env)
    config = GatewayConfig.from_env(env)
    if not config.catalog_path:
        raise ConfigError("FUGAL_GATEWAY_CATALOG is not set: name the product catalog file")
    try:
        catalog = load_catalog(config.catalog_path)
    except (OSError, CatalogError) as e:
        raise ConfigError(f"the catalog is not usable ({type(e).__name__})") from None
    entries, secrets_dir = _suppliers_doc(config)
    return supplier_test.run(
        catalog,
        entries,
        secrets_dir,
        name=args.name,
        model=args.model,
        yes=args.yes,
        out=out,
        transport=transport,
        with_fields=_with_fields(getattr(args, "with_fields", None) or []),
        all_routes=bool(getattr(args, "all_routes", False)),
    )


def _with_fields(items: Sequence[str]) -> dict[str, Any]:
    """``--with KEY=JSON`` options as a mapping; a malformed one is a ``ConfigError``."""
    out: dict[str, Any] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise ConfigError(f"--with takes KEY=JSON, got {item!r}")
        try:
            out[key.strip()] = json.loads(value)
        except ValueError:
            raise ConfigError(f"--with {key.strip()}: the value is not JSON") from None
    return out


def cmd_env(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    print("Gateway variables:", file=out)
    for name, what in GATEWAY_ENV.items():
        print(f"  {name}: {what}", file=out)
    print("Carried over from the old server and the other packages:", file=out)
    for name, what in INHERITED_ENV.items():
        print(f"  {name}: {what}", file=out)
    print(f"Read by the router itself (serve only): {ROUTER_ENV}", file=out)
    print(
        f"`control` reads only: {', '.join(CONTROL_ENV)}, the FUGU_* mirrors, and for its "
        f"/health listener {', '.join(CONTROL_LISTENER_ENV)} (and FUGAL_GATEWAY_PORT, which "
        "its own port must differ from)",
        file=out,
    )
    print(
        "Miner supply (off by default; docs/MINERS_OPERATIONS.md). With it on, `control` "
        "also reads FUGAL_GATEWAY_CATALOG and FUGAL_GATEWAY_HOST. The control listener and "
        "the chain variables in this list are read with miner supply off too:",
        file=out,
    )
    for name, what in MINER_ENV.items():
        print(f"  {name}: {what}", file=out)
    print(
        "Stake credits and gamma payments (all off by default; serve and control; "
        "docs/CREDITS_OPERATIONS.md). They read the chain named by FUGAL_GATEWAY_CHAIN_NETWORK "
        "above:",
        file=out,
    )
    for name, what in CREDITS_ENV.items():
        print(f"  {name}: {what}", file=out)
    print(
        "The sealed gateway (all off or unset by default; docs/SEALED_GATEWAY_DESIGN.md):",
        file=out,
    )
    for name, what in SEALED_ENV.items():
        print(f"  {name}: {what}", file=out)
    print("Read by the old server, ignored here:", file=out)
    for name, why in RETIRED_ENV.items():
        print(f"  {name}: {why}", file=out)
    return 0


def cmd_follow(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """The head follower as a loop (follow_loop.py): the sealed box's ``follow`` container."""
    import threading

    from fugal_gateway import follow_loop, opsview

    _require(pinned_head.follow_refused(env))
    logging.basicConfig(level=logging.INFO, format=opsview.LOG_FORMAT)
    try:
        loop = follow_loop.from_env(env)
    except ValueError as e:
        raise ConfigError(str(e)) from None
    log_dir = (env.get("FUGAL_GATEWAY_OPS_LOG_DIR") or "").strip()
    if log_dir:
        try:
            opsview.install_log_view(log_dir, "follow")
        except (OSError, ValueError) as e:
            raise ConfigError(f"FUGAL_GATEWAY_OPS_LOG_DIR: {type(e).__name__}") from None
    print(
        f"Fugal head follower loop: every {loop.every_s:g} s, heads {loop.heads_dir}; HOLD, "
        "resume and rollback through the operator view",
        file=out,
    )
    if args.once:
        loop.tick()
        return 0
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    loop.run_forever(stop)
    return 0


def cmd_attest(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """The ``attest`` container: /attestation and the provisioning port (attest/service.py),
    configured only by its FUGAL_ATTEST_* variables from the measured compose."""
    from fugal_gateway.attest import service

    return service.main(["--check"] if args.check else [], env)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fugal-gateway", description="Fugal inference gateway")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="run the public gateway")
    s.add_argument("--host", default=None, help="bind address (FUGAL_GATEWAY_HOST)")
    s.add_argument("--port", type=int, default=None, help="port (FUGAL_GATEWAY_PORT, 8090)")
    s.add_argument(
        "--rate-limit",
        type=int,
        default=None,
        help="answers per minute for an account only the free tier serves "
        "(FUGAL_GATEWAY_RATE_LIMIT, default 6); paying accounts: FUGAL_GATEWAY_RATE_LIMIT_PAID, "
        "_NEW",
    )
    s.add_argument("--cors-origin", action="append", metavar="ORIGIN", help="repeatable")
    s.add_argument("--allow-host", action="append", metavar="HOST", help="repeatable")
    s.add_argument("--check", action="store_true", help="build everything, then exit")
    c = sub.add_parser("control", help="run the reconciler and the periodic jobs")
    c.add_argument("--check", action="store_true", help="build everything, then exit")
    fo = sub.add_parser("follow", help="the head follower as a loop (sealed box)")
    fo.add_argument("--once", action="store_true", help="one tick, then exit")
    at = sub.add_parser("attest", help="/attestation and the provisioning port (sealed box)")
    at.add_argument("--check", action="store_true", help="build everything, then exit")
    sub.add_parser("env", help="list the environment variables that are read")
    r = sub.add_parser(
        "routes", help="the price board: every route per product and which one selection picks"
    )
    r.add_argument("--json", action="store_true", help="JSON instead of a text table")
    r.add_argument(
        "--offline", action="store_true", help="do not read live circuit marks from /health"
    )
    r.add_argument(
        "--from-unit",
        metavar="UNIT",
        default=None,
        help="read the configuration from a systemd unit's environment, e.g. "
        "fugal-gateway.service (run with sudo)",
    )
    sub.add_parser(
        "check", help="one external check of the running gateway (see fugal_gateway/check.py)"
    )
    pr = sub.add_parser("prices", help="the refreshed prices: show them, confirm a baseline")
    pr_actions = pr.add_subparsers(dest="action", required=True)
    pr_actions.add_parser("show", help="print the price state file")
    pc = pr_actions.add_parser(
        "confirm",
        help="accept a route's held price (if any) and make its price the new baseline",
    )
    pc.add_argument("route_id", help="the catalog route id")
    st = sub.add_parser(
        "supplier-test",
        help="the few-cent checks a supplier must pass before it is enabled (spends money)",
    )
    st.add_argument("name", help="the supplier id in the suppliers file")
    st.add_argument("--model", default=None, help="the catalog product to ask for")
    st.add_argument(
        "--yes", action="store_true", help="spend the estimated amount (printed without it)"
    )
    st.add_argument(
        "--all",
        dest="all_routes",
        action="store_true",
        help="one tiny streamed call on EVERY catalog route of the supplier (model ids, cost)",
    )
    st.add_argument(
        "--with",
        dest="with_fields",
        action="append",
        metavar="KEY=JSON",
        help="add a buyer parameter to both calls (re-verifies a catalog capability row)",
    )
    z = sub.add_parser(
        "zdr-refuted", help="suppliers whose receipt refuted zero retention: show, or clear one"
    )
    z_actions = z.add_subparsers(dest="action", required=True)
    z_actions.add_parser("show", help="print the state file")
    zc = z_actions.add_parser("clear", help="let one supplier back into Zero retention")
    zc.add_argument("supplier", help="the supplier id")
    m = sub.add_parser("miners", help="operate the miner registry (invite, terms, suspend)")
    actions = m.add_subparsers(dest="action", required=True)
    for name, text in (
        ("invite", "put a hotkey on the invite list"),
        ("uninvite", "take a hotkey off the invite list"),
    ):
        a = actions.add_parser(name, help=text)
        a.add_argument("hotkey", help="the miner's hotkey (SS58)")
    t = actions.add_parser("terms", help="show the current miner terms, or set them")
    t.add_argument("--version", default=None, help="the new current version label")
    t.add_argument("--file", default=None, help="the text miners agree to (kept as bytes)")
    t.add_argument("--url", default=None, help="where miners can read the text (optional)")
    actions.add_parser("list", help="list miners and their workers")
    sus = actions.add_parser(
        "suspend",
        help="stop serving a miner: every worker of the hotkey, now and later, until lifted",
    )
    sus.add_argument("target", help="the miner's hotkey (SS58), or one of its worker ids")
    sus.add_argument("--note", default="", help="why (kept with the hotkey; 200 chars)")
    uns = actions.add_parser(
        "unsuspend", help="lift a hotkey's suspension; its workers prove themselves again"
    )
    uns.add_argument("target", help="the miner's hotkey (SS58), or one of its worker ids")
    actions.add_parser("ledger-key", help="show the ledger signing key's id and public key")
    sa = actions.add_parser(
        "sign-approved",
        help="sign an approved relay list (D7) for POST /ops/v1/miners/approved",
    )
    sa.add_argument("--key", required=True, help="the approval key file (ed25519; offline)")
    sa.add_argument("--entries", required=True, help="one <base>:<compose hash> per line")
    sa.add_argument("--issued-at", type=int, default=None, help="Unix seconds (default now)")
    sa.add_argument("--note", default="", help="why (kept in the document; 500 chars)")
    sa.add_argument(
        "--network", default="finney", choices=("finney", "test"), help="the list's network"
    )
    sup = actions.add_parser(
        "supply", help="the miner-supply kill switch: show it, or turn supply off or on"
    )
    sup.add_argument("state", nargs="?", choices=("on", "off"), default=None)
    sup.add_argument("--reason", default="", help="why (kept in the switch file; 200 chars)")
    co = sub.add_parser(
        "carryover",
        help="the state carry-over's offline tools (docs/SEALED_STATE_CARRYOVER.md)",
    )
    co_actions = co.add_subparsers(dest="action", required=True)
    pk = co_actions.add_parser(
        "pubkey", help="print the peers key's public half (FUGAL_ATTEST_PEERS_PUBKEY)"
    )
    pk.add_argument("--key", required=True, help="the peers key file (ed25519; offline)")
    sp = co_actions.add_parser(
        "sign-peers",
        help="sign the list of gateway images that may hand state to or take it from a TD",
    )
    sp.add_argument("--key", required=True, help="the peers key file (ed25519; offline)")
    sp.add_argument("--entries", required=True, help="one <base>:<gateway compose hash> per line")
    sp.add_argument("--days", type=int, default=7, help="valid for this many days (max 30)")
    sp.add_argument("--issued-at", type=int, default=None, help="Unix seconds (default now)")
    sp.add_argument("--note", default="", help="why (kept in the document; 500 chars)")
    sp.add_argument(
        "--network", default="finney", choices=("finney", "test"), help="the list's network"
    )
    return p


def cmd_carryover(args: argparse.Namespace, env: MutableMapping[str, str], out: Any) -> int:
    """Offline: the peers key's public half, and signed peers lists. Nothing contacts a TD;
    the operator PUTs the list to /carryover/peers on both TDs."""
    from fugal_gateway.carryover import peers
    from fugal_gateway.finalizer.sign import ArtifactSigner, SigningKeyError
    from fugal_gateway.registry import approved_doc

    try:
        signer = ArtifactSigner.from_file(args.key)
        if args.action == "pubkey":
            print(signer.public_key_hex, file=out)
            return 0
        entries = approved_doc.entries_file(args.entries)
        issued = args.issued_at if args.issued_at is not None else int(time.time())
        doc = peers.sign(
            signer,
            entries,
            issued,
            issued + args.days * 86400,
            note=args.note,
            network=args.network,
        )
    except (SigningKeyError, peers.PeersError, approved_doc.ApprovedDocError, OSError) as e:
        raise ConfigError(f"carryover {args.action}: {e}") from None
    out.write(doc.decode())
    print(
        f"signed by key {signer.key_id}; public key (FUGAL_ATTEST_PEERS_PUBKEY): "
        f"{signer.public_key_hex}",
        file=sys.stderr,
    )
    return 0


COMMANDS = {
    "serve": cmd_serve,
    "control": cmd_control,
    "follow": cmd_follow,
    "attest": cmd_attest,
    "env": cmd_env,
    "miners": cmd_miners,
    "carryover": cmd_carryover,
    "routes": cmd_routes,
    "zdr-refuted": cmd_zdr_refuted,
    "supplier-test": cmd_supplier_test,
    "prices": cmd_prices,
}


def main(
    argv: list[str] | None = None,
    env: MutableMapping[str, str] | None = None,
    out: Any = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["check"]:  # its own options and exit codes (fugal_gateway/check.py)
        from fugal_gateway import check

        return check.run(argv[1:], None if env is None else dict(env), out=out)
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args, os.environ if env is None else env, out or sys.stdout)
    except ConfigError as e:
        print(f"fugal-gateway {args.command}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
