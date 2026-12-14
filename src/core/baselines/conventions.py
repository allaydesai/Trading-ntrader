"""Which price a side's fills took, inferred from the strategy's own fills (design D3).

A fill is stamped on its *fill bar* ``b`` (the bar whose timestamp it carries). It can be:

- at ``close[b]``: a market order matched on its signal bar (default venue), signal ``b``;
- at ``open[b]``: a market-on-open exit on a gap-aware venue, signalled on ``b - 1``;
- at ``close[b - 1]``: an untagged market order on a gap-aware venue, filled at the signal
  bar's close but stamped on the next bar, signal ``b - 1``.

Fills within half a tick of a candidate vote for its convention (``close`` or ``next_open``)
and the majority wins. A tie, or no match at all, falls back to ``close`` and is flagged.
Every fill, matched or not (a slipped fill sits a tick away), maps to the signal bar of the
nearest candidate allowed by the chosen convention.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from src.core.baselines.inputs import BarSeries

CLOSE = "close"
NEXT_OPEN = "next_open"


@dataclass(frozen=True)
class SideConvention:
    """One side's convention, the signal bar of each fill, and whether it was a guess."""

    convention: str
    signal_bars: np.ndarray
    flagged: bool
    matched: int


def infer_side(
    prices: np.ndarray, fill_bars: np.ndarray, bars: BarSeries, tick: float
) -> SideConvention:
    """Infer one side's convention from its fills (prices and the bars they are stamped on)."""
    prices = np.asarray(prices, dtype=float)
    b = np.asarray(fill_bars, dtype=np.int64)
    prev = np.maximum(b - 1, 0)
    has_prev = b > 0
    d_close = np.abs(prices - bars.close[b])
    d_open = np.where(has_prev, np.abs(prices - bars.open[b]), np.inf)
    d_prev = np.where(has_prev, np.abs(prices - bars.close[prev]), np.inf)
    half = tick / 2 + 1e-9
    votes_close = int(((d_close <= half) | (d_prev <= half)).sum())
    votes_open = int((d_open <= half).sum())
    matched = int(((d_close <= half) | (d_prev <= half) | (d_open <= half)).sum())

    if votes_open > votes_close:
        convention, flagged = NEXT_OPEN, False
        signal = np.where(d_open < d_close, prev, b)
    else:
        convention, flagged = CLOSE, votes_open == votes_close
        signal = np.where(d_prev < d_close, prev, b)
    return SideConvention(convention, signal.astype(np.int64), flagged, matched)
