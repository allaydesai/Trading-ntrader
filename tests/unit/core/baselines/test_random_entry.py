"""``simulate_baseline``: the whole comparison for a run, per part and variant."""

import json

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.costs import CostSpec
from src.core.baselines.inputs import StrategyTrade
from src.core.baselines.metrics import METRICS
from src.core.baselines.random_entry import VARIANTS, Conventions, simulate_baseline

from .conftest import DAY, T0, make_bars, make_trades

pytestmark = pytest.mark.unit

SPEC = CostSpec(slippage_prob=0.0)


def _run(bars, trades, **kw):
    kw.setdefault("iterations", 200)
    return simulate_baseline(bars, trades, kw.pop("spec", SPEC), starting_balance=100_000, **kw)


def test_full_part_has_every_variant_metric_and_column():
    bars = make_bars(600)
    trades = make_trades(bars, 25)
    result = _run(bars, trades, seed=3)
    assert result["iterations"] == 200 and result["seed"] == 3
    (part,) = result["parts"]
    assert part["part"] == "full" and part["status"] == "ok"
    assert part["trades"] == 25
    assert set(part["variants"]) == set(VARIANTS)
    for variant in part["variants"].values():
        assert set(variant["metrics"]) == set(METRICS)
        for row in variant["metrics"].values():
            assert set(row) == {"strategy", "p5", "p50", "p95", "rank", "p_value"}
        assert set(variant["p_values"]) == {"profit_factor", "avg_trade", "sharpe"}
        assert variant["verdicts"][0].startswith("Beats random (")
    assert set(part["buy_and_hold"]) == set(METRICS)
    assert set(part["strategy"]) == set(METRICS)
    json.dumps(result, allow_nan=False)  # storable as JSONB


def test_reconciliation_compares_the_resimulated_net_pnl_with_the_engine():
    bars = make_bars(400)
    trades = make_trades(bars, 10)
    part = _run(bars, trades)["parts"][0]
    rec = part["reconciliation"]
    engine = sum(t.realized_pnl for t in trades)
    assert rec["engine_net_pnl"] == pytest.approx(engine)
    assert rec["resim_net_pnl"] == pytest.approx(part["strategy"]["total_return"] * 100_000)
    assert rec["gap_pct"] == pytest.approx(abs(rec["resim_net_pnl"] - engine) / abs(engine) * 100)


def test_costs_reach_both_sides_identically():
    bars = make_bars(400)
    trades = make_trades(bars, 10)
    cheap = _run(bars, trades)["parts"][0]
    dear = _run(bars, trades, spec=CostSpec(slippage_prob=0.0, multiplier=3.0))["parts"][0]
    assert dear["strategy"]["avg_trade"] < cheap["strategy"]["avg_trade"]
    for name in VARIANTS:
        assert (
            dear["variants"][name]["metrics"]["avg_trade"]["p50"]
            < cheap["variants"][name]["metrics"]["avg_trade"]["p50"]
        )
    assert dear["buy_and_hold"]["avg_trade"] < cheap["buy_and_hold"]["avg_trade"]


def test_holdout_split_draws_and_places_each_part_on_its_own():
    bars = make_bars(800)
    early = make_trades(bars.slice(0, 400), 12, hold=(1, 3))
    late = [
        StrategyTrade(400 + t.entry_bar, 400 + t.exit_bar, 100, 1.0, 1.0, realized_pnl=1.0)
        for t in make_trades(bars.slice(400, 800), 5, seed=7, hold=(8, 10))
    ]
    holdout = int(bars.ts_ns[400])
    result = _run(bars, early + late, holdout_start_ns=holdout)
    ins, oos = result["parts"]
    assert (ins["part"], oos["part"]) == ("in_sample", "out_of_sample")
    assert ins["trades"] == 12 and oos["trades"] == 5
    assert ins["window"]["end_ns"] < holdout <= oos["window"]["start_ns"]
    assert result["holdout_start"] == pd.Timestamp(holdout, tz="UTC").isoformat()


