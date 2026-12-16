"""Price rows with an identity: a ``row_id`` and the sha256 of the row's canonical JSON.

A ledger record names the row it was charged at by ``(row_id, sha256)``. The hash covers
the row id and every rate, so a row that changes its prices under the same id gets a
different hash and the loader refuses a stored hash that does not match.

Canonical row content (the bytes hashed), via ``contracts.canonical_json``::

    {"cached_in_pico": <int or null>, "in_pico": <int>, "out_pico": <int>, "row_id": <str>}

plus, only when the row states them (2026-12-05, additive: a row without them hashes
exactly as before), ``"cache_write_pico": <int>`` and ``"cache_write_1h_pico": <int>``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Mapping
from typing import Any

from fugal_gateway.contracts.money import LongContext, MoneyError, PriceRow, RateWindow
from fugal_gateway.contracts.types import canonical_json

MENU_ROW_PREFIX = "menu/"
_ROW_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
_ROW_KEYS = {
    "long_context",
    "windows",
    "row_id",
    "in_pico",
    "out_pico",
    "cached_in_pico",
    "cache_write_pico",
    "cache_write_1h_pico",
    "sha256",
}


class PriceRowError(ValueError):
    """A price row that is malformed or whose stored hash does not match its content."""


def _int(value: Any, what: str) -> int:
    # bool is an int subclass and a float is never an amount: refuse both.
    if isinstance(value, bool) or not isinstance(value, int):
        raise PriceRowError(f"{what} must be an integer, got {type(value).__name__}")
    if value < 0:
        raise PriceRowError(f"{what} must not be negative, got {value}")
    return value


def row_content(
    row_id: str,
    in_pico: int,
    out_pico: int,
    cached_in_pico: int | None,
    cache_write_pico: int | None = None,
    cache_write_1h_pico: int | None = None,
) -> dict:
    """The exact object whose canonical JSON is hashed. The cache-write rates are in it
    only when given, so a row without them hashes as it always did."""
    if not isinstance(row_id, str) or not _ROW_ID.match(row_id):
        raise PriceRowError(f"bad row_id {row_id!r}")
    out: dict[str, Any] = {
        "row_id": row_id,
        "in_pico": _int(in_pico, f"{row_id} in_pico"),
        "out_pico": _int(out_pico, f"{row_id} out_pico"),
        "cached_in_pico": None
        if cached_in_pico is None
        else _int(cached_in_pico, f"{row_id} cached_in_pico"),
    }
    if cache_write_pico is not None:
        out["cache_write_pico"] = _int(cache_write_pico, f"{row_id} cache_write_pico")
    if cache_write_1h_pico is not None:
        out["cache_write_1h_pico"] = _int(cache_write_1h_pico, f"{row_id} cache_write_1h_pico")
    return out


_RATE_KEYS = ("in_pico", "out_pico", "cached_in_pico", "cache_write_pico", "cache_write_1h_pico")


def _rates_doc(d: Mapping[str, Any], where: str) -> dict[str, Any]:
    """The rates of a long-context part or a window, canonical (absent optional rates left
    out, as in a row)."""
    out = {"in_pico": _int(d.get("in_pico"), f"{where} in_pico")}
    out["out_pico"] = _int(d.get("out_pico"), f"{where} out_pico")
    for k in _RATE_KEYS[2:]:
        if d.get(k) is not None:
            out[k] = _int(d[k], f"{where} {k}")
    return out


def _rates_row(d: Mapping[str, Any]) -> PriceRow:
    return PriceRow(
        in_pico=d["in_pico"],
        out_pico=d["out_pico"],
        cached_in_pico=d.get("cached_in_pico"),
        cache_write_pico=d.get("cache_write_pico"),
        cache_write_1h_pico=d.get("cache_write_1h_pico"),
    )


def _hhmm(text: Any, where: str, *, end: bool) -> int:
    m = re.fullmatch(r"([01]\d|2[0-4]):([0-5]\d)", text) if isinstance(text, str) else None
    minute = int(m.group(1)) * 60 + int(m.group(2)) if m else -1
    if not 0 <= minute <= (24 * 60 if end else 24 * 60 - 1):
        raise PriceRowError(f"{where}: a time must be HH:MM (UTC)")
    return minute


def extras_doc(d: Mapping[str, Any], where: str) -> dict[str, Any]:
    """A row's ``long_context`` and ``windows`` (2026-12-05), canonical, for the hash:
    ``long_context`` = {``above_input_tokens``, rates}; ``windows`` = [{``weekdays`` (0 =
    Monday), ``from``, ``to`` (HH:MM UTC, end excluded), rates}]."""
    out: dict[str, Any] = {}
    lc = d.get("long_context")
    if lc is not None:
        if not isinstance(lc, Mapping) or set(lc) - {"above_input_tokens", *_RATE_KEYS}:
            raise PriceRowError(f"{where}: long_context takes above_input_tokens and rates")
        out["long_context"] = {
            "above_input_tokens": _int(lc.get("above_input_tokens"), f"{where} threshold"),
            **_rates_doc(lc, f"{where} long_context"),
        }
    ws = d.get("windows")
    if ws is not None:
        if not isinstance(ws, list) or not ws:
            raise PriceRowError(f"{where}: windows must be a non-empty list")
        docs = []
        for i, w in enumerate(ws):
            here = f"{where} windows[{i}]"
            if not isinstance(w, Mapping) or set(w) - {"weekdays", "from", "to", *_RATE_KEYS}:
                raise PriceRowError(f"{here}: takes weekdays, from, to and rates")
            days = w.get("weekdays")
            if not isinstance(days, list) or not days:
                raise PriceRowError(f"{here}: weekdays must be a non-empty list")
            docs.append(
                {
                    "weekdays": sorted({_int(x, f"{here} weekday") for x in days}),
                    "from": w.get("from"),
                    "to": w.get("to"),
                    **_rates_doc(w, here),
                }
            )
            if _hhmm(w.get("from"), here, end=False) >= _hhmm(w.get("to"), here, end=True):
                raise PriceRowError(f"{here}: from must be before to")
        out["windows"] = docs
    return out


def _extras_objects(doc: Mapping[str, Any], where: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    lc = doc.get("long_context")
    if lc is not None:
        out["long_context"] = LongContext(lc["above_input_tokens"], _rates_row(lc))
    ws = doc.get("windows")
    if ws is not None:
        out["windows"] = tuple(
            RateWindow(
                frozenset(w["weekdays"]),
                _hhmm(w["from"], where, end=False),
                _hhmm(w["to"], where, end=True),
                _rates_row(w),
            )
            for w in ws
        )
    return out


def _sha(content: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(dict(content))).hexdigest()


def row_sha256(
    row_id: str,
    in_pico: int,
    out_pico: int,
    cached_in_pico: int | None,
    cache_write_pico: int | None = None,
    cache_write_1h_pico: int | None = None,
) -> str:
    return hashlib.sha256(
        canonical_json(
            row_content(
                row_id, in_pico, out_pico, cached_in_pico, cache_write_pico, cache_write_1h_pico
            )
        )
    ).hexdigest()


def make_price_row(
    row_id: str,
    in_pico: int,
    out_pico: int,
    cached_in_pico: int | None = None,
    cache_write_pico: int | None = None,
    cache_write_1h_pico: int | None = None,
) -> PriceRow:
    """A ``PriceRow`` with its hash filled in."""
    digest = row_sha256(
        row_id, in_pico, out_pico, cached_in_pico, cache_write_pico, cache_write_1h_pico
    )
    return PriceRow(
        in_pico=in_pico,
        out_pico=out_pico,
        cached_in_pico=cached_in_pico,
        row_id=row_id,
        sha256=digest,
        cache_write_pico=cache_write_pico,
        cache_write_1h_pico=cache_write_1h_pico,
    )


def _rates(row: PriceRow) -> tuple[Any, ...]:
    return (
        row.row_id,
        row.in_pico,
        row.out_pico,
        row.cached_in_pico,
        row.cache_write_pico,
        row.cache_write_1h_pico,
    )


def row_hash_ok(row: PriceRow) -> bool:
    """True when ``row.sha256`` is the hash of ``row``'s own id and rates.

    Note: ``PriceRow.discounted`` (frozen contract) keeps the source row's id and hash, so a
    discounted miner row does not pass this check; it names the retail row it came from.
    """
    try:
        extras = _extras_of(row)
        if extras:
            return row.sha256 == _sha({**row_content(*_rates(row)), **extras})
        return row.sha256 == row_sha256(*_rates(row))
    except PriceRowError:
        return False


def price_row_from_json(d: Mapping[str, Any], *, where: str = "price row") -> PriceRow:
    """Parse a catalog price row and refuse it unless its stored sha256 matches."""
    if not isinstance(d, Mapping):
        raise PriceRowError(f"{where}: expected an object")
    extra = set(d) - _ROW_KEYS
    if extra:
        raise PriceRowError(f"{where}: unknown keys {sorted(extra)}")
    for key in ("row_id", "in_pico", "out_pico", "sha256"):
        if key not in d:
            raise PriceRowError(f"{where}: missing {key}")
    row_id = d["row_id"]
    rates = (
        row_id,
        d["in_pico"],
        d["out_pico"],
        d.get("cached_in_pico"),
        d.get("cache_write_pico"),
        d.get("cache_write_1h_pico"),
    )
    extras = extras_doc(d, where)
    want = _sha({**row_content(*rates), **extras}) if extras else row_sha256(*rates)
    if d["sha256"] != want:
        raise PriceRowError(
            f"{where}: sha256 mismatch for row {row_id!r} (stored {str(d['sha256'])[:16]}..., "
            f"content hashes to {want[:16]}...)"
        )
    try:
        row = make_price_row(*rates)
        if extras:
            row = dataclasses.replace(row, sha256=want, **_extras_objects(extras, where))
        return row
    except MoneyError as e:  # kept so no MoneyError leaks as-is
        raise PriceRowError(f"{where}: {e}") from e


def _extras_of(row: PriceRow) -> dict[str, Any]:
    def rates(r: PriceRow) -> dict[str, Any]:
        return {k: getattr(r, k) for k in _RATE_KEYS if getattr(r, k) is not None}

    out: dict[str, Any] = {}
    if row.long_context is not None:
        out["long_context"] = {
            "above_input_tokens": row.long_context.above_input_tokens,
            **rates(row.long_context.rates),
        }
    if row.windows:
        out["windows"] = [
            {
                "weekdays": sorted(w.weekdays),
                "from": f"{w.start_minute // 60:02d}:{w.start_minute % 60:02d}",
                "to": f"{w.end_minute // 60:02d}:{w.end_minute % 60:02d}",
                **rates(w.rates),
            }
            for w in row.windows
        ]
    return out


def with_extras(row: PriceRow, **extras: Any) -> PriceRow:
    """``row`` with ``long_context`` and/or ``windows`` added, its hash covering them."""
    row = dataclasses.replace(row, **extras)
    content = {**row_content(*_rates(row)), **_extras_of(row)}
    return dataclasses.replace(row, sha256=_sha(content))


def price_row_to_json(row: PriceRow) -> dict:
    """The catalog form of a row (the hash recomputed from content, not copied)."""
    extras = _extras_of(row)
    out = row_content(*_rates(row))
    sha = _sha({**out, **extras}) if extras else row_sha256(*_rates(row))
    if out["cached_in_pico"] is None:
        del out["cached_in_pico"]
    out.update(extras)
    out["sha256"] = sha
    return out


def menu_entry_row(entry_id: str, price_in: int, price_out: int) -> PriceRow:
    """Retail for a router pick: the picked menu entry's own price.

    fugal-core menus (``fugal.menu_v4.MenuEntry``) price entries in integer picodollars per
    token, the gateway's unit, so the integers carry over unchanged. Menus have no cached
    rate, so cached input is billed at ``price_in``. The row id is ``menu/<entry_id>``; the
    hash covers the prices, so the same entry at a new epoch's price gets a new hash.
    """
    if not isinstance(entry_id, str) or not entry_id:
        raise PriceRowError("entry_id must be a non-empty string")
    return make_price_row(MENU_ROW_PREFIX + entry_id, price_in, price_out, None)


def full_rates_json(row: PriceRow) -> dict[str, Any]:
    """Every rate of ``row`` as JSON, its identity (``row_id``, ``sha256``) kept as given:
    a miner's discounted row names the retail row it was discounted from (2026-12-13, the
    registry snapshot version 4). Cache-write rates, ``long_context`` and ``windows`` only
    when set."""
    out: dict[str, Any] = {
        "row_id": row.row_id,
        "sha256": row.sha256,
        "in_pico": row.in_pico,
        "out_pico": row.out_pico,
        "cached_in_pico": row.cached_in_pico,
    }
    if row.cache_write_pico is not None:
        out["cache_write_pico"] = row.cache_write_pico
    if row.cache_write_1h_pico is not None:
        out["cache_write_1h_pico"] = row.cache_write_1h_pico
    out.update(_extras_of(row))
    return out


def full_rates_from_json(d: Mapping[str, Any], where: str) -> PriceRow:
    """The inverse of ``full_rates_json``: its identity is taken as written (the snapshot
    is the control process's own file); the rates are checked as a catalog row's are."""
    extras = extras_doc(d, where)
    row = PriceRow(
        in_pico=_int(d["in_pico"], f"{where} in_pico"),
        out_pico=_int(d["out_pico"], f"{where} out_pico"),
        cached_in_pico=None
        if d.get("cached_in_pico") is None
        else _int(d["cached_in_pico"], f"{where} cached_in_pico"),
        row_id=str(d["row_id"]),
        sha256=str(d["sha256"]),
        cache_write_pico=None
        if d.get("cache_write_pico") is None
        else _int(d["cache_write_pico"], f"{where} cache_write_pico"),
        cache_write_1h_pico=None
        if d.get("cache_write_1h_pico") is None
        else _int(d["cache_write_1h_pico"], f"{where} cache_write_1h_pico"),
    )
    if extras:
        row = dataclasses.replace(row, **_extras_objects(extras, where))
    return row
