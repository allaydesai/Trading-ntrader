# Data Pipeline

## DataCatalogService

`src/services/data_catalog.py` — central data access layer with lazy initialization.

- Lazy-initializes the IBKR client only when first needed; `fetch_or_load(data_source="kraken")`
  is refused (crypto M7: Kraken spot data never touches the default catalog)
- Maintains in-memory `availability_cache` for fast checks (key: `{instrument_id}_{bar_type_spec}`)
- Rebuilds cache on startup; invalidated if catalog changes
- `NAUTILUS_PATH` env var controls catalog location (defaults to `./data/catalog`)

**Data source routing** (in BacktestOrchestrator):
- `catalog` (default) — Parquet files on disk
- `ibkr` — fetch from Interactive Brokers TWS/Gateway
- `kraken` — Kraken public spot OHLC via `fetch_kraken_spot` (latest 720 candles; not persisted)
- `mock` — test data

## Symbol Resolution

`_resolve_instrument_id()` in `backtest_request.py`:
- Bare symbols (e.g., "GDX") resolved to full IDs (e.g., "GDX.ARCA") via catalog lookup
- Falls back to `{symbol}.NASDAQ` if no catalog entry
- Enables user-friendly CLI without forcing full instrument ID format

## IBKR Client

`src/services/ibkr_client.py` — `IBKRHistoricalClient` class.

**Connection** via `src/config.py:IBKRSettings` (all env vars):
- `IBKR_HOST`, `IBKR_PORT`, `IBKR_CLIENT_ID`
- `TWS_USERNAME`, `TWS_PASSWORD`, `TWS_ACCOUNT`
- `IBKR_TRADING_MODE` (paper/live), `IBKR_READ_ONLY` (default: true)

