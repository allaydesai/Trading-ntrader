"""Detector regime labels: past data only (design.md section 4).

Version 1 is ``sma200``; version 2 (phase 3) adds ``sma50``, ``channel100``, ``swing5`` and
``volatility``. The label for session *t* uses bars up to and including the close of *t*,
so a strategy could have acted on it after that close (attribution reads it with lag 1).
The first ``warmup_sessions`` sessions carry no label for any detector, so every detector
in a panel shares its days.
"""

from typing import Any

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from src.core.regimes.definition import DetectorDefinition, VolatilityRule
from src.core.regimes.rolling import window_mean


def sma_direction(close: np.ndarray, window: int) -> list[str | None]:
    """``up`` when the close is above its trailing SMA, ``down`` otherwise."""
    sma = window_mean(close, window)
    return [
        None if not np.isfinite(avg) else ("up" if c > avg else "down")
        for c, avg in zip(close, sma)
    ]


def channel_direction(
    high: np.ndarray, low: np.ndarray, close: np.ndarray, window: int
) -> list[str | None]:
    """``up`` when the close is at or above the midpoint of the trailing ``window``-session
    high-low range (up to and including *t*), ``down`` below it."""
    out: list[str | None] = [None] * len(close)
    if len(close) < window:
        return out
    top = sliding_window_view(high, window).max(axis=1)
    bottom = sliding_window_view(low, window).min(axis=1)
    for i, (hi, lo) in enumerate(zip(top, bottom), start=window - 1):
        out[i] = "up" if close[i] >= (hi + lo) / 2 else "down"
    return out


def _swings(values: np.ndarray, bars: int, sign: int) -> dict[int, float]:
    """Swings keyed by the bar that confirms them (``bars`` later): a bar strictly beyond
    the ``bars`` before it and at least as extreme as the ``bars`` after it (``sign`` +1
    for highs, -1 for lows), so a flat top or bottom counts once, at its first bar."""
    v = sign * values
    found: dict[int, float] = {}
    for j in range(bars, len(v) - bars):
        if v[j] > v[j - bars : j].max() and v[j] >= v[j + 1 : j + bars + 1].max():
            found[j + bars] = float(values[j])
    return found


def swing_direction(high: np.ndarray, low: np.ndarray, bars: int) -> list[str | None]:
    """Swing structure: ``up`` when the latest confirmed swing high and swing low are both
    above the previous ones, ``down`` when both are below. Anything else (a higher high with
    a lower low, the reverse, or a tie) keeps the previous state (design.md Q10). ``None``
    until the first decision. A swing at *j* is confirmed at *j* + ``bars``, so the label
    at *t* sees swings up to *t* - ``bars`` only."""
    highs, lows = _swings(high, bars, 1), _swings(low, bars, -1)
    seen_highs: list[float] = []
    seen_lows: list[float] = []
    state: str | None = None
    out: list[str | None] = []
    for t in range(len(high)):
        if t in highs:
            seen_highs.append(highs[t])
        if t in lows:
            seen_lows.append(lows[t])
        if (t in highs or t in lows) and len(seen_highs) > 1 and len(seen_lows) > 1:
            rising = seen_highs[-1] > seen_highs[-2], seen_lows[-1] > seen_lows[-2]
            falling = seen_highs[-1] < seen_highs[-2], seen_lows[-1] < seen_lows[-2]
            state = "up" if all(rising) else "down" if all(falling) else state
        out.append(state)
    return out


def trailing_volatility_level(
    close: np.ndarray, window: int, lookback: int, annualisation: int
) -> list[str | None]:
    """``high`` when the realised volatility of the last ``window`` close-to-close returns
    (sd, ddof 1, annualised) is above the median of that volatility over the trailing
    ``lookback`` sessions including *t*, ``low`` otherwise. Data up to *t* only."""
    n = len(close)
    vol = np.full(n, np.nan)
    returns = np.diff(close) / close[:-1]
    if len(returns) >= window:
        sd = sliding_window_view(returns, window).std(axis=1, ddof=1)
        vol[window:] = sd * np.sqrt(annualisation)
    out: list[str | None] = [None] * n
    first = window + lookback - 1  # the first session with ``lookback`` volatilities
    if n > first:
        medians = np.median(sliding_window_view(vol[window:], lookback), axis=1)
        for t, median in enumerate(medians, start=first):
            out[t] = "high" if vol[t] > median else "low"
    return out


def _volatility(close: np.ndarray, rule: VolatilityRule) -> list[str | None]:
    return trailing_volatility_level(close, rule.window, rule.lookback, rule.annualisation)


def label_detectors(frame: pd.DataFrame, definition: DetectorDefinition) -> list[dict[str, Any]]:
    """One detector payload per row of ``frame``, in order, holding exactly the
    definition's detectors (``sma200`` only for version 1)."""
    close = frame["close"].to_numpy(float)
    high, low = frame["high"].to_numpy(float), frame["low"].to_numpy(float)
    d = definition
    panel: dict[str, list[str | None]] = {"sma200": sma_direction(close, d.sma200.window)}
    if d.sma50 is not None:
        panel["sma50"] = sma_direction(close, d.sma50.window)
    if d.channel100 is not None:
        panel["channel100"] = channel_direction(high, low, close, d.channel100.window)
    if d.swing5 is not None:
        panel["swing5"] = swing_direction(high, low, d.swing5.bars)
    if d.volatility is not None:
        panel["volatility"] = _volatility(close, d.volatility)
    warmup = d.warmup_sessions
    return [
        {key: None if i < warmup else values[i] for key, values in panel.items()}
        for i in range(len(close))
    ]
