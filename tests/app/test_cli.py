"""``fugal-gateway serve`` and ``control``: configuration from the environment, the
start-up checks, the assembly, and the rule that starting up spends nothing."""

import asyncio
import json
import os
import sqlite3

import httpx
import pytest

from fugal_gateway import cli
from fugal_gateway.app import build_app
from fugal_gateway.catalog import load_catalog
from fugal_gateway.config import (
    GATEWAY_ENV,
    RETIRED_ENV,
    ConfigError,
    GatewayConfig,
    mirror_legacy_env,
    openrouter_key_env,
    parse_parity_keys,
)
from fugal_gateway.contracts.types import JournalOpen, PayTier, SupplierClass
from fugal_gateway.handlers import jobs as jobs_module
from fugal_gateway.handlers.jobs import PeriodicJob, register_job_factory
from fugal_gateway.ledger import SqliteJournal
from fugal_gateway.selection.parity import public_key_bytes
from tests.app.test_contract import OPERATOR_ONLY
from tests.fakes.supabase import ANON_KEY, BASE_URL, SERVICE_KEY, FakeSupabase
from tests.ledger.helpers import amounts
from tests.selection.helpers import TRUSTED, TRUSTED_ID
from tests.shape import assert_same_shape, load_fixture

from . import world as W


