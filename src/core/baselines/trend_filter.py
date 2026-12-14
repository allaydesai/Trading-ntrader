"""``random_long_trend_up`` eligibility: the daily trend is up at the decision bar (design D7).

Daily closes are the last bar of each UTC day; the SMA is their 200-day rolling mean. A
decision bar is eligible when the latest *completed* daily close is above its SMA: for daily
bars that is the bar itself (a daily strategy decides at its own close), for intraday bars the
previous day's close, so nothing is seen before it happens. The filter sees only the loaded
bars, so until 200 daily closes are complete no bar is eligible, as the strategy itself sees.
"""

import numpy as np

from src.core.baselines.inputs import BarSeries

SMA_DAYS = 200


def daily_sma(day_closes: np.ndarray, period: int = SMA_DAYS) -> np.ndarray:
    """Rolling mean of ``period`` closes, NaN until ``period`` closes exist."""
    closes = np.asarray(day_closes, dtype=float)
    sma = np.full(len(closes), np.nan)
    if len(closes) >= period:
        sums = np.cumsum(np.concatenate(([0.0], closes)))
        sma[period - 1 :] = (sums[period:] - sums[:-period]) / period
    return sma


def trend_up_eligible(bars: BarSeries, period: int = SMA_DAYS) -> np.ndarray:
    """Per bar: is the latest completed daily close above its ``period``-day SMA?"""
    day_closes = bars.close[bars.day_end_idx]
    sma = daily_sma(day_closes, period)
    with np.errstate(invalid="ignore"):
        above = day_closes > sma  # NaN compares False: no SMA yet, not eligible
    reference = bars.bar_day if bars.is_daily else bars.bar_day - 1
    return np.where(reference >= 0, above[np.maximum(reference, 0)], False)
