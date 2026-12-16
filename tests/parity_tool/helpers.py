"""Builders for the parity tool tests: entries, candidates, question sets and fake
suppliers. Nothing here calls a network or holds a real key; signing keys are generated in
memory per test run."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

from fugal_gateway.contracts.money import Usage
from fugal_gateway.contracts.types import (
    Cost,
    Delta,
    DeltaKind,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
)
from fugal_gateway.parity_tool import (
    Mode,
    ParityRun,
    RunOptions,
    parse_candidate,
    parse_entry,
    parse_question_set,
)
from fugal_gateway.suppliers.base import compute_cost
from fugal_gateway.suppliers.mock import MockScript, MockSupplier

ENTRY_DOC: dict[str, Any] = {
    "entry_id": "example/open-70b@high",
    "request_fields": {
        "model": "example/open-70b",
        "max_tokens": 512,
        "reasoning": {"effort": "high"},
        "provider": {"order": ["alpha"], "allow_fallbacks": False},
    },
    "system_prompt": "House prompt.",
    "price": {"in_pico": 500_000, "out_pico": 2_000_000},
    "menu_hash": "menu-test-1",
    "protocol": 4,
}

CANDIDATE_DOC: dict[str, Any] = {
    "route": {
        "route_id": "host-example:example/open-70b",
        "supplier_id": "host-example",
        "class": "attested_host",
        "product_id": "example/open-70b",
        "upstream_model": "org/open-70b-instruct",
        "cost_source": "priced",
        "price": {"in_pico": 300_000, "out_pico": 1_000_000},
    },
    "upstream_host": "llm.host-example.test",
}

LIVE_FLAGS = {"approval_ref": "owner-ok-test-0001", "max_spend_pico": 10**12, "yes_spend": True}


def entry(**over: Any):
    return parse_entry({**ENTRY_DOC, **over})


def candidate(route_over: Mapping[str, Any] | None = None, **over: Any):
    doc = json.loads(json.dumps(CANDIDATE_DOC))
    doc["route"].update(route_over or {})
    doc.update(over)
    return parse_candidate(doc)


def question_lines(n: int) -> bytes:
    """``n`` exact-match questions whose answer is ``ans-<i>``."""
    return b"".join(
        json.dumps(
            {
                "id": f"q{i:04d}",
                "prompt": f"Question {i}: reply ans-{i}",
                "grade": {"kind": "exact", "answer": f"ans-{i}"},
            }
        ).encode()
        + b"\n"
        for i in range(n)
    )


def qset(n: int = 100, set_id: str = "test-set"):
    return parse_question_set(question_lines(n), set_id)


def qindex(req: UpstreamRequest) -> int:
    """Which question a request carries (from the user message)."""
    user = req.messages[-1]["content"]
    return int(user.split(":")[0].split()[1])


DEFAULT_USAGE = Usage(input_tokens=30, output_tokens=4)
Answer = Callable[[int], str | None]  # question index -> answer text, or None to fail


class FakeSupplier:
    """A ``Supplier`` that answers from a function. No network. Records every call."""

    def __init__(
        self,
        cls: SupplierClass,
        answer: Answer,
        *,
        supplier_id: str = "fake",
        raw_cost: str | None = None,
        usage: Usage = DEFAULT_USAGE,
        base_url: str = "https://llm.host-example.test/v1",
    ) -> None:
        self.supplier_id = supplier_id
        self.cls = cls
        self.base_url = base_url  # its host is the candidate's upstream_host
        self.answer = answer
        self.raw_cost = raw_cost
        self.usage = usage
        self.calls: list[tuple[SupplierRoute, UpstreamRequest, str]] = []

    def routes(self):
        return ()

    def cost(self, route: SupplierRoute, usage: Usage, raw_cost: str | None) -> Cost:
        return compute_cost(route, usage, raw_cost)

    def stream(
        self, route: SupplierRoute, req: UpstreamRequest, *, request_id: str
    ) -> AsyncIterator[Delta]:
        self.calls.append((route, req, request_id))
        return self._play(qindex(req))

    async def _play(self, i: int) -> AsyncIterator[Delta]:
        text = self.answer(i)
        if text is None:
            yield Delta(kind=DeltaKind.ERROR, text="The model provider is not available")
            return
        yield Delta(kind=DeltaKind.TEXT, text=text)
        yield Delta(kind=DeltaKind.USAGE, usage=self.usage, raw_cost=self.raw_cost)
        yield Delta(kind=DeltaKind.DONE, finish_reason="stop")


class RaisingSupplier:
    """A supplier that must never be touched. ``touched`` records any attempt, because an
    exception raised inside a call would be counted by the tool as a failed call."""

    def __init__(self, cls: SupplierClass = SupplierClass.AGGREGATOR) -> None:
        self.supplier_id = "raising"
        self.cls = cls
        self.touched = False

    def routes(self):
        self.touched = True
        raise AssertionError("routes() must not be called")

    def stream(self, route, req, *, request_id):
        self.touched = True
        raise AssertionError("a paid call was attempted")

    def cost(self, route, usage, raw_cost):
        self.touched = True
        raise AssertionError("cost() must not be called")


def right(i: int) -> str:
    return f"ans-{i}"


def mock_suppliers(answer: str = "mock") -> tuple[MockSupplier, MockSupplier]:
    s = MockScript(chunks=(answer,), usage=Usage(input_tokens=20, output_tokens=5))
    return (
        MockSupplier(supplier_id="openrouter", cls=SupplierClass.AGGREGATOR, scripts=[s]),
        MockSupplier(supplier_id="host-example", cls=SupplierClass.ATTESTED_HOST, scripts=[s]),
    )


def make_run(
    tmp_path: Path,
    *,
    pinned,
    cand,
    mode: Mode = Mode.LIVE,
    n: int = 100,
    questions=None,
    entry_=None,
    candidate_=None,
    results: str = "results.jsonl",
    **opts: Any,
) -> ParityRun:
    if mode is Mode.LIVE:
        opts = {**LIVE_FLAGS, **opts}
    return ParityRun(
        entry=entry_ or entry(),
        candidate=candidate_ or candidate(),
        questions=questions or qset(n),
        pinned_supplier=pinned,
        candidate_supplier=cand,
        options=RunOptions(mode=mode, **opts),
        results_path=tmp_path / results,
    )
