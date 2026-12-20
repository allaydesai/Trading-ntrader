## ADDED Requirements

### Requirement: Imported bars are stamped at their close
Every bar importer SHALL store a bar with `ts_event == ts_init ==` its close, reading the
vendor's label as the bar's open, and SHALL leave its open, high, low, close and volume
unchanged. An intraday bar (`SECOND`, `MINUTE`, `HOUR`) SHALL close one step after its open in
absolute time. A daily bar SHALL close at the session close of its trading date: 16:00 New
York for US stocks and ETFs, 17:00 New York for CME futures and spot FX, and the last
microsecond of the UTC day for crypto.

#### Scenario: 1-minute equity bar
- **WHEN** the ETF row `2024-03-13 09:30:00,...` is imported as `1-MINUTE-LAST`
- **THEN** its bar has `ts_event == ts_init ==` 2024-03-13 09:31 New York and the row's OHLCV

#### Scenario: hourly bar across the spring change
- **WHEN** a futures 1-hour row labelled `2024-03-10 01:00:00` New York is imported
- **THEN** it closes one hour later in real time, at 03:00 EDT

#### Scenario: daily bars
- **WHEN** daily rows dated 2024-03-15 are imported for an ETF, a future, an FX pair and a coin
- **THEN** they close at 16:00 New York, 17:00 New York, 17:00 New York and 2024-03-15
  23:59:59.999999 UTC respectively

### Requirement: Close stamps are applied once
The shift SHALL be applied only by a parser to a vendor label. A generic CSV import SHALL read
its timestamps as bar opens by default and SHALL store them unshifted when run with
`--bar-timestamp close`. No code path SHALL re-stamp bars already in a catalog.

#### Scenario: rebuilding an open-stamped CSV series
- **WHEN** a CSV series stored at its opens is imported again from the same file with
  `--conflict-mode replace`
- **THEN** the old series is deleted and only close-stamped bars remain

#### Scenario: partial overwrite of a close-stamped series
- **WHEN** later rows of a close-stamped CSV series are imported with `--conflict-mode overwrite`
- **THEN** the bars before the first new close are kept

#### Scenario: CSV already labelled at the close
- **WHEN** a CSV is imported with `--bar-timestamp close`
- **THEN** each bar's `ts_event` and `ts_init` equal the row's timestamp

### Requirement: Re-imports rebuild open-stamped series
The import re-run classifier SHALL compare the close of the source file's latest row with the
stored end of that timeframe at full precision, daily bars included. A stored end equal to it
SHALL skip the series; any other stored end, including the last bar's open written before
close stamps, SHALL re-import it.

#### Scenario: series imported before close stamps
- **WHEN** a 1-minute series whose stored end is its last bar's open is imported again from
  the same file
- **THEN** it is re-imported and its stored end becomes that bar's close

#### Scenario: up-to-date series
- **WHEN** a close-stamped series is imported again from the same file
- **THEN** it is skipped

### Requirement: Weekly aggregation of close-stamped daily bars
Nautilus' `1-WEEK-LAST-INTERNAL@1-DAY-EXTERNAL` aggregation of imported daily bars SHALL hold
Monday to Friday of one week (Monday to Sunday for crypto), and a `NEXT_OPEN` entry sent on
the weekly bar SHALL fill at the open of the following Monday's daily bar.

#### Scenario: equity week
- **WHEN** ten weekday daily rows are imported and aggregated weekly
- **THEN** the first weekly bar's close is the first Friday's close and an entry on it fills
  at the second Monday's open

### Requirement: A next-open order fills only at an open after it was sent
On the gap-aware backtest venue, a `NEXT_OPEN` order SHALL fill at a bar's open only when it
was sent at or before that open: one step before the bar's close stamp intraday; for a daily
bar stamped at its session close, one session before it (US equity 6h30m, CME 23h, spot FX
24h, crypto a UTC day); `D 00:00` UTC for a US equity daily bar stamped like IBKR's
(`D 23:59:59.999999999` UTC); 24h for any other daily stamp or instrument. An order sent
later SHALL be rejected, never filled at that open.

#### Scenario: weekly entry on IBKR-stamped equity daily bars
- **WHEN** a weekly bar aggregated from IBKR-stamped equity daily bars fires at Monday 00:00
  UTC and its strategy sends a `NEXT_OPEN` buy
- **THEN** the buy fills at Monday's open, while one sent by a midday timer is rejected

#### Scenario: noon timer on a daily equity bar
- **WHEN** a time alert at 12:00 New York sends a `NEXT_OPEN` buy while that day's bar trades
- **THEN** it is rejected and no position opens; an alert at 08:00 the same day fills at the
  09:30 open
