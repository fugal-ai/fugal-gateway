"""The run: both arms, failures, resume, the spend cap, the safety refusals, and the
record it produces. Every supplier here is a fake; nothing touches a network."""

import dataclasses
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway import schemas
from fugal_gateway.contracts.money import Usage, price
from fugal_gateway.contracts.types import (
    AUTO_PRODUCT_ID,
    Product,
    ProductKind,
    SelectionInput,
    SupplierClass,
    TrustTier,
    request_sha256,
)
from fugal_gateway.parity_tool import (
    InputError,
    Mode,
    Refused,
    ResultsFileError,
    SpendCapReached,
    build_record,
    entry_request_hash,
    parse_entry,
    sign_and_write,
    smoke_set,
)
from fugal_gateway.parity_tool.runner import CANDIDATE, PINNED
from fugal_gateway.selection.health import HealthRegistry
from fugal_gateway.selection.parity import FileParityIndex, key_id_for, public_key_bytes
from fugal_gateway.selection.select import DefaultSelector

from .helpers import (
    ENTRY_DOC,
    FakeSupplier,
    RaisingSupplier,
    candidate,
    entry,
    make_run,
    mock_suppliers,
    qset,
    right,
)

AGG, HOST = SupplierClass.AGGREGATOR, SupplierClass.ATTESTED_HOST
KEY = Ed25519PrivateKey.generate()
KID = "parity-test"


def index(root):
    return FileParityIndex(root, {KID: public_key_bytes(KEY.public_key())}, reload_interval_s=0)


async def finish(run, tmp_path, *, entry_=None, candidate_=None):
    outcome = await run.run()
    doc = build_record(
        outcome=outcome,
        entry=entry_ or run.entry,
        candidate=candidate_ or run.candidate,
        questions=run.questions,
        options=run.options,
        started_at="2026-11-26T12:00:00+00:00",
    )
    signed, path = sign_and_write(doc, KEY, tmp_path / "parity", KID)
    return outcome, signed, path


# --------------------------------------------------------------------------- inputs


def test_the_hash_is_the_selectors_hash():
    e = entry()
    assert e.request_sha256 == request_sha256(ENTRY_DOC["request_fields"])
    assert e.request_sha256 == entry_request_hash(ENTRY_DOC["request_fields"])
    assert e.as_pick().request_sha256 == e.request_sha256
    assert e.pinned_route().route_id == "openrouter:pinned:example/open-70b@high"


def test_the_hash_is_the_entrys_own_request_not_a_capped_call():
    # A buyer who lowers max_tokens gets a pick whose request_fields carry the cap and
    # whose request_sha256 is still the entry's. The tool keys records on the latter.
    e = entry()
    capped = {**ENTRY_DOC["request_fields"], "max_tokens": 64}
    pick = dataclasses.replace(e.as_pick(), request_fields=capped)
    assert pick.request_sha256 == e.request_sha256 == entry_request_hash(e.request_fields)
    assert request_sha256(capped) != e.request_sha256


def test_a_stale_entry_file_is_refused():
    with pytest.raises(InputError, match="stale"):
        parse_entry({**ENTRY_DOC, "request_sha256": "0" * 64})
    assert parse_entry({**ENTRY_DOC, "request_sha256": entry().request_sha256})


def test_both_arms_get_the_same_request(tmp_path):
    run = make_run(tmp_path, pinned=None, cand=None, mode=Mode.MOCK)
    q = run.questions.questions[0]
    a, b = run.request_for(PINNED, q), run.request_for(CANDIDATE, q)
    assert (
        a.messages
        == b.messages
        == [
            {"role": "system", "content": "House prompt."},
            {"role": "user", "content": q.prompt},
        ]
    )
    assert (
        a.extra
        == b.extra
        == {
            "reasoning": {"effort": "high"},
            "provider": {"order": ["alpha"], "allow_fallbacks": False},
        }
    )
    assert a.max_tokens == b.max_tokens == 512 and a.temperature is None
    assert (a.model, b.model) == ("example/open-70b", "org/open-70b-instruct")


# --------------------------------------------------------------------------- mock


