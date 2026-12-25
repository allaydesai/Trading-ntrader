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
  - A limit a timer releases between bars rests until the next bar instead of filling at the
    previous close (an IOC/FOK one is cancelled).
  - A cancel or modify a timer sends after the open no longer undoes a fill at it.
  - A `NEXT_OPEN`-tagged IOC/FOK limit is still cancelled on arrival, also across a gap.
  - The limit child of a `NEXT_OPEN` entry is not matched against the signal bar's close.
  - `RUN_END` fills only `SUBMITTED` market orders.

The default fill model, stop-limit, if-touched and trailing orders do not change. An untagged limit
that arrives with a bar and is not marketable at its open is still matched at the previous close
(`add-next-open-entries`).

## Impact

Backtests on `fill_model: gap_aware` with limit orders can report different fills. No schema, CLI
or MCP change.
