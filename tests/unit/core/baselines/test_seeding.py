"""The baseline is seeded per (part, variant) and never touches Python's ``random``."""

import random

import pytest

from src.core.baselines.costs import CostSpec
from src.core.baselines.random_entry import simulate_baseline

from .conftest import make_bars, make_trades

pytestmark = pytest.mark.unit


def _run(bars, trades, seed, **kw):
    return simulate_baseline(
        bars, trades, CostSpec(), starting_balance=100_000, iterations=100, seed=seed, **kw
    )


def test_same_seed_same_result_for_both_variants():
    bars = make_bars(400)
    trades = make_trades(bars, 15)
    assert _run(bars, trades, 42) == _run(bars, trades, 42)


def test_different_seed_different_distributions():
    bars = make_bars(400)
    trades = make_trades(bars, 15)
    a = _run(bars, trades, 42)["parts"][0]["variants"]
    b = _run(bars, trades, 43)["parts"][0]["variants"]
    for name in a:
        assert a[name]["metrics"] != b[name]["metrics"]


def test_out_of_sample_trades_do_not_change_the_in_sample_draw():
    bars = make_bars(800)
    early = make_trades(bars.slice(0, 400), 12)
    late = make_trades(bars, 30, seed=9)
    late = [t for t in late if t.entry_bar >= 420]
    holdout = int(bars.ts_ns[400])
    with_oos = _run(bars, early + late, 7, holdout_start_ns=holdout)["parts"][0]
    without = _run(bars, early, 7, holdout_start_ns=holdout)["parts"][0]
    assert with_oos == without


def test_python_random_state_is_untouched():
    bars = make_bars(300)
    trades = make_trades(bars, 10)
    random.seed(1234)
    before = random.getstate()
    _run(bars, trades, 1)
    assert random.getstate() == before