async def test_mock_end_to_end_gives_a_mock_record_the_loader_refuses(tmp_path):
    p, c = mock_suppliers()
    run = make_run(tmp_path, pinned=p, cand=c, mode=Mode.MOCK, questions=smoke_set())
    outcome, signed, path = await finish(run, tmp_path)
    assert len(p.calls) == len(c.calls) == 8
    assert signed["verdict"] == "mock" and signed["run"]["mode"] == "mock"
    assert "approval_ref" not in signed["run"] and signed["run"]["paid_pico"] == 0
    schemas.validate("parity_record", signed)
    idx = index(tmp_path / "parity")
    assert idx.eligible(signed["entry_request_sha256"], signed["route"]["route_id"]) is None
    rel = path.relative_to(tmp_path / "parity").as_posix()
    assert idx.rejected[rel] == "verdict is 'mock'"


async def test_mock_is_always_mock_even_when_the_test_would_pass(tmp_path):
    p, c = mock_suppliers()
    run = make_run(tmp_path, pinned=p, cand=c, mode=Mode.MOCK, n=200)
    outcome, signed, _ = await finish(run, tmp_path)
    assert outcome.test.passed and signed["test"]["passed"] is True
    assert signed["verdict"] == "mock"


# --------------------------------------------------------------------------- live (fakes)


async def test_simulated_live_pass_is_eligible_and_the_selector_uses_it(tmp_path):
    pinned = FakeSupplier(AGG, lambda i: right(i) if i % 10 else "wrong", supplier_id="openrouter")
    cand = FakeSupplier(HOST, lambda i: right(i) if i % 10 else "wrong", supplier_id="host-example")
    run = make_run(tmp_path, pinned=pinned, cand=cand, n=100)
    outcome, signed, path = await finish(run, tmp_path)
    assert (outcome.pinned.correct, outcome.candidate.correct) == (90, 90)
    assert outcome.test.passed and signed["verdict"] == "pass"
    assert signed["run"]["approval_ref"] == "owner-ok-test-0001"
    # Money: integers, priced from the rows (30 in / 4 out per call).
    each_c = price(candidate().route.price, Usage(input_tokens=30, output_tokens=4))
    assert signed["candidate"]["cost_pico"] == 100 * each_c
    assert signed["run"]["paid_pico"] == signed["pinned"]["cost_pico"] + 100 * each_c
    assert signed["candidate"]["tokens_in"] == 3000 and signed["candidate"]["tokens_out"] == 400
    # Round trip through the loader, then through the selector.
    idx = index(tmp_path / "parity")
    rec = idx.eligible(run.entry.request_sha256, run.candidate.route.route_id)
    assert rec is not None and rec.record_id == signed["record_id"]
    assert (rec.upstream_model, rec.supplier_class, rec.mode) == (
        "org/open-70b-instruct",
        "attested_host",
        "live",
    )
    host = FakeSupplier(HOST, right, supplier_id="host-example")
    host.routes = lambda: [run.candidate.route]
    sel = DefaultSelector(
        [FakeSupplier(AGG, right, supplier_id="openrouter"), host], idx, HealthRegistry()
    )
    auto = Product(id=AUTO_PRODUCT_ID, kind=ProductKind.AUTO)
    got = sel.select(SelectionInput(product=auto, pick=run.entry.as_pick(), tier=TrustTier.DIRECT))
    assert run.candidate.route.route_id in [r.route_id for r in got]

    # The same record serves a buyer who asked for fewer tokens: the pick's hash is the
    # entry's own, and the selector checks that only max_tokens differs.
    capped = dataclasses.replace(
        run.entry.as_pick(), request_fields={**run.entry.request_fields, "max_tokens": 64}
    )
    checked = DefaultSelector(
        [FakeSupplier(AGG, right, supplier_id="openrouter"), host],
        idx,
        HealthRegistry(),
        entry_request=lambda entry_id: dict(run.entry.request_fields),
    )
    got = checked.select(SelectionInput(product=auto, pick=capped, tier=TrustTier.DIRECT))
    assert run.candidate.route.route_id in [r.route_id for r in got]
    # A call that differs in anything else is not this entry's, record or no record.
    edited = dataclasses.replace(
        capped, request_fields={**capped.request_fields, "reasoning": {"effort": "low"}}
    )
    got = checked.select(SelectionInput(product=auto, pick=edited, tier=TrustTier.DIRECT))
    assert [r.pinned for r in got] == [True]


