"""The serving process's sealed parts (sealed_serving.py): ``/live`` and ``/ledger`` served
from inside, the operator view behind its token, and the loopback view closed in the
sealed gateway."""

from __future__ import annotations

import hashlib
import json
import logging
import os

import pytest

from fugal_gateway import opsview, sealed_bundle
from fugal_gateway.opsview import OpsView, Redactor
from fugal_gateway.public_files import PublicFiles
from fugal_gateway.sealed_serving import SealedServing
from tests.app import world as W

TOKEN = "operator-token-" + "f" * 40
TOKEN_SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
OPS = {"authorization": "Bearer " + TOKEN}
PUBLIC = {"x-forwarded-for": "203.0.113.9"}


@pytest.fixture
def dirs(tmp_path):
    live, ledger, logs = tmp_path / "live", tmp_path / "ledger", tmp_path / "logs"
    for d in (live, ledger, logs):
        d.mkdir()
    (live / "stats.json").write_text('{"updated_at": 1, "requests_7d": 3}')
    (live / "secret.json").write_text("{}")
    (live / ".stats.json.tmp").write_text("{}")
    epoch = ledger / "inference" / "v1" / "e00000042"
    epoch.mkdir(parents=True)
    (ledger / "inference" / "v1" / "index.json").write_text('{"epochs": []}')
    (epoch / "manifest.json").write_text('{"m": 1}')
    (epoch / "aggregated.jsonl").write_text('{"a": 1}\n')
    (epoch / "_FINALIZED").write_text("ab" * 32)
    (epoch / ".manifest.json.1.ab.tmp").write_text("half")
    return live, ledger, logs


@pytest.fixture
async def sealed_world(tmp_path, dirs):
    live, ledger, logs = dirs
    w = W.build_world(tmp_path)
    ops = OpsView(TOKEN_SHA, log_dir=str(logs))
    w.gw.sealed = SealedServing(files=PublicFiles(str(live), str(ledger)), ops=ops)
    ops.sealed_state = w.gw.sealed.state
    yield w
    await w.aclose()


# --------------------------------------------------------------------------- /live, /ledger


async def test_live_and_ledger_files_are_served_read_only(sealed_world):
    w = sealed_world
    r = await w.get("/live/stats.json", PUBLIC)
    assert r.status_code == 200 and r.json() == {"updated_at": 1, "requests_7d": 3}
    assert r.headers["content-type"].startswith("application/json")
    assert r.headers["cache-control"] == "no-cache"
    r = await w.get("/ledger/inference/v1/index.json", PUBLIC)
    assert r.status_code == 200 and r.json() == {"epochs": []}
    r = await w.get("/ledger/inference/v1/e00000042/aggregated.jsonl", PUBLIC)
    assert r.status_code == 200 and r.headers["content-type"] == "application/x-ndjson"
    r = await w.get("/ledger/inference/v1/e00000042/_FINALIZED", PUBLIC)
    assert r.status_code == 200 and r.text == "ab" * 32
    async with w.client() as c:
        h = await c.head("/live/stats.json")
    assert h.status_code == 200 and h.content == b"" and int(h.headers["content-length"]) > 0


@pytest.mark.parametrize(
    "path",
    [
        "/live/secret.json",  # only the three live files
        "/live/.stats.json.tmp",
        "/live/",
        "/ledger/inference/v1/e00000042/.manifest.json.1.ab.tmp",  # a writer's temp file
        "/ledger/inference/v1/e00000042/..%2fmanifest.json",
        "/ledger/inference/v1/%2e%2e/index.json",
        "/ledger/inference/v1",  # a directory
        "/ledger/inference/v1/e00000099/manifest.json",
        "/ledger/" + "/".join(["a"] * 20),
    ],
)
async def test_anything_else_is_the_ordinary_404(sealed_world, path):
    r = await sealed_world.get(path, PUBLIC)
    assert r.status_code == 404
    assert r.json()["error"]["message"] == "not found"


async def test_a_symlink_out_of_the_folder_is_not_followed(sealed_world, dirs, tmp_path):
    live, ledger, _ = dirs
    (tmp_path / "outside.json").write_text('{"x": "outside"}')
    (ledger / "inference" / "v1" / "link.json").symlink_to(tmp_path / "outside.json")
    (ledger / "evil").symlink_to(tmp_path)
    assert (await sealed_world.get("/ledger/inference/v1/link.json", PUBLIC)).status_code == 404
    assert (await sealed_world.get("/ledger/evil/outside.json", PUBLIC)).status_code == 404


async def test_without_the_folders_the_paths_are_404_as_before(world):
    assert world.gw.sealed is None
    assert (await world.get("/live/stats.json")).status_code == 404
    assert (await world.get("/ledger/inference/v1/index.json")).status_code == 404
    assert (await world.get("/ops/v1/health")).status_code == 404


# --------------------------------------------------------------------------- the operator view


async def test_the_operator_view_needs_the_token(sealed_world):
    w = sealed_world
    for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": "Basic " + TOKEN}):
        r = await w.get("/ops/v1/health", {**PUBLIC, **headers})
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    r = await w.get("/ops/v1/health", {**PUBLIC, **OPS})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    # The operator /health: what the loopback view shows, through the proxy, by token.
    assert {"problems", "suppliers", "router_queue", "journal", "budget"} <= set(body)
    assert (await w.get("/ops/v1/nothing", {**PUBLIC, **OPS})).status_code == 404