**Rate limit**: 45 req/s (90% of IBKR's 50/s hard limit) via `RateLimiter` class.
**Instrument resolution**: Qualifies contracts to primary exchanges (e.g., ARCA, NASDAQ) — important for correct data.
**LogGuard integration**: `_guard_nautilus_logging()` context manager prevents double-init when IBKR client starts first.

## Kraken Client

`src/services/kraken_client.py` — `KrakenHistoricalClient` class; the spot logic lives in
`src/services/crypto/kraken_spot.py` (crypto M7).

**Configuration** via `src/config.py:KrakenSettings`:
- `KRAKEN_API_KEY`, `KRAKEN_API_SECRET`: optional (public endpoints); both set or both empty
- `KRAKEN_RATE_LIMIT` (default: 10 req/s)
- No fee settings: runs charge the Kraken Pro spot schedule in `coin_specs.yaml` (`--fee-tier`)

**Pair mapping** — users specify standard pairs (BTC/USD), internally mapped to:
- REST API: the coin spec's AssetPairs key (`XXBTZUSD`, `SOLUSD`), else the altname form
  (`XDGUSD`)
- Nautilus InstrumentId: BTC/USD.KRAKEN

**Data source**: spot REST `OHLC` (`/0/public/OHLC`), the latest 720 candles of an interval.
An older range, a pair not in `BASE/QUOTE` form, a non-USD quote or an interval Kraken does
not publish raises `KrakenSpotRequestError` (a `DataNotFoundError`; the CLI exits 2) before any
request. The SDK calls run in a worker thread (`asyncio.to_thread`). The Futures Charts API is not used: it lists only futures symbols, and its `spot` tick
type is an index. Nothing is persisted; `_load_kraken_data` calls `fetch_kraken_spot` directly.

**History**: `src/services/crypto/kraken_ohlcvt_download.py` extracts pairs from Kraken's
OHLCVT archive by HTTP range reads; `import --format kraken` (`src/services/crypto/kraken_import.py`)
imports them into a crypto catalog (`kraken-crypto`). See `docs/agent/crypto-backtesting.md`.

## Bar timestamps: stamped at the close

Every importer stores a bar at its **close**, `ts_event == ts_init == close`, Nautilus' own
convention (`src/services/bar_timestamps.py`). Vendors label bars by their open; a bar stored
at its open reaches `on_bar` with its full OHLCV before it could exist (one bar of look-ahead
for timers, time-of-day cutoffs, session windows and mixed timeframes).

| Bars | Vendor label | Stored at (close) |
|---|---|---|
| Intraday (`SECOND`/`MINUTE`/`HOUR`), every source | bar open | open + step, in absolute time (DST-safe) |
| Daily, US stocks/ETFs (FirstRate) | date `D` | `D 16:00` New York (the 09:30-16:00 session) |
| Daily, CME futures (FirstRate) | date `D` | `D 17:00` New York (end of trade date `D`) |
| Daily, spot FX (FirstRate) | date `D` (opens `D-1 17:00`) | `D 17:00` New York |
| Daily, crypto (FirstRate, Kraken) | date `D` / candle open | `D 23:59:59.999999` UTC, the last microsecond of the UTC day (so date-only windows and daily reports keep it on `D`) |
| Generic CSV (`data import`) | open by default | open + step; daily at the end of its UTC day (`D 23:59:59.999999`). `--bar-timestamp close` stores the file's stamps unshifted |
| IBKR historical (`data fetch`) | Nautilus adapter | unchanged: the adapter already sets `ts_init` to the close |

- **Applied once.** Only a parser shifts, and only a vendor label; nothing re-stamps bars
  already in a catalog, so a re-import never shifts twice.
- **Windows.** A catalog query `[start, end]` filters on `ts_init`, so it holds the bars that
  *close* inside the window. Convert bounds with `bar_timestamps.datetime_ns` (exact), never
  `int(ts.timestamp() * 1e9)`: the float lands a few ns below a close stamped at a
  microsecond (`23:59:59.999999`) and drops it (`DataCatalogService.query_bars`, Kraken REST).
- **Next-open fills.** The gap-aware fill model takes a bar's open as one step (intraday) or
  one session (daily) before its close stamp, and fills a `NEXT_OPEN` order only if it was
  sent by then (`docs/agent/nautilus.md`).
- **Weekly from daily.** Close-stamped daily bars aggregate into
  `1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL` as Monday-Friday weeks (Monday-Sunday for crypto: the
  Sunday bar closes a microsecond before the Monday 00:00 UTC boundary). Nautilus processes
  data before a timer at the same timestamp, so a bar stamped exactly on a boundary would
  close the week that ends there; one stamped at a Monday 00:00 UTC *open* (a crypto daily bar
  in a catalog not yet rebuilt) is folded into the week that just closed.
- **Session dates.** The regime calendar keys a 16:00/17:00 New York close to its own date;
  `fx_trade_date` is left-open at 17:00, so an FX bar closing at 17:00 is that trade date.
- **Rebuilding old catalogs.** Catalogs imported before this convention hold open-stamped
  bars. Re-run the same `import` command: the re-run classifier compares the close of each
  source file's last row with the stored end (exactly, daily included), an open-stamped end
  never matches, so every such series is re-imported at its close; already close-stamped
  series are skipped. Intraday and mixed-timeframe results from before and after a rebuild
  are not comparable.
  - A generic CSV series is rebuilt with `data import ... --conflict-mode replace` from the
    same file: it deletes the whole series of that bar type, then writes (sorted; a failed
    delete stops the import instead of writing beside the old bars). `overwrite` deletes
    only the span the new bars cover (their first to last close), so it suits a partial update
    of a close-stamped series, not a rebuild; `skip` (the default) keeps the old series and
    `merge` would mix conventions.
  - Run large rebuilds capped, with a backup and footer checks:
    [`docs/runbooks/market-data-import.md`](../runbooks/market-data-import.md).
  - Edge case: the classifier cannot tell an open-stamped series from a close-stamped one
    when the source file now ends exactly one bar earlier than the stored series (the new
    last close equals the old last open). Check a rebuilt catalog's stamps (an ETF 1-minute
    series has a 16:00 New York bar and no 09:30 one; daily bars sit at 16:00, not 00:00).
- **Kraken REST** (`--data-source kraken`) returns the candles that close inside the window.

## Parquet Catalog

Market data stored as Parquet files under Nautilus catalog structure.
- `data_catalog.py` + `data_service.py` handle reads/writes
- CSV → `csv_loader.py` → `nautilus_converter.py` → Parquet
- Kraken OHLCVT history → `import --format kraken` → same Parquet structure (`kraken-crypto`)
- Parquet catalog is the **single source of truth** for market data

## Exceptions

`src/services/exceptions.py`:
- `DataNotFoundError` — includes instrument_id, start/end dates; triggers fallback to alternate source
- `CatalogCorruptionError` — includes file_path and original_error
- `IBKRConnectionError`, `KrakenConnectionError` — connection unavailable
- `RateLimitExceededError`, `KrakenRateLimitError` — includes `retry_after` for backoff

## CLI Data Commands

