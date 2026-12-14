# Tasks

Every task starts with its failing test (Red → Green → Refactor). The tier is named in brackets.
The simulator is pure numpy, so most of the work is unit tier. No live-path module is
touched, so no live-verification task is needed.

## 1. Inputs, costs and fill conventions (`src/core/baselines/`)

- [x] 1.1 [unit] Write `tests/unit/core/baselines/test_inputs.py` first: `BarSeries` builds the
      daily day-end index (last bar per UTC day) from ts/open/close arrays, `StrategyTrade`
      rejects an exit before its entry, and only closed long trades are kept (the count of
      excluded shorts and open trades is exposed). Then implement `inputs.py`. Verify:
      `uv run pytest tests/unit/core/baselines/test_inputs.py`.
- [x] 1.2 [unit] Write `test_costs.py` first. It pins `commission(qty, price, spec)` against
      `IBKRCommissionModel.get_commission` over a grid (qty 1–1e6, price 1–1000, multiplier
      0, 1 and 2, `slippage_per_share` 0 and 0.01), equal to the cent. Then implement `costs.py`.
      Verify: test green.
- [x] 1.3 [component] Find out whether the engine applies `prob_slippage` to a bar-driven
      market order. The test submits 200 market orders through a `make_fill_model(seed)` venue
      and counts fills one tick off the close. Record the answer in `costs.py`'s docstring and
      set `CostSpec.slippage_prob` to match (0.01 or 0). Verify: the test asserts the observed
      behaviour.
- [x] 1.4 [unit] Write `test_conventions.py` first: majority-vote inference of signal close
      vs next open per side, a tie falling back to close with a flag, and a half-tick
      tolerance. Then implement `conventions.py`. Verify: test green.

## 2. Placement and sampling

- [x] 2.1 [unit] Write `test_placement.py` first, for the stars-and-bars `random_long`:
      every iteration has exactly N trades, none overlap (next entry > previous exit), all
      lie inside the window, and none exit on the final bar under the `next_open` convention.
      Also check `G < 0` yields a shortfall, and a χ² test on a small T, N case shows placement
      is uniform over arrangements. Then implement it. Verify: test green.
- [x] 2.2 [unit] Extend `test_placement.py` for the greedy trend variant: no entry on an
      ineligible bar, no overlap, and a reported shortfall when the eligible bars can't hold N.
      A coverage check confirms every eligible run of 20 or more bars receives entries across
      1000 iterations. Then implement it. Verify: test green.
- [x] 2.3 [unit] Write `test_sampling.py` first: (holding, notional) pairs are drawn jointly
      from the strategy's trades. Over 20k draws the holding-period frequencies match the
      strategy's within 1 percentage point, and quantity is floored to the size increment.
      Then implement it. Verify: test green.
- [x] 2.4 [unit] Write `test_trend_filter.py` first: the 200-day SMA over day-end closes,
      eligibility using the latest *completed* day for intraday bars and the bar itself for
      daily bars, and the first 200 days ineligible. Then implement it. Verify: test green.
- [x] 2.5 [unit] Write `test_seeding.py` first: same seed gives identical output for both
      variants, a different seed gives different output, adding the out-of-sample part
      doesn't change the in-sample draw (SeedSequence children), and
      `random.getstate()` is unchanged after a run. Verify: test green.

## 3. Metrics, statistics, verdicts

- [x] 3.1 [unit] Write `test_metrics.py` first. On a hand-built trade list the vectorized
      path equals `mark_to_market.daily_equity` + `risk_metrics` for Sharpe and max drawdown,
      `_calculate_cagr` for CAGR, and `net_profit_factor` semantics for PF (no losses gives
      +inf, no trades gives n/a), to 1e-9. Also check win rate, average trade, total return
      and exposure. Then implement `metrics.py` with chunked `(iterations × days)` equity.
      Verify: test green.
- [x] 3.2 [unit] Write `test_stats.py` first: percentile rank with ties at half, the p-value
      formula (all below gives 1/(N+1)), an infinite PF, an undefined strategy metric
      reported as unavailable, and the verdict YES iff `p_pf ≤ 0.05` with a shortfall note
      appended. Then implement `stats.py`. Verify: test green.
- [x] 3.3 [unit] Write `test_buy_and_hold.py` first: buy at the first close with the median
      entry notional, sell at the last close, and the same cost function. Then implement it.
      Verify: test green.
- [x] 3.4 [unit] Write `test_random_entry.py` first. It tests the public
      `simulate_baseline(...) -> dict` across parts and variants, the holdout split (each part
      draws only its own trades and places only inside its window, and an empty part gives
      `no_trades`), the reconciliation block, and that costs reach both sides identically. A
      zero-signal check feeds in a strategy whose trades *are* a random draw and expects the
      p-value to be roughly uniform. Then implement it. Verify: test green.
- [x] 3.5 [unit] Write `test_performance.py` first (marked `slow` if the suite has the
      marker): 5,000 synthetic daily bars and 500 trades, both variants at N=1000, in under
      5 s. If it fails, add the process-pool chunking from design D6. Verify: test green on the
      dev machine.

