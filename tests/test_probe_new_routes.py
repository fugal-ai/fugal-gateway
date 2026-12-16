"""tools/probe_new_routes: the plan, the bound, the refusals and the report, with fake
adapters and a fake upstream only (nothing here reaches a network or spends anything)."""

from __future__ import annotations

import asyncio
import copy
import io
import json
import pathlib

import pytest

from fugal_gateway.catalog import load_catalog, parse_catalog
from fugal_gateway.contracts.money import Usage, usd_text_to_pico
from fugal_gateway.contracts.types import Delta, DeltaKind
from tests.fakes.upstream import FakeUpstream
from tools import probe_new_routes as P

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Frozen (2026-12-13): the files as shipped through production-2026-12-10a, before the
# Venice and SayGM step (tests/deploy/test_catalogue_2026_12_13.py checks today's files).
CATALOG_PATH = ROOT / "tests" / "fixtures" / "deploy" / "catalog.production-2026-12-10a.json"
CATALOG = load_catalog(CATALOG_PATH)
KEY = "sk-or-test-not-a-real-key-123"

# The routes of production-2026-12-06b, recognised in the new file: the supplier routes
# with rows read 2026-11-30, and the OpenRouter routes of its 16 products (7 zero-retention).
OLD_16 = {
    "openai/gpt-6-luna",
    "openai/gpt-6.1-terra",
    "openai/gpt-6.1-sol",
    "openai/gpt-6.2-sol",
    "openai/gpt-6.2-astra",
    "openai/gpt-4o-mini",
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "anthropic/claude-fable-5.2",
    "google/gemini-3.5-flash-lite",
    "google/gemini-4-hydrogen",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    "x-ai/grok-4.7",
}
OLD_ZDR = {
    "anthropic/claude-haiku-5.5",
    "anthropic/claude-sonnet-5.5",
    "anthropic/claude-opus-5.5",
    "deepseek/deepseek-v4.1-flash-1017",
    "z-ai/glm-5.3",
    "moonshotai/kimi-k3.1-pro",
    "x-ai/grok-4.7",
}


def old_catalog():
    doc = json.loads(CATALOG_PATH.read_text())

    def was_there(r):
        if "price" in r:
            return "2026-11-30T" in r["price"]["row_id"]
        if r["product_id"] not in OLD_16:
            return False
        return not r.get("zdr_endpoints") or r["product_id"] in OLD_ZDR

    doc["routes"] = [r for r in doc["routes"] if was_there(r)]
    return parse_catalog(doc)


def test_the_launch_catalogue_plans_104_new_routes_under_the_approved_half_dollar():
    planned = P.plan(CATALOG, old_catalog())
    assert len(old_catalog().routes) == 47  # production-2026-12-06b
    by = {}
    for p in planned:
        by[p.route.supplier_id] = by.get(p.route.supplier_id, 0) + 1
    # The launch catalogue's 103, plus the 9 Chutes and Venice routes of 2026-12-09/10.
    assert by == {
        "openrouter": 64,
        "saygm": 11,
        "cheaperinference": 27,
        "engy": 1,
        "chutes": 1,
        "venice": 8,
    }
    assert len(planned) == 112
    total = sum(p.bound_pico for p in planned)
    assert 0 < total <= usd_text_to_pico("0.50")
    # Each bound is the official row at the gateway's prompt estimate and the cap, times 2.
    for p in planned:
        retail = CATALOG.products[p.route.product_id].retail
        usage = Usage(
            input_tokens=P.prompt_tokens(len(json.dumps(P._messages()).encode())),
            output_tokens=p.max_tokens,
        )
        assert p.bound_pico == 2 * P.price(retail.for_input(usage.input_tokens), usage), (
            p.route.route_id
        )
    # A product with its own capability probe keeps its larger cap and reasoning setting.
    sol = next(p for p in planned if p.route.route_id == "openrouter:zdr:openai/gpt-6.1-sol")
    assert (sol.max_tokens, sol.effort) == (256, "low")
    luna = next(p for p in planned if p.route.route_id == "openrouter:openai/gpt-5.6-luna")
    assert (luna.max_tokens, luna.effort) == (8, None)


