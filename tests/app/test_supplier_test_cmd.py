"""``fugal-gateway supplier-test``: against a fake supplier only (no paid call in tests)."""

from __future__ import annotations

import argparse
import copy
import json
import os
import pathlib

import pytest

from fugal_gateway import cli
from fugal_gateway.catalog import make_price_row, price_row_to_json
from tests.fakes.upstream import FakeUpstream
from tests.suppliers.test_ci_receipt import RECORDED

from .test_cli import Out

KEY = "sk-test-NOT-A-REAL-supplier-key"
RETAIL = make_price_row("retail/z/glm", 2_000_000, 6_000_000)
ROW = make_price_row("est/engy/glm", 980_000, 3_080_000)


def entry(**over):
    e = {
        "supplier_id": "engy",
        "class": "host",
        "enabled": False,
        "base_url": "https://api.engy.example/v1",
        "key_file": "engy.key",
        "cost": {"mode": "reported", "key": "cost"},
        "request_rules": {"force_body": {"provider": {"zdr": True}}},
    }
    e.update(over)
    return e


@pytest.fixture
def env(tmp_path):
    def write(*entries, route_class="host", cost_source="reported"):
        (tmp_path / "suppliers.json").write_text(json.dumps({"suppliers": list(entries)}))
        doc = {
            "schema": "fugal.gateway.catalog/1",
            "version": "t",
            "products": [
                {"id": "fugal/auto", "kind": "auto"},
                {
                    "id": "z/glm",
                    "kind": "model",
                    "retail": price_row_to_json(RETAIL),
                    "tools_allowance_tokens": 0,
                },
            ],
            "routes": [
                {
                    "route_id": "engy:z/glm",
                    "supplier_id": "engy",
                    "class": route_class,
                    "product_id": "z/glm",
                    "upstream_model": "glm-5.3",
                    "cost_source": cost_source,
                    "price": price_row_to_json(ROW),
                }
            ],
        }
        (tmp_path / "catalog.json").write_text(json.dumps(doc))
        return {
            "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
            "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
            "FUGAL_GATEWAY_SECRETS_DIR": str(tmp_path),
        }

    return write


def key(tmp_path):
    fd = os.open(tmp_path / "engy.key", os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, KEY.encode())
    os.close(fd)


def run(env, up=None, *, yes=True, model=None, name="engy", all_routes=False):
    out = Out()
    args = argparse.Namespace(name=name, model=model, yes=yes, all_routes=all_routes)
    code = cli.cmd_supplier_test(args, dict(env), out, transport=up.transport() if up else None)
    return code, out.text


def test_without_yes_it_prints_the_estimate_and_sends_nothing(env, tmp_path):
    key(tmp_path)
    up = FakeUpstream()
    code, text = run(env(entry()), up, yes=False)
    assert code == 2 and up.calls == 0
    assert text.startswith("[PAID ~$0.01] supplier-test engy")
    assert "Re-run with --yes" in text and KEY not in text


def test_a_good_supplier_passes_every_check(env, tmp_path):
    key(tmp_path)
    up = FakeUpstream(cost_text="0.000021")
    code, text = run(env(entry()), up)
    assert code == 0, text
    assert up.calls == 2
    assert [r.json["stream"] for r in up.requests] == [False, True]
    assert all(r.json["provider"] == {"zdr": True} for r in up.requests)
    assert all(r.json["max_tokens"] == 16 for r in up.requests)
    for check in ("key", "non-streamed", "streamed", "model echo", "usage (streamed)", "cost"):
        assert f"\n{check}" in "\n" + text
    assert "FAIL" not in text and "forced fields" in text
    assert "All checks passed. engy may be enabled" in text
    assert KEY not in text


def test_a_wrong_model_echo_and_a_missing_cost_fail(env, tmp_path):
    key(tmp_path)
    up = FakeUpstream(model_echo="some-other-model", cost_text=None)
    code, text = run(env(entry()), up)
    assert code == 1
    assert "asked glm-5.3, got some-other-model" in text
    assert "no cost reported on the stream" in text
    assert "Do not enable engy" in text


def test_implausible_usage_fails(env, tmp_path):
    key(tmp_path)
    up = FakeUpstream(usage={"prompt_tokens": 90_000, "completion_tokens": 5})
    code, text = run(env(entry()), up)
    assert code == 1 and "FAILED: usage (non-streamed), usage (streamed)." in text


def test_a_supplier_that_refuses_the_key_fails(env, tmp_path):
    key(tmp_path)
    up = FakeUpstream(statuses=[401, 401, 401, 401, 401, 401])
    code, text = run(env(entry()), up)
    assert code == 1 and "FAILED: non-streamed, streamed" in text


