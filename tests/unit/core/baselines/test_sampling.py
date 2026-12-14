"""(holding period, entry notional) pairs are drawn jointly from the strategy's trades."""

import numpy as np
import pytest

from src.core.baselines.sampling import draw_pairs, quantities

pytestmark = pytest.mark.unit


def test_pairs_are_drawn_jointly_and_frequencies_converge():
    holding = np.array([1, 2, 2, 3, 5])
    notional = np.array([100.0, 200.0, 200.0, 300.0, 500.0])
    rng = np.random.default_rng(3)
    lengths, notionals = draw_pairs(holding, notional, iterations=4_000, n=5, rng=rng)
    assert lengths.shape == notionals.shape == (4_000, 5)
    assert (notionals == lengths * 100.0).all()  # each length kept its own notional
    values, counts = np.unique(lengths, return_counts=True)
    assert values.tolist() == [1, 2, 3, 5]
    freq = counts / counts.sum()
    assert freq == pytest.approx([0.2, 0.4, 0.2, 0.2], abs=0.01)


def test_quantity_is_floored_to_the_size_increment():
    qty = quantities(np.array([1_000.0, 999.0, 50.0]), np.array([10.0, 10.0, 7.0]), 1.0)
    assert qty.tolist() == [100.0, 99.0, 7.0]
    lots = quantities(np.array([1_000.0]), np.array([3.0]), 10.0)
    assert lots.tolist() == [330.0]


def test_quantity_is_zero_when_the_notional_buys_less_than_one_increment():
    assert quantities(np.array([5.0]), np.array([10.0]), 1.0).tolist() == [0.0]