`src/cli/commands/` — shared helper `_backtest_helpers.py`:
- `load_backtest_data()` orchestrates loading from any source
- Returns `(bars: List[Bar], instrument: Instrument)`
- Handles symbol resolution via DataCatalogService
- Rich progress bars for long operations; quiet mode for web UI
- `_strategy_params.py` sets strategy-config params by what the config class declares:
  CLI-mode `portfolio_value` (account = `trade_size` x 10) and `--contracts`

## Stock/ETF import (streamed)

- `ImportService` (`src/services/firstrate/import_service.py`) + `FirstRateCsvParser`
  (`parsers/firstrate_csv_parser.py`, registered for `ETF` and `STOCK`) stream a file in
  `chunk_rows` (default 250k) at a time, so peak RSS depends on the chunk size, not the file.
  The shared write/verify/record steps live in `src/services/firstrate/series_writer.py`
  (`write_series`, `verify_series`, `record_timeframe`, `INCOMPLETE_MARKER`), used by every
  FirstRate importer.
- A **series is many Parquet parts**: one per chunk (a 4.6M-row 1-minute ETF is ~19). Read it
  through the catalog (`catalog.bars`, `get_intervals`) or list the bar type's directory; never
  assume one file per bar type.
- Parser: pass 1 scans the file for its price precision (the widest decimal count of ANY row,
  padded through `Decimal`, never float rounding) and its *lateness* (how far a row's close lags
  the latest close before it); pass 2 builds bars a chunk at a time and holds back only the bars
  a later row could still replace or precede. A repeated stamp keeps its LAST occurrence wherever
  the repeat sits (FirstRate repeats the final day at the end of a file), unlike the futures
  parser, which drops rows out of order. A file in time order holds back one stamp; a repeated
  final day about one session; a badly shuffled file holds back (and so costs) more.
- Verify = Parquet footer row count + ~12 bars read back by timestamp; metadata
  (`start_<tf>`, `date_range_end_<tf>`, `bar_count_<tf>`, shared start/end) is written from the
  tally only after verification. The `.import-incomplete` marker stays in the bar directory
  until then; the re-run classifier (still metadata-driven, ADR-5) turns a "skipped" into
  "reimported" when it finds the marker, and `venue_restamp` refuses a directory holding it.
- Design notes: `openspec/changes/stream-firstrate-equity-importer/design.md`.

## Futures instruments (futures M1)

- Contract specs: `src/services/futures/contract_specs.yaml` (hand-curated, `schema_version` +
  `specs_as_of`, dated approximate margins), validated by `contract_specs.py`
  (`load_contract_specs()`, `get_contract_spec(root)`; errors are `FuturesSpecError` naming the
  field path). Roots: ES, NQ (CME), CL (NYMEX), GC (COMEX), ZN (CBOT).
- `build_futures_contract(spec)` (`src/services/futures/instrument_builder.py`) builds the
  continuous-series `FuturesContract`: id `{ROOT}.{VENUE}` (`ES.CME`), never-expiring window
  (activation 1970-01-01, expiration 2100-01-01 UTC), increment the exchange tick
  (`spec.tick_size`) padded to the bars' precision (CL `0.010`); the ratio-adjusted bars stay
  off the tick grid and still load. Equities (`build_equity`) tick at 0.01, or 0.0001 when a loaded bar's low is
  under $1 (`src/services/firstrate/equity_ticks.py`), padded likewise.
- `build_instrument(asset_class, nautilus_id, ticker, bars)` in
  `src/services/firstrate/backtest_loader.py` is the seam the named-catalog loader uses:
  `FUTURES` rows get a futures contract, every other asset class the unchanged `build_equity`.
- Design notes: `openspec/changes/add-futures-instrument-model/design.md`.

## Futures import (futures M2)

- `import --format firstrate --catalog firstrate-futures --asset-class futures <dir>` ->
  `src/cli/commands/import_futures.py`
  -> `FuturesImportService` (`src/services/firstrate/futures_import_service.py`, a subclass of
  `ImportService`) -> `FirstRateFuturesParser`
  (`src/services/firstrate/parsers/firstrate_futures_parser.py`, registered for `FUTURES`).
- Streams 250k-row pandas chunks, one Parquet part per chunk; verifies from Parquet footer row
  counts plus sampled bars read back by timestamp (never a full read-back).
- Prices: one fixed precision per root (`continuous_price_precision` in the spec). Timestamps:
  same ET->UTC conversion as the stock/ETF parser (`_to_utc_ns`), bars stored at the close
  (a daily row dated `D` at `D 17:00` New York; see "Bar timestamps").
