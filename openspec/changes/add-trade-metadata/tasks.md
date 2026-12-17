# Tasks

Every code task starts with its failing test (Red → Green → Refactor). The tier is named in
brackets; `[docs]` marks a docs-only task. No live-path module is touched, so no
live-verification task is needed.

## 1. Port and normalisation (`src/core/trade_annotations.py`)

- [ ] 1.1 [unit] Write `tests/unit/core/test_trade_annotations.py` first for
      `normalize_metadata`: `Decimal("1.10")` becomes `"1.1"` and `Decimal("1E+2")` becomes
      `"100"`; floats, ints, bools, strings and None pass through; nested mappings and lists are
      normalised; a `datetime` becomes ISO 8601; NaN and ±infinity (float and `Decimal`) are
      refused with the key path named; a non-string key and an unsupported type are refused;
      compact JSON over 16 KiB is refused. Then implement.
- [ ] 1.2 [unit] Extend the test for `strategy_annotations(strategies)`: strategies without
      the port contribute nothing; two strategies giving the same opening order id are refused;
      every value is normalised. Then implement the protocol and helper (no Nautilus import;
      the test asserts the module imports none).

## 2. Size-cap budget

- [ ] 2.1 [unit] Extract the commission-parsing block of `save_trades_from_positions` into a
      module-level helper, with behaviour pinned by the existing persistence tests (add a
      focused unit test for the helper first). Lower the `BacktestPersistenceService` (260)
      and `save_trades_from_positions` (121) baselines in `test_size_caps.py` in the same
      commit. Verify: `test_size_caps.py` green.

## 3. Storage and both saving paths

- [ ] 3.1 [unit] Write the failing test: `save_trades_from_positions(..., annotations=...)`
      sets `trade_metadata` on the row whose `opening_order_id` matches, leaves the others
      NULL, and behaves as before when `annotations` is omitted. Then add the ORM column
      (passed to `TradeDB(...)` directly, not via `TradeBase`/`TradeCreate`) and the lookup.
- [ ] 3.2 [integration, `--forked`] Write the failing test: a stub strategy implementing
      `TradeAnnotationSource` runs through `BacktestOrchestrator.execute` and through
      `MinimalBacktestRunner` (the `reproduce` path); each persisted trade's
      `trade_metadata` equals its normalised annotation, `Decimal` values read back as the
      exact strings written, and a strategy without the port persists NULL. Then add the
      migration on head `5b2e8d1c7a94` and the one-argument hook in both paths. Move the head
      pin in `tests/unit/core/test_results_extractor.py` to the new revision. Verify
      `alembic upgrade head` and `alembic downgrade -1`.

## 4. Reads

- [ ] 4.1 [unit] Write the failing test: `get_trades` rows carry `trade_metadata` (an object,
      or null for an older run); the run `<slug>.trades.csv` has a `trade_metadata` column
      whose cell parses with `json.loads` and is key-sorted and compact; `get_session` recent
      trades and the session trades CSV keep exactly their current keys; the `/api/trades`
      JSON keys are unchanged; `REGISTERED_TOOLS` is unchanged. Then add
      `BACKTEST_TRADE_COLUMNS` and the CSV cell encoding.

## 5. Guards and docs

- [ ] 5.1 [unit] Run `tests/unit/governance/test_size_caps.py` and the `FROZEN_VIEWS` test:
      green, baselines only shrunk, no manifest change.
- [ ] 5.2 [docs] Update `docs/agent/persistence.md` (table list and head line), the Alembic
      head in `CLAUDE.md`, and the README / `docs/agent/` section on writing strategies with
      how to implement `TradeAnnotationSource` (recommend a `schema_version` key).
