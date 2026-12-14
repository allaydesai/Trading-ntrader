"""Which price a side's fills took: the signal bar's close or the next bar's open."""

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.conventions import infer_side
from src.core.baselines.inputs import BarSeries

pytestmark = pytest.mark.unit

TICK = 0.01


def _bars() -> BarSeries:
    ts = np.array(
        [pd.Timestamp("2024-01-01", tz="UTC").value + i * 86_400 * 10**9 for i in range(6)]
    )
    opens = np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0])
    closes = opens + 0.5
    return BarSeries.from_arrays(ts, opens, closes)


def test_fills_at_their_bar_close_are_the_close_convention_at_that_bar():
    bars = _bars()
    side = infer_side(np.array([10.5, 12.5, 13.5]), np.array([0, 2, 3]), bars, TICK)
    assert side.convention == "close"
    assert side.signal_bars.tolist() == [0, 2, 3]
    assert not side.flagged


def test_fills_at_their_bar_open_are_next_open_signalled_one_bar_earlier():
    bars = _bars()
    side = infer_side(np.array([11.0, 13.0, 15.0]), np.array([1, 3, 5]), bars, TICK)
    assert side.convention == "next_open"
    assert side.signal_bars.tolist() == [0, 2, 4]


def test_a_close_fill_stamped_on_the_next_bar_maps_back_to_its_signal_bar():
    # Gap-aware venue: an untagged market order fills at T's close, stamped T+1.
    bars = _bars()
    side = infer_side(np.array([10.5, 12.5]), np.array([1, 3]), bars, TICK)
    assert side.convention == "close"
    assert side.signal_bars.tolist() == [0, 2]


def test_majority_wins_when_fills_mix():
    bars = _bars()
    side = infer_side(np.array([11.0, 13.0, 13.5]), np.array([1, 3, 3]), bars, TICK)
    assert side.convention == "next_open"
    assert side.signal_bars.tolist() == [0, 2, 3]


def test_a_tie_falls_back_to_close_and_is_flagged():
    bars = _bars()
    side = infer_side(np.array([11.0, 13.5]), np.array([1, 3]), bars, TICK)
    assert side.convention == "close"
    assert side.flagged


def test_no_match_falls_back_to_close_and_is_flagged():
    bars = _bars()
    side = infer_side(np.array([99.0]), np.array([2]), bars, TICK)
    assert side.convention == "close"
    assert side.flagged
    assert side.signal_bars.tolist() == [2]


def test_half_tick_tolerance():
    bars = _bars()
    inside = infer_side(np.array([12.5 + 0.004]), np.array([2]), bars, TICK)
    outside = infer_side(np.array([12.5 + 0.006]), np.array([2]), bars, TICK)
    assert inside.matched == 1 and not inside.flagged
    assert outside.matched == 0 and outside.flagged


def test_a_slipped_fill_still_maps_to_its_nearest_signal_bar():
    bars = _bars()
    side = infer_side(np.array([10.5, 12.5, 13.51]), np.array([1, 3, 4]), bars, TICK)
    assert side.convention == "close"
    assert side.signal_bars.tolist() == [0, 2, 3]
