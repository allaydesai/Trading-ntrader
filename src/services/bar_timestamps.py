"""Bar close timestamps: every importer stamps a bar at its close.

Vendors label a bar by its **open** (FirstRate's ``09:30`` row covers 09:30:00-09:30:59, a
Kraken candle's time is its open). Nautilus orders backtest data and sets the engine clock by
``ts_init``, and its own aggregators stamp ``ts_event = ts_init = close``. A bar stored at its
open therefore reaches ``on_bar`` with its full OHLCV before it could exist: one bar of
look-ahead for every clock-driven rule (timers, time-of-day cutoffs, session windows) and for
any mix of timeframes. So the importers store ``ts_event = ts_init = close``:

- **Intraday** (``SECOND``/``MINUTE``/``HOUR``): close = open + the bar's step, in absolute
  time (the open is converted to UTC first, so a daylight-saving change never stretches or
  shrinks a bar).
- **Daily** (``1-DAY``): close = the session close of the bar's trading date, a
  :class:`DailyClose` per asset class (US equities and ETFs 16:00 New York, CME futures and
  spot FX 17:00 New York, crypto the last microsecond of its UTC day). Stamped there,
  Nautilus' ``1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL`` aggregation folds Monday to Friday (Monday
  to Sunday for crypto) into one week: every close falls inside its own week, after Monday
  00:00 UTC and before the next.

The shift is applied once, by the parser, to a vendor's open label; it is never applied to
bars that are already in a catalog, so a re-import cannot shift twice. Catalogs written before
this convention hold open-stamped bars and must be rebuilt (``import`` re-imports them: the
re-run classifier compares the close of the source's last row with the stored end, and an
open-stamped end never matches).

Pure pandas and stdlib: the import re-run classifier uses it without loading Nautilus.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas as pd

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

#: Intraday aggregations and the length of one step.
_STEP = {
    "SECOND": pd.Timedelta(seconds=1),
    "MINUTE": pd.Timedelta(minutes=1),
    "HOUR": pd.Timedelta(hours=1),
}


@dataclass(frozen=True)
class DailyClose:
    """Where a daily bar closes, from the wall-clock stamp its parser reads for the row.

    Attributes:
        timezone: The wall clock of the session (IANA name).
        offset: Added to the row's wall-clock stamp to reach the session close. A FirstRate
            daily row reads as 00:00 of its date (the FX parser reads it as the session open,
            17:00 the day before), so the offset is that session's close from there.
        session: How long the session runs to that close; ``close - session`` is the bar's
            open. The gap-aware fill model uses it: a next-open order sent after the open
            cannot fill at it.
        close_time: The close on the session's wall clock: where the importers stamp a daily
            bar (:func:`at_session_close`).
    """

    timezone: str
    offset: pd.Timedelta
    session: pd.Timedelta
    close_time: time


#: US stocks and ETFs: the regular session closes 16:00 New York (FirstRate daily bars are
#: the 09:30-16:00 session). Early-close days still stamp 16:00: later than the close, never
#: earlier.
US_EQUITY_CLOSE = DailyClose(
    "America/New_York",
    pd.Timedelta(hours=16),
    session=pd.Timedelta(hours=6, minutes=30),
    close_time=time(16),
)
#: CME futures: trade date ``D`` runs ``D-1 18:00`` to ``D 17:00`` New York.
CME_CLOSE = DailyClose(
    "America/New_York", pd.Timedelta(hours=17), session=pd.Timedelta(hours=23), close_time=time(17)
)
#: Spot FX: the FX parser reads a daily row dated ``D`` as its session open ``D-1 17:00``
#: New York; the session closes 24 wall-clock hours later, ``D 17:00``.
FX_CLOSE = DailyClose(
    "America/New_York", pd.Timedelta(days=1), session=pd.Timedelta(days=1), close_time=time(17)
)
#: Crypto (FirstRate and Kraken): a UTC day, ``D 00:00`` to ``D+1 00:00`` UTC, stamped at its
#: last microsecond, ``D 23:59:59.999999``: the bar keeps its own calendar date, so a date-only
#: backtest window (which ends at ``23:59:59.999999``) and daily reporting hold it on ``D``
#: (Nautilus' IB adapter stamps day bars just before midnight for the same reason).
_UTC_DAY = pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
UTC_DAY_CLOSE = DailyClose("UTC", _UTC_DAY, session=_UTC_DAY, close_time=time(23, 59, 59, 999999))


def _aggregation(spec: str) -> tuple[int, str]:
    """``(step, aggregation)`` of a spec such as ``"5-MINUTE-LAST"`` or ``"1-DAY"``."""
    parts = spec.upper().split("-")
    if len(parts) < 2 or not parts[0].isdigit():
        raise ValueError(f"not a bar specification: {spec!r}")
    return int(parts[0]), parts[1]


@lru_cache(maxsize=None)
def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


@lru_cache(maxsize=256)
def bar_step(spec: str) -> pd.Timedelta | None:
    """The duration of an intraday bar; ``None`` for a daily bar (closed by its session).

    Raises:
        ValueError: The spec is not intraday or ``1-DAY`` (no importer writes other bars).
    """
    step, aggregation = _aggregation(spec)
    if aggregation in _STEP:
        return step * _STEP[aggregation]
    if aggregation == "DAY" and step == 1:
        return None
    raise ValueError(f"no close-stamp rule for {spec!r} bars (intraday or 1-DAY only)")


def close_stamps(opens: pd.Series, spec: str, daily: DailyClose) -> pd.Series:
    """The UTC close of each bar, from its UTC open stamps (``NaT`` stays ``NaT``).

    Args:
        opens: tz-aware open stamps, as the parser reads them from the vendor's labels.
        spec: The bar specification (``"1-MINUTE-LAST"``, ``"1-DAY-MID"``).
        daily: The session rule for daily bars (ignored for intraday bars).
    """
    step = bar_step(spec)
    if step is not None:
        return opens + step
    wall = opens.dt.tz_convert(daily.timezone).dt.tz_localize(None) + daily.offset
    # Session closes (16:00, 17:00, 00:00) never fall in a daylight-saving transition.
    return wall.dt.tz_localize(daily.timezone).dt.tz_convert("UTC")


def close_stamp(open_: datetime, spec: str, daily: DailyClose) -> datetime:
    """:func:`close_stamps` for one tz-aware open (a naive one is read as UTC).

    Scalar arithmetic, no pandas objects: the equity CSV parser calls it once per row.
    """
    # In UTC first: timedelta arithmetic on a New York datetime would follow the wall clock.
    stamp = open_.astimezone(timezone.utc) if open_.tzinfo else open_.replace(tzinfo=timezone.utc)
    step = bar_step(spec)
    if step is not None:
        return stamp + step.to_pytimedelta()
    zone = _zone(daily.timezone)
    wall = stamp.astimezone(zone).replace(tzinfo=None) + daily.offset.to_pytimedelta()
    return wall.replace(tzinfo=zone).astimezone(timezone.utc)


def close_ns(open_ns: int, spec: str, daily: DailyClose) -> int:
    """:func:`close_stamps` for one UTC nanosecond open (integer arithmetic intraday)."""
    step = bar_step(spec)
    if step is not None:
        return open_ns + int(step.value)
    seconds, rest = divmod(open_ns, 1_000_000_000)
    opened = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return datetime_ns(close_stamp(opened, spec, daily)) + rest


def datetime_ns(moment: datetime) -> int:
    """UTC nanoseconds of ``moment``, exact (a naive one is read as UTC).

    ``int(moment.timestamp() * 1e9)`` goes through a float and lands a few ns off, which
    moves a bound past a close stamped at a microsecond (a crypto daily ``23:59:59.999999``).
    """
    if isinstance(moment, pd.Timestamp):
        stamp = moment if moment.tzinfo is not None else moment.tz_localize("UTC")
        return int(stamp.value)
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    elapsed = aware - _EPOCH
    return (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000_000 + elapsed.microseconds * 1_000


def at_session_close(ts_ns: int, daily: DailyClose) -> bool:
    """Whether the UTC-ns stamp ``ts_ns`` is ``daily``'s session close on its wall clock.

    The importers stamp a daily bar there; a bar stamped anywhere else (a generic CSV's end of
    UTC day, an open stamp from before close stamps) follows another convention.
    """
    seconds, rest = divmod(ts_ns, 1_000_000_000)
    if rest % 1_000:
        return False
    wall = datetime.fromtimestamp(seconds, tz=_zone(daily.timezone))
    return wall.time().replace(microsecond=rest // 1_000) == daily.close_time