def test_no_key_file_or_no_permission_sends_nothing(env, tmp_path):
    up = FakeUpstream()
    code, text = run(env(entry()), up)
    assert code == 1 and "no key file" in text and up.calls == 0
    key(tmp_path)
    reseller = entry(**{"class": "reseller"}, requires_permission_note="ask in writing")
    code, text = run(env(reseller, route_class="reseller"), up)
    assert code == 2 and "written resale permission" in text and up.calls == 0
    code, text = run(env(entry()), up, name="nobody")
    assert code == 2 and "no supplier 'nobody'" in text


def test_the_command_is_wired_into_the_cli():
    args = cli.build_parser().parse_args(["supplier-test", "engy", "--model", "z/glm"])
    assert (args.name, args.model, args.yes) == ("engy", "z/glm", False)
    assert cli.COMMANDS["supplier-test"] is cli.cmd_supplier_test


def test_a_reported_cost_in_another_unit_fails_the_cost_check(env, tmp_path):
    """SayGM documents usage.cost and cost_nano_usd: a cost under the configured key that
    is nano-dollars (here 27 for a call the row prices at $0.000027) must not pass."""
    key(tmp_path)
    up = FakeUpstream(cost_text="27")
    code, text = run(env(entry()), up)
    assert code == 1 and "FAILED: cost." in text
    assert "reported $27" in text and "probably not in dollars" in text
    up = FakeUpstream(cost_text="0.000021")  # dollars, under the row: passes, both shown
    code, text = run(env(entry()), up)
    assert code == 0, text
    assert "reported $0.000021000000; the price row est/engy/glm gives $0.000027160000" in text


