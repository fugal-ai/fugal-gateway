"""Running both arms of a parity check: safely, resumably, with a spend cap.

Safety is built into this class, not left to the command line:

- **Mock is the default.** In mock mode both suppliers must be ``MockSupplier``s; any
  other supplier is refused before a single call, so a mock run cannot reach a real
  upstream by mistake.
- **Live needs every flag.** ``Mode.LIVE`` needs an approval reference, a spend cap and
  an explicit yes-spend, and both arms must have price rows (so the spend can be
  estimated and capped). Missing any one: ``Refused``, before any call.
- **Miner routes** (one worker's route id: a record for it says nothing about another
  worker) are tested through a gateway (``parity_tool/gateway.py``), and only when the
  relay path carries every setting of the entry's pinned request
  (``suppliers/carry.py``): a setting it cannot carry refuses the run before any call.
  Each answer must come from the named route (``meta.route_ref``) or it counts as failed.
- **The cap is enforced per call.** Before each call its worst case (every token of
  ``max_tokens`` used) is reserved against the cap; a call that would not fit is not
  started. If actual spend passes the cap anyway (a supplier reporting more than its
  price row implies) the run stops starting calls. Either way the run ends with
  ``SpendCapReached`` and no record; the results file keeps what was paid for.
- **Resumable.** Each finished call is appended to a JSONL results file and fsynced
  before the next one is counted. A rerun with the same inputs reads the file and calls
  only what is missing, so an interrupted paid run is not paid for twice: only the
  calls that were in flight at the moment of the interruption (at most ``concurrency``)
  are made again.

A failed call (an ERROR delta, an exception, a stream that ends without DONE) is a wrong
answer for that arm and is counted as a failure. Only ids, token counts, money and the
graded answer text of the tool's OWN question set go in the results file; no supplier
response body or key is ever logged.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from fugal_gateway.contracts.money import MoneyError, PriceRow, Usage, ceil_div, price
from fugal_gateway.contracts.types import (
    DeltaKind,
    Supplier,
    SupplierClass,
    SupplierRoute,
    UpstreamRequest,
    canonical_json,
)
from fugal_gateway.suppliers.base import StreamAccount
from fugal_gateway.suppliers.carry import pick_carry_problems
from fugal_gateway.suppliers.mock import MockSupplier

from .inputs import CandidateRoute, RouterEntry
from .questions import Question, QuestionSet
from .stats import TostResult, paired_tost

log = logging.getLogger("fugal_gateway.parity_tool")

PINNED, CANDIDATE = "pinned", "candidate"
ARMS = (PINNED, CANDIDATE)
RESULTS_FORMAT = "fugal.parity-results/1"
MAX_ANSWER_CHARS = 64 * 1024  # what is kept of one answer for re-grading
TOKEN_OVERHEAD = 64  # chat framing tokens added to the worst-case input estimate


class Mode(StrEnum):
    MOCK = "mock"
    LIVE = "live"


class Refused(Exception):
    """The run may not start. The message is safe to print (it never holds a secret)."""


class SpendCapReached(Exception):
    def __init__(self, spent_pico: int, cap_pico: int) -> None:
        super().__init__("the spend cap was reached; no record was written")
        self.spent_pico = spent_pico
        self.cap_pico = cap_pico


class ResultsFileError(ValueError):
    pass


@dataclass(frozen=True)
class RunOptions:
    mode: Mode = Mode.MOCK
    approval_ref: str | None = None
    max_spend_pico: int | None = None
    yes_spend: bool = False
    concurrency: int = 4
    margin_bp: int = 200
    alpha_bp: int = 500


@dataclass(frozen=True)
class ArmResult:
    qid: str
    arm: str
    ok: bool  # the call finished with DONE
    correct: bool
    tokens_in: int
    tokens_out: int
    cost_pico: int
    usage_known: bool  # a usage frame arrived (a failed call without one may still bill)
    error: str = ""  # the adapter's masked message, never an upstream body
    answer: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"kind": "result", **dataclasses.asdict(self)}

    @classmethod
    def from_json(cls, obj: Mapping[str, Any]) -> ArmResult:
        try:
            r = cls(**{f.name: obj[f.name] for f in dataclasses.fields(cls)})
        except (KeyError, TypeError):
            raise ResultsFileError("a result line is missing fields") from None
        for name in ("tokens_in", "tokens_out", "cost_pico"):
            v = getattr(r, name)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ResultsFileError(f"a result line has a bad {name}")
        if r.arm not in ARMS:
            raise ResultsFileError("a result line names an unknown arm")
        return r


@dataclass(frozen=True)
class ArmSummary:
    correct: int
    n: int
    failed: int
    tokens_in: int
    tokens_out: int
    cost_pico: int

    def as_record_arm(self) -> dict[str, int]:
        return {
            "correct": self.correct,
            "n": self.n,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_pico": self.cost_pico,
        }


@dataclass(frozen=True)
class Estimate:
    """Worst-case spend for the calls still to make: every answer at ``max_tokens``."""

    calls: int
    calls_done: int
    upper_pico: int
    priced: bool  # both arms had a price row; otherwise ``upper_pico`` is not a bound


@dataclass(frozen=True)
class RunOutcome:
    pinned: ArmSummary
    candidate: ArmSummary
    test: TostResult
    spent_pico: int
    calls_made: int  # by this invocation (a resumed run reuses the rest)
    results_path: Path
    results_sha256: str


def usd_text(pico: int) -> str:
    """Dollars rounded UP to the cent, for the ``[PAID ~$X]`` line. Display only."""
    cents = ceil_div(pico, 10**10)
    return f"{cents // 100}.{cents % 100:02d}"


# --------------------------------------------------------------------------- results file


class ResultsFile:
    """Append-only JSONL: one header line binding the file to its run, then one line per
    finished call. Written with fsync per line, so a crash loses at most the call in
    flight. A torn last line (a crash mid-write) is cut off on reopen."""

    def __init__(self, path: Path, header: Mapping[str, Any]) -> None:
        self.path = Path(path)
        self.header = {"kind": "header", "format": RESULTS_FORMAT, **header}

    def open(self) -> dict[tuple[str, str], ArmResult]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists() or self.path.stat().st_size == 0:
            self._write_line(self.header, truncate=True)
            return {}
        raw = self.path.read_bytes()
        cut = raw.rfind(b"\n") + 1
        if cut < len(raw):
            log.warning("results file: dropping a torn last line (an interrupted write)")
            with open(self.path, "r+b") as f:
                f.truncate(cut)
                f.flush()
                os.fsync(f.fileno())
            raw = raw[:cut]
        lines = raw.splitlines()
        if not lines:
            self._write_line(self.header, truncate=True)
            return {}
        try:
            head = json.loads(lines[0])
        except ValueError:
            raise ResultsFileError("results file header is not JSON") from None
        if head != self.header:
            diff = sorted(
                k
                for k in set(head) | set(self.header)
                if head.get(k) != self.header.get(k)  # type: ignore[union-attr]
            )
            raise ResultsFileError(
                f"results file belongs to a different run (differs in: {', '.join(diff)}); "
                "use another --results path or remove it"
            )
        done: dict[tuple[str, str], ArmResult] = {}
        for line in lines[1:]:
            try:
                obj = json.loads(line)
            except ValueError:
                raise ResultsFileError("a results line is not JSON") from None
            r = ArmResult.from_json(obj)
            done[(r.qid, r.arm)] = r  # a duplicate (should not happen) keeps the latest
        return done

    def append(self, r: ArmResult) -> None:
        self._write_line(r.to_json())

    def sha256(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def _write_line(self, obj: Mapping[str, Any], *, truncate: bool = False) -> None:
        with open(self.path, "wb" if truncate else "ab") as f:
            f.write(canonical_json(obj) + b"\n")
            f.flush()
            os.fsync(f.fileno())


# --------------------------------------------------------------------------- the run


class ParityRun:
    def __init__(
        self,
        *,
        entry: RouterEntry,
        candidate: CandidateRoute,
        questions: QuestionSet,
        pinned_supplier: Supplier,
        candidate_supplier: Supplier,
        options: RunOptions,
        results_path: str | os.PathLike[str],
        request_id_prefix: str = "parity",
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        self.entry = entry
        self.candidate = candidate
        self.questions = questions
        self.options = options
        self._suppliers = {PINNED: pinned_supplier, CANDIDATE: candidate_supplier}
        self._routes = {PINNED: entry.pinned_route(), CANDIDATE: candidate.route}
        self._rows: dict[str, PriceRow | None] = {
            PINNED: entry.price,
            CANDIDATE: candidate.route.price,
        }
        self._prefix = request_id_prefix
        self._on_progress = on_progress
        self._results = ResultsFile(
            Path(results_path),
            {
                "entry_id": entry.entry_id,
                "entry_request_sha256": entry.request_sha256,
                "route_id": candidate.route.route_id,
                "upstream_model": candidate.route.upstream_model,
                "supplier_class": candidate.route.cls.value,
                "set_id": questions.set_id,
                "set_sha256": questions.sha256,
                "mode": options.mode.value,
            },
        )
        self._done: dict[tuple[str, str], ArmResult] | None = None
        self._spent = 0
        self._reserved = 0
        self._abort = False
        self._calls_made = 0

    # ---- safety

    def check_may_run(self) -> None:
        """Raise ``Refused`` unless this run is allowed to make its calls. Makes no call."""
        o = self.options
        if self.candidate.route.cls is SupplierClass.MINER:
            self._check_miner()
        if self.candidate.route.pinned or self.candidate.route.route_id == (
            self._routes[PINNED].route_id
        ):
            raise Refused("the candidate is the pinned route itself")
        if self.candidate.route.product_id != self.entry.model:
            raise Refused(
                "the candidate route serves another product than the entry's model; the "
                "selector never lets another model serve a pick"
            )
        if isinstance(o.concurrency, bool) or not isinstance(o.concurrency, int):
            raise Refused("concurrency must be an integer")
        if not 1 <= o.concurrency <= 64:
            raise Refused("concurrency must be between 1 and 64")
        if o.mode is Mode.MOCK:
            for arm, s in self._suppliers.items():
                if not isinstance(s, MockSupplier):
                    raise Refused(
                        f"mock mode runs only against the mock supplier ({arm} arm is not one); "
                        "a real supplier needs --live and its flags"
                    )
            return
        if o.mode is not Mode.LIVE:
            raise Refused("unknown mode")
        if not (o.approval_ref or "").strip():
            raise Refused("a live run needs --approval-ref (the owner's approval for THIS run)")
        cap = o.max_spend_pico
        if cap is None or isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
            raise Refused("a live run needs --max-usd, a positive spend cap")
        if not self.estimate().priced:
            raise Refused(
                "a live run needs a price row for both arms (the entry's menu price and the "
                "candidate route's price) so the spend can be estimated and capped"
            )
        if self.questions.smoke:
            raise Refused("the built-in smoke set is not an evaluation; it never runs live")
        if o.yes_spend is not True:
            raise Refused("stopping before any paid call: pass --yes-spend to spend money")

    def _check_miner(self) -> None:
        """A miner candidate: the relay path must carry the entry's pinned request whole,
        and the gateway must send its token budget unclamped. Refuses loudly otherwise."""
        relay = self.candidate.relay or {}
        if not relay:
            raise Refused("a miner candidate needs its relay path (relay: provider, wire)")
        problems = pick_carry_problems(
            wire=str(relay.get("wire")),
            provider=str(relay.get("provider")),
            request_fields=self.entry.request_fields,
            temperature=self.entry.temperature,
            extra_allowlist=relay.get("extra_allowlist", ()),
            reasoning_allowed=relay.get("reasoning") or {},
            force_body=relay.get("force_body") or {},
            force_siblings=relay.get("force_body_siblings"),
        )
        if problems:
            raise Refused(
                "the miner path cannot carry this entry's pinned request unchanged: "
                + ", ".join(problems)
                + " (a run on a different call would certify the wrong thing)"
            )
        gw = self.candidate.gateway
        if gw is not None and self.entry.max_tokens > int(gw["product_max_output_tokens"]):
            raise Refused(
                f"the gateway caps {self.candidate.route.product_id} at "
                f"{gw['product_max_output_tokens']} output tokens, below the entry's "
                f"{self.entry.max_tokens}: the miner arm would get another budget"
            )
        if self.options.mode is Mode.LIVE and gw is None:
            raise Refused("a live run on a miner route needs the gateway to call (gateway: ...)")

    # ---- planning (no calls)

    def _load_done(self) -> dict[tuple[str, str], ArmResult]:
        if self._done is None:
            self._done = self._results.open()
            known = {q.qid: q for q in self.questions.questions}
            for (qid, _arm), r in list(self._done.items()):
                if qid not in known:
                    raise ResultsFileError(f"results file has an unknown question {qid!r}")
                if r.ok:  # re-grade: the stored answer, not the stored verdict, is the truth
                    self._done[(qid, _arm)] = dataclasses.replace(
                        r, correct=known[qid].grade(r.answer)
                    )
        return self._done

    def worst_case_pico(self, arm: str, q: Question) -> int | None:
        row = self._rows[arm]
        if row is None:
            return None
        text = self.entry.system_prompt + q.prompt
        tokens_in = len(text.encode("utf-8")) + TOKEN_OVERHEAD  # a token is at least a byte
        return price(row, Usage(input_tokens=tokens_in, output_tokens=self.entry.max_tokens))

    def estimate(self) -> Estimate:
        done = self._load_done()
        total, calls, priced = 0, 0, True
        for q in self.questions.questions:
            for arm in ARMS:
                if (q.qid, arm) in done:
                    continue
                calls += 1
                w = self.worst_case_pico(arm, q)
                if w is None:
                    priced = False
                else:
                    total += w
        return Estimate(calls=calls, calls_done=len(done), upper_pico=total, priced=priced)

    # ---- running

    def request_for(self, arm: str, q: Question) -> UpstreamRequest:
        """The same request for both arms: the entry's pinned fields, system prompt and
        settings. ``model`` is the route's upstream model (the adapters send that anyway);
        ``extra`` carries every other pinned field, and each adapter drops what its
        upstream does not accept."""
        fields_ = dict(self.entry.request_fields)
        fields_.pop("model")
        max_tokens = fields_.pop("max_tokens")
        messages: list[dict[str, str]] = []
        if self.entry.system_prompt:
            messages.append({"role": "system", "content": self.entry.system_prompt})
        messages.append({"role": "user", "content": q.prompt})
        return UpstreamRequest(
            model=self._routes[arm].upstream_model,
            messages=messages,
            max_tokens=max_tokens,
            stream=True,
            temperature=self.entry.temperature,
            extra=fields_,
            timeout_s=self.entry.timeout_s,
        )

    async def run(self) -> RunOutcome:
        self.check_may_run()  # every time, whoever calls: no flags, no calls
        done = self._load_done()
        self._spent = sum(r.cost_pico for r in done.values()) + sum(
            self._unknown_cost(r) for r in done.values()
        )
        cap = self.options.max_spend_pico if self.options.mode is Mode.LIVE else None
        if cap is not None and self._spent > cap:
            raise SpendCapReached(self._spent, cap)
        todo = [
            (arm, q) for q in self.questions.questions for arm in ARMS if (q.qid, arm) not in done
        ]
        sem = asyncio.Semaphore(self.options.concurrency)
        total = len(self.questions.questions) * len(ARMS)

        async def job(arm: str, q: Question) -> None:
            async with sem:
                if self._abort:
                    return
                worst = self.worst_case_pico(arm, q) or 0
                if cap is not None and self._spent + self._reserved + worst > cap:
                    self._abort = True
                    return
                self._reserved += worst
                try:
                    r = await self._call(arm, q)
                except BaseException:
                    self._abort = True  # interrupted: start nothing more
                    raise
                finally:
                    self._reserved -= worst
                self._calls_made += 1
                self._results.append(r)
                done[(q.qid, arm)] = r
                self._spent += r.cost_pico + self._unknown_cost(r)
                if cap is not None and self._spent > cap:
                    self._abort = True
                if self._on_progress is not None:
                    self._on_progress(len(done), total)

        tasks = [asyncio.ensure_future(job(arm, q)) for arm, q in todo]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            # Interrupted: stop every other call now. What finished is on disk; at most
            # the calls in flight (no more than ``concurrency``) are made again on resume.
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if self._abort or any(
            (q.qid, a) not in done for q in self.questions.questions for a in ARMS
        ):
            raise SpendCapReached(self._spent, cap or 0)
        return self._outcome(done)

    def _unknown_cost(self, r: ArmResult) -> int:
        """A call that failed without a usage frame may still have billed. For the cap it
        counts at its worst case; the record's ``cost_pico`` holds only what is known."""
        if r.usage_known:
            return 0
        q = next(q for q in self.questions.questions if q.qid == r.qid)
        return self.worst_case_pico(r.arm, q) or 0

    async def _call(self, arm: str, q: Question) -> ArmResult:
        route, supplier = self._routes[arm], self._suppliers[arm]
        req = self.request_for(arm, q)
        acct = StreamAccount()
        parts: list[str] = []
        size = 0
        ok, error = False, ""
        try:
            stream = supplier.stream(route, req, request_id=f"{self._prefix}:{q.qid}:{arm}")
            async for d in stream:
                acct.observe(d)
                if d.kind is DeltaKind.TEXT and size < MAX_ANSWER_CHARS:
                    parts.append(d.text)
                    size += len(d.text)
                elif d.kind is DeltaKind.ERROR:
                    error = (d.text or "error")[:200]
                    break
                elif d.kind is DeltaKind.DONE:
                    ok = True
                    break
        except Exception as e:  # adapters never raise; a test double or a bug might
            error = f"call failed ({type(e).__name__})"
        if not ok and not error:
            error = "the stream ended without DONE"
        usage = acct.usage
        cost = self._cost(arm, route, supplier, usage, acct.raw_cost) if usage is not None else 0
        answer = "".join(parts)[:MAX_ANSWER_CHARS]
        if not ok:
            log.info("parity: %s arm failed on %s: %s", arm, q.qid, error)
        return ArmResult(
            qid=q.qid,
            arm=arm,
            ok=ok,
            correct=ok and q.grade(answer),
            tokens_in=usage.input_tokens if usage else 0,
            tokens_out=usage.output_tokens if usage else 0,
            cost_pico=cost,
            usage_known=usage is not None,
            error=error,
            answer=answer,
        )

    def _cost(
        self,
        arm: str,
        route: SupplierRoute,
        supplier: Supplier,
        usage: Usage,
        raw_cost: str | None,
    ) -> int:
        try:
            pico = supplier.cost(route, usage, raw_cost).pico
        except (MoneyError, ValueError, TypeError):
            pico = None
        if isinstance(pico, bool) or not isinstance(pico, int) or pico < 0:
            row = self._rows[arm]
            pico = price(row, usage) if row is not None else 0
            log.warning("parity: %s arm cost not reported; priced from its row", arm)
        return pico

    def _outcome(self, done: Mapping[tuple[str, str], ArmResult]) -> RunOutcome:
        def summary(arm: str) -> ArmSummary:
            rs = [done[(q.qid, arm)] for q in self.questions.questions]
            return ArmSummary(
                correct=sum(r.correct for r in rs),
                n=len(rs),
                failed=sum(not r.ok for r in rs),
                tokens_in=sum(r.tokens_in for r in rs),
                tokens_out=sum(r.tokens_out for r in rs),
                cost_pico=sum(r.cost_pico for r in rs),
            )

        pairs = [
            (done[(q.qid, PINNED)].correct, done[(q.qid, CANDIDATE)].correct)
            for q in self.questions.questions
        ]
        test = paired_tost(pairs, margin_bp=self.options.margin_bp, alpha_bp=self.options.alpha_bp)
        p, c = summary(PINNED), summary(CANDIDATE)
        return RunOutcome(
            pinned=p,
            candidate=c,
            test=test,
            spent_pico=p.cost_pico + c.cost_pico,
            calls_made=self._calls_made,
            results_path=self._results.path,
            results_sha256=self._results.sha256(),
        )