def test_only_and_limit():
    planned = P.plan(CATALOG, old_catalog(), only="engy")
    assert [p.route.route_id for p in planned] == [
        "engy:z-ai/glm-5.3-flash",
    ]
    assert len(P.plan(CATALOG, old_catalog(), limit=3)) == 3
    assert P.plan(CATALOG, CATALOG) == []  # nothing new


def test_a_changed_upstream_id_is_a_new_route():
    doc = json.loads(CATALOG_PATH.read_text())
    doc["routes"][0]["upstream_model"] = "something-else"
    assert [r.route_id for r in P.new_routes(CATALOG, parse_catalog(doc))] == [
        doc["routes"][0]["route_id"]
    ]


def write_old(tmp_path) -> str:
    doc = json.loads(CATALOG_PATH.read_text())
    keep = {r.route_id for r in old_catalog().routes}
    doc["routes"] = [r for r in doc["routes"] if r["route_id"] in keep]
    path = tmp_path / "installed.json"
    path.write_text(json.dumps(doc))
    return str(path)


def test_dry_run_lists_the_calls_and_the_bound_and_sends_nothing(tmp_path):
    out = io.StringIO()
    code = P.main(
        ["--catalog", str(CATALOG_PATH), "--since", write_old(tmp_path), "--dry-run"],
        out=out,
        env={"OPENROUTER_API_KEY": KEY},
    )
    text = out.getvalue()
    assert code == 0 and text.startswith("[PAID ~$")
    assert "would call  saygm:openai/gpt-5.5  (marketplace, model gpt-5.5, max 8 tokens)" in text
    assert "would call  openrouter:zdr:openai/gpt-5.4  (zero-retention aggregator" in text
    assert (
        "112 calls (cheaperinference 27, chutes 1, engy 1, openrouter 64, saygm 11, venice 8); "
        "upper bound $" in text
    )
    assert "Dry run: nothing was sent." in text and KEY not in text


@pytest.mark.parametrize(
    ("args", "words"),
    [
        ([], "needs --approval-ref and --yes"),
        (["--yes"], "needs --approval-ref and --yes"),
        (["--approval-ref", "owner 2026-12-08"], "needs --approval-ref and --yes"),
        (["--approval-ref", "x", "--yes", "--max-usd", "0.01"], "is above --max-usd 0.01"),
    ],
)
def test_a_paid_run_is_refused_without_approval_or_above_the_cap(tmp_path, args, words):
    out = io.StringIO()
    code = P.main(
        ["--catalog", str(CATALOG_PATH), "--since", write_old(tmp_path), *args],
        out=out,
        env={"OPENROUTER_API_KEY": KEY},
    )
    assert code == 2 and words in out.getvalue() and "nothing was sent" in out.getvalue().lower()


# ---- the run, with fake adapters ----------------------------------------------------------


class FakeAdapter:
    extra_allowlist = frozenset({"reasoning"})

    def __init__(self, routes, behave):
        self._routes = list(routes)
        self.behave = behave
        self.calls = []
        self.zdr = None
        self.closed = False

    def _priced(self):
        return self._routes

    def set_zdr_reading(self, out, only, *, fresh_until):
        self.zdr = (out, only)

    async def stream(self, route, req, request_id):
        self.calls.append((route.route_id, req))
        kind = self.behave(route)
        echo = route.upstream_model if kind != "wrong" else "some-other-model"
        if kind == "error":
            yield Delta(DeltaKind.ERROR, text="HTTP 404: model not found (upstream)")
            return
        yield Delta(DeltaKind.TEXT, text="ok", model_echo=echo)
        yield Delta(
            DeltaKind.USAGE, usage=Usage(input_tokens=13, output_tokens=2), raw_cost="0.0000123"
        )
        yield Delta(DeltaKind.DONE, finish_reason="stop")

    async def aclose(self):
        self.closed = True


