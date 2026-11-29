# Tasks

## 1. Equities
- [x] 1.1 Unit (failing first): `tests/unit/services/firstrate/test_backtest_loader_precision.py`
      IWM daily 3 dp and QQQ 1-minute 4 dp get tick 0.01 at the bars' precision; bars under
      2 dp are refused; the default catalog path ticks in cents.
- [x] 1.2 `equity_price_increment()` in `build_equity`.
- [x] 1.3 Integration (`--forked`): 4-dp bars on a `0.0100` tick load and fill
      (`tests/integration/services/test_equity_tick_engine.py`).

## 2. Futures
- [x] 2.1 Component (failing first): increment = `tick_size` per root, tick value per root,
      precision too coarse refused (`tests/component/services/futures/test_instrument_builder.py`,
      `tests/component/services/firstrate/test_build_instrument.py`).
- [x] 2.2 `_increment(spec, precision)` in `build_futures_contract`.
- [x] 2.3 Integration: off-grid ratio-adjusted bars still run
      (`tests/integration/services/test_futures_contract_engine.py`).
- [x] 2.4 Docs: `contract_specs.yaml` header, `docs/agent/futures-backtesting.md`, superseded
      notes in the M1/M3 design docs.

## 3. Strategies pin
- [x] 3.1 Bump `src/core/strategies/custom` to `67426e5`.

## 4. Verification
- [x] 4.1 Re-run the c4c9c098 Bollinger SPY backtest and compare.