def test_an_empty_part_has_no_trades_and_no_verdict():
    bars = make_bars(800)
    trades = make_trades(bars.slice(0, 400), 12)
    result = _run(bars, trades, holdout_start_ns=int(bars.ts_ns[400]))
    oos = result["parts"][1]
    assert oos["status"] == "no_trades" and "variants" not in oos
    assert "no closed long trades" in oos["reason"]


def test_holdout_outside_the_window_is_refused():
    bars = make_bars(100)
    with pytest.raises(ValueError, match="holdout"):
        _run(bars, make_trades(bars, 3), holdout_start_ns=int(bars.ts_ns[0]))


def test_short_and_open_trades_are_left_out_and_counted():
    bars = make_bars(300)
    trades = make_trades(bars, 6)
    trades.append(StrategyTrade(10, 12, 100, 1.0, 1.0, side="SHORT"))
    trades.append(StrategyTrade(298, None, 100, 1.0))
    part = _run(bars, trades)["parts"][0]
    assert part["trades"] == 6
    assert part["excluded"] == {"short": 1, "open": 0 + 1}


def test_all_short_run_is_no_trades():
    bars = make_bars(300)
    part = _run(bars, [StrategyTrade(10, 12, 100, 1.0, 1.0, side="SHORT")])["parts"][0]
    assert part["status"] == "no_trades"


def test_next_open_exits_are_priced_at_the_next_open():
    bars = make_bars(300)
    trades = [
        StrategyTrade(t.entry_bar, t.exit_bar, 100, t.entry_price, 0.0, realized_pnl=0.0)
        for t in make_trades(bars, 8)
        if t.exit_bar < 299
    ]
    conv = Conventions(entry="close", exit="next_open")
    part = _run(bars, trades, conventions=conv)["parts"][0]
    expected = sum(100 * (bars.open[t.exit_bar + 1] - bars.close[t.entry_bar]) for t in trades)
    assert part["conventions"] == {"entry": "close", "exit": "next_open", "flagged": False}
    costs = part["reconciliation"]["resim_net_pnl"] - expected
    assert -2.0 * 2 * len(trades) <= costs < 0  # only commissions separate the two


def test_a_strategy_that_is_itself_a_random_draw_has_a_roughly_uniform_p_value():
    p_values = []
    for rep in range(40):
        bars = make_bars(500, seed=100 + rep, drift=0.0)
        trades = make_trades(bars, 20, seed=200 + rep)
        part = _run(bars, trades, iterations=200, seed=rep)["parts"][0]
        p_values.append(part["variants"]["random_long"]["p_values"]["profit_factor"])
    p_values = np.array(p_values)
    assert 0.3 < p_values.mean() < 0.7
    assert (p_values <= 0.05).mean() < 0.2


def test_window_reports_its_bars_and_dates():
    bars = make_bars(50)
    part = _run(bars, make_trades(bars, 3))["parts"][0]
    assert part["window"]["bars"] == 50
    assert part["window"]["start_ns"] == T0 and part["window"]["end_ns"] == T0 + 49 * DAY


def test_a_next_open_exit_on_the_last_bar_is_priced_at_its_close():
    bars = make_bars(50)
    last = len(bars) - 1
    trades = [
        StrategyTrade(10, 15, 100, float(bars.close[10]), 0.0, realized_pnl=0.0),
        StrategyTrade(40, last, 100, float(bars.close[40]), 0.0, realized_pnl=0.0),
    ]
    conv = Conventions(entry="close", exit="next_open")
    part = _run(bars, trades, conventions=conv)["parts"][0]
    assert part["status"] == "ok"
    expected = 100 * (bars.open[16] - bars.close[10]) + 100 * (bars.close[last] - bars.close[40])
    costs = part["reconciliation"]["resim_net_pnl"] - expected
    assert -2.0 * 2 * len(trades) <= costs < 0
