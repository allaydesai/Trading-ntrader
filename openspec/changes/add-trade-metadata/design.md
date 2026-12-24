# Design

## Context

See proposal.md for the why. Facts read from `origin/main` at `36ebf6f` that shape the approach:

- **Trade rows come from the positions report.** `save_trades_from_positions` builds one
  `trades` row per position from `trader.generate_positions_report()`: `trade_id =
  position_id`, `venue_order_id = opening_order_id` (a client order id despite the column
  name), `client_order_id = closing_order_id`. FX USD P&L already arrives as an optional
  mapping keyed by position id (`usd_pnls`), which is the pattern this change follows.
- **The backtest venue is `OmsType.HEDGING`** (`src/core/backtest_venue.py`), so every position
  has its own opening order.
- **Two backtest paths save trades, both best-effort.** `BacktestOrchestrator` calls the
  module-level `_save_trades`, and `MinimalBacktestRunner._persist_backtest_results` (used by
  CLI `reproduce`) calls `save_trades_from_positions` inside a savepoint. Both catch any
  exception during trade capture, log it and still report the run as saved. The live trade
  recorder writes the same table through `services/trade_record.py`. `run-multi`
  (`execute_multi`) persists no run or trade rows at all.
- **`reproduce` re-executes**, through `StrategyLoader`, only an allow-listed set of strategies
  (`sma_crossover`, `sma`, `mean_reversion`, `momentum`); it does not copy stored trades.
- **The ORM row is built from the DTO.** `TradeDB(**trade_data.model_dump(), ...)`, with the
  comment "every TradeCreate field is a column". `src.models.trade.Trade` (built on
  `TradeBase`) is what `GET /api/backtests/{backtest_id}/trades` (`TradeListResponse`)
  serialises; `GET /api/trades/{run_id}` returns chart markers (`TradesResponse`).
