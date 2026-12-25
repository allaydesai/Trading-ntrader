# Proposal: Gap-aware limit fills at the open, and a stricter run-end fill

## Why

On a gap-aware venue a resting limit that the market gaps through fills at its limit price. A long
bracket entering at a 250 open with a 243.50 target is closed at 243.50 on a bar that trades
249-252: a price that never traded, and a loss that never happened. The run-end fill also takes
orders it should not: one whose cancel was already requested, and limit orders.

## What changes

- `src/core/fill_models.py`:
  - A `LIMIT` already marketable at the bar's open fills at that open, in full, on the tick and
    never past its limit. Which orders were live at the open is tracked, so no order gets an open
    that predates it.
  - A limit whose cancel or modify is queued behind its submit rests until that is processed.
  - The limit child of a `NEXT_OPEN` entry is not matched against the signal bar's close.
  - `RUN_END` fills only `SUBMITTED` market orders.

The default fill model, stop-limit, if-touched and trailing orders do not change. An untagged limit
that is not marketable at the open is still matched on arrival at the previous close
(`add-next-open-entries`).

## Impact

Backtests on `fill_model: gap_aware` with limit orders can report different fills. No schema, CLI
or MCP change.
