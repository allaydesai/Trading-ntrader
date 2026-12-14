"""The baseline's Rich output: one table per (part, variant), then the verdict lines."""

import pytest
from rich.console import Console

from src.cli.commands._baseline_display import render_baseline
from src.core.baselines.costs import CostSpec
from src.core.baselines.random_entry import simulate_baseline
from tests.unit.core.baselines.conftest import make_bars, make_trades

pytestmark = pytest.mark.unit


def _text(baseline) -> str:
    console = Console(record=True, width=200)
    render_baseline(baseline, console)
    return console.export_text()


def _result(holdout: bool = False) -> dict:
    bars = make_bars(800)
    trades = make_trades(bars, 30)
    return simulate_baseline(
        bars,
        trades,
        CostSpec(),
        starting_balance=100_000,
        iterations=50,
        seed=1,
        holdout_start_ns=int(bars.ts_ns[500]) if holdout else None,
    )


def test_one_table_per_part_and_variant_with_every_column():
    text = _text(_result(holdout=True))
    for part in ("in_sample", "out_of_sample"):
        for variant in ("random_long", "random_long_trend_up"):
            assert f"{part} · {variant}" in text
    for column in ("Metric", "Strategy", "Buy&Hold", "p5", "p50", "p95", "Rank", "p-value"):
        assert column in text
    assert "Profit factor" in text and "Max drawdown" in text and "Exposure" in text
    assert text.count("Beats random (random_long) at the 95th percentile on PF:") == 2
    assert "Reconciliation" in text


def test_stored_parts_render_the_same_as_the_live_result():
    live = _result()
    stored = [{**part, "iterations": 50, "seed": 1} for part in live["parts"]]
    assert _text(stored) == _text(live)


@pytest.mark.parametrize("status", ["not_supported", "no_trades", "error"])
def test_a_part_without_a_distribution_prints_one_line(status):
    baseline = {"iterations": 10, "seed": 0, "parts": [
        {"part": "full", "status": status, "reason": f"because {status}"}
    ]}  # fmt: skip
    lines = [line for line in _text(baseline).splitlines() if line.strip()]
    assert len(lines) == 1
    assert status in lines[0] and f"because {status}" in lines[0]


def test_nothing_is_printed_without_a_baseline():
    assert _text(None) == ""
    assert _text([]) == ""


def test_infinite_and_missing_values_are_readable():
    result = _result()
    part = result["parts"][0]
    part["strategy"]["profit_factor"] = "inf"
    part["variants"]["random_long"]["metrics"]["profit_factor"]["strategy"] = "inf"
    part["variants"]["random_long"]["metrics"]["sharpe"]["p_value"] = None
    text = _text(result)
    assert "∞" in text and "n/a" in text