def test_saygm_from_the_production_files_sends_the_routing_header(tmp_path):
    root = pathlib.Path(__file__).resolve().parents[2] / "deploy"
    fd = os.open(tmp_path / "saygm.key", os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, KEY.encode())
    os.close(fd)
    prod = {
        "FUGAL_GATEWAY_CATALOG": str(
            root.parent / "tests/fixtures/deploy/catalog.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SUPPLIERS": str(
            root.parent / "tests/fixtures/deploy/suppliers.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SECRETS_DIR": str(tmp_path),
    }
    code, text = run(prod, FakeUpstream(), yes=False, name="saygm")
    assert code == 2 and text.startswith("[PAID ~$0.01] supplier-test saygm: 2 tiny")
    assert "gpt-6-luna" in text  # the first SayGM route: the cheapest product
    up = FakeUpstream(cost_text="0.000004", model_echo="gpt-6-luna")
    code, text = run(prod, up, name="saygm")
    assert code == 0, text
    assert all(r.headers["x-gm-routing"] == "cheapest" for r in up.requests)
    assert all(r.json["model"] == "gpt-6-luna" for r in up.requests)
    assert "forced fields" in text
    # Production already has it verified (set 2026-12-08 after the live probe): no hint.
    assert "Set verified_against_real_api: true" not in text
    assert KEY not in text


@pytest.mark.parametrize(
    ("sid", "echo", "body", "header"),
    [
        ("cheaperinference", "gpt-6-luna", {"zdr": True}, ("x-ci-stream-receipt", "1")),
        ("engy", "deepseek-v4.1-flash-1017", {"provider": {"zdr": True}}, None),
    ],
)
def test_the_zero_retention_suppliers_send_their_forced_flags(tmp_path, sid, echo, body, header):
    root = pathlib.Path(__file__).resolve().parents[2] / "deploy"
    fd = os.open(tmp_path / f"{sid}.key", os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, KEY.encode())
    os.close(fd)
    prod = {
        "FUGAL_GATEWAY_CATALOG": str(
            root.parent / "tests/fixtures/deploy/catalog.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SUPPLIERS": str(
            root.parent / "tests/fixtures/deploy/suppliers.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SECRETS_DIR": str(tmp_path),
    }
    tail = RECEIPT if sid == "cheaperinference" else b""
    up = FakeUpstream(cost_text="0.000004", model_echo=echo, tail=tail)
    code, text = run(prod, up, name=sid)
    assert code == 0, text
    for r in up.requests:
        assert r.json["model"] == echo
        assert all(r.json[k] == v for k, v in body.items())
        if header:
            assert r.headers[header[0]] == header[1]
    assert "forced fields" in text and KEY not in text


def test_a_zero_or_tiny_reported_cost_fails_the_cost_check(env, tmp_path):
    key(tmp_path)
    for text in ("0", "0.000001"):  # the row gives $0.000027 for the call
        code, out = run(env(entry()), FakeUpstream(cost_text=text))
        assert code == 1 and "FAILED: cost." in out, out
        assert "zero or under 1/10 of the row" in out


def prod_env(tmp_path, *sids):
    root = pathlib.Path(__file__).resolve().parents[2] / "deploy"
    for sid in sids:
        fd = os.open(tmp_path / f"{sid}.key", os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(fd, KEY.encode())
        os.close(fd)
    return {
        "FUGAL_GATEWAY_CATALOG": str(
            root.parent / "tests/fixtures/deploy/catalog.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SUPPLIERS": str(
            root.parent / "tests/fixtures/deploy/suppliers.production-2026-12-10a.json"
        ),
        "FUGAL_GATEWAY_SECRETS_DIR": str(tmp_path),
    }


def test_all_calls_every_route_once_and_names_a_wrong_model_id(tmp_path):
    prod = prod_env(tmp_path, "saygm")
    code, text = run(prod, FakeUpstream(), yes=False, name="saygm", all_routes=True)
    # 21 routes since production-2026-12-08b (10 before; launch catalogue added 11 after review 8).
    assert code == 2 and "supplier-test saygm --all: 21 tiny streamed completions" in text
    assert text.startswith("[PAID ~$0.03]")  # worst case: every route at its token cap
    # A fake SayGM that echoes the model asked for and reports one cost, believable for
    # every route ($0.00002: within a tenth of Fable's row and 100 times Luna's).
    up = FakeUpstream(cost_text="0.00002")
    code, text = run(prod, up, name="saygm", all_routes=True)
    assert code == 0, text
    assert up.calls == 21 and all(r.json["stream"] is True for r in up.requests)
    assert len({r.json["model"] for r in up.requests}) == 21
    assert "All 21 routes of saygm passed." in text and KEY not in text
    # One route whose model id the supplier does not serve under that name: named.
    up = FakeUpstream(cost_text="0.00002", model_echo="gpt-6-luna")
    code, text = run(prod, up, name="saygm", all_routes=True)
    assert code == 1 and "asked claude-haiku-5-5, got gpt-6-luna" in text
    assert "\nopenai/gpt-6-luna" in "\n" + text  # the matching route passes its row


def ci_receipt(**billing) -> bytes:
    doc = copy.deepcopy(RECORDED)
    doc["cheaper_inference"]["billing"].update(billing)
    return b"data: " + json.dumps(doc).encode() + b"\n\n"


RECEIPT = ci_receipt()


@pytest.mark.parametrize(
    ("tail", "ok", "words"),
    [
        (None, True, "final receipt kept every promise"),
        (b"", False, "no final receipt on the stream"),
        ("zdr_false", False, "final receipt broke: zero_data_retention"),
    ],
)
def test_the_receipt_row_requires_a_final_receipt_that_kept_its_promises(tmp_path, tail, ok, words):
    prod = prod_env(tmp_path, "cheaperinference")
    if tail is None:
        tail = RECEIPT
    elif tail == "zdr_false":
        tail = ci_receipt(zero_data_retention=False)
    up = FakeUpstream(cost_text="0.000004", model_echo="gpt-6-luna", tail=tail)
    code, text = run(prod, up, name="cheaperinference")
    assert (code == 0) is ok, text
    assert words in text
    if not ok:  # --all judges every route's receipt the same way
        up = FakeUpstream(cost_text="0.000004", tail=tail)
        code, text = run(prod, up, name="cheaperinference", all_routes=True)
        assert code == 1 and words in text, text


def test_the_probe_effort_goes_out_in_each_suppliers_own_form(tmp_path):
    """gpt-6-luna's probe is effort none (testnet rehearsal R3): OpenAI direct sends it as
    reasoning_effort; a supplier that takes no reasoning field gets the cap alone."""
    prod = prod_env(tmp_path, "openai", "saygm")
    doc = json.loads(pathlib.Path(prod["FUGAL_GATEWAY_SUPPLIERS"]).read_text())
    for e in doc["suppliers"]:
        e["enabled"] = True
    (tmp_path / "suppliers.json").write_text(json.dumps(doc))
    cat = json.loads(pathlib.Path(prod["FUGAL_GATEWAY_CATALOG"]).read_text())
    cat["routes"].append(
        {
            "route_id": "openai:openai/gpt-6-luna",
            "supplier_id": "openai",
            "class": "maker",
            "product_id": "openai/gpt-6-luna",
            "upstream_model": "gpt-6-luna",
            "cost_source": "priced",
            "price": price_row_to_json(
                make_price_row("cost/openai/gpt-6-luna/t", 100_000, 500_000)
            ),
        }
    )
    (tmp_path / "catalog.json").write_text(json.dumps(cat))
    env = {
        **prod,
        "FUGAL_GATEWAY_SUPPLIERS": str(tmp_path / "suppliers.json"),
        "FUGAL_GATEWAY_CATALOG": str(tmp_path / "catalog.json"),
    }
    up = FakeUpstream(cost_text=None)
    code, text = run(env, up, name="openai", model="openai/gpt-6-luna")
    assert code == 0, text
    assert all(r.json.get("reasoning_effort") == "none" for r in up.requests)
    up = FakeUpstream(cost_text="0.000004")
    run(env, up, name="saygm", model="openai/gpt-6-luna")
    assert all("reasoning_effort" not in r.json and "reasoning" not in r.json for r in up.requests)
