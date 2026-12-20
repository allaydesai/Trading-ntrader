"""Close-stamp rules shared by every bar importer (``src.services.bar_timestamps``)."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone

import pandas as pd
import pytest

from src.services.bar_timestamps import (
    CME_CLOSE,
    FX_CLOSE,
    US_EQUITY_CLOSE,
    UTC_DAY_CLOSE,
    at_session_close,
    bar_step,
    close_ns,
    close_stamp,
    close_stamps,
    datetime_ns,
)

NY = "America/New_York"


def _ny(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz=NY).tz_convert("UTC")


@pytest.mark.parametrize(
    ("spec", "label", "close"),
    [
        ("1-MINUTE-LAST", "2024-03-13 09:30", "2024-03-13 09:31"),
        ("5-MINUTE-LAST", "2024-03-13 09:30", "2024-03-13 09:35"),
        ("30-MINUTE-LAST", "2024-03-13 15:30", "2024-03-13 16:00"),
        ("1-HOUR-LAST", "2024-03-13 09:30", "2024-03-13 10:30"),
        ("15-SECOND-LAST", "2024-03-13 09:30", "2024-03-13 09:30:15"),
    ],
)
def test_an_intraday_bar_closes_one_step_after_its_open(spec, label, close):
    assert close_stamp(_ny(label).to_pydatetime(), spec, US_EQUITY_CLOSE) == _ny(close)


def test_an_intraday_close_across_the_spring_change_is_one_step_of_real_time():
    """01:00 EST + 1 hour is 03:00 EDT: the bar lasts an hour, not two."""
    opened = _ny("2024-03-10 01:00")
    closed = close_stamp(opened.to_pydatetime(), "1-HOUR-LAST", CME_CLOSE)
    assert closed - opened == pd.Timedelta(hours=1)
    assert pd.Timestamp(closed).tz_convert(NY).hour == 3


@pytest.mark.parametrize(
    ("rule", "label", "close"),
    [
        (US_EQUITY_CLOSE, "2024-03-15 00:00", "2024-03-15 16:00"),  # Friday, EDT
        (US_EQUITY_CLOSE, "2024-01-05 00:00", "2024-01-05 16:00"),  # Friday, EST
        (CME_CLOSE, "2024-03-11 00:00", "2024-03-11 17:00"),  # first Monday after DST
        (FX_CLOSE, "2024-03-10 17:00", "2024-03-11 17:00"),  # Monday's bar opens Sunday
    ],
)
def test_a_daily_bar_closes_at_its_session_close_on_the_new_york_wall_clock(rule, label, close):
    assert close_stamp(_ny(label).to_pydatetime(), "1-DAY-LAST", rule) == _ny(close)


def test_a_crypto_daily_bar_closes_at_the_last_microsecond_of_its_utc_day():
    """It keeps its own date: a date-only window ends at 23:59:59.999999 and holds it."""
    opened = datetime(2024, 3, 10, tzinfo=timezone.utc)
    assert close_stamp(opened, "1-DAY-LAST", UTC_DAY_CLOSE) == datetime(
        2024, 3, 10, 23, 59, 59, 999999, tzinfo=timezone.utc
    )


def test_a_new_york_aware_open_still_closes_one_step_of_real_time():
    """01:00 EDT on the fall-back day + 1 hour is 01:00 EST, not 02:00 EST."""
    opened = pd.Timestamp("2024-11-03 05:00", tz="UTC").tz_convert(NY).to_pydatetime()  # EDT
    closed = close_stamp(opened, "1-HOUR-LAST", CME_CLOSE)
    assert closed - opened == pd.Timedelta(hours=1)


def test_the_series_form_keeps_missing_stamps_missing():
    opens = pd.Series([_ny("2024-03-13 09:30"), pd.NaT], dtype="datetime64[ns, UTC]")
    closed = close_stamps(opens, "1-MINUTE-LAST", US_EQUITY_CLOSE)
    assert closed.iloc[0] == _ny("2024-03-13 09:31")
    assert pd.isna(closed.iloc[1])
    daily = close_stamps(opens, "1-DAY-LAST", US_EQUITY_CLOSE)
    assert pd.isna(daily.iloc[1])


def test_the_nanosecond_form_matches_the_datetime_form():
    opened = _ny("2024-03-13 00:00")
    assert close_ns(opened.value, "1-DAY-LAST", US_EQUITY_CLOSE) == _ny("2024-03-13 16:00").value
    assert close_ns(opened.value, "1-MINUTE", US_EQUITY_CLOSE) == opened.value + 60_000_000_000


def test_a_naive_open_is_read_as_utc():
    assert close_stamp(datetime(2024, 3, 13, 14, 30), "1-MINUTE", US_EQUITY_CLOSE) == datetime(
        2024, 3, 13, 14, 31, tzinfo=timezone.utc
    )


@pytest.mark.parametrize("spec", ["1-WEEK-LAST", "2-DAY-LAST", "1-MONTH-LAST", "100-TICK-LAST"])
def test_bars_no_importer_writes_have_no_rule(spec):
    with pytest.raises(ValueError, match="no close-stamp rule"):
        bar_step(spec)


def test_a_malformed_spec_is_refused():
    with pytest.raises(ValueError, match="not a bar specification"):
        bar_step("MINUTE")


def test_the_module_does_not_load_nautilus():
    """The import re-run classifier uses these rules before any parser runs."""
    code = "import sys, src.services.bar_timestamps; print('nautilus_trader' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


@pytest.mark.parametrize("rule", [US_EQUITY_CLOSE, CME_CLOSE, FX_CLOSE, UTC_DAY_CLOSE])
@pytest.mark.parametrize("spec", ["1-MINUTE-LAST", "1-HOUR-LAST", "1-DAY-LAST"])
def test_the_scalar_forms_match_the_vectorised_one_across_dst(rule, spec):
    """The per-row path (equity CSV parser, CSV loader) agrees with the chunked parsers'."""
    opens = pd.Series(
        pd.to_datetime(
            [
                "2024-03-08 05:00",  # 00:00 EST, the Friday before the spring change
                "2024-03-10 06:00",  # Sunday 01:00 EST -> 03:00 EDT for an hourly bar
                "2024-03-10 21:00",  # Sunday 17:00 EDT (an FX session open)
                "2024-11-03 05:30",  # 01:30 EDT, first occurrence of the repeated hour
                "2024-11-04 05:00",  # 00:00 EST, Monday after the fall change
            ],
            utc=True,
        )
    )
    vectorised = close_stamps(opens, spec, rule)
    for opened, expected in zip(opens, vectorised):
        assert close_stamp(opened.to_pydatetime(), spec, rule) == expected
        assert close_ns(opened.value, spec, rule) == expected.value


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2024, 1, 1, 23, 59, 59, 999999, tzinfo=timezone.utc),  # a crypto daily close
        datetime(2024, 1, 1, 23, 59, 59, 999999),  # naive: UTC
        pd.Timestamp("2024-01-01 18:59:59.999999", tz=NY),  # the same instant, New York
        datetime(1999, 12, 31, 12, 0, 0, 1, tzinfo=timezone.utc),
    ],
)
def test_datetime_ns_is_exact_where_float_seconds_are_not(moment):
    expected = pd.Timestamp(moment).tz_localize("UTC") if moment.tzinfo is None else moment
    assert datetime_ns(moment) == pd.Timestamp(expected).value


