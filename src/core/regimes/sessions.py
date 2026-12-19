"""Map a daily bar's timestamp to its trading-session date (tasks.md 1b.1).

The calendar is keyed by session date, so every series must say which session each of
its daily bars is. Three stamping conventions are supported, and one series must use one:

- ``session_close``: the session close on the session date, 16:00 New York (US stocks and
  ETFs) or 17:00 New York (CME futures, spot FX): ``D 16:00`` / ``D 17:00`` → ``D``. The
  importers stamp every daily bar at its close (``src.services.bar_timestamps``).
- ``session_date``: 00:00 New York of the session date. FirstRate ETF and futures daily
  bars imported before bars were close-stamped (``firstrate-etf``, ``firstrate-futures``
  until they are rebuilt) are stamped this way.
- ``session_open``: 17:00 New York on the previous calendar day (``D-1 17:00`` → ``D``;
  a Sunday stamp → Monday), the earlier session-open stamp of FX daily bars. CME Globex
  itself opens at 18:00 New York after the maintenance break, and an 18:00 stamp is refused
  because no importer writes it. No session opens on a Friday or Saturday evening.

A 17:00 stamp is a close or an open depending on the side of the session it sits on, which
the series shows by its weekdays: a Friday 17:00 is a close (no session opens then) and a
Sunday 17:00 an open (none closes then). A 17:00 series with a Friday and no Sunday is
``session_close``, one with a Sunday and no Friday ``session_open``; one with both, or with
neither (Monday to Thursday only), is refused, since it could be either. No session date is
a Saturday or Sunday.

The hour is read on the New York wall clock, so the UTC hour moves with daylight saving
and a 17:00 stamp is 21:00Z in summer and 22:00Z in winter. An exchange holiday has no
bar, so it simply yields no date. Any other stamp is refused rather than guessed: keying
labels one day off would silently misalign every report built on them. (FX trade days use
their own rule, ``src.services.fx.sessions``, which keeps out-of-session bars; FX has no
regime calendar.)
"""

from datetime import date, timedelta

import pandas as pd

NEW_YORK = "America/New_York"
#: (hour, minute) on the New York wall clock → convention name; 17:00 is decided per series.
CONVENTIONS: dict[tuple[int, int], str] = {(0, 0): "session_date", (16, 0): "session_close"}
_SEVENTEEN = (17, 0)
_FRIDAY, _SATURDAY, _SUNDAY = 4, 5, 6
#: Saturday and Sunday: no US equity or CME session is dated on a weekend.
_WEEKEND = (_SATURDAY, _SUNDAY)


class UnsupportedSessionStamp(ValueError):
    """A daily-bar stamp that fits no supported convention."""


def _check_shape(stamp: pd.Timestamp) -> tuple[int, int]:
    key = (stamp.hour, stamp.minute)
    if (key not in CONVENTIONS and key != _SEVENTEEN) or (
        stamp.second or stamp.microsecond or stamp.nanosecond
    ):
        raise UnsupportedSessionStamp(
            f"{stamp.isoformat()} fits no supported daily-bar stamp (00:00 New York session "
            "date, 16:00 or 17:00 New York session close, or 17:00 New York the day before "
            "the session)"
        )
    if key != _SEVENTEEN and stamp.dayofweek in _WEEKEND:
        raise UnsupportedSessionStamp(
            f"{stamp.isoformat()}: no session falls on a {stamp.day_name()}"
        )
    return key


def _seventeen_convention(stamps: list[pd.Timestamp]) -> str:
    """A 17:00 series is a close or an open by the weekdays it falls on (module docstring)."""
    days = {stamp.dayofweek for stamp in stamps}
    if _SATURDAY in days:
        saturday = next(s for s in stamps if s.dayofweek == _SATURDAY)
        raise UnsupportedSessionStamp(
            f"{saturday.isoformat()}: no CME session opens or closes on a Saturday evening"
        )
    if _FRIDAY in days and _SUNDAY in days:
        raise UnsupportedSessionStamp(
            "the 17:00 series has Friday stamps (session closes) and Sunday stamps "
            "(session opens): it mixes stamp conventions"
        )
    if _FRIDAY in days:
        return "session_close"
    if _SUNDAY in days:
        return "session_open"
    raise UnsupportedSessionStamp(
        "the 17:00 series has no Friday or Sunday stamp, so it cannot tell a session close "
        "(D 17:00) from a session open (D-1 17:00)"
    )


def session_convention(stamps: pd.DatetimeIndex) -> str | None:
    """The single convention of ``stamps``; ``None`` when empty. Raises on anything else."""
    if stamps.tz is None:
        raise UnsupportedSessionStamp("daily-bar stamps carry no timezone")
    local = stamps.tz_convert(NEW_YORK)
    found: set[str] = set()
    seventeen: list[pd.Timestamp] = []
    for stamp in local:
        key = _check_shape(stamp)
        if key == _SEVENTEEN:
            seventeen.append(stamp)
        else:
            found.add(CONVENTIONS[key])
    if seventeen:
        found.add(_seventeen_convention(seventeen))
    if len(found) > 1:
        raise UnsupportedSessionStamp(f"the series mixes stamp conventions: {sorted(found)}")
    return found.pop() if found else None


def session_dates(stamps: pd.DatetimeIndex) -> list[date]:
    """The session date of every stamp, in order."""
    convention = session_convention(stamps)
    local_dates = list(stamps.tz_convert(NEW_YORK).date) if len(stamps) else []
    if convention == "session_open":
        return [day + timedelta(days=1) for day in local_dates]
    return local_dates
