"""Supplier end-of-stream receipts: the cost and the promises a supplier states about one
call, read from a separate SSE event after the usage chunk.

Cheaper Inference (``receipt: "cheaper_inference"`` in its suppliers entry; the request
header ``x-ci-stream-receipt: 1`` asks for it) sends, before ``[DONE]``::

    {"type": "response.cheaper_inference.receipt", "object": "cheaper_inference.receipt",
     "cheaper_inference": {"receipt_version": 1, "phase": "final", "complete": true,
       "requested_model": "gpt-6-luna",
       "model_lock": {"requested": false, "enforced": false},
       "billing": {"status": "settled", "billed_cost_usd": "0.000005", "currency": "USD",
                   "usage_known": true, "basis": "ledger", "zero_data_retention": true},
       "tokens": {...}, "techniques": [], "warnings": []}}

(recorded on the production server 2026-12-03 with a standard key; a white-label key
strips it). Rules:

- **Cost.** ``billing.billed_cost_usd`` (a decimal STRING, never a float) is the call's
  cost only on a final, complete receipt that is settled in USD. Any other receipt gives
  no cost: the call then goes the "no cost reported" way (estimated on the row, bounded).
- **Promises** (a final receipt): ``requested_model`` must name the route's upstream model
  (``model_matches``: a vendor prefix or a date stamp on one side is the same model),
  ``techniques`` empty, null or absent (Cheaper Inference's request-rewriting
  "techniques" are refused: ``x-ci-techniques: off`` is forced), and on a zero-retention route
  ``billing.zero_data_retention`` must be true. A broken promise rejects the answer like a
  wrong model echo (not billed, the route counted failed); a zero-retention promise broken
  also takes the supplier's routes out of the Zero retention preset until restart.
- ``model_lock``: ``x-ci-model-lock: 1`` is forced (accepted in the 2026-11-04 retest,
  cheaper-inference-eval results/raw/retest.r2.jsonl). The receipt's ``model_lock`` is
  recorded, not judged: what ``enforced`` means (a substitution refused, or the lock
  honoured) is not documented to us; ``requested_model`` is what is judged.

Never forwarded to the buyer: the adapter turns it into a usage delta, which is not.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from fugal_gateway.contracts.money import MoneyError, pico_to_usd_text, usd_text_to_pico
from fugal_gateway.stream.relay import model_matches

RECEIPT_KINDS = ("cheaper_inference",)
_DECIMAL = re.compile(r"^\d{1,12}(\.\d{1,18})?$")


@dataclass
class ReceiptVerdict:
    is_receipt: bool = False
    final: bool = False
    cost_text: str | None = None  # exact decimal dollars, when the receipt states the cost
    problems: list[str] = field(default_factory=list)  # broken promises (stable names)
    zdr_refuted: bool = False
    model_lock: Any = None


def _cost_text(billing: Mapping[str, Any]) -> str | None:
    text = billing.get("billed_cost_usd")
    if not isinstance(text, str) or not _DECIMAL.match(text):
        return None
    try:
        return pico_to_usd_text(usd_text_to_pico(text))
    except MoneyError:
        return None


def check_cheaper_inference(
    obj: Mapping[str, Any], *, upstream_model: str, zdr: bool
) -> ReceiptVerdict:
    """The verdict on one SSE event's JSON; ``is_receipt`` False for any other event."""
    if not (
        obj.get("object") == "cheaper_inference.receipt"
        or obj.get("type") == "response.cheaper_inference.receipt"
    ):
        return ReceiptVerdict()
    v = ReceiptVerdict(is_receipt=True)
    ci = obj.get("cheaper_inference")
    if not isinstance(ci, Mapping):
        return v
    billing = ci.get("billing") if isinstance(ci.get("billing"), Mapping) else {}
    v.final = ci.get("phase") == "final" and ci.get("complete") is True
    if not v.final:
        return v  # an interim receipt: nothing judged, no cost
    v.model_lock = ci.get("model_lock")
    if (
        billing.get("status") == "settled"
        and billing.get("currency") == "USD"
        and billing.get("usage_known") is not False
    ):
        v.cost_text = _cost_text(billing)
    requested = ci.get("requested_model")
    if not isinstance(requested, str) or not model_matches(upstream_model, requested):
        v.problems.append("requested_model")
    techniques = ci.get("techniques")
    if techniques not in (None, []):  # absent, null or empty: nothing rewrote the request
        v.problems.append("techniques")
    if zdr and billing.get("zero_data_retention") is not True:
        v.problems.append("zero_data_retention")
        v.zdr_refuted = True
    return v
