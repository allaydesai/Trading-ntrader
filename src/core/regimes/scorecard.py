"""Detector scorecard: how well each detector tracks the hindsight ground truth (phase 3).

Pure, no DB. Graded with the **lag-1** detector label (design.md D11): the label of the
previous reference session, the one a strategy could have acted on. The lag is taken in the
detector calendar's own sessions, then the two calendars meet by session date.

- **Agreement**: the share of days, where both labels exist, on which they are equal. Every
  trend detector against every ground-truth wave scale; ``volatility`` against the
  ground-truth volatility level (agreement only).
- **Lag at turns** (source spec: "median trading days between a ground-truth turning point
  and the detector's flip"): each ground-truth leg (a run of equal non-null labels) follows a
  turning point, the extreme on the day before it (the old leg's last day). The lag is the
  sessions from that turning point to the detector's flip into the leg's direction. A
  detector still showing the old direction at the turn that never flips inside the leg is a
  **missed flip**. One already showing the new direction flipped early, inside the previous
  leg (a negative lag), or held that direction through the whole previous leg: **held**, no
  flip at this turn, so neither a lag nor a miss. The first leg's turning point is the last
  unlabelled ground-truth day (labels start after the first confirmed extreme), graded like
  any other, but with no previous leg to have flipped in it is held when the detector already
  agrees. A turning point with no detector label (warm-up), or a leg starting on the first
  session, is not graded. The median is over the flips found.
- **Flips per year**: changes of the detector's label between consecutive labelled sessions,
  per 252 labelled sessions. The ground truth's own rate per scale is reported beside it.

This module is named in ``tests/unit/governance/test_regime_ground_truth_boundary.py``; the
ground-truth labels arrive as data, so it imports nothing from ``ground_truth``.
"""

from datetime import date
from typing import Any

import numpy as np

from src.core.regimes.definition import SCALES, TREND_DETECTORS, VOLATILITY
from src.core.robustness.bootstrap import TRADING_DAYS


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


def _flip_before(detector: list[Any], label: Any, turn: int, since: int) -> int | None:
    """The detector's latest flip into ``label`` on a day in ``[since, turn]``, if any."""
    for i in range(turn, max(since, 1) - 1, -1):
        if detector[i] == label and detector[i - 1] not in (label, None):
            return i
    return None


def turn_lags(detector: list[Any], truth: list[Any]) -> dict[str, Any]:
    """Lag at each graded ground-truth turning point, its median, and the misses."""
    lags: list[int] = []
    turns = missed = held = 0
    previous: tuple[int, int, Any] | None = None
    for start, end, label in _legs(truth):
        turn = start - 1  # the turning point: the extreme, the old leg's last day
        since = previous[0] if previous and previous[1] == turn else start
        previous = (start, end, label)
        if turn < 0 or detector[turn] is None:
            continue
        turns += 1
        if detector[turn] != label:  # still showing the old leg: wait for its flip
            flip = next((i for i in range(start, end + 1) if detector[i] == label), None)
        else:  # already showing the new leg: an early flip, or it never left (held)
            flip = _flip_before(detector, label, turn, since)
            if flip is None:
                held += 1
                continue
        if flip is None:
            missed += 1
        else:
            lags.append(flip - turn)
    return {
        "turns": turns,
        "detected": len(lags),
        "missed_flips": missed,
        "held": held,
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
