# Design

## Context

See proposal.md for the why. Facts that shape the approach:

- Every single-instrument backtest (CLI `backtest run`, MCP worker) goes through
  `BacktestOrchestrator.execute()` → `ResultsExtractor` → `_persist_results`. A hook there
  reaches every run. `run-multi` uses `execute_multi` and is out of scope.
- The engine is single-use and a run takes seconds, so 1000 engine replays per run is not an
  option. The existing Monte Carlo (`src/core/robustness/monte_carlo.py`) and the regime filter
  test (`src/core/regimes/filter_test.py`) are pure numpy and already use the "1000 seeded random
  versions, beat the 95th percentile" pattern. This design follows them.
- Equity costs come from `IBKRCommissionModel.get_commission` ($0.005/share, $1 minimum, 0.5%
  cap, `slippage_per_share` drag, all scaled by `request.cost_multiplier`). The fill model is
  `make_fill_model(seed, kind)` with `prob_slippage=0.01`. On a `gap_aware` venue, exits tagged
  `MOO_EXIT` fill at the next bar's open, and other market orders fill at the signal bar's close.
- Risk metrics come from `mark_to_market.daily_equity` + `risk_metrics` (daily equity at the
  last bar of each UTC day, 252 periods, max drawdown as a negative fraction). Profit factor is
  `metrics.net_profit_factor` (net of commission). CAGR is `_calculate_cagr`.
- `FROZEN_VIEWS` pins the web UI, so presentation is CLI + MCP only.
- Alembic head is `c81e5a4d9f27`.

## Goals / Non-Goals

**Goals:** a like-for-like, seeded, fast null model for every equity run, stored with the run.

**Non-Goals:** engine-level replay of random strategies; any change to how the engine's
reported metrics are computed; a scorecard gate; web UI.

## Decisions

### D1. Vectorized simulator, not engine replays
`src/core/baselines/` is pure numpy with no Nautilus imports, so it can be tested in the unit
tier. Its inputs are plain dataclasses built by a thin adapter from the finished engine:
`BarSeries` (ts_ns, open, close arrays, daily index), `StrategyTrade` (entry/exit bar index,
qty, entry/exit fill price, side), and `CostSpec` (per-share, minimum, max rate, slippage per
share, multiplier, slippage probability, tick size, size increment, price convention per side).
*Alternative:* run a `RandomEntry` Nautilus strategy N times. That would be exact by
construction but take minutes per run, so it could not be on by default.

### D2. Like for like: the strategy row is re-simulated through the same code
The strategy's own trades, at their real entry and exit bars and quantities, are priced and
costed by the same functions as the random trades, and the eight metrics come from the same
code. The comparison therefore never mixes the engine's numbers with the simulator's. The
engine's own metrics are still shown unchanged in the main table. The re-simulated net P&L is
checked against the engine's (sum of closed `realized_pnl`) and the gap is stored and printed
(`reconciliation: {engine_net_pnl, resim_net_pnl, gap_pct}`). Over 1% prints a warning line.
Existing metric definitions are not touched.

### D3. Price convention inferred per side from the strategy's own fills
For each side (entry, exit), every fill price is matched against the signal bar's close and the
next bar's open (within half a tick), and the convention the majority of fills match is used. A
tie or no match falls back to signal close and is flagged in the result. This covers the
default venue, `gap_aware` MOO exits and strategies that mix them, without each strategy
declaring it. Holding period in bars = exit signal bar index − entry signal bar index.

### D4. Costs: one function, called by both sides
`commission(qty, price, spec)` reproduces `IBKRCommissionModel.get_commission` exactly, and a
unit test pins the two against each other over a grid of quantities and prices. Per-share
slippage is a cost per fill, as in the fee model. The one-tick `prob_slippage` draw is applied
to market fills only if the engine actually applies it to bar-driven market orders. Task 1.3
settles this with a component test. If the engine does not apply it, the probability is 0 and
the docs say so.

