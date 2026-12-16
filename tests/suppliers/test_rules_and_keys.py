"""Per-supplier request rules (forced and dropped fields, forced headers) and key files."""

from __future__ import annotations

import logging
import os

import pytest

from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import DeltaKind, SupplierClass, UpstreamRequest
from fugal_gateway.suppliers import OpenAICompatSupplier, RouteSpec
from fugal_gateway.suppliers.base import key_file_problem, read_key_file
from fugal_gateway.suppliers.rules import RequestRules, RuleError, merge_forced, violates
from tests.fakes.upstream import FakeUpstream

from .conftest import SECRET

ROW = PriceRow(in_pico=300_000, out_pico=1_200_000)


def test_forced_fields_follow_the_relays_rule():
    body = {"provider": {"zdr": False, "order": ["a"]}, "zdr": False, "keep": 1}
    merge_forced(body, {"provider": {"zdr": True}, "zdr": True})
    # A plain name fixes the whole value; nothing else of the object survives.
    assert body == {"provider": {"zdr": True}, "zdr": True, "keep": 1}
    assert violates(body, {"provider": {"zdr": True}, "zdr": True}) == []
    # A dotted name fixes one key and leaves the siblings.
    body = {"provider": {"order": ["x"], "data_collection": "allow"}}
    merge_forced(body, {"provider.data_collection": "deny"})
    assert body == {"provider": {"order": ["x"], "data_collection": "deny"}}
    assert merge_forced({}, {"provider.data_collection": "deny"}) == {
        "provider": {"data_collection": "deny"}
    }
    assert violates({"provider": "x"}, {"provider.zdr": True}) == ["provider.zdr"]
    assert violates({}, {"zdr": True}) == ["zdr"]
    forced = {"provider": {"zdr": True}}
    out = merge_forced({}, forced)
    out["provider"]["zdr"] = False
    assert forced == {"provider": {"zdr": True}}  # never aliased


@pytest.mark.parametrize(
    "cfg",
    [
        {"force_body": {"model": "x"}},
        {"force_body": {"max_tokens": 1}},
        {"drop_body": ["messages"]},
        {"force_headers": {"authorization": "Bearer x"}},
        {"force_headers": {"x-api-key": "k"}},
        {"force_headers": {"x-ok": "two\nlines"}},
        {"force_body": {"zdr": True}, "drop_body": ["zdr"]},
        {"drop_body": "temperature"},
        {"unknown": 1},
    ],
)
def test_rules_that_could_change_the_call_or_carry_a_key_are_refused(cfg):
    with pytest.raises(RuleError):
        RequestRules.from_config(cfg)


def _make(up, key_env, rules, **kw):
    return OpenAICompatSupplier(
        supplier_id="engy",
        cls=SupplierClass.HOST,
        base_url="https://api.engy.example/v1",
        key_env=key_env,
        routes=[RouteSpec(product_id="z/glm", upstream_model="glm", price=ROW)],
        extra_allowlist=["provider", "temperature_x"],
        rules=RequestRules.from_config(rules),
        transport=up.transport(),
        max_retries=0,
        **kw,
    )


async def test_forced_fields_and_headers_reach_the_supplier_on_every_request(key_env):
    up = FakeUpstream()
    sup = _make(
        up,
        key_env,
        {
            "force_body": {"provider": {"zdr": True}},
            "force_headers": {"X-CI-Stream-Receipt": "1"},
            "drop_body": ["metadata"],
        },
    )
    route = sup.routes()[0]
    req = UpstreamRequest(
        model="glm",
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=8,
        temperature=0.5,
        extra={"provider": {"zdr": False, "sort": "price"}},
    )
    out = [d async for d in sup.stream(route, req, request_id="r")]
    assert out[-1].kind is DeltaKind.DONE
    sent = up.requests[0]
    assert sent.json["provider"] == {"zdr": True}  # the whole value is fixed
    assert sent.json["temperature"] == 0.5  # a rule dropping it would decline the call
    assert sent.headers["x-ci-stream-receipt"] == "1"
    assert sent.headers["authorization"] == f"Bearer {SECRET}"


async def test_openai_direct_sends_max_completion_tokens(key_env):
    up = FakeUpstream()
    sup = _make(up, key_env, None, max_tokens_field="max_completion_tokens")
    req = UpstreamRequest(model="glm", messages=[{"role": "user", "content": "hi"}], max_tokens=9)
    [d async for d in sup.stream(sup.routes()[0], req, request_id="r")]
    assert up.requests[0].json["max_completion_tokens"] == 9
    assert "max_tokens" not in up.requests[0].json


def test_a_key_file_must_be_private(tmp_path):
    path = tmp_path / "engy.key"
    assert key_file_problem(str(path)) == "no key file"
    path.write_text(SECRET + "\n")
    path.chmod(0o644)
    assert "readable by others" in key_file_problem(str(path))
    assert read_key_file(str(path)) == ""
    path.chmod(0o600)
    assert key_file_problem(str(path)) is None
    assert read_key_file(str(path)) == SECRET
    path.write_text("a\nb\n")
    assert read_key_file(str(path)) == ""
    path.write_text("")
    assert key_file_problem(str(path)) == "key file is empty"


async def test_a_supplier_reads_its_key_file_at_call_time_and_never_logs_it(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "engy.key"
    up = FakeUpstream()
    sup = OpenAICompatSupplier(
        supplier_id="engy",
        cls=SupplierClass.HOST,
        base_url="https://api.engy.example/v1",
        key_file=str(path),
        routes=[RouteSpec(product_id="z/glm", price=ROW)],
        transport=up.transport(),
        max_retries=0,
    )
    route = sup.routes()[0]
    req = UpstreamRequest(model="m", messages=[{"role": "user", "content": "hi"}], max_tokens=8)
    out = [d async for d in sup.stream(route, req, request_id="r")]
    assert out[-1].kind is DeltaKind.ERROR and up.calls == 0  # no key file yet
    assert sup.supplier_status.snapshot()["last_failure"] == "key_not_set"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, SECRET.encode())
    os.close(fd)
    out = [d async for d in sup.stream(route, req, request_id="r2")]
    assert out[-1].kind is DeltaKind.DONE
    assert up.requests[0].headers["authorization"] == f"Bearer {SECRET}"
    assert SECRET not in caplog.text and SECRET not in repr(sup)
    assert str(path) in sup.supplier_status.snapshot()["key_env"]


def test_a_key_file_must_be_an_absolute_path():
    with pytest.raises(ValueError, match="absolute"):
        OpenAICompatSupplier(
            supplier_id="x",
            cls=SupplierClass.HOST,
            base_url="https://x.example/v1",
            key_file="relative.key",
            routes=[],
        )
