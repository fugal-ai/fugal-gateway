"""The registry snapshot: what it holds, atomic writes, and what the loader refuses."""

from __future__ import annotations

import copy
import json
import os
import stat

import pytest

from fugal_gateway.contracts.types import CostSource, SupplierClass
from fugal_gateway.registry import (
    SnapshotMalformed,
    SnapshotMissing,
    SnapshotStale,
    load_snapshot,
    write_snapshot,
)
from fugal_gateway.registry import snapshot as snap
from tests.fakes.relay import FakeRelay
from tests.registry.conftest import PRODUCT, T0

SECRET = "5e" * 32
TD_HEX = "c3" * 32


def document(written_at: int = T0, **worker_over) -> dict:
    worker = {
        "worker_id": "wk_test",
        "hotkey": "5CcyqxXnJucaCnQQvvUg5EPzj1uoNAxACZvzArHw5aVDvgNH",
        "endpoint": "https://relay-1.test",
        "tls_spki_sha256": "b2" * 32,
        "node_secret": SECRET,
        "reliability": {"ok": 3, "fail": 1, "since": T0 - 50},
        "providers": [{"provider": "openai", "slots": ["aaaaaaaaaaaa"]}],
        "routes": [
            {
                "route_id": "miner:wk_test:openai:example/open-8b",
                "product_id": "example/open-8b",
                "upstream_model": "example/open-8b",
                "provider": "openai",
                "class": "miner",
                "price": {
                    "row_id": "retail/example/open-8b/v1",
                    "sha256": "ab" * 32,
                    "in_pico": 90000,
                    "out_pico": 180000,
                    "cached_in_pico": None,
                },
                "discount_bp": 1000,
                "caps": ["stream"],
            }
        ],
    }
    worker.update(worker_over)
    return snap.snapshot_document([worker], written_at=written_at, catalog_sha256="cd" * 32)


# ------------------------------------------------------------------ content


async def test_snapshot_holds_only_active_workers_and_eligible_routes(world):
    wid = await world.make_active(discount_bp=1000)
    # A second worker that has not passed its checks, and an offer nobody can serve.
    pending = world.net.add(FakeRelay(hotkey=world.miner.address, endpoint="https://relay-2.test"))
    pending.unhealthy = True
    assert (await world.register(pending)).status_code == 200
    await world.offer(500, model="example/no-such-model")
    await world.offer(500, provider="anthropic", model="example/open-70b")

    world.registry.write_snapshot()
    raw = json.loads(world.snapshot_path.read_text())
    assert set(raw) == {"schema", "version", "written_at", "catalog_sha256", "workers"}
    assert (raw["schema"], raw["version"]) == (snap.SCHEMA_ID, 4)
    assert raw["written_at"] == world.clock.t
    (worker,) = raw["workers"]
    assert set(worker) == {
        "worker_id",
        "hotkey",
        "endpoint",
        "tls_spki_sha256",
        "td_pubkey",
        "node_secret",
        "reliability",
        "providers",
        "routes",
    }
    assert worker["worker_id"] == wid
    (route,) = worker["routes"]
    assert set(route) == {
        "route_id",
        "product_id",
        "upstream_model",
        "provider",
        "class",
        "price",
        "discount_bp",
        "caps",
    }
    assert route["class"] == "miner"

    loaded = load_snapshot(world.snapshot_path, now=world.clock.t)
    assert loaded.written_at == world.clock.t
    assert loaded.catalog_sha256 == world.catalog.sha256
    w = loaded.worker(wid)
    assert w is not None and loaded.worker("wk_nope") is None
    assert (w.hotkey, w.endpoint) == (world.miner.address, world.relay.endpoint)
    assert w.tls_spki_sha256 == world.relay.tls_spki_sha256  # what serving pins
    assert w.td_pubkey == world.relay.td_pubkey  # what serving checks receipts against
    assert w.node_secret.reveal() == world.relay.node_secret  # what serving sends
    assert w.providers == {"openai": tuple(world.relay.slots("openai"))}

    # The routes are ready to become the contract's SupplierRoute.
    (sr,) = loaded.supplier_routes()
    retail = world.catalog.product(PRODUCT).retail
    assert sr.cls is SupplierClass.MINER and sr.cost_source is CostSource.PRICED
    assert sr.price == retail.discounted(1000)
    assert (sr.price.row_id, sr.price.sha256) == (retail.row_id, retail.sha256)
    assert (sr.product_id, sr.upstream_model) == (PRODUCT, PRODUCT)
    assert (sr.miner_hotkey, sr.worker_id) == (world.miner.address, wid)
    assert sr.caps == world.catalog.product(PRODUCT).caps
    assert sr.route_id == f"miner:{wid}:openai:{PRODUCT}"
    assert w.supplier_routes("relay-supplier")[0].supplier_id == "relay-supplier"


