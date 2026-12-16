"""Money. Integers only; no float ever touches an amount.

Units
-----
- **picodollar** (1e-12 USD): the gateway's native unit. Price rows are picodollars per
  token, the same unit fugal-core menus use (`fugal.menu_v4.PICO`), so a menu price is a
  catalog price with no conversion.
- **nanodollar** (1e-9 USD): the epoch artifact's unit (miner earnings).
- **microdollar** (1e-6 USD): Supabase's unit (`profiles.credit_micro`).

Rounding rule, applied at every boundary: **in the platform's favour**. A buyer charge
rounds up; a miner earning rounds down; a supplier cost we owe rounds up. The property
tests in `tests/test_money.py` pin this.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from dataclasses import dataclass

PICO_PER_USD = 10**12
PICO_PER_NANO = 10**3
PICO_PER_MICRO = 10**6
BP = 10_000  # basis points in 1

_DECIMAL = re.compile(r"^\s*(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?\s*$")


class MoneyError(ValueError):
    """An amount that is not a non-negative integer, or text that is not a plain decimal."""


def _check(n: int, what: str) -> int:
    # bool is an int subclass; refuse it so a JSON true never becomes one picodollar.
    if isinstance(n, bool) or not isinstance(n, int):
        raise MoneyError(f"{what} must be an integer, got {type(n).__name__}")
    if n < 0:
        raise MoneyError(f"{what} must not be negative, got {n}")
    return n


def ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def usd_text_to_pico(text: str, *, round_up: bool = True) -> int:
    """Parse a supplier-reported decimal dollar amount ("0.00012345", "1.2e-05") exactly.

    Parsed from the text, never through a float. Digits finer than a picodollar are
    rounded up by default (a cost we owe), or down with ``round_up=False``.
    """
    if not isinstance(text, str):
        raise MoneyError(f"reported cost must be text, got {type(text).__name__}")
    m = _DECIMAL.match(text)
    if not m:
        raise MoneyError(f"not a plain non-negative decimal: {text!r}")
    whole, frac, exp = m.group(1), m.group(2) or "", int(m.group(3) or 0)
    digits = int(whole + frac)
    scale = 12 + exp - len(frac)  # value = digits * 10**(scale) picodollars
    if scale >= 0:
        return digits * 10**scale
    div = 10 ** (-scale)
    return ceil_div(digits, div) if round_up else digits // div


def json_number_to_pico(raw: bytes | str, key: str = "cost") -> int | None:
    """Pull ``"<key>": <number>`` out of raw response bytes and parse it exactly.

    Suppliers send cost as a JSON number. ``json.loads`` would make it a float, so the
    amount is read from the bytes instead. Returns None when the key is absent or null.
    Only the LAST occurrence counts: in a stream the usage block is the final chunk.
    """
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    found = None
    pattern = '"' + re.escape(key) + r'"\s*:\s*("?)([0-9][0-9.eE+-]*)\1'
    for m in re.finditer(pattern, text):
        found = m.group(2)
    return None if found is None else usd_text_to_pico(found)


def pico_to_micro_charge(pico: int, cap_pico: int | None = None) -> int:
    """A buyer charge in Supabase units. Rounds up, except that it never goes above
    ``cap_pico`` (the official price of what was used, when one applies): there it rounds
    down, and the platform gives up less than a millionth of a dollar (2026-12-05)."""
    up = ceil_div(_check(pico, "pico"), PICO_PER_MICRO)
    if cap_pico is None:
        return up
    return min(up, _check(cap_pico, "cap_pico") // PICO_PER_MICRO)


def pico_to_micro_cost(pico: int) -> int:
    """Our own cost in Supabase units (drives free-tier metering). Rounds up."""
    return ceil_div(_check(pico, "pico"), PICO_PER_MICRO)


def pico_to_nano_earning(pico: int) -> int:
    """A miner earning in artifact units. Rounds down."""
    return _check(pico, "pico") // PICO_PER_NANO


def micro_to_pico(micro: int) -> int:
    return _check(micro, "micro") * PICO_PER_MICRO


def pico_to_usd_text(pico: int, places: int = 12) -> str:
    """Exact decimal text for display and headers. Never used in arithmetic."""
    _check(pico, "pico")
    whole, frac = divmod(pico, PICO_PER_USD)
    s = f"{whole}.{frac:012d}"
    return s[: len(s) - (12 - places)] if places < 12 else s


@dataclass(frozen=True)
class PriceRow:
    """Picodollars per token for one product or route, with the identity of the row.

    ``cached_in_pico`` None means cached input is billed at ``in_pico`` (never free).
    ``row_id`` and ``sha256`` identify the pinned source row so a ledger record can say
    exactly which prices it was charged at.

    Cache writes (2026-12-05, additive): ``cache_write_pico`` is the rate for input written
    to a prompt cache (Anthropic's 5-minute write, or a maker's only write rate);
    ``cache_write_1h_pico`` the rate for a 1-hour write. None means such a token is priced
    as the next rate down: a 1-hour write at the write rate, a write at ``in_pico``.
    """

    in_pico: int
    out_pico: int
    cached_in_pico: int | None = None
    row_id: str = ""
    sha256: str = ""
    cache_write_pico: int | None = None
    cache_write_1h_pico: int | None = None
    # ADDITIVE (2026-12-05): the maker's long-context rates (``LongContext``: they apply to
    # the WHOLE request when its input is above a threshold) and its time-windowed rates
    # (``RateWindow``: in force during UTC windows; these rates otherwise). Covered by the
    # row's hash when present. ``for_input`` and ``in_force`` pick the rates that apply.
    long_context: LongContext | None = None
    windows: tuple[RateWindow, ...] = ()

    def __post_init__(self) -> None:
        _check(self.in_pico, "in_pico")
        _check(self.out_pico, "out_pico")
        if self.cached_in_pico is not None:
            _check(self.cached_in_pico, "cached_in_pico")
        if self.cache_write_pico is not None:
            _check(self.cache_write_pico, "cache_write_pico")
        if self.cache_write_1h_pico is not None:
            _check(self.cache_write_1h_pico, "cache_write_1h_pico")

    def _as(self, rates: PriceRow) -> PriceRow:
        """``rates`` under this row's identity (its id and hash pin them)."""
        return dataclasses.replace(
            rates, row_id=self.row_id, sha256=self.sha256, long_context=None, windows=()
        )

    def for_input(self, input_tokens: int) -> PriceRow:
        """The rates for a request of ``input_tokens`` (cache reads and writes included):
        the long-context rates above the threshold, else this row (without it)."""
        lc = self.long_context
        if lc is not None and input_tokens > lc.above_input_tokens:
            return self._as(lc.rates)
        return self if lc is None else dataclasses.replace(self, long_context=None)

    def in_force(self, when: dt.datetime) -> PriceRow:
        """The rates in force at ``when`` (UTC): a window's while one covers it, else this
        row's own, with the long-context part kept. A row with no windows is itself."""
        if not self.windows:
            return self
        when = when.astimezone(dt.UTC)
        minute = when.hour * 60 + when.minute
        for w in self.windows:
            if when.weekday() in w.weekdays and w.start_minute <= minute < w.end_minute:
                return dataclasses.replace(self._as(w.rates), long_context=self.long_context)
        return dataclasses.replace(self, windows=())

    @property
    def cached_rate(self) -> int:
        """Picodollars per cache-read token: the cached rate, else the input rate."""
        return self.in_pico if self.cached_in_pico is None else self.cached_in_pico

    @property
    def write_rate(self) -> int:
        """Picodollars per cache-write token (5-minute or the only write): the write rate,
        else the input rate."""
        return self.in_pico if self.cache_write_pico is None else self.cache_write_pico

    @property
    def write_1h_rate(self) -> int:
        """Picodollars per 1-hour cache-write token: its own rate, else ``write_rate``."""
        return self.write_rate if self.cache_write_1h_pico is None else self.cache_write_1h_pico

    def discounted(self, discount_bp: int) -> PriceRow:
        """This row less a miner's discount. Each rate rounds DOWN (it is what we pay)."""
        if isinstance(discount_bp, bool) or not isinstance(discount_bp, int):
            raise MoneyError("discount_bp must be an integer")
        if not 0 <= discount_bp <= 9990:
            raise MoneyError(f"discount_bp out of range 0..9990: {discount_bp}")
        keep = BP - discount_bp

        def rates(r: PriceRow) -> PriceRow:
            return PriceRow(
                in_pico=r.in_pico * keep // BP,
                out_pico=r.out_pico * keep // BP,
                cached_in_pico=None if r.cached_in_pico is None else r.cached_in_pico * keep // BP,
                cache_write_pico=None
                if r.cache_write_pico is None
                else r.cache_write_pico * keep // BP,
                cache_write_1h_pico=None
                if r.cache_write_1h_pico is None
                else r.cache_write_1h_pico * keep // BP,
            )

        # One discount on EVERY rate (2026-12-13, owner decision): the long-context and the
        # time-windowed rates too, so a miner is never paid the base rate for a request its
        # provider bills at a dearer one.
        lc = self.long_context
        return dataclasses.replace(
            rates(self),
            row_id=self.row_id,
            sha256=self.sha256,
            long_context=None
            if lc is None
            else LongContext(above_input_tokens=lc.above_input_tokens, rates=rates(lc.rates)),
            windows=tuple(
                RateWindow(
                    weekdays=w.weekdays,
                    start_minute=w.start_minute,
                    end_minute=w.end_minute,
                    rates=rates(w.rates),
                )
                for w in self.windows
            ),
        )


