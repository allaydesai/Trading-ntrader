"""Baseline inputs: the bar series, the strategy's trades and which of them are sampled."""

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.inputs import BarSeries, StrategyTrade, select_closed_longs

pytestmark = pytest.mark.unit


def _ts(*stamps: str) -> np.ndarray:
    return np.array([pd.Timestamp(s, tz="UTC").value for s in stamps], dtype=np.int64)


def test_day_end_index_is_the_last_bar_of_each_utc_day():
    ts = _ts(
        "2024-01-02 14:30",
        "2024-01-02 20:59",
        "2024-01-03 14:30",
        "2024-01-03 15:00",
        "2024-01-03 20:59",
        "2024-01-04 14:30",
    )
    bars = BarSeries.from_arrays(ts, np.arange(6.0), np.arange(6.0) + 0.5)
    assert bars.day_end_idx.tolist() == [1, 4, 5]
    assert bars.bar_day.tolist() == [0, 0, 1, 1, 1, 2]
    assert not bars.is_daily


def test_one_bar_per_day_is_daily():
    ts = _ts("2024-01-02", "2024-01-03", "2024-01-04")
    bars = BarSeries.from_arrays(ts, np.ones(3), np.ones(3))
    assert bars.is_daily
    assert bars.day_end_idx.tolist() == [0, 1, 2]


def test_bar_series_rejects_unsorted_or_mismatched_arrays():
    with pytest.raises(ValueError):
        BarSeries.from_arrays(_ts("2024-01-03", "2024-01-02"), np.ones(2), np.ones(2))
    with pytest.raises(ValueError):
        BarSeries.from_arrays(_ts("2024-01-02", "2024-01-03"), np.ones(3), np.ones(2))


def test_slice_rebases_indices():
    ts = _ts("2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05")
    bars = BarSeries.from_arrays(ts, np.arange(4.0), np.arange(4.0) + 10)
    part = bars.slice(1, 3)
    assert part.close.tolist() == [11.0, 12.0]
    assert part.day_end_idx.tolist() == [0, 1]
    assert len(part) == 2


def test_trade_rejects_an_exit_before_its_entry():
    with pytest.raises(ValueError, match="exit"):
        StrategyTrade(entry_bar=5, exit_bar=4, qty=10, entry_price=1.0, exit_price=1.0)


def test_trade_holding_bars():
    trade = StrategyTrade(entry_bar=3, exit_bar=7, qty=10, entry_price=2.0, exit_price=3.0)
    assert trade.holding_bars == 4
    assert trade.entry_notional == 20.0
    assert trade.is_closed


def test_only_closed_long_trades_are_kept_and_the_rest_counted():
    long_closed = StrategyTrade(entry_bar=1, exit_bar=2, qty=1, entry_price=1.0, exit_price=1.0)
    short = StrategyTrade(
        entry_bar=3, exit_bar=4, qty=1, entry_price=1.0, exit_price=1.0, side="SHORT"
    )
    still_open = StrategyTrade(entry_bar=5, exit_bar=None, qty=1, entry_price=1.0)
    selection = select_closed_longs([long_closed, short, still_open])
    assert selection.kept == [long_closed]
    assert selection.excluded_short == 1
    assert selection.excluded_open == 1
