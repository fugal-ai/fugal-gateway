"""probe_new_routes: ONE minimal request per catalog route that is new since the installed
catalog, through the gateway's own supplier adapters, before the new catalog serves buyers.

    # what it would call, and an upper bound on the cost; sends nothing, reads no key
    python -m tools.probe_new_routes --since /etc/fugal-gateway/catalog.json --dry-run
    # the calls (owner approval per run): refused without --approval-ref and --yes
    python -m tools.probe_new_routes --since /etc/fugal-gateway/catalog.json \\
        --approval-ref "<who approved, when>" --yes [--only saygm] [--limit 5]

A route is NEW when its route id is not in the ``--since`` catalog (the one installed on the
box), or its upstream model id changed. Each gets one non-streamed completion (streamed with
``--stream``) of a fixed one-word prompt, ``--max-tokens`` output tokens (8; raised to the
product's own capability probe where the catalog has one, with its reasoning setting).
Per route it prints: ok or the supplier's error, the model id the supplier echoed, the
tokens it billed and the cost it reported, if any. At the end: the totals. Exit 0 when every
probed route answered with the model asked for; 1 when any failed or was skipped (no key,
no permission, zero-retention route out of service); 2 when refused (flags, files, bound).

Zero-retention routes are judged first by the zero-retention watch's own rule on a fresh,
keyless read of OpenRouter's public list (``suppliers/zdr_watch.py``), as the gateway does
at run time; a route the reading takes out of service is reported, not called.

The cost bound (``--dry-run`` and the ``[PAID ~$X]`` line) is computed from the catalog:
for each route, the gateway's own prompt estimate (``billing.exposure.prompt_tokens``, about
twice the real count) and the output cap, at the product's official row (every route's row is
at or below it), times 2 (DeepSeek's peak rate is twice the off-peak row; Mistral Large 4's
only OpenRouter endpoint is 1.4 times its row). The run refuses to start when the bound is
above ``--max-usd`` (0.50).

Never printed or logged: a key, the prompt, the answer text. Keys come from where the
gateway reads them: the OpenRouter key from ``FUGAL_API_KEY`` or ``OPENROUTER_API_KEY`` in
the environment, every other supplier's from its key file (suppliers file ``key_file``).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import pathlib
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, TextIO

from fugal_gateway.billing.exposure import prompt_tokens
from fugal_gateway.catalog import Catalog, load_catalog
from fugal_gateway.catalog.capabilities import probe_spec
from fugal_gateway.config import openrouter_key_env
from fugal_gateway.contracts.money import Usage, pico_to_usd_text, price, usd_text_to_pico
from fugal_gateway.contracts.types import OPT_IN_ZDR_SUPPLIER_ID, SupplierRoute
from fugal_gateway.stream.relay import model_matches
from fugal_gateway.supplier_config import (
    SupplierConfigError,
    _key_path,
    build_adapter,
    needs_permission,
    read_doc,
)
from fugal_gateway.supplier_test import CallResult, _call
from fugal_gateway.suppliers.base import RouteSpec, key_file_problem
from fugal_gateway.suppliers.openrouter import (
    NEVER_PROVIDERS,
    OpenRouterSupplier,
    official_in_force,
)
from fugal_gateway.suppliers.zdr_watch import ZDR_LIST_URL, provider_names, read_listing, verdicts

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_CATALOG = ROOT / "deploy" / "catalog.production.json"
DEFAULT_SINCE = "/etc/fugal-gateway/catalog.json"
DEFAULT_SUPPLIERS = "/etc/fugal-gateway/suppliers.json"
MAX_TOKENS = 8
MAX_USD = "0.50"
SAFETY_FACTOR = 2
PROMPT = "Reply with the single word: ok"
TIMEOUT_S = 60.0
PINNED = "openrouter"
# Built in from the environment's OpenRouter key: the pinned aggregator and (2026-12-15) the
# opt-in zero-retention connection to it.
BUILT_IN = (PINNED, OPT_IN_ZDR_SUPPLIER_ID)


@dataclass(frozen=True)
class Planned:
    route: SupplierRoute
    max_tokens: int
    effort: str | None
    timeout_s: float
    bound_pico: int


@dataclass
class Outcome:
    planned: Planned
    ok: bool
    detail: str
    result: CallResult | None = None
    cost_pico: int | None = None
    skipped: bool = False


@dataclass
class Report:
    outcomes: list[Outcome] = field(default_factory=list)

    @property
    def failed(self) -> list[Outcome]:
        return [o for o in self.outcomes if not o.ok]


def _messages() -> list[dict[str, Any]]:
    return [{"role": "user", "content": PROMPT}]


def new_routes(new: Catalog, old: Catalog | None) -> list[SupplierRoute]:
    """The routes of ``new`` that ``old`` does not have under the same id and upstream id."""
    before = {} if old is None else {r.route_id: r.upstream_model for r in old.routes}
    return [r for r in new.routes if before.get(r.route_id) != r.upstream_model]


def bound_pico(catalog: Catalog, route: SupplierRoute, max_tokens: int) -> int:
    """Upper bound for one probe of ``route``: the gateway's prompt estimate and the output
    cap at the product's official row (or the route's own row where it is dearer), times
    ``SAFETY_FACTOR``."""
    retail = catalog.products[route.product_id].retail
    rows = [r for r in (retail, route.price) if r is not None]
    body = len(json.dumps(_messages()).encode())
    usage = Usage(input_tokens=prompt_tokens(body), output_tokens=max_tokens)
    return SAFETY_FACTOR * max(price(r.for_input(usage.input_tokens), usage) for r in rows)


def plan(
    catalog: Catalog,
    old: Catalog | None,
    *,
    only: str | None = None,
    limit: int | None = None,
    max_tokens: int = MAX_TOKENS,
) -> list[Planned]:
    out = []
    for r in new_routes(catalog, old):
        if only is not None and r.supplier_id != only:
            continue
        caps = catalog.products[r.product_id].capabilities
        spec = probe_spec(caps)
        has_probe = bool((caps or {}).get("probe"))
        cap = max(max_tokens, spec["max_tokens"]) if has_probe else max_tokens
        out.append(
            Planned(
                route=r,
                max_tokens=cap,
                effort=spec["effort"],
                timeout_s=max(TIMEOUT_S, float(spec["timeout_s"])),
                bound_pico=bound_pico(catalog, r, cap),
            )
        )
    return out[:limit] if limit is not None else out


def usd(pico: int) -> str:
    return "$" + pico_to_usd_text(pico).rstrip("0").rstrip(".")


def dry_run_text(planned: Sequence[Planned]) -> str:
    lines = []
    by: dict[str, int] = {}
    for p in planned:
        by[p.route.supplier_id] = by.get(p.route.supplier_id, 0) + 1
        what = "zero-retention " if p.route.zdr_request else ""
        effort = f", effort {p.effort}" if p.effort else ""
        lines.append(
            f"would call  {p.route.route_id}  ({what}{p.route.cls.value}, model "
            f"{p.route.upstream_model}, max {p.max_tokens} tokens{effort})  "
            f"bound {usd(p.bound_pico)}"
        )
    total = sum(p.bound_pico for p in planned)
    counts = ", ".join(f"{k} {v}" for k, v in sorted(by.items()))
    lines.append(f"{len(planned)} calls ({counts}); upper bound {usd(total)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- adapters


AdapterFactory = Callable[[str, Sequence[SupplierRoute]], Any]


def default_adapters(
    entries: Sequence[Mapping[str, Any]],
    secrets_dir: str,
    *,
    env: Mapping[str, str],
    catalog: Catalog | None = None,
    transport: Any = None,
    e2ee_status: Any = None,
) -> tuple[AdapterFactory, Callable[[str], str | None]]:
    """(build the adapter of a supplier for its routes, why a supplier cannot be probed).
    ``e2ee_status``: the Venice E2EE attestation status (``attest.venice_e2ee.StatusReader``,
    ``--venice-e2ee-status``); without it an ``e2ee-*`` route is declined, never sent."""
    by_id = {e.get("supplier_id"): e for e in entries}

    def problem(sid: str) -> str | None:
        if sid in BUILT_IN:
            name = openrouter_key_env(env)
            return None if env.get(name, "").strip() else f"{name} is not set"
        entry = by_id.get(sid)
        if entry is None:
            return "not in the suppliers file"
        if needs_permission(entry) and entry.get("permission_granted") is not True:
            return "no written resale permission recorded (permission_granted)"
        try:
            path = _key_path(entry, secrets_dir)
        except SupplierConfigError as e:
            return str(e)
        if path is not None:
            return key_file_problem(path)
        key_env = entry.get("key_env") or ""
        return None if env.get(key_env, "").strip() else f"{key_env or 'its key'} is not set"

    def build(sid: str, routes: Sequence[SupplierRoute]) -> Any:
        specs = [
            RouteSpec(
                product_id=r.product_id,
                upstream_model=r.upstream_model,
                price=r.price,
                caps=r.caps,
                route_id=r.route_id,
                zdr_request=r.zdr_request,
                zdr_providers=r.zdr_providers,
            )
            for r in routes
        ]
        if sid in BUILT_IN:
            return OpenRouterSupplier(
                routes=specs,
                supplier_id=sid,
                key_env=openrouter_key_env(env),
                transport=transport,
                official_for=None if catalog is None else official_in_force(catalog),
            )
        return build_adapter(
            by_id[sid], specs, secrets_dir=secrets_dir, transport=transport, e2ee_status=e2ee_status
        )

    return build, problem


async def fetch_zdr_listing(transport: Any = None) -> bytes:
    import httpx

    async with httpx.AsyncClient(transport=transport, timeout=30.0) as http:
        r = await http.get(ZDR_LIST_URL)  # public, keyless, no inference
        r.raise_for_status()
        return r.content


# --------------------------------------------------------------------------- the run


async def probe(
    catalog: Catalog,
    planned: Sequence[Planned],
    build: AdapterFactory,
    problem: Callable[[str], str | None],
    *,
    stream: bool = False,
    zdr_listing: Callable[[], Any] | None = None,
    now: dt.datetime | None = None,
    max_pico: int | None = None,
) -> Report:
    report = Report()
    by_supplier: dict[str, list[Planned]] = {}
    for p in planned:
        by_supplier.setdefault(p.route.supplier_id, []).append(p)
    when = now or dt.datetime.now(dt.UTC)
    spent_pico = 0
    for sid, items in by_supplier.items():
        if max_pico is not None and spent_pico >= max_pico:
            report.outcomes += [
                Outcome(
                    p,
                    False,
                    f"stopped: reported spend {usd(spent_pico)} reached --max-usd {usd(max_pico)}",
                    skipped=True,
                )
                for p in items
            ]
            continue
        why = problem(sid)
        if why is not None:
            report.outcomes += [
                Outcome(p, False, f"skipped: {sid}: {why}", skipped=True) for p in items
            ]
            continue
        try:
            adapter = build(sid, [p.route for p in items])
        except SupplierConfigError as e:
            report.outcomes += [Outcome(p, False, f"skipped: {e}", skipped=True) for p in items]
            continue
        try:
            zdr_out: dict[str, str] = {}
            zdr_routes = [p.route for p in items if p.route.zdr_request]
            if zdr_routes:
                zdr_out = await _zdr_reading(catalog, adapter, zdr_routes, zdr_listing, when)
            routes = {r.route_id: r for r in adapter._priced()}
            for p in items:
                if max_pico is not None and spent_pico >= max_pico:
                    report.outcomes.append(
                        Outcome(
                            p,
                            False,
                            f"stopped: reported spend {usd(spent_pico)} reached "
                            f"--max-usd {usd(max_pico)}",
                            skipped=True,
                        )
                    )
                    continue
                if p.route.route_id in zdr_out:
                    report.outcomes.append(
                        Outcome(
                            p,
                            False,
                            f"skipped: zero-retention route out of service: "
                            f"{zdr_out[p.route.route_id]}",
                            skipped=True,
                        )
                    )
                    continue
                outcome = await _one(adapter, routes[p.route.route_id], p, stream)
                spent_pico += outcome.cost_pico or 0
                if max_pico is not None and spent_pico > max_pico:
                    outcome.ok = False
                    outcome.detail += (
                        f"; reported spend {usd(spent_pico)} exceeded --max-usd {usd(max_pico)}"
                    )
                report.outcomes.append(outcome)
        finally:
            await adapter.aclose()
    return report


async def _zdr_reading(
    catalog: Catalog,
    adapter: Any,
    routes: Sequence[SupplierRoute],
    listing: Callable[[], Any] | None,
    when: dt.datetime,
) -> dict[str, str]:
    """The watch's verdicts on a fresh reading, set on the adapter as the gateway would;
    route id -> why, for the routes it keeps out (every route when the read fails)."""
    try:
        raw = await (listing or fetch_zdr_listing)()
        entries = read_listing(raw, {r.upstream_model for r in routes})
        found = verdicts(
            routes,
            entries,
            lambda r: catalog.products[r.product_id].retail.in_force(when).for_input(0),
        )
    except Exception as e:  # noqa: BLE001 - a failed reading takes every route out
        return {
            r.route_id: f"the zero-retention list could not be read ({type(e).__name__})"
            for r in routes
        }
    out = {rid: v[0] for rid, v in found.items() if v[0] is not None}
    if hasattr(adapter, "note_provider_names"):
        adapter.note_provider_names(provider_names(entries))
    adapter.set_zdr_reading(
        out, {rid: v[1] for rid, v in found.items() if v[0] is None}, fresh_until=float("inf")
    )
    return out


async def _one(adapter: Any, route: SupplierRoute, p: Planned, stream: bool) -> Outcome:
    extra = {"reasoning": {"effort": p.effort}} if p.effort else {}
    try:
        r = await _call(adapter, route, stream, (p.max_tokens, p.timeout_s, extra))
    except Exception as e:  # noqa: BLE001 - one route's failure never stops the others
        return Outcome(p, False, f"error: {type(e).__name__}")
    notes = []
    ok = r.done and r.error is None
    if not ok:
        notes.append(f"error: {r.error or 'no end of answer'}")
    if r.receipt_rejected:
        ok = False
        notes.append("promise refuted by response")
    if r.echo is None:
        notes.append("no model echo")
    elif not model_matches(route.upstream_model, r.echo):
        ok = False
        notes.append(f"asked {route.upstream_model}, got {r.echo}")
    else:
        notes.append(f"echo {r.echo}")
    if r.provider is not None:
        if isinstance(adapter, OpenRouterSupplier):
            slug = adapter.provider_slug_for(r.provider)
            label = f"{r.provider} ({slug})" if slug != r.provider.strip().lower() else r.provider
            notes.append(f"provider {label}")
            if route.zdr_request:
                allowed = adapter.zdr_only.get(route.route_id, ())
                if slug not in allowed:
                    ok = False
                    notes.append(f"outside provider.only {list(allowed)}")
            elif adapter.is_plain(route) and slug in NEVER_PROVIDERS:
                ok = False
                notes.append("in provider.ignore")
        else:
            notes.append(f"provider {r.provider}")
    elif isinstance(adapter, OpenRouterSupplier) and route.zdr_request:
        ok = False
        notes.append("no serving provider reported")
    if r.usage is not None:
        u = r.usage
        notes.append(f"in {u.input_tokens} out {u.output_tokens} cached {u.cached_tokens}")
    elif ok:
        notes.append("no usage reported")
    cost = None
    if r.raw_cost is not None:
        try:
            cost = usd_text_to_pico(r.raw_cost)
            notes.append(f"reported {usd(cost)}")
        except Exception:  # noqa: BLE001
            notes.append("reported cost unreadable")
    else:
        notes.append("no cost reported")
    notes.append(f"{r.total_ms} ms")
    return Outcome(p, ok, "; ".join(notes), r, cost)


def report_text(report: Report) -> str:
    lines = []
    for o in report.outcomes:
        tag = "ok  " if o.ok else ("SKIP" if o.skipped else "FAIL")
        lines.append(f"{tag}  {o.planned.route.route_id}  {o.detail}")
    n = len(report.outcomes)
    ok = sum(o.ok for o in report.outcomes)
    skipped = sum(o.skipped for o in report.outcomes)
    spent = sum(o.cost_pico or 0 for o in report.outcomes)
    tokens_in = sum(
        o.result.usage.input_tokens for o in report.outcomes if o.result and o.result.usage
    )
    tokens_out = sum(
        o.result.usage.output_tokens for o in report.outcomes if o.result and o.result.usage
    )
    lines.append(
        f"{n} routes: {ok} ok, {n - ok - skipped} failed, {skipped} skipped; tokens billed "
        f"{tokens_in} in / {tokens_out} out; reported cost {usd(spent)}"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- CLI


def main(
    argv: Sequence[str] | None = None,
    *,
    out: TextIO = sys.stdout,
    env: Mapping[str, str] | None = None,
    transport: Any = None,
    zdr_listing: Callable[[], Any] | None = None,
) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m tools.probe_new_routes", description=__doc__.split("\n\n")[0]
    )
    ap.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="the new catalog")
    ap.add_argument(
        "--since", default=DEFAULT_SINCE, help="the installed catalog ('none': every route)"
    )
    ap.add_argument(
        "--suppliers", default=os.environ.get("FUGAL_GATEWAY_SUPPLIERS", DEFAULT_SUPPLIERS)
    )
    ap.add_argument("--only", help="one supplier id")
    ap.add_argument("--limit", type=int, help="at most this many routes")
    ap.add_argument("--max-tokens", type=int, default=MAX_TOKENS)
    ap.add_argument("--stream", action="store_true", help="streamed calls (default: not)")
    ap.add_argument("--max-usd", default=MAX_USD, help="refuse when the bound is above this")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--approval-ref", help="who approved this paid run, and when")
    ap.add_argument("--yes", action="store_true", help="spend it")
    ap.add_argument(
        "--venice-e2ee-status",
        default=os.environ.get("FUGAL_GATEWAY_VENICE_E2EE_STATUS", ""),
        help="the Venice E2EE attestation status file (control's, or one `fugal-gateway` "
        "attestation refresh wrote): e2ee-* routes are probed encrypted, only with a fresh key",
    )
    a = ap.parse_args(argv)
    env = os.environ if env is None else env
    if a.limit is not None and a.limit < 1 or a.max_tokens < 1:
        print("probe_new_routes: --limit and --max-tokens must be at least 1", file=out)
        return 2
    try:
        catalog = load_catalog(a.catalog)
        old = None if a.since == "none" else load_catalog(a.since)
    except (OSError, ValueError) as e:
        print(f"probe_new_routes: {e}", file=out)
        return 2
    planned = plan(catalog, old, only=a.only, limit=a.limit, max_tokens=a.max_tokens)
    if not planned:
        print("probe_new_routes: no new route to probe; nothing was sent", file=out)
        return 0
    total = sum(p.bound_pico for p in planned)
    try:
        cap = usd_text_to_pico(a.max_usd)
    except Exception:  # noqa: BLE001
        print("probe_new_routes: --max-usd is not an amount", file=out)
        return 2
    print(
        f"[PAID ~{usd(total)} at most] {len(planned)} tiny completions, one per new route.",
        file=out,
    )
    if a.dry_run:
        print(dry_run_text(planned), file=out)
        print("Dry run: nothing was sent.", file=out)
        return 0
    if total > cap:
        print(
            f"probe_new_routes: the bound {usd(total)} is above --max-usd {a.max_usd}; "
            "nothing was sent",
            file=out,
        )
        return 2
    if not a.approval_ref or not a.yes:
        print("Nothing was sent. A paid run needs --approval-ref and --yes.", file=out)
        return 2
    try:
        doc = read_doc(a.suppliers)
    except SupplierConfigError as e:
        print(f"probe_new_routes: {e}", file=out)
        return 2
    e2ee_status = None
    if a.venice_e2ee_status:
        from fugal_gateway.attest.venice_e2ee import StatusReader

        e2ee_status = StatusReader(a.venice_e2ee_status)
    build, problem = default_adapters(
        doc.entries,
        doc.secrets_dir,
        env=env,
        catalog=catalog,
        transport=transport,
        e2ee_status=e2ee_status,
    )
    print(f"approval: {a.approval_ref}", file=out)
    report = asyncio.run(
        probe(
            catalog,
            planned,
            build,
            problem,
            stream=a.stream,
            zdr_listing=zdr_listing,
            max_pico=cap,
        )
    )
    print(report_text(report), file=out)
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
