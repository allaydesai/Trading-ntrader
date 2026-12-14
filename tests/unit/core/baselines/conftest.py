"""Shared synthetic runs for the baseline tests."""

import numpy as np
import pandas as pd

from src.core.baselines.inputs import BarSeries, StrategyTrade

DAY = 86_400 * 10**9
T0 = pd.Timestamp("2010-01-04", tz="UTC").value


def make_bars(n: int, seed: int = 0, drift: float = 0.0003) -> BarSeries:
    rng = np.random.default_rng(seed)
    closes = np.round(100 * np.exp(np.cumsum(rng.normal(drift, 0.01, n))), 2)
    opens = np.round(closes * (1 + rng.normal(0, 0.002, n)), 2)
    return BarSeries.from_arrays(T0 + np.arange(n) * DAY, opens, closes)


def make_trades(
    bars: BarSeries, n: int, seed: int = 1, hold: tuple[int, int] = (1, 6), qty: float = 100
) -> list[StrategyTrade]:
    """``n`` non-overlapping long trades at random places, priced at the signal closes."""
    rng = np.random.default_rng(seed)
    lengths = rng.integers(hold[0], hold[1], n)
    free = len(bars) - int((lengths + 1).sum())
    gaps = np.sort(rng.choice(free + n, n, replace=False)) - np.arange(n)
    starts = gaps + np.cumsum(lengths + 1) - (lengths + 1)
    trades = []
    for s, length in zip(starts.tolist(), lengths.tolist()):
        entry, exit_ = bars.close[s], bars.close[s + length]
        trades.append(
            StrategyTrade(
                entry_bar=s,
                exit_bar=s + length,
                qty=qty,
                entry_price=float(entry),
                exit_price=float(exit_),
                realized_pnl=float(qty * (exit_ - entry)) - 2.0,
            )
        )
    return trades
