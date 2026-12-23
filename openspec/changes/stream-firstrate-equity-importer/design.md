# Design: streamed stock/ETF import

## Parser: two passes, bounded hold-back

A whole-file parse sorts all bars by close and keeps the LAST occurrence of a repeated stamp
(FirstRate repeats the final day at the end of a file as a correction). Chunks written as
separate Parquet parts must not overlap, so streaming has to reproduce that without holding the
file.

**Pass 1 (scan, rows only).** Reads every well-formed row and finds what only the whole file
can say:

- `precision`: the widest decimal count of any price string of any 6-column row (including rows
  that later fail to become bars), capped at 9. Every price is emitted at it, padded or rounded
  half-even through `Decimal` (`_fixed_price`). Float rounding is never used: it differs from
  `Decimal` past the cap and for values float cannot represent.
- `lateness`: the largest amount a row's close lags the running maximum close before it
  (`max(running_max - close)`), over every row whose label parses.

**Pass 2 (parse).** Builds a chunk's bars, merges them with the bars held back from earlier
chunks (stable sort by stamp, keep the last of a repeated stamp: file order decides), then
emits every bar whose stamp is older than `newest - lateness` and holds the rest. A later row's
stamp is at least `newest - lateness`, so a bar older than that can neither be repeated nor
preceded by a row still to come. The final chunk emits everything. Consequences:

- a file in time order holds back one stamp (equal stamps are contiguous);
- the usual repeated final day holds back about one session;
- a file shuffled over a long span holds back (and costs) correspondingly more, never wrong
  output: the held set is a superset of what could change.

Duplicates are resolved on bars, not rows: a later copy that is not a valid bar (Nautilus
rejects it) must not displace an earlier valid one, as in the whole-file parser. Lateness is
measured over every row whose label parses, a superset of the bars, which can only enlarge the
hold-back.

Label parsing is the shared vectorised rule (`_to_utc_ns` + `close_stamps`, as the futures
parser); the scalar `_parse_timestamp` it replaces is covered by the parity test, including
spring-forward and fall-back wall-clock times.

## Service

`ImportService._stream_ticker` is `write_series` (reads to the first valid bar before deleting
anything; an empty or undecodable file leaves the existing partition untouched) then
`verify_series` then `record_timeframe` + the shared end set to this timeframe's end (the
stock/ETF behaviour; futures use the latest end). `ImportResult.warnings` carries the OHLC
flags from validation totalled over every chunk (errors capped at 50, counts exact).

## Crash safety

`write_series` touches `.import-incomplete` before the delete; it is removed only after
verification and the metadata upsert. `_classify_ticker` still decides skip/reimport/new from
metadata and the source's last date (ADR-5), and turns a would-be skip into a reimport when the
marker is on disk.

## Audit: readers that assume one Parquet file per series

None found. `DataCatalogService` (`data_catalog.py`) takes min/max of all file stamps and sums
rows over `glob("*.parquet")`; `coverage.partition_start_reader` uses
`catalog.get_intervals(...)[0][0]` (Nautilus sorts intervals by start); every backtest, MCP and
API read goes through `catalog.bars`/`query`; `venue_restamp` already moves a list of files and
refuses a directory with a stray file, which now includes a pending marker (a half-written
series should not be re-stamped).
