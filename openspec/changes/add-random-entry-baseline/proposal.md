# Proposal

## Why

A backtest's metrics are read in isolation today: a profit factor of 1.6 on SPY says nothing
about whether the entry signal adds anything over being long SPY at random times for the same
number of trades and the same holding periods. Trend-filtered dip-buys (RSI(2) above a 200-SMA)
are especially easy to over-credit, because "long SPY while it trends up" is profitable on its
own. A random-entry baseline that mirrors the strategy's trade count, holding periods, costs and
sizing turns every run into a test: does the signal beat chance, and at what percentile?

## What Changes

- New pure-numpy **random-entry baseline** (`src/core/baselines/`): from a finished run's
  closed trades, bars and cost settings, simulate N seeded Monte Carlo iterations (default
  1000) of random long entries with the same trade count, the same (holding period, entry
  notional) pairs drawn from the strategy's own trades, the same fill-price convention, and
  the same commission/slippage formula the engine charges.
- Two variants on every run: **random long** and **random long while the daily trend is up**
  (daily close > 200-day SMA at the decision bar).
- The strategy's own trades are re-simulated through the same pricing and metric code so the
  comparison is like for like; the gap against the engine's reported net P&L is reported, not
  hidden.
- Comparison per variant: strategy vs the baseline distribution (p5/p50/p95) on total return,
  CAGR, profit factor, win rate, avg trade, Sharpe, max drawdown and exposure; percentile rank;
  empirical p-values for PF, avg trade and Sharpe; a verdict line per variant
  ("Beats random at the 95th percentile on PF: YES/NO").
- Buy-and-hold on the same window, computed from the same bars and cost formula, as a second
  reference line.
- **On by default** in `BacktestOrchestrator.execute`, so the CLI `backtest run` and the
  research MCP worker both get it. New CLI flags on `backtest run`: `--baseline-iterations N`,
  `--no-baseline`, `--baseline-seed`, and `--holdout-start DATE` (reports in-sample and
  out-of-sample baselines separately within one run).
- Results saved in a new `run_baselines` table (one Alembic migration) and shown in the CLI
  results output, `ntrader show <run_id>`, and the MCP `get_run` payload (additive key).
- Equities in v1. Futures, FX and spot-crypto runs record a `not_supported` baseline with a
  reason instead of guessing their spread/fee-tier models.

## Out of scope

- Web UI. `src/api/**` and `templates/**` are pinned by `FROZEN_VIEWS`; adding a baseline panel
  needs a PO ruling and a separate change.
- Futures, FX and crypto cost mirroring (recorded as `not_supported`).
- Short-side or multi-instrument (`run-multi`) baselines: `run-multi` is not touched; a
  strategy with short trades gets a long-only baseline over its long trades and the report
  says how many short trades were excluded.
- Changing any existing metric definition or strategy logic. The baseline computes its own
  metrics side by side; `performance_metrics` columns and their meaning are unchanged.
- Making the baseline a scorecard gate (G-rows) in research studies.

## Capabilities

### New Capabilities

- `random-entry-baseline`: the seeded random-entry Monte Carlo that mirrors a run, its
  comparison statistics and verdicts, its defaults and CLI controls, and how it is stored
  and shown.

### Modified Capabilities

(none)

## Impact

- **Interfaces crossed:**
  - CLI flags on `backtest run`: `--baseline-iterations`, `--no-baseline`, `--baseline-seed`,
    `--holdout-start` (new; exit codes unchanged).
  - DB schema: new `run_baselines` table, migration on top of head `c81e5a4d9f27`
    (`docs/agent/persistence.md` table list and head line updated).
  - MCP tool contract: `get_run` gains an additive `baseline` key; no tool added, so
    `REGISTERED_TOOLS` is unchanged.
  - `BacktestRequest` gains baseline fields that are **excluded from the config hash**
    (a run's identity must not change because its baseline was sized differently).
- **Guard lists / pinned constants:** `FROZEN_VIEWS` (untouched by design; verified green);
  `tests/unit/governance/test_size_caps.py` (new modules must land under the caps;
  `backtest_orchestrator.py` 631 lines, `backtest.py` 712 and `_backtest_helpers.py` 846 are
  already large, so the hook is a single call and the rendering lives in a new module).
  No live-path module is touched.
- **Code:** new `src/core/baselines/` package; small hooks in `backtest_orchestrator.py`,
  `cli/commands/backtest.py`, `cli/commands/show.py`, `mcp_server/runs.py`; new DB model +
  repository + migration; docs (`docs/agent/`, README backtest section).
- **Runtime:** ~1 s added per run at N=1000 on 20 years of daily SPY (target, enforced by a
  test); sweeps in the MCP run it per trial.
