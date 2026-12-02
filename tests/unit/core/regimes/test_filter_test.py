"""The phase 6 filter test on detector labels (tasks.md 6.1; design.md section 7, D31-D35).

Split the run's labelled days by date; confirm the bucket in the first half (its interval
entirely below zero), else ``bucket_not_confirmed`` and no baseline; scale the second half's
bucket days by 0.5 (``half``) or 0 (``off``); compare the filtered Sharpe and max drawdown
with 1,000 seeded random removals of exactly the same day count, in non-overlapping runs of
the first half's median spell length (rounded half up, minimum 1; only the last run may be
shorter). Pass only when both beat the 95th percentile; a pass is a ``candidate`` until a
second instrument or period passes.
"""

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from src.core.regimes import filter_test as ft
from src.core.regimes.attribution import Calendar, TradeRecord

pytestmark = pytest.mark.unit


def _days(n: int, start: date = date(2020, 1, 1)) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


# --- split by date ------------------------------------------------------------------


def test_split_is_by_date_first_half_earlier():
    days = _days(11)
    shuffled = [days[i] for i in (5, 0, 10, 3, 1, 8, 2, 9, 4, 7, 6)]
    first, second = ft.split_by_date(shuffled)
    assert first == days[:5] and second == days[5:]  # the odd day goes to the second half


def test_split_needs_two_days():
    with pytest.raises(ValueError):
        ft.split_by_date(_days(1))


# --- spells and run lengths -----------------------------------------------------------


def test_spells_are_contiguous_flagged_runs():
    flags = np.array([0, 1, 1, 0, 1, 1, 1, 0, 0, 1], dtype=bool)
    assert ft.spell_lengths(flags) == [2, 3, 1]
    assert ft.spell_lengths(np.zeros(4, dtype=bool)) == []


@pytest.mark.parametrize(
    ("spells", "length"),
    [([2], 2), ([2, 3], 3), ([1, 2], 2), ([1, 1, 4], 1), ([2, 2, 3, 9], 3), ([], 1), ([1], 1)],
)
def test_run_length_is_the_median_rounded_half_up_minimum_one(spells, length):
    assert ft.run_length(spells) == length


@pytest.mark.parametrize(
    ("total", "length", "runs"),
    [(3, 2, [2, 1]), (7, 3, [3, 3, 1]), (6, 3, [3, 3]), (1, 5, [1]), (4, 1, [1, 1, 1, 1])],
)
def test_runs_take_exactly_the_day_count_only_the_last_shorter(total, length, runs):
    assert ft.run_lengths(total, length) == runs


# --- random removals ------------------------------------------------------------------


def _decompose(starts: np.ndarray, lengths: list[int]) -> list[tuple[int, int]]:
    return [(int(s), int(s) + n) for s, n in zip(starts, lengths)]


@pytest.mark.parametrize(("n", "lengths"), [(20, [2, 1]), (30, [3, 3, 1]), (7, [3, 3, 1])])
def test_random_removals_are_exact_non_overlapping_and_in_order(n, lengths):
    rng = np.random.default_rng(3)
    starts = ft.removal_starts(n, lengths, samples=500, rng=rng)
    assert starts.shape == (500, len(lengths))
    for row in starts:
        spans = _decompose(row, lengths)
        assert all(0 <= a and b <= n for a, b in spans)
        assert all(spans[i][1] <= spans[i + 1][0] for i in range(len(spans) - 1))
    masks = ft.removal_masks(n, lengths, samples=500, rng=np.random.default_rng(3))
    assert (masks.sum(axis=1) == sum(lengths)).all()


def test_spec_examples_two_day_spell_three_days_and_fractional_median():
    """Spec scenarios: a 2-day median spell and 3 flagged days give runs of 2 and 1; spells of
    2 and 3 days (median 2.5) and 7 flagged days give runs of 3, 3 and 1."""
    assert ft.run_lengths(3, ft.run_length([2])) == [2, 1]
    assert ft.run_lengths(7, ft.run_length([2, 3])) == [3, 3, 1]


def test_random_removals_are_seeded_and_cover_the_timeline():
    a = ft.removal_masks(40, [3, 3, 1], samples=300, rng=np.random.default_rng(7))
    b = ft.removal_masks(40, [3, 3, 1], samples=300, rng=np.random.default_rng(7))
    c = ft.removal_masks(40, [3, 3, 1], samples=300, rng=np.random.default_rng(8))
    assert (a == b).all() and not (a == c).all()
    assert a.any(axis=0).all()  # every day can be removed, first and last included


def test_a_removal_filling_the_timeline_is_the_whole_timeline():
    masks = ft.removal_masks(5, [2, 2, 1], samples=10, rng=np.random.default_rng(0))
    assert masks.all()


# --- metrics, scaling and the pass rule -------------------------------------------------


