"""Buy-and-hold on the same bars and cost formula, sized at the median entry notional."""

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.buy_and_hold import buy_and_hold
from src.core.baselines.costs import CostSpec, commission
from src.core.baselines.inputs import BarSeries

pytestmark = pytest.mark.unit


def test_buys_the_first_close_and_sells_the_last_with_the_same_costs():
    ts = pd.Timestamp("2020-01-01", tz="UTC").value + np.arange(5) * 86_400 * 10**9
    closes = np.array([50.0, 52.0, 49.0, 55.0, 60.0])
    bars = BarSeries.from_arrays(ts, closes - 1, closes)
    spec = CostSpec(slippage_per_share=0.01, slippage_prob=0.5)
    metrics = buy_and_hold(bars, np.array([1_000.0, 10_010.0, 50_000.0]), spec, 100_000.0)
    qty = 200.0  # median notional 10,010 at 50.00, floored to whole shares
    costs = commission(np.array([qty, qty]), np.array([50.0, 60.0]), spec).sum()
    pnl = qty * 10 - costs
    assert metrics["total_return"] == pytest.approx(pnl / 100_000)
    assert metrics["avg_trade"] == pytest.approx(pnl)
    assert metrics["win_rate"] == 1.0
    assert metrics["profit_factor"] == np.inf
    assert metrics["exposure"] == 1.0
    assert metrics["max_drawdown"] < 0
