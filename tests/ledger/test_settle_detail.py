"""Settle detail (``FUGAL_GATEWAY_SETTLE_DETAIL``): what a settlement was for, built from
the journal row alone (so a replay sends the same), with a public supplier label; sent only
to a billing that takes it; never able to hold up the money."""

from __future__ import annotations

from fugal_gateway.billing.supabase import SettleInfo
from fugal_gateway.labels import MINER_LABEL, miner_provider, served_by, supplier_label
from fugal_gateway.ledger import Settler, SettleStatus
from fugal_gateway.ledger.settle import settle_info

from .helpers import MINER_HOTKEY, USAGE, amounts
from .test_journal import opened


class DetailBilling:
    """Takes ``info`` (as ``SupabaseBilling`` with settle detail on does)."""

    takes_settle_info = True

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def settle_detail(self, **kw):
        self.calls.append(kw)
        return (1000, 0)

    async def settle(self, **kw):  # pragma: no cover - settle_detail is used
        raise AssertionError


class PlainBilling(DetailBilling):
    takes_settle_info = False


async def test_the_detail_is_built_from_the_row(journal):
    billing = DetailBilling()
    rid = opened(journal, "paid")
    result = await Settler(journal, billing).record_and_settle(rid, *amounts("paid"))
    assert result.status is SettleStatus.SETTLED
    (call,) = billing.calls
    assert call["info"] == SettleInfo(
        key_id="key-1",
        model="vendor/model-a@high",  # the router's entry, not the product
        supplier="OpenRouter",
        supplier_class="aggregator",
        input_tokens=USAGE.input_tokens,
        output_tokens=USAGE.output_tokens,
    )
    assert call["info"].params()["p_key_id"] == "key-1"


async def test_a_miner_is_an_independent_operator_never_a_hotkey(journal):
    billing = DetailBilling()
    rid = opened(journal, "miner")
    await Settler(journal, billing).record_and_settle(rid, *amounts("miner"))
    info = billing.calls[0]["info"]
    assert (info.model, info.supplier, info.supplier_class) == (
        "vendor/model-a",
        MINER_LABEL,
        "miner",
    )
    assert MINER_HOTKEY not in repr(info) and "worker-1" not in repr(info)


async def test_a_billing_that_does_not_take_it_is_not_sent_it(journal):
    billing = PlainBilling()
    rid = opened(journal, "paid")
    await Settler(journal, billing).record_and_settle(rid, *amounts("paid"))
    assert "info" not in billing.calls[0]


def test_settle_info_reads_only_the_row():
    row = {
        "principal_key_id": None,
        "entry_id": None,
        "product_id": "openai/gpt-6.1-sol",
        "supplier_id": "miner",
        "supplier_class": "miner",
        "route_id": "miner:wk_9:anthropic:openai/gpt-6.1-sol",
        "input_tokens": 12,
        "output_tokens": 34,
    }
    info = settle_info(row)
    assert info.key_id is None and info.model == "openai/gpt-6.1-sol"
    assert info.supplier == "Independent operator (TEE) via Anthropic"
    assert (info.input_tokens, info.output_tokens) == (12, 34)


def test_labels():
    assert supplier_label("cheaperinference", "reseller") == "Cheaper Inference"
    assert supplier_label("some-new-host", "host") == "Model host"  # never the id
    assert supplier_label("openai", "miner") == MINER_LABEL
    assert miner_provider("miner:wk_1:openai:openai/gpt-6.1-sol") == "openai"
    assert miner_provider("openrouter:openai/gpt-6.1-sol") is None
    assert served_by("miner", "miner", "not-a-miner-id") == MINER_LABEL
    assert served_by("miner", "miner", "miner:wk:unknownco:m") == MINER_LABEL


async def test_a_detail_that_cannot_be_built_leaves_the_row_for_the_reconciler(
    journal, monkeypatch
):
    import fugal_gateway.ledger.settle as S

    calls = []

    def flaky(row):
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("principal_key_id")
        return real(row)

    real = S.settle_info
    monkeypatch.setattr(S, "settle_info", flaky)
    billing = DetailBilling()
    settler = Settler(journal, billing)
    rid = opened(journal, "paid")
    result = await settler.record_and_settle(rid, *amounts("paid"))
    assert result.status is SettleStatus.PENDING and billing.calls == []  # nothing sent
    row = journal.get(rid)
    assert row["state"] == "usage_known" and row["billing_in_doubt"] == 0
    result = await settler.settle(rid)  # the reconciler's replay
    assert result.status is SettleStatus.SETTLED
    assert billing.calls[0]["info"].key_id == "key-1"  # the key's spend is not lost


def test_an_unknown_class_loses_only_the_label():
    row = {
        "principal_key_id": "key-9",
        "entry_id": None,
        "product_id": "m",
        "supplier_id": "x",
        "supplier_class": "teleporter",
        "route_id": "x:m",
        "input_tokens": 1,
        "output_tokens": 2,
    }
    info = settle_info(row)
    assert (info.key_id, info.supplier) == ("key-9", None)