def test_sharpe_and_drawdown_rows_match_the_single_series_definitions():
    returns = np.array([[0.01, -0.02, 0.005, 0.01], [0.0, 0.0, 0.0, 0.0]])
    sharpe, drawdown = ft.sharpe_and_drawdown(returns)
    expected = 0.00125 / np.std(returns[0], ddof=1) * np.sqrt(252)
    assert sharpe[0] == pytest.approx(expected)
    assert np.isnan(sharpe[1])  # no spread
    assert drawdown[0] == pytest.approx(1.01 * 0.98 / 1.01 - 1)
    assert drawdown[1] == 0.0


@pytest.mark.parametrize(("mode", "scale"), [("half", 0.5), ("off", 0.0)])
def test_half_and_off_scale_the_flagged_days_only(mode, scale):
    returns = np.array([0.01, -0.02, 0.03, -0.04])
    flags = np.array([False, True, False, True])
    scaled = ft.scaled(returns, flags, ft.SCALES[mode])
    assert scaled.tolist() == pytest.approx([0.01, -0.02 * scale, 0.03, -0.04 * scale])
    assert ft.SCALES == {"half": 0.5, "off": 0.0}


@pytest.mark.parametrize(
    ("sharpe", "drawdown", "passed"),
    [(2.0, -0.01, True), (2.0, -0.5, False), (0.1, -0.01, False), (1.0, -0.106, False)],
)
def test_pass_needs_both_sharpe_and_drawdown_above_the_95th_percentile(sharpe, drawdown, passed):
    sharpes = np.linspace(0.0, 1.0, 101)  # 95th percentile 0.95
    drawdowns = np.linspace(-0.2, -0.1, 101)  # 95th percentile -0.105 (shallower is better)
    result = ft.beats_baseline(sharpe, drawdown, sharpes, drawdowns)
    assert result["passed"] is passed
    assert result["sharpe_p95"] == pytest.approx(0.95)
    assert result["max_drawdown_p95"] == pytest.approx(-0.105)


def test_equal_to_the_percentile_does_not_beat_it():
    result = ft.beats_baseline(1.0, -0.1, np.full(10, 1.0), np.full(10, -0.1))
    assert result["beats"] == {"sharpe": False, "max_drawdown": False}
    assert result["passed"] is False


def test_an_undefined_filtered_sharpe_never_passes():
    result = ft.beats_baseline(None, 0.0, np.linspace(0, 1, 10), np.linspace(-0.2, -0.1, 10))
    assert result["passed"] is False


@pytest.mark.parametrize(
    ("passed", "corroborated", "status"),
    [
        (True, False, "candidate"),
        (True, True, "rule"),
        (False, True, "fail"),
        (False, False, "fail"),
    ],
)
def test_candidate_until_a_second_instrument_or_period_passes(passed, corroborated, status):
    assert ft.status(passed, corroborated=corroborated) == status


# --- the whole test -------------------------------------------------------------------


def _series(n: int, flagged_return: float, seed: int = 0) -> tuple[list, np.ndarray, np.ndarray]:
    """Days alternating 3 flagged / 5 not, flagged days returning ``flagged_return``."""
    rng = np.random.default_rng(seed)
    flags = np.array([(i % 8) < 3 for i in range(n)])
    returns = np.where(flags, flagged_return, 0.001) + rng.normal(0, 0.002, n)
    return _days(n), returns, flags


def _run(days, returns, flags, **kw):
    entries = [d for d, f in zip(days, flags) if f][::3]
    kw = {"mode": "half", "min_days": 20, "min_trades": 5, "bootstrap_samples": 200,
          "seed": 0, **kw}  # fmt: skip
    return ft.filter_test(days, returns, flags, entries, **kw)


def test_unconfirmed_bucket_runs_no_baseline():
    days, returns, flags = _series(400, +0.002)  # a profitable bucket: nothing to filter
    result = _run(days, returns, flags)
    assert result["status"] == "bucket_not_confirmed"
    assert result["confirmation"]["confirmed"] is False
    assert result["confirmation"]["reason"] == "interval_not_below_zero"
    assert result["baseline"] is None and result["second_half"] is None


def test_too_few_first_half_days_or_trades_is_not_confirmed():
    days, returns, flags = _series(400, -0.004)
    assert _run(days, returns, flags, min_days=500)["confirmation"]["reason"] == "insufficient"
    assert _run(days, returns, flags, min_trades=500)["confirmation"]["reason"] == "insufficient"


def test_a_confirmed_losing_bucket_beats_random_removal():
    days, returns, flags = _series(400, -0.004)
    result = _run(days, returns, flags, mode="off")
    confirmation = result["confirmation"]
    assert confirmation["confirmed"] is True and confirmation["ci_high"] < 0
    assert result["spells"]["run_length"] == 3  # 3-day spells in the first half
    second = result["second_half"]
    assert second["flagged_days"] == int(flags[200:].sum())
    assert sum(second["runs"]) == second["flagged_days"]
    assert result["baseline"]["removals"] == ft.REMOVALS == 1000
    assert result["passed"] is True and result["status"] == "candidate"
    off = ft.scaled(returns[200:], flags[200:], 0.0)
    sharpe, drawdown = ft.sharpe_and_drawdown(off[None, :])
    assert second["filtered"]["sharpe"] == pytest.approx(float(sharpe[0]))
    assert second["filtered"]["max_drawdown"] == pytest.approx(float(drawdown[0]))


