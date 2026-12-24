# Per-trade metadata

A backtest strategy can attach a small JSON object to each trade it opens (a setup type, filter
flags, a score) so one stored trade set can be grouped afterwards ("does this filter matter?")
instead of running a counted backtest per filter. Spec: `openspec/changes/add-trade-metadata/`.

## Writing a strategy that annotates

```python
from src.core.trade_annotations import TradeAnnotations

class MyStrategy(Strategy):
    def __init__(self, config):
        super().__init__(config)
        self._annotations = TradeAnnotations()

    def _enter(self, signal):
        order = self.order_factory.market(...)
        self.submit_order(order)
        # Key: str(client_order_id) of the order that OPENS the position.
        self._annotations.record(
            str(order.client_order_id),
            {"schema_version": 1, "signal_score": signal.score, "regime": "trend"},
        )

    def trade_annotations(self):  # the optional TradeAnnotationSource port
        return self._annotations.snapshot()
```

A strategy without `trade_annotations()` is unaffected. Include your own `schema_version` key
(recommended, not enforced). An annotation for an order that never opens a position
(cancelled, rejected, unfilled) matches no trade and is ignored.

## What is stored

`trades.trade_metadata` is a nullable `JSONB(none_as_null=True)` column: SQL `NULL` when a trade
has no annotation (older runs, strategies without the port, live and paper trades), `{}` when
the strategy recorded an empty object. It is written by both backtest saving paths
(`BacktestOrchestrator` and `MinimalBacktestRunner`, which `reproduce` uses; a reproduced run
stores the annotations of its own execution, never a copy). The live recorder never sets it.

Values are normalised by `normalize_metadata` before storage:

- `Decimal` becomes an exact plain string from its digits and exponent (`Decimal("1.10")` →
  `"1.1"`), whatever the active `decimal` context. A plain form over 64 characters is refused.
- `int` must fit a signed 64-bit integer; `float` must be finite with `abs(x) < 1e15`
  (JSONB stores numbers as `numeric`). Use a `Decimal` otherwise.
- `datetime` becomes ISO 8601 **as written**: an aware value keeps its own offset, a naive value
  gets none (no zone is guessed or converted). `NaT` is refused. Prefer timezone-aware values.
- Keys are `str`; strings and keys may not contain NUL or lone surrogates; tuples become lists.
- Refused with the key path named (`flags.momentum`, `tags[1]`): NaN/infinity, unsupported
  types, cycles, nesting deeper than 32, and an annotation over 16 KiB of compact JSON (checked
  while the value is walked, so a `[x, x]` doubling graph is stopped early).

Error messages are plain ASCII, free of NUL and at most about 1000 characters, so they can always
be stored in `backtest_runs.error_message`. `AnnotationError` makes any message storage-safe itself,
so one a strategy raises directly is covered too.

## Invalid annotations fail the run

`collect_annotations` runs right after `engine.run()`, outside the best-effort trade capture, and
validates every strategy's snapshot again (the port does not trust the recorder). An invalid
value, a non-`str` order-id key (pass `str(order.client_order_id)`, not the object), a snapshot
that is not a mapping or raises, or one order id given by two strategies raises
`AnnotationError`: the run is recorded as failed with the path in its error, never as a
successful run with trades missing.

## Reading it back

- MCP `get_trades`: each row has `trade_metadata` (object, `{}` or `null`).
- Vault run export `<slug>.trades.csv`: a `trade_metadata` column; every cell is compact,
  key-sorted JSON text (`null` when absent) and parses with `json.loads`.
- `BACKTEST_TRADE_COLUMNS` (`src/mcp_server/export.py`) is `TRADE_COLUMNS` plus the field.
  `TRADE_COLUMNS` is shared with the paper-session reads and is unchanged; both REST trade
  endpoints are unchanged (the field is not on `TradeBase`/`TradeCreate`).
- **Export memory bound**: the export loads runs *without* their trades (`BacktestRun.trades` is
  an eager relationship), reads each trade's metadata as text, keeps compact JSON text (not
  parsed objects, non-ASCII left as UTF-8 so it is no bigger than the stored JSONB) and streams CSV
  rows. It refuses (`export_too_large`) when the runs' metadata exceeds
  `MAX_EXPORT_METADATA_BYTES` (32 MiB, measured with `octet_length`), checked in SQL before any
  trade row is loaded; export fewer runs per call, or page one run with `get_trades` (500 rows a
  page).
- A paper-session export that also exports its compare-to run checks that run's budget
  (`check_runs_metadata`) before writing any session file, so a refusal leaves nothing behind.
- `Trade.trade_metadata` is a *deferred* column: every read that eager-loads a run's trades
  (`get_run`, comparisons, the web UI) skips the field. Only `get_trades` (`undefer`) and the
  export select it.
- Reading metadata never changes a study's trial count or budget.

## Upgrading an existing database

Revision `e4a1b7c3d9f2` adds the column: nullable, no default, no backfill, no index. In
PostgreSQL that is a catalog-only change, so a large `trades` table is not rewritten and
existing rows read back as `NULL`. It is `ADD COLUMN IF NOT EXISTS` / `DROP COLUMN IF EXISTS`:
an existing column is skipped, either direction can be re-run, and `alembic upgrade --sql`
(offline mode) still renders it. **Apply it before this
revision is deployed anywhere trades are written:** both `insert_trade_if_absent` implementations
enumerate the model's columns, so a deployment without the column would fail paper trade inserts.
