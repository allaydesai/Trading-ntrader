"""Detector labels: the version 2 panel, the shared 272-session warm-up and no lookahead
(tasks.md 1.4, 3.1)."""

import numpy as np
import pandas as pd
import pytest

from src.core.regimes.definition import DetectorDefinition, build_definition
from src.core.regimes.detectors import (
    channel_direction,
    label_detectors,
    swing_direction,
    trailing_volatility_level,
)

DEFAULT = DetectorDefinition()
PANEL = ("sma200", "sma50", "channel100", "swing5", "volatility")
#: Detector version 1 (``sma200`` only), reached by switching the phase 3 rules off.
V1 = build_definition(
    "detector", {"sma50": None, "channel100": None, "swing5": None, "volatility": None}
)


def random_walk(n: int, seed: int = 3, sd: float = 0.012) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, sd, n)))
    index = pd.bdate_range("2000-01-03", periods=n).date
    return pd.DataFrame({"high": close * 1.004, "low": close * 0.996, "close": close}, index)


def test_default_panel_is_the_five_version_2_detectors():
    labels = label_detectors(random_walk(400), DEFAULT)
    assert all(tuple(row) == PANEL for row in labels)


def test_version_1_definition_labels_sma200_only():
    labels = label_detectors(random_walk(400), V1)
    assert all(tuple(row) == ("sma200",) for row in labels)
    assert [r["sma200"] for r in labels] == [r["sma200"] for r in label_detectors(
        random_walk(400), DEFAULT)]  # fmt: skip


def test_sma200_is_up_when_close_above_its_trailing_average():
    frame = random_walk(700)
    labels = label_detectors(frame, DEFAULT)
    close = frame["close"].to_numpy()
    for t in (272, 300, 450, 699):
        sma = close[t - 199 : t + 1].mean()
        assert labels[t]["sma200"] == ("up" if close[t] > sma else "down")
    assert {row["sma200"] for row in labels[272:]} == {"up", "down"}


def test_sma50_is_up_when_close_above_its_trailing_50_session_average():
    frame = random_walk(700)
    labels = label_detectors(frame, DEFAULT)
    close = frame["close"].to_numpy()
    for t in range(272, 700, 37):
        sma = close[t - 49 : t + 1].mean()
        assert labels[t]["sma50"] == ("up" if close[t] > sma else "down")
    assert {row["sma50"] for row in labels[272:]} == {"up", "down"}
    # A different window: sma50 and sma200 disagree on some days.
    assert any(r["sma50"] != r["sma200"] for r in labels[272:])


def test_channel100_is_up_at_or_above_the_midpoint_of_the_trailing_range():
    frame = random_walk(700)
    labels = label_detectors(frame, DEFAULT)
    high, low, close = (frame[c].to_numpy() for c in ("high", "low", "close"))
    for t in range(272, 700, 29):
        mid = (high[t - 99 : t + 1].max() + low[t - 99 : t + 1].min()) / 2
        assert labels[t]["channel100"] == ("up" if close[t] >= mid else "down")
    assert {row["channel100"] for row in labels[272:]} == {"up", "down"}


def test_channel_midpoint_itself_counts_as_up():
    high = np.array([10.0, 12.0, 11.0])
    low = np.array([8.0, 9.0, 9.0])
    close = np.array([9.0, 11.0, 10.0])  # day 2: range 8-12, midpoint 10 = close
    assert channel_direction(high, low, close, 3) == [None, None, "up"]
    close[2] = 9.99
    assert channel_direction(high, low, close, 3) == [None, None, "down"]


def _zigzag(pivots: list[float], spacing: int = 10) -> tuple[np.ndarray, np.ndarray]:
    """Highs and lows of a path through ``pivots`` every ``spacing`` bars, ±0.5."""
    knots = np.arange(len(pivots)) * spacing
    path = np.interp(np.arange(knots[-1] + 1), knots, pivots)
    return path + 0.5, path - 0.5


#: Pivot k sits at bar 10k, so its swing is confirmed at bar 10k + 5.
#: Lows 100, 102, 104, 101, 103 at k = 1, 3, 5, 7, 9; highs 110, 112, 115, 108, 109 at
#: k = 2, 4, 6, 8, 10.
PIVOTS = [106, 100, 110, 102, 112, 104, 115, 101, 108, 103, 109, 100]


def test_swing_needs_two_highs_and_two_lows_before_any_label():
    high, low = _zigzag(PIVOTS)
    labels = swing_direction(high, low, 5)
    # The second swing high (112, bar 40) is confirmed at bar 45; until then no structure.
    assert set(labels[:45]) == {None}