@dataclass(frozen=True)
class LongContext:
    """A maker's long-context price: ``rates`` apply to the whole request when its input
    (cache reads and writes included) is ABOVE ``above_input_tokens``."""

    above_input_tokens: int
    rates: PriceRow

    def __post_init__(self) -> None:
        _check(self.above_input_tokens, "above_input_tokens")


@dataclass(frozen=True)
class RateWindow:
    """Rates in force on ``weekdays`` (0 = Monday, UTC) from ``start_minute`` to
    ``end_minute`` (minutes after 00:00 UTC, end excluded)."""

    weekdays: frozenset[int]
    start_minute: int
    end_minute: int
    rates: PriceRow

    def __post_init__(self) -> None:
        if not self.weekdays or not all(0 <= d <= 6 for d in self.weekdays):
            raise MoneyError("weekdays must be 0 (Monday) to 6")
        if not 0 <= self.start_minute < self.end_minute <= 24 * 60:
            raise MoneyError("a window runs from a start to a later end within one UTC day")


def lowest(a: PriceRow, b: PriceRow) -> PriceRow:
    """Each rate the lower of ``a``'s and ``b``'s (cached and write rates by their
    fallbacks), under ``a``'s identity: the cap when two official prices apply."""
    return PriceRow(
        in_pico=min(a.in_pico, b.in_pico),
        out_pico=min(a.out_pico, b.out_pico),
        cached_in_pico=min(a.cached_rate, b.cached_rate),
        row_id=a.row_id,
        sha256=a.sha256,
        cache_write_pico=min(a.write_rate, b.write_rate),
        cache_write_1h_pico=min(a.write_1h_rate, b.write_1h_rate),
    )


