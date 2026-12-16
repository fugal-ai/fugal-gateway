"""Pieces both wire shapes share: display money, the ``meta`` object, the stage events.

Money. Amounts come in as integer picodollars. The dollars on the wire (``meta.cost``,
stage ``cost``, the ``X-Fugal-Cost-USD`` header) are DISPLAY values rounded to 6 places;
nothing is ever computed from them. The rounding is done on the integer, then divided once.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fugal_gateway.contracts.money import (
    PICO_PER_MICRO,
    PICO_PER_USD,
    MoneyError,
    pico_to_micro_charge,
)

# Every key the old server sent, plus the gateway's four, in the order the fixtures list them.
META_KEYS = (
    "cost",
    "charge",
    "steps",
    "input_tokens",
    "output_tokens",
    "cached_read_tokens",  # 2026-12-05: parts of input_tokens read from a prompt cache
    "cached_write_tokens",  # and written to one
    "worker_model",
    "p_solve",
    "ranked",
    "final_model",
    "verified",
    "escalated",
    "tool_calls",  # only when present
    "request_id",
    "supplier",
    "served_by",  # the supplier's public name (labels.served_by), never an id or a hotkey
    "upstream_class",
    "route_ref",
    "parity_record",
)


def _pico(n: int, what: str) -> int:
    if isinstance(n, bool) or not isinstance(n, int):
        raise MoneyError(f"{what} must be an integer picodollar amount, got {type(n).__name__}")
    if n < 0:
        raise MoneyError(f"{what} must not be negative, got {n}")
    return n


def _micro_rounded(pico: int, what: str = "pico") -> int:
    # Round half up, on the integer. This is a display value, so nearest is the honest choice.
    return (_pico(pico, what) + PICO_PER_MICRO // 2) // PICO_PER_MICRO


def display_usd(pico: int) -> float:
    """Picodollars -> dollars as a JSON number rounded to 6 places. Display only."""
    return _micro_rounded(pico) / (PICO_PER_USD // PICO_PER_MICRO)


def cost_header(pico: int) -> str:
    """The ``X-Fugal-Cost-USD`` value: exactly 6 decimal places."""
    micro = _micro_rounded(pico)
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


def charge_header(bill_pico: int, cap_pico: int | None = None) -> str:
    """The ``X-Fugal-Charge-USD`` value: exactly what the ledger bills, in micro-dollars
    rounded as billing rounds (``money.pico_to_micro_charge``: up, never above the
    official-price cap ``cap_pico`` when one applies), 6 decimal places."""
    micro = pico_to_micro_charge(_pico(bill_pico, "bill_pico"), cap_pico)
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


def charge_usd(bill_pico: int, cap_pico: int | None = None) -> float:
    """``fugal.charge``: what was billed, as billing rounds it, in dollars."""
    micro = pico_to_micro_charge(_pico(bill_pico, "bill_pico"), cap_pico)
    return micro / (PICO_PER_USD // PICO_PER_MICRO)


@dataclass(frozen=True)
class Step:
    """One priced call in ``meta.steps``. Route once, call once: there is one worker step."""

    role: str
    model: str
    cost_pico: int


def route_ref(route_id: str) -> str:
    """A reference to the route that served, without naming it: the first 16 hex of the
    sha256 of its route id. Whoever knows a route id (the parity tool, an operator) can tell
    whether an answer came from that route; nobody learns a miner's worker ids from it."""
    import hashlib

    return hashlib.sha256(route_id.encode("utf-8")).hexdigest()[:16]


def build_meta(
    *,
    cost_pico: int,
    steps: Sequence[Step],
    input_tokens: int,
    output_tokens: int,
    worker_model: str,
    p_solve: float | None,
    ranked: Sequence[str] | None,
    final_model: str,
    request_id: str,
    supplier: str,
    parity_record: Any = None,
    tool_calls: Sequence[dict[str, Any]] | None = None,
    upstream_class: str | None = None,
    charge_pico: int | None = None,
    route_id: str | None = None,
    served_by: str | None = None,
    cached_read_tokens: int = 0,
    cached_write_tokens: int = 0,
    charge_cap_pico: int | None = None,
) -> dict[str, Any]:
    """The ``fugal`` meta object (non-streaming bodies, final chat chunk, ``message_delta``).

    ``verified`` and ``escalated`` are always false: there is no verifier. ``tool_calls`` is
    the supplier's OpenAI-shaped list and is included only when non-empty. ``p_solve`` and
    ``ranked`` are None for a named-model request (no route happened).

    ``upstream_class`` is, for a miner route, the class of the upstream its relay called
    (None otherwise). ``served_by`` is the public name of who served it
    (``labels.served_by``: a company, a class description, or "Independent operator (TEE)
    via <company>" for a miner); never a route id or hotkey. ``supplier`` is the raw
    supplier id: the id an API key's supplier list names. Removed 2026-12-14 with presets
    (launch gate 11): ``supplier_class``, ``supply_tier``, ``preset``.
    """
    meta: dict[str, Any] = {
        "cost": display_usd(cost_pico),
        # What the buyer is charged (the bill), for display; 0 on the free tier. ``cost``
        # stays the supplier's cost, as the old server sent it.
        "charge": charge_usd(cost_pico if charge_pico is None else charge_pico, charge_cap_pico),
        "steps": [
            {"role": s.role, "model": s.model, "cost": display_usd(s.cost_pico)} for s in steps
        ],
        "input_tokens": int(input_tokens),
        "output_tokens": int(output_tokens),
        # Prompt caching (2026-12-05, additive): the parts of input_tokens read from and
        # written to a prompt cache.
        "cached_read_tokens": int(cached_read_tokens),
        "cached_write_tokens": int(cached_write_tokens),
        "worker_model": worker_model,
        "p_solve": p_solve,
        "ranked": None if ranked is None else list(ranked),
        "final_model": final_model,
        "verified": False,
        "escalated": False,
    }
    if tool_calls:
        meta["tool_calls"] = list(tool_calls)
    meta["request_id"] = request_id
    meta["supplier"] = supplier
    meta["served_by"] = served_by
    meta["upstream_class"] = upstream_class
    meta["route_ref"] = route_ref(route_id) if route_id else None
    meta["parity_record"] = parity_record
    return meta


def route_event(
    model: str,
    p_solve: float | None,
    alternatives: Sequence[str],
    scores_are_odds: bool,
) -> dict[str, Any]:
    """The ``route`` stage event, sent before any text. Absent for a named-model request.
    ``p_solve`` is null when the scores are not odds (``scores_are_odds`` false)."""
    return {
        "stage": "route",
        "model": model,
        "p_solve": p_solve,
        "alternatives": list(alternatives),
        "scores_are_odds": bool(scores_are_odds),
    }


def worker_event(model: str, cost_pico: int, cost_total_pico: int) -> dict[str, Any]:
    """The ``worker`` stage event, sent after the text, with the cost."""
    return {
        "stage": "worker",
        "model": model,
        "cost": display_usd(cost_pico),
        "cost_total": display_usd(cost_total_pico),
    }
