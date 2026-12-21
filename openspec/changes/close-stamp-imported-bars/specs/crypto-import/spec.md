## MODIFIED Requirements

### Requirement: FirstRate crypto files import as UTC trade bars
The system SHALL import FirstRate crypto files (`YYYY-MM-DD HH:MM:SS,O,H,L,C,V` intraday,
`YYYY-MM-DD,O,H,L,C,V` daily) through `import --format firstrate --asset-class crypto`,
reading timestamps as UTC with no daylight-saving adjustment, reading each stamp as the bar's
open and storing the bar at its close (one step later; a daily row dated `D` at
`D 23:59:59.999999 UTC`, the last microsecond of its UTC day), and writing `-LAST-EXTERNAL` bars at the spec's fixed price precision with
8-decimal volume.

#### Scenario: hourly bars across a US DST change
- **WHEN** the BTC hourly rows for 2024-03-10 are imported
- **THEN** 24 bars are written for that date, each one hour after the file's clock time in UTC

#### Scenario: daily bar timestamp
- **WHEN** the daily row `2026-05-01,...` is imported
- **THEN** its bar is stamped at 2026-05-01 23:59:59.999999 UTC, the end of 2026-05-01

#### Scenario: extra price precision
- **WHEN** a 1-minute row carries `534.96827`
- **THEN** it is stored as `534.9683` and counted in the per-file rounding warning

### Requirement: Kraken OHLCVT history imports into its own catalog
The system SHALL import Kraken's downloadable OHLCVT files (`{ALTNAME}_{minutes}.csv`,
headerless `timestamp,open,high,low,close,volume,trades`, UNIX seconds at the bar open) through
`import --format kraken --asset-class crypto --catalog <name>`, as the same
`{COIN}/USD.KRAKEN-...-LAST-EXTERNAL` bars, rounding, warnings, close stamps and re-run rules a
FirstRate crypto import uses.

#### Scenario: Kraken BTC history
- **WHEN** `XBTUSD_60.csv` is imported into `kraken-crypto`
- **THEN** its bars are `BTC/USD.KRAKEN-1-HOUR-LAST-EXTERNAL`, stamped one hour after each
  row's UNIX second in UTC, the count equals the file's line count, and a re-run skips the
  series

#### Scenario: whole archive directory
- **WHEN** the source directory also holds `DOGEUSD_60.csv` and `XBTUSD_15.csv`
- **THEN** neither is imported and the import does not fail
