"""The baseline stays fast enough to run on every backtest: 20 years, 500 trades, N=1000."""

import time

import pytest

from src.core.baselines.costs import CostSpec
from src.core.baselines.random_entry import simulate_baseline

from .conftest import make_bars, make_trades

pytestmark = [pytest.mark.unit, pytest.mark.slow]

BUDGET_S = 5.0


def test_both_variants_at_1000_iterations_finish_inside_the_budget():
    bars = make_bars(5_000, drift=0.0004)
    trades = make_trades(bars, 500, hold=(1, 6))
    started = time.perf_counter()
    result = simulate_baseline(
        bars, trades, CostSpec(), starting_balance=1_000_000, iterations=1_000, seed=0
    )
    elapsed = time.perf_counter() - started
    assert result["parts"][0]["status"] == "ok"
    assert elapsed < BUDGET_S, f"{elapsed:.2f}s"
