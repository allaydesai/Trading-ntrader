# Design

## Context

See proposal.md for the why. Facts read from `origin/main` at `36ebf6f` that shape the approach:

- **Trade rows come from the positions report.** `save_trades_from_positions` builds one
  `trades` row per position from `trader.generate_positions_report()`: `trade_id =
  position_id`, `venue_order_id = opening_order_id` (a client order id despite the column
  name), `client_order_id = closing_order_id`. FX USD P&L already arrives as an optional
  mapping keyed by position id (`usd_pnls`), which is the pattern this change follows.
- **The backtest venue is `OmsType.HEDGING`**, so every position has its own opening order and
  keying by the opening order's client order id is unambiguous.
- **Two backtest paths save trades.** `BacktestOrchestrator.execute` (CLI `backtest run`, MCP
  worker) and `MinimalBacktestRunner._persist_backtest_results` (CLI `reproduce`). The live
  trade recorder writes the same table through `services/trade_record.py`.
- **The ORM row is built from the DTO.** `TradeDB(**trade_data.model_dump(), ...)`, with the
  comment "every TradeCreate field is a column". `src.models.trade.Trade` (built on
  `TradeBase`) is what `src/api/rest/trades.py` serialises, so a field added to `TradeBase`
  would change the `/api/trades` JSON.
- **Size caps.** `BacktestPersistenceService` measures 260 and `save_trades_from_positions` 121,
  both exactly at their baselines in `tests/unit/governance/test_size_caps.py`.
- **Reads.** `get_trades` (`mcp_server/analysis/run_reads.py`) and the run export
  (`mcp_server/export.py`) select `TRADE_COLUMNS`; so does the paper path (`paper/reads.py`),
  which feeds `get_session` and the session trades CSV. The export writes the CSV with
  `csv.DictWriter` over `to_jsonable(trades)`.
- **`to_jsonable` turns `Decimal` into `float`**, and a dict cell in `DictWriter` would be
  written as a Python repr, not JSON.
- Postgres with `JSONB` is already used (`config_snapshot`, equity curve points). Alembic single
  head: `5b2e8d1c7a94`.

## Goals / Non-Goals

**Goals:** any backtest strategy can attach a small JSON object to each trade; it is stored
with the trade on every backtest path, read back through the research server and the vault
export exactly as written, and nothing else's output changes.

**Non-Goals:** a strategy that uses it; live/paper storage; web UI; querying inside the JSON;
new MCP tools.

## Decisions

### D1. An optional strategy port keyed by the opening order

```python
# src/core/trade_annotations.py  (no Nautilus import)
class TradeAnnotationSource(Protocol):
    def trade_annotations(self) -> Mapping[str, Mapping[str, Any]]: ...
        # key: str(client_order_id) of the order that opened the position
```

A strategy records an annotation when it submits an entry order, under that order's client
order id. After the run a helper collects them:

```python
def strategy_annotations(strategies: Iterable[object]) -> dict[str, dict[str, Any]]:
    """Normalised annotations from every strategy implementing the port; duplicates refused."""
```

Both saving paths call it with the engine's strategies and pass the result to
`save_trades_from_positions(..., annotations=...)`, which looks each row up by
`opening_order_id`. A row with no annotation gets NULL. A port rather than Nautilus order
tags: tags are a list of strings on the order, so structured values would have to be encoded
into strings and joined back from the orders report.

*Alternative:* key by position id. Position ids are assigned by the engine after the order
fills, so the strategy would have to record them in `on_position_opened`; the opening order id
is known at submit time, which is when the strategy has the context to record.

### D2. Normalisation: Decimal-safe and finite

`normalize_metadata(value) -> dict[str, Any]` runs once per annotation, in the strategy's
process, before storage:

- The top level must be a mapping with `str` keys; nested mappings likewise. Lists and tuples
  become lists.