def test_swing_counts_only_after_5_later_bars():
    high, low = _zigzag(PIVOTS)
    labels = swing_direction(high, low, 5)
    # Higher high (112 > 110) with higher low (102 > 100): up only once bar 45 has printed.
    assert labels[44] is None and labels[45] == "up"
    # Lower high (108 < 115, bar 80) with lower low (101 < 104): down at bar 85, not before.
    assert labels[84] == "up" and labels[85] == "down"


def test_swing_higher_high_and_higher_low_is_up_lower_both_is_down():
    high, low = _zigzag(PIVOTS)
    labels = swing_direction(high, low, 5)
    assert set(labels[45:85]) == {"up"}
    assert set(labels[85:105]) == {"down"}
    # 109 > 108 (bar 100, confirmed 105) with 103 > 101: up again.
    assert labels[105] == "up"


def test_swing_mixed_structure_keeps_the_previous_state():
    """design.md Q10 (Allay, 2026-11-26): a higher high with a lower low, or the reverse,
    leaves the label unchanged."""
    high, low = _zigzag(PIVOTS)
    labels = swing_direction(high, low, 5)
    # Bar 75 confirms the low 101 < 104 while the latest high 115 > 112: mixed, stays up.
    assert labels[75] == "up"
    # Bar 95 confirms the low 103 > 101 while the latest high 108 < 115: mixed, stays down.
    assert labels[95] == "down"


def test_a_bar_beaten_within_its_next_5_bars_is_no_swing():
    high, low = _zigzag(PIVOTS)
    # Raise bar 43 above the 112 peak at 40: bar 40 is no longer a swing high, bar 43 is.
    high[43] = 113.0
    labels = swing_direction(high, low, 5)
    assert labels[45] is None and labels[48] == "up"


def _vol20(close: np.ndarray) -> np.ndarray:
    returns = np.diff(close) / close[:-1]
    out = np.full(len(close), np.nan)
    for t in range(20, len(close)):
        out[t] = returns[t - 20 : t].std(ddof=1) * np.sqrt(252)
    return out


def test_volatility_is_high_above_its_trailing_252_session_median():
    frame = random_walk(900)
    labels = label_detectors(frame, DEFAULT)
    vol = _vol20(frame["close"].to_numpy())
    for t in range(272, 900, 41):
        median = np.median(vol[t - 251 : t + 1])
        assert labels[t]["volatility"] == ("high" if vol[t] > median else "low")
    assert {row["volatility"] for row in labels[272:]} == {"high", "low"}


def test_volatility_median_is_trailing_never_full_sample():
    """Calm then turbulent: a full-sample median would call the whole turbulent half high.
    The trailing median catches up with it."""
    calm, wild = random_walk(700, seed=5, sd=0.005), random_walk(700, seed=6, sd=0.03)
    close = np.concatenate([calm["close"].to_numpy(), calm["close"].iloc[-1] / 100
                            * wild["close"].to_numpy()])  # fmt: skip
    levels = trailing_volatility_level(close, 20, 252, 252)
    late = levels[-200:]
    assert late.count("low") > 40  # about half once the window holds turbulence only
    assert levels[650:700].count("high") > 0 and levels[650:700].count("low") > 0


def test_first_272_sessions_are_unlabelled_and_the_273rd_is_labelled():
    labels = label_detectors(random_walk(400), DEFAULT)
    assert all(value is None for row in labels[:272] for value in row.values())
    assert all(value is not None for value in labels[272].values())


@pytest.mark.parametrize("t", [272, 350, 401, 598])
def test_no_lookahead_perturbing_the_future_leaves_the_past(t):
    frame = random_walk(600)
    before = label_detectors(frame, DEFAULT)
    rng = np.random.default_rng(t)
    altered = frame.copy()
    shock = rng.uniform(0.3, 3.0, len(frame) - t - 1)
    for column in ("high", "low", "close"):
        altered.iloc[t + 1 :, altered.columns.get_loc(column)] *= shock
    after = label_detectors(altered, DEFAULT)
    assert after[: t + 1] == before[: t + 1]
    assert label_detectors(frame.iloc[: t + 1], DEFAULT) == before[: t + 1]
    # Every detector is checked, and the perturbation reaches each one after t.
    assert tuple(before[t]) == PANEL
    for key in PANEL:
        assert [r[key] for r in after[t + 1 :]] != [r[key] for r in before[t + 1 :]] or (
            len(frame) - t - 1 < 5
        ), key


def test_window_override_changes_the_rule():
    frame = random_walk(700)
    short = build_definition("detector", {"sma200": {"window": 20}})
    assert label_detectors(frame, short) != label_detectors(frame, DEFAULT)