async def test_snapshot_of_an_empty_registry_is_valid(world):
    world.registry.write_snapshot()
    assert load_snapshot(world.snapshot_path, now=world.clock.t).workers == ()


async def test_tick_writes_the_snapshot_on_its_interval(world):
    await world.make_active()
    await world.registry.tick(world.clock.t)
    first = load_snapshot(world.snapshot_path, now=world.clock.t).written_at
    world.clock.advance(5)
    await world.registry.tick(world.clock.t)
    assert load_snapshot(world.snapshot_path, now=world.clock.t).written_at == first
    world.clock.advance(world.registry.config.snapshot_interval_s)
    await world.registry.tick(world.clock.t)
    assert load_snapshot(world.snapshot_path, now=world.clock.t).written_at == world.clock.t


def test_a_loaded_snapshot_does_not_print_its_secrets(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document())
    loaded = load_snapshot(path, now=T0)
    assert loaded.workers[0].node_secret.reveal() == SECRET
    for text in (repr(loaded), str(loaded), f"{loaded.workers[0]}", repr(loaded.workers[0])):
        assert SECRET not in text
        assert "redacted" in text


# ------------------------------------------------------------------ atomic write


def test_write_is_private_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["registry_snapshot.json"]


def test_a_reader_sees_the_old_file_or_the_new_one_never_a_part(tmp_path, monkeypatch):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document(T0))
    old_bytes = path.read_bytes()
    seen = {}
    real_replace = os.replace

    def spy(src, dst):
        # At the moment of the rename: the target is still the whole old file, and the
        # temporary file is already the whole new one, on disk under another name.
        seen["target"] = path.read_bytes()
        seen["temp"] = json.loads(open(src, "rb").read())
        seen["temp_mode"] = stat.S_IMODE(os.stat(src).st_mode)
        seen["same_dir"] = os.path.dirname(src) == os.path.dirname(dst)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    write_snapshot(path, document(T0 + 30))
    assert seen["target"] == old_bytes
    assert seen["temp"]["written_at"] == T0 + 30
    assert seen["temp_mode"] == 0o600
    assert seen["same_dir"]  # a rename within one directory is atomic
    assert load_snapshot(path, now=T0 + 30).written_at == T0 + 30


def test_a_failed_write_leaves_the_old_snapshot_whole(tmp_path, monkeypatch):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document(T0))
    old_bytes = path.read_bytes()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        write_snapshot(path, document(T0 + 30))
    monkeypatch.undo()
    assert path.read_bytes() == old_bytes
    assert [p.name for p in tmp_path.iterdir()] == ["registry_snapshot.json"]  # temp removed
    assert load_snapshot(path, now=T0).written_at == T0


def test_the_writer_refuses_a_document_its_loader_would_refuse(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    bad = document(node_secret="NOT-A-SECRET-" + SECRET)
    with pytest.raises(SnapshotMalformed) as caught:
        write_snapshot(path, bad)
    assert SECRET not in str(caught.value)  # the error names the place, not the value
    assert "node_secret" in str(caught.value)
    assert not path.exists()


# ------------------------------------------------------------------ the loader refuses


def test_stale_snapshot_is_refused(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document(T0))
    assert load_snapshot(path, now=T0 + 120, max_age_s=120).written_at == T0
    with pytest.raises(SnapshotStale):
        load_snapshot(path, now=T0 + 121, max_age_s=120)
    with pytest.raises(SnapshotStale):
        load_snapshot(path, now=T0 + snap.DEFAULT_MAX_AGE_S + 1)  # the default limit
    with pytest.raises(SnapshotStale):
        load_snapshot(path, now=T0 - 3600)  # dated in the future


def test_missing_snapshot_is_refused(tmp_path):
    with pytest.raises(SnapshotMissing):
        load_snapshot(tmp_path / "nope.json", now=T0)


def _mutations():
    def drop(key):
        return lambda d: d.pop(key)

    def worker(fn):
        return lambda d: fn(d["workers"][0])

    def route(fn):
        return lambda d: fn(d["workers"][0]["routes"][0])

    return {
        "wrong_schema": lambda d: d.update(schema="something/else"),
        "wrong_version": lambda d: d.update(version=6),
        "version_zero": lambda d: d.update(version=0),
        "version_as_bool": lambda d: d.update(version=True),
        "version_as_list": lambda d: d.update(version=[1]),
        "version_as_text": lambda d: d.update(version="1"),
        "bad_td_pubkey": worker(lambda w: w.update(td_pubkey="AB" * 32)),
        "short_td_pubkey": worker(lambda w: w.update(td_pubkey="ab" * 31)),
        "null_td_pubkey": worker(lambda w: w.update(td_pubkey=None)),
        "v1_with_a_td_pubkey": lambda d: (
            d.update(version=1),
            d["workers"][0].update(td_pubkey=TD_HEX),
        ),
        "no_written_at": drop("written_at"),
        "no_workers": drop("workers"),
        "extra_top_level_key": lambda d: d.update(extra=1),
        "no_node_secret": worker(lambda w: w.pop("node_secret")),
        "bad_spki": worker(lambda w: w.update(tls_spki_sha256="b2" * 31)),
        "http_endpoint": worker(lambda w: w.update(endpoint="http://relay-1.test")),
        "duplicate_worker": lambda d: d["workers"].append(copy.deepcopy(d["workers"][0])),
        "route_class_not_miner": route(lambda r: r.update({"class": "reseller"})),
        "negative_price": route(lambda r: r["price"].update(in_pico=-1)),
        "route_without_price": route(lambda r: r.pop("price")),
        "route_for_a_provider_the_worker_lacks": route(lambda r: r.update(provider="anthropic")),
        "discount_out_of_range": route(lambda r: r.update(discount_bp=10000)),
    }


@pytest.mark.parametrize("name", sorted(_mutations()))
def test_malformed_snapshot_is_refused(tmp_path, name):
    doc = document()
    _mutations()[name](doc)
    path = tmp_path / "registry_snapshot.json"
    path.write_text(json.dumps(doc))
    with pytest.raises(SnapshotMalformed) as caught:
        load_snapshot(path, now=T0)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"[]",
        b"null",
        json.dumps(document()).encode()[:-40],  # a truncated file
        json.dumps(document()).encode().replace(b'"in_pico": 90000', b'"in_pico": 90000.0'),
        json.dumps(document()).encode().replace(b'"in_pico": 90000', b'"in_pico": NaN'),
    ],
)
def test_bytes_that_are_not_a_snapshot_are_refused(tmp_path, raw):
    path = tmp_path / "registry_snapshot.json"
    path.write_bytes(raw)
    with pytest.raises(SnapshotMalformed):
        load_snapshot(path, now=T0)


