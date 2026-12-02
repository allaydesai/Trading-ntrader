# Proposal: instrument price increments from the real market tick

## Why

Strategies (strategies PR #9, merged as `67426e5`; pinned here at `fecc728`, which adds PR #10's test fix) snap every order price to
`instrument.price_increment`, BUY down and SELL up. NTrader derived that increment from the
bars' decimals, so it was not the market tick: IWM daily ticked at 0.001, QQQ/TQQQ/AAPL
1-minute at 0.0001, ES and NQ at 0.01 instead of CME's 0.25. Orders snapped to that grid
were priced where the market cannot trade.

## What changes

- **Equities and ETFs** (`build_equity`, `src/services/firstrate/backtest_loader.py`, used
  by the named-catalog path and, through `reconcile_equity_price_precision`, by the default
  catalog path; rules in `src/services/firstrate/equity_ticks.py`): `price_increment` is one
  cent, or 0.0001 when any bar loaded for the run has a low under $1 (SEC Rule 612), padded
  to the bars' precision (`0.0100` at 4 dp). The precision still follows the bars. Bars with
  fewer than 2 decimals are refused. Sub-dollar bars stored at 2 or 3 decimals cannot hold
  0.0001 and get their own finest step (0.01 or 0.001) with a warning. On the default catalog
  path the rule applies to USD equities only: a non-USD equity keeps its own currency and
  tick, re-padded to the bars' precision when that differs.
- **Futures** (`build_futures_contract`, `src/services/futures/instrument_builder.py`):
  `price_increment` is the root's `tick_size` from `contract_specs.yaml`, padded to the
  series' precision (CL `0.010`). A precision too coarse for the tick is refused. An unknown
  root already raises `FuturesSpecError`.
- **Strategies submodule pin** moves to `fecc728`: `67426e5` (side-based tick snapping) plus
  PR #10 (the Riptide ES stop test on the 0.25 tick).
- FX and crypto are unchanged (see design.md).

## Behaviour change

Backtests on instruments whose tick changes can produce different orders and fills: any
strategy that snaps to the tick, and Nautilus' one-tick slippage (`prob_slippage=0.01`),
which now moves a fill by a real tick (ES $12.50, not $0.50). Stored results are not
rewritten.

## Interfaces crossed

None (no port, schema, CLI flag, MCP contract or route). The `FuturesContract` and `Equity`
instruments a backtest receives carry a different `price_increment`.

## Guard lists / pinned constants

No `src/core/live_*.py`, `src/cli/commands/live*.py`, `src/api/**` or `templates/**` file is
touched, so neither the live guard lists nor `FROZEN_VIEWS` apply.

## Out of scope

- FX (`10^-precision`, IB min tick 0.00005 kept in the spec for live) and crypto
  (`10^-precision`, Kraken tick kept in `info`); both are recorded decisions.
- Re-running stored results.
