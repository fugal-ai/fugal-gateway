"""parity_run: create a signed parity record for one (router entry, candidate route) pair.

    uv run python -m tools.parity_run --entry entry.json --candidate route.json --smoke
    uv run python -m tools.parity_run --entry entry.json --candidate route.json \\
        --questions set.jsonl --key-file ~/.config/fugal/parity.key

Mock mode is the default: both arms are the mock supplier, nothing real is called, and the
record's verdict is always ``mock`` (which never makes a route eligible).

A live run calls real models and costs money. It needs ALL of ``--live``,
``--approval-ref <text>``, ``--max-usd <amount>`` and ``--key-file``; it prints a
``[PAID ~$X]`` upper estimate and stops there unless ``--yes-spend`` is also given.
See docs/PARITY.md.

Exit codes: 0 record written; 2 refused (flags, inputs, safety); 3 spend cap reached
(results kept for resume, no record); 1 anything else.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fugal_gateway.contracts.money import MoneyError, Usage, pico_to_usd_text, usd_text_to_pico
from fugal_gateway.contracts.types import Supplier, SupplierClass
from fugal_gateway.parity_tool import (
    CandidateRoute,
    InputError,
    Mode,
    ParityRun,
    QuestionSetError,
    Refused,
    ResultsFileError,
    RouterEntry,
    RunOptions,
    SpendCapReached,
    build_record,
    load_candidate,
    load_entry,
    load_question_set,
    load_signing_key,
    sign_and_write,
    smoke_set,
    usd_text,
)
from fugal_gateway.parity_tool.record import new_record_id, now_iso
from fugal_gateway.selection.parity import ParityError, key_id_for, record_path
from fugal_gateway.suppliers.mock import MockScript, MockSupplier

SupplierFactory = Callable[[Mode, RouterEntry, CandidateRoute], tuple[Supplier, Supplier]]

DEFAULT_OUT = "parity"
DEFAULT_RUNS = "var/parity-runs"
SMOKE_SIZE = 50
FULL_MIN = 2141  # questions_needed(1000): 2-point margin, 10% discordance, 80% power
MOCK_ANSWER = MockScript(chunks=("mock answer",), usage=Usage(input_tokens=20, output_tokens=5))


def default_suppliers(
    mode: Mode, entry: RouterEntry, candidate: CandidateRoute
) -> tuple[Supplier, Supplier]:
    """Mock: two mock suppliers. Live: OpenRouter for the pinned arm (key read from
    ``OPENROUTER_API_KEY`` at call time) and the candidate's own adapter config."""
    if mode is Mode.MOCK:
        return (
            MockSupplier(
                supplier_id="openrouter", cls=SupplierClass.AGGREGATOR, scripts=[MOCK_ANSWER]
            ),
            MockSupplier(
                supplier_id=candidate.route.supplier_id,
                cls=candidate.route.cls,
                scripts=[MOCK_ANSWER],
            ),
        )
    from fugal_gateway.suppliers.openai_compat import OpenAICompatSupplier
    from fugal_gateway.suppliers.openrouter import OpenRouterSupplier

    if candidate.route.cls is SupplierClass.MINER:
        from fugal_gateway.parity_tool.gateway import GatewaySupplier

        if candidate.gateway is None:
            raise Refused("a live run on a miner route needs the gateway to call (gateway: ...)")
        return OpenRouterSupplier(), GatewaySupplier(
            candidate.route, candidate.gateway, relay=candidate.relay
        )
    if candidate.supplier_config is None:
        raise Refused("a live run needs the candidate's supplier config (the 'supplier' object)")
    return OpenRouterSupplier(), OpenAICompatSupplier.from_config(candidate.supplier_config)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="parity_run",
        description="Run a parity check and write a signed parity record (mock by default).",
    )
    p.add_argument("--entry", required=True, help="router entry JSON (docs/PARITY.md)")
    p.add_argument("--candidate", required=True, help="candidate route JSON (docs/PARITY.md)")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--questions", help="graded question set (JSONL)")
    src.add_argument(
        "--smoke",
        action="store_true",
        help="the built-in 8-question SMOKE TEST (plumbing only, not an evaluation; mock only)",
    )
    p.add_argument("--set-id", help="name of the question set (default: the file's stem)")
    p.add_argument(
        "--size",
        default=None,
        help="smoke (the first 50 questions: checks the wire and the cost; at 2 points it "
        "cannot pass), full (the whole set; a live full run refuses a set smaller than the "
        f"{FULL_MIN} questions a 2-point margin needs at 10%% discordance), or a number N "
        "(the first N). Default: the whole set, without the full-size check",
    )
    p.add_argument("--out", default=DEFAULT_OUT, help="record root (default: parity)")
    p.add_argument("--results", help="results JSONL (default: under var/parity-runs/)")
    p.add_argument("--key-file", help="Ed25519 signing key FILE (required with --live)")
    p.add_argument("--key-id", help="key id to sign under (default: derived from the key)")
    p.add_argument("--margin-bp", type=int, default=200, help="equivalence margin (default 200)")
    p.add_argument("--alpha-bp", type=int, default=500, help="test level (default 500 = 5%%)")
    p.add_argument("--concurrency", type=int, default=4, help="calls in flight (default 4)")
    live = p.add_argument_group("live run (costs money)")
    live.add_argument("--live", action="store_true", help="call real suppliers")
    live.add_argument("--approval-ref", help="the owner's approval for THIS run")
    live.add_argument("--max-usd", help="spend cap in dollars, e.g. 25 or 12.50")
    live.add_argument("--yes-spend", action="store_true", help="actually make the paid calls")
    return p