def test_write_snapshot_requires_a_path(world):
    world.registry.config = type(world.registry.config)(snapshot_path=None)
    with pytest.raises(RuntimeError):
        world.registry.write_snapshot()


async def test_control_loop_runs_ticks_until_stopped(tmp_path):
    import asyncio

    from tests.registry.conftest import build_world

    world = build_world(tmp_path, config={"tick_s": 0.01, "snapshot_interval_s": 1})
    await world.make_active()
    stop = asyncio.Event()
    ticks = 0
    real_tick = world.registry.tick

    async def counting_tick(now=None):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            raise RuntimeError("one bad round")  # logged by type; the loop goes on
        world.clock.advance(1)
        await real_tick(now)
        if ticks >= 4:
            stop.set()

    world.registry.tick = counting_tick  # type: ignore[method-assign]
    await asyncio.wait_for(world.registry.run_forever(stop), timeout=5)
    assert ticks == 4
    loaded = load_snapshot(world.snapshot_path, now=world.clock.t)
    assert loaded.written_at == world.clock.t and len(loaded.workers) == 1
    world.store.close()


async def test_control_loop_stops_on_a_configuration_error(tmp_path):
    import asyncio

    from fugal_gateway.registry import AttestationConfigError, TdxAttestationVerifier
    from tests.registry.conftest import build_world

    try:
        import fugal_subnet  # noqa: F401
    except ImportError:
        pass
    else:
        pytest.skip("the subnet package is installed")
    # The real verifier without the subnet package: the loop refuses to start.
    world = build_world(tmp_path, verifier=TdxAttestationVerifier(["1a" * 32 + ":" + "2b" * 32]))
    with pytest.raises(AttestationConfigError):
        await asyncio.wait_for(world.registry.run_forever(asyncio.Event()), timeout=5)
    world.store.close()


# ------------------------------------------------------------------ versions and the TD key


async def test_the_td_key_written_is_the_one_the_attestation_bound(world):
    """The registry writes the worker row's key, which is the key the attestation checked;
    a re-registration under another key resets the worker, so the old snapshot entry is
    replaced by none until the new key is attested."""
    wid = await world.make_active()
    world.registry.write_snapshot()
    (entry,) = json.loads(world.snapshot_path.read_text())["workers"]
    assert entry["td_pubkey"] == world.store.worker(wid).td_pubkey == world.relay.td_pubkey

    world.relay.td_pubkey = "d4" * 32  # the relay now holds (and attests) another key
    world.clock.advance(1)
    assert (await world.register()).status_code == 200
    world.registry.write_snapshot()
    workers = json.loads(world.snapshot_path.read_text())["workers"]
    assert workers == []  # pending again: not served under either key
    await world.probes(5)
    world.registry.write_snapshot()
    (entry,) = json.loads(world.snapshot_path.read_text())["workers"]
    assert entry["td_pubkey"] == "d4" * 32


