"""Provider 400s another route then served, as evidence against one worker's provider
account for one model (review of PR #10). Judged from the journal each feedback pass:

- at least 3 DISTINCT paying buyers (never free-tier accounts) within the hour;
- the refusals more than half of refusals plus the worker's own successes on the model;
- not when every worker seen on that provider and model refused the same request shape
  (the provider's rule, not the account's);
- the consequence: that (provider, model) offer only is held out for an hour, with a
  plain-words reason the miner sees."""

from __future__ import annotations

import dataclasses

import pytest

from fugal_gateway import control
from fugal_gateway.contracts.money import PriceRow
from fugal_gateway.contracts.types import CostSource, SupplierClass, SupplierRoute
from fugal_gateway.handlers.run import rejection_kind
from fugal_gateway.registry.store import NodeSecret, RegistryStore, WorkerRegistration
from tests.fakes.relay import TestMiner

HOTKEY = TestMiner(seed=3).address
MODEL = "openai/gpt-6.1-sol"
OTHER = "example/open-8b"


def _store(tmp_path, n=2):
    store = RegistryStore(tmp_path / "registry.sqlite")
    store.invite(HOTKEY, 1)
    ids = []
    for i in range(n):
        reg = WorkerRegistration(
            hotkey=HOTKEY,
            endpoint=f"https://relay-{i}.test",
            td_pubkey=f"{i:02x}" * 32,
            tls_spki_sha256="cd" * 32,
            providers=(("openai", ("a" * 12,)),),
            accepted_terms_version="3",
            timestamp=2 + i,
            node_secret=NodeSecret("ef" * 32),
        )
        w, _ = store.register_worker(reg, f"{i}" * 64, 2 + i, max_workers=4)
        ids.append(w.worker_id)
    return store, ids


def _kind(wid, product=MODEL, shape="aaaaaa"):
    route = SupplierRoute(
        f"miner:{wid}:openai:{product}",
        "miner",
        SupplierClass.MINER,
        product,
        "x",
        CostSource.PRICED,
        price=PriceRow(1, 1),
        miner_hotkey=HOTKEY,
        worker_id=wid,
    )
    return rejection_kind(route, shape)


class Journal:
    def __init__(self):
        self.refusals, self.successes = [], []

    def unassigned_miner_rows(self, **kw):
        return []

    def anomaly_kinds(self, ids):
        return {}

    def rejections_since(self, since_ms):
        return self.refusals

    def miner_successes_since(self, since_ms, not_served):
        return self.successes

    def refuse(self, wid, buyer, *, tier="paid", product=MODEL, shape="aaaaaa", purchased=1):
        self.refusals.append(
            {
                "request_id": f"r{len(self.refusals)}",
                "kind": _kind(wid, product, shape),
                "at_ms": 1,
                "principal_id": buyer,
                "pay_tier": tier,
                "purchased_ever": purchased,
                "product_id": product,
            }
        )

    def served(self, wid, n, product=MODEL):
        self.successes.append(
            {
                "worker_id": wid,
                "route_id": f"miner:{wid}:openai:{product}",
                "product_id": product,
                "n": n,
            }
        )


def _run(tmp_path, store, journal):
    control.ServedFeedback(journal, store, tmp_path / "fb.json").run_once()
    return {(h["worker_id"], h["provider"], h["product_id"]): h for h in store.offer_holds(0)}


def test_three_buyers_hold_that_offer_only_with_a_plain_reason(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    j.served(b, 10)  # another worker on the same provider serves it fine
    holds = _run(tmp_path, store, j)
    assert set(holds) == {(a, "openai", MODEL)}  # not the worker's other models or providers
    reason = holds[(a, "openai", MODEL)]["reason"]
    assert (
        "3 different buyers" in reason and "other models and providers are not affected" in reason
    )


def test_three_requests_from_one_buyer_do_nothing(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for _ in range(3):
        j.refuse(a, "u1")
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}


def test_free_tier_buyers_never_count(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer, tier="free")
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}


@pytest.mark.parametrize("purchased", [0, None])
def test_buyers_who_never_bought_credit_never_count(tmp_path, purchased):
    # The starter credit (2026-12-04): three new accounts funded only by it (0), or rows
    # whose buyer is unknown (None: an older build's row), hold nobody.
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3", "u4"):
        j.refuse(a, buyer, purchased=purchased)
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}