- `catalog_instruments` rows come from the spec (no company profiles). A re-run skips a series
  only if its recorded end matches the source AND the Parquet footers hold the recorded count.
- Catalog: `firstrate-futures` (created on first use).
- The equity parser also pads every price of a file to one precision (the widest in the file):
  Nautilus' catalog stores a batch at its first bar's precision and would truncate the rest.
- Design notes: `openspec/changes/add-futures-importer/design.md`.

## FX import (FX M2)

- `import --format firstrate --catalog firstrate-fx --asset-class fx <dir>` ->
  `src/cli/commands/import_fx.py` (maps each timeframe to `MID`)
  -> `FxImportService` (`src/services/firstrate/fx_import_service.py`, a subclass of
  `FuturesImportService`) -> `FirstRateFxParser`
  (`src/services/firstrate/parsers/firstrate_fx_parser.py`, a futures-parser subclass
  registered for `FX`).
- Rows: intraday `YYYYMMDD,HH:MM:SS,O,H,L,C,V`, daily `YYYYMMDD,O,H,L,C,V`. Each chunk is
  rewritten to the futures `ts,O,H,L,C,V` shape, so ET->UTC, validation and ordering are the
  futures code. A daily row dated `D` opens `D-1 17:00` America/New_York (session open) and is
  stored at its close, `D 17:00`; intraday bars one step after their open.
- Prices: the pair spec's `price_precision`, half-even on the decimal value (float-scaled
  ties such as `128.0105` are re-quantized, `quantize_ties()`); rows changed by more than 1e-9 are
  counted (`N row(s) rounded to 3 decimals`). Bars outside Sun 17:00-Fri 17:00 ET are kept
  and counted (`session anomaly` warnings).
- Bar dirs drop the `/` (`EURUSD.IDEALPRO-1-HOUR-MID-EXTERNAL`); `bar_directory()` applies
  `urisafe()`, a mirror of Nautilus' `urisafe_identifier` (absent before 1.219). `source_probe`
  and the dry-run read compact FX dates; the probe returns the parser's stamp so re-runs skip.
- Catalog: `firstrate-fx` (`/path/to/market-data/catalogs/firstrate-fx`, imported 2026-11-22: 3
  pairs x 5 timeframes, 767 MB).

## Crypto import (crypto M2)

- `import --format firstrate --catalog firstrate-crypto --asset-class crypto <dir>` ->
  `src/cli/commands/import_crypto.py` (maps each timeframe to `LAST`)
  -> `CryptoImportService` (`src/services/firstrate/crypto_import_service.py`, a subclass of
  `FuturesImportService`) -> `FirstRateCryptoParser`
  (`src/services/firstrate/parsers/firstrate_crypto_parser.py`, a futures-parser subclass
  registered for `CRYPTO`).
- Rows: the equity layout (`YYYY-MM-DD HH:MM:SS,O,H,L,C,V`, daily `YYYY-MM-DD,O,H,L,C,V`), but
  **UTC**: stamps are parsed with the futures `naive_stamps()` and localised to UTC, never to
  New York (no DST rules). A daily row dated `D` opens at `D 00:00 UTC` and is stored at its
  close, `D 23:59:59.999999 UTC`; intraday bars one step after their open. Files are
  `{COIN}_full_{tf}.txt`, flat or one directory down.
- Prices: the coin spec's `price_precision` (4), half-even via the FX `quantize_ties()`;
  rows changed by more than 1e-9 are counted (1-minute only in the real data). Volume is coin
  units at the spec's `size_precision` (8): the M1 spike showed a bar volume precision other
  than the instrument's size precision stops the run, so whole-coin volumes are stored at 8 too.
- Warnings (`CryptoAnomalies`, nothing filled or dropped): zero-volume bars, gaps of more than
  10 missing bars (count and longest), and `volume is whole-coin from <ts> UTC`, the first bar of
  the trailing run of whole-number volumes when fractional volumes preceded it.
- Re-runs: the inherited classifier probes sources as New York time and would never skip a UTC
  series, so `CryptoImportService._classify_ticker` calls
  `compute_source_last_date(path, source_tz=timezone.utc)` and also requires the Parquet
  footers to hold the recorded count (and no `.import-incomplete` marker).
- Catalog: `firstrate-crypto` (`/path/to/market-data/catalogs/firstrate-crypto`, imported
  2026-11-24: 3 coins x 5 timeframes, 17,419,616 bars, 924 MB, 3 min 12 s, peak RSS 787 MB;
  a re-run skips all 15 series in 22 s). Every series' bar count equals its source line count.
