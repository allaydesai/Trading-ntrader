"""FirstRate headerless CSV parser (stocks and ETFs), streamed in chunks.

Parses 6-column headerless CSV files (Datetime/Date, O, H, L, C, Volume) into Nautilus Bar
objects. Handles both daily (date-only) and intraday (datetime) formats, along with known data
issues: leading blank lines, CRLF line endings, empty files, and float volume notation.

FirstRate labels a bar by its open; the parser stores it at its close
(``ts_event == ts_init == close``, :mod:`src.services.bar_timestamps`): an intraday
bar one step after its label, a daily bar at the 16:00 New York session close.

A 1-minute file holds up to ~5M rows, so :meth:`FirstRateCsvParser.iter_chunks` never holds it
whole. It reads the file twice, a chunk at a time:

1. a cheap scan finds what only the whole file can say: the one price precision of the file and
   how far out of order its rows run (``lateness``);
2. the parse builds one chunk's bars at a time and yields them in ascending, non-overlapping
   batches, holding back only the bars a later row could still replace or precede.

The bars are exactly what a whole-file parse produced: sorted by close, a repeated stamp
resolved to its LAST occurrence wherever the repeat sits (FirstRate repeats the final day at the
end of a file as a correction), every price at the widest precision the file carries, padded
through ``Decimal`` (never float rounding).

The format is shared by all FirstRate data products (ETF, Stocks, etc.), so this parser is
registered for every supported asset class.
"""

import operator
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import pandas as pd
import structlog
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Price, Quantity

from src.models.catalog import AssetClass, ValidationResult
from src.services.bar_timestamps import US_EQUITY_CLOSE, DailyClose
from src.services.firstrate.parsers.base import (
    BarChunk,
    BaseParser,
    RawBarData,
    register_parser,
)
from src.services.firstrate.parsers.firstrate_futures_parser import (
    DEFAULT_CHUNK_ROWS,
    MAX_ERRORS,
    _to_utc_ns,
    at_close,
)

logger = structlog.get_logger(__name__)

#: Nautilus' standard-precision ceiling for prices.
_MAX_PRICE_PRECISION = 9

_COLUMNS = 6
#: A repeated final day is ~1 session out of order; past a week the hold-back is costly.
_MAX_EXPECTED_LATENESS_NS = 7 * 86_400 * 1_000_000_000
_PRICE_COLUMNS = (1, 2, 3, 4)
_by_stamp = operator.attrgetter("ts_init")


def _decimals(raw: str) -> int:
    """Decimal places a price string is written with (``"5918.9"`` -> 1); 0 if unparseable."""
    try:
        exponent = Decimal(raw).as_tuple().exponent
    except InvalidOperation:
        return 0
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _fixed_price(raw: str, precision: int) -> Price:
    """``raw`` padded (or, past the cap, rounded half-even) to ``precision`` decimals."""
    return Price.from_str(format(Decimal(raw).quantize(Decimal(1).scaleb(-precision)), "f"))


def _parse_volume(raw: str) -> Quantity:
    """Parse a FirstRate volume string into an exact Quantity.

    FirstRate emits volume in mixed notation across products: plain integers, trailing-zero
    floats (``"1234567.0"``), and occasional scientific notation (``"1.23e6"``). Normalizing
    through ``Decimal`` then ``format(..., "f")`` handles all three exactly (``int(float(v))``
    truncated fractional / exponential volume).
    """
    return Quantity.from_str(format(Decimal(raw), "f"))


@dataclass
class _Rows:
    """One chunk of well-formed rows (6 stripped columns) and their source line numbers."""

    rows: list[list[str]]
    lines: list[int]