def run_fake(planned, behave=lambda r: "ok", problem=lambda sid: None, listing=None):
    built = {}

    def build(sid, routes):
        built[sid] = FakeAdapter(routes, behave)
        return built[sid]

    report = asyncio.run(P.probe(CATALOG, planned, build, problem, zdr_listing=listing))
    return report, built


def test_every_route_answered_is_ok_with_echo_tokens_and_cost():
    planned = P.plan(CATALOG, old_catalog(), only="saygm")
    report, built = run_fake(planned)
    assert not report.failed and len(report.outcomes) == 11
    adapter = built["saygm"]
    assert adapter.closed and len(adapter.calls) == 11
    assert all(req.max_tokens == 8 and req.stream is False for _, req in adapter.calls)
    assert all(req.messages == [{"role": "user", "content": P.PROMPT}] for _, req in adapter.calls)
    text = P.report_text(report)
    assert (
        "ok    saygm:openai/gpt-5.5  echo gpt-5.5; in 13 out 2 cached 0; reported $0.0000123"
        in text
    )
    assert text.endswith(
        "11 routes: 11 ok, 0 failed, 0 skipped; tokens billed 143 in / 22 out; "
        "reported cost $0.0001353"
    )


def test_a_supplier_error_or_another_model_fails_the_route_and_the_run():
    planned = P.plan(CATALOG, old_catalog(), only="cheaperinference", limit=3)
    ids = [p.route.route_id for p in planned]
    report, _ = run_fake(
        planned, behave=lambda r: {ids[0]: "error", ids[1]: "wrong"}.get(r.route_id, "ok")
    )
    text = P.report_text(report)
    assert f"FAIL  {ids[0]}  error: HTTP 404: model not found (upstream)" in text
    assert f"FAIL  {ids[1]}  asked " in text and "got some-other-model" in text
    assert f"ok    {ids[2]}" in text
    assert len(report.failed) == 2


def test_a_supplier_without_its_key_is_skipped_and_fails_the_run():
    planned = P.plan(CATALOG, old_catalog(), only="engy")
    report, built = run_fake(planned, problem=lambda sid: "key file missing")
    assert not built and len(report.failed) == 1
    assert all(o.skipped and "key file missing" in o.detail for o in report.outcomes)


def zdr_listing(entries):
    async def read():
        return json.dumps({"data": entries}).encode()

    return read


def test_zero_retention_routes_follow_the_watchs_reading():
    planned = [
        p
        for p in P.plan(CATALOG, old_catalog(), only="openrouter")
        if p.route.route_id in ("openrouter:zdr:openai/gpt-5.4", "openrouter:zdr:z-ai/glm-5.4")
    ]
    assert len(planned) == 2
    price = {"prompt": "0.0000025", "completion": "0.000015", "input_cache_read": "0.00000025"}
    entries = [
        # Azure keeps nothing at list: in service, provider.only azure.
        {"model_id": "openai/gpt-5.4", "tag": "azure", "safety_retention": False, "pricing": price},
        # Every allow-listed GLM 5.4 provider now reports safety retention: out of service.
        *[
            {
                "model_id": "z-ai/glm-5.4",
                "tag": p,
                "safety_retention": True,
                "pricing": {"prompt": "0.0000014", "completion": "0.0000044"},
            }
            for p in CATALOG.route("openrouter:zdr:z-ai/glm-5.4").zdr_providers
        ],
    ]
    report, built = run_fake(planned, listing=zdr_listing(entries))
    out, only = built["openrouter"].zdr
    assert only == {"openrouter:zdr:openai/gpt-5.4": ("azure",)}
    assert "safety retention" in out["openrouter:zdr:z-ai/glm-5.4"]
    gpt, glm = report.outcomes
    assert gpt.ok and glm.skipped and "out of service" in glm.detail
    assert [c[0] for c in built["openrouter"].calls] == ["openrouter:zdr:openai/gpt-5.4"]