class Upstreams:
    """One transport for every supplier the CLI builds, routed by host."""

    def __init__(self):
        self.by_host = {
            "openrouter.ai": W.answering(cost_text="0.000412"),
            "cheaper.test": W.answering(cost_text=None),
            "host.test": W.answering(cost_text=None),
        }

    async def handler(self, request: httpx.Request) -> httpx.Response:
        return await self.by_host[request.url.host].handler(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @property
    def calls(self) -> int:
        return sum(u.calls for u in self.by_host.values())


@pytest.fixture
def files(tmp_path):
    (tmp_path / "catalog.json").write_text(json.dumps(W.catalog_doc()))
    (tmp_path / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    (tmp_path / "parity").mkdir()
    return tmp_path


@pytest.fixture
def env(files):
    return {
        "FUGAL_GATEWAY_JOURNAL": str(files / "journal.sqlite"),
        "FUGAL_GATEWAY_CATALOG": str(files / "catalog.json"),
        "FUGAL_GATEWAY_SUPPLIERS": str(files / "suppliers.json"),
        "FUGAL_GATEWAY_PARITY_DIR": str(files / "parity"),
        "FUGAL_GATEWAY_PARITY_KEYS": f"{TRUSTED_ID}={public_key_bytes(TRUSTED.public_key()).hex()}",
        "FUGAL_GATEWAY_RATE_LIMIT": "0",
        "FUGAL_GATEWAY_RECONCILE_S": "0.1",
        "FUGAL_SUPABASE_URL": BASE_URL,
        "FUGAL_SUPABASE_ANON_KEY": ANON_KEY,
        "FUGAL_SUPABASE_SERVICE_KEY": SERVICE_KEY,
        "FUGAL_FREE_DAILY_REQS": "10",
        "FUGAL_FREE_DAILY_USD": "0.02",
        # The owner's market pricing: serve refuses to start with any route billed above the
        # official price (2026-12-05) unless FUGAL_GATEWAY_ALLOW_UNCAPPED=1.
        "FUGAL_PRICING_POLICY": "aggregator=market",
    }


class Out:
    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


# --------------------------------------------------------------------------- config


def test_config_defaults_match_the_contract():
    cfg = GatewayConfig.from_env({})
    assert (cfg.host, cfg.port) == ("127.0.0.1", 8090)
    assert cfg.rate_limit_per_min == 6 and cfg.route_rate_limit_per_min == 12
    assert cfg.grace_s == 10.0 and cfg.open_deadline_s == 3600.0
    assert cfg.route_query_max_chars == 8000 and cfg.reconcile_in_serve is True
    assert cfg.openrouter_key_env == "OPENROUTER_API_KEY" and cfg.cors_origins == ()
    # An id the catalog does not list is refused (the owner's decision, 2026-12-05); "auto"
    # keeps the old server's behaviour (the router picks).
    assert cfg.unknown_model == "reject"
    assert (
        GatewayConfig.from_env({"FUGAL_GATEWAY_UNKNOWN_MODEL": " Reject "}).unknown_model
        == "reject"
    )
    assert GatewayConfig.from_env({"FUGAL_GATEWAY_UNKNOWN_MODEL": "auto"}).unknown_model == "auto"


def test_config_reads_only_declared_variables(env):
    class Spy(dict):
        asked = set()

        def get(self, key, default=None):
            self.asked.add(key)
            return super().get(key, default)

    spy = Spy(env)
    GatewayConfig.from_env(spy)
    undeclared = spy.asked - set(GATEWAY_ENV) - {"FUGAL_CORS_ORIGINS", "FUGAL_API_KEY"}
    assert undeclared == set()
    assert set(GATEWAY_ENV) <= spy.asked


def test_config_values_and_refusals(env):
    cfg = GatewayConfig.from_env(
        {
            **env,
            "FUGAL_GATEWAY_PORT": "9000",
            "FUGAL_CORS_ORIGINS": "https://fugalai.com, https://x.test",
            "FUGAL_GATEWAY_ALLOW_HOSTS": "fugalai.com",
            "FUGAL_GATEWAY_RECONCILE_IN_SERVE": "0",
            "FUGAL_GATEWAY_PARITY_MAX_AGE_S": "86400",
            "FUGAL_API_KEY": "sk-or-CANARY",
        }
    )
    assert cfg.port == 9000 and cfg.cors_origins == ("https://fugalai.com", "https://x.test")
    assert cfg.allow_hosts == ("fugalai.com",) and cfg.reconcile_in_serve is False
    assert cfg.parity_max_age_s == 86400.0 and cfg.openrouter_key_env == "FUGAL_API_KEY"
    assert "CANARY" not in repr(cfg)  # the name of the variable, never its value
    for bad in (
        {"FUGAL_GATEWAY_PORT": "eighty"},
        {"FUGAL_GATEWAY_PICK_TIMEOUT_S": "nan"},
        {"FUGAL_GATEWAY_PICK_TIMEOUT_S": "0"},
        {"FUGAL_GATEWAY_RECONCILE_IN_SERVE": "maybe"},
        {"FUGAL_GATEWAY_PARITY_KEYS": "justakey"},
        {"FUGAL_GATEWAY_PARITY_KEYS": "a=1,a=2"},
        {"FUGAL_GATEWAY_LOG_LEVEL": "LOUD"},
        {"FUGAL_GATEWAY_UNKNOWN_MODEL": "404"},
    ):
        with pytest.raises(ConfigError):
            GatewayConfig.from_env(bad)
    assert parse_parity_keys("a=11, b=22") == {"a": "11", "b": "22"}
    assert openrouter_key_env({"FUGAL_API_KEY": " "}) == "OPENROUTER_API_KEY"


def test_legacy_fugu_variables_are_mirrored_unless_the_new_name_is_set():
    e = {
        "FUGU_SUPABASE_URL": "old",
        "FUGU_BILL_MARGIN": "1.5",
        "FUGAL_BILL_MARGIN": "1.4",
        "X": "y",
    }
    assert mirror_legacy_env(e) == ["FUGAL_SUPABASE_URL"]
    assert e["FUGAL_SUPABASE_URL"] == "old" and e["FUGAL_BILL_MARGIN"] == "1.4"


# --------------------------------------------------------------------------- start-up checks


def test_journal_location_checks(tmp_path, monkeypatch):
    assert "FUGAL_GATEWAY_JOURNAL is not set" in cli.journal_problem("")
    assert "does not exist" in cli.journal_problem(str(tmp_path / "missing" / "j.sqlite"))
    assert cli.journal_problem(str(tmp_path / "j.sqlite")) is None
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 31, 1))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.31.1")
    assert "needs 3.37 or later" in cli.journal_problem(str(tmp_path / "j.sqlite"))


