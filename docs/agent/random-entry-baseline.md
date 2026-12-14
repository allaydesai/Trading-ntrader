# Random-Entry Baseline

Every single-instrument equity backtest (`backtest run`, the research MCP worker) is measured
against seeded random long entries that mirror it, so a result reads as "beats chance at
percentile X" rather than in isolation. Change: `openspec/changes/add-random-entry-baseline/`.
Code: `src/core/baselines/` (pure numpy; `adapter.py` is the only Nautilus-aware module).

## What is mirrored

| Strategy property | How the baseline mirrors it |
|---|---|
| Trade count | Every iteration places exactly N trades, N = the strategy's closed long trades in the part |
| Holding period and size | (holding bars, entry notional) pairs drawn jointly, with replacement, from the strategy's own trades; quantity = notional / entry price, floored to the size increment |
| Fill price | Per side, the convention the strategy's fills matched (signal bar close, or next bar open for gap-aware MOO exits), inferred by majority vote within half a tick |
| Costs | The engine's IBKR commission formula, slippage per share and `cost_multiplier`, pinned to `IBKRCommissionModel` to the cent; the engine's 1% one-tick fill slippage, from the baseline's own seeded generator |
| Instrument, bars, window | The run's own bars; trades never overlap |

The strategy's own trades are re-simulated through the same pricing and metric code, so the
comparison never mixes engine numbers with simulator numbers. The engine's metrics in the main
results table are unchanged. The **reconciliation** line gives the gap between the re-simulated
net P&L and the engine's; over 1% prints a warning.

## Variants

- `random_long`: any bar may be an entry decision bar. Placement is exactly uniform over all
  non-overlapping arrangements (stars and bars).
- `random_long_trend_up`: a bar is eligible only when the latest completed daily close is above
  its 200-day SMA (the bar's own close for daily bars, the previous day's for intraday bars).
  Fewer than 200 daily closes means not eligible. Placement is a greedy random fill, which is
  close to uniform but not exact. It is only ever compared with the strategy.

Short trades and trades still open at the window's end are left out and counted. An iteration
that cannot fit N trades records a **shortfall**, and the verdict says in what share of iterations.

## Reading the output

For each part and variant there is one table: Metric | Strategy | Buy&Hold | p5 | p50 | p95 |
Rank | p-value, over total return, CAGR, profit factor (net), win rate, average trade (net),
Sharpe (daily mark-to-market, 252), max drawdown and exposure.

- **Rank**: the share of iterations strictly below the strategy, plus half the ties (0–100).
- **p-value** (PF, avg trade, Sharpe): `(1 + #{baseline >= strategy}) / (iterations + 1)`. A
  PF with no losing trade is infinite (shown as ∞); an undefined value is `n/a`, never 0.
- **Verdict**: `Beats random (<variant>) at the 95th percentile on PF: YES|NO`, YES when
  p ≤ 0.05. This is the headline. Average trade and Sharpe lines are marked secondary, so the
  eight metrics don't invite cherry-picking.
- **Buy&Hold**: buy at the first close with the strategy's median entry notional, sell at the
  last, same cost function.

The trend variant is the harder test for trend-filtered dip buyers: "long while above the
200-SMA" is profitable on its own, so beating `random_long` alone says little.

## Controls

```bash
uv run python -m src.cli.main backtest run --strategy connors_rsi_mean_rev --symbol SPY \
  --catalog firstrate-etf --timeframe 1-DAY --start 2000-01-03 --end 2026-05-01 \
  --holdout-start 2018-06-01 --baseline-iterations 1000 --baseline-seed 0
uv run python -m src.cli.main backtest run ... --no-baseline
uv run python -m src.cli.main backtest show <run_id>   # prints the stored baseline again
```

`--baseline-iterations 0` is refused (use `--no-baseline`). A `--holdout-start` outside the
window is refused (exit 2). With a holdout, the in-sample part takes the trades entered before
the date and the out-of-sample part those on or after it; each draws only from its own trades
and places only inside its own bars. An in-sample trade still open at the date keeps its exit
bars. A part with no closed long trades reports `no_trades` and no verdict.

None of these settings is in the config hash: the same run sized at 200 or 1000 iterations
is the same run. They are recorded under `config_snapshot["baseline"]`.

## Storage and readers

`run_baselines` (migration `5b2e8d1c7a94`), one row per part, written in its own savepoint, so
a failure loses only the baseline (see `docs/agent/persistence.md`). `show <run_id>` reprints it.
The MCP `get_run` result has a `baseline` key (a list of parts, or `null`). `compare_runs` rows
don't include it. The web UI does not show it: `src/api/**` and `templates/**` are pinned by
`FROZEN_VIEWS`, and showing it there needs a PO ruling.

## Limits

- Equities only. Futures, spot FX and spot crypto runs store `not_supported`, with the asset
  class named. `run-multi` is not covered.
- Long-only. Short trades are excluded and counted; an all-short run is `no_trades`.
- The trend variant's greedy placement is not exactly uniform.
- Performance: ~1 s at 1000 iterations on 5,000 daily bars and 500 trades (budget 5 s,
  `tests/unit/core/baselines/test_performance.py`). Each MCP sweep trial pays it too; lower
  `baseline_iterations` on the request if that matters.
- Seeded per (part, variant) with `numpy.random.SeedSequence`. Python's `random` (which the
  engine's fill model seeds) is never touched.
