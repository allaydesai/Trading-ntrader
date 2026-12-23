"""Frozen copy of the whole-file stock/ETF parser, the oracle for the streaming parser.

``FirstRateCsvParser.parse_file`` used to read the file whole, hold every row, build every bar
and sort/de-duplicate the lot. The streaming parser must produce exactly the same bars, so
this is that implementation verbatim (as of 6f0eece), kept only for the parity tests.
"""

import calendar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity

from src.models.catalog import ValidationResult
from src.services.bar_timestamps import US_EQUITY_CLOSE, close_stamp
from src.services.firstrate.parsers.base import BaseParser, RawBarData

_ZONE = ZoneInfo("America/New_York")
_MAX_PRICE_PRECISION = 9


def _decimals(raw: str) -> int:
    try:
        exponent = Decimal(raw).as_tuple().exponent
    except InvalidOperation:
        return 0
    return max(0, -exponent) if isinstance(exponent, int) else 0


def _fixed_price(raw: str, precision: int) -> Price:
    return Price.from_str(format(Decimal(raw).quantize(Decimal(1).scaleb(-precision)), "f"))


def _timestamp(ts_str: str) -> datetime:
    if " " in ts_str:
        dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
    else:
        dt = datetime.strptime(ts_str, "%Y-%m-%d")
    return dt.replace(tzinfo=_ZONE).astimezone(timezone.utc)


def _row_to_bar(row: RawBarData, bar_type: BarType, precision: int) -> Bar | None:
    try:
        dt = close_stamp(_timestamp(row.timestamp), str(bar_type.spec), US_EQUITY_CLOSE)
        ts_nanos = calendar.timegm(dt.timetuple()) * 1_000_000_000
        return Bar(
            bar_type=bar_type,
            open=_fixed_price(row.open, precision),
            high=_fixed_price(row.high, precision),
            low=_fixed_price(row.low, precision),
            close=_fixed_price(row.close, precision),
            volume=Quantity.from_str(format(Decimal(row.volume), "f")),
            ts_event=ts_nanos,
            ts_init=ts_nanos,
        )
    except Exception:
        return None


def legacy_parse(file_path: Path, bar_type: BarType) -> tuple[list[Bar], ValidationResult | None]:
    """The old ``parse_file``: the bars and the raw-row validation (``None`` if no lines)."""
    lines = [
        raw.strip("\r").strip()
        for raw in file_path.read_text(encoding="utf-8").splitlines()
        if raw.strip("\r").strip()
    ]
    if not lines:
        return [], None
    rows: list[RawBarData] = []
    for line in lines:
        parts = line.split(",")
        if len(parts) != 6:
            continue
        stripped = [p.strip() for p in parts]
        rows.append(RawBarData(*stripped))
    validation = BaseParser.validate_bars(_Shim(), rows)  # type: ignore[arg-type]
    widest = max((_decimals(p) for r in rows for p in (r.open, r.high, r.low, r.close)), default=0)
    precision = min(widest, _MAX_PRICE_PRECISION)
    bars = [bar for row in rows if (bar := _row_to_bar(row, bar_type, precision)) is not None]
    bars.sort(key=lambda b: b.ts_init)
    seen: dict[int, int] = {}
    for idx, bar in enumerate(bars):
        seen[bar.ts_init] = idx
    if len(seen) != len(bars):
        bars = [bars[idx] for idx in sorted(seen.values())]
    return bars, validation


class _Shim:
    """``validate_bars`` only needs ``self`` as a namespace."""