def test_the_journal_is_refused_on_a_network_or_9p_mount(tmp_path, monkeypatch):
    mounts = tmp_path / "mountinfo"
    mounts.write_text(
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "90 22 0:50 / /mnt/d rw,noatime - 9p drvfs rw,aname=drvfs\n"
        "91 22 0:51 / /srv/share rw - nfs4 server:/export rw\n"
        "92 22 0:52 / /mnt/with\\040space rw - cifs //server/share rw\n"
    )
    info = str(mounts)
    assert cli.filesystem_type(tmp_path.__class__("/var/lib/fugal"), info) == "ext4"
    assert cli.filesystem_type(tmp_path.__class__("/mnt/d/github/x"), info) == "9p"
    assert cli.filesystem_type(tmp_path.__class__("/srv/share"), info) == "nfs4"
    assert cli.filesystem_type(tmp_path.__class__("/mnt/with space/a"), info) == "cifs"
    assert cli.filesystem_type(tmp_path.__class__("/srv/shared-not"), info) == "ext4"
    assert cli.filesystem_type(tmp_path, str(tmp_path / "no-such-file")) is None
    monkeypatch.setattr(cli, "filesystem_type", lambda path: "9p")
    problem = cli.journal_problem(str(tmp_path / "j.sqlite"))
    assert "9p filesystem" in problem and "local disk" in problem


def test_serve_fails_with_a_sentence_not_a_traceback(env, capsys):
    out = Out()
    cases = [
        ({"FUGAL_GATEWAY_JOURNAL": ""}, "FUGAL_GATEWAY_JOURNAL is not set"),
        ({"FUGAL_GATEWAY_CATALOG": ""}, "FUGAL_GATEWAY_CATALOG is not set"),
        ({"FUGAL_SUPABASE_SERVICE_KEY": ""}, "FUGAL_SUPABASE_SERVICE_KEY must be set"),
        ({"FUGAL_GATEWAY_PORT": "x"}, "FUGAL_GATEWAY_PORT must be a whole number"),
    ]
    for change, message in cases:
        assert cli.main(["serve", "--check"], {**env, **change}, out) == 2
        err = capsys.readouterr().err
        assert message in err and "Traceback" not in err and SERVICE_KEY not in err


@pytest.mark.parametrize(
    "change, message",
    [
        ({"FUGAL_GATEWAY_PROCESSES": "2"}, "FUGAL_GATEWAY_PROCESSES is 2"),
        ({"WEB_CONCURRENCY": "4"}, "WEB_CONCURRENCY is '4'"),
    ],
)
def test_serve_check_refuses_a_configuration_with_more_than_one_serving_process(
    env, capsys, change, message
):
    # Reservations and running-request caps live in one process's memory.
    assert cli.main(["serve", "--check"], {**env, **change}, Out()) == 2
    err = capsys.readouterr().err
    assert message in err and "ONE process" in err and "Traceback" not in err
    # One is fine: the check gets as far as loading the router (absent here).
    assert cli.main(["serve", "--check"], {**env, "WEB_CONCURRENCY": "1"}, Out()) == 2
    assert "the router is not installed" in capsys.readouterr().err


def test_serve_says_clearly_when_the_router_is_not_installed(env, capsys):
    # This test environment has no fugal-core, exactly like a box where it was forgotten.
    assert cli.main(["serve", "--check"], dict(env), Out()) == 2
    err = capsys.readouterr().err
    assert "the router is not installed" in err and "fugal-core" in err
    assert "FUGAL_CORE_DIR" in err and "Traceback" not in err


def test_router_environment_is_checked_before_anything_is_imported(env, tmp_path):
    head = tmp_path / "head.npz"
    head.write_bytes(b"x")
    with pytest.raises(ConfigError, match="not a file"):
        cli.load_router({"FUGAL_CORE_HEAD": str(tmp_path / "missing.npz")})
    for name in ("FUGAL_PRICES", "FUGAL_LAMBDA", "FUGAL_MODELS"):
        with pytest.raises(ConfigError, match=name):
            cli.load_router({"FUGAL_CORE_HEAD": str(head), name: "1"})
    with pytest.raises(ConfigError, match="FUGAL_CORE_DIR has no fugal/router.py"):
        cli.load_router({"FUGAL_CORE_DIR": str(tmp_path)})
    e = {"FUGAL_CORE_HEAD": str(head)}
    with pytest.raises(ConfigError, match="not installed"):
        cli.load_router(e)
    assert e["FUGAL_HEAD"] == str(head)  # handed to fugal-core under the name it reads