async def test_wrong_tokens_from_one_address_are_limited(sealed_world):
    w = sealed_world
    for _ in range(opsview.FAILS_PER_MIN):
        assert (await w.get("/ops/v1/health", PUBLIC)).status_code == 401
    r = await w.get("/ops/v1/health", {**PUBLIC, **OPS})
    assert r.status_code == 429  # even the right token waits out the minute
    other = {"x-forwarded-for": "198.51.100.7", **OPS}
    assert (await w.get("/ops/v1/health", other)).status_code == 200  # per address


async def test_logs_are_listed_tailed_and_redacted(sealed_world, dirs):
    _, _, logs = dirs
    handler = opsview.install_log_view(str(logs), "gateway", ["s3cr3t-value-0042"])
    try:
        lg = logging.getLogger("fugal_gateway.sealed_test")
        for i in range(5):
            lg.info("line %d", i)
        lg.warning("a value s3cr3t-value-0042 that must not show")
        handler.flush()
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
    assert (logs / "gateway.log").stat().st_mode & 0o777 == 0o600
    w = sealed_world
    r = await w.get("/ops/v1/logs", {**PUBLIC, **OPS})
    assert r.json() == {"processes": ["gateway"]}
    r = await w.get("/ops/v1/logs?process=gateway&lines=3", {**PUBLIC, **OPS})
    lines = r.json()["lines"]
    assert len(lines) == 3 and lines[-1].endswith("a value [redacted] that must not show")
    assert "s3cr3t" not in r.text
    assert (await w.get("/ops/v1/logs?process=../etc", {**PUBLIC, **OPS})).status_code == 404
    assert (await w.get("/ops/v1/logs?process=control", {**PUBLIC, **OPS})).status_code == 404


def test_the_redactor_blanks_secrets_and_credential_shapes():
    r = Redactor(["value-of-a-secret-1"])
    text = r.redact(
        "x value-of-a-secret-1 y bearer abc.def sk-or-v1-0123456789 "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlMTIz api_key=zzz9 ok"
    )
    assert text == ("x [redacted] y [redacted] [redacted] [redacted] [redacted] ok")
    rec = logging.LogRecord("n", logging.ERROR, "f", 1, "k=%s", ("value-of-a-secret-1",), None)
    out = r.filter(rec)
    assert out.getMessage() == "k=[redacted]" and rec.getMessage() == "k=value-of-a-secret-1"


async def test_the_control_view_reports_an_unreachable_control_plainly(sealed_world):
    w = sealed_world
    r = await w.get("/ops/v1/control", {**PUBLIC, **OPS})
    assert r.status_code == 404  # not configured
    w.gw.sealed.ops.control_url = "http://127.0.0.1:1"
    r = await w.get("/ops/v1/control", {**PUBLIC, **OPS})
    assert r.status_code == 502 and r.json()["control"] is None


async def test_the_sealed_state_names_fields_never_values(sealed_world):
    secrets = sealed_bundle.validate(
        {
            "operator_token": "o" * 40,
            "supabase_service_key": "service-key-value-77",
            "supplier_keys": {"venice": "venice-key-value-77"},
        }
    )
    sealed_bundle.install(secrets, {})
    try:
        r = await sealed_world.get("/ops/v1/sealed", {**PUBLIC, **OPS})
    finally:
        sealed_bundle.uninstall()
    body = r.json()
    assert body["bundle"]["supplier_keys"] == ["venice"]
    assert body["bundle"]["env"] == ["FUGAL_SUPABASE_SERVICE_KEY"]
    assert "value-77" not in r.text
    assert body["public_files"] == {"live": True, "ledger": True}


# --------------------------------------------------------------------------- sealed mode


async def test_the_sealed_gateway_closes_the_loopback_operator_view(world):
    local = (await world.get("/health")).json()
    assert "problems" in local  # loopback: the operator view, as on the production server
    world.gw.sealed = SealedServing(sealed_mode=True)
    local = (await world.get("/health")).json()
    assert "problems" not in local and "suppliers" not in local  # only the token opens it
    assert set(local) == {"status", "router", "limits", "price_cap"} | (
        {"served"} if "served" in local else set()
    )


async def test_head_reload_problems_reach_the_operator_health(world, tmp_path):
    class Reloader:
        def problems(self):
            return ["Head reload: something to see."]

    world.gw.sealed = SealedServing(reloader=Reloader())
    local = (await world.get("/health")).json()
    assert "Head reload: something to see." in local["problems"]


def test_log_files_stay_small(tmp_path):
    handler = opsview.install_log_view(str(tmp_path), "control")
    try:
        lg = logging.getLogger("fugal_gateway.sealed_size")
        for _ in range(3000):
            lg.info("x" * 900)
        handler.flush()
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()
    sizes = [os.path.getsize(tmp_path / n) for n in os.listdir(tmp_path)]
    assert len(sizes) == 2 and all(s <= opsview.LOG_MAX_BYTES + 1024 for s in sizes)
    assert len(opsview.tail(str(tmp_path), "control", 5000)) <= 2 * opsview.LOG_MAX_BYTES // 900 + 2
    assert json.dumps(opsview.processes(str(tmp_path))) == '["control"]'