async def test_simulated_live_fail(tmp_path):
    pinned = FakeSupplier(AGG, right)
    cand = FakeSupplier(HOST, lambda i: right(i) if i % 5 else "wrong")  # 20% worse
    outcome, signed, path = await finish(make_run(tmp_path, pinned=pinned, cand=cand), tmp_path)
    assert (outcome.pinned.correct, outcome.candidate.correct) == (100, 80)
    assert not outcome.test.passed and signed["verdict"] == "fail"
    schemas.validate("parity_record", signed)
    idx = index(tmp_path / "parity")
    assert idx.eligible(signed["entry_request_sha256"], signed["route"]["route_id"]) is None
    assert idx.rejected[path.relative_to(tmp_path / "parity").as_posix()] == "verdict is 'fail'"


async def test_failed_calls_are_wrong_and_counted(tmp_path):
    pinned = FakeSupplier(AGG, right)
    cand = FakeSupplier(HOST, lambda i: None if i < 3 else right(i))
    outcome, signed, _ = await finish(make_run(tmp_path, pinned=pinned, cand=cand), tmp_path)
    assert outcome.candidate.failed == 3 and outcome.candidate.correct == 97
    assert outcome.pinned.failed == 0
    assert "failed_pinned=0 failed_candidate=3" in signed["test"]["statistic"]
    lines = [json.loads(x) for x in outcome.results_path.read_text().splitlines()[1:]]
    failed = [x for x in lines if not x["ok"]]
    assert len(failed) == 3 and all(not x["correct"] and x["cost_pico"] == 0 for x in failed)
    assert signed["run"]["artifacts_sha256"] == [outcome.results_sha256]


async def test_a_supplier_that_raises_is_a_failed_call_not_a_crash(tmp_path):
    def boom(i):
        if i == 0:
            raise RuntimeError("secret-ish detail")
        return right(i)

    outcome, signed, _ = await finish(
        make_run(tmp_path, pinned=FakeSupplier(AGG, right), cand=FakeSupplier(HOST, boom)),
        tmp_path,
    )
    assert outcome.candidate.failed == 1
    assert "secret-ish" not in outcome.results_path.read_text()


# --------------------------------------------------------------------------- resume


class Crash(BaseException):
    """Stands in for the process dying mid-run (not an Exception, so not a failed call)."""


async def test_resume_after_interruption_repeats_no_call(tmp_path):
    calls: list[tuple[str, int]] = []

    def answer_for(arm, crash_at=None):
        def f(i):
            calls.append((arm, i))
            if crash_at is not None and len(calls) == crash_at:
                raise Crash
            return right(i)

        return f

    first = make_run(
        tmp_path,
        pinned=FakeSupplier(AGG, answer_for("p", crash_at=7)),
        cand=FakeSupplier(HOST, answer_for("c", crash_at=7)),
        n=10,
        concurrency=1,
    )
    with pytest.raises(Crash):
        await first.run()
    saved = first._results.path.read_text().splitlines()
    assert len(saved) == 1 + 6  # header + the six calls that finished

    calls.clear()
    pinned2, cand2 = FakeSupplier(AGG, answer_for("p")), FakeSupplier(HOST, answer_for("c"))
    second = make_run(tmp_path, pinned=pinned2, cand=cand2, n=10, concurrency=1)
    assert second.estimate().calls == 14 and second.estimate().calls_done == 6
    outcome = await second.run()
    assert len(calls) == 14 and outcome.calls_made == 14
    keys = [
        (json.loads(x)["qid"], json.loads(x)["arm"])
        for x in outcome.results_path.read_text().splitlines()[1:]
    ]
    assert len(keys) == len(set(keys)) == 20
    assert outcome.pinned.correct == outcome.candidate.correct == 10

    # A third run has nothing left to call.
    third = make_run(tmp_path, pinned=RaisingSupplier(AGG), cand=RaisingSupplier(HOST), n=10)
    out3 = await third.run()
    assert out3.calls_made == 0 and out3.test.n == 10


