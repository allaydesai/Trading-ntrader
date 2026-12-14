"""``random_long_trend_up`` eligibility: the latest completed daily close above its 200-SMA."""

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.inputs import BarSeries
from src.core.baselines.trend_filter import daily_sma, trend_up_eligible

pytestmark = pytest.mark.unit

DAY = 86_400 * 10**9
T0 = pd.Timestamp("2020-01-01", tz="UTC").value


def _daily(closes: np.ndarray) -> BarSeries:
    ts = T0 + np.arange(len(closes)) * DAY
    return BarSeries.from_arrays(ts, closes, closes)


def test_sma_is_the_rolling_mean_of_day_end_closes():
    closes = np.arange(1.0, 301.0)
    sma = daily_sma(closes, 200)
    assert np.isnan(sma[:199]).all()
    assert sma[199] == pytest.approx(closes[:200].mean())
    assert sma[299] == pytest.approx(closes[100:300].mean())


def test_daily_bars_decide_on_their_own_close_and_need_200_closes():
    bars = _daily(np.arange(1.0, 301.0))  # rising: close always above its SMA
    eligible = trend_up_eligible(bars)
    assert not eligible[:199].any()  # fewer than 200 closes: no SMA yet
    assert eligible[199:].all()


def test_below_the_sma_is_ineligible():
    closes = np.concatenate([np.full(250, 100.0), np.full(50, 50.0)])
    eligible = trend_up_eligible(_daily(closes))
    assert not eligible[250:].any()
    assert not eligible[199:250].any()  # flat: close equals the SMA, not above it


def test_intraday_bars_use_the_previous_completed_day():
    # 260 days, two bars a day; the day-end close rises, then day 255 drops below the SMA.
    day_closes = np.arange(1.0, 261.0)
    day_closes[255] = 1.0
    ts, opens, closes = [], [], []
    for d, c in enumerate(day_closes):
        ts += [T0 + d * DAY + 14 * 3600 * 10**9, T0 + d * DAY + 20 * 3600 * 10**9]
        closes += [500.0, c]  # the first bar's close is never a day-end close
        opens += [c, c]
    bars = BarSeries.from_arrays(np.array(ts), np.array(opens), np.array(closes))
    eligible = trend_up_eligible(bars)
    by_day = eligible.reshape(-1, 2)
    assert not by_day[:200].any()  # day 199 completes the first SMA; day 200 uses it
    assert by_day[200:255].all()
    assert by_day[255].all()  # day 255's own drop is not seen until it completes
    assert not by_day[256].any()  # day 256 sees day 255 below its SMA
