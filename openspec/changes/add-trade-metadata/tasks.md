# Tasks

Every code task starts with its failing test (Red → Green → Refactor). The tier is named in
brackets; `[docs]` marks a docs-only task. No live-path module is touched, so no
live-verification task is needed.

## 1. Recorder, port and normalisation (`src/core/trade_annotations.py`)

- [ ] 1.1 [unit] Write `tests/unit/core/test_trade_annotations.py` first for
      `normalize_metadata`: `Decimal("1.10")` → `"1.1"`, `Decimal("1E+2")` → `"100"`, a
      30-significant-digit `Decimal` keeps every digit under a `localcontext(prec=10)`, a
      decimal whose plain form exceeds 64 characters is refused; finite floats, 64-bit ints,
      bools, strings and None pass through; out-of-range ints and floats with `abs(x) >= 1e15`
      are refused; nested mappings and lists are normalised; `datetime` → ISO 8601; NaN and
      ±infinity (float and `Decimal`), NUL in a string or key, a lone surrogate, a non-string
      key, an unsupported type and compact JSON over 16 KiB are refused with the key path
      named; a self-referential list, nesting deeper than 32 and a `[previous, previous]`
      doubling graph are refused without `RecursionError` or building the expansion; a key
      containing NUL or a lone surrogate gives a pure-ASCII, escaped key path. Then implement.
- [ ] 1.2 [unit] Extend the test for `TradeAnnotations.record` / `snapshot` (validates on
      record, refuses a repeated opening order id) and `collect_annotations(strategies)`
      (strategies without the port contribute nothing; values are re-validated; one id from two
      strategies is refused with the id named; a non-`str` order-id key, such as a Nautilus
      `ClientOrderId` object, an empty key or a key with NUL is refused by both `record` and
      `collect_annotations` before any persistence). Assert the module imports no Nautilus module.
      Then implement.

## 2. Persistence service (one commit: extraction, lookup, baselines)

- [ ] 2.1 [unit] Write the failing tests first: a focused test for the extracted
      commission-parsing helper (behaviour also pinned by the existing persistence tests), and
      a test that `save_trades_from_positions(..., annotations=...)` sets `trade_metadata` on
      the row whose `opening_order_id` matches, leaves others unset, keeps `{}` as `{}`, and
      behaves as before when `annotations` is omitted. Then extract the helper, add the ORM
      column (`JSONB(none_as_null=True)`, passed to `TradeDB(...)` directly, not via
      `TradeBase`/`TradeCreate`) **together with its migration on head `5b2e8d1c7a94` in the
      same commit** (both `insert_trade_if_absent` implementations enumerate
      `Trade.__table__.columns`, so a column without its migration breaks paper trade inserts),
      move the head pin in `tests/unit/core/test_results_extractor.py`, and set the
      `BacktestPersistenceService` and `save_trades_from_positions` baselines to the final
      measured values (≤ 260 / ≤ 121). Verify: `alembic upgrade head`, `alembic downgrade -1`,
      a paper-trade insert on the migrated schema, and `test_size_caps.py` green. The migration
      must be applied before this revision is deployed anywhere paper trades are written.

## 3. Migration and both saving paths

- [ ] 3.1 [unit] Runner budget, one commit: write a test pinning the behaviour of the runner's
      trade capture (savepoint, failure contained, count logged), then move that block of
      `_persist_backtest_results` into module-level helpers taking `annotations`, split so
      each is under the 50-line function cap (the block measures 53), extract the post-run
      result steps of `run_backtest_with_catalog_data` into a module-level helper so that
      method stays ≤ 118 after the collection call is added, and set the
      `MinimalBacktestRunner`, `_persist_backtest_results` and `run_backtest_with_catalog_data`
      baselines to the final measured values (≤ 891 / ≤ 95 / ≤ 118), with a one-line reason
      comment as for `_save_trades`.
- [ ] 3.2 [integration, `--forked`] Write the failing test: a stub strategy using
      `TradeAnnotations` runs through `BacktestOrchestrator.execute` and through
      `MinimalBacktestRunner`; each persisted trade's `trade_metadata` equals its normalised
      annotation, `Decimal` values read back as the exact strings written, an unannotated
      trade satisfies `trade_metadata IS NULL` in SQL, a cancelled entry's annotation is
      ignored, a strategy without the port persists NULL, and a float such as `1e-05` and
      `123456.789` reads back equal through PostgreSQL, `get_trades` and the CSV. Then add the
      `collect_annotations` call immediately after `engine.run()` on both
      paths (outside `_persist_results` / `_persist_backtest_results` and their catch-alls),
      and the `annotations` argument; move `execute`'s post-run extraction steps into a
      module-level helper in the same commit so `BacktestOrchestrator` stays ≤ 263.
- [ ] 3.3 [integration, `--forked`] Write the failing test: a strategy whose `snapshot()` is
      malformed (bypassing `record()`) makes the run fail on both paths (`execute` raises after
      recording a failed run; CLI non-zero exit; failed MCP job) with the key path in the
      error, never a successful run with missing trades. A key containing NUL still records the
      failed run, with an escaped key path in `error_message`. Then implement the failure
      handling.
      Both scoped paths register exactly one strategy, so the two-strategy id collision is
      tested at the `collect_annotations` boundary only (task 1.2).

## 4. Reads

- [ ] 4.1 [unit] Write the failing test with a mixed run (one annotated trade, one
      unannotated, one `{}`): `get_trades` returns the object, `null` and `{}`; the run
      `<slug>.trades.csv` `trade_metadata` cells are the compact key-sorted JSON, `null` and
      `{}`, and every cell parses with `json.loads`; an older run returns `null` with all other
      fields unchanged. Then add `BACKTEST_TRADE_COLUMNS` and the CSV cell encoding.
- [ ] 4.2 [unit] Write the failing test that pins the response keys of `get_session` recent
      trades, the session trades CSV header, `GET /api/trades/{run_id}` and
      `GET /api/backtests/{backtest_id}/trades` as they are on `origin/main`, and that
      `REGISTERED_TOOLS` is unchanged. It must pass after 4.1 with no change to those reads.
- [ ] 4.3 [unit] Write the test: a study's trial count and remaining budget are unchanged after
      `get_trades` and `export_results` on one of its runs.

## 5. Guards and docs

- [ ] 5.1 [unit] Run `tests/unit/governance/test_size_caps.py` and the `FROZEN_VIEWS` test:
      green, baselines only shrunk, no manifest change.
- [ ] 5.2 [docs] Update `docs/agent/persistence.md` (table list and head line), the Alembic
      head in `CLAUDE.md`, and the README / `docs/agent/` section on writing strategies with
      how to use `TradeAnnotations` (recommend a `schema_version` key).
