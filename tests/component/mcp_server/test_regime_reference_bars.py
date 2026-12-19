"""The regime calendar's session date from a daily bar's stamp (no DB; tasks.md 1b.1)."""

from datetime import date

import pandas as pd
import pytest

from src.mcp_server.analysis import regime_calendar

pytestmark = pytest.mark.component


def _stamped(hour_utc: int, days: tuple[str, str] = ("2024-01-02", "2024-01-03")) -> pd.DataFrame:
    times = pd.DatetimeIndex(list(days), tz="UTC") + pd.Timedelta(hours=hour_utc)
    return pd.DataFrame(
        {"open": [1.0, 2.0], "high": [1.0, 2.0], "low": [1.0, 2.0], "close": [1.0, 2.0],
         "volume": [0.0, 0.0]},
        index=times,
    )  # fmt: skip


def test_session_date_is_the_new_york_midnight_stamp(monkeypatch):
    monkeypatch.setattr(regime_calendar, "read_bars", lambda *a: _stamped(5))  # 00:00 EST
    frame = regime_calendar.load_reference_bars("firstrate-etf", "SPY")
    assert list(frame.index) == [date(2024, 1, 2), date(2024, 1, 3)]


def test_bars_stamped_at_the_session_open_key_the_next_day(monkeypatch):
    # 17:00 EST on Tuesday and Sunday: the Sunday stamp marks session opens.
    opens = _stamped(22, ("2024-01-02", "2024-01-07"))
    monkeypatch.setattr(regime_calendar, "read_bars", lambda *a: opens)
    frame = regime_calendar.load_reference_bars("firstrate-futures", "ES")
    assert list(frame.index) == [date(2024, 1, 3), date(2024, 1, 8)]
    assert list(frame["close"]) == [1.0, 2.0]


@pytest.mark.parametrize(
    ("catalog", "symbol", "hour_utc"),
    [("firstrate-etf", "SPY", 21), ("firstrate-futures", "ES", 22)],  # 16:00 / 17:00 EST
)
def test_close_stamped_bars_key_their_own_session_date(monkeypatch, catalog, symbol, hour_utc):
    # Thursday and Friday closes, as the importers stamp daily bars.
    closes = _stamped(hour_utc, ("2024-01-04", "2024-01-05"))
    monkeypatch.setattr(regime_calendar, "read_bars", lambda *a: closes)
    frame = regime_calendar.load_reference_bars(catalog, symbol)
    assert list(frame.index) == [date(2024, 1, 4), date(2024, 1, 5)]


def test_bars_stamped_at_no_supported_hour_are_refused(monkeypatch):
    monkeypatch.setattr(regime_calendar, "read_bars", lambda *a: _stamped(15))  # 10:00 EST
    with pytest.raises(regime_calendar.ToolFailure) as caught:
        regime_calendar.load_reference_bars("firstrate-futures", "ES")
    assert caught.value.code == "unsupported_session_stamp"
    assert "2024-01-02T10:00:00-05:00" in caught.value.message