def test_two_buyers_who_bought_plus_starter_accounts_hold_nobody(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    j.refuse(a, "u1")
    j.refuse(a, "u2")
    for buyer in ("s1", "s2", "s3"):
        j.refuse(a, buyer, purchased=0)
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}
    j.refuse(a, "u3")  # a third buyer who bought credit: now it is evidence
    assert set(_run(tmp_path, store, j)) == {(a, "openai", MODEL)}


def test_starter_refusals_do_not_tip_the_share(tmp_path):
    # Three buyers who bought saw 3 refusals against 4 of the worker's own successes: under
    # half, not held. Starter-only refusals on top would have tipped it.
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    for buyer in ("s1", "s2", "s3"):
        j.refuse(a, buyer, purchased=0)
    j.served(a, 4)
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}


def test_starter_refusals_still_show_the_providers_rule(tmp_path):
    # Worker b refused the same shape for a starter account only: the shape is still one
    # every worker on the provider refuses, so a is not held for it (that rule only spares).
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    j.refuse(b, "s1", purchased=0)
    assert _run(tmp_path, store, j) == {}


def test_a_worker_serving_the_model_fine_for_others_is_not_held(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    j.served(a, 3)  # 3 refused, 3 served: not more than half
    j.served(b, 10)
    assert _run(tmp_path, store, j) == {}


def test_a_shape_every_worker_refuses_is_the_providers_rule(tmp_path):
    store, (a, b) = _store(tmp_path)
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer, shape="bbbbbb")
        j.refuse(b, buyer, shape="bbbbbb")
    assert _run(tmp_path, store, j) == {}


def test_held_offers_leave_the_snapshot_and_the_miner_sees_why(tmp_path):
    from .conftest import build_world

    world = build_world(tmp_path)
    store = world.store
    store.hold_offer("wk_x", "openai", MODEL, "Held for an hour: test.", 10, 3600)
    assert [h["product_id"] for h in store.offer_holds(100)] == [MODEL]
    assert store.offer_holds(10 + 3600) == []  # the hold ends


def test_the_journal_reads_refusals_and_successes(tmp_path):
    """The two journal reads the judgement uses, on a real journal."""
    from fugal_gateway.ledger import SqliteJournal
    from tests.ledger.helpers import amounts, make_open

    j = SqliteJournal(tmp_path / "j.sqlite")
    opened = make_open(kind="miner")
    j.open(opened)
    j.usage_known(opened.request_id, *amounts("miner"))
    assert j.note_anomaly(opened.request_id, _kind("wk_a")) is True
    (row,) = j.rejections_since(0)
    assert row["kind"].startswith("p400:wk_a:openai:") and row["product_id"] == opened.product_id
    assert row["purchased_ever"] is None  # make_open records no purchase fact: unknown
    bought = dataclasses.replace(make_open(kind="miner"), purchased_ever=True)
    j.open(bought)
    j.usage_known(bought.request_id, *amounts("miner"))
    j.note_anomaly(bought.request_id, _kind("wk_a"))
    by_id = {r["request_id"]: r for r in j.rejections_since(0)}
    assert by_id[bought.request_id]["purchased_ever"] == 1
    j.close()


def _set_capability(store, wid, state):
    store.record_capability(
        wid,
        "openai",
        td_pubkey="00" * 32,
        tls_spki_sha256="cd" * 32,
        state=state,
        reason="",
        ok_streak=3 if state == "healthy" else 0,
        fail_streak=0,
        ok=state == "healthy",
        now=5,
    )


def test_a_sole_worker_whose_capability_probe_passes_is_not_held(tmp_path):
    store, (a,) = _store(tmp_path, n=1)
    _set_capability(store, a, "healthy")
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    assert _run(tmp_path, store, j) == {}  # the account works: the refusals are shapes


def test_a_sole_worker_whose_capability_probe_fails_is_held(tmp_path):
    store, (a,) = _store(tmp_path, n=1)
    _set_capability(store, a, "probation")
    j = Journal()
    for buyer in ("u1", "u2", "u3"):
        j.refuse(a, buyer)
    assert set(_run(tmp_path, store, j)) == {(a, "openai", MODEL)}
