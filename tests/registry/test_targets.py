"""Vertex AI (a templated host): a worker's registration carries its bound target, the
registry refuses one without it, keeps it, requires the attested one to match, records
the provider-side logging state, and puts both in the snapshot."""

from __future__ import annotations

import json
import pathlib

from fugal_gateway.registry import snapshot as snap
from fugal_gateway.registry.probes import ProbePlan

from .conftest import build_world

ROOT = pathlib.Path(__file__).resolve().parents[2]
PLAN = ProbePlan.from_upstreams(
    json.loads((ROOT / "tests/fixtures/relay/upstreams_clouds_0980f2f.json").read_text())
)
TARGET = {
    "host": "us-central1-aiplatform.googleapis.com",
    "region": "us-central1",
    "project": "miner-proj-1",
    "models": ["gemini-2.5-pro"],
}


async def test_a_templated_provider_needs_its_target(tmp_path):
    world = build_world(tmp_path, probe_plan=PLAN)
    world.relay.api_keys = {"vertex": ["sa-key-not-real"]}
    r = await world.register()
    assert r.status_code == 400 and r.json()["error"]["code"] == "target_missing"
    world.relay.targets = {"vertex": dict(TARGET)}
    r = await world.register()
    assert r.status_code == 200, r.text
    wid = r.json()["worker"]["worker_id"]
    (row,) = world.store.providers(wid)
    assert row.target == TARGET


async def test_a_fixed_host_provider_cannot_name_another_host(tmp_path):
    world = build_world(tmp_path, probe_plan=PLAN)
    world.relay.targets = {"openai": {"host": "evil.example"}}
    r = await world.register()
    assert r.status_code == 400 and r.json()["error"]["code"] == "target_host"


async def test_attested_logging_and_target_reach_the_snapshot(tmp_path):
    world = build_world(tmp_path, probe_plan=PLAN)
    world.relay.api_keys = {"vertex": ["sa-key-not-real"]}
    world.relay.targets = {"vertex": dict(TARGET)}
    world.relay.logging = {"vertex": {"state": "verified_off", "checked_at": 1}}
    wid = (await world.register()).json()["worker"]["worker_id"]
    w = world.store.worker(wid)
    result = await world.registry._attest(w, world.clock.t)
    assert result.ok
    (row,) = world.store.providers(wid)
    assert row.logging == {"state": "verified_off", "checked_at": 1}
    doc = snap.worker_document(
        worker_id=wid,
        hotkey=w.hotkey,
        endpoint=w.endpoint,
        tls_spki_sha256=w.tls_spki_sha256,
        node_secret=world.store.node_secret(wid),
        providers={"vertex": row.slots},
        routes=[],
        targets={"vertex": row.target},
        logging={"vertex": row.logging},
    )
    parsed = snap.parse_snapshot(
        json.dumps(snap.snapshot_document([doc], written_at=world.clock.t)), now=world.clock.t
    )
    assert parsed.version == 4
    assert parsed.workers[0].targets == {"vertex": TARGET}
    assert parsed.workers[0].logging["vertex"]["state"] == "verified_off"


def test_the_host_rule_follows_the_relay_list():
    wire = PLAN.wire_for("vertex")
    assert wire.template_host("global") == "aiplatform.googleapis.com"
    assert wire.template_host("us") == "aiplatform.us.rep.googleapis.com"
    assert wire.template_host("europe-west1") == "europe-west1-aiplatform.googleapis.com"
    assert wire.template_host("mars-north1") is None
    assert wire.target_problem(TARGET) is None
    assert "host" in wire.target_problem({**TARGET, "host": "evil.example"})
    assert "region" in wire.target_problem({**TARGET, "region": "mars-north1"})
    assert "region" in PLAN.wire_for("vertex_anthropic").target_problem(TARGET)  # not listed


async def test_a_target_host_its_region_does_not_make_is_refused(tmp_path):
    world = build_world(tmp_path, probe_plan=PLAN)
    world.relay.api_keys = {"vertex": ["sa-key-not-real"]}
    world.relay.targets = {"vertex": {**TARGET, "host": "evil.example"}}
    r = await world.register()
    assert r.status_code == 400 and r.json()["error"]["code"] == "target_host"


async def test_a_stored_target_that_stops_fitting_is_left_out_of_the_snapshot(tmp_path):
    import dataclasses

    world = build_world(tmp_path, probe_plan=PLAN)
    world.relay.api_keys = {"vertex": ["sa-key-not-real"]}
    world.relay.targets = {"vertex": dict(TARGET)}
    assert (await world.register()).status_code == 200
    rows = world.store.providers(world.store.workers()[0].worker_id)
    assert world.registry._bad_targets(rows) == set()
    # The relay list changes and no longer allows that region.
    narrowed = dataclasses.replace(PLAN.wire_for("vertex"), regions=("global",))
    world.registry.prober.plan = dataclasses.replace(PLAN, wires={**PLAN.wires, "vertex": narrowed})
    assert world.registry._bad_targets(rows) == {"vertex"}
