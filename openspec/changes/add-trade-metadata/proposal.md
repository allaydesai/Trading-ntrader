# Proposal

## Why

A backtest stores what each trade did (prices, quantity, P&L, holding time) but not why the
strategy took it. Strategies should be able to attach per-trade metadata (for example setup
type, confluence flags or scores) for log-first analysis: run a base strategy once with every
candidate filter recorded on each trade, then answer "does this filter matter?" by grouping one
stored trade set, instead of running a counted backtest per filter. A filter is promoted into
the strategy, and confirmed as a counted study trial, only after that read says it matters.
NTrader has nowhere to keep such data today: the `trades` table has no metadata column.

## What Changes

- **New optional strategy port** `TradeAnnotationSource` and a validating recorder
  `TradeAnnotations` (`src/core/trade_annotations.py`): a strategy records a metadata object
  under the client order id of each position's opening order. Strategies that don't implement
  the port are unaffected.
- **Normalisation before storage**: `Decimal` values become exact canonical decimal strings
  built from their digits and exponent (no float drift, independent of the decimal context);
  NaN and ±infinity, NUL characters, invalid Unicode, out-of-range integers and unsupported
  types, floats of magnitude 1e15 or more, cycles and nesting deeper than 32 are refused with an
  ASCII-escaped key path named; one annotation is capped at 16 KiB, enforced during traversal.
  Order-id keys must be strings, checked before persistence.
- **Fail loudly**: annotations are validated when recorded and again after the run, before the
  best-effort trade-capture step, so a bad annotation fails the run instead of silently
  dropping its trades.
- **New column** `trades.trade_metadata` (`JSONB(none_as_null=True)`, nullable: SQL `NULL` when
  absent), one Alembic migration, no backfill.
- **Both backtest trade-saving paths** write it: `BacktestOrchestrator` (CLI `backtest run`, MCP
  worker) and `MinimalBacktestRunner` (CLI `reproduce`, which re-executes and so stores the
  annotations of the new execution). Both collect annotations through one shared helper and
  pass them to `save_trades_from_positions(..., annotations=...)`.
- **Size-cap budget**: `save_trades_from_positions`, `BacktestPersistenceService`,
  `MinimalBacktestRunner` and `_persist_backtest_results` are all at their baselines, so each
  touched module gets an extraction (commission parsing; the runner's trade-capture block) in
  the same commit as the hook, and its baselines are lowered to the final values.
- **Reads**: the MCP `get_trades` rows and the vault run `<slug>.trades.csv` export gain a
  `trade_metadata` field (null when absent; compact, key-sorted JSON text in the CSV, `null`
  when absent). They use a new `BACKTEST_TRADE_COLUMNS`. Paper-session reads and both REST
  trade endpoints (`/api/trades/{run_id}`, `/api/backtests/{backtest_id}/trades`) are
  unchanged.

## Out of scope

- Any strategy that annotates trades. This change adds the storage and the port; strategies
  opt in separately. Tests use a stub strategy.
- Live and paper sessions: the live trade recorder leaves the column NULL and no
  `src/core/live_*` or `src/cli/commands/live*` module is touched.
- Web UI. `src/api/**` and `templates/**` are pinned by `FROZEN_VIEWS`; the web trades table and
  the REST trade responses do not change.
- New MCP tools (for example a group-by read). `get_trades` and the export are enough for v1.
- Indexing or querying inside the JSON column.
- `run-multi` / `execute_multi`: it persists no run or trade rows today, so it is untouched.
- Widening the `reproduce` strategy allow-list.

## Capabilities

### New Capabilities

- `trade-metadata`: the annotation port, normalisation rules, storage with each backtest
  trade on both saving paths, and the MCP / CSV reads, with paper and REST reads unchanged.

### Modified Capabilities

(none: no existing spec covers trades persistence or the research server's trade reads)

## Impact

- **Interfaces crossed:**
  - **DB schema:** `trades.trade_metadata JSONB NULL`, migration on top of the current single
    head `5b2e8d1c7a94`. `docs/agent/persistence.md` (table list and head line) and the head
    line in `CLAUDE.md` are updated.
  - **MCP tool contract:** `get_trades` rows gain an additive `trade_metadata` key; no tool is
    added or removed, so `REGISTERED_TOOLS` is unchanged.
  - **Vault export format:** the run `<slug>.trades.csv` gains a `trade_metadata` column.
  - **Strategy port (new, optional):** `TradeAnnotationSource`.
  - **Persistence service signature:** `save_trades_from_positions` gains an optional
    `annotations` argument (default `None`, so other callers are unchanged).
- **Guard lists / pinned constants:**
  - Alembic head pin: `tests/unit/core/test_results_extractor.py` asserts the single head
    `5b2e8d1c7a94`; it moves to the new revision in the migration commit.
  - `tests/unit/governance/test_size_caps.py`: `BacktestPersistenceService` (260),
    `save_trades_from_positions` (121), `MinimalBacktestRunner` (891) and
    `_persist_backtest_results` (95) are at baseline; each is set to its final measured value
    (never higher) in the commit that extracts and hooks. `BacktestOrchestrator` (263) must not
    grow; its `_save_trades` is module-level.
  - `TRADE_COLUMNS` (`src/mcp_server/export.py`) is shared with the paper reads
    (`paper/reads.py` → `get_session` recent trades and the session trades CSV), so it is left
    unchanged; `BACKTEST_TRADE_COLUMNS` is new.
  - `FROZEN_VIEWS`: untouched by design.
  - No live-path module is touched, so no live guard list changes.
- **Code:** new `src/core/trade_annotations.py`; small hooks in `backtest_orchestrator.py`,
  `backtest_runner.py` (new `_capture_trades` helper), `services/backtest_persistence.py`,
  `db/models/trade.py`, `mcp_server/export.py`, `mcp_server/analysis/run_reads.py`; one
  migration; docs.
