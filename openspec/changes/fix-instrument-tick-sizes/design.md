# Design: instrument price increments from the real market tick

## Nautilus constraint (1.220)

`Instrument.__init__` (`model/instruments/base.pyx`) requires
`price_precision == price_increment.precision`, and `BacktestEngine` rejects any bar whose
OHLC precision differs from `instrument.price_precision` (`backtest/engine.pyx`, "invalid
bar.open.precision ... did not match"). So the tick cannot simply be `Price("0.01")` on an
instrument fed 4-dp bars.

Chosen: keep `price_precision` = the bars' precision and pad the tick to it,
`Price(Decimal("0.01"), 4)` = `0.0100`. Nautilus accepts it; `make_price` rounds to the
increment's significant decimals (2 here), so a snapped price stays on the cent grid while
carrying the instrument's precision. Bars and market fills keep their sub-cent prices
(integration test `tests/integration/services/test_equity_tick_engine.py`).

## Equities

SEC Rule 612: a quote at or above $1.00 ticks in whole cents; under $1.00 it may tick at
0.0001. The rules live in `src/services/firstrate/equity_ticks.py`
(`US_EQUITY_TICK = 0.01`, `US_SUB_DOLLAR_TICK = 0.0001`).

### One tick per load window

A Nautilus instrument has one fixed `price_increment`, but a split-adjusted series can cross
$1 (TQQQ's lowest daily low in `firstrate-etf` is 0.1771; it is under $1 from 2010-02-11 to
2013-10-17. AAPL, AMZN and NVDA have sub-$1 early history too, and TSLA one bar at 0.9987
on 2010-07-07). Options considered:

| Rule | Pro | Con |
|---|---|---|
| Per series (min over the whole catalog series) | one tick per instrument everywhere | TQQQ/AAPL/NVDA tick at 0.0001 even for a 2020s window that never goes near $1; needs a full-series scan |
| **Per load window (chosen)** | the tick fits the prices the run actually trades; a recent window gets the real cent | the same date can get a different tick in two windows; a window that crosses $1 ticks at 0.0001 above $1 too |
| Cent always, document the limit | simplest | sub-$1 orders snap by up to a cent, >2% of a $0.45 price |

**Rule (deterministic):** `tick = 0.0001 if min(bar.low for bars loaded) < 1.00 else 0.01`.
Exactly $1.00 is a cent. The low decides, not the close, because a bar that dips under $1
intrabar traded there. For a window that crosses $1 the tick is finer than the real grid on
its above-$1 part; that is the conservative direction (a snapped price is never moved
further than the market would move it), and the run's `start`/`end` reproduce it.

### Precision

The tick is padded to the bars' precision (`0.0100` at 4 dp, `0.000100` at 6 dp). Bars under
2 dp are refused. Sub-dollar bars at 2 or 3 dp cannot hold 0.0001; they get their own finest
step (`10^-precision`, so 0.01 or 0.001) with a `equity_sub_dollar_tick_coarsened` warning.
All FirstRate stock/ETF series with sub-$1 history are stored at 4 dp.

### Load paths

`build_equity()` without bars still returns `TestInstrumentProvider.equity` (0.01 at 2 dp).
The other equity constructors (`TestInstrumentProvider.equity` in `backtest_runner.py`,
`utils/mock_data.py`) already use 0.01 at 2 dp. On the default catalog path,
`reconcile_equity_price_precision` re-pads a stored `Equity` (`repad_equity`) when
either its precision differs from the bars' or its tick is not the window's tick at that
precision, so both load paths give the same precision and tick; every other stored field
(lot size, quantity limits, margins, fees, ISIN, timestamps, `info`) is copied from the
stored instrument, not reset to `build_equity`'s defaults, so the two paths agree on the
price grid but not necessarily on those fields. A stored tick scheme is dropped, since
Nautilus would step prices by it instead of the corrected increment. An equity that already
matches on both is returned unchanged. The fix applies at load time only: stored catalog
instruments are not rewritten. The tick rule is for USD equities only: a non-USD
equity keeps its own currency and tick; on a precision mismatch only the precision moves and
the tick is padded to it (`repad_equity`: `0.05` -> `0.0500`), and a tick finer than the
bars' precision is refused.

## Futures

`spec.tick_size` (already in `contract_specs.yaml`, checked against the CME Group contract
specs) becomes the increment: ES 0.25, NQ 0.25, CL 0.01, GC 0.1, ZN 0.015625. Tests pin
tick x multiplier to the exchange tick value (ES $12.50, NQ $5, CL $10, GC $10,
ZN $15.625).

This supersedes the M1/M3 decision to keep `10^-continuous_price_precision` because
ratio-adjusted prices are off the grid. The bars stay off the grid and still load; only the
prices strategies compute are snapped. The objection that rounding adjusted prices adds a
date-dependent bias remains true for the snap itself (at most one tick per order price); it
is accepted so that orders sit on the grid they would sit on live.

## FX and crypto (unchanged)

- FX `build_fx_pair` (`src/services/fx/instrument_builder.py:95`): `10^-precision` of the
  bars/spec (EURUSD 0.00001; IB IDEALPRO min tick 0.00005 kept in the spec for live).
- Crypto `build_crypto_pair` (`src/services/crypto/instrument_builder.py:111`):
  `10^-precision` (0.0001; Kraken ticks BTC 0.1, ETH/SOL 0.01 kept in `info`).
