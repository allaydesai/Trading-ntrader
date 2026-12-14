# Spec Delta

## Purpose

Measures every backtest against seeded random long entries that mirror the strategy's trade
count, holding periods, sizing and costs, so a result is read as "beats chance at percentile X"
rather than in isolation.

## ADDED Requirements

### Requirement: Baseline mirrors the strategy's trade count
Each baseline iteration SHALL place exactly as many random long trades as the strategy closed
in the measured window, within the same instrument, bars, timeframe and date window. Open
trades at the window's end SHALL NOT be sampled or counted.

#### Scenario: Trade count matches
- **WHEN** a run closed 87 long trades and the baseline runs 1000 iterations
- **THEN** every iteration contains exactly 87 trades, all entered and exited inside the window

#### Scenario: Not enough room
- **WHEN** the window cannot fit the drawn trades without overlap after the placement budget
- **THEN** the iteration is recorded with the trades it placed and the result reports the
  shortfall count instead of silently placing fewer

### Requirement: Baseline mirrors holding periods and sizing
Each random trade SHALL take its holding period (in bars) and its entry notional as one pair
drawn with replacement from the strategy's own closed trades, so the baseline's holding-period
distribution matches the strategy's. Quantity SHALL be the entry notional divided by the entry
price, rounded down to the instrument's size increment. Trades SHALL NOT overlap.

#### Scenario: Holding periods drawn from the strategy
- **WHEN** the strategy's trades held 1, 2, 2, 3 and 5 bars
- **THEN** every baseline trade holds one of 1, 2, 3 or 5 bars, and over many iterations the
  frequencies converge to 1/5, 2/5, 1/5 and 1/5

### Requirement: Baseline charges identical costs and fills
Baseline and strategy re-simulation SHALL use the same fill-price convention per side (signal
bar close, or next bar open for market-on-open exits), the same commission formula and cost
multiplier, the same per-share slippage and the same seeded one-tick slippage probability as
the run's engine. The report SHALL state the gap between the re-simulated strategy net P&L
and the engine's reported net P&L.

#### Scenario: Same trade, same cost
- **WHEN** a baseline trade and a strategy trade have the same quantity, prices and bars
- **THEN** both are charged the same commission and slippage to the cent

#### Scenario: Cost stress carries through
- **WHEN** the run's cost multiplier is 2.0
- **THEN** the baseline's commission and slippage per trade are doubled the same way

### Requirement: Two baseline variants
Every baseline SHALL run two variants: `random_long`, where any bar may be an entry decision
bar, and `random_long_trend_up`, where an entry decision bar is eligible only when the latest
completed daily close is above its 200-day simple moving average.

#### Scenario: Trend filter excludes downtrend entries
- **WHEN** the daily close is below its 200-day SMA on a given decision bar
- **THEN** no `random_long_trend_up` trade is entered on that bar

#### Scenario: Not enough history for the filter
- **WHEN** fewer than 200 daily closes precede a decision bar
- **THEN** that bar is ineligible for `random_long_trend_up`

### Requirement: Seeded and reproducible
The baseline SHALL be seeded. The same run, seed and iteration count SHALL produce identical
results. It SHALL NOT draw from Python's process-wide `random` module, which the engine's fill
model uses.

#### Scenario: Same seed, same result
- **WHEN** the baseline is computed twice for the same run with seed 42 and 1000 iterations
- **THEN** both results are identical

#### Scenario: Different seed
- **WHEN** it is computed with seed 42 and seed 43
- **THEN** the distributions differ

### Requirement: Comparison statistics
For each variant the result SHALL report, on total return, CAGR, profit factor (net), win rate,
average trade (net), Sharpe (daily mark-to-market, 252 days), max drawdown and exposure: the
strategy's value, the baseline's p5/p50/p95, and the strategy's percentile rank.

#### Scenario: Report columns
- **WHEN** a baseline completes
- **THEN** each of the eight metrics has strategy, p5, p50, p95 and percentile rank per variant