- `Decimal` → canonical string `format(d.normalize(), "f")` (the canonicalisation
  `services/provenance.py` already uses), so `Decimal("1.10")` is stored as `"1.1"` exactly and
  never passes through a float. `to_jsonable` leaves strings alone, so reads return the same
  text.
- `float` and `int` are kept as JSON numbers; `bool`, `str`, `None` as is. `datetime` → ISO
  8601 string; any other type is refused.
- NaN and ±infinity, as `float` or `Decimal`, are refused with an error naming the key path.
- The compact JSON (`sort_keys=True, separators=(",", ":")`) must be at most 16 KiB; larger is
  refused. The cap keeps one run's trades readable in a `get_trades` page.

Refusal raises in the strategy when it records the annotation (the helper also re-checks), so
a bad value fails loudly at the bar that produced it, not at persistence time.

### D3. Storage: a nullable JSONB column, passed to the ORM directly

`trades.trade_metadata JSONB NULL`; migration `ADD COLUMN`, no backfill, downgrade drops it.
No index. The value is passed to `TradeDB(...)` as an extra keyword (as `profit_loss` already
is), **not** added to `TradeBase`/`TradeCreate`, so `src.models.trade.Trade` and the
`/api/trades` REST JSON keep their shape. The live recorder never sets it. The head pin in
`tests/unit/core/test_results_extractor.py` moves to the new revision in the same commit.

### D4. Both saving paths

- `BacktestOrchestrator` → `save_trades_from_positions(..., usd_pnls=..., annotations=...)`.
- `MinimalBacktestRunner._persist_backtest_results` → the same call with `annotations=...`, so
  `reproduce` keeps a run's metadata.
- `execute_multi` / `run-multi`: not touched (NULL metadata), stated in the proposal.

### D5. Size-cap budget

`save_trades_from_positions` (121) and `BacktestPersistenceService` (260) are at baseline, so
any added body line fails the ratchet. The first task extracts the commission-parsing block of
`save_trades_from_positions` into a module-level helper, pinned by the existing persistence
tests, and lowers both baselines. The lookup (`annotations.get(opening_order_id)`) is then
added within the freed budget. The orchestrator and runner each gain one keyword argument.

### D6. Reads: a separate column list for backtest reads

- `BACKTEST_TRADE_COLUMNS = (*TRADE_COLUMNS, "trade_metadata")` in `mcp_server/export.py`,
  used by `get_trades` and the run export only. `TRADE_COLUMNS` and the paper reads are
  unchanged, so `get_session` recent trades and the session trades CSV keep their keys.
- `get_trades` returns `trade_metadata` as a JSON object (null when absent).
- In the run `<slug>.trades.csv`, the cell is `json.dumps(value, sort_keys=True,
  separators=(",", ":"))` (empty when null), applied before `DictWriter`, so it parses with
  `json.loads`. The run `<slug>.json` keeps its current fields.
- No new tool; `REGISTERED_TOOLS` unchanged.

## Risks / Trade-offs

- **Shared table with live sessions.** The column is nullable and nothing on the live path
  writes it; the risk is limited to the migration.
- **Free-form JSON.** No schema beyond the normalisation rules. Strategies should include a
  version key of their own (`schema_version` is recommended in the docs, not enforced) so a
  later reader can tell formats apart.
- **Row size.** Bounded by the 16 KiB cap; typical annotations are a few hundred bytes.
- **Modules at baseline.** The extraction must land in the same commit as the lookup, or the
  size-cap test fails.

## Migration Plan

One additive migration on head `5b2e8d1c7a94`, no backfill, reversible by dropping the column.
Existing runs read back with `trade_metadata: null`. `docs/agent/persistence.md` and the head
line in `CLAUDE.md` are updated.

## Open Questions

1. Should a later change add an MCP read that groups a run's trades by a metadata key
   (expectancy, win rate, count per group), or are `get_trades` and the CSV enough?
2. Is 16 KiB the right cap per annotation?
3. Should `run-multi` gain the same hook later?
