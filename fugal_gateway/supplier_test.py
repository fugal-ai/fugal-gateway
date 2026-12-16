"""``fugal-gateway supplier-test <name> [--model M] [--yes]``: the few-cent checks a
supplier must pass before ``enabled`` is set to true in the suppliers file.

It SPENDS MONEY on the supplier's account (two tiny completions), so it prints a
``[PAID ~$X]`` estimate first and does nothing more unless ``--yes`` is given. It works on
an entry that is still switched off (that is the point) but not on one whose key file is
missing, nor on a reseller whose written resale permission is not recorded
(``permission_granted``).

Checks, one row each (exit 1 if any fails):

1. ``key``: a key is present where the entry says (file of mode 600, or variable).
2. ``non-streamed``: one completion, ``stream: false``, answered in full (key accepted).
3. ``streamed``: the same, streamed, ending normally.
4. ``model echo``: the model the supplier says it ran matches the one asked for (the
   gateway's own rule, ``stream.relay.model_matches``); the echo is shown when not.
5. ``usage``: token counts present and plausible against the gateway's own bounds (input
   above zero and at most the prompt estimate it reserves with; output at most the
   ``max_tokens`` sent).
6. ``cost``: a supplier that reports its cost did so on the streamed call (the stream is
   what buyers get), and, when the route has an estimate row, the report is shown next to
   what the row gives and fails outside the bounds billing applies
   (``billing/cost_bounds.py``: over 100 times the row, another unit such as nano-dollars;
   zero or under a tenth of it); a priced one has a price row on the route.
7. ``latency``: time to the first byte and in total, for both calls (shown, not judged).
8. ``forced fields``: every field the entry's ``request_rules`` force is in the request as
   sent (the supplier's own handling of it cannot be seen from here).

``--all``: instead, ONE tiny streamed call on every catalog route of the supplier (one row
per product: answered, model echo, usage, cost within billing's bounds), plus the forced
fields; the estimate printed first is the sum over the routes. It catches a wrong
upstream model id on any route before a buyer meets it.

``--with KEY=JSON`` (repeatable) adds a buyer parameter to both calls, in the gateway's
shared spelling (``--with stop='["x"]'``, ``--with temperature=0``, ``--with
reasoning='{"effort": "none"}'``): how a catalog capability row is re-verified. A refusal
by the provider (or a route that cannot carry it) fails the two call rows.

Never printed or logged: the key, the prompt, the answer.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from fugal_gateway.billing import cost_bounds
from fugal_gateway.billing.exposure import prompt_tokens
from fugal_gateway.catalog import Catalog
from fugal_gateway.catalog.capabilities import probe_spec
from fugal_gateway.contracts.money import (
    Usage,
    pico_to_usd_text,
    price,
    price_for_size,
    usd_text_to_pico,
)
from fugal_gateway.contracts.types import CostSource, DeltaKind, SupplierRoute, UpstreamRequest
from fugal_gateway.stream.relay import model_matches
from fugal_gateway.supplier_config import (
    SupplierConfigError,
    build_adapter,
    check_entry,
    needs_permission,
)
from fugal_gateway.supplier_config import _key_path as key_path
from fugal_gateway.suppliers.base import (
    USAGE_RECEIPT_REJECTED,
    USAGE_RECEIPT_ZDR_REFUTED,
    RouteSpec,
    key_file_problem,
)
from fugal_gateway.suppliers.rules import violates

MAX_TOKENS = 16
PROMPT = "Reply with the single word: ok"
CALLS = 2
TIMEOUT_S = 60.0


@dataclass
class Row:
    check: str
    ok: bool
    detail: str


@dataclass
class CallResult:
    text_chars: int = 0
    usage: Usage | None = None
    raw_cost: str | None = None
    echo: str | None = None
    done: bool = False
    error: str | None = None
    first_byte_ms: int | None = None
    total_ms: int = 0
    receipt: dict[str, Any] | None = None  # the adapter's last final receipt verdict
    receipt_rejected: bool = False  # a receipt broke a promise on this call
    provider: str | None = None  # the serving host reported on this call, if any


def _messages() -> list[dict[str, Any]]:
    return [{"role": "user", "content": PROMPT}]


def probe_settings(capabilities: Any) -> tuple[int, float, dict[str, Any]]:
    """(token cap, timeout, extra) for the test's calls on a model: ``MAX_TOKENS`` and
    ``TIMEOUT_S`` at least, raised to the model's own probe (catalog ``capabilities``: a
    model that thinks before its first token needs a larger cap, a longer wait and its
    smallest documented reasoning setting)."""
    spec = probe_spec(capabilities)
    extra = {"reasoning": {"effort": spec["effort"]}} if spec["effort"] else {}
    return max(MAX_TOKENS, spec["max_tokens"]), max(TIMEOUT_S, float(spec["timeout_s"])), extra


def estimate_pico(route: SupplierRoute, retail: Any, max_tokens: int = MAX_TOKENS) -> int:
    """Worst case of the test's calls: each at the prompt estimate and ``max_tokens`` out,
    at the route's row (else the product's list price)."""
    row = route.price if route.price is not None else retail
    body = len(json.dumps(_messages()).encode())
    usage = Usage(input_tokens=prompt_tokens(body), output_tokens=max_tokens)
    return CALLS * price(row, usage) if row is not None else 0


async def _call(
    adapter: Any,
    route: SupplierRoute,
    stream: bool,
    probe: tuple[int, float, dict[str, Any]] = (MAX_TOKENS, TIMEOUT_S, {}),
    with_fields: Mapping[str, Any] | None = None,
) -> CallResult:
    cap, timeout_s, extra = probe
    extra = _probe_reasoning(adapter, extra)
    added = dict(with_fields or {})
    temperature = added.pop("temperature", None)
    extra = {**extra, **added}
    req = UpstreamRequest(
        model=route.upstream_model,
        messages=_messages(),
        max_tokens=cap,
        stream=stream,
        temperature=temperature,
        extra=extra,
        timeout_s=timeout_s,
    )
    res = CallResult()
    if hasattr(adapter, "receipt_seen"):
        adapter.receipt_seen = None  # this call's receipt only
    if hasattr(adapter, "last_provider"):
        adapter.last_provider = None
    start = time.monotonic()
    async for d in adapter.stream(route, req, request_id="supplier-test"):
        if res.first_byte_ms is None:
            res.first_byte_ms = int((time.monotonic() - start) * 1000)
        if d.model_echo and res.echo is None:
            res.echo = d.model_echo
        if d.kind is DeltaKind.TEXT:
            res.text_chars += len(d.text)
        elif d.kind is DeltaKind.USAGE and d.text in (
            USAGE_RECEIPT_REJECTED,
            USAGE_RECEIPT_ZDR_REFUTED,
        ):
            res.receipt_rejected = True
        elif d.kind is DeltaKind.USAGE and d.usage is not None:
            res.usage = d.usage
            if d.raw_cost is not None:
                res.raw_cost = d.raw_cost
        elif d.kind is DeltaKind.DONE:
            res.done = True
        elif d.kind is DeltaKind.ERROR:
            res.error = d.text
    res.total_ms = int((time.monotonic() - start) * 1000)
    res.receipt = getattr(adapter, "receipt_seen", None)
    res.provider = getattr(adapter, "last_provider", None)
    return res


def _probe_reasoning(adapter: Any, extra: Mapping[str, Any]) -> dict[str, Any]:
    """The probe's reasoning setting (catalog ``capabilities.probe.effort``) in the form
    this adapter sends: ``reasoning_effort`` where its entry allowlists that field (OpenAI
    direct), the ``reasoning`` object where it allowlists that, else nothing (the cap
    alone), the same rule the miner probe follows for a relay provider with no reasoning
    list."""
    setting = extra.get("reasoning")
    rest = {k: v for k, v in extra.items() if k != "reasoning"}
    allow = getattr(adapter, "extra_allowlist", frozenset())
    effort = setting.get("effort") if isinstance(setting, Mapping) else None
    if not effort:
        return rest
    if "reasoning_effort" in allow:
        return {**rest, "reasoning_effort": effort}
    if "reasoning" in allow:
        return {**rest, "reasoning": {"effort": effort}}
    return rest


def _receipt_row(adapter: Any, r: CallResult) -> Row:
    """For a supplier with an end-of-stream receipt rule (its entry's ``receipt``): the
    streamed call must end with a final receipt that kept every promise (the model asked
    for, no request rewriting, zero retention on a zero-retention route)."""
    status = getattr(adapter, "supplier_status", None)
    problem = status.snapshot().get("receipt_problem") if status is not None else None
    tail = f"; /health would say: {problem}" if problem else ""
    if r.receipt is None:
        return Row(
            "receipt",
            False,
            "no final receipt on the stream (a white-label key strips it, or the receipt "
            "header was not honoured)" + tail,
        )
    if r.receipt_rejected or r.receipt.get("problems"):
        names = ", ".join(r.receipt.get("problems") or ["rejected"])
        return Row("receipt", False, f"final receipt broke: {names}" + tail)
    return Row(
        "receipt",
        True,
        f"final receipt kept every promise; cost stated: {r.receipt.get('cost_stated')}; "
        f"model_lock {r.receipt.get('model_lock')}",
    )


def _usage_rows(name: str, r: CallResult, bound_in: int, cap: int = MAX_TOKENS) -> Row:
    u = r.usage
    if u is None:
        return Row(f"usage ({name})", False, "no usage reported")
    ok = 0 < u.input_tokens <= bound_in and u.output_tokens <= cap
    return Row(
        f"usage ({name})",
        ok,
        f"in {u.input_tokens} (bound {bound_in}), out {u.output_tokens} (max {cap}), "
        f"cached {u.cached_tokens}",
    )


def checks(
    entry: Mapping[str, Any],
    adapter: Any,
    route: SupplierRoute,
    whole: CallResult,
    streamed: CallResult,
    cap: int = MAX_TOKENS,
) -> list[Row]:
    rows: list[Row] = []
    for name, r in (("non-streamed", whole), ("streamed", streamed)):
        detail = "answered" if r.done and r.error is None else (r.error or "no end of answer")
        rows.append(Row(name, r.done and r.error is None, detail))
    echoes = [e for e in (whole.echo, streamed.echo) if e]
    if not echoes:
        rows.append(Row("model echo", False, "the supplier named no model"))
    else:
        bad = [e for e in echoes if not model_matches(route.upstream_model, e)]
        detail = f"asked {route.upstream_model}, got {', '.join(sorted(set(echoes)))}"
        rows.append(Row("model echo", not bad, detail))
    bound_in = prompt_tokens(len(json.dumps(_messages()).encode()))
    rows.append(_usage_rows("non-streamed", whole, bound_in, cap))
    rows.append(_usage_rows("streamed", streamed, bound_in, cap))
    if route.cost_source is CostSource.REPORTED:
        ok = streamed.raw_cost is not None
        detail = f"reported ${streamed.raw_cost}" if ok else "no cost reported on the stream"
        if ok and route.price is not None and streamed.usage is not None:
            # The unit check: a supplier that documents more than one cost field (SayGM:
            # usage.cost and cost_nano_usd) must report DOLLARS under the configured key.
            # The route's estimate row gives the expected size; a report far above it is
            # in another unit (nano-dollars would be a billion times larger).
            detail, ok = _cost_bounds(route, streamed, detail)
        rows.append(Row("cost", ok, detail))
    else:
        ok = route.price is not None
        if ok and streamed.usage is not None:
            cost = adapter.cost(route, streamed.usage, None)
            detail = f"price row {route.price.row_id} applied: ${pico_to_usd_text(cost.pico)}"
        else:
            detail = "price row present" if ok else "a priced route without a price row"
        rows.append(Row("cost", ok, detail))
    if entry.get("receipt"):
        rows.append(_receipt_row(adapter, streamed))
    for name, r in (("non-streamed", whole), ("streamed", streamed)):
        rows.append(
            Row(
                f"latency ({name})", True, f"first byte {r.first_byte_ms} ms, total {r.total_ms} ms"
            )
        )
    forced = adapter.rules.force_body
    if forced or adapter.rules.force_headers:
        _, body, extra, _ = adapter._prepare(route, _probe_request())
        missing = violates(json.loads(body), forced)
        sent_headers = adapter._headers("x", False)
        missing += [h for h in adapter.rules.force_headers if h not in {**sent_headers, **extra}]
        rows.append(
            Row(
                "forced fields",
                not missing,
                "sent (the supplier's handling cannot be seen from here)"
                if not missing
                else "not sent: " + ", ".join(missing),
            )
        )
    return rows


def _cost_bounds(route: SupplierRoute, r: CallResult, detail: str) -> tuple[str, bool]:
    """The reported cost against the route's row, by the bounds billing applies
    (``billing/cost_bounds.py``): over 100 times the row (another unit, e.g. nano-dollars)
    or zero / under a tenth of it fails. ``detail`` gains both figures."""
    assert route.price is not None and r.usage is not None and r.raw_cost is not None
    reported = usd_text_to_pico(r.raw_cost)
    expected = price_for_size(route.price, r.usage)
    detail += f"; the price row {route.price.row_id} gives ${pico_to_usd_text(expected)}"
    u = r.usage
    low = price(
        route.price,
        Usage(input_tokens=u.input_tokens - u.cached_tokens, output_tokens=u.output_tokens),
    )
    bound = cost_bounds.out_of_bounds(
        reported, expected, tokens=u.input_tokens + u.output_tokens, low_expected_pico=low
    )
    if bound == cost_bounds.HIGH:
        return (
            detail + f": more than {cost_bounds.HIGH_FACTOR} times the row, so the reported "
            "cost is probably not in dollars (billing would cost such calls on the row)",
            False,
        )
    if bound == cost_bounds.LOW:
        return (
            detail + f": zero or under 1/{cost_bounds.LOW_DIVISOR} of the row (billing would "
            "cost such calls on the row; check the cost field and its unit)",
            False,
        )
    return detail, True


def _probe_request() -> UpstreamRequest:
    return UpstreamRequest(model="", messages=_messages(), max_tokens=MAX_TOKENS, stream=False)


def table(rows: Sequence[Row]) -> str:
    w = max(len(r.check) for r in rows)
    lines = [f"{'check'.ljust(w)}  result  detail"]
    for r in rows:
        lines.append(f"{r.check.ljust(w)}  {'ok' if r.ok else 'FAIL':6}  {r.detail}")
    return "\n".join(lines)


def run(
    catalog: Catalog,
    entries: Sequence[Mapping[str, Any]],
    secrets_dir: str,
    *,
    name: str,
    model: str | None,
    yes: bool,
    out: Any,
    transport: httpx.AsyncBaseTransport | None = None,
    with_fields: Mapping[str, Any] | None = None,
    all_routes: bool = False,
) -> int:
    entry = next((e for e in entries if e.get("supplier_id") == name), None)
    if entry is None:
        print(f"supplier-test: no supplier {name!r} in the suppliers file", file=out)
        return 2
    try:
        check_entry(entry)
    except SupplierConfigError as e:
        print(f"supplier-test: {e}", file=out)
        return 2
    if needs_permission(entry) and entry.get("permission_granted") is not True:
        why = entry.get("requires_permission_note") or f"class {entry.get('class')}"
        print(
            f"supplier-test: {name} needs written resale permission first ({why}); "
            "nothing was sent",
            file=out,
        )
        return 2
    path = key_path(entry, secrets_dir)
    key_row = Row("key", True, "present")
    if path is not None:
        problem = key_file_problem(path)
        if problem is not None:
            print(table([Row("key", False, f"{problem} ({path})")]), file=out)
            return 1
        key_row = Row("key", True, f"key file {path} (mode 600)")
    routes = [r for r in catalog.routes if r.supplier_id == name]
    if model is not None:
        routes = [r for r in routes if r.product_id == model]
    if not routes:
        what = f" for {model}" if model else ""
        print(
            f"supplier-test: the catalog has no route of {name}{what}; nothing was sent", file=out
        )
        return 2
    if all_routes:
        return _run_all(catalog, entry, routes, secrets_dir, key_row, yes, out, transport)
    spec = routes[0]
    try:
        adapter = build_adapter(
            entry,
            [
                RouteSpec(
                    product_id=spec.product_id,
                    upstream_model=spec.upstream_model,
                    price=spec.price,
                    caps=spec.caps,
                    route_id=spec.route_id,
                )
            ],
            secrets_dir=secrets_dir,
            transport=transport,
        )
    except SupplierConfigError as e:
        print(f"supplier-test: {e}", file=out)
        return 2
    route = adapter.routes()[0]
    if path is None and not adapter.read_key():
        print(table([Row("key", False, f"{adapter.key_env} is not set")]), file=out)
        return 1
    retail = catalog.products[route.product_id].retail
    probe = probe_settings(catalog.products[route.product_id].capabilities)
    est = estimate_pico(route, retail, probe[0])
    cents = max(1, -(-est // 10**10))  # whole cents, rounded up
    print(
        f"[PAID ~${cents / 100:.2f}] supplier-test {name}: {CALLS} tiny completions of "
        f"{route.upstream_model} (max {probe[0]} output tokens each) on the supplier's "
        "account." + (f" With: {', '.join(sorted(with_fields))}." if with_fields else ""),
        file=out,
    )
    if not yes:
        print("Nothing was sent. Re-run with --yes to spend it.", file=out)
        return 2

    async def both() -> tuple[CallResult, CallResult]:
        try:
            whole = await _call(adapter, route, False, probe, with_fields)
            streamed = await _call(adapter, route, True, probe, with_fields)
            return whole, streamed
        finally:
            await adapter.aclose()

    whole, streamed = asyncio.run(both())
    rows = [key_row, *checks(entry, adapter, route, whole, streamed, probe[0])]
    print(table(rows), file=out)
    failed = [r.check for r in rows if not r.ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}. Do not enable {name}.", file=out)
        return 1
    verified = (
        ""
        if entry.get("verified_against_real_api")
        else (" Set verified_against_real_api: true for it as well.")
    )
    print(f"All checks passed. {name} may be enabled (enabled: true).{verified}", file=out)
    return 0


def _route_row(route: SupplierRoute, r: CallResult, cap: int, receipt_adapter: Any = None) -> Row:
    """One route's verdict in ``--all``: answered, model echo, usage, cost, and (a supplier
    with a receipt rule: ``receipt_adapter``) its final receipt."""
    notes: list[str] = []
    ok = r.done and r.error is None
    if not ok:
        notes.append(r.error or "no end of answer")
    if r.echo is None:
        ok, notes = False, [*notes, "no model echo"]
    elif not model_matches(route.upstream_model, r.echo):
        ok, notes = False, [*notes, f"asked {route.upstream_model}, got {r.echo}"]
    bound_in = prompt_tokens(len(json.dumps(_messages()).encode()))
    usage = _usage_rows("streamed", r, bound_in, cap)
    if not usage.ok:
        ok = False
    notes.append(usage.detail)
    if route.cost_source is CostSource.REPORTED:
        if r.raw_cost is None:
            ok, notes = False, [*notes, "no cost reported on the stream"]
        elif route.price is not None and r.usage is not None:
            detail, cost_ok = _cost_bounds(route, r, f"reported ${r.raw_cost}")
            ok = ok and cost_ok
            notes.append(detail)
        else:
            notes.append(f"reported ${r.raw_cost}")
    elif route.price is None:
        ok, notes = False, [*notes, "a priced route without a price row"]
    if receipt_adapter is not None:
        receipt = _receipt_row(receipt_adapter, r)
        ok = ok and receipt.ok
        notes.append("receipt: " + receipt.detail)
    notes.append(f"first byte {r.first_byte_ms} ms, total {r.total_ms} ms")
    return Row(route.product_id, ok, "; ".join(notes))


def _run_all(
    catalog: Catalog,
    entry: Mapping[str, Any],
    routes: Sequence[SupplierRoute],
    secrets_dir: str,
    key_row: Row,
    yes: bool,
    out: Any,
    transport: httpx.AsyncBaseTransport | None,
) -> int:
    """``--all``: every catalog route of the supplier, one tiny STREAMED call each (the
    stream is what buyers get): its model id is accepted and echoed, usage and cost come
    back, the cost within billing's bounds. Catches a wrong upstream model id on any route
    before a buyer does."""
    name = entry["supplier_id"]
    try:
        adapter = build_adapter(
            entry,
            [
                RouteSpec(
                    product_id=r.product_id,
                    upstream_model=r.upstream_model,
                    price=r.price,
                    caps=r.caps,
                    route_id=r.route_id,
                )
                for r in routes
            ],
            secrets_dir=secrets_dir,
            transport=transport,
        )
    except SupplierConfigError as e:
        print(f"supplier-test: {e}", file=out)
        return 2
    plans = [
        (route, probe_settings(catalog.products[route.product_id].capabilities))
        for route in adapter.routes()
    ]
    est = sum(
        estimate_pico(route, catalog.products[route.product_id].retail, probe[0]) // CALLS
        for route, probe in plans
    )
    cents = max(1, -(-est // 10**10))
    print(
        f"[PAID ~${cents / 100:.2f}] supplier-test {name} --all: {len(plans)} tiny streamed "
        "completions, one per catalog route, on the supplier's account.",
        file=out,
    )
    if not yes:
        print("Nothing was sent. Re-run with --yes to spend it.", file=out)
        return 2

    async def each() -> list[CallResult]:
        results: list[CallResult] = []
        try:
            for route, probe in plans:
                results.append(await _call(adapter, route, True, probe))
            return results
        finally:
            await adapter.aclose()

    results = asyncio.run(each())
    rows = [key_row]
    receipts = adapter if entry.get("receipt") else None
    rows += [
        _route_row(route, r, probe[0], receipts)
        for (route, probe), r in zip(plans, results, strict=True)
    ]
    forced = adapter.rules.force_body
    if forced or adapter.rules.force_headers:
        route = plans[0][0]
        _, body, extra, _ = adapter._prepare(route, _probe_request())
        missing = violates(json.loads(body), forced)
        sent_headers = adapter._headers("x", False)
        missing += [h for h in adapter.rules.force_headers if h not in {**sent_headers, **extra}]
        rows.append(
            Row(
                "forced fields",
                not missing,
                "sent" if not missing else "not sent: " + ", ".join(missing),
            )
        )
    print(table(rows), file=out)
    failed = [r.check for r in rows if not r.ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}. Do not enable {name} until fixed.", file=out)
        return 1
    print(f"All {len(plans)} routes of {name} passed.", file=out)
    return 0