### Requirement: Empirical p-values
For profit factor, average trade and Sharpe the result SHALL report the empirical one-sided
p-value `(1 + count(baseline >= strategy)) / (iterations + 1)`. A profit factor with no losing
trades SHALL count as infinite; a metric that is undefined for the strategy SHALL be reported
as unavailable, not as zero.

#### Scenario: Strategy above every iteration
- **WHEN** 1000 iterations all have a lower profit factor than the strategy
- **THEN** the p-value is 1/1001

### Requirement: Verdict line
For each variant the result SHALL include a verdict line of the form
`Beats random (<variant>) at the 95th percentile on PF: YES|NO`, YES when the p-value for
profit factor is at most 0.05.

#### Scenario: Strategy below the 95th percentile
- **WHEN** the strategy's profit factor ranks at the 80th percentile
- **THEN** the verdict reads NO

### Requirement: Buy-and-hold reference
The result SHALL include buy-and-hold on the same window, bars and cost formula (buy on the
first bar with the strategy's median entry notional, sell on the last) as a second reference
line with the same eight metrics.

#### Scenario: Buy-and-hold shown
- **WHEN** a baseline completes
- **THEN** a buy-and-hold row appears beside the strategy row

### Requirement: In-sample and out-of-sample split
When a run is given a holdout start date, the baseline SHALL be computed separately for the
in-sample part (trades entered before the date) and the out-of-sample part (on or after it),
each drawing only from that part's trades and placing entries only inside that part.

#### Scenario: Split run
- **WHEN** `--holdout-start 2020-01-01` is given on a 2010–2024 run
- **THEN** the report shows separate in-sample and out-of-sample sections, each with its own
  trade count, distribution, p-values and verdicts

#### Scenario: Empty part
- **WHEN** one part has no closed trades
- **THEN** that part is reported as having no trades and no verdict

### Requirement: On by default with CLI controls
Every successful single-instrument backtest SHALL compute the baseline by default with 1000
iterations. `backtest run` SHALL accept `--baseline-iterations N` (N ≥ 1), `--no-baseline`,
`--baseline-seed S` and `--holdout-start DATE`. Baseline settings SHALL NOT change the run's
config hash.

#### Scenario: Disabled
- **WHEN** `--no-baseline` is given
- **THEN** no baseline is computed, shown or stored, and the run is otherwise unchanged

#### Scenario: Same config hash
- **WHEN** the same run is made with 1000 and with 200 baseline iterations
- **THEN** both runs have the same config hash

### Requirement: Baseline failure never fails the run
An error while computing or storing the baseline SHALL be logged and reported as a baseline
error; the run, its metrics and trades SHALL still be persisted and displayed.

#### Scenario: Baseline raises
- **WHEN** the baseline computation raises
- **THEN** the run is saved as successful and the output says the baseline failed and why

### Requirement: Unsupported runs are recorded
A run on futures, spot FX or spot crypto, or with no closed long trades, SHALL record the
baseline status `not_supported` or `no_trades` with a reason instead of a distribution.

#### Scenario: Futures run
- **WHEN** a futures run completes
- **THEN** its stored baseline has status `not_supported` and a reason naming the asset class

### Requirement: Saved and shown with the run
A persisted run's baseline SHALL be stored with it, including settings (variant, iterations,
seed, split part), status and full comparison, and SHALL be shown in the `backtest run` results
output, in `show <run_id>`, and as a `baseline` key in the MCP `get_run` result.

#### Scenario: Read back later
- **WHEN** `show <run_id>` is run for a run saved with a baseline
- **THEN** it prints the same comparison table and verdicts as the original run output

#### Scenario: Run without a baseline
- **WHEN** a run saved before this change, or with `--no-baseline`, is read
- **THEN** `get_run` returns `baseline: null` and `show` prints no baseline section

### Requirement: Fast enough to stay on
At 1000 iterations the baseline SHALL complete in under 5 seconds for 20 years of daily bars
with up to 500 strategy trades on a developer machine.

#### Scenario: Performance budget
- **WHEN** the performance test runs the baseline on 5,000 synthetic daily bars and 500 trades
- **THEN** both variants complete within 5 seconds
