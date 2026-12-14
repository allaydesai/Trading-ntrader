"""The vectorized metrics equal the run's own metric code on the same trades."""

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from src.core.baselines.costs import CostSpec, commission
from src.core.baselines.inputs import BarSeries
from src.core.baselines.metrics import METRICS, TradeBook, compute_metrics
from src.core.mark_to_market import Fill, daily_equity, risk_metrics
from src.core.results_extractor import _calculate_cagr

pytestmark = pytest.mark.unit

START = 100_000.0
SPEC = CostSpec(slippage_per_share=0.01, slippage_prob=0.0)


def _bars(n_days: int = 60, per_day: int = 1, seed: int = 0) -> BarSeries:
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp("2021-03-01", tz="UTC").value
    step = 86_400 * 10**9 // per_day
    ts = t0 + np.arange(n_days * per_day) * step
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(ts))))
    opens = closes * (1 + rng.normal(0, 0.002, len(ts)))
    return BarSeries.from_arrays(ts, np.round(opens, 2), np.round(closes, 2))


def _book(bars, entries, exits, qtys, next_open_exit=False) -> TradeBook:
    entries, exits = np.array([entries]), np.array([exits])
    exit_fill = exits + 1 if next_open_exit else exits
    exit_px = bars.open[exit_fill] if next_open_exit else bars.close[exit_fill]
    return TradeBook(
        entry_bar=entries,
        exit_bar=exit_fill,
        qty=np.array([qtys], dtype=float),
        entry_px=bars.close[entries],
        exit_px=exit_px,
    )


def _reference(bars, book):
    fills = []
    for e, x, q, pe, px in zip(
        book.entry_bar[0], book.exit_bar[0], book.qty[0], book.entry_px[0], book.exit_px[0]
    ):
        c_in = commission(np.array([q]), np.array([pe]), SPEC)[0]
        c_out = commission(np.array([q]), np.array([px]), SPEC)[0]
        fills.append(Fill(int(bars.ts_ns[e]), "X", q, pe, c_in))
        fills.append(Fill(int(bars.ts_ns[x]), "X", -q, px, c_out))
    closes = {"X": list(zip(bars.ts_ns.tolist(), bars.close.tolist()))}
    equity = daily_equity(START, fills, closes)
    risk = risk_metrics(equity, START)
    start = datetime.fromtimestamp(bars.ts_ns[0] / 1e9, tz=timezone.utc)
    end = datetime.fromtimestamp(bars.ts_ns[-1] / 1e9, tz=timezone.utc)
    return risk, _calculate_cagr(START, float(equity.iloc[-1]), start, end)


@pytest.mark.parametrize("per_day,next_open", [(1, False), (1, True), (4, False)])
def test_risk_metrics_and_cagr_equal_the_run_metric_code(per_day, next_open):
    bars = _bars(per_day=per_day)
    entries = [2, 10, 25, 40]
    exits = [5, 20, 30, 50]
    book = _book(bars, entries, exits, [300, 500, 200, 400], next_open_exit=next_open)
    got = compute_metrics(bars, book, SPEC, START)
    risk, cagr = _reference(bars, book)
    assert got["sharpe"][0] == pytest.approx(risk.sharpe_ratio, abs=1e-9)
    assert got["max_drawdown"][0] == pytest.approx(risk.max_drawdown, abs=1e-9)
    assert got["cagr"][0] == pytest.approx(cagr, abs=1e-9)


def test_trade_level_metrics_by_hand():
    bars = _bars()
    book = _book(bars, [2, 10, 25], [5, 20, 30], [300, 500, 200])
    got = compute_metrics(bars, book, SPEC, START)
    q = book.qty[0]
    pnl = q * (book.exit_px[0] - book.entry_px[0])
    pnl -= commission(q, book.entry_px[0], SPEC) + commission(q, book.exit_px[0], SPEC)
    wins, losses = pnl[pnl > 0].sum(), pnl[pnl < 0].sum()
    assert got["total_return"][0] == pytest.approx(pnl.sum() / START)
    assert got["avg_trade"][0] == pytest.approx(pnl.mean())
    assert got["win_rate"][0] == pytest.approx((pnl > 0).mean())
    expected_pf = wins / abs(losses) if losses < 0 else np.inf
    assert got["profit_factor"][0] == pytest.approx(expected_pf)
    assert got["exposure"][0] == pytest.approx((3 + 10 + 5) / (len(bars) - 1))


def test_profit_factor_is_infinite_without_losses_and_undefined_without_trades():
    bars = BarSeries.from_arrays(
        pd.Timestamp("2021-01-01", tz="UTC").value + np.arange(10) * 86_400 * 10**9,
        np.arange(100.0, 110.0),
        np.arange(100.0, 110.0),
    )
    winners = _book(bars, [0, 5], [3, 8], [1_000, 1_000])
    assert compute_metrics(bars, winners, SPEC, START)["profit_factor"][0] == np.inf
    empty = TradeBook(
        entry_bar=np.full((1, 1), -1),
        exit_bar=np.full((1, 1), -1),
        qty=np.zeros((1, 1)),
        entry_px=np.zeros((1, 1)),
        exit_px=np.zeros((1, 1)),
    )
    got = compute_metrics(bars, empty, SPEC, START)
    assert np.isnan(got["profit_factor"][0])
    assert np.isnan(got["avg_trade"][0]) and np.isnan(got["win_rate"][0])


def test_unplaced_trades_are_ignored_and_rows_are_independent():
    bars = _bars()
    one = _book(bars, [2, 10], [5, 20], [300, 500])
    two_rows = TradeBook(
        entry_bar=np.array([[2, 10], [2, -1]]),
        exit_bar=np.array([[5, 20], [5, -1]]),
        qty=np.array([[300.0, 500.0], [300.0, 0.0]]),
        entry_px=np.vstack([one.entry_px[0], one.entry_px[0]]),
        exit_px=np.vstack([one.exit_px[0], one.exit_px[0]]),
    )
    got = compute_metrics(bars, two_rows, SPEC, START, chunk=1)
    first = compute_metrics(bars, _book(bars, [2], [5], [300]), SPEC, START)
    full = compute_metrics(bars, one, SPEC, START)
    for name in METRICS:
        assert got[name][0] == pytest.approx(full[name][0], nan_ok=True)
        assert got[name][1] == pytest.approx(first[name][0], nan_ok=True)