def test_env_command_lists_every_variable(env):
    out = Out()
    assert cli.main(["env"], {}, out) == 0
    for name in [*GATEWAY_ENV, *cli.INHERITED_ENV, *RETIRED_ENV, *cli.CONTROL_ENV]:
        assert name in out.text
    assert "FUGAL_HEAD" in out.text


def test_a_subcommand_is_required():
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 2


# --------------------------------------------------------------------------- suppliers


def test_suppliers_are_built_from_the_catalogs_routes(files):
    catalog = load_catalog(files / "catalog.json")
    built = cli.build_suppliers(
        catalog, cli.read_suppliers_file(str(files / "suppliers.json")), openrouter_key_env="K"
    )
    assert sorted(built) == ["cheaper", "host", "openrouter"]
    offered = {r.route_id: r for s in built.values() for r in s.routes()}
    # The very routes the catalog lists: ids, prices and caps included.
    assert offered == {r.route_id: r for r in catalog.routes}
    assert (
        built["openrouter"].cls is SupplierClass.AGGREGATOR and built["openrouter"].key_env == "K"
    )
    assert built["cheaper"].extra_allowlist == {"reasoning"}
    # With no connections file OpenRouter is still there (it serves the pinned call).
    doc = W.catalog_doc()
    doc["routes"] = doc["routes"][:1]
    (files / "small.json").write_text(json.dumps(doc))
    only = cli.build_suppliers(load_catalog(files / "small.json"), [], openrouter_key_env="K")
    assert list(only) == ["openrouter"]


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: c.pop(), "routes for suppliers with no connection: host"),
        (lambda c: c[0].__setitem__("class", "maker"), "is class reseller but supplier cheaper"),
        (lambda c: c[0].__setitem__("cost", {"mode": "reported"}), "cost_source priced"),
        (lambda c: c[0].__setitem__("routes", []), "routes come from the catalog"),
        (lambda c: c.append(dict(c[0])), "configured twice"),
        (lambda c: c.append({"supplier_id": "openrouter"}), "configured twice"),
        (lambda c: c[0].__setitem__("key_env", "sk-not-a-name!"), "not usable"),
        (lambda c: c[0].pop("base_url"), "base_url must be an https"),
        (lambda c: c[0].__setitem__("supplier_id", ""), "needs a supplier_id"),
    ],
)
def test_a_supplier_file_that_disagrees_with_the_catalog_stops_the_start(files, change, message):
    connections = json.loads(json.dumps(W.SUPPLIERS_DOC))["suppliers"]
    change(connections)
    with pytest.raises(ConfigError, match=message):
        cli.build_suppliers(
            load_catalog(files / "catalog.json"), connections, openrouter_key_env="K"
        )


def test_a_bad_suppliers_file_or_catalog_is_a_config_error(files, env):
    (files / "suppliers.json").write_text("[1, 2]")
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_SUPPLIERS wants"):
        cli.read_suppliers_file(str(files / "suppliers.json"))
    with pytest.raises(ConfigError, match="cannot read"):
        cli.read_suppliers_file(str(files / "nope.json"))
    (files / "suppliers.json").write_text(json.dumps(W.SUPPLIERS_DOC))
    (files / "catalog.json").write_text('{"schema": "x"}')
    with pytest.raises(ConfigError, match="catalog is not usable"):
        cli.build_gateway(GatewayConfig.from_env(env), env, picker=W.PricedPicker(always=W.ENTRY))
    with pytest.raises(ConfigError, match="PARITY_KEYS"):
        bad = {**env, "FUGAL_GATEWAY_PARITY_KEYS": "k=nothex"}
        (files / "catalog.json").write_text(json.dumps(W.catalog_doc()))
        cli.build_gateway(GatewayConfig.from_env(bad), bad, picker=W.PricedPicker(always=W.ENTRY))


# --------------------------------------------------------------------------- serve