def sized(questions, size: str, *, live: bool):
    """The question set cut to ``--size``. A smaller set is a different set: its id says
    so and its hash is of the questions kept, so a record names exactly what was asked."""
    import dataclasses

    from fugal_gateway.parity_tool import questions_needed

    n_all = len(questions.questions)
    if size == "full":
        if live and n_all < FULL_MIN:
            raise ValueError(
                f"--size full: the set has {n_all} questions; a 2-point margin needs about "
                f"{questions_needed(1000)} at 10% discordance (docs/PARITY.md). Use a bigger "
                "set, or --size smoke / --size N knowing it will not pass"
            )
        return questions
    n = SMOKE_SIZE if size == "smoke" else None
    if n is None:
        if not size.isdigit() or int(size) < 1:
            raise ValueError("--size must be smoke, full, or a positive number")
        n = int(size)
    n = min(n, n_all)
    if n == n_all:
        return questions
    kept = tuple(questions.questions[:n])
    import hashlib

    digest = hashlib.sha256(
        "\n".join(f"{q.qid}" for q in kept).encode() + questions.sha256.encode()
    ).hexdigest()
    return dataclasses.replace(
        questions, questions=kept, set_id=f"{questions.set_id}[:{n}]", sha256=digest
    )


def _default_results(entry: RouterEntry, candidate: CandidateRoute, mode: Mode) -> Path:
    path = record_path(DEFAULT_RUNS, entry.request_sha256, candidate.route.route_id)
    return path.with_name(path.name[: -len(".json")] + f".{mode.value}.jsonl")


