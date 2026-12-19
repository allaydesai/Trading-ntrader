# Tasks

## 1. Close-stamp rules
- [x] 1.1 Unit (failing first): `tests/unit/services/test_bar_timestamps.py`: intraday
      open + step (1m, 5m, 30m, 1h, seconds), DST spring change, daily session closes per
      asset class, crypto end of the UTC day, `NaT`, unsupported specs refused, no Nautilus
      import.
- [x] 1.2 Implement `src/services/bar_timestamps.py`.

## 2. Importers
- [x] 2.1 Unit/component (failing first): each parser stores `ts_event == ts_init == close`
      with OHLCV unchanged (FirstRate CSV, futures, FX, crypto, Kraken OHLCVT, Kraken REST,
      generic CSV with `bar_timestamp` open/close).
- [x] 2.2 Implement the shift in every parser; `data import --bar-timestamp`.

## 3. Re-run classifier
- [x] 3.1 Unit (failing first): an open-stamped stored end is re-imported; a close-stamped
      end is skipped; the daily comparison is exact.
- [x] 3.2 Implement in `ImportService`, `CryptoImportService` (Futures/FX/Kraken inherit).

## 4. Consumers of daily stamps
- [x] 4.1 Unit (failing first): regime session conventions (16:00/17:00 close, weekday
      disambiguation); FX trade date left-open at 17:00.
- [x] 4.2 Implement `src/core/regimes/sessions.py`, `src/services/fx/sessions.py`.

## 5. End to end (integration, forked)
- [x] 5.1 Intraday bars imported from open-labelled files: no look-ahead at session
      boundaries; 1-minute + 15-minute internal aggregation lines up on the close.
- [x] 5.2 Daily bars from the FirstRate parser aggregate to weekly bars Monday to Friday and
      a `NEXT_OPEN` entry on the weekly bar fills at the following Monday's open (equity and
      crypto).

## 6. Docs
- [x] 6.1 `docs/agent/data-pipeline.md`, `docs/agent/nautilus.md`, parser docstrings: the
      convention and the rebuild.