async def test_a_torn_last_line_is_dropped_and_only_that_call_repeats(tmp_path):
    run = make_run(tmp_path, pinned=FakeSupplier(AGG, right), cand=FakeSupplier(HOST, right), n=5)
    await run.run()
    path = run._results.path
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]) + lines[-1][:20])  # crash mid-write
    p2, c2 = FakeSupplier(AGG, right), FakeSupplier(HOST, right)
    out = await make_run(tmp_path, pinned=p2, cand=c2, n=5).run()
    assert len(p2.calls) + len(c2.calls) == 1 and out.test.n == 5


async def test_a_results_file_from_another_run_is_refused(tmp_path):
    await make_run(
        tmp_path, pinned=FakeSupplier(AGG, right), cand=FakeSupplier(HOST, right), n=5
    ).run()
    other = make_run(
        tmp_path,
        pinned=FakeSupplier(AGG, right),
        cand=FakeSupplier(HOST, right),
        n=5,
        entry_=entry(request_fields={**ENTRY_DOC["request_fields"], "max_tokens": 1024}),
    )
    with pytest.raises(ResultsFileError, match="entry_request_sha256"):
        await other.run()


async def test_a_stored_answer_is_regraded_on_resume(tmp_path):
    run = make_run(tmp_path, pinned=FakeSupplier(AGG, right), cand=FakeSupplier(HOST, right), n=3)
    await run.run()
    path = run._results.path
    lines = path.read_text().splitlines()
    tampered = []
    for x in lines:
        obj = json.loads(x)
        if obj.get("kind") == "result" and obj["arm"] == "candidate" and obj["qid"] == "q0000":
            obj["answer"] = "wrong"  # the verdict field still says correct
        tampered.append(json.dumps(obj))
    path.write_text("\n".join(tampered) + "\n")
    out = await make_run(
        tmp_path, pinned=RaisingSupplier(AGG), cand=RaisingSupplier(HOST), n=3
    ).run()
    assert out.candidate.correct == 2


# --------------------------------------------------------------------------- spend cap


async def test_the_cap_stops_new_calls_before_they_would_pass_it(tmp_path):
    run0 = make_run(tmp_path, pinned=None, cand=None, n=20, results="x.jsonl")
    q = run0.questions.questions[0]
    worst_pair = run0.worst_case_pico(PINNED, q) + run0.worst_case_pico(CANDIDATE, q)
    cap = worst_pair * 5 + 1  # room for about five questions at worst case
    near_worst = Usage(input_tokens=30, output_tokens=512)  # every answer at max_tokens
    pinned = FakeSupplier(AGG, right, usage=near_worst)
    cand = FakeSupplier(HOST, right, usage=near_worst)
    run = make_run(tmp_path, pinned=pinned, cand=cand, n=20, max_spend_pico=cap, concurrency=1)
    with pytest.raises(SpendCapReached) as ei:
        await run.run()
    made = len(pinned.calls) + len(cand.calls)
    assert 8 <= made < 40
    assert ei.value.spent_pico <= cap and ei.value.cap_pico == cap
    assert not list((tmp_path / "parity").glob("**/*.json"))  # no record
    # Raising the cap resumes without repeating the calls already paid for.
    p2 = FakeSupplier(AGG, right, usage=near_worst)
    c2 = FakeSupplier(HOST, right, usage=near_worst)
    out = await make_run(tmp_path, pinned=p2, cand=c2, n=20, max_spend_pico=cap * 10).run()
    assert len(p2.calls) + len(c2.calls) == 40 - made and out.test.n == 20


async def test_a_supplier_reporting_more_than_its_row_trips_the_cap(tmp_path):
    # The pinned route is REPORTED: a reported cost of $1 per call blows through $2.50.
    pinned = FakeSupplier(AGG, right, raw_cost="1.0")
    cand = FakeSupplier(HOST, right)
    run = make_run(
        tmp_path, pinned=pinned, cand=cand, n=50, max_spend_pico=2_500_000_000_000, concurrency=2
    )
    with pytest.raises(SpendCapReached) as ei:
        await run.run()
    assert ei.value.spent_pico > 2_500_000_000_000
    assert len(pinned.calls) <= 5  # stopped within the calls already in flight