def test_float_seconds_miss_a_microsecond_close():
    """Why ``datetime_ns`` exists: ``timestamp() * 1e9`` lands below the stored close."""
    close = datetime(2024, 1, 1, 23, 59, 59, 999999, tzinfo=timezone.utc)
    assert int(close.timestamp() * 1e9) < datetime_ns(close) == 1704153599999999000


@pytest.mark.parametrize(
    ("rule", "stamp", "expected"),
    [
        (US_EQUITY_CLOSE, "2024-01-08 16:00", True),  # EST
        (US_EQUITY_CLOSE, "2024-07-08 16:00", True),  # EDT: the wall clock decides
        (US_EQUITY_CLOSE, "2024-01-08 18:59:59.999999", False),  # a CSV: end of UTC day
        (US_EQUITY_CLOSE, "2024-01-08 00:00", False),  # an open stamp from before
        (CME_CLOSE, "2024-01-08 17:00", True),
        (FX_CLOSE, "2024-01-08 17:00", True),
    ],
)
def test_a_daily_stamp_is_recognised_at_its_session_close(rule, stamp, expected):
    assert at_session_close(_ny(stamp).value, rule) is expected


def test_a_crypto_daily_close_is_the_last_microsecond_of_the_utc_day():
    close = pd.Timestamp("2024-01-08 23:59:59.999999", tz="UTC").value
    assert at_session_close(close, UTC_DAY_CLOSE)
    assert not at_session_close(close + 1, UTC_DAY_CLOSE)  # a stray nanosecond
    assert not at_session_close(pd.Timestamp("2024-01-09", tz="UTC").value, UTC_DAY_CLOSE)