def main(
    argv: Sequence[str] | None = None,
    *,
    suppliers: SupplierFactory | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser().parse_args(argv)

    def say(msg: str) -> None:
        print(msg, file=out)

    def refuse(msg: str) -> int:
        print(f"parity_run: refused: {msg}", file=err)
        return 2

    mode = Mode.LIVE if args.live else Mode.MOCK
    cap_pico: int | None = None
    if mode is Mode.MOCK:
        stray = [
            f
            for f, v in (
                ("--approval-ref", args.approval_ref),
                ("--max-usd", args.max_usd),
                ("--yes-spend", args.yes_spend),
            )
            if v
        ]
        if stray:
            return refuse(f"{', '.join(stray)} only mean something with --live")
    else:
        missing = [
            f
            for f, v in (
                ("--approval-ref", (args.approval_ref or "").strip()),
                ("--max-usd", args.max_usd),
                ("--key-file", args.key_file),
            )
            if not v
        ]
        if missing:
            return refuse(f"a live run needs {', '.join(missing)}")
        if args.smoke:
            return refuse("the built-in smoke set is not an evaluation; it never runs live")
        try:
            cap_pico = usd_text_to_pico(args.max_usd, round_up=False)
        except MoneyError:
            return refuse("--max-usd must be a plain positive decimal amount of dollars")
        if cap_pico <= 0:
            return refuse("--max-usd must be positive")

    try:
        entry = load_entry(args.entry)
        candidate = load_candidate(args.candidate)
        questions = smoke_set() if args.smoke else load_question_set(args.questions, args.set_id)
    except (InputError, QuestionSetError, OSError) as e:
        return refuse(str(e) if not isinstance(e, OSError) else f"cannot read input ({e.strerror})")
    if not args.smoke and args.size is not None:
        try:
            questions = sized(questions, args.size, live=mode is Mode.LIVE)
        except ValueError as e:
            return refuse(str(e))

    key: Ed25519PrivateKey
    key_id = args.key_id
    if args.key_file:
        try:
            key = load_signing_key(args.key_file)  # before any call: no paid run unsigned
        except ParityError as e:
            return refuse(str(e))
    else:  # mock only (live demands --key-file above)
        key = Ed25519PrivateKey.generate()
        key_id = key_id or "mock-ephemeral:" + key_id_for(key.public_key()).split(":", 1)[1]

    options = RunOptions(
        mode=mode,
        approval_ref=(args.approval_ref or "").strip() or None,
        max_spend_pico=cap_pico,
        yes_spend=bool(args.yes_spend),
        concurrency=args.concurrency,
        margin_bp=args.margin_bp,
        alpha_bp=args.alpha_bp,
    )
    if not 1 <= options.margin_bp <= 10_000 or not 1 <= options.alpha_bp <= 4_999:
        return refuse("--margin-bp must be in 1..10000 and --alpha-bp in 1..4999")
    results = Path(args.results) if args.results else _default_results(entry, candidate, mode)

    try:
        pinned_s, cand_s = (suppliers or default_suppliers)(mode, entry, candidate)
    except Refused as e:
        return refuse(str(e))

    total = len(questions.questions) * 2
    step = max(10, total // 20)

    def progress(done: int, all_: int) -> None:
        if done % step == 0 or done == all_:
            print(f"parity_run: {done}/{all_} calls", file=err)

    try:
        run = ParityRun(
            entry=entry,
            candidate=candidate,
            questions=questions,
            pinned_supplier=pinned_s,
            candidate_supplier=cand_s,
            options=options,
            results_path=results,
            on_progress=progress,
        )
        say(
            f"parity run: mode={mode.value} entry={entry.entry_id} route={candidate.route.route_id}"
        )
        say(f"entry request sha256: {entry.request_sha256}")
        say(
            f"questions: {len(questions.questions)} (set {questions.set_id}, "
            f"sha256 {questions.sha256[:16]}...)"
            + ("  SMOKE TEST, NOT AN EVALUATION" if questions.smoke else "")
        )
        if mode is Mode.LIVE:
            est = run.estimate()
            if est.priced:
                say(
                    f"[PAID ~${usd_text(est.upper_pico)}] upper estimate for {est.calls} calls "
                    f"({est.calls_done} already done and not repeated), every answer at "
                    f"max_tokens={entry.max_tokens}; cap ${usd_text(cap_pico or 0)}"
                )
        run.check_may_run()
    except Refused as e:
        return refuse(str(e))
    except ResultsFileError as e:
        return refuse(str(e))

    started = now_iso()
    try:
        outcome = asyncio.run(run.run())
    except Refused as e:
        return refuse(str(e))
    except SpendCapReached as e:
        print(
            f"parity_run: stopped at the spend cap: spent ${pico_to_usd_text(e.spent_pico)} "
            f"of ${pico_to_usd_text(e.cap_pico)}. No record written. Results kept in "
            f"{results}; rerun with a higher --max-usd (and fresh approval) to resume.",
            file=err,
        )
        return 3

    doc = build_record(
        outcome=outcome,
        entry=entry,
        candidate=candidate,
        questions=questions,
        options=options,
        started_at=started,
        record_id=new_record_id(),
    )
    try:
        signed, path = sign_and_write(doc, key, args.out, key_id)
    except ParityError as e:
        return refuse(str(e))

    for name, a in (("pinned", outcome.pinned), ("candidate", outcome.candidate)):
        say(
            f"{name:9s}: {a.correct}/{a.n} correct, {a.failed} failed, "
            f"tokens {a.tokens_in} in / {a.tokens_out} out, cost ${pico_to_usd_text(a.cost_pico)}"
            + (" (mock prices)" if mode is Mode.MOCK else "")
        )
    say(f"test: {signed['test']['statistic']}")
    if mode is Mode.MOCK:
        say("verdict: mock (a mock record never makes a route eligible)")
    else:
        say(f"verdict: {signed['verdict']}  paid ${pico_to_usd_text(outcome.spent_pico)}")
    say(f"signed by key id: {signed['signature']['key_id']}")
    say(f"record: {path}")
    say(f"results: {outcome.results_path} (sha256 {outcome.results_sha256})")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    sys.exit(main())