async def test_a_resumed_run_counts_what_was_already_spent(tmp_path):
    pinned = FakeSupplier(AGG, right, raw_cost="1.0")
    run = make_run(
        tmp_path, pinned=pinned, cand=FakeSupplier(HOST, right), n=5, max_spend_pico=10**14
    )
    await run.run()  # $5 spent on the pinned arm
    again = make_run(
        tmp_path,
        pinned=RaisingSupplier(AGG),
        cand=RaisingSupplier(HOST),
        n=5,
        max_spend_pico=10**12,  # $1 cap: already passed
    )
    with pytest.raises(SpendCapReached):
        await again.run()


# --------------------------------------------------------------------------- refusals


def raising_pair():
    return RaisingSupplier(AGG), RaisingSupplier(HOST)


@pytest.mark.parametrize(
    "opts, why",
    [
        ({"approval_ref": None}, "approval-ref"),
        ({"approval_ref": "   "}, "approval-ref"),
        ({"max_spend_pico": None}, "max-usd"),
        ({"max_spend_pico": 0}, "max-usd"),
        ({"yes_spend": False}, "yes-spend"),
    ],
)
async def test_live_without_every_flag_never_calls(tmp_path, opts, why):
    p, c = raising_pair()
    run = make_run(tmp_path, pinned=p, cand=c, **opts)
    with pytest.raises(Refused, match=why):
        await run.run()
    assert not p.touched and not c.touched


async def test_mock_mode_refuses_a_real_supplier(tmp_path):
    p, c = raising_pair()
    run = make_run(tmp_path, pinned=p, cand=c, mode=Mode.MOCK)
    with pytest.raises(Refused, match="mock supplier"):
        await run.run()
    assert not p.touched and not c.touched


async def test_live_needs_price_rows_to_cap_spend(tmp_path):
    p, c = raising_pair()
    run = make_run(tmp_path, pinned=p, cand=c, entry_=entry(price=None))
    with pytest.raises(Refused, match="price row"):
        await run.run()
    assert not p.touched and not c.touched


async def test_the_smoke_set_never_runs_live(tmp_path):
    p, c = raising_pair()
    run = make_run(tmp_path, pinned=p, cand=c, questions=smoke_set())
    with pytest.raises(Refused, match="smoke"):
        await run.run()
    assert not p.touched and not c.touched


def test_a_miner_candidate_needs_its_relay_path():
    with pytest.raises(InputError, match="relay"):
        candidate({"class": "miner", "miner_hotkey": "5" + "M" * 47})


async def test_another_model_is_refused(tmp_path):
    p, c = raising_pair()
    other = candidate({"product_id": "example/open-8b"})
    with pytest.raises(Refused, match="another product"):
        await make_run(tmp_path, pinned=p, cand=c, candidate_=other).run()
    assert not c.touched


# --------------------------------------------------------------------------- record


async def test_record_carries_the_inputs_and_round_trips(tmp_path):
    run = make_run(tmp_path, pinned=FakeSupplier(AGG, right), cand=FakeSupplier(HOST, right), n=100)
    _, signed, path = await finish(run, tmp_path)
    schemas.validate("parity_record", signed)
    assert path == tmp_path / "parity" / run.entry.request_sha256 / (
        "host-example:example/open-70b.json"
    )
    assert json.loads(path.read_text()) == signed
    assert signed["sample"] == {
        "set_id": "test-set",
        "set_sha256": run.questions.sha256,
        "n": 100,
        "grader_id": "exact/1",
    }
    assert signed["route"]["upstream_host"] == "llm.host-example.test"
    assert signed["menu_hash_at_run"] == "menu-test-1" and signed["protocol"] == 4
    assert signed["test"]["kind"] == "tost"
    assert (signed["test"]["margin_bp"], signed["test"]["alpha_bp"]) == (200, 500)
    assert signed["signature"]["key_id"] == KID
    for arm in ("pinned", "candidate"):
        assert all(type(v) is int for v in signed[arm].values())
    rec = index(tmp_path / "parity").eligible(
        run.entry.request_sha256, run.candidate.route.route_id
    )
    assert rec is not None and rec.key_id == KID and rec.entry_id == run.entry.entry_id
    assert key_id_for(KEY.public_key()).startswith("ed25519:")


def test_qset_helper_is_deterministic():
    assert qset(3).sha256 == qset(3).sha256
