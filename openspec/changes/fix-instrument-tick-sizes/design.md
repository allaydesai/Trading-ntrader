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

US equities and ETFs above $1 quote in whole cents (SEC Rule 612). `US_EQUITY_TICK = 0.01`
in `backtest_loader.py`; `equity_price_increment(precision)` pads it and refuses
`precision < 2`, because such bars cannot be fed to an instrument whose precision can hold a
cent. `build_equity()` without bars still returns `TestInstrumentProvider.equity` (0.01 at
2 dp). The other equity constructors (`TestInstrumentProvider.equity` in
`backtest_runner.py`, `utils/mock_data.py`) already use 0.01 at 2 dp. On the default
catalog path, `reconcile_equity_price_precision` rebuilds a stored `Equity` through
`build_equity` when either its precision differs from the bars' or its tick is not the cent
at that precision (e.g. a 4-dp equity ticking at 0.0001), so both load paths give the same
instrument; an equity that already matches on both is returned unchanged.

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
