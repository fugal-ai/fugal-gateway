"""Accounting anomalies (a miner's usage over its bound) count toward the registry's
suspension only when repeated: ``ACCOUNTING_SUSPEND`` (5) within ``ACCOUNTING_WINDOW_S``
(one hour) suspend the worker; fewer, or the same number spread over more than the
window, do not. Transport failures keep cooling routes in the serving process (as
before); accounting anomalies never do (tests/integration/test_miner_usage_bounds.py)."""

from __future__ import annotations

from fugal_gateway.registry.store import (
    ACCOUNTING_SUSPEND,
    NodeSecret,
    RegistryStore,
    WorkerRegistration,
)
from tests.fakes.relay import TestMiner

HOTKEY = TestMiner(seed=3).address


def _worker(tmp_path):
    store = RegistryStore(tmp_path / "registry.sqlite")
    store.invite(HOTKEY, 1)
    reg = WorkerRegistration(
        hotkey=HOTKEY,
        endpoint="https://relay.test",
        td_pubkey="ab" * 32,
        tls_spki_sha256="cd" * 32,
        providers=(("openai", ("a" * 12,)),),
        accepted_terms_version="3",
        timestamp=2,
        node_secret=NodeSecret("ef" * 32),
    )
    w, _ = store.register_worker(reg, "0" * 64, 2, max_workers=4)
    return store, w.worker_id


def _feedback(tmp_path, store, rows, kinds_for):
    from fugal_gateway import control

    class Journal:
        def unassigned_miner_rows(self, **kw):
            return rows

        def anomaly_kinds(self, ids):
            return {i: kinds_for(i) for i in ids}

    return control.ServedFeedback(Journal(), store, tmp_path / "fb.json")


def _rows(wid, n, product="openai/gpt-6.1-sol"):
    return [
        {
            "request_id": f"r{i}",
            "state": "settled",
            "worker_id": wid,
            "pricing_policy": "market",
            "product_id": product,
        }
        for i in range(n)
    ]


def test_five_anomalies_on_a_quiet_model_suspend_with_a_plain_reason(tmp_path):
    store, wid = _worker(tmp_path)
    rows = _rows(wid, ACCOUNTING_SUSPEND)  # 5 of 5 requests over the bound
    _feedback(tmp_path, store, rows, lambda i: {"miner_usage_over_bound"}).run_once()
    w = store.worker(wid)
    assert (w.health_state, w.health_reason) == ("suspended", "usage_over_bound")
    from fugal_gateway.registry.api import _WORKER_HINTS

    hint = _WORKER_HINTS["health:usage_over_bound"]
    assert "input allowance" in hint and "tell the subnet operator" in hint
    store.close()


def test_a_busy_honest_worker_is_not_suspended_for_a_small_share(tmp_path):
    """Many requests, a few over the bound (a catalog allowance a little too small): not
    suspended while the share stays at or under 20%."""
    store, wid = _worker(tmp_path)
    rows = _rows(wid, 100)
    # Every fifth request over the bound: the share never exceeds 20% at any moment.
    over = {f"r{i}" for i in range(4, 100, 5)}
    _feedback(
        tmp_path, store, rows, lambda i: {"miner_usage_over_bound"} if i in over else set()
    ).run_once()
    assert store.worker(wid).health_state != "suspended"
    store.close()


def test_four_anomalies_never_suspend_whatever_the_share(tmp_path):
    store, wid = _worker(tmp_path)
    rows = _rows(wid, ACCOUNTING_SUSPEND - 1)
    _feedback(tmp_path, store, rows, lambda i: {"miner_usage_over_bound"}).run_once()
    assert store.worker(wid).health_state != "suspended"
    store.close()