@dataclass(frozen=True)
class Usage:
    """Token counts for one request. ``input_tokens`` is the WHOLE prompt. Of it,
    ``cached_tokens`` were read from a prompt cache and ``cache_write_tokens`` were written
    to one (2026-12-05, additive), ``cache_write_1h_tokens`` of those with a 1-hour lifetime;
    the rest is uncached input. Reads plus writes never exceed ``input_tokens``."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0

    def __post_init__(self) -> None:
        _check(self.input_tokens, "input_tokens")
        _check(self.output_tokens, "output_tokens")
        _check(self.cached_tokens, "cached_tokens")
        _check(self.cache_write_tokens, "cache_write_tokens")
        _check(self.cache_write_1h_tokens, "cache_write_1h_tokens")
        if self.cached_tokens > self.input_tokens:
            raise MoneyError("cached_tokens exceeds input_tokens")
        if self.cached_tokens + self.cache_write_tokens > self.input_tokens:
            raise MoneyError("cache reads and writes exceed input_tokens")
        if self.cache_write_1h_tokens > self.cache_write_tokens:
            raise MoneyError("cache_write_1h_tokens exceeds cache_write_tokens")

    @property
    def uncached_tokens(self) -> int:
        """Input neither read from nor written to a cache."""
        return self.input_tokens - self.cached_tokens - self.cache_write_tokens

    @property
    def cache_write_5m_tokens(self) -> int:
        """Cache writes that are not 1-hour writes (5-minute, or a maker's only kind)."""
        return self.cache_write_tokens - self.cache_write_1h_tokens

    def writes_as_input(self) -> Usage:
        """The same usage with every cache write counted as plain input (``price`` then
        charges writes at ``in_pico``)."""
        if not self.cache_write_tokens:
            return self
        return Usage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cached_tokens=self.cached_tokens,
        )


def price(row: PriceRow, usage: Usage) -> int:
    """Picodollars for ``usage`` at ``row``. Exact: rates are integers per token. Uncached
    input at ``in_pico``, cache reads at the cached rate, cache writes at the write rates
    (each falling back as ``PriceRow`` says), output at ``out_pico``."""
    return (
        usage.uncached_tokens * row.in_pico
        + usage.cached_tokens * row.cached_rate
        + usage.cache_write_5m_tokens * row.write_rate
        + usage.cache_write_1h_tokens * row.write_1h_rate
        + usage.output_tokens * row.out_pico
    )


def price_for_size(row: PriceRow, usage: Usage) -> int:
    """Picodollars for ``usage`` at the rates ``row`` charges for a request of its size
    (2026-12-15): the long-context rates when its input is above the row's threshold
    (``PriceRow.for_input``), else the row's own. What a priced or miner route costs; a row
    without a long-context part is ``price`` exactly."""
    return price(row.for_input(usage.input_tokens), usage)


def apply_markup(pico: int, markup_bp: int) -> int:
    """``pico`` plus a markup, rounded up (a buyer charge)."""
    _check(pico, "pico")
    if isinstance(markup_bp, bool) or not isinstance(markup_bp, int) or markup_bp < 0:
        raise MoneyError("markup_bp must be a non-negative integer")
    return ceil_div(pico * (BP + markup_bp), BP)


def apply_margin(pico: int, margin_milli: int) -> int:
    """``pico`` times a margin given in thousandths (1400 = 1.4x), rounded up."""
    _check(pico, "pico")
    if isinstance(margin_milli, bool) or not isinstance(margin_milli, int) or margin_milli < 0:
        raise MoneyError("margin_milli must be a non-negative integer")
    return ceil_div(pico * margin_milli, 1000)
