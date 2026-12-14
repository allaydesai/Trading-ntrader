"""Percentile rank, empirical p-values and the verdict lines."""

import numpy as np
import pytest

from src.core.baselines.stats import p_value, percentile_rank, summarize, verdicts

pytestmark = pytest.mark.unit


def test_percentile_rank_counts_ties_at_half():
    baseline = np.array([1.0, 2.0, 2.0, 3.0])
    assert percentile_rank(2.0, baseline) == pytest.approx(100 * (1 + 0.5 * 2) / 4)
    assert percentile_rank(10.0, baseline) == 100.0
    assert percentile_rank(0.0, baseline) == 0.0


def test_p_value_all_below_is_one_over_n_plus_one():
    baseline = np.linspace(0.5, 1.5, 1000)
    assert p_value(2.0, baseline) == pytest.approx(1 / 1001)
    assert p_value(-1.0, baseline) == pytest.approx(1.0)


def test_p_value_counts_ties_as_at_least_the_strategy():
    assert p_value(1.0, np.array([1.0, 0.0, 0.0])) == pytest.approx((1 + 1) / 4)


def test_infinite_profit_factor():
    baseline = np.array([1.2, np.inf, 0.8, 3.0])
    assert p_value(np.inf, baseline) == pytest.approx((1 + 1) / 5)
    assert percentile_rank(np.inf, baseline) == pytest.approx(100 * (3 + 0.5) / 4)
    summary = summarize(np.inf, baseline)
    assert summary["strategy"] == np.inf and summary["p95"] == np.inf


def test_undefined_values_are_unavailable_not_zero():
    summary = summarize(np.nan, np.array([1.0, 2.0]))
    assert summary["strategy"] is None
    assert summary["rank"] is None and summary["p_value"] is None
    assert p_value(None, np.array([1.0])) is None


def test_undefined_baseline_iterations_are_left_out():
    baseline = np.array([np.nan, 1.0, 3.0])
    assert p_value(2.0, baseline) == pytest.approx((1 + 1) / 3)
    assert summarize(2.0, baseline)["p50"] == 1.0  # inverted CDF: a value the baseline took


def test_summary_has_the_distribution_columns():
    summary = summarize(5.0, np.arange(1.0, 101.0))
    assert set(summary) == {"strategy", "p5", "p50", "p95", "rank", "p_value"}
    assert summary["p5"] == 5.0 and summary["p50"] == 50.0 and summary["p95"] == 95.0


def test_verdict_yes_iff_pf_p_value_at_most_five_percent():
    yes = verdicts("random_long", {"profit_factor": 0.05, "avg_trade": 0.2, "sharpe": 0.01}, 0.0)
    assert yes[0] == "Beats random (random_long) at the 95th percentile on PF: YES"
    assert yes[1].endswith("avg trade (secondary): NO")
    assert yes[2].endswith("Sharpe (secondary): YES")
    no = verdicts("random_long", {"profit_factor": 0.2, "avg_trade": None, "sharpe": None}, 0.0)
    assert no[0].endswith("on PF: NO")


def test_strategy_at_the_80th_percentile_reads_no():
    baseline = np.arange(100.0)
    p = p_value(80.0, baseline)
    assert verdicts("random_long", {"profit_factor": p}, 0.0)[0].endswith("NO")


def test_shortfall_note_is_appended():
    lines = verdicts("random_long_trend_up", {"profit_factor": 0.01}, 12.5)
    assert lines[0] == (
        "Beats random (random_long_trend_up) at the 95th percentile on PF: YES "
        "(shortfall in 12.5% of iterations)"
    )