### D5. Sampling: (holding bars, entry notional) pairs, with replacement
Pairs are drawn jointly, so short holds keep their own sizes. Quantity is
`floor(notional / entry_price / increment) * increment`. Notional (not share count) is
mirrored because a fixed 1,000-share strategy on SPY 2005→2024 spans a ~5× price range, and
mirroring shares would weight random trades by when they happened to land.

### D6. Placement
- **`random_long`: exact uniform placement by stars and bars, fully vectorized.** Each trade
  occupies `L+1` bars, from the entry signal bar to the exit signal bar inclusive. With
  `G = T − Σ(L_k+1)` free bars, draw `N` integers in `[0, G]` per iteration, sort them, and set
  `start_k = g_k + Σ_{j<k}(L_j+1)`. This is uniform over all non-overlapping arrangements (the
  filter test's rule). If `G < 0`, the iteration has a shortfall. For the `next_open` exit
  convention, `T` excludes the final bar.
- **`random_long_trend_up`: greedy random fill per iteration.** Shuffle the eligible decision
  bars and accept each candidate whose `[s, s+L]` does not intersect an accepted interval
  (bisect over the sorted accepted starts) until `N` are placed or the candidates run out
  (shortfall). Uniform placement under an eligibility mask has no closed form, and rejection on
  the stars-and-bars draw accepts with probability ≈ p^N.
- *Trade-off:* the two variants' placement distributions differ slightly. Each variant is still
  compared only with the strategy, never with each other, so this is acceptable and documented.
- *Performance:* if variant b misses the 5 s budget (D10), iterations are chunked across a
  `ProcessPoolExecutor`, one `SeedSequence.spawn` child per chunk, so the result does not
  depend on the worker count.

### D7. Trend filter
Daily closes are the last bar of each UTC day. The SMA is a 200-day rolling mean over them. A
decision bar is eligible when the latest **completed** daily close at or before it is above
its SMA. For daily bars that is the decision bar itself, which is how `connors_rsi_mean_rev`
decides at the close. For intraday bars it is the previous day's close, so there is no
lookahead. The filter only sees bars inside the loaded window, so the first 200 days are
ineligible. That matches what the strategy itself can see.

### D8. Metrics, vectorized per iteration
- **Trade-level:** net P&L per trade = `qty·(exit − entry) − costs`. From these come PF (no
  losses → +inf; no trades → n/a), win rate (P&L > 0), average trade, and total return =
  `Σpnl / start`.
- **Daily mark-to-market equity:** an `(iterations × days)` array. For each day-end bar,
  `searchsorted` finds the at-most-one open trade, which is marked at that day's close, and
  realised P&L is cumulative by exit day. Sharpe, max drawdown and CAGR use the same formulas
  as `risk_metrics` and `_calculate_cagr`. A unit test pins the vectorized path against those
  functions on the strategy's own trades.
- **Exposure** = bars held / bars in the window. This is a new metric, reported only here.
- **Memory:** days ≈ 5,000 for 20 years, so 1000 × 5000 float64 is 40 MB per variant. It is
  computed in chunks of 250 iterations to stay under ~10 MB.

### D9. Statistics and verdict
- Percentile rank = share of iterations strictly below the strategy, plus half of the ties.
- p-value = `(1 + #{baseline ≥ strategy}) / (N + 1)` for PF, average trade and Sharpe. Max
  drawdown is "higher is better" (negative fractions), so its rank uses the same orientation.
- Verdict: `Beats random (<variant>) at the 95th percentile on PF: YES|NO`, YES iff
  `p_pf ≤ 0.05`. Verdicts on average trade and Sharpe are also shown as secondary lines.
- Buy-and-hold: buy on the first bar's close with the strategy's median entry notional, and
  sell on the last bar's close, priced by the same cost function. This is computed here rather
  than as a second engine run, so it is always present and costs nothing. The MCP
  `submit_benchmark` engine run is unchanged.

### D10. Integration point and failure isolation
`execute()` calls `baseline_for_run(engine, request, bars, instrument)` after extraction and
before persistence, inside `try/except`. On error it returns `{"status": "error", "reason":
...}` and logs. The result is attached as `BacktestResult.baseline` (a new optional attribute,
excluded from `to_dict()` and from `performance_metrics`). Persistence writes it in its own
savepoint, as trades already do. `BacktestRequest` gains `baseline_iterations: int = 1000`
(0 = off), `baseline_seed: int = 0` and `holdout_start: date | None = None`. All three are
excluded from `_identity()`, so the config hash and candidate hash are unchanged, and a test
pins that. They are recorded in `config_snapshot["baseline"]` for the record.

### D11. Storage: a `run_baselines` table
Columns: `id`, `backtest_run_id` (FK → `backtest_runs.id`, `ON DELETE CASCADE`), `part`
(`full` | `in_sample` | `out_of_sample`), `status` (`ok` | `no_trades` | `not_supported` |
`error`), `iterations`, `seed`, `holdout_start` (date, nullable), `result` (JSONB: variants →
metrics → strategy/p5/p50/p95/rank, p-values, verdicts, buy-and-hold, reconciliation,
shortfall, price convention), `created_at`. Unique on `(backtest_run_id, part)`.
*Alternative:* a JSON key in `config_snapshot`. That needs no migration, but `config_snapshot`
is the run's input record and is read by reproduce and studies, and results don't belong there.
`research_analyses` is study-scoped and requires a `study_pk`, while CLI runs have no study.

### D12. Presentation
- A new module `src/cli/commands/_baseline_display.py` renders one Rich table per part and
  variant, with columns Metric | Strategy | Buy&Hold | p5 | p50 | p95 | Rank | p-value, followed
  by the verdict lines.
- `backtest run` calls it after `display_backtest_results`, and `show <run_id>` calls it from
  the stored row.
- MCP `get_run` adds `baseline` (a list of parts, or null) through the run view.
- **Size caps.** Two functions this change touches are already over their caps and recorded in
  `test_size_caps.py`: `backtest.py::run_backtest` is at 176 and
  `backtest_orchestrator.py::BacktestOrchestrator` at 273. A recorded overage may only shrink.
  - The orchestrator hook is a module-level function (`_attach_baseline`) plus one call line.
    Persistence goes in a module-level `_save_baseline`. The class must come out no larger,
    so the existing trade-capture block moves into a module-level helper in the same edit.
  - `run_backtest` takes its four new options through a `baseline_options` decorator, which
    folds them into one `baseline` parameter. To offset the call site, the CLI-mode
    `context_rows` block moves into `_backtest_helpers.py`.
  - `show.py` and `mcp_server/runs.py` only gain call sites. Everything else goes in new files
    under the caps.

### D13. Seeding
`np.random.default_rng(SeedSequence(seed))`, with one spawned child per (part, variant), so
adding a variant or a split doesn't reshuffle the others. Nothing touches Python's `random`,
which the engine's fill model seeds globally.

## Risks / Trade-offs

- [Re-simulation drifts from the engine (partial fills, rejected orders, rounding)] → the
  reconciliation gap is stored and printed, and validation on `crsi`/SPY must show a gap under
  1% before the change is done.
- [Greedy placement for the trend variant isn't exactly uniform] → it is documented in the
  report notes. It is compared only against the strategy, and a unit test checks entry-day
  coverage isn't grossly skewed (every eligible region gets entries).
- [High-exposure strategies leave no room for N non-overlapping random trades] → the shortfall
  is reported per iteration (count and mean). The verdict line adds "(shortfall in X% of
  iterations)" when there is one.
- [Runtime added to every MCP sweep trial] → about 1 s per trial. `baseline_iterations` is
  part of the request, so sweeps can lower it later without a spec change.
- [Strategies with short trades] → long-only baseline over long trades. The excluded short
  count is reported, and an all-short run is `no_trades`.
- [p-values over 8 metrics invite cherry-picking] → the single headline verdict is PF, as the
  user specified. The others are labeled secondary.

## Migration Plan

One additive Alembic migration (`run_baselines`, down_revision `c81e5a4d9f27`). Downgrade drops
the table. Old runs simply have no baseline rows. No backfill: past runs can't be re-simulated
without their bars loaded, and `reproduce_run` will produce one, because the baseline is on by
default.