def _read_rows(file_path: Path, chunk_rows: int, *, warn: bool) -> Iterator[tuple[_Rows, bool]]:
    """The file's 6-column rows, ``chunk_rows`` at a time, each chunk flagged if it is the last.

    Blank lines are skipped (``line_num`` counts the others), CR and whitespace are stripped
    from each line and field, and a line that is not exactly 6 comma-separated fields is
    skipped (logged when ``warn``). A full chunk is handed over when the next row arrives, so
    "last" is known exactly while only one chunk is held.
    """
    rows: list[list[str]] = []
    lines: list[int] = []
    line_num = 0
    with file_path.open(encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            line_num += 1
            parts = line.split(",")
            if len(parts) != _COLUMNS:
                if warn:
                    logger.warning("skipping_malformed_row", line_num=line_num, columns=len(parts))
                continue
            if len(rows) >= chunk_rows:
                yield _Rows(rows, lines), False
                rows, lines = [], []
            rows.append([part.strip() for part in parts])
            lines.append(line_num)
    if rows:
        yield _Rows(rows, lines), True


@dataclass
class _FileScan:
    """What only the whole file can say, found by the first pass.

    Attributes:
        precision: The one decimal count every price is emitted at: the widest any price
            string of any well-formed row carries, capped at ``_MAX_PRICE_PRECISION``.
        lateness: The most (ns) a row's close lags the latest close before it (0 for a file in
            time order). A row can only repeat or precede rows within this distance, so a bar
            older than the newest close by more than this can never change.
    """

    precision: int = 0
    lateness: int = 0


def _stamps(
    rows: list[list[str]], bar_type: BarType, daily: DailyClose
) -> tuple[list[int], list[bool]]:
    """Close stamps (ns) of the rows' labels, and which of them parsed."""
    closes = at_close(_to_utc_ns, bar_type, daily)(pd.Series([row[0] for row in rows], dtype=str))
    return closes.astype("int64").tolist(), closes.notna().tolist()


def _scan(file_path: Path, bar_type: BarType, daily: DailyClose, chunk_rows: int) -> _FileScan:
    """First pass: the file's price precision and lateness (see :class:`_FileScan`)."""
    found = _FileScan()
    newest: int | None = None
    widest = 0
    for chunk, _last in _read_rows(file_path, chunk_rows, warn=False):
        for column in _PRICE_COLUMNS:
            widest = max(widest, *(_decimals(raw) for raw in {r[column] for r in chunk.rows}))
        stamps, parsed = _stamps(chunk.rows, bar_type, daily)
        seen = np.array(stamps, dtype=np.int64)[np.array(parsed, dtype=bool)]
        if not seen.size:
            continue
        running = np.maximum.accumulate(seen)
        if newest is not None:
            running = np.maximum(running, newest)
        found.lateness = max(found.lateness, int((running - seen).max()))
        newest = int(running[-1])
    found.precision = min(widest, _MAX_PRICE_PRECISION)
    return found


def _lookup(values: set[str], convert) -> dict:
    """``convert(raw)`` for each distinct string; ``None`` where it raises (an unusable row)."""
    table = {}
    for raw in values:
        try:
            table[raw] = convert(raw)
        except Exception:  # noqa: BLE001 - Decimal/Price/Quantity reject in several ways
            table[raw] = None
    return table


def _build_bars(
    chunk: _Rows, bar_type: BarType, precision: int, stamps: list[int], parsed: list[bool]
) -> list[Bar]:
    """The chunk's rows as bars, in file order; a row that cannot be a bar is logged and skipped.

    Each distinct price and volume string is converted once (a chunk repeats a few thousand
    prices a million times).
    """
    prices = _lookup(
        {r[c] for r in chunk.rows for c in _PRICE_COLUMNS}, lambda raw: _fixed_price(raw, precision)
    )
    volumes = _lookup({r[5] for r in chunk.rows}, _parse_volume)
    bars: list[Bar] = []
    for row, line_num, ts_ns, ok in zip(chunk.rows, chunk.lines, stamps, parsed):
        opened, high, low, close = (prices[row[c]] for c in _PRICE_COLUMNS)
        volume = volumes[row[5]]
        if not ok or any(v is None for v in (opened, high, low, close, volume)):
            logger.warning("skipping_unparseable_row", line_num=line_num)
            continue
        try:
            bars.append(
                Bar(
                    bar_type=bar_type,
                    open=opened,
                    high=high,
                    low=low,
                    close=close,
                    volume=volume,
                    ts_event=ts_ns,
                    ts_init=ts_ns,
                )
            )
        except Exception:  # noqa: BLE001 - Nautilus rejects an inconsistent OHLC bar
            logger.warning("skipping_unparseable_row", line_num=line_num, exc_info=True)
    return bars


def _last_per_stamp(bars: list[Bar]) -> list[Bar]:
    """``bars`` (sorted by stamp, file order within a stamp) with one bar per stamp: the last."""
    unique: list[Bar] = []
    for bar in bars:
        if unique and unique[-1].ts_init == bar.ts_init:
            unique[-1] = bar
        else:
            unique.append(bar)
    return unique


@register_parser(asset_class=AssetClass.ETF)
@register_parser(asset_class=AssetClass.STOCK)
class FirstRateCsvParser(BaseParser):
    """Chunked parser for FirstRate headerless CSV files.

    Handles both daily (``YYYY-MM-DD``) and intraday (``YYYY-MM-DD HH:MM:SS``) timestamp
    formats. The file format is identical across FirstRate asset-class products, so this
    parser is registered for ETF and STOCK alike.
    """

    #: Session close of a daily bar (the regular US session).
    daily_close: DailyClose = US_EQUITY_CLOSE

    def __init__(self, chunk_rows: int = DEFAULT_CHUNK_ROWS) -> None:
        if chunk_rows <= 0:
            raise ValueError(f"chunk_rows must be positive, got {chunk_rows}")
        self.chunk_rows = chunk_rows
        self.last_validation = None

    def iter_chunks(
        self, file_path: Path, bar_type: BarType, price_precision: int | None = None
    ) -> Iterator[BarChunk]:
        """Yield ascending, non-overlapping bar batches; ``last_validation`` totals them.

        The first pass (run on the first ``next()``, before any bar is yielded) reads the whole
        file, so an unreadable file raises before the caller changes anything. A batch holds
        bars strictly after the previous one's; the bars that a later row could still replace
        or precede are held back until it cannot (``_FileScan.lateness``): a file in time order
        holds back only its latest stamp, a repeated final day about one session.

        Args:
            file_path: Path to the headerless CSV/txt file.
            bar_type: Nautilus BarType for the bars.
            price_precision: Fixes the price precision; by default the widest the file carries.
        """
        scan = _scan(file_path, bar_type, self.daily_close, self.chunk_rows)
        precision = scan.precision if price_precision is None else price_precision
        if scan.lateness > _MAX_EXPECTED_LATENESS_NS:
            logger.warning(
                "firstrate_file_far_out_of_order",
                file=str(file_path),
                lateness_days=round(scan.lateness / 86_400_000_000_000, 1),
                note="bars older than this are held in memory until the file is read",
            )
        totals = ValidationResult(valid=True, errors=[], row_count=0, invalid_rows=0)
        self.last_validation = totals
        held: list[Bar] = []
        newest: int | None = None
        written: int | None = None
        dropped = repeats = 0
        for chunk, last in _read_rows(file_path, self.chunk_rows, warn=True):
            summary = self._validate_chunk(chunk, totals)
            stamps, parsed = _stamps(chunk.rows, bar_type, self.daily_close)
            seen = [ts for ts, ok in zip(stamps, parsed) if ok]
            newest = max([*seen, *([newest] if newest is not None else [])], default=newest)
            bars = _build_bars(chunk, bar_type, precision, stamps, parsed)
            chunk.rows.clear()  # the bars hold everything now: free the text before the write
            chunk.lines.clear()
            merged = held + bars
            merged.sort(key=_by_stamp)
            unique = _last_per_stamp(merged)
            repeats += len(merged) - len(unique)
            if last:  # nothing can follow the final chunk: everything held is final
                cut = len(unique)
            else:
                cut = (
                    0
                    if newest is None
                    else bisect_left(unique, newest - scan.lateness, key=_by_stamp)
                )
            ready, held = unique[:cut], unique[cut:]
            ready, behind = self._after(ready, written)
            written = ready[-1].ts_init if ready else written
            del stamps, parsed, seen  # per-row lists: not needed while the part is written
            dropped += behind
            yield BarChunk(ready, summary[0], summary[1], behind, summary[2])
        self._log_totals(file_path, totals, repeats, dropped)

    def parse_file(
        self,
        file_path: Path,
        instrument_id: InstrumentId,
        bar_type: BarType,
    ) -> list[Bar]:
        """Whole-file convenience over :meth:`iter_chunks` (small files and tests only).

        Returns:
            List of Bar objects sorted by ts_init ascending.
        """
        return [bar for chunk in self.iter_chunks(file_path, bar_type) for bar in chunk.bars]

    def map_instrument_id(self, ticker: str, bar_type_spec: str) -> InstrumentId:
        """Map ticker to InstrumentId with a default ARCA venue.

        Args:
            ticker: Raw ticker symbol (e.g. "SPY").
            bar_type_spec: Bar type spec string.

        Returns:
            InstrumentId with default .ARCA venue.
        """
        return InstrumentId.from_str(f"{ticker}.ARCA")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _validate_chunk(self, chunk: _Rows, totals: ValidationResult) -> tuple[int, int, list[str]]:
        """Run the integrity gate on a chunk and fold it into ``totals``.

        The gate (:meth:`BaseParser.validate_bars`) surfaces structural issues (high < low,
        non-positive prices, negative volume) that Nautilus' Bar constructor does NOT reject
        cleanly; ``last_validation`` is the only place the dropped rows stay visible
        (Story 2.5 AC1/AC4). Returns the chunk's row count, invalid rows and kept errors.
        """
        result = self.validate_bars(
            [RawBarData(*row) for row in chunk.rows], start=totals.row_count
        )
        errors = result.errors[: max(0, MAX_ERRORS - len(totals.errors))]
        totals.row_count += result.row_count
        totals.invalid_rows += result.invalid_rows
        totals.errors.extend(errors)
        totals.valid = totals.invalid_rows == 0
        return result.row_count, result.invalid_rows, errors

    @staticmethod
    def _after(bars: list[Bar], written: int | None) -> tuple[list[Bar], int]:
        """``bars`` later than the last stamp written, and how many were not (always 0 unless
        the file changed between the two passes: a part must never overlap the previous one)."""
        if written is None:
            return bars, 0
        later = [bar for bar in bars if bar.ts_init > written]
        return later, len(bars) - len(later)

    @staticmethod
    def _log_totals(file_path: Path, totals: ValidationResult, repeats: int, dropped: int) -> None:
        if not totals.valid:
            logger.warning(
                "bar_validation_failed",
                file=str(file_path),
                invalid_rows=totals.invalid_rows,
                row_count=totals.row_count,
                errors=totals.errors[:10],
            )
        if repeats:
            logger.warning("duplicate_timestamps_removed", count=repeats)
        if dropped:
            logger.warning("firstrate_rows_out_of_order", file=str(file_path), dropped=dropped)
