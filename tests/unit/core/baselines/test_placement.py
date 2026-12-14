"""Where random trades go: stars and bars for ``random_long``, greedy under the trend mask."""

from collections import Counter
from itertools import combinations

import numpy as np
import pytest
from scipy.stats import chisquare

from src.core.baselines.placement import random_long, random_long_trend

pytestmark = pytest.mark.unit


def _check_no_overlap(starts: np.ndarray, lengths: np.ndarray, usable: int) -> None:
    for row_s, row_l in zip(starts, lengths):
        placed = row_s >= 0
        s, held = row_s[placed], row_l[placed]
        order = np.argsort(s)
        s, held = s[order], held[order]
        assert (s >= 0).all() and (s + held < usable).all()
        assert (s[1:] > (s + held)[:-1]).all()  # next entry after the previous exit


def test_random_long_places_exactly_n_non_overlapping_trades_inside_the_window():
    rng = np.random.default_rng(0)
    lengths = rng.integers(0, 6, size=(500, 30))
    placement = random_long(lengths, usable=400, rng=rng)
    assert (placement.starts >= 0).all()
    assert (placement.shortfall == 0).all()
    _check_no_overlap(placement.starts, lengths, 400)


def test_random_long_columns_are_in_entry_order():
    rng = np.random.default_rng(1)
    lengths = rng.integers(0, 4, size=(50, 10))
    starts = random_long(lengths, usable=100, rng=rng).starts
    assert (np.diff(starts, axis=1) > 0).all()


def test_next_open_window_keeps_the_final_bar_free():
    # usable = bars - 1 under next_open: no trade's exit signal is the final bar.
    rng = np.random.default_rng(2)
    lengths = np.full((2_000, 3), 2)
    starts = random_long(lengths, usable=19, rng=rng).starts
    assert (starts + 2).max() == 18


def test_not_enough_room_is_a_shortfall_with_the_trades_that_fit():
    lengths = np.array([[4, 4, 4], [0, 0, 0]])
    placement = random_long(lengths, usable=11, rng=np.random.default_rng(0))
    assert placement.shortfall.tolist() == [1, 0]
    assert (placement.starts[0, :2] >= 0).all() and placement.starts[0, 2] == -1
    _check_no_overlap(placement.starts, lengths, 11)


def test_random_long_is_uniform_over_arrangements():
    # Blocks of 1 and 2 bars in 6 bars: G = 3 free bars, C(5, 2) = 10 arrangements.
    lengths = np.tile([0, 1], (20_000, 1))
    starts = random_long(lengths, usable=6, rng=np.random.default_rng(5)).starts
    counts = Counter(map(tuple, starts))
    expected = [(a, b) for a, b in combinations(range(6), 2) if b >= a + 1 and b + 1 < 6]
    assert set(counts) == set(expected) and len(expected) == 10
    assert chisquare([counts[k] for k in expected]).pvalue > 0.001


def test_trend_variant_never_enters_on_an_ineligible_bar():
    rng = np.random.default_rng(0)
    eligible = np.zeros(400, dtype=bool)
    eligible[50:150] = eligible[220:390] = True
    lengths = rng.integers(0, 5, size=(300, 20))
    placement = random_long_trend(lengths, eligible, usable=400, rng=rng)
    starts = placement.starts
    assert eligible[starts[starts >= 0]].all()
    _check_no_overlap(starts, lengths, 400)
    assert (placement.shortfall == 0).all()


def test_trend_variant_reports_a_shortfall_when_eligible_bars_cannot_hold_n():
    eligible = np.zeros(100, dtype=bool)
    eligible[10:15] = True
    lengths = np.full((10, 4), 3)
    placement = random_long_trend(lengths, eligible, usable=100, rng=np.random.default_rng(0))
    # Five eligible bars, each trade 4 bars long: two fit at most (10 and 14).
    assert (placement.shortfall >= 2).all()
    _check_no_overlap(placement.starts, lengths, 100)


def test_trend_variant_reaches_every_long_eligible_run():
    rng = np.random.default_rng(9)
    eligible = np.zeros(1_000, dtype=bool)
    runs = [(30, 55), (200, 230), (400, 600), (700, 720), (900, 990)]
    for a, b in runs:
        eligible[a:b] = True
    lengths = rng.integers(0, 4, size=(1_000, 15))
    starts = random_long_trend(lengths, eligible, usable=1_000, rng=rng).starts
    entered = starts[starts >= 0]
    for a, b in runs:
        assert ((entered >= a) & (entered < b)).any(), (a, b)


def test_trend_variant_keeps_each_trade_with_its_own_length():
    rng = np.random.default_rng(4)
    eligible = np.ones(300, dtype=bool)
    lengths = rng.integers(0, 9, size=(100, 12))
    placement = random_long_trend(lengths, eligible, usable=300, rng=rng)
    assert placement.starts.shape == lengths.shape
    _check_no_overlap(placement.starts, lengths, 300)


def test_random_long_draws_in_chunks_with_the_same_result(monkeypatch):
    import src.core.baselines.placement as placement

    lengths = np.random.default_rng(10).integers(0, 6, size=(50, 8))
    whole = random_long(lengths, usable=200, rng=np.random.default_rng(11))
    monkeypatch.setattr(placement, "_MAX_KEYS", 400)  # 2 rows per chunk
    chunked = random_long(lengths, usable=200, rng=np.random.default_rng(11))
    assert np.array_equal(whole.starts, chunked.starts)
    assert np.array_equal(whole.shortfall, chunked.shortfall)
