"""Daily-bar stamp → session date (tasks.md 1b.1).

Three conventions are supported, one per series: a bar stamped at its session close
(16:00 or 17:00 New York on the session date, how the importers stamp daily bars) or at
00:00 New York (FirstRate ETF and futures daily bars imported before close stamps) carries
its session date, and a bar stamped at its session open, 17:00 New York on the previous
calendar day, belongs to the next day (``D-1 17:00`` → ``D``; Sunday's open → Monday). A
17:00 series is a close or an open by its weekdays (a Friday closes, a Sunday opens).
Anything else is refused.
"""

from datetime import date

import pandas as pd
import pytest

from src.core.regimes.sessions import UnsupportedSessionStamp, session_dates


def utc(*stamps: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(list(stamps), tz="UTC")


def new_york(*stamps: str) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(list(stamps)).tz_localize("America/New_York").tz_convert("UTC")


def test_midnight_stamps_are_their_own_session_date():
    stamps = utc("2024-01-02 05:00", "2024-07-01 04:00")  # 00:00 EST, 00:00 EDT
    assert session_dates(stamps) == [date(2024, 1, 2), date(2024, 7, 1)]


def test_a_weekday_session_open_belongs_to_the_next_day():
    # The Sunday open marks the series as session opens.
    stamps = new_york("2024-01-02 17:00", "2024-01-03 17:00", "2024-01-07 17:00")
    assert session_dates(stamps) == [date(2024, 1, 3), date(2024, 1, 4), date(2024, 1, 8)]


def test_the_sunday_open_is_mondays_session():
    stamps = new_york("2024-01-04 17:00", "2024-01-07 17:00")  # Thursday, Sunday
    assert session_dates(stamps) == [date(2024, 1, 5), date(2024, 1, 8)]


def test_spring_forward_sunday_open_maps_to_monday():
    # 2024-03-10: clocks go forward at 02:00, so Sunday 17:00 is 21:00Z, not 22:00Z.
    stamps = utc("2024-03-07 22:00", "2024-03-10 21:00", "2024-03-11 21:00")
    assert session_dates(stamps) == [date(2024, 3, 8), date(2024, 3, 11), date(2024, 3, 12)]


def test_fall_back_sunday_open_maps_to_monday():
    # 2024-11-03: clocks go back at 02:00, so Sunday 17:00 is 22:00Z again.
    stamps = utc("2024-10-31 21:00", "2024-11-03 22:00", "2024-11-04 22:00")
    assert session_dates(stamps) == [date(2024, 11, 1), date(2024, 11, 4), date(2024, 11, 5)]


def test_the_wall_clock_hour_decides_not_the_utc_hour():
    # 22:00Z is 18:00 EDT in summer: not a 17:00 session open.
    with pytest.raises(UnsupportedSessionStamp, match="2024-07-01"):
        session_dates(utc("2024-07-01 22:00"))


def test_a_holiday_with_no_session_leaves_no_date():
    # Good Friday 2024-03-29: no CME session. Thursday's session opened Wednesday 17:00;
    # the next open is Sunday 17:00, for Monday.
    stamps = new_york("2024-03-27 17:00", "2024-03-31 17:00")
    assert session_dates(stamps) == [date(2024, 3, 28), date(2024, 4, 1)]


def test_christmas_midweek_skips_the_holiday():
    # Christmas 2024 is a Wednesday: Tuesday's session opened Monday 17:00, and the
    # next open is Wednesday 17:00, for Thursday (Sunday's open marks the convention).
    stamps = new_york("2024-12-22 17:00", "2024-12-23 17:00", "2024-12-25 17:00")
    assert session_dates(stamps) == [date(2024, 12, 23), date(2024, 12, 24), date(2024, 12, 26)]


def test_no_session_opens_or_closes_on_a_saturday_evening():
    with pytest.raises(UnsupportedSessionStamp, match="no CME session opens or closes"):
        session_dates(new_york("2024-01-05 17:00", "2024-01-06 17:00"))


def test_a_friday_17_00_is_a_session_close_not_an_open():
    assert session_dates(new_york("2024-01-05 17:00")) == [date(2024, 1, 5)]


@pytest.mark.parametrize("stamp", ["2024-01-02 09:30", "2024-01-02 15:00", "2024-01-02 00:01"])
def test_a_stamp_that_fits_no_convention_is_refused(stamp):
    with pytest.raises(UnsupportedSessionStamp, match="fits no supported"):
        session_dates(new_york(stamp))


def test_one_series_cannot_mix_conventions():
    stamps = new_york("2024-01-02 00:00", "2024-01-05 17:00")
    with pytest.raises(UnsupportedSessionStamp, match="mixes"):
        session_dates(stamps)


def test_naive_stamps_are_refused():
    with pytest.raises(UnsupportedSessionStamp, match="timezone"):
        session_dates(pd.DatetimeIndex(["2024-01-02"]))


def test_empty_series_has_no_sessions():
    assert session_dates(utc()) == []


@pytest.mark.parametrize("stamp", ["2024-01-06 00:00", "2024-01-07 00:00"])
def test_a_weekend_session_date_is_refused(stamp):
    with pytest.raises(UnsupportedSessionStamp, match="no session falls on a"):
        session_dates(new_york(stamp))


@pytest.mark.parametrize("stamp", ["2024-01-07 18:00", "2024-07-07 18:00"])
def test_the_globex_open_at_18_00_is_not_a_supported_stamp(stamp):
    with pytest.raises(UnsupportedSessionStamp, match="fits no supported"):
        session_dates(new_york(stamp))


def test_an_equity_session_close_is_its_own_session_date():
    # 16:00 New York across the spring change: 21:00Z in winter, 20:00Z in summer.
    stamps = utc("2024-03-08 21:00", "2024-03-11 20:00")
    assert session_dates(stamps) == [date(2024, 3, 8), date(2024, 3, 11)]


def test_a_cme_session_close_week_is_keyed_monday_to_friday():
    # Close-stamped futures: D 17:00 New York, Monday to Friday, never a Sunday.
    stamps = new_york(*(f"2024-03-{day:02d} 17:00" for day in (11, 12, 13, 14, 15)))
    assert session_dates(stamps) == [date(2024, 3, day) for day in (11, 12, 13, 14, 15)]


def test_a_17_00_series_with_fridays_and_sundays_is_refused():
    with pytest.raises(UnsupportedSessionStamp, match="mixes stamp conventions"):
        session_dates(new_york("2024-01-05 17:00", "2024-01-07 17:00"))


def test_a_17_00_series_with_neither_friday_nor_sunday_is_ambiguous():
    with pytest.raises(UnsupportedSessionStamp, match="cannot tell a session close"):
        session_dates(new_york("2024-01-02 17:00", "2024-01-03 17:00"))


def test_a_weekend_session_close_is_refused():
    with pytest.raises(UnsupportedSessionStamp, match="no session falls on a Saturday"):
        session_dates(new_york("2024-01-06 16:00"))