- **Size caps** (`tests/unit/governance/test_size_caps.py`), each exactly at its baseline:
  `BacktestPersistenceService` 260, `save_trades_from_positions` 121, `MinimalBacktestRunner`
  891, `MinimalBacktestRunner._persist_backtest_results` 95, `BacktestOrchestrator` 263 (the
  orchestrator's `_save_trades` is module-level, outside the class). Multi-line calls count
  every physical line.
- **Reads.** `get_trades` (`mcp_server/analysis/run_reads.py`) and the run export
  (`mcp_server/export.py`) select `TRADE_COLUMNS`; so does the paper path (`paper/reads.py`),
  which feeds `get_session` and the session trades CSV. The export writes the CSV with
  `csv.DictWriter` over `to_jsonable(trades)`.
- **`to_jsonable` turns `Decimal` into `float`**, and a dict cell in `DictWriter` would be
  written as a Python repr, not JSON.
- **SQLAlchemy's PostgreSQL `JSONB` defaults to `none_as_null=False`**, so a Python `None`
  bound to it is stored as JSON `null`, not SQL `NULL`.
- Postgres `JSONB` is already used (`config_snapshot`, equity curve points). Alembic single
  head: `5b2e8d1c7a94`.

## Goals / Non-Goals

**Goals:** any backtest strategy can attach a small JSON object to each trade; it is validated
before persistence, stored with the trade on both saving paths, read back through the research
server and the vault export exactly as written, and nothing else's output changes. A bad
annotation fails the run loudly; it never silently drops trades.

**Non-Goals:** a strategy that uses it; live/paper storage; web UI; querying inside the JSON;
new MCP tools; widening the `reproduce` allow-list.

## Decisions

### D1. A recorder that validates on write, exposed through an optional port

```python
# src/core/trade_annotations.py  (no Nautilus import)
class TradeAnnotations:
    """Per-strategy store; validates each annotation when it is recorded."""
    def record(self, opening_order_id: str, metadata: Mapping[str, Any]) -> None: ...
        # normalises (D2); raises AnnotationError on invalid content or a repeated id
    def snapshot(self) -> dict[str, dict[str, Any]]: ...

class TradeAnnotationSource(Protocol):
    def trade_annotations(self) -> Mapping[str, Mapping[str, Any]]: ...
        # key: str(client_order_id) of the order that opened the position
```

A strategy owns a `TradeAnnotations`, calls `record()` when it submits an entry order, and
returns `snapshot()` from `trade_annotations()`. An annotation for an order that never opens a
position (cancelled, rejected, unfilled at the end) matches no trade row and is ignored.

After the run, `collect_annotations(strategies) -> dict[str, dict]` gathers every strategy's
snapshot, **re-validates** each value with the same normaliser (the port does not trust the
strategy to have used the recorder), and refuses an opening order id given by two strategies.

**Order-id keys are validated too, before any persistence.** Each key must be a non-empty
`str` (a Nautilus `ClientOrderId` passed as-is is refused with its type named; strategies pass
`str(order.client_order_id)`), with no NUL or lone surrogate. `record()` applies the same
check. Duplicates are checked on these string keys. So the lookup inside the best-effort trade
capture only ever sees `str` keys and cannot raise there (a `TypeError` in the savepoint would
otherwise be swallowed and leave a "successful" run without trade rows).

The port is validated too: a `trade_annotations` attribute that is not callable, a call that
raises, or a result that is not a mapping (or `None`, meaning none) raises `AnnotationError`
naming the strategy class, so a malformed strategy fails the run like any other bad annotation.

A port rather than Nautilus order tags: tags are a list of strings on the order, so structured
values would have to be encoded into strings and joined back from the orders report.

### D2. Normalisation: exact decimals, finite numbers, JSONB-storable text

`normalize_metadata(value) -> dict[str, Any]`:

- The top level must be a mapping; every key at every level is a `str`. Lists and tuples become
  lists.
- **Strings and keys** must be valid Unicode (no lone surrogates) and must not contain NUL
  (`\u0000`), which Postgres `JSONB` cannot store.
- **`Decimal`** → a canonical string built from `Decimal.as_tuple()` (sign, digits, exponent):
  trailing zeros are stripped from the digit tuple and the plain (non-scientific) form is
  written, with no `normalize()`, `quantize()` or other context-dependent operation, so the
  string is exact whatever the active `decimal` context (`Decimal("1.10")` → `"1.1"`,
  `Decimal("1E+2")` → `"100"`). A value whose plain form would exceed 64 characters is refused
  rather than expanded. `to_jsonable` leaves strings alone, so reads return the same text.
- **`int`** within the signed 64-bit range is kept as a JSON number; outside it, refused (use a
  `Decimal`). `bool` is kept as a boolean.
- **`float`** is kept as a JSON number if finite and `abs(x) < 1e15`. JSONB stores numbers as
  `numeric` and expands exponents on read, so `1.2345678901234567e+20` would come back as an
  integer unequal to the float written; larger floats are refused (use a `Decimal`). Small
  magnitudes (`1e-05`) read back as the same float. NaN and ±infinity, as `float` or
  `Decimal`, are refused.
- `None` → JSON `null` inside the object; `datetime` → ISO 8601 string **as written**: an aware
  value keeps its own offset, a naive value gets none (no zone is assumed or converted), `NaT` and
  a `tzinfo` that raises are refused with the key path; any other type is refused.
- **Limits are enforced during the traversal, not after it:** nesting depth at most 32, a
  container already on the current path is refused as a cycle (no `RecursionError`), and the
  running size of the compact JSON (`sort_keys=True, separators=(",", ":")`) is counted as
  values are emitted, so the 16 KiB cap stops a `[previous, previous]` doubling graph before
  its expansion is built.
- Every refusal raises `AnnotationError` naming the key path (for example `flags.momentum`).
  Key segments are written with `ascii()`-style escaping (`\x00`, `\ud800`), so the message is
  plain ASCII and can always be stored in `backtest_runs.error_message` (PostgreSQL `text`
  rejects NUL; a lone surrogate cannot be encoded as UTF-8).

### D3. Failure semantics: validate before the best-effort boundary

Trade capture on both paths is best-effort by design (a failed insert must not take the run
and metrics down), and persistence as a whole is wrapped too: `_persist_results` catches every
exception, logs a warning and returns normally, and `MinimalBacktestRunner` has the same outer
catch around `_persist_backtest_results`. Annotation problems must not hide inside either
boundary, so:

- `collect_annotations` runs **immediately after `engine.run()`**, outside every persistence
  handler: in `BacktestOrchestrator.execute`, inside its existing outer `try` whose `except`
  already records a failed run (`_persist_failed`) and re-raises; in `MinimalBacktestRunner`,
  right after its `engine.run()` and before `_persist_backtest_results` is called. The
  collected mapping is then passed down as a plain argument.
- An `AnnotationError` therefore fails the run the way an engine error does (failed run
  recorded where persistence was requested, CLI non-zero exit, MCP job failed), with the key
  path in the error. Nothing in `_persist_results` / `_persist_backtest_results` raises it.
- Because the port is optional and a strategy can return a malformed `snapshot()` without
  using `record()`, the re-validation in `collect_annotations` is the guarantee, and both paths
  are tested with such a snapshot.
- Inside the best-effort block only already-validated objects reach the database, so a DB
  rejection caused by metadata content is not expected; the existing logging still applies to
  other failures.
- Integration tests prove that an invalid annotation on either path yields a failed run, not a
  successful run with missing trades.

### D4. Storage: a nullable JSONB column, SQL NULL when absent

`trades.trade_metadata`, declared `JSONB(none_as_null=True)`, nullable; migration
`ADD COLUMN`, no backfill, downgrade drops it. No index. The upgrade is a catalog-only change
in PostgreSQL (nullable, no default), so a large `trades` table is not rewritten; it skips a column
that already exists (a schema built with `create_all`) and the downgrade drops it only if present;
both are plain `IF [NOT] EXISTS` DDL, so offline `--sql` generation still works. The ORM column is
`deferred`, so the eager `BacktestRun.trades` loads other reads do never fetch annotations. The value is passed to `TradeDB(...)`
as an extra keyword (as `profit_loss` already is), **not** added to `TradeBase`/`TradeCreate`,
so `src.models.trade.Trade` and both REST trade endpoints keep their shape. A trade without an
annotation stores SQL `NULL` (tested with `trade_metadata IS NULL`); an annotation that is an
empty object stores `{}`. The live recorder never sets the column. The head pin in
`tests/unit/core/test_results_extractor.py` moves to the new revision in the same commit.

### D5. Both saving paths, and what `reproduce` guarantees

- `BacktestOrchestrator.execute`: `collect_annotations` after `engine.run()` (D3) →
  `_persist_results(..., annotations=...)` → `_save_trades(..., annotations=...)` →
  `save_trades_from_positions(..., usd_pnls=..., annotations=...)`.
- `MinimalBacktestRunner`: `collect_annotations` after its `engine.run()` →
  `_persist_backtest_results(..., annotations=...)` → the module-level `_capture_trades` (D6).
- **`reproduce` guarantee:** a re-executed run's trades carry the annotations generated by
  *that* execution; stored metadata is never copied from the original run. The CLI's
  allow-list is unchanged, so today the runner path is exercised by a runner-level test with an
  annotating test strategy; any strategy later added to the allow-list gets metadata without
  further work.
- `run-multi` persists no trades today, so it is untouched and out of scope.

### D6. Size-cap budget, done in one commit per module

Every module the hook touches is at baseline, so each extraction lands **in the same commit**
as the line it makes room for, and the baseline is lowered to the final measured value:

- `backtest_persistence.py`: extract the commission-parsing block of
  `save_trades_from_positions` into a module-level helper, then add the `annotations` argument
  and the lookup (`annotations.get(opening_order_id)`). `BacktestPersistenceService` and
  `save_trades_from_positions` end at or below 260 / 121.
- `backtest_runner.py`: move the trade-capture block of `_persist_backtest_results` (savepoint,
  `save_trades_from_positions` call, logging) into a module-level `_capture_trades` helper,
  following the orchestrator's `_save_trades` precedent recorded in `test_size_caps.py`, then
  pass `annotations` there. `MinimalBacktestRunner` and `_persist_backtest_results` end at or
  below 891 / 95.
- `backtest_orchestrator.py`: `BacktestOrchestrator` (263) is at baseline and now gains the
  collection call in `execute` and an argument through `_persist_results`. The same commit moves
  the post-run extraction steps of `execute` (extractor, results, baseline attach) into a
  module-level helper that also returns the collected annotations, so the class does not grow;
  its baseline is set to the final measured value.
- `backtest_runner.py`, method budget: `run_backtest_with_catalog_data` is at its exact
  baseline (118 executable lines), and moving `_capture_trades` frees class lines, not lines
  in that method. So the same commit extracts a block of that method (its post-run
  result-extraction steps) into a module-level helper that also calls `collect_annotations`,
  leaving the method at or below 118. The capture block measures 53 lines, over the 50-line
  function cap, so `_capture_trades` is split in two (the savepoint insert, and the count /
  failure logging), each under 50. Every touched method's baseline is set to its final
  measured value.

### D7. Reads: a separate column list for backtest reads

- `BACKTEST_TRADE_COLUMNS = (*TRADE_COLUMNS, "trade_metadata")` in `mcp_server/export.py`,
  used by `get_trades` and the run export only. `TRADE_COLUMNS` and the paper reads are
  unchanged, so `get_session` recent trades and the session trades CSV keep their keys.
- `get_trades` returns `trade_metadata` as a JSON object, or `null` when absent.
- In the run `<slug>.trades.csv` the cell is `json.dumps(value, sort_keys=True,
  separators=(",", ":"))`, so an absent value is the literal text `null` and every cell in the
  column parses with `json.loads`, in fully, partly or un-annotated runs alike. The encoding is
  applied before `DictWriter`. The run `<slug>.json` keeps its current fields.
- **Export memory bound.** Each annotation is capped at 16 KiB, so the export would otherwise
  load up to 200 runs of parsed objects. It loads the runs without their (eager) trades, reads `trade_metadata` as text, keeps the compact
  JSON text per trade (never the parsed object), streams CSV rows from a generator, and refuses with
  `export_too_large` when the runs' metadata (`octet_length(trade_metadata::text)`, summed in SQL before
  any trade row is loaded) exceeds `MAX_EXPORT_METADATA_BYTES` (32 MiB). `get_trades` is bounded
  by its page size (500).
- No new tool; `REGISTERED_TOOLS` unchanged.

## Risks / Trade-offs

- **Shared table with live sessions.** The column is nullable and nothing on the live path
  writes it; the risk is limited to the migration.
- **Free-form JSON.** No schema beyond D2. Strategies should include their own version key
  (`schema_version` is recommended in the docs, not enforced).
- **Row size.** Bounded by the 16 KiB cap; typical annotations are a few hundred bytes.
- **Failing a run on bad metadata** is stricter than today's best-effort trade capture. It is
  deliberate: a silently unannotated or trade-less run would corrupt log-first analysis.

## Migration Plan

One additive migration on head `5b2e8d1c7a94`, no backfill, reversible by dropping the column.
Existing runs read back with `trade_metadata: null`. `docs/agent/persistence.md` and the head
line in `CLAUDE.md` are updated.

## Open Questions

1. Should a later change add an MCP read that groups a run's trades by a metadata key
   (expectancy, win rate, count per group), or are `get_trades` and the CSV enough?
2. Is 16 KiB the right cap per annotation, and 64 characters for a decimal's plain form?
3. If `run-multi` ever persists trades, should it take the same hook?