## 4. Run integration, request and storage

- [x] 4.1 [unit] Write the test in `tests/unit/services/test_provenance.py` first: adding
      `baseline_iterations`, `baseline_seed` and `holdout_start` to `BacktestRequest` (with
      validation `baseline_iterations ≥ 0`) changes neither the config hash nor the candidate
      hash. Then implement the fields. Verify: test green.
- [x] 4.2 [component] Write the adapter test first: from a finished test-double engine run,
      `baseline_for_run` builds `BarSeries`, `StrategyTrade` and `CostSpec` (including
      `cost_multiplier` and the `fill_model` kind). Futures, FX and crypto instruments give
      `not_supported` with the asset class named. Then implement `src/core/baselines/adapter.py`.
      Verify: test green.
- [x] 4.3 [unit] Write the test first: `execute()` attaches `result.baseline`, a raising
      baseline gives `status: error` while the run still returns, and `baseline_iterations=0`
      gives `None`. Then implement `_attach_baseline` as a module-level hook. Also move the
      trade-capture block out of `_persist_results` so `BacktestOrchestrator` stays ≤ 273
      statement lines. Verify: test green and `tests/unit/governance/test_size_caps.py` green.
- [x] 4.4 [unit/db] Write the model and repository tests first: `RunBaseline` round-trip,
      the unique `(backtest_run_id, part)` constraint, cascade on run delete, and the status
      check constraint. Then add `src/db/models/backtest.py::RunBaseline`, the repository
      methods and the Alembic migration (down_revision `c81e5a4d9f27`). Verify: tests green,
      `alembic upgrade head && alembic downgrade -1 && alembic upgrade head` clean, and a
      single head.
- [x] 4.5 [integration, `--forked`] Write the test first: a real engine run of
      `connors_rsi_mean_rev` on the test fixture bars persists a run with `run_baselines`
      rows. The reconciliation gap is under 1%, and a baseline save failure leaves the run and
      trades saved (savepoint). Then implement `_save_baseline`. Verify: `make test-integration`
      (targeted).
- [x] 4.6 Update `docs/agent/persistence.md` with the new table row and head line, and
      `docs/agent/architecture.md` with `src/core/baselines/`. Verify: the docs name the new
      head revision.

## 5. Presentation and CLI

- [x] 5.1 [unit] Write `tests/unit/cli/test_baseline_display.py` first: given a stored
      result dict, the Rich output contains one table per (part, variant), the Buy&Hold
      column, the p-values and the verdict lines. `not_supported`, `no_trades` and `error`
      each print a single explanatory line. Then implement `_baseline_display.py`.
      Verify: test green.
- [x] 5.2 [unit] Write the CLI test first (Click `CliRunner`, orchestrator stubbed):
      `--baseline-iterations 200`, `--baseline-seed 7` and `--holdout-start 2020-01-01` reach
      the request. `--no-baseline` sets iterations to 0 and prints no section.
      `--baseline-iterations 0` is refused with exit 2, pointing at `--no-baseline`. A
      holdout outside the window is refused with exit 2. Then add the `baseline_options`
      decorator and the call site, and move the `context_rows` block into the helpers so
      `run_backtest` stays ≤ 176. Verify: test green and the size-cap test green.
- [x] 5.3 [unit] Write the test first: `show <run_id>` prints the stored baseline section, and
      a run without one prints nothing extra. Then implement it. Verify: test green.
- [x] 5.4 [unit] Write the test in `tests/unit/mcp_server/` first: `run_view` includes
      `baseline` (a list of parts) and returns `null` for a run without rows.
      `REGISTERED_TOOLS` is unchanged. Then implement it. Verify: test green.
- [x] 5.5 Update the README backtest section and `docs/agent/` (a new
      `random-entry-baseline.md`: what is mirrored, the variants, how to read the verdict,
      limits) and add it to the architecture index. Verify: the documented commands run as
      written.

## 6. Integration checks and validation

- [x] 6.1 Run `make lint typecheck test-unit test-component` and the targeted
      `make test-integration`. `FROZEN_VIEWS` and `test_size_caps.py` must be green. Verify:
      all pass, with the output recorded in the PR.
- [x] 6.2 Validate on the RSI(2) SPY dip-buy: `backtest run --strategy connors_rsi_mean_rev
      --symbol SPY --timeframe 1-DAY` on the catalog that holds SPY daily (find it with the
      MCP `catalog_availability`), over the longest available window, with
      `--holdout-start` at the 70% point. Report, per part and variant: the strategy's
      percentile and p-values for PF, average trade and Sharpe, the verdicts, buy-and-hold,
      and the reconciliation gap. The gap must be under 1%. Verify: the numbers are pasted
      into the PR and the final summary.
- [x] 6.3 Reproducibility check: run 6.2 twice with the same seed and compare the stored
      `run_baselines.result` JSON. Verify: byte-identical.

## Workflow follow-up

- Code review (superpowers requesting-code-review), then PR to `main`.
- Archive the change with `/openspec-archive-change` once merged, so `openspec/specs/` gains
  `random-entry-baseline`.
