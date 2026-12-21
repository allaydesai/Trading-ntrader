## MODIFIED Requirements

### Requirement: FX timestamps follow the New York session
Intraday FX rows SHALL be converted from US/Eastern wall clock to UTC like the futures parser,
read as the bar open and stored at the bar close, one step later. A daily row dated `D` opens
at its session open, `D-1 17:00` America/New_York, and SHALL be stored at its session close,
`D 17:00` America/New_York. Its FX trade date (`fx_trade_date`, left-open at 17:00) is `D`.

#### Scenario: Sunday open
- **WHEN** an hourly row is `20250706,17:00:00,...`
- **THEN** its `ts_event` is 2025-07-06 22:00:00 UTC, and its trade date is Monday 2025-07-07

#### Scenario: Monday daily bar
- **WHEN** a daily row is dated `20250707`
- **THEN** its `ts_event` is 2025-07-07 21:00:00 UTC (Monday 17:00 EDT), and its trade date
  is 2025-07-07
