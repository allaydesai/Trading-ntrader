# AGENTS.md

All project guidance (commands, foundational rules, gotchas, conventions) lives in
[`CLAUDE.md`](CLAUDE.md). Read it first. This file adds the rules for reviewing pull requests.

## Code Review Rules

**What this is.** A Python backtester and IBKR paper-trading host on Nautilus Trader: bars go
IBKR/Kraken/CSV → Parquet catalog → `BacktestEngine` → PostgreSQL → web UI, CLI and research MCP
server. `src/core/live_*.py` drives a real paper account, so correctness beats speed.

**High-risk areas and the invariants a change must not break**
- *Paper-only gate* (`src/core/live_gate.py`, `live_account_gate.py`): a connection is allowed
  only if trading mode, port and account prefix (`PAPER_ACCOUNT_PREFIXES`) all say paper, and the
  account the gateway reports is checked again. Anything that loosens a check, defaults to live, or
  fails open on an unknown port or account is **critical**.
- *Order path* (`src/core/live_order_path.py`, `live_*`): no retry, backoff or resubmission;
  `submit_order` never sits in a loop or `except` (`test_order_path_has_no_retry.py`). Watch for
  duplicate orders on reconnect or restart, quantity sign and side, partial fills, stranded orders.
- *Guard lists and pinned constants* (`docs/agent/guard-lists.md`): adding, splitting or renaming
  a `src/core/live_*.py` / `src/cli/commands/live*.py` module must update `NODE_FACING_MODULES`,
  `STOP_PATH_MODULES`, `TestImportPurity.MODULES` and, for a new stdlib import,
  `_STDLIB_AND_FIRST_PARTY` in the same PR. A new emitted record name must join its
  `EMITTED_*_EVENTS` constant and its pin. Widening a port (`SessionRecordPort`) needs every
  hand-written test double updated.
- *Session state and seal* (`src/services/session_service.py`, `session_seal_service.py`): status
  changes only through `transition()` and `_LEGAL_TRANSITIONS`; a seal is one transaction.
  `runtime_flags["reconcile_withheld"]` is the only key carried across `-> running`.
- *Money, units, sizing* (`src/core/position_sizing.py`, `fee_models.py`, `*_costs.py`,
  `fx_rates.py`): `Decimal`, not float. Look for contract multipliers,
  FX quote-to-USD conversion, rounding direction (`ROUND_FLOOR` for whole contracts) and
  size precision versus `size_increment`.
- *Results and persistence* (`src/core/results_extractor.py`, `mark_to_market.py`,
  `src/services/backtest_persistence.py`): metrics must never store NaN or Infinity. An open
  position persists with a null exit. DB features update the async and sync repositories
  (`src/db/repositories/*` and `*_sync.py`) unless `docs/agent/persistence.md` lists an exception.
- *Migrations* (`alembic/versions/`): exactly one head; no data loss. Regime tables are
  append-only by trigger, and the migration's trigger SQL must equal the models'.
- *Time and look-ahead*: timestamps are stored in UTC; sessions, FX weeks and futures specs use
  `America/New_York`. Flag naive datetimes, bar open vs close mix-ups, and any decision that uses
  a bar or value before it is known. Ground-truth regime labels (`src/core/regimes/ground_truth`)
  may be read only by the files named in `test_regime_ground_truth_boundary.py`.
- *Nautilus lifecycle and secrets*: one `BacktestEngine` per run; logging only via
  `set_nautilus_log_guard()`; core never imports `src.core.strategies.custom.*` (a submodule).
  IBKR/Kraken/FMP settings come from env vars (`src/config.py`), never literals or logs.
- *Frozen views*: `src/api/**`, `templates/**`, `src/services/backtest_query.py` and
  `src/cli/commands/compare.py` are pinned by `FROZEN_VIEWS`. Flag any change there, and any
  manifest regeneration that does not cite a PO decision.

**Blocking vs nitpick.** Blocking: anything that can trade a live account, send a wrong-size,
wrong-side or duplicate order, lose or corrupt a persisted run, trade or session, break the
single Alembic head, add look-ahead to a backtest, or weaken a guard list or pin so that a test
can no longer fail. A behaviour change with no test is also blocking. Not blocking: style,
naming, wording, and anything ruff, mypy or `tests/unit/governance/test_size_caps.py` already
enforces. Note a size-cap overage only when it lacks a baseline entry with a reason.

**Ignore** (generated, vendored, history or data): `uv.lock`, `package-lock.json`,
`coverage.json`, `static/css/app.css` (Tailwind output), `static/vendor/**`, `ntrader.ipynb`,
`data/**` (sample CSVs and a test Parquet catalog), `tests/fixtures/**` data files,
`venue_exclusions.csv`, `venue_overrides.csv`, `test_data_import.csv`, `_bmad-output/**`,
`docs/archive/**`, `openspec/changes/archive/**`, `tests_archive/**`, `diagrams/`,
`docs/diagrams/`, and `src/core/strategies/custom/**` (submodule, reviewed in its own repo).
Size limits: any edit to `data/AAPL_1min.csv` (about 94 MB) exceeds the 5 MB diff limit, and a
bulk move of `_bmad-output/` or `docs/archive/` (about 140 files each) can exceed 300 files.

**Tests.** Every behaviour change needs a test that fails without it (TDD,
`docs/governance/development-principles.md`), in the right tier: unit = pure logic, no Nautilus;
component = test doubles; integration = real engine under `--forked`; e2e = full workflow. Flag
tests that cannot fail, and exact-set pins checked against a hand-written list, not the code.