async def test_a_relay_attesting_another_td_key_is_never_in_the_snapshot(world):
    world.relay.bad_binding = "td_pubkey"
    resp = await world.register()
    assert resp.status_code == 422
    await world.offer(1000)
    await world.probes(5)
    world.registry.write_snapshot()
    assert json.loads(world.snapshot_path.read_text())["workers"] == []


def test_the_td_key_round_trips(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document(td_pubkey=TD_HEX))
    loaded = load_snapshot(path, now=T0)
    # Written without the lockers' switches (no stake feature on): version 4, which every
    # serving build reads (tokenomics v8; tests/registry/test_pool_switches.py).
    assert (loaded.version, loaded.workers[0].td_pubkey) == (snap.VERSION_ONE_POOL_GATE, TD_HEX)


def test_a_version_2_worker_without_a_key_loads_with_none(tmp_path):
    path = tmp_path / "registry_snapshot.json"
    write_snapshot(path, document())
    assert load_snapshot(path, now=T0).workers[0].td_pubkey is None


def test_worker_document_writes_the_key_it_is_given():
    common = dict(
        worker_id="wk_test",
        hotkey="5CcyqxXnJucaCnQQvvUg5EPzj1uoNAxACZvzArHw5aVDvgNH",
        endpoint="https://relay-1.test",
        tls_spki_sha256="b2" * 32,
        node_secret=snap.NodeSecret(SECRET),
        providers={"openai": ("aaaaaaaaaaaa",)},
        routes=[],
    )
    assert snap.worker_document(**common, td_pubkey=TD_HEX)["td_pubkey"] == TD_HEX
    assert "td_pubkey" not in snap.worker_document(**common)


def test_an_old_version_1_snapshot_loads_with_no_keys_and_says_so(tmp_path, caplog):
    """Written before receipt keys were carried: served as before (receipts
    "unverifiable"), with the version on the result and a warning in the log."""
    doc = document()
    doc["version"] = 1
    path = tmp_path / "registry_snapshot.json"
    path.write_text(json.dumps(doc))
    with caplog.at_level("WARNING", logger="fugal_gateway.registry"):
        loaded = load_snapshot(path, now=T0)
    assert loaded.version == snap.VERSION_NO_TD_KEY == 1
    assert [w.td_pubkey for w in loaded.workers] == [None]
    assert len(loaded.supplier_routes()) == 1
    assert any("version 1 carries no TD keys" in r.getMessage() for r in caplog.records)
    assert SECRET not in caplog.text


def test_the_writer_only_writes_the_current_version(tmp_path):
    doc = document()
    doc["version"] = 1
    with pytest.raises(SnapshotMalformed) as caught:
        write_snapshot(tmp_path / "registry_snapshot.json", doc)
    assert "version" in str(caught.value)


def test_version_4_carries_every_discounted_rate_and_version_3_still_loads():
    """2026-12-13 (owner decision: one discount on every rate): a miner route's price in
    the snapshot keeps the cache-write, long-context and windowed rates of the retail row it
    was discounted from, under the retail row's identity; a version 3 file (base rates only)
    still loads."""
    from fugal_gateway.catalog.prices import full_rates_from_json, full_rates_json
    from fugal_gateway.contracts.money import LongContext, PriceRow, RateWindow

    retail = PriceRow(
        in_pico=1_000_000,
        out_pico=5_000_000,
        cached_in_pico=100_000,
        row_id="retail/x/y",
        sha256="ab" * 32,
        cache_write_pico=1_250_000,
        cache_write_1h_pico=2_000_000,
        long_context=LongContext(200_000, PriceRow(in_pico=2_000_000, out_pico=7_500_000)),
        windows=(RateWindow(frozenset({0}), 0, 60, PriceRow(in_pico=500_000, out_pico=2_000_000)),),
    )
    row = retail.discounted(2_000)  # 20% off every rate
    assert (row.in_pico, row.cache_write_pico, row.cache_write_1h_pico) == (
        800_000,
        1_000_000,
        1_600_000,
    )
    assert row.long_context.rates.in_pico == 1_600_000
    assert row.long_context.above_input_tokens == 200_000
    assert row.windows[0].rates.out_pico == 1_600_000
    assert (row.row_id, row.sha256) == (retail.row_id, retail.sha256)
    back = full_rates_from_json(full_rates_json(row), "t")
    assert back == row
    v3 = {"row_id": "retail/x/y", "sha256": "ab" * 32, "in_pico": 1, "out_pico": 2}
    assert full_rates_from_json(v3, "t") == PriceRow(
        in_pico=1, out_pico=2, row_id="retail/x/y", sha256="ab" * 32
    )
