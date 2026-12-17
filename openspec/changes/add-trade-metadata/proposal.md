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

- **New optional strategy port** `TradeAnnotationSource` (`src/core/trade_annotations.py`): a
  strategy may expose `trade_annotations() -> Mapping[str, Mapping[str, Any]]`, keyed by the
  client order id of each position's opening order. Strategies that don't implement it are
  unaffected.
- **Normalisation before storage**: annotation values must be JSON-safe. `Decimal` values are
  stored as canonical decimal strings (no float drift); NaN and ±infinity (float or `Decimal`)
  are refused; keys must be strings; one annotation is capped at 16 KiB of compact JSON.
- **New column** `trades.trade_metadata` (JSONB, nullable), one Alembic migration, no backfill.
- **Both backtest trade-saving paths** write it: `BacktestOrchestrator` (CLI `backtest run`, MCP
  worker) and `MinimalBacktestRunner` (CLI `reproduce`). Both collect annotations through one
  shared helper and pass them to `save_trades_from_positions(..., annotations=...)`.
- **Size-cap budget**: `save_trades_from_positions` and its class sit exactly at their
  size-cap baselines, so the same change first extracts the commission-parsing block into a
  helper and lowers both baselines.
- **Reads**: the MCP `get_trades` rows and the vault run `<slug>.trades.csv` export gain a
  `trade_metadata` field (null when absent; compact, key-sorted JSON text in the CSV). They use
  a new `BACKTEST_TRADE_COLUMNS`. Paper-session reads and the `/api/trades` REST JSON are
  unchanged.

## Out of scope

- Any strategy that annotates trades. This change adds the storage and the port; strategies
  opt in separately. Tests use a stub strategy.
- Live and paper sessions: the live trade recorder leaves the column NULL and no
  `src/core/live_*` or `src/cli/commands/live*` module is touched.
- Web UI. `src/api/**` and `templates/**` are pinned by `FROZEN_VIEWS`; the web trades table and
  the `/api/trades` JSON do not change.
- New MCP tools (for example a group-by read). `get_trades` and the export are enough for v1.
- Indexing or querying inside the JSON column.
- `run-multi` / `execute_multi`: not touched; its trades persist with NULL metadata.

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
  - `tests/unit/governance/test_size_caps.py`: `BacktestPersistenceService` (260) and
    `save_trades_from_positions` (121) are at baseline; both baselines shrink after the
    helper extraction. `backtest_orchestrator.py` and `backtest_runner.py` gain one argument
    each and must not grow past their entries.
  - `TRADE_COLUMNS` (`src/mcp_server/export.py`) is shared with the paper reads
    (`paper/reads.py` → `get_session` recent trades and the session trades CSV), so it is left
    unchanged; `BACKTEST_TRADE_COLUMNS` is new.
  - `FROZEN_VIEWS`: untouched by design.
  - No live-path module is touched, so no live guard list changes.
- **Code:** new `src/core/trade_annotations.py`; small hooks in `backtest_orchestrator.py`,
  `backtest_runner.py`, `services/backtest_persistence.py`, `db/models/trade.py`,
  `mcp_server/export.py`, `mcp_server/analysis/run_reads.py`; one migration; docs.