async def test_the_gateway_built_from_the_environment_starts_without_spending_and_serves(env):
    sb, ups = FakeSupabase(), Upstreams()
    sb.add_user(W.TOKEN, W.USER)
    http = sb.client()
    picker = W.PricedPicker(always=W.ENTRY)
    env["FUGAL_GATEWAY_SUPPLIER_CHECK_S"] = "0"  # the key check has its own test
    gw = cli.build_gateway(
        GatewayConfig.from_env(env),
        env,
        picker=picker,
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        # Built, jobs running, a few reconciler passes done: nothing was sent anywhere.
        assert gw.jobs is not None
        assert [j.name for j in gw.jobs.jobs] == ["reconcile", "exposure-unsettled"]
        gw.jobs.start()
        await asyncio.sleep(0.35)
        assert gw.jobs.status()["reconcile"]["runs"] >= 2
        assert ups.calls == 0 and sb.calls == [] and picker.calls == []

        app = build_app(gw, run_jobs=False)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
            auth = {"authorization": "Bearer " + W.TOKEN}
            r = await c.post("/v1/chat/completions", json=W.chat(), headers=auth)
            assert r.status_code == 200
            assert_same_shape(r.json(), load_fixture("chat_nonstream"), "chat")
            sb.set_credit(W.USER, 5_000_000)  # named models need credit
            named = await c.post(
                "/v1/chat/completions",
                json=W.chat(model=W.MODEL),
                headers={**auth, "x-fugal-supply": "all"},
            )
            assert named.json()["fugal"]["supplier"] == "cheaper"
            # From the box (the operator view): the public answer has only status, router,
            # limits and served since 2026-12-05.
            health = (await c.get("/health")).json()
        assert await gw.drain(5.0)
        # The environment's own limits reached /health, as on the old server.
        assert (health["free_daily_reqs"], health["free_daily_usd"]) == (10, 0.02)
        assert_same_shape(
            {
                **{k: v for k, v in health.items() if k not in OPERATOR_ONLY},
                "router": {},
                "budget": {},
            },
            {**load_fixture("health"), "budget": {}},
            "health",
        )
        assert len(sb.settlements) == 2
        # Health and affinity are keyed on the routes the selector saw: the pinned route
        # was served with the catalog's caps and the menu price.
        assert ups.by_host["openrouter.ai"].calls == 1
    finally:
        await gw.jobs.stop()
        await gw.aclose()
        await http.aclose()


def test_serve_check_builds_everything_prints_no_secret_and_does_not_listen(env, monkeypatch):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    out = Out()
    full = {
        **env,
        "FUGU_FREE_MONTHLY_USD": "25",
        "FUGAL_SERVE_TOKEN": "CANARY-old-token",
        "FUGAL_GOOGLE_CLIENT_ID": "CANARY-client",
        "OPENROUTER_API_KEY": W.OPENROUTER_KEY,
    }
    assert (
        cli.main(["serve", "--check", "--port", "9123", "--allow-host", "fugalai.com"], full, out)
        == 0
    )
    text = out.text
    assert "http://127.0.0.1:9123" in text and "check only" in text
    assert "OpenRouter key variable OPENROUTER_API_KEY: set" in text
    assert "FUGAL_FREE_MONTHLY_USD" in text  # the mirrored legacy name is reported
    assert "FUGAL_SERVE_TOKEN is set and is ignored" in text
    assert "FUGAL_GOOGLE_CLIENT_ID is set and is ignored" in text
    assert "suppliers: cheaper, host, openrouter" in text
    for secret in (SERVICE_KEY, ANON_KEY, W.OPENROUTER_KEY, "CANARY"):
        assert secret not in text


# --------------------------------------------------------------------------- control


async def test_control_settles_what_the_gateway_left_and_runs_registered_jobs(env, files):
    # A request the gateway made durable but never got billed (it crashed, or billing
    # was down): a USAGE_KNOWN row in the journal file.
    from tests.ledger.helpers import make_open

    with SqliteJournal(files / "journal.sqlite") as j:
        row = make_open(kind="paid", user=W.USER)
        j.open(row)
        j.usage_known(row.request_id, *amounts("paid"))
    assert isinstance(row, JournalOpen) and row.pay_tier is PayTier.PAID

    ticks = []

    @register_job_factory
    def probes(ctx):
        async def probe():
            ticks.append(ctx.config.journal_path)

        return [PeriodicJob("registry-probe", 0.05, probe)]

    sb = FakeSupabase()
    sb.set_credit(W.USER, 9_000_000)
    http = sb.client()
    try:
        cfg = GatewayConfig.from_env(env)
        ctx = cli.build_control(cfg, env, http=http)
        assert [j.name for j in ctx.jobs.jobs] == ["reconcile", "registry-probe"]
        ctx.reconciler._replay_after_s = 0.0  # the row is seconds old; do not wait 30 s
        stop = asyncio.Event()
        task = asyncio.create_task(cli.run_control(ctx, stop))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if sb.settlements and ticks:
                break
        stop.set()
        await asyncio.wait_for(task, 5.0)
    finally:
        jobs_module._FACTORIES.remove(probes)
    assert list(sb.settlements) == ["gw:" + row.request_id]
    assert sb.balance(W.USER) == 9_000_000 - 1729
    assert ticks and set(ticks) == {str(files / "journal.sqlite")}
    with SqliteJournal(files / "journal.sqlite") as j:
        assert j.get(row.request_id)["state"] == "settled"


def test_control_needs_no_router_no_catalog_and_no_supplier_key(env):
    out = Out()
    slim = {k: v for k, v in env.items() if k in cli.CONTROL_ENV}
    assert cli.main(["control", "--check"], slim, out) == 0
    assert "jobs: reconcile" in out.text and SERVICE_KEY not in out.text
    assert cli.main(["control", "--check"], {**slim, "FUGAL_GATEWAY_JOURNAL": ""}, Out()) == 2


async def test_serve_checks_the_openrouter_key_with_a_free_read(env):
    """The key check job (FUGAL_GATEWAY_SUPPLIER_CHECK_S, default 300 s, first run at
    start): one GET of OpenRouter's key endpoint, no inference, result in /health."""
    sb, ups = FakeSupabase(), Upstreams()
    http = sb.client()
    config = GatewayConfig.from_env(env)
    assert config.supplier_check_s == 300.0
    gw = cli.build_gateway(
        config,
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        job = next(j for j in gw.jobs.jobs if j.name == "supplier-key-check")
        assert job.run_at_start and job.interval_s == 300.0
        assert await gw.jobs.run_once("supplier-key-check")
        sent = ups.by_host["openrouter.ai"].requests
        assert [(r.method, r.url) for r in sent] == [("GET", "https://openrouter.ai/api/v1/key")]
        status = gw.suppliers["openrouter"].supplier_status.snapshot()
        assert status["key_check"] == "ok" and status["problem"] is None
    finally:
        await gw.aclose()
        await http.aclose()
    http2 = sb.client()
    off = cli.build_gateway(
        GatewayConfig.from_env({**env, "FUGAL_GATEWAY_SUPPLIER_CHECK_S": "0"}),
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http2,
        supplier_transport=ups.transport(),
    )
    try:
        assert [j.name for j in off.jobs.jobs] == ["reconcile", "exposure-unsettled"]
    finally:
        await off.aclose()
        await http2.aclose()


async def test_serve_runs_the_supplier_watch_only_when_switched_on(env):
    from fugal_gateway.suppliers.watch import WatchHealth

    sb, ups = FakeSupabase(), Upstreams()
    http = sb.client()
    off = cli.build_gateway(
        GatewayConfig.from_env(env),
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:  # the default: no watch, no job, the selector reads the registry itself
        assert off.watch is None and "supplier-watch" not in [j.name for j in off.jobs.jobs]
        assert not isinstance(off.selector._health, WatchHealth)
    finally:
        await off.aclose()
    on_env = {**env, "FUGAL_GATEWAY_SUPPLIER_WATCH_S": "60"}
    gw = cli.build_gateway(
        GatewayConfig.from_env(on_env),
        on_env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        job = next(j for j in gw.jobs.jobs if j.name == "supplier-watch")
        assert job.run_at_start and job.interval_s == 60.0
        assert isinstance(gw.selector._health, WatchHealth) and gw.watch is not None
        assert "openrouter" not in gw.watch.watched  # the pinned call is never moved
        # Its states are kept beside the journal (second review: pin the CLI's path).
        journal_dir = os.path.dirname(os.path.abspath(on_env["FUGAL_GATEWAY_JOURNAL"]))
        assert gw.watch.state_path == os.path.join(journal_dir, "supplier_watch.json")
        assert await gw.jobs.run_once("supplier-watch")
    finally:
        await gw.aclose()
    bad = {**on_env, "FUGAL_GATEWAY_SUPPLIER_LOW_USD": "0.10"}  # below the out floor
    with pytest.raises(ConfigError, match="supplier watch"):
        cli.build_gateway(
            GatewayConfig.from_env(bad),
            bad,
            picker=W.PricedPicker(always=W.ENTRY),
            http=http,
            supplier_transport=ups.transport(),
        )
    await http.aclose()


async def test_serve_computes_the_measured_prices_only_when_switched_on(env):
    sb, ups = FakeSupabase(), Upstreams()
    http = sb.client()
    off = cli.build_gateway(
        GatewayConfig.from_env(env),
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        assert off.measured is None
        assert "measured-prices" not in [j.name for j in off.jobs.jobs]
    finally:
        await off.aclose()
    on_env = {**env, "FUGAL_GATEWAY_MEASURED_S": "600"}
    gw = cli.build_gateway(
        GatewayConfig.from_env(on_env),
        on_env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        job = next(j for j in gw.jobs.jobs if j.name == "measured-prices")
        assert job.run_at_start and job.interval_s == 600.0
        assert gw.measured.journal_path == on_env["FUGAL_GATEWAY_JOURNAL"]
        assert await gw.jobs.run_once("measured-prices")
    finally:
        await gw.aclose()
    await http.aclose()


async def test_serve_computes_the_typical_prices_only_when_switched_on(env):
    sb, ups = FakeSupabase(), Upstreams()
    http = sb.client()
    off = cli.build_gateway(
        GatewayConfig.from_env(env),
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        assert off.typical is None
        assert "typical-prices" not in [j.name for j in off.jobs.jobs]
    finally:
        await off.aclose()
    on_env = {**env, "FUGAL_GATEWAY_TYPICAL_S": "600"}
    gw = cli.build_gateway(
        GatewayConfig.from_env(on_env),
        on_env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        job = next(j for j in gw.jobs.jobs if j.name == "typical-prices")
        assert job.run_at_start and job.interval_s == 600.0
        assert gw.typical.journal_path == on_env["FUGAL_GATEWAY_JOURNAL"]
        assert gw.typical.thresholds.min_accounts == 3
        assert await gw.jobs.run_once("typical-prices")
    finally:
        await gw.aclose()
    await http.aclose()


async def test_serve_computes_the_uptime_only_when_switched_on(env):
    sb, ups = FakeSupabase(), Upstreams()
    http = sb.client()
    off = cli.build_gateway(
        GatewayConfig.from_env(env),
        env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        assert off.uptime is None
        assert "model-uptime" not in [j.name for j in off.jobs.jobs]
    finally:
        await off.aclose()
    on_env = {**env, "FUGAL_GATEWAY_UPTIME_S": "300"}
    gw = cli.build_gateway(
        GatewayConfig.from_env(on_env),
        on_env,
        picker=W.PricedPicker(always=W.ENTRY),
        http=http,
        supplier_transport=ups.transport(),
    )
    try:
        job = next(j for j in gw.jobs.jobs if j.name == "model-uptime")
        assert job.run_at_start and job.interval_s == 300.0
        assert gw.uptime.journal_path == on_env["FUGAL_GATEWAY_JOURNAL"]
        assert gw.uptime.min_requests == 100
        assert await gw.jobs.run_once("model-uptime")
    finally:
        await gw.aclose()
    await http.aclose()


@pytest.mark.parametrize(
    "bad",
    [
        {"FUGAL_GATEWAY_MEASURED_S": "59"},
        {"FUGAL_GATEWAY_MEASURED_S": "inf"},
        {"FUGAL_GATEWAY_MEASURED_WINDOW_S": "3599"},
        {"FUGAL_GATEWAY_MEASURED_MIN_ACCOUNTS": "1"},
        {"FUGAL_GATEWAY_MEASURED_MIN_REQUESTS": "0"},
    ],
)
def test_the_measured_settings_have_minimums(bad):
    with pytest.raises(ConfigError):
        GatewayConfig.from_env(bad)


# The price promise cannot be switched off by configuration (2026-12-05, review of 89ca858).


def test_serve_refuses_a_pricing_that_bills_above_the_official_price(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_router", lambda e: W.PricedPicker(always=W.ENTRY))
    legacy = {**env, "FUGAL_PRICING_POLICY": "", "OPENROUTER_API_KEY": W.OPENROUTER_KEY}
    assert cli.main(["serve", "--check"], legacy, Out()) == 2
    err = capsys.readouterr().err
    assert "cost x margin" in err and "FUGAL_PRICING_POLICY=aggregator=market" in err
    assert f"openrouter:{W.MODEL}" in err and "Traceback" not in err
    # The explicit override starts it, and the public /health then says price_cap false.
    built = {}
    real = cli.build_gateway

    def keep(*a, **kw):
        built["gw"] = real(*a, **kw)
        return built["gw"]

    monkeypatch.setattr(cli, "build_gateway", keep)
    over = {**legacy, "FUGAL_GATEWAY_ALLOW_UNCAPPED": "1"}
    assert cli.main(["serve", "--check"], over, Out()) == 0
    assert built["gw"].price_cap is False
    built.clear()
    assert (
        cli.main(["serve", "--check"], {**env, "OPENROUTER_API_KEY": W.OPENROUTER_KEY}, Out()) == 0
    )
    assert built["gw"].price_cap is True


async def test_the_public_health_says_whether_the_price_cap_holds(tmp_path):
    w = W.build_world(tmp_path)
    try:
        public = {"x-forwarded-for": "203.0.113.9"}
        assert (await w.get("/health", public)).json()["price_cap"] is True
        w.gw.price_cap = False
        assert (await w.get("/health", public)).json()["price_cap"] is False
        problems = (await w.get("/health")).json()["problems"]
        assert any("FUGAL_GATEWAY_ALLOW_UNCAPPED" in p for p in problems)
        # Not checked by serve (a gateway built elsewhere): computed from the pricing.
        w.gw.price_cap = None
        assert (await w.get("/health", public)).json()["price_cap"] is False  # cost x 1.4
    finally:
        await w.aclose()


# ----------------------------------------------- sealed: supplier attestation advisory


@pytest.mark.parametrize(("advisory", "fail_closed"), [(None, True), ("0", True), ("1", False)])
def test_sealed_supplier_attestation_fails_closed_unless_advisory(
    env, monkeypatch, advisory, fail_closed
):
    # The sealed gateway (a baked list) switches a supplier whose attestation fails off,
    # unless the measured compose makes the check advisory: then it serves unattested, as
    # arm did (lead decision 2026-12-15, while SayGM has not confirmed its new gateway).
    if advisory is not None:
        env = {**env, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY": advisory}
    seen = {}

    class Stop(Exception):
        pass

    def capture(*args, **kwargs):
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(cli, "check_baked", lambda *a, **k: None)
    monkeypatch.setattr(cli, "build_suppliers", capture)
    with pytest.raises(Stop):
        cli.build_gateway(
            GatewayConfig.from_env(env),
            env,
            picker=W.PricedPicker(always=W.ENTRY),
            baked_list=object(),
        )
    assert seen["attestation_fail_closed"] is fail_closed


def test_without_a_baked_list_attestation_never_fails_closed(env, monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def capture(*args, **kwargs):
        seen.update(kwargs)
        raise Stop

    monkeypatch.setattr(cli, "build_suppliers", capture)
    with pytest.raises(Stop):
        cli.build_gateway(GatewayConfig.from_env(env), env, picker=W.PricedPicker(always=W.ENTRY))
    assert seen["attestation_fail_closed"] is False


def test_the_advisory_flag_is_zero_or_one(env):
    with pytest.raises(ConfigError, match="FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY"):
        GatewayConfig.from_env({**env, "FUGAL_GATEWAY_SUPPLIER_ATTESTATION_ADVISORY": "maybe"})