def test_the_baseline_reads_only_first_half_spells():
    """Second-half spells of any length leave the run length alone."""
    days, returns, flags = _series(400, -0.004)
    longer = flags.copy()
    longer[200:] = (np.arange(200) % 20) < 9  # 9-day spells in the second half only
    assert _run(days, returns, longer, mode="off")["spells"]["run_length"] == 3


def test_the_whole_test_is_seeded():
    days, returns, flags = _series(400, -0.004)
    assert _run(days, returns, flags) == _run(days, returns, flags)
    assert _run(days, returns, flags)["baseline"] != _run(days, returns, flags, seed=1)["baseline"]


def test_a_second_half_without_flagged_days_has_nothing_to_filter():
    """Still a result (the caller files it): confirmed first, but nothing to scale later."""
    days, returns, flags = _series(400, -0.004)
    flags = flags.copy()
    flags[200:] = False
    result = _run(days, returns, flags)
    assert result["confirmation"]["confirmed"] is True
    assert result["status"] == "nothing_to_filter" and result["baseline"] is None


def test_an_unconfirmed_bucket_outranks_an_empty_second_half():
    days, returns, flags = _series(400, +0.002)
    flags = flags.copy()
    flags[200:] = False
    assert _run(days, returns, flags)["status"] == "bucket_not_confirmed"


def test_limits_text_is_design_section_7():
    assert ft.LIMITS.startswith("Scaling stored daily returns ignores the extra commission")
    assert "engine run with the gate built into the strategy" in ft.LIMITS
    assert "counts as trials (spec step 6)" in ft.LIMITS


# --- which days a bucket flags ------------------------------------------------------------


def _calendar(trend: list[str], vol: list[str], start: date) -> Calendar:
    sessions = _days(len(trend), start)
    labels = [{"sma200": t, "volatility": v} for t, v in zip(trend, vol)]
    return Calendar("detector", sessions, labels, sessions[-1], ("sma200", "volatility"))


def _stamp(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 20, tzinfo=timezone.utc)


def test_a_label_bucket_flags_its_days_and_entries():
    calendar = _calendar(["up", "down", "down", "up", "up"], ["high"] * 5, date(2020, 1, 1))
    days = _days(5, date(2020, 1, 2))  # lag 1: day d reads the session before it
    trade = TradeRecord(_stamp(date(2020, 1, 3)), _stamp(date(2020, 1, 4)), "BUY", 1.0)
    flagged = ft.bucket_flags(days, calendar, [trade], "sma200/volatility", "down/high", lag=1)
    assert flagged.labelled.tolist() == [True] * 4 + [False]  # past data_end: unlabelled
    assert flagged.flags.tolist() == [False, True, True, False, False]
    assert flagged.entries == [date(2020, 1, 3)]


def test_a_direction_bucket_flags_the_days_its_trades_are_held():
    """``counter_trend``: the days a trade entered against the trend at entry (the same
    entry-day label the phase 4 direction test reads) is carried in, or opened and closed."""
    calendar = _calendar(["up"] * 4 + ["down"] * 6, ["low"] * 10, date(2020, 1, 1))
    days = _days(10, date(2020, 1, 2))
    counter = TradeRecord(_stamp(date(2020, 1, 3)), _stamp(date(2020, 1, 5)), "SELL", -1.0)
    with_trend = TradeRecord(_stamp(date(2020, 1, 7)), _stamp(date(2020, 1, 9)), "SELL", 1.0)
    inside = TradeRecord(_stamp(date(2020, 1, 4)), _stamp(date(2020, 1, 4)), "SELL", 0.0)
    trades = [counter, with_trend, inside]
    flagged = ft.bucket_flags(days, calendar, trades, "sma200/volatility", "counter_trend", lag=1)
    held = [date(2020, 1, 4), date(2020, 1, 5)]  # carried in on 4th and 5th; inside on 4th
    assert [d for d, f in zip(days, flagged.flags) if f] == held
    assert flagged.entries == [date(2020, 1, 3), date(2020, 1, 4)]
    other = ft.bucket_flags(days, calendar, trades, "sma200/volatility", "with_trend", lag=1)
    assert [d for d, f in zip(days, other.flags) if f] == [date(2020, 1, 8), date(2020, 1, 9)]


def test_an_unknown_family_or_bucket_is_refused():
    calendar = _calendar(["up"] * 3, ["low"] * 3, date(2020, 1, 1))
    with pytest.raises(ValueError, match="family"):
        ft.bucket_flags(_days(3), calendar, [], "leg_major", "up", lag=1)
    with pytest.raises(ValueError, match="bucket"):
        ft.bucket_flags(_days(3), calendar, [], "sma200/volatility", "sideways", lag=1)
