"""Detector scorecard: how well each detector tracks the hindsight ground truth (phase 3).

Pure, no DB. Graded with the **lag-1** detector label (design.md D11): the label of the
previous reference session, the one a strategy could have acted on. The lag is taken in the
detector calendar's own sessions, then the two calendars meet by session date.

- **Agreement**: the share of days, where both labels exist, on which they are equal. Every
  trend detector against every ground-truth wave scale; ``volatility`` against the
  ground-truth volatility level (agreement only).
- **Lag at turns**: each ground-truth leg (a run of equal non-null labels) starts at a turn.
  Its lag is the number of sessions from the leg's first day to the first day the detector
  shows the leg's direction (0 when it already does). A leg that ends before the detector
  ever shows its direction is a **missed flip**. Legs whose first day has no detector label
  (warm-up) are not graded. The median is over the detected legs.
- **Flips per year**: changes of the detector's label between consecutive labelled sessions,
  per 252 labelled sessions. The ground truth's own rate per scale is reported beside it.

This module is named in ``tests/unit/governance/test_regime_ground_truth_boundary.py``; the
ground-truth labels arrive as data, so it imports nothing from ``ground_truth``.
"""

from datetime import date
from typing import Any

import numpy as np

from src.core.regimes.definition import SCALES, TREND_DETECTORS

TRADING_DAYS = 252
VOLATILITY = "volatility"


def lagged(values: list[Any], lag: int) -> list[Any]:
    """``values`` shifted ``lag`` sessions later: day *i* takes the value of day *i - lag*."""
    if lag <= 0:
        return list(values)
    return ([None] * lag + list(values))[: len(values)]


def agreement(detector: list[Any], truth: list[Any]) -> dict[str, Any]:
    """Share of days with both labels on which they are equal."""
    pairs = [(a, b) for a, b in zip(detector, truth) if a is not None and b is not None]
    share = sum(a == b for a, b in pairs) / len(pairs) if pairs else None
    return {"days": len(pairs), "agreement": share}


def _legs(truth: list[Any]) -> list[tuple[int, int, Any]]:
    """``(start, end, label)`` of each run of equal non-null labels, ``end`` inclusive."""
    legs: list[tuple[int, int, Any]] = []
    for i, value in enumerate(truth):
        if value is None:
            continue
        if legs and legs[-1][2] == value and legs[-1][1] == i - 1:
            legs[-1] = (legs[-1][0], i, value)
        else:
            legs.append((i, i, value))
    return legs


def turn_lags(detector: list[Any], truth: list[Any]) -> dict[str, Any]:
    """Lag at each graded ground-truth turn, its median, and the missed flips."""
    lags: list[int] = []
    turns = missed = 0
    for start, end, label in _legs(truth):
        if detector[start] is None:
            continue
        turns += 1
        hit = next((i for i in range(start, end + 1) if detector[i] == label), None)
        if hit is None:
            missed += 1
        else:
            lags.append(hit - start)
    return {
        "turns": turns,
        "detected": len(lags),
        "missed_flips": missed,
        "median_lag": float(np.median(lags)) if lags else None,
    }


def flips_per_year(values: list[Any]) -> dict[str, Any]:
    """Label changes between consecutive labelled sessions, per 252 of them."""
    labelled = [v for v in values if v is not None]
    flips = sum(1 for a, b in zip(labelled, labelled[1:]) if a != b)
    rate = flips / len(labelled) * TRADING_DAYS if labelled else None
    return {"flips": flips, "sessions": len(labelled), "flips_per_year": rate}


def _column(rows: list[dict[str, Any]], key: str) -> list[Any]:
    return [row.get(key) for row in rows]


def scorecard(
    truth_sessions: list[date],
    truth: list[dict[str, Any]],
    detector_sessions: list[date],
    detector: list[dict[str, Any]],
    *,
    lag: int = 1,
) -> dict[str, Any]:
    """Grade every detector in the panel against the ground truth (see the module doc)."""
    keys = [k for k in (*TREND_DETECTORS, VOLATILITY) if detector and k in detector[0]]
    shifted = {
        key: dict(zip(detector_sessions, lagged(_column(detector, key), lag))) for key in keys
    }
    truth_by_day = dict(zip(truth_sessions, truth))
    days = sorted(set(truth_by_day) & set(detector_sessions))
    truth_rows = [truth_by_day[day] for day in days]
    series = {key: [shifted[key][day] for day in days] for key in keys}
    trend: dict[str, Any] = {}
    for key in (k for k in keys if k != VOLATILITY):
        scales = {}
        for scale in SCALES:
            leg = _column(truth_rows, f"leg_{scale}")
            scales[scale] = agreement(series[key], leg) | turn_lags(series[key], leg)
        trend[key] = flips_per_year(series[key]) | {"scales": scales}
    volatility = (
        agreement(series[VOLATILITY], _column(truth_rows, VOLATILITY))
        if VOLATILITY in series
        else None
    )
    return {
        "lag_days": lag,
        "sessions": len(days),
        "trend": trend,
        "volatility": volatility,
        "ground_truth_flips_per_year": {
            scale: flips_per_year(_column(truth_rows, f"leg_{scale}"))["flips_per_year"]
            for scale in SCALES
        },
    }