def test_an_unreadable_zero_retention_list_takes_every_such_route_out():
    planned = [p for p in P.plan(CATALOG, old_catalog(), only="openrouter") if p.route.zdr_request][
        :3
    ]

    async def broken():
        raise OSError("no network")

    report, built = run_fake(planned, listing=broken)
    assert all(o.skipped and "could not be read (OSError)" in o.detail for o in report.outcomes)
    assert built["openrouter"].calls == []


# ---- the real adapters over a fake upstream ------------------------------------------------


def test_the_paid_run_goes_through_the_real_openrouter_adapter_and_never_prints_the_key(
    tmp_path, monkeypatch
):
    # The adapter reads its key from the environment at call time, as in the gateway.
    monkeypatch.delenv("FUGAL_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    up = FakeUpstream(cost_text="0.0000042")
    sup = tmp_path / "suppliers.json"
    sup.write_text(json.dumps({"secrets_dir": str(tmp_path), "suppliers": []}))
    out = io.StringIO()
    code = P.main(
        [
            "--catalog",
            str(CATALOG_PATH),
            "--since",
            write_old(tmp_path),
            "--suppliers",
            str(sup),
            "--only",
            "openrouter",
            "--limit",
            "2",
            "--approval-ref",
            "test",
            "--yes",
        ],
        out=out,
        transport=up.transport(),
    )
    text = out.getvalue()
    assert code == 0, text
    assert up.calls == 2 and all(r.json["stream"] is False for r in up.requests)
    assert all(r.json["max_tokens"] == 8 for r in up.requests)
    assert {r.json["model"] for r in up.requests} == {
        "openai/gpt-5.6-sol",
        "openai/gpt-5.6-terra",
    }
    assert all(r.headers["authorization"] == f"Bearer {KEY}" for r in up.requests)
    assert "2 routes: 2 ok, 0 failed, 0 skipped" in text and "reported cost $0.0000084" in text
    assert KEY not in text and P.PROMPT not in text and "Hello" not in text


def test_without_the_openrouter_key_its_routes_are_skipped(tmp_path, monkeypatch):
    monkeypatch.delenv("FUGAL_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    sup = tmp_path / "suppliers.json"
    sup.write_text(json.dumps({"secrets_dir": str(tmp_path), "suppliers": []}))
    out = io.StringIO()
    up = FakeUpstream()
    code = P.main(
        [
            "--catalog",
            str(CATALOG_PATH),
            "--since",
            write_old(tmp_path),
            "--suppliers",
            str(sup),
            "--only",
            "openrouter",
            "--limit",
            "1",
            "--approval-ref",
            "t",
            "--yes",
        ],
        out=out,
        transport=up.transport(),
    )
    assert code == 1 and up.calls == 0
    assert (
        "SKIP  openrouter:openai/gpt-5.6-sol  skipped: openrouter: OPENROUTER_API_KEY is not set"
        in out.getvalue()
    )


def test_the_production_catalog_has_no_route_the_tool_cannot_build():
    """Every supplier of the catalog is one the tool can build: OpenRouter, or an entry of
    the production suppliers file."""
    doc = json.loads(
        (
            ROOT / "tests" / "fixtures" / "deploy" / "suppliers.production-2026-12-10a.json"
        ).read_text()
    )
    ids = {e["supplier_id"] for e in doc["suppliers"]} | {"openrouter"}
    assert {r.supplier_id for r in CATALOG.routes} <= ids
    assert copy.deepcopy(P.MAX_USD) == "0.50"


def test_runtime_max_usd_stops_further_calls_when_reported_spend_reaches_the_cap():
    """Review 8, finding 9: even when the precomputed bound is under --max-usd, if live
    reported spend reaches --max-usd mid-run, remaining calls are stopped and the run fails."""
    planned = P.plan(CATALOG, old_catalog(), only="saygm")[:4]
    built: dict[str, FakeAdapter] = {}

    def build(sid, routes):
        # Each call reports $0.0000123 (12,300,000 pico) -> 2 calls = $0.0000246 > $0.000020
        built[sid] = FakeAdapter(routes, lambda r: "ok")
        return built[sid]

    cap_pico = usd_text_to_pico("0.000020")
    report = asyncio.run(P.probe(CATALOG, planned, build, lambda sid: None, max_pico=cap_pico))
    assert len(built["saygm"].calls) == 2  # stopped after call 2 exceeded $0.000020!
    assert len(report.outcomes) == 4
    assert report.outcomes[0].ok
    assert not report.outcomes[1].ok and "exceeded --max-usd" in report.outcomes[1].detail
    assert report.outcomes[2].skipped and "stopped: reported spend" in report.outcomes[2].detail
    assert report.outcomes[3].skipped and "stopped: reported spend" in report.outcomes[3].detail


def test_probe_checks_openrouter_serving_provider_against_only_and_ignore(monkeypatch):
    """Review 8, finding 6: probe_new_routes sends X-OpenRouter-Metadata: enabled and fails a
    ZDR route served outside provider.only or a plain route served by Chutes/Venice."""
    import httpx

    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    all_or = P.plan(CATALOG, old_catalog(), only="openrouter")
    plain_p = next(p for p in all_or if p.route.route_id == "openrouter:openai/gpt-5.4")
    zdr_p = next(p for p in all_or if p.route.route_id == "openrouter:zdr:openai/gpt-5.4")
    price = {"prompt": "0.0000025", "completion": "0.000015", "input_cache_read": "0.00000025"}
    listing = zdr_listing(
        [
            {
                "model_id": "openai/gpt-5.4",
                "provider_name": "Azure",
                "tag": "azure",
                "safety_retention": False,
                "pricing": price,
            }
        ]
    )

    def make_transport(plain_prov: str, zdr_prov: str):
        def handle(request: httpx.Request) -> httpx.Response:
            assert request.headers["x-openrouter-metadata"] == "enabled"
            body = json.loads(request.content)
            prov = zdr_prov if body.get("provider", {}).get("zdr") else plain_prov
            return httpx.Response(
                200,
                json={
                    "model": body["model"],
                    "choices": [
                        {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.00001},
                    "openrouter_metadata": {
                        "endpoints": {
                            "total": 1,
                            "available": [
                                {"model": body["model"], "provider": prov, "selected": True}
                            ],
                        }
                    },
                },
            )

        return httpx.MockTransport(handle)

    # Good: plain served by OpenAI, ZDR served by Azure
    build_ok, prob_ok = P.default_adapters(
        [],
        "/tmp",
        env={"OPENROUTER_API_KEY": KEY},
        catalog=CATALOG,
        transport=make_transport("OpenAI", "Azure"),
    )
    rep_ok = asyncio.run(P.probe(CATALOG, [plain_p, zdr_p], build_ok, prob_ok, zdr_listing=listing))
    assert not rep_ok.failed, P.report_text(rep_ok)
    assert "provider Azure" in P.report_text(rep_ok)

    # Bad: plain served by Chutes (ignored), ZDR served by OpenAI (outside only=['azure'])
    build_bad, prob_bad = P.default_adapters(
        [],
        "/tmp",
        env={"OPENROUTER_API_KEY": KEY},
        catalog=CATALOG,
        transport=make_transport("Chutes", "OpenAI"),
    )
    rep_bad = asyncio.run(
        P.probe(CATALOG, [plain_p, zdr_p], build_bad, prob_bad, zdr_listing=listing)
    )
    assert len(rep_bad.failed) == 2
    txt = P.report_text(rep_bad)
    assert "in provider.ignore" in txt
    assert "outside provider.only ['azure']" in txt
